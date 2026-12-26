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
const STARTUP_DEADLINE: Duration = Duration::from_secs(45);
const VERIFYING: &str = "LOCALTEST_RELAY_VERIFYING";
const READY: &str = "LOCALTEST_RELAY_READY";

// The Coder workspace is Linux. Exit instead of announcing a share if sshd
// overrides the requested loopback binding (for example, GatewayPorts=yes).
const CHECK_REMOTE: &str = r#"python3 -u -c '
import json, sys, urllib.request
from pathlib import Path
port = int(sys.argv[1])
print("LOCALTEST_RELAY_VERIFYING", flush=True)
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

pub struct Tunnel {
    child: Child,
    starting_at: Instant,
    output: Receiver<String>,
    pub ready: bool,
    verifying: bool,
    last_error: String,
}

impl Tunnel {
    pub fn start(host: &str, relay: u16, workspace_port: u16) -> Result<Self, String> {
        let destination =
            crate::ssh::Destination::parse(host).ok_or(crate::ssh::DESTINATION_HELP)?;
        Self::spawn(Self::command(destination, relay, workspace_port))
            .map_err(|error| format!("Cannot start OpenSSH: {error}"))
    }

    fn command(
        destination: crate::ssh::Destination<'_>,
        relay: u16,
        workspace_port: u16,
    ) -> Command {
        let mut ssh = Command::new(if cfg!(windows) { "ssh.exe" } else { "ssh" });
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
            "ConnectTimeout=30",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "-R",
        ])
        .arg(format!("127.0.0.1:{workspace_port}:127.0.0.1:{relay}"));
        destination.append_to(&mut ssh);
        ssh.arg(format!("{CHECK_REMOTE} {workspace_port}"));
        ssh
    }

    fn spawn(mut ssh: Command) -> io::Result<Self> {
        // Preserve the order of remote phase markers and SSH error messages.
        let (reader, writer) = io::pipe()?;
        ssh.stdin(Stdio::piped())
            .stdout(writer.try_clone()?)
            .stderr(writer);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            ssh.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let child = ssh.spawn()?;
        drop(ssh);
        Ok(Self {
            child,
            output: read_lines(reader),
            starting_at: Instant::now(),
            ready: false,
            verifying: false,
            last_error: String::new(),
        })
    }

    pub fn poll(&mut self) -> Result<(), String> {
        while let Ok(line) = self.output.try_recv() {
            self.observe(line);
        }
        match self.child.try_wait() {
            Ok(Some(status)) => {
                // The reader can still be draining when SSH exits. Do not wait
                // indefinitely for EOF if an SSH proxy inherited the pipe.
                let deadline = Instant::now() + Duration::from_millis(100);
                while let Some(remaining) = deadline.checked_duration_since(Instant::now()) {
                    let Ok(line) = self.output.recv_timeout(remaining) else {
                        break;
                    };
                    self.observe(line);
                }
                let detail = if self.last_error.is_empty() {
                    status.to_string()
                } else {
                    std::mem::take(&mut self.last_error)
                };
                if self.ready {
                    Err(format!("SSH tunnel closed: {detail}"))
                } else if self.verifying {
                    Err(format!(
                        "Relay verification failed in the workspace: {detail}"
                    ))
                } else if ssh_connection_timed_out(&detail) {
                    Err(format!(
                        "SSH connection timed out. Check that Coder can start the workspace in time. OpenSSH: {detail}"
                    ))
                } else {
                    Err(format!("Could not establish the SSH tunnel: {detail}"))
                }
            }
            Err(error) => Err(format!("Cannot monitor SSH: {error}")),
            Ok(None) if !self.ready && self.starting_at.elapsed() >= STARTUP_DEADLINE => {
                if self.verifying {
                    Err("Relay verification timed out after 45 seconds. Check that the local browser relay is still running.".into())
                } else {
                    Err("SSH did not start the workspace relay check within 45 seconds. Check the SSH address and workspace startup.".into())
                }
            }
            Ok(None) => Ok(()),
        }
    }

    fn observe(&mut self, line: String) {
        match line.as_str() {
            VERIFYING => self.verifying = true,
            READY => self.ready = true,
            _ if !line.trim().is_empty() => self.last_error = line,
            _ => {}
        }
    }
}

fn ssh_connection_timed_out(detail: &str) -> bool {
    let detail = detail.to_ascii_lowercase();
    detail.contains("timed out") || detail.contains("operation timeout")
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
    fn ssh_allows_a_slow_banner_without_weakening_forwarding() {
        let destination = crate::ssh::Destination::parse("dev.coder").unwrap();
        let command = Tunnel::command(destination, 8769, 19243);
        let args: Vec<_> = command.get_args().collect();
        assert!(args.windows(2).any(|p| p == ["-o", "ConnectTimeout=30"]));
        assert!(
            args.windows(2)
                .any(|p| p == ["-o", "ExitOnForwardFailure=yes"])
        );
        assert!(
            args.windows(2)
                .any(|p| p == ["-R", "127.0.0.1:19243:127.0.0.1:8769"])
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn slow_start_can_become_ready_and_failures_identify_their_stage() {
        fn shell(script: &str) -> Tunnel {
            let mut command = Command::new("/bin/sh");
            command.args(["-c", script]);
            Tunnel::spawn(command).unwrap()
        }
        fn wait_for(tunnel: &mut Tunnel, ready: bool) -> Result<(), String> {
            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                tunnel.poll()?;
                if ready && tunnel.ready {
                    return Ok(());
                }
                assert!(
                    Instant::now() < deadline,
                    "tunnel did not reach expected state"
                );
                thread::sleep(Duration::from_millis(5));
            }
        }

        let mut success = shell(
            "printf '%s\\n' LOCALTEST_RELAY_VERIFYING LOCALTEST_RELAY_READY; exec cat >/dev/null",
        );
        success.starting_at -= Duration::from_secs(19);
        wait_for(&mut success, true).unwrap();
        let pid = success.child.id();
        drop(success);
        assert!(!PathBuf::from(format!("/proc/{pid}")).exists());

        let mut ssh_failure =
            shell("echo 'Connection timed out during banner exchange' >&2; exit 255");
        let failure = wait_for(&mut ssh_failure, false).unwrap_err();
        assert!(failure.starts_with("SSH connection timed out."));
        assert!(failure.contains("banner exchange"));
        assert!(ssh_failure.child.try_wait().unwrap().is_some());

        let mut relay_failure = shell(
            "echo LOCALTEST_RELAY_VERIFYING; echo 'Workspace cannot reach the relay: timed out' >&2; exit 1",
        );
        assert!(
            wait_for(&mut relay_failure, false)
                .unwrap_err()
                .starts_with("Relay verification failed in the workspace:")
        );
        assert!(relay_failure.child.try_wait().unwrap().is_some());

        let mut stalled = shell("exec cat >/dev/null");
        stalled.starting_at -= Duration::from_secs(26);
        assert!(stalled.poll().is_ok());
        stalled.observe(VERIFYING.into());
        stalled.starting_at -= Duration::from_secs(19);
        assert!(
            stalled
                .poll()
                .unwrap_err()
                .starts_with("Relay verification timed out after 45 seconds.")
        );
        let pid = stalled.child.id();
        drop(stalled);
        assert!(!PathBuf::from(format!("/proc/{pid}")).exists());
    }

    #[test]
    fn parses_only_discovery_records() {
        assert_eq!(record_port("1495-19242"), Some(19242));
        for bad in ["relay.json", "0-4567", "123-0", "8-65536", "8-4-extra"] {
            assert_eq!(record_port(bad), None);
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
