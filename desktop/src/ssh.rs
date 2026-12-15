use std::{
    collections::{BTreeSet, HashSet},
    fs,
    net::Ipv6Addr,
    path::{Path, PathBuf},
    process::Command,
};

use eframe::egui::{self, RichText};

use crate::style;

pub const DESTINATION_HELP: &str = "Enter an SSH alias, hostname, IP address, or user@host:port.";
pub const MIRROR_HELP: &str =
    "Enter an SSH destination. For IPv6, use an SSH alias in the mirror runtime.";

#[derive(Debug, PartialEq, Eq)]
pub struct Destination<'a> {
    user: Option<&'a str>,
    host: &'a str,
    port: Option<u16>,
}

pub fn bare_host(host: &str) -> bool {
    !host.is_empty()
        && !host.starts_with('-')
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}

impl<'a> Destination<'a> {
    pub fn parse(text: &'a str) -> Option<Self> {
        let text = text.trim();
        let uri = text.strip_prefix("ssh://");
        let (user, address) = if let Some((user, address)) = uri.unwrap_or(text).rsplit_once('@') {
            if user.is_empty()
                || user.starts_with('-')
                || !user
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.' | b'+'))
            {
                return None;
            }
            (Some(user), address)
        } else {
            (None, uri.unwrap_or(text))
        };
        let (host, suffix) = if let Some(bracketed) = address.strip_prefix('[') {
            let (host, suffix) = bracketed.split_once(']')?;
            ipv6(host).then_some((host, suffix))?
        } else if ipv6(address) {
            if uri.is_some() {
                return None;
            }
            (address, "")
        } else {
            let (host, suffix) = address
                .find(':')
                .map_or((address, ""), |i| address.split_at(i));
            bare_host(host).then_some((host, suffix))?
        };
        let port = if suffix.is_empty() {
            None
        } else {
            let port = suffix.strip_prefix(':')?;
            if port.len() > 5 || !port.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            Some(port.parse::<u16>().ok().filter(|&p| p != 0)?)
        };
        Some(Self { user, host, port })
    }

    pub fn mirror_compatible(&self) -> bool {
        bare_host(self.host)
    }

    pub fn append_to(&self, command: &mut Command) {
        if let Some(user) = self.user {
            command.args(["-l", user]);
        }
        if let Some(port) = self.port {
            command.arg("-p").arg(port.to_string());
        }
        command.args(["--", self.host]);
    }
}

fn ipv6(host: &str) -> bool {
    let (address, scope) = host
        .split_once('%')
        .map_or((host, None), |(a, s)| (a, Some(s)));
    address.parse::<Ipv6Addr>().is_ok() && scope.is_none_or(bare_host)
}

fn aliases(ssh_dir: &Path) -> Vec<String> {
    let mut hosts = BTreeSet::new();
    read_hosts(
        &ssh_dir.join("config"),
        ssh_dir,
        &mut hosts,
        &mut HashSet::new(),
        0,
    );
    hosts.into_iter().collect()
}

fn read_hosts(
    path: &Path,
    ssh_dir: &Path,
    hosts: &mut BTreeSet<String>,
    seen: &mut HashSet<PathBuf>,
    depth: usize,
) {
    // Include paths in user OpenSSH configs are relative to ~/.ssh, not the current file.
    if depth >= 16 {
        return;
    }
    let Ok(path) = path.canonicalize() else {
        return;
    };
    if !seen.insert(path.clone()) || !fs::metadata(&path).is_ok_and(|m| m.is_file()) {
        return;
    }
    let Ok(config) = fs::read_to_string(path) else {
        return;
    };
    for line in config.lines() {
        let line = line.trim_start();
        let Some((keyword, rest)) = line.split_once(|c: char| c.is_ascii_whitespace() || c == '=')
        else {
            continue;
        };
        let rest = rest.trim_start_matches(|c: char| c.is_ascii_whitespace() || c == '=');
        if keyword.eq_ignore_ascii_case("host") {
            hosts.extend(shlex::Shlex::new(rest).filter(|host| bare_host(host)));
        } else if keyword.eq_ignore_ascii_case("include") {
            // OpenSSH on Windows accepts native path separators as well as slashes.
            #[cfg(windows)]
            let rest = rest.replace('\\', "/");
            #[cfg(windows)]
            let rest = rest.as_str();
            for pattern in shlex::Shlex::new(rest) {
                let path = if let Some(path) = pattern.strip_prefix("~/") {
                    ssh_dir.parent().unwrap_or(ssh_dir).join(path)
                } else {
                    ssh_dir.join(pattern)
                };
                if let Some(paths) = path.to_str().and_then(|path| glob::glob(path).ok()) {
                    for path in paths.flatten() {
                        read_hosts(&path, ssh_dir, hosts, seen, depth + 1);
                    }
                }
            }
        }
    }
}

#[derive(Default)]
pub struct Picker {
    hosts: Option<Vec<String>>,
    query: String,
}

impl Picker {
    pub fn show(&mut self, ui: &mut egui::Ui, value: &mut String) {
        let button = ui.add(style::quiet("Saved SSH hosts").has_popup(true));
        let popup = egui::Popup::from_toggle_button_response(&button)
            .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside)
            .width(ui.available_width().min(300.));
        let popup_id = popup.get_id();
        let chosen = popup.show(|ui| {
            let newly_opened = self.hosts.is_none();
            let hosts = self.hosts.get_or_insert_with(|| {
                std::env::home_dir().map_or_else(Vec::new, |home| aliases(&home.join(".ssh")))
            });
            if hosts.is_empty() {
                ui.label("No named hosts found in ~/.ssh/config.");
                return None;
            }
            let label = ui.label("Filter saved SSH hosts");
            let filter = ui
                .add(style::field(ui, &mut self.query, 300.).hint("Type an alias"))
                .labelled_by(label.id);
            if newly_opened {
                filter.request_focus();
            }
            let query = self.query.to_ascii_lowercase();
            let mut matching = hosts
                .iter()
                .filter(|host| host.to_ascii_lowercase().contains(query.trim()))
                .peekable();
            if matching.peek().is_none() {
                ui.weak("No matching hosts.");
                return None;
            }
            let accept_first = (filter.has_focus() || filter.lost_focus())
                && ui.input(|i| i.key_pressed(egui::Key::Enter));
            egui::ScrollArea::vertical()
                .max_height(180.)
                .show(ui, |ui| {
                    let mut selected = accept_first.then(|| matching.peek().unwrap().as_str());
                    for host in matching {
                        if ui
                            .add(
                                egui::Button::selectable(
                                    host == value,
                                    RichText::new(host).monospace(),
                                )
                                .wrap(),
                            )
                            .clicked()
                        {
                            selected = Some(host);
                        }
                    }
                    selected
                })
                .inner
                .map(str::to_owned)
        });
        if let Some(response) = chosen {
            if let Some(host) = response.inner {
                *value = host;
                egui::Popup::close_id(ui.ctx(), popup_id);
            }
        } else {
            self.hosts = None;
            self.query.clear();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ssh_arguments_preserve_destination_and_never_treat_it_as_options() {
        for (text, args) in [
            ("dev.coder", vec!["--", "dev.coder"]),
            (
                "deploy@dev.coder:2222",
                vec!["-l", "deploy", "-p", "2222", "--", "dev.coder"],
            ),
            ("192.0.2.1:65535", vec!["-p", "65535", "--", "192.0.2.1"]),
            (
                "ssh://deploy@[2001:db8::1]:2200",
                vec!["-l", "deploy", "-p", "2200", "--", "2001:db8::1"],
            ),
            ("fe80::a%eth0", vec!["--", "fe80::a%eth0"]),
        ] {
            let mut command = Command::new("ssh");
            Destination::parse(text).unwrap().append_to(&mut command);
            assert_eq!(command.get_args().collect::<Vec<_>>(), args);
        }
        for bad in [
            "",
            "-V",
            "a@-V",
            "host other",
            "host;other",
            "a@b@host",
            "@host",
            "host:0",
            "host:65536",
            "host:+22",
            "host:",
            "[host]:22",
            "[::1]:words",
            "ssh://a:secret@host",
            "ssh://host/path",
            "ssh://::1",
            "https://host",
            "a\nb",
        ] {
            assert!(Destination::parse(bad).is_none(), "{bad:?}");
        }
    }

    #[test]
    fn suggests_only_distinct_literal_hosts_from_config_and_includes() {
        let dir = std::env::temp_dir().join(format!("localtest-hosts-{}", std::process::id()));
        fs::create_dir_all(dir.join("config.d")).unwrap();
        let result = (|| {
            fs::write(dir.join("config"), "HOST = \"coder-dev\" coder-dev * !skip ?wild # ignore\n HostName another-server\nInclude config.d/*\n").unwrap();
            fs::write(
                dir.join("config.d/one"),
                "Include config\nHost shared linux-box\n",
            )
            .unwrap();
            fs::write(dir.join("config.d/two"), "Host shared prod-2\n").unwrap();
            aliases(&dir)
        })();
        fs::remove_dir_all(dir).unwrap();
        assert_eq!(result, ["coder-dev", "linux-box", "prod-2", "shared"]);
    }
}
