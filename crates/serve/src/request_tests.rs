//! Inert duplex stream. The first read ends exactly at the header boundary.
//! Forbidden requests only supply headers and panic on any body read.
use super::*;
use std::io::Cursor;

const LOCAL: &str = "127.0.0.1:11435";
const CHAT: &str = "/v1/chat/completions";
const HOST: &str = "Host: localhost:11435\r\n";

fn policy(addr: &str) -> Policy {
    Policy::new(addr.parse().ok(), "localhost", None)
}

enum Payload {
    Poison,
    Bytes(usize),
    Slow,
}

struct Client {
    head: Cursor<Vec<u8>>,
    payload: Payload,
    read: usize,
    reply: Vec<u8>,
}

impl Read for Client {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.head.read(buf)?;
        if n != 0 {
            return Ok(n);
        }
        match self.payload {
            Payload::Poison => panic!("attempted body read before admission"),
            Payload::Slow => Err(io::ErrorKind::TimedOut.into()),
            Payload::Bytes(count) => {
                let n = (count - self.read).min(buf.len());
                buf[..n].fill(b'x');
                self.read += n;
                Ok(n)
            }
        }
    }
}

impl Write for Client {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.reply.write(buf)
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn check(policy: &Policy, head: String, payload: Payload, status: u16, read: usize) {
    let mut client = Client {
        head: Cursor::new(head.into_bytes()),
        payload,
        read: 0,
        reply: Vec::new(),
    };
    let (mut handlers, mut spawns, mut deletes) = (0, 0, 0);
    let request = std::str::from_utf8(client.head.get_ref())
        .unwrap()
        .lines()
        .next()
        .unwrap();
    let path = request.split(' ').nth(1).unwrap().to_owned();
    handle_one(
        &mut client,
        policy,
        |stream, method, route, bytes| -> io::Result<()> {
            handlers += 1;
            assert_eq!(route, path);
            assert_eq!(bytes.len(), read);
            assert!(bytes.iter().all(|&b| b == b'x'));
            match (method, route) {
                ("POST", UPSERT) => spawns += 1,
                ("POST", DELETE) => deletes += 1,
                _ => {}
            }
            stream.write_all(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        },
    )
    .unwrap();
    let response = std::str::from_utf8(&client.reply).unwrap();
    assert!(
        response.starts_with(&format!("HTTP/1.1 {status} ")),
        "{response}"
    );
    assert!(response.ends_with("\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"));
    assert_eq!(client.read, read);
    assert_eq!(handlers, usize::from(status == 200));
    assert_eq!(spawns, usize::from(status == 200 && path == UPSERT));
    assert_eq!(deletes, usize::from(status == 200 && path == DELETE));
    println!("local={} route={} status={status} read={read} handlers={handlers} upsert={spawns} delete={deletes}",policy.admin_enabled(), &path[..path.len().min(32)]);
}

fn post(path: &str, headers: &str) -> String {
    format!("POST {path} HTTP/1.1\r\n{headers}\r\n")
}

#[test]
fn zero_exact_cap_and_over_cap() {
    for n in [0, MAX_BODY, MAX_BODY + 1] {
        let head = post(CHAT, &format!("{HOST}Content-Length: {n}\r\n"));
        if n > MAX_BODY {
            check(&policy(LOCAL), head, Payload::Poison, 413, 0);
        } else {
            check(&policy(LOCAL), head, Payload::Bytes(n), 200, n);
        }
    }
}

#[test]
fn reject_ambiguous_framing_before_read() {
    check(&policy(LOCAL), post(CHAT, HOST), Payload::Poison, 411, 0);
    for frame in [
        "Content-Length:",
        "Content-Length: -1",
        "Content-Length: +1",
        "Content-Length: 1.0",
        "Content-Length: 18446744073709551616",
        "Content-Length: 1, 1",
        "Content-Length: 1\r\ncOnTent-Length: 1",
        "Content-Length: 1\r\nContent-Length: 2",
        "Transfer-Encoding: chunked",
        "Content-Length: 1\r\nTransfer-Encoding: identity",
        "Transfer-Encoding: chunked\r\nContent-Length: 16777217",
        "Content-Length : 1",
        "Content-Length: 1\r\n folded",
        "Content-Length: 1\r\nHOST: evil.test",
        "Origin: null\r\nOrigin: http://localhost:11435\r\nContent-Length: 1",
    ] {
        check(
            &policy(LOCAL),
            post(UPSERT, &format!("{HOST}{frame}\r\n")),
            Payload::Poison,
            400,
            0,
        );
    }
}

#[test]
fn bounded_lines_header_count_and_total() {
    for head in [
        format!("GET /{} HTTP/1.1\r\n{HOST}\r\n", "x".repeat(MAX_LINE)),
        post(CHAT, &format!("{HOST}X: {}\r\n", "x".repeat(MAX_LINE))),
        post(CHAT, &format!("{HOST}{}", "X: 1\r\n".repeat(MAX_HEADERS))),
        post(
            CHAT,
            &format!("{HOST}{}", format!("X: {}\r\n", "x".repeat(7000)).repeat(5)),
        ),
        "GET / HTTP/1.1\n\n".into(),
        "GET / HTTP/1.1\r\n\r\n".into(),
    ] {
        check(&policy(LOCAL), head, Payload::Poison, 400, 0);
    }
}

#[test]
fn administrative_routes_require_actual_loopback_listener() {
    for path in [UPSERT, DELETE] {
        for addr in [
            "0.0.0.0:11435",
            "[::]:11435",
            "192.0.2.5:11435",
            "[2001:db8::5]:11435",
            "unknown",
            "127.evil.test:11435",
        ] {
            for extra in ["","Origin: http://localhost:11435\r\n",
                "X-Forwarded-For: 127.0.0.1\r\nForwarded: for=::1\r\nAuthorization: Bearer inert\r\n"] {
                check(&policy(addr), post(path,&format!("{HOST}{extra}Content-Length: 1\r\n")),Payload::Poison,403,0);
            }
        }
        for addr in [LOCAL, "127.0.0.53:11435", "[::1]:11435"] {
            for extra in ["", "Origin: http://localhost:11435\r\n"] {
                check(
                    &policy(addr),
                    post(path, &format!("{HOST}{extra}Content-Length: 1\r\n")),
                    Payload::Bytes(1),
                    200,
                    1,
                );
            }
        }
    }
}

#[test]
fn host_rebinding_and_origin() {
    for headers in [
        "Host: evil.test\r\nOrigin: http://evil.test",
        "Host: localhost:9999",
        "Host: 127.evil.test:11435",
        "Host: localhost:11435\r\nOrigin: null",
        "Host: localhost:11435\r\nOrigin: https://evil.test",
        "Host: localhost:11435\r\nOrigin: http://localhost:9999",
        "Host: localhost:11435\r\nOrigin: http://",
    ] {
        check(
            &policy(LOCAL),
            post(CHAT, &format!("{headers}\r\nContent-Length: 1\r\n")),
            Payload::Poison,
            403,
            0,
        );
    }
    check(
        &policy(LOCAL),
        "GET / HTTP/1.0\r\n\r\n".into(),
        Payload::Poison,
        200,
        0,
    );
    let net = policy("0.0.0.0:11435");
    assert!(!net.filters_hosts());
    let head = post(CHAT, "Host: desktop.local:11435\r\nContent-Length: 1\r\n");
    check(&net, head.clone(), Payload::Bytes(1), 200, 1);
    let pinned = Policy::new(
        Some("0.0.0.0:11435".parse().unwrap()),
        "0.0.0.0",
        Some("box.test"),
    );
    assert!(pinned.filters_hosts());
    check(&pinned, head, Payload::Poison, 403, 0);
    check(
        &pinned,
        post(
            CHAT,
            "Host: BOX.test\r\nOrigin: https://box.test\r\nContent-Length: 1\r\n",
        ),
        Payload::Bytes(1),
        200,
        1,
    );
}

#[test]
fn truncated_timeout_surplus_then_valid() {
    let head = post(UPSERT, &format!("{HOST}Content-Length: 3\r\n"));
    check(&policy(LOCAL), head.clone(), Payload::Bytes(2), 400, 2);
    check(&policy(LOCAL), head.clone(), Payload::Slow, 408, 0);
    check(&policy(LOCAL), head.clone(), Payload::Bytes(4), 400, 4);
    check(
        &policy(LOCAL),
        head.clone() + "xxxGET / HTTP/1.1\r\n\r\n",
        Payload::Poison,
        400,
        0,
    );
    check(&policy(LOCAL), head, Payload::Bytes(3), 200, 3);
}

#[cfg(unix)]
#[test]
fn real_stream_rejection_closes_and_next_connection_works() {
    use std::os::unix::net::UnixStream;
    for (addr, expected) in [("0.0.0.0:11435", 403), (LOCAL, 200)] {
        let (mut peer, mut server) = UnixStream::pair().unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        peer.write_all(post(DELETE, &format!("{HOST}Content-Length: 0\r\n")).as_bytes())
            .unwrap();
        let mut calls = 0;
        handle_one(&mut server, &policy(addr), |s, _, _, _| -> io::Result<()> {
            calls += 1;
            s.write_all(b"HTTP/1.1 200 OK\r\n\r\n")
        })
        .unwrap();
        drop(server);
        let mut reply = String::new();
        peer.read_to_string(&mut reply).unwrap();
        assert!(reply.starts_with(&format!("HTTP/1.1 {expected} ")));
        assert_eq!(calls, usize::from(expected == 200));
    }
}
