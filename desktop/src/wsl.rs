use std::{
    io,
    process::{Command, Stdio},
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
};

use eframe::egui;

type Discovery = Result<Vec<String>, String>;

#[derive(Default)]
pub enum Installed {
    #[default]
    Unloaded,
    Loading(Receiver<Discovery>),
    Ready(Vec<String>),
    Failed(String),
}

impl Installed {
    pub fn refresh(&mut self, ctx: &egui::Context) {
        let (send, receive) = mpsc::sync_channel(1);
        let ctx = ctx.clone();
        *self = match thread::Builder::new().spawn(move || {
            let _ = send.send(discover());
            ctx.request_repaint();
        }) {
            Ok(_) => Self::Loading(receive),
            Err(error) => Self::Failed(format!("Could not start WSL discovery: {error}")),
        };
    }

    pub fn poll(&mut self) {
        let Self::Loading(receive) = self else {
            return;
        };
        *self = match receive.try_recv() {
            Ok(Ok(names)) => Self::Ready(names),
            Ok(Err(error)) => Self::Failed(error),
            Err(TryRecvError::Disconnected) => {
                Self::Failed("WSL discovery did not return a result.".into())
            }
            Err(TryRecvError::Empty) => return,
        };
    }
}

#[cfg(windows)]
pub fn bundled_setup() -> Option<std::path::PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let script = exe.parent()?.join("setup/scripts/setup-wsl.ps1");
    script.is_file().then_some(script)
}

#[cfg(windows)]
pub fn open_guided_setup(script: &std::path::Path, distribution: &str) -> io::Result<()> {
    use std::os::windows::process::CommandExt;

    let mut command = Command::new("powershell.exe");
    command
        .args(["-NoLogo", "-NoProfile", "-NoExit", "-File"])
        .arg(script);
    if !distribution.is_empty() {
        command.args(["-Distribution", distribution]);
    }
    let mut child = command.creation_flags(0x0000_0010).spawn()?; // CREATE_NEW_CONSOLE
    thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

#[cfg(windows)]
pub fn open_ubuntu_installer() -> io::Result<()> {
    use std::os::windows::process::CommandExt;
    let mut child = Command::new("powershell.exe")
        .args([
            "-NoProfile",
            "-Command",
            "Start-Process -Verb RunAs -FilePath powershell.exe -ArgumentList '-NoProfile -NoExit -Command wsl.exe --install --distribution Ubuntu'",
        ])
        .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
        .spawn()?;
    thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

pub fn valid_name(name: &str) -> bool {
    !name.starts_with('-') && !name.chars().any(char::is_control)
}

fn discover() -> Discovery {
    let mut command = Command::new("wsl.exe");
    command.args(["--list", "--quiet"]).stdin(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let output = command.output().map_err(|error| match error.kind() {
        io::ErrorKind::NotFound => "wsl.exe was not found on this PC.".into(),
        _ => format!("Could not start wsl.exe: {error}"),
    })?;
    if output.status.success() {
        Ok(distribution_names(&output.stdout))
    } else {
        let raw = if output.stderr.is_empty() {
            &output.stdout
        } else {
            &output.stderr
        };
        let detail = text(raw);
        let detail = detail.trim();
        if detail.is_empty() {
            Err(format!(
                "wsl.exe --list --quiet failed ({}).",
                output.status
            ))
        } else {
            Err(detail.chars().take(500).collect())
        }
    }
}

fn text(raw: &[u8]) -> String {
    // Older wsl.exe builds write UTF-16LE to pipes, often without a BOM.
    if raw.starts_with(&[0xff, 0xfe]) || raw.contains(&0) {
        let raw = raw.strip_prefix(&[0xff, 0xfe]).unwrap_or(raw);
        let units = raw
            .chunks_exact(2)
            .map(|p| u16::from_le_bytes([p[0], p[1]]));
        char::decode_utf16(units)
            .map(|r| r.unwrap_or(char::REPLACEMENT_CHARACTER))
            .collect()
    } else {
        String::from_utf8_lossy(raw)
            .trim_start_matches('\u{feff}')
            .to_owned()
    }
}

fn distribution_names(raw: &[u8]) -> Vec<String> {
    let mut names: Vec<_> = text(raw)
        .lines()
        .map(str::trim)
        .filter(|name| !name.is_empty() && valid_name(name))
        .map(str::to_owned)
        .collect();
    names.sort_unstable();
    names.dedup();
    names
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lists_exact_installed_names_from_utf8_and_both_windows_pipe_formats() {
        let list = "\r\nUbuntu-24.04\r\nDev Linux\r\n日本語\r\nUbuntu-24.04\r\n\r\n";
        let expected = ["Dev Linux", "Ubuntu-24.04", "日本語"];
        assert_eq!(distribution_names(list.as_bytes()), expected);
        let utf16: Vec<_> = list.encode_utf16().flat_map(u16::to_le_bytes).collect();
        assert_eq!(distribution_names(&utf16), expected);
        assert_eq!(
            distribution_names(&[&[0xff, 0xfe][..], &utf16].concat()),
            expected
        );
        assert!(distribution_names(&[]).is_empty());
    }

    #[test]
    fn unusable_names_are_not_offered_to_the_wsl_launcher() {
        assert_eq!(
            distribution_names(b"--install\r\ncontrol\tcharacter\r\nvalid-name\r\n"),
            ["valid-name"]
        );
    }
}
