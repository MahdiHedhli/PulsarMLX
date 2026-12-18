//! Production HTTP admission for one request per connection. No CUDA or MCP
//! dependency: tests substitute only the final application dispatch.
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::SocketAddr;
use std::time::{Duration, Instant};

pub const UPSERT: &str = "/mcp/server";
pub const DELETE: &str = "/mcp/server/delete";
pub const READ_LIMIT: Duration = Duration::from_secs(30);
const MAX_BODY: usize = 16 * 1024 * 1024;
const MAX_LINE: usize = 8192;
const MAX_HEAD: usize = 32768; // includes request line, CRLFs and final blank line
const MAX_HEADERS: usize = 100;

pub struct Policy {
    local: bool,
    hosts: Option<Vec<String>>,
}

impl Policy {
    pub fn new(bound: Option<SocketAddr>, name: &str, extra: Option<&str>) -> Self {
        // Neither a configured hostname nor a local peer on a wildcard socket
        // proves the listener is private. Unknown address fails closed.
        let local = bound.is_some_and(|a| a.ip().is_loopback());
        let explicit = extra.filter(|v| !v.trim().is_empty());
        let hosts = if bound.is_some() && !local && explicit.is_none() {
            None // public inference keeps the existing LAN/mDNS policy
        } else {
            let mut hosts = Vec::new();
            if let Some(addr) = bound {
                let port = addr.port();
                for h in ["127.0.0.1", "localhost", "[::1]", name] {
                    hosts.push(format!("{h}:{port}"));
                    if port == 80 {
                        hosts.push(h.to_owned());
                    }
                }
                hosts.push(addr.to_string());
            }
            if let Some(list) = explicit {
                hosts.extend(
                    list.split(',')
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(str::to_owned),
                );
            }
            Some(hosts)
        };
        Self { local, hosts }
    }

    pub fn admin_enabled(&self) -> bool {
        self.local
    }
    pub fn filters_hosts(&self) -> bool {
        self.hosts.is_some()
    }

    fn permits(&self, method: &str, path: &str, host: Option<&str>, origin: Option<&str>) -> bool {
        if matches!(path, UPSERT | DELETE) && !self.admin_enabled() {
            return false;
        }
        // DNS rebinding: Origin == Host alone is insufficient on loopback.
        if let (Some(hosts), Some(h)) = (&self.hosts, host) {
            if !hosts.iter().any(|v| v.eq_ignore_ascii_case(h)) {
                return false;
            }
        }
        if method == "POST" {
            if let Some(o) = origin {
                let Some((scheme, authority)) = o.split_once("://") else {
                    return false;
                };
                return (scheme.eq_ignore_ascii_case("http")
                    || scheme.eq_ignore_ascii_case("https"))
                    && host.is_some_and(|h| h.eq_ignore_ascii_case(authority));
            }
        }
        true
    }
}

type Status = &'static str;
const BAD: Status = "400 Bad Request";
const TIMEOUT: Status = "408 Request Timeout";

fn chunk<R: BufRead>(reader: &mut R, start: Instant) -> Result<&[u8], Status> {
    if start.elapsed() >= READ_LIMIT {
        return Err(TIMEOUT);
    }
    let bytes = reader.fill_buf().map_err(|e| match e.kind() {
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => TIMEOUT,
        _ => BAD,
    })?;
    if start.elapsed() >= READ_LIMIT {
        return Err(TIMEOUT);
    }
    if bytes.is_empty() {
        return Err(BAD);
    }
    Ok(bytes)
}

fn line<R: BufRead>(reader: &mut R, left: &mut usize, start: Instant) -> Result<String, Status> {
    let mut bytes = Vec::new();
    loop {
        let buf = chunk(reader, start)?;
        let end = buf.iter().position(|&b| b == b'\n');
        let n = end.map_or(buf.len(), |i| i + 1);
        if n > *left || bytes.len() + n > MAX_LINE {
            return Err(BAD);
        }
        *left -= n;
        bytes.extend_from_slice(&buf[..n]);
        reader.consume(n);
        if end.is_some() {
            break;
        }
    }
    if !bytes.ends_with(b"\r\n") {
        return Err(BAD);
    }
    bytes.truncate(bytes.len() - 2);
    if bytes.iter().any(|b| b.is_ascii_control() && *b != b'\t') {
        return Err(BAD);
    }
    String::from_utf8(bytes).map_err(|_| BAD)
}

fn token(v: &str) -> bool {
    !v.is_empty()
        && v.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b))
}

fn receive<R: Read>(input: R, policy: &Policy) -> Result<(String, String, Vec<u8>), Status> {
    let start = Instant::now();
    let mut reader = BufReader::with_capacity(MAX_LINE, input);
    let mut left = MAX_HEAD;
    let request = line(&mut reader, &mut left, start)?;
    let mut fields = request.split(' ');
    let method = fields.next().ok_or(BAD)?;
    let path = fields.next().ok_or(BAD)?;
    let version = fields.next().ok_or(BAD)?;
    if !token(method)
        || !path.starts_with('/')
        || path.contains('\t')
        || !matches!(version, "HTTP/1.0" | "HTTP/1.1")
        || fields.next().is_some()
    {
        return Err(BAD);
    }
    let (mut len, mut host, mut origin) = (None, None, None);
    for index in 0..=MAX_HEADERS {
        let header = line(&mut reader, &mut left, start)?;
        if header.is_empty() {
            break;
        }
        let (key, val) = header.split_once(':').ok_or(BAD)?;
        if index == MAX_HEADERS || !token(key) {
            return Err(BAD);
        }
        let val = val.trim_matches([' ', '\t']);
        match key.to_ascii_lowercase().as_str() {
            "content-length" => {
                if len.is_some() || val.is_empty() || !val.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(BAD);
                }
                len = Some(val.parse::<usize>().map_err(|_| BAD)?);
            }
            "transfer-encoding" => return Err(BAD),
            "host" => {
                if host.is_some()
                    || val.is_empty()
                    || !val
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b".-_[]:".contains(&b))
                {
                    return Err(BAD);
                }
                host = Some(val.to_owned());
            }
            "origin" => {
                if origin.is_some() {
                    return Err(BAD);
                }
                origin = Some(val.to_owned());
            }
            _ => {}
        }
    }
    if version == "HTTP/1.1" && host.is_none() {
        return Err(BAD);
    }
    let n = match len {
        Some(n) if n > MAX_BODY => return Err("413 Content Too Large"),
        Some(n) => n,
        None if method == "POST" => return Err("411 Length Required"),
        None => 0,
    };
    if !policy.permits(method, path, host.as_deref(), origin.as_deref()) {
        return Err("403 Forbidden");
    }

    // Only now may body bytes be consumed. Reject buffered surplus rather
    // than treating it as a second request. Never wait for EOF on success.
    if reader.buffer().len() > n {
        return Err(BAD);
    }
    let mut body = Vec::with_capacity(n);
    while body.len() < n {
        let bytes = chunk(&mut reader, start)?;
        let count = bytes.len();
        if count > n - body.len() {
            return Err(BAD);
        }
        body.extend_from_slice(bytes);
        reader.consume(count);
    }
    Ok((method.to_owned(), path.to_owned(), body))
}

/// The accept loop drops this connection after one reply, including errors.
pub fn handle_one<S, E>(
    stream: &mut S,
    policy: &Policy,
    dispatch: impl FnOnce(&mut S, &str, &str, Vec<u8>) -> Result<(), E>,
) -> Result<(), E>
where
    S: Read + Write,
    E: From<io::Error>,
{
    match receive(&mut *stream, policy) {
        Ok((method, path, body)) => dispatch(stream, &method, &path, body),
        Err(status) => {
            write!(
                stream,
                "HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            )?;
            Ok(())
        }
    }
}

#[cfg(test)]
#[path = "request_tests.rs"]
mod tests;
