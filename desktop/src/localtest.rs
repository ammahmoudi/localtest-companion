use std::{
    env,
    io::{self, PipeReader, Read, Write},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
};

use eframe::egui;

use crate::ssh::{DESTINATION_HELP, Destination};

const OUTPUT_LIMIT: usize = 256 * 1024;
const OUTPUT_HEAD: usize = 4 * 1024;
const OMITTED: &str = "\n[Middle of command output omitted]\n";

// The caller passes a fixed CLI name as $0. User data is always in $@.
const LAUNCHER: &str = r#"if command -v "$0" >/dev/null 2>&1; then exec "$0" "$@"; fi
if [ -x "$HOME/.local/bin/$0" ]; then exec "$HOME/.local/bin/$0" "$@"; fi
printf '%s\n' "$0 was not found on PATH or in ~/.local/bin." >&2
if [ "$0" = localtest ]; then
    printf '%s\n' 'Make the existing localtest executable available on this Linux system, or choose another backend.' >&2
fi
exit 127"#;

#[derive(Clone)]
pub enum Target {
    Local,
    Wsl(String),
    Coder(String),
    RemoteLinux(String),
}

pub struct Outcome {
    pub success: bool,
    pub output: String,
}

#[derive(Default)]
pub struct Runner {
    pending: Option<Receiver<Outcome>>,
}

impl Runner {
    pub fn start(
        &mut self,
        ctx: &egui::Context,
        target: Target,
        args: Vec<String>,
    ) -> Result<(), String> {
        validate_target(&target)?;
        self.start_worker(ctx, move || run(target, &args))
    }

    pub fn setup(
        &mut self,
        ctx: &egui::Context,
        runtime: Target,
        coder: String,
    ) -> Result<(), String> {
        validate_target(&runtime)?;
        if Destination::parse(&coder).is_none() {
            return Err(DESTINATION_HELP.into());
        }
        self.start_worker(ctx, move || setup_pair(runtime, &coder))
    }

    fn start_worker(
        &mut self,
        ctx: &egui::Context,
        work: impl FnOnce() -> Outcome + Send + 'static,
    ) -> Result<(), String> {
        if self.busy() {
            return Err("Wait for the current Localtest command to finish.".into());
        }
        let (sender, receiver) = mpsc::sync_channel(1);
        let ctx = ctx.clone();
        thread::Builder::new()
            .spawn(move || {
                let _ = sender.send(work());
                ctx.request_repaint();
            })
            .map_err(|error| format!("Cannot start the Localtest background task: {error}"))?;
        self.pending = Some(receiver);
        Ok(())
    }

    pub fn poll(&mut self) -> Option<Outcome> {
        let outcome = match self.pending.as_ref()?.try_recv() {
            Ok(outcome) => outcome,
            Err(TryRecvError::Empty) => return None,
            Err(TryRecvError::Disconnected) => Outcome {
                success: false,
                output: "The Localtest background task ended without a result.".into(),
            },
        };
        self.pending = None;
        Some(outcome)
    }

    pub fn busy(&self) -> bool {
        self.pending.is_some()
    }
}

fn validate_target(target: &Target) -> Result<(), String> {
    match target {
        Target::Local if !cfg!(target_os = "linux") => {
            return Err("Native Localtest needs Linux. On Windows, select WSL.".into());
        }
        Target::Wsl(_) if !cfg!(windows) => {
            return Err("The WSL target is available on Windows only.".into());
        }
        Target::Wsl(distro) if !crate::wsl::valid_name(distro) => {
            return Err("Enter a WSL distribution name, or leave it empty for the default.".into());
        }
        Target::Coder(host) | Target::RemoteLinux(host) if Destination::parse(host).is_none() => {
            return Err(DESTINATION_HELP.into());
        }
        _ => {}
    }

    Ok(())
}

pub fn project_name(value: &str) -> bool {
    let mut bytes = value.bytes();
    value.len() <= 40
        && bytes.next().is_some_and(|b| b.is_ascii_lowercase())
        && bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

pub fn path_absolute(value: &str) -> bool {
    value.starts_with('/') && no_controls(value)
}

pub fn path_relative(value: &str) -> bool {
    !value.is_empty()
        && !value.starts_with('/')
        && no_controls(value)
        && value.split('/').all(|component| component != "..")
}

fn no_controls(value: &str) -> bool {
    !value.chars().any(char::is_control)
}

fn run(target: Target, args: &[String]) -> Outcome {
    let probe_windows = cfg!(windows)
        && matches!(&target, Target::Wsl(_))
        && matches!(args, [cmd, op, ..] if cmd == "runtime" && op == "health");
    let (spawned, label, missing_hint) = match target {
        Target::Local => (
            spawn_local(args),
            "localtest",
            "Install the Linux companion with companion/install.sh.",
        ),
        Target::Wsl(distro) => (
            spawn_wsl(&distro, args),
            "WSL localtest via wsl.exe",
            "Check that WSL is available on Windows, or choose another backend.",
        ),
        Target::Coder(host) => (
            spawn_ssh(&host, SshCli::Coder, args),
            "Coder localtest-remote via OpenSSH",
            "Install the native OpenSSH client and add it to PATH.",
        ),
        Target::RemoteLinux(host) => (
            spawn_ssh(&host, SshCli::Localtest, args),
            "Remote Linux localtest via OpenSSH",
            "Make the native OpenSSH client available on PATH, or choose another backend.",
        ),
    };
    let mut outcome = collect(spawned, label, missing_hint);
    if probe_windows {
        windows_health(&mut outcome.output);
    }
    outcome
}

// Windows can probe loopback directly even when WSL cannot launch Windows executables.
fn windows_health(output: &mut String) {
    use std::net::{Ipv4Addr, SocketAddr, TcpStream};
    use std::time::Duration;

    let Ok(mut report) = serde_json::from_str::<serde_json::Value>(output) else {
        return;
    };
    let Some(services) = report.get_mut("services").and_then(|v| v.as_object_mut()) else {
        return;
    };
    for service in services.values_mut() {
        let Some(port) = service["port"].as_u64().and_then(|n| u16::try_from(n).ok()) else {
            continue;
        };
        let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
        let state = match TcpStream::connect_timeout(&addr, Duration::from_secs(1)) {
            Ok(_) => "open",
            Err(e) if e.kind() == io::ErrorKind::ConnectionRefused => "closed",
            Err(_) => "unknown",
        };
        service["windows_tcp"] = state.into();
    }
    if let Ok(rendered) = serde_json::to_string_pretty(&report) {
        *output = rendered;
    }
}

fn collect(spawned: io::Result<(Child, PipeReader)>, label: &str, missing_hint: &str) -> Outcome {
    let (mut child, mut pipe) = match spawned {
        Ok(process) => process,
        Err(error) => {
            let mut output = format!("Cannot start {label}: {error}");
            if error.kind() == io::ErrorKind::NotFound {
                append_message(&mut output, missing_hint);
            }
            return Outcome {
                success: false,
                output,
            };
        }
    };

    let mut capture = Capture::default();
    let read = capture.read(&mut pipe);
    drop(pipe);
    let status = child.wait();
    let mut output = capture.into_text();
    if let Err(error) = &read {
        append_message(
            &mut output,
            &format!("Could not read {label} output: {error}"),
        );
    }
    let success = match status {
        Ok(status) if status.success() => read.is_ok(),
        Ok(status) => {
            append_message(&mut output, &format!("{label} failed ({status})."));
            false
        }
        Err(error) => {
            append_message(&mut output, &format!("Could not wait for {label}: {error}"));
            false
        }
    };
    Outcome { success, output }
}

fn spawn_local(args: &[String]) -> io::Result<(Child, PipeReader)> {
    let mut command = Command::new("localtest");
    command.args(args);
    match spawn(command) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            let Some(home) = env::var_os("HOME").filter(|home| !home.is_empty()) else {
                return Err(error);
            };
            let mut command = Command::new(PathBuf::from(home).join(".local/bin/localtest"));
            command.args(args);
            spawn(command)
        }
        result => result,
    }
}

fn spawn_wsl(distro: &str, args: &[String]) -> io::Result<(Child, PipeReader)> {
    spawn(wsl_command(distro, args))
}

fn wsl_base(distro: &str) -> Command {
    let mut command = Command::new("wsl.exe");
    if !distro.is_empty() {
        command.args(["--distribution", distro]);
    }
    command.env("WSL_UTF8", "1");
    command
}

fn wsl_command(distro: &str, args: &[String]) -> Command {
    let mut command = wsl_base(distro);
    command
        .args(["--exec", "/bin/sh", "-c", LAUNCHER, "localtest"])
        .args(args);
    command
}

enum SshCli {
    Coder,
    Localtest,
}

fn ssh_base(host: &str) -> io::Result<Command> {
    let mut command = Command::new(if cfg!(windows) { "ssh.exe" } else { "ssh" });
    command
        .arg("-T")
        .args(["-o", "BatchMode=yes"])
        .args(["-o", "ConnectTimeout=12"])
        .args(["-o", "ServerAliveInterval=15"])
        .args(["-o", "ServerAliveCountMax=2"])
        .args(["-o", "ClearAllForwardings=yes"])
        .args(["-o", "ForwardAgent=no"])
        .args(["-o", "ForwardX11=no"])
        .args(["-o", "ControlMaster=no"])
        .args(["-o", "ControlPath=none"]);
    let destination = Destination::parse(host)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, DESTINATION_HELP))?;
    destination.append_to(&mut command);
    Ok(command)
}

fn spawn_ssh(host: &str, cli: SshCli, args: &[String]) -> io::Result<(Child, PipeReader)> {
    let mut command = ssh_base(host)?;
    command.arg(remote_command(cli, args));
    spawn(command)
}

fn remote_command(cli: SshCli, args: &[String]) -> String {
    // OpenSSH sends a command string, not an argv. Rebuild argv in the remote shell.
    let mut command = String::from("/bin/sh -c ");
    quote_arg(&mut command, LAUNCHER);
    command.push_str(match cli {
        SshCli::Coder => " localtest-remote",
        SshCli::Localtest => " localtest",
    });
    for arg in args {
        command.push(' ');
        quote_arg(&mut command, arg);
    }
    command
}

fn quote_arg(command: &mut String, arg: &str) {
    command.push('\'');
    for (index, part) in arg.split('\'').enumerate() {
        if index != 0 {
            command.push_str("'\\''");
        }
        command.push_str(part);
    }
    command.push('\'');
}

fn setup_pair(runtime: Target, coder: &str) -> Outcome {
    let mut companion = install(
        runtime,
        "companion",
        serde_json::json!({
            "companion/install.py": include_str!("../../companion/install.py"),
            "companion/localtest.py": include_str!("../../companion/localtest.py"),
            "companion/replica_cli.py": include_str!("../../companion/replica_cli.py"),
            "companion/replica_policy.py": include_str!("../../companion/replica_policy.py"),
            "companion/replica_runtime.py": include_str!("../../companion/replica_runtime.py"),
            "companion/replica_files.py": include_str!("../../companion/replica_files.py"),
            "companion/replica_db.py": include_str!("../../companion/replica_db.py"),
            "companion/replica_env.py": include_str!("../../companion/replica_env.py"),
            "companion/replica_storage.py": include_str!("../../companion/replica_storage.py"),
            "companion/bridge_worker.py": include_str!("../../companion/bridge_worker.py"),
            "companion/remote.py": include_str!("../../companion/remote.py"),
            "companion/README.md": include_str!("../../companion/README.md"),
            "companion/AGENT_GUIDE.md": include_str!("../../companion/AGENT_GUIDE.md"),
        }),
    );
    if !companion.success {
        append_message(
            &mut companion.output,
            "Coder broker setup was not started. Fix the Linux runtime and retry.",
        );
        return companion;
    }
    let broker = install(
        Target::Coder(coder.to_owned()),
        "broker",
        serde_json::json!({
            "scripts/install-broker.sh": include_str!("../../scripts/install-broker.sh"),
            "companion/remote.py": include_str!("../../companion/remote.py"),
            "skills/localtest-companion/SKILL.md": include_str!("../../skills/localtest-companion/SKILL.md"),
        }),
    );
    append_message(&mut companion.output, &broker.output);
    companion.success = broker.success;
    if broker.success {
        append_message(
            &mut companion.output,
            "Ready to register a project. Enable its bridge separately to allow Coder jobs.",
        );
    }
    companion
}

fn install(target: Target, kind: &str, files: serde_json::Value) -> Outcome {
    let script = include_str!("setup.py");
    let command = match target {
        Target::Local => {
            let mut command = Command::new("python3");
            command.args(["-c", script, kind]);
            Ok(command)
        }
        Target::Wsl(distro) => {
            let mut command = wsl_base(&distro);
            command.args(["--exec", "python3", "-c", script, kind]);
            Ok(command)
        }
        Target::Coder(host) | Target::RemoteLinux(host) => ssh_base(&host).map(|mut command| {
            let mut remote = String::from("python3 -c ");
            quote_arg(&mut remote, script);
            remote.push(' ');
            quote_arg(&mut remote, kind);
            command.arg(remote);
            command
        }),
    };
    let spawned =
        command.and_then(|command| spawn_with_input(command, Some(files.to_string().into_bytes())));
    let label = if kind == "companion" {
        "Linux companion setup"
    } else {
        "Coder broker setup"
    };
    collect(
        spawned,
        label,
        "Check that Python 3 and the selected transport are available.",
    )
}

fn spawn(command: Command) -> io::Result<(Child, PipeReader)> {
    spawn_with_input(command, None)
}

fn spawn_with_input(
    mut command: Command,
    input: Option<Vec<u8>>,
) -> io::Result<(Child, PipeReader)> {
    // One pipe drains both streams while retaining the broker's early job ID.
    let (reader, writer) = io::pipe()?;
    command
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(writer.try_clone()?)
        .stderr(writer);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = command.spawn()?;
    if let Some(payload) = input {
        let mut stdin = child.stdin.take().expect("piped installer input");
        thread::spawn(move || {
            let _ = stdin.write_all(&payload);
        });
    }
    // Dropping Command closes our write handles before the caller waits for EOF.
    Ok((child, reader))
}

fn append_message(output: &mut String, message: &str) {
    if !output.is_empty() && !output.ends_with('\n') {
        output.push('\n');
    }
    output.push_str(message);
}

#[derive(Default)]
struct Capture {
    bytes: Vec<u8>,
    // When truncated, the bytes after the preserved head form a ring buffer.
    next_tail: Option<usize>,
}

impl Capture {
    fn read(&mut self, reader: &mut impl Read) -> io::Result<()> {
        let mut buf = [0; 8192];
        loop {
            match reader.read(&mut buf) {
                Ok(0) => return Ok(()),
                Ok(count) => self.push(&buf[..count]),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(error),
            }
        }
    }

    fn push(&mut self, bytes: &[u8]) {
        let room = (OUTPUT_LIMIT - self.bytes.len()).min(bytes.len());
        self.bytes.extend_from_slice(&bytes[..room]);
        let overflow = &bytes[room..];
        if overflow.is_empty() {
            return;
        }

        let tail = &mut self.bytes[OUTPUT_HEAD..];
        if overflow.len() >= tail.len() {
            let skip = overflow.len() - tail.len();
            tail.copy_from_slice(&overflow[skip..]);
            self.next_tail = Some(0);
        } else {
            let next = self.next_tail.unwrap_or(0);
            let (before, after) = tail.split_at_mut(next);
            let first = after.len().min(overflow.len());
            after[..first].copy_from_slice(&overflow[..first]);
            before[..overflow.len() - first].copy_from_slice(&overflow[first..]);
            self.next_tail = Some((next + overflow.len()) % tail.len());
        }
    }

    fn into_text(mut self) -> String {
        let Some(next) = self.next_tail else {
            return match String::from_utf8(self.bytes) {
                Ok(text) => text,
                Err(error) => String::from_utf8_lossy(error.as_bytes()).into_owned(),
            };
        };
        let (head, tail) = self.bytes.split_at_mut(OUTPUT_HEAD);
        tail.rotate_left(next);
        let head = String::from_utf8_lossy(head);
        let tail = String::from_utf8_lossy(tail);
        let mut output = String::with_capacity(head.len() + OMITTED.len() + tail.len());
        output.push_str(&head);
        output.push_str(OMITTED);
        output.push_str(&tail);
        output
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn windows_loopback_does_not_override_linux_readiness() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let mut report = serde_json::json!({
            "services": {"app": {"port": port, "ready": false, "windows_tcp": "unknown"}}
        })
        .to_string();
        windows_health(&mut report);
        let data: serde_json::Value = serde_json::from_str(&report).unwrap();
        assert_eq!(data["services"]["app"]["windows_tcp"], "open");
        assert_eq!(data["services"]["app"]["ready"], false);
    }

    #[test]
    fn ssh_quotes_each_argument_as_a_single_posix_word() {
        for (arg, expected) in [
            ("", "''"),
            ("space and\ttab", "'space and\ttab'"),
            ("'", "''\\'''"),
            ("a''b", "'a'\\'''\\''b'"),
            (
                "--flag=\"$HOME\"; \\path\n$(literal)",
                "'--flag=\"$HOME\"; \\path\n$(literal)'",
            ),
        ] {
            let mut actual = String::new();
            quote_arg(&mut actual, arg);
            assert_eq!(actual, expected);
        }
    }

    #[cfg(unix)]
    #[test]
    fn ssh_launcher_selects_fixed_cli_and_preserves_argv() {
        use std::{fs, os::unix::fs::PermissionsExt};

        struct TestBin(PathBuf);
        impl Drop for TestBin {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }

        let dir = env::temp_dir().join(format!("localtest-ssh-launcher-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let dir = TestBin(dir);
        for name in ["localtest", "localtest-remote"] {
            let path = dir.0.join(name);
            fs::write(&path, "#!/bin/sh\nprintf '%s\\000' \"${0##*/}\" \"$@\"\n").unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        }

        let args = [
            "",
            "two words",
            "a'b",
            "$(printf injected); *",
            "line\nbreak",
        ]
        .map(str::to_owned);
        for (cli, name) in [
            (SshCli::Localtest, "localtest"),
            (SshCli::Coder, "localtest-remote"),
        ] {
            let outcome = Command::new("/bin/sh")
                .args(["-c", &remote_command(cli, &args)])
                .env_clear()
                .env("PATH", &dir.0)
                .env("HOME", &dir.0)
                .output()
                .unwrap();
            assert!(outcome.status.success(), "{:?}", outcome.stderr);
            let mut expected = Vec::new();
            for word in std::iter::once(name).chain(args.iter().map(String::as_str)) {
                expected.extend_from_slice(word.as_bytes());
                expected.push(0);
            }
            assert_eq!(outcome.stdout, expected);
        }
    }

    #[test]
    fn wsl_project_commands_keep_the_selected_distribution_as_one_argument() {
        let request = ["status".to_owned()];
        let named = wsl_command("Dev Linux", &request);
        let default = wsl_command("", &request);
        let default_args = default.get_args().collect::<Vec<_>>();
        let named_args = named.get_args().collect::<Vec<_>>();
        assert_eq!(&named_args[..2], ["--distribution", "Dev Linux"]);
        assert_eq!(&named_args[2..], default_args);
        assert_eq!(default_args.first().unwrap(), &"--exec");
        assert_eq!(default_args.last().unwrap(), &"status");
    }

    #[test]
    fn project_names_follow_cli_limits() {
        assert!(project_name("a"));
        assert!(project_name("demo-2"));
        assert!(project_name(&"a".repeat(40)));
        assert!(!project_name(&"a".repeat(41)));
        for bad in ["", "-app", "3app", "App", "a_b", "a/b", "á", "app\n"] {
            assert!(!project_name(bad), "accepted {bad:?}");
        }
    }

    #[test]
    fn paths_are_linux_paths_with_no_relative_traversal() {
        assert!(path_absolute("/home/coder/My Workspace"));
        assert!(path_relative("."));
        assert!(path_relative("./named directory/version..2"));
        for bad in ["", "relative", "~/src", "C:/src", "/a\0b", "/a\nb"] {
            assert!(!path_absolute(bad), "accepted {bad:?}");
        }
        for bad in ["", "/etc", "..", "./../app", "app/..", "a/../b", "a\rb"] {
            assert!(!path_relative(bad), "accepted {bad:?}");
        }
    }

    #[test]
    fn output_keeps_job_id_and_final_lines_after_overflow() {
        let mut capture = Capture::default();
        let id = "Ubuntu job 1a2b: demo/test\n";
        let head = format!("{id}{}", "h".repeat(OUTPUT_HEAD - id.len()));
        let tail_len = OUTPUT_LIMIT - OUTPUT_HEAD;
        capture.push(head.as_bytes());
        capture.push(&vec![b'a'; tail_len + 9]);
        capture.push(&vec![b'b'; tail_len - 10]);
        capture.push(b"end of command\n");

        let output = capture.into_text();
        assert_eq!(
            output,
            format!(
                "{head}{OMITTED}{}end of command\n",
                "b".repeat(tail_len - 15)
            ),
        );
    }

    #[test]
    fn exact_limit_keeps_unsplit_utf8_without_an_omission_marker() {
        let mut capture = Capture::default();
        let expected = format!(
            "{}é{}",
            "h".repeat(OUTPUT_HEAD - 1),
            "t".repeat(OUTPUT_LIMIT - OUTPUT_HEAD - 1)
        );
        capture.push(&expected.as_bytes()[..OUTPUT_HEAD]);
        capture.push(&expected.as_bytes()[OUTPUT_HEAD..]);
        assert_eq!(capture.into_text(), expected);
    }
}
