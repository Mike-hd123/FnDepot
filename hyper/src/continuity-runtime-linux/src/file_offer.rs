//! Pinned file offer for outgoing HyperConnect transfers.
use std::{
    fs::{File, OpenOptions},
    os::unix::fs::{FileExt, MetadataExt, OpenOptionsExt},
    path::PathBuf,
};

#[derive(PartialEq, Eq)]
struct Fingerprint(u64, u64, u64, i64, i64);

fn fingerprint(file: &File) -> anyhow::Result<Fingerprint> {
    let m = file.metadata()?;
    anyhow::ensure!(m.is_file(), "Share source must be a regular file");
    Ok(Fingerprint(
        m.dev(),
        m.ino(),
        m.len(),
        m.mtime(),
        m.mtime_nsec(),
    ))
}

pub(crate) struct Source {
    file: File,
    stamp: Fingerprint,
    pub name: String,
    pub size: u64,
    pub mime: &'static str,
}

fn file_type(name: &str) -> &'static str {
    match std::path::Path::new(name)
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "heic" => "image/heic",
        "heif" => "image/heif",
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "gif" => "image/gif",
        "bmp" => "image/bmp",
        "tif" | "tiff" => "image/tiff",
        "svg" => "image/svg+xml",
        "webp" => "image/webp",
        "pdf" => "application/pdf",
        "zip" => "application/zip",
        "doc" => "application/msword",
        "docx" => "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx" => "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pptx" => "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "txt" | "md" | "log" => "text/plain",
        "mp4" => "video/mp4",
        "mp3" => "audio/mpeg",
        _ => "application/octet-stream",
    }
}

pub(crate) struct Offer {
    pub files: Vec<Source>,
}

impl Offer {
    pub fn open_for_share(paths: Vec<PathBuf>) -> anyhow::Result<Self> {
        anyhow::ensure!(
            (1..=128).contains(&paths.len()),
            "Unsupported share file count"
        );
        let mut total = 0u64;
        let mut files = Vec::new();
        for path in paths {
            let name = path
                .file_name()
                .and_then(|s| s.to_str())
                .ok_or_else(|| anyhow::anyhow!("Invalid filename"))?;
            anyhow::ensure!(crate::file_store::valid_name(name), "Unsupported filename");
            let file = OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&path)?;
            let stamp = fingerprint(&file)?;
            let size = stamp.2;
            total = total
                .checked_add(size)
                .ok_or_else(|| anyhow::anyhow!("Share size overflow"))?;
            anyhow::ensure!(
                total <= crate::file_protocol::MAX_OUTGOING_SHARE_SIZE,
                "Offered files exceed size limit"
            );
            let mime = file_type(name);
            files.push(Source {
                file,
                stamp,
                name: name.into(),
                size,
                mime,
            });
        }
        Ok(Self { files })
    }

    pub fn check(&self, index: usize) -> anyhow::Result<&Source> {
        let file = self
            .files
            .get(index)
            .ok_or_else(|| anyhow::anyhow!("Unknown share item"))?;
        anyhow::ensure!(
            fingerprint(&file.file)? == file.stamp,
            "Source file changed during transfer"
        );
        Ok(file)
    }

    pub fn read(&self, index: usize, offset: u64) -> anyhow::Result<Vec<u8>> {
        let source = self.check(index)?;
        anyhow::ensure!(offset <= source.size, "Invalid read offset");
        let mut bytes = vec![0; (source.size - offset).min(16384) as usize];
        let mut filled = 0;
        while filled < bytes.len() {
            let count = source
                .file
                .read_at(&mut bytes[filled..], offset + filled as u64)?;
            anyhow::ensure!(count != 0, "Source file truncated");
            filled += count;
        }
        self.check(index)?;
        Ok(bytes)
    }
}
