use std::{
    env, fs, io,
    io::{BufRead, BufReader, Read},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver},
    thread,
    time::{Duration, Instant},
};

pub const DEFAULT_WORKSPACE_PORT: u16 = 19242;
const READY: &str = "LOCALTEST_RELAY_READY";

// The Coder workspace is Linux. Exit instead of announcing a share if sshd
// overrides the requested loopback binding (for example, GatewayPorts=yes).
const CHECK_REMOTE: &str = r#"python3 -u -c '
import json, sys, urllib.request
from pathlib import Path
port = int(sys.argv[1])
listeners = set()
for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
    if not table.exists():
        continue
    for line in table.read_text().splitlines()[1:]:
        fields = line.split()
        addr, bound = fields[1].split(":")
        if int(bound, 16) == port and fields[3] == "0A":
            listeners.add(addr)
if listeners != {"0100007F"}:
    sys.exit("Workspace port is not bound exclusively to IPv4 loopback; sharing refused.")
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=3) as response:
        info = json.loads(response.read(65536))
    if not isinstance(info.get("ompRelayVersion"), str):
        sys.exit("Workspace port is not an omp relay.")
except (OSError, ValueError, AttributeError) as error:
    sys.exit(f"Workspace cannot reach the relay: {error}")
print("LOCALTEST_RELAY_READY", flush=True)
sys.stdin.buffer.read()
'"#;

fn discovery_dir() -> Result<PathBuf, String> {
    let home = env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
        .ok_or("Could not find your home directory.")?;
    Ok(PathBuf::from(home)
        .join(env::var_os("PI_CONFIG_DIR").unwrap_or_else(|| ".omp".into()))
        .join("browser-relay")
        .join("endpoints"))
}

fn record_port(name: &str) -> Option<u16> {
    let (pid, port) = name.split_once('-')?;
    if pid.parse::<u32>().ok()? == 0 {
        return None;
    }
    let port = port.parse().ok()?;
    (port != 0).then_some(port)
}

fn ready(agent: &ureq::Agent, port: u16) -> bool {
    let Ok(mut response) = agent
        .get(format!("http://127.0.0.1:{port}/json/version"))
        .call()
    else {
        return false;
    };
    let result: Result<serde_json::Value, _> =
        serde_json::from_reader(response.body_mut().as_reader().take(65_536));
    result.is_ok_and(|info| {
        info["ompRelayVersion"].is_string() && info["webSocketDebuggerUrl"].is_string()
    })
}

pub fn discover() -> Result<Vec<u16>, String> {
    let directory = discovery_dir()?;
    let entries = match fs::read_dir(&directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(format!("Cannot read {}: {error}", directory.display())),
    };
    let mut ports: Vec<_> = entries
        .filter_map(Result::ok)
        .filter_map(|entry| record_port(entry.file_name().to_str()?))
        .collect();
    ports.sort_unstable();
    ports.dedup();
    let agent = probe_agent();
    ports.retain(|port| ready(&agent, *port));
    Ok(ports)
}

fn probe_agent() -> ureq::Agent {
    ureq::Agent::config_builder()
        .timeout_global(Some(Duration::from_secs(1)))
        .proxy(None)
        .max_redirects(0)
        .build()
        .into()
}

pub fn valid_host(host: &str) -> bool {
    !host.is_empty()
        && !host.starts_with('-')
        && host.bytes().all(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b'@' | b':' | b'[' | b']')
        })
}

pub struct Tunnel {
    child: Child,
    starting_at: Instant,
    stdout: Receiver<String>,
    stderr: Receiver<String>,
    pub ready: bool,
    last_error: String,
}

impl Tunnel {
    pub fn start(host: &str, relay: u16, workspace_port: u16) -> Result<Self, String> {
        if !valid_host(host) {
            return Err("Enter a valid OpenSSH host alias.".into());
        }
        let mut ssh = Command::new("ssh");
        ssh.args([
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ForwardX11=no",
            "-o",
            "ConnectTimeout=12",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "-R",
        ])
        .arg(format!("127.0.0.1:{workspace_port}:127.0.0.1:{relay}"))
        .args(["--", host])
        .arg(format!("{CHECK_REMOTE} {workspace_port}"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            ssh.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = ssh
            .spawn()
            .map_err(|error| format!("Cannot start OpenSSH: {error}"))?;
        let stdout = read_lines(child.stdout.take().expect("piped stdout"));
        let stderr = read_lines(child.stderr.take().expect("piped stderr"));
        Ok(Self {
            child,
            stdout,
            stderr,
            starting_at: Instant::now(),
            ready: false,
            last_error: String::new(),
        })
    }

    pub fn poll(&mut self) -> Result<(), String> {
        for line in self.stdout.try_iter() {
            if line == READY {
                self.ready = true;
            }
        }
        for line in self.stderr.try_iter() {
            if !line.trim().is_empty() {
                self.last_error = line;
            }
        }
        match self.child.try_wait() {
            Ok(Some(status)) => {
                let mut detail = self.stderr.try_iter().last().unwrap_or_else(|| self.last_error.clone());
                if detail.trim().is_empty() {
                    detail = format!("SSH connection closed ({status}).");
                }
                Err(detail)
            }
            Err(error) => Err(format!("Cannot monitor SSH: {error}")),
            Ok(None) if !self.ready && self.starting_at.elapsed() >= Duration::from_secs(25) => {
                Err("SSH did not verify the share within 25 seconds. Check the alias and workspace connection.".into())
            }
            Ok(None) => Ok(()),
        }
    }
}

impl Drop for Tunnel {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn read_lines(pipe: impl Read + Send + 'static) -> Receiver<String> {
    let (send, receive) = mpsc::sync_channel(32);
    thread::spawn(move || {
        for line in BufReader::new(pipe).lines().map_while(Result::ok) {
            if send.send(line.chars().take(500).collect()).is_err() {
                break;
            }
        }
    });
    receive
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{io::Write, net::TcpListener};

    #[test]
    fn parses_only_discovery_records_and_safe_ssh_aliases() {
        assert_eq!(record_port("1495-19242"), Some(19242));
        for bad in ["relay.json", "0-4567", "123-0", "8-65536", "8-4-extra"] {
            assert_eq!(record_port(bad), None);
        }
        assert!(valid_host("user@workspace.coder"));
        for bad in [
            "",
            "-oProxyCommand=foo",
            "host\nother",
            "host;other",
            "host other",
        ] {
            assert!(!valid_host(bad));
        }
    }

    #[test]
    fn probe_requires_ready_omp_not_just_any_cdp_endpoint() {
        for (status, body, expected) in [
            (
                200,
                r#"{"ompRelayVersion":"1","webSocketDebuggerUrl":"ws://localhost"}"#,
                true,
            ),
            (200, r#"{"webSocketDebuggerUrl":"ws://localhost"}"#, false),
            (
                503,
                r#"{"ompRelayVersion":"1","webSocketDebuggerUrl":"ws://localhost"}"#,
                false,
            ),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            let server = thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(1)))
                    .unwrap();
                let mut reader = BufReader::new(&stream);
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                }
                write!(stream, "HTTP/1.1 {status} Test\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
            });
            assert_eq!(ready(&probe_agent(), port), expected);
            server.join().unwrap();
        }
    }
}
