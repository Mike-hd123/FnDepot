//! In-memory transfer queue bridging Electron JSON-RPC requests to Lyra device sessions.
use std::{
    collections::{HashMap, VecDeque},
    net::SocketAddr,
    path::PathBuf,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    time::Instant,
};

pub type ProgressSink = Arc<dyn Fn(TransferUpdate) + Send + Sync>;

#[derive(Clone, Debug)]
pub struct TransferUpdate {
    pub operation_id: String,
    pub device_id: String,
    pub direction: String,
    pub status: String,
    pub progress: u8,
    pub current_size: u64,
    pub total_size: u64,
    pub file_name: Option<String>,
    pub file_count: usize,
    pub save_path: Option<String>,
    pub error: Option<String>,
}

struct PendingJob {
    operation_id: String,
    device_id: String,
    target: SocketAddr,
    paths: Vec<PathBuf>,
    cancel_flag: Arc<AtomicBool>,
    sink: ProgressSink,
}

struct QueueState {
    jobs: VecDeque<PendingJob>,
    cancels: HashMap<String, Arc<AtomicBool>>,
    connected: HashMap<SocketAddr, bool>,
}

fn state() -> &'static Mutex<QueueState> {
    static STATE: OnceLock<Mutex<QueueState>> = OnceLock::new();
    STATE.get_or_init(|| {
        Mutex::new(QueueState {
            jobs: VecDeque::new(),
            cancels: HashMap::new(),
            connected: HashMap::new(),
        })
    })
}

pub fn set_connected(addr: SocketAddr, connected: bool) {
    if let Ok(mut guard) = state().lock() {
        guard.connected.insert(addr, connected);
    }
}

pub fn is_connected(addr: SocketAddr) -> bool {
    state()
        .lock()
        .ok()
        .and_then(|g| g.connected.get(&addr).copied())
        .unwrap_or(false)
}

pub fn enqueue(
    operation_id: String,
    device_id: String,
    target: SocketAddr,
    paths: Vec<PathBuf>,
    sink: ProgressSink,
) -> Arc<AtomicBool> {
    let cancel_flag = Arc::new(AtomicBool::new(false));
    if let Ok(mut guard) = state().lock() {
        guard.cancels.insert(operation_id.clone(), cancel_flag.clone());
        guard.jobs.push_back(PendingJob {
            operation_id,
            device_id,
            target,
            paths,
            cancel_flag: cancel_flag.clone(),
            sink,
        });
    }
    cancel_flag
}

pub fn cancel(operation_id: &str) -> bool {
    if let Ok(mut guard) = state().lock() {
        if let Some(flag) = guard.cancels.get(operation_id) {
            flag.store(true, Ordering::Relaxed);
            guard.jobs.retain(|j| j.operation_id != operation_id);
            return true;
        }
    }
    false
}

pub fn fail_pending(target: SocketAddr, reason: &str) {
    if let Ok(mut guard) = state().lock() {
        let mut remaining = VecDeque::new();
        while let Some(job) = guard.jobs.pop_front() {
            if job.target == target {
                guard.cancels.remove(&job.operation_id);
                (job.sink)(TransferUpdate {
                    operation_id: job.operation_id,
                    device_id: job.device_id,
                    direction: "send".into(),
                    status: "failed".into(),
                    progress: 0,
                    current_size: 0,
                    total_size: 0,
                    file_name: job
                        .paths
                        .first()
                        .and_then(|p| p.file_name())
                        .and_then(|s| s.to_str())
                        .map(str::to_owned),
                    file_count: job.paths.len(),
                    save_path: None,
                    error: Some(reason.to_owned()),
                });
            } else {
                remaining.push_back(job);
            }
        }
        guard.jobs = remaining;
    }
}

pub(crate) struct Request {
    pub operation_id: String,
    pub device_id: String,
    pub target: SocketAddr,
    pub offer: Arc<crate::file_offer::Offer>,
    cancel_flag: Arc<AtomicBool>,
    sink: ProgressSink,
    finished: bool,
    last_progress: Instant,
    sent: u64,
}

impl Request {
    pub fn next_for(target: SocketAddr) -> anyhow::Result<Option<Self>> {
        let job = {
            let mut guard = state()
                .lock()
                .map_err(|_| anyhow::anyhow!("Queue lock poisoned"))?;
            let pos = guard.jobs.iter().position(|j| j.target == target);
            pos.and_then(|idx| guard.jobs.remove(idx))
        };
        let Some(job) = job else {
            return Ok(None);
        };
        if job.cancel_flag.load(Ordering::Relaxed) {
            return Ok(None);
        }
        let offer = match crate::file_offer::Offer::open_for_share(job.paths) {
            Ok(o) => Arc::new(o),
            Err(err) => {
                (job.sink)(TransferUpdate {
                    operation_id: job.operation_id,
                    device_id: job.device_id,
                    direction: "send".into(),
                    status: "failed".into(),
                    progress: 0,
                    current_size: 0,
                    total_size: 0,
                    file_name: None,
                    file_count: 0,
                    save_path: None,
                    error: Some(format!("{err:#}")),
                });
                return Err(err);
            }
        };
        let mut req = Self {
            operation_id: job.operation_id,
            device_id: job.device_id,
            target: job.target,
            offer,
            cancel_flag: job.cancel_flag,
            sink: job.sink,
            finished: false,
            last_progress: Instant::now() - std::time::Duration::from_secs(1),
            sent: 0,
        };
        req.status("pending", 0)?;
        Ok(Some(req))
    }

    pub fn exists(&self) -> bool {
        !self.cancel_flag.load(Ordering::Relaxed)
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancel_flag.load(Ordering::Relaxed)
    }

    pub fn total(&self) -> u64 {
        self.offer.files.iter().map(|f| f.size).sum()
    }

    fn first_name(&self) -> Option<String> {
        self.offer.files.first().map(|f| f.name.clone())
    }

    pub fn status(&mut self, state_name: &str, sent: u64) -> anyhow::Result<()> {
        self.sent = sent;
        if state_name == "sending"
            && self.last_progress.elapsed() < std::time::Duration::from_millis(150)
        {
            return Ok(());
        }
        self.last_progress = Instant::now();
        let total = self.total();
        let pct = if total == 0 {
            if state_name == "completed" { 100 } else { 0 }
        } else {
            ((u128::from(sent) * 100) / u128::from(total)).min(100) as u8
        };
        let mapped = match state_name {
            "connecting" | "pending" => "pending",
            "waiting" => "waitingPeerConfirm",
            "sending" => "running",
            "completed" => "completed",
            "rejected" => "rejected",
            "cancelled" => "cancelled",
            _ => "failed",
        };
        (self.sink)(TransferUpdate {
            operation_id: self.operation_id.clone(),
            device_id: self.device_id.clone(),
            direction: "send".into(),
            status: mapped.into(),
            progress: pct,
            current_size: sent,
            total_size: total,
            file_name: self.first_name(),
            file_count: self.offer.files.len(),
            save_path: None,
            error: None,
        });
        Ok(())
    }

    pub fn log(&self, event: &str, detail: &str) {
        eprintln!(
            "[ShareSender:{}] {}: {}",
            self.operation_id, event, detail
        );
    }

    pub fn fail(&mut self, message: &str) -> anyhow::Result<()> {
        if self.finished {
            return Ok(());
        }
        self.finished = true;
        if let Ok(mut guard) = state().lock() {
            guard.cancels.remove(&self.operation_id);
        }
        let status = if self.is_cancelled() {
            "cancelled"
        } else if message.contains("declined") || message.contains("拒绝") {
            "rejected"
        } else {
            "failed"
        };
        let total = self.total();
        (self.sink)(TransferUpdate {
            operation_id: self.operation_id.clone(),
            device_id: self.device_id.clone(),
            direction: "send".into(),
            status: status.into(),
            progress: 0,
            current_size: self.sent,
            total_size: total,
            file_name: self.first_name(),
            file_count: self.offer.files.len(),
            save_path: None,
            error: if status == "cancelled" {
                None
            } else {
                Some(message.to_owned())
            },
        });
        Ok(())
    }

    pub fn complete(&mut self) -> anyhow::Result<()> {
        if self.finished {
            return Ok(());
        }
        self.finished = true;
        if let Ok(mut guard) = state().lock() {
            guard.cancels.remove(&self.operation_id);
        }
        let total = self.total();
        self.sent = total;
        (self.sink)(TransferUpdate {
            operation_id: self.operation_id.clone(),
            device_id: self.device_id.clone(),
            direction: "send".into(),
            status: "completed".into(),
            progress: 100,
            current_size: total,
            total_size: total,
            file_name: self.first_name(),
            file_count: self.offer.files.len(),
            save_path: None,
            error: None,
        });
        Ok(())
    }
}
