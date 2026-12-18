//! Pure-Rust HTTPS client via ureq (no native libcurl dependency).
use std::time::Duration;

pub struct Response {
    pub status: u16,
    pub body: Vec<u8>,
    pub set_cookies: Vec<String>,
}

impl Response {
    pub fn cookies(&self) -> Vec<(String, String)> {
        self.set_cookies
            .iter()
            .filter_map(|value| {
                let cookie = value.trim().split(';').next()?;
                let (name, val) = cookie.split_once('=')?;
                Some((name.trim().to_owned(), val.trim().to_owned()))
            })
            .collect()
    }
}

pub fn request(
    url: &str,
    body: Option<&[u8]>,
    headers: &[(&str, &str)],
    timeout_secs: u32,
) -> anyhow::Result<Response> {
    let parsed = url::Url::parse(url).map_err(|_| anyhow::anyhow!("Invalid HTTPS URL"))?;
    anyhow::ensure!(
        parsed.scheme() == "https" && parsed.username().is_empty() && parsed.password().is_none(),
        "HTTPS required"
    );

    let agent = ureq::AgentBuilder::new()
        .timeout(Duration::from_secs(u64::from(timeout_secs.clamp(1, 60))))
        .redirects(0)
        .build();

    let mut req = if body.is_some() {
        agent.post(url)
    } else {
        agent.get(url)
    };
    for (k, v) in headers {
        req = req.set(k, v);
    }

    let resp = match body {
        Some(b) => req.send_bytes(b),
        None => req.call(),
    };

    let resp = match resp {
        Ok(r) => r,
        Err(ureq::Error::Status(_code, r)) => r,
        Err(e) => return Err(anyhow::anyhow!("HTTPS request failed: {e}")),
    };

    let status = resp.status();
    let set_cookies: Vec<String> = resp
        .all("set-cookie")
        .into_iter()
        .map(str::to_owned)
        .collect();

    use std::io::Read;
    let mut out = Vec::new();
    resp.into_reader().take(2 * 1024 * 1024).read_to_end(&mut out)?;

    Ok(Response {
        status,
        body: out,
        set_cookies,
    })
}
