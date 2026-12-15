use crate::{icons, share, ssh, style};
use eframe::egui::{
    self, RichText, TextBuffer,
    text::{CCursor, CharIndex},
};
use std::{
    any::TypeId,
    ops::Range,
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
    time::Duration,
};

const HOST_KEY: &str = "workspace-ssh-alias";
const PORT_KEY: &str = "workspace-listen-port";

pub struct BrowserShare {
    host: String,
    saved_hosts: ssh::Picker,
    port: PortInput,
    scan: Option<Receiver<Result<Vec<u16>, String>>>,
    relays: Vec<u16>,
    selection: Option<u16>,
    session: Option<ShareSession>,
    error: Option<ShareError>,
    show_options: bool,
}

#[derive(Clone, Copy)]
struct ShareRoute {
    relay: u16,
    workspace_port: u16,
}

struct ShareSession {
    route: ShareRoute,
    tunnel: share::Tunnel,
    copied_prompt: bool,
}

enum ShareError {
    Discovery(String),
    Connection(String),
}

// The kit input uses egui's TextBuffer but doesn't expose TextEdit::char_limit.
struct PortInput(String);

impl TextBuffer for PortInput {
    fn is_mutable(&self) -> bool {
        true
    }

    fn as_str(&self) -> &str {
        &self.0
    }

    fn insert_text(&mut self, text: &str, char_index: CharIndex) -> usize {
        self.0.insert_text(text, char_index)
    }

    fn insert_text_at(&mut self, cursor: &mut CCursor, text: &str, char_limit: usize) {
        self.0.insert_text_at(cursor, text, char_limit.min(5));
    }

    fn delete_char_range(&mut self, range: Range<CharIndex>) {
        self.0.delete_char_range(range);
    }

    fn type_id(&self) -> TypeId {
        TypeId::of::<Self>()
    }
}

fn workspace_port(input: &str) -> Option<u16> {
    input
        .trim()
        .parse::<u16>()
        .ok()
        .filter(|&value| value >= 1024)
}

impl BrowserShare {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let saved = |key| cc.storage.and_then(|s| s.get_string(key));
        let mut view = Self {
            host: saved(HOST_KEY).unwrap_or_default(),
            saved_hosts: ssh::Picker::default(),
            port: PortInput(
                saved(PORT_KEY)
                    .filter(|s| workspace_port(s).is_some())
                    .unwrap_or_else(|| share::DEFAULT_WORKSPACE_PORT.to_string()),
            ),
            scan: None,
            relays: Vec::new(),
            selection: None,
            session: None,
            error: None,
            show_options: false,
        };
        view.refresh(&cc.egui_ctx);
        view
    }

    pub fn save(&self, storage: &mut dyn eframe::Storage) {
        if self.host().is_empty() || ssh::Destination::parse(self.host()).is_some() {
            storage.set_string(HOST_KEY, self.host().to_owned());
        }
        if workspace_port(self.port.as_str()).is_some() {
            storage.set_string(PORT_KEY, self.port.as_str().trim().to_owned());
        }
    }

    pub fn host(&self) -> &str {
        self.host.trim()
    }

    pub fn active(&self) -> bool {
        self.session.is_some()
    }

    fn refresh(&mut self, ctx: &egui::Context) {
        self.error = None;
        let (send, receive) = mpsc::channel();
        self.scan = Some(receive);
        let ctx = ctx.clone();
        thread::spawn(move || {
            let _ = send.send(share::discover());
            ctx.request_repaint();
        });
    }

    pub fn poll(&mut self, ctx: &egui::Context) {
        if let Some(scan) = &self.scan {
            let result = match scan.try_recv() {
                Ok(result) => Some(result),
                Err(TryRecvError::Disconnected) => Some(Err(
                    "Relay discovery stopped unexpectedly. Refresh to try again.".into(),
                )),
                Err(TryRecvError::Empty) => None,
            };
            if let Some(result) = result {
                self.scan = None;
                self.relays = match result {
                    Ok(relays) => relays,
                    Err(error) => {
                        self.error = Some(ShareError::Discovery(error));
                        Vec::new()
                    }
                };
                if self.relays.len() == 1 {
                    self.selection = self.relays.first().copied();
                } else {
                    self.selection = self.selection.filter(|port| self.relays.contains(port));
                }
            }
        }
        if let Some(session) = &mut self.session {
            if let Err(error) = session.tunnel.poll() {
                self.session = None;
                self.error = Some(ShareError::Connection(error));
            } else {
                ctx.request_repaint_after(Duration::from_millis(150));
            }
        }
    }

    pub fn status_bar(&mut self, ui: &mut egui::Ui) {
        let Some(session) = &self.session else {
            return;
        };
        let ready = session.tunnel.ready;
        let port = session.route.workspace_port;
        let p = style::Palette::from_ui(ui);
        style::surface(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                if ready {
                    style::status(ui, "Browser sharing is on", p.accent);
                } else {
                    ui.spinner();
                    style::status(ui, "Connecting over SSH", p.warning);
                }
                if ui.add(style::destructive("Stop sharing")).clicked() {
                    self.session = None;
                    self.error = None;
                } else if ready && ui.add(style::quiet("Copy workspace endpoint")).clicked() {
                    ui.ctx().copy_text(workspace_endpoint(port));
                    if let Some(session) = &mut self.session {
                        session.copied_prompt = false;
                    }
                }
            });
        });
    }

    pub fn render(&mut self, ui: &mut egui::Ui) {
        ui.scope(|ui| {
            ui.set_max_width(ui.available_width().min(560.));
            let host = self.host.trim();
            if let Some(session) = &mut self.session {
                ui.horizontal_wrapped(|ui| {
                    ui.label("Coder workspace");
                    ui.monospace(host);
                });
                if session.tunnel.ready {
                    style::section(ui, |ui| {
                        ui.heading("Continue in omp on Coder");
                        ui.label("Paste the prompt into an omp session running in this Coder workspace. It checks the relay by listing tabs without changing them.");
                        let endpoint = workspace_endpoint(session.route.workspace_port);
                        ui.monospace(&endpoint);
                        if ui.add(style::primary("Copy omp prompt")).clicked() {
                            ui.ctx().copy_text(omp_prompt(&endpoint));
                            session.copied_prompt = true;
                        }
                        if session.copied_prompt {
                            ui.weak("Copied. Paste into omp on Coder.");
                        }
                    });
                } else {
                    ui.weak("Checking that Coder can reach your browser over a loopback-only connection.");
                }
                return;
            }

            ui.label("Use your local Edge or Chrome from Coder and send jobs to the same workspace.");
            ui.add_space(8.);
            let p = style::Palette::from_ui(ui);
            self.host_field(ui, p);
            style::section(ui, |ui| self.sharing_controls(ui, p));
        });
    }

    fn sharing_controls(&mut self, ui: &mut egui::Ui, p: style::Palette) {
        ui.horizontal(|ui| {
            ui.add(icons::browser(p.muted));
            ui.label(RichText::new("Share this browser").size(17.).strong());
        });
        self.relay_status(ui, p);
        if let Some(ShareError::Connection(error)) = &self.error {
            ui.label(RichText::new(format!("Could not share: {error}")).color(p.danger));
            ui.weak("Check the SSH address and authentication. If the workspace port is in use, change it in Connection options.");
        }
        let label = if self.show_options {
            "Hide connection options"
        } else {
            "Connection options"
        };
        if ui.add(style::quiet(label)).clicked() {
            self.show_options = !self.show_options;
        }
        if self.show_options {
            self.port_field(ui, p);
            ui.weak("This is where omp connects inside Coder, not the SSH port.");
        } else if workspace_port(self.port.as_str()).is_none() {
            ui.label(
                RichText::new("Fix the workspace port in Connection options.").color(p.danger),
            );
        }
        ui.add_space(8.);
        ui.label(
            RichText::new("Only share with a workspace you trust. Its processes can control your entire signed-in browser profile, not just one tab. Stop sharing to revoke access.")
                .color(p.warning),
        );
        let route = self.share_route();
        if ui
            .add_enabled(route.is_some(), style::primary("Share browser with Coder"))
            .clicked()
            && let Some(route) = route
        {
            self.start_share(route);
        }
    }

    fn relay_status(&mut self, ui: &mut egui::Ui, p: style::Palette) {
        let scanning = self.scan.is_some();
        ui.horizontal_wrapped(|ui| {
            match (scanning, self.relays.as_slice()) {
                (true, _) => {
                    ui.spinner();
                    ui.label("Looking for relays…");
                }
                (false, []) => {
                    if matches!(self.error, Some(ShareError::Discovery(_))) {
                        ui.label(RichText::new("Relay discovery failed").color(p.danger));
                    } else {
                        ui.label(RichText::new("No local browser detected").color(p.warning));
                    }
                }
                (false, [_]) => {
                    style::status(ui, "Local browser ready", p.accent);
                }
                (false, relays) => {
                    if self.selection.is_some() {
                        ui.label(RichText::new("Ready").color(p.accent));
                    }
                    egui::ComboBox::from_id_salt("browser-relay")
                        .selected_text(self.selection.map_or_else(
                            || "Choose a relay".into(),
                            |port| format!("Local port {port}"),
                        ))
                        .show_ui(ui, |ui| {
                            for &port in relays {
                                ui.selectable_value(
                                    &mut self.selection,
                                    Some(port),
                                    format!("Local port {port}"),
                                );
                            }
                        });
                }
            }
            if ui.add_enabled(!scanning, style::quiet("Refresh")).clicked() {
                self.refresh(ui.ctx());
            }
        });
        if !scanning {
            if let Some(ShareError::Discovery(error)) = &self.error {
                ui.label(RichText::new(error).color(p.danger));
            } else if self.relays.is_empty() {
                ui.label(
                    RichText::new(
                        "Open Edge or Chrome with the omp relay extension enabled, then refresh.",
                    )
                    .color(p.muted),
                );
            } else if self.relays.len() > 1 {
                ui.label(
                    RichText::new(
                        "If you can’t identify your profile by port, close the others and refresh.",
                    )
                    .color(p.muted),
                );
            }
        }
    }

    fn host_field(&mut self, ui: &mut egui::Ui, p: style::Palette) {
        let invalid = |host: &str| !host.is_empty() && ssh::Destination::parse(host).is_none();
        let label = ui.label("Coder SSH address");
        let was_invalid = invalid(self.host());
        let field = style::field(ui, &mut self.host, ui.available_width())
            .id_salt(HOST_KEY)
            .hint("e.g. dev.coder")
            .monospace(true)
            .invalid(was_invalid);
        ui.add(field).labelled_by(label.id);
        if invalid(self.host()) {
            ui.label(RichText::new(ssh::DESTINATION_HELP).color(p.danger));
        }
        self.saved_hosts.show(ui, &mut self.host);
        ui.weak(
            "Use the address that works with ssh on this device. Coder Jobs uses this address too.",
        );
    }

    fn port_field(&mut self, ui: &mut egui::Ui, p: style::Palette) {
        let label = ui.label("Workspace loopback port");
        let was_invalid = workspace_port(self.port.as_str()).is_none();
        let field = style::field(ui, &mut self.port, ui.available_width().min(168.))
            .id_salt(PORT_KEY)
            .monospace(true)
            .invalid(was_invalid);
        ui.add(field).labelled_by(label.id);
        if workspace_port(self.port.as_str()).is_none() {
            ui.label(RichText::new("Enter a whole number between 1024 and 65535.").color(p.danger));
        }
    }

    fn share_route(&self) -> Option<ShareRoute> {
        if self.scan.is_some() || ssh::Destination::parse(self.host()).is_none() {
            return None;
        }
        Some(ShareRoute {
            relay: self.selection?,
            workspace_port: workspace_port(self.port.as_str())?,
        })
    }

    fn start_share(&mut self, route: ShareRoute) {
        self.error = None;
        match share::Tunnel::start(self.host(), route.relay, route.workspace_port) {
            Ok(tunnel) => {
                self.session = Some(ShareSession {
                    route,
                    tunnel,
                    copied_prompt: false,
                })
            }
            Err(error) => self.error = Some(ShareError::Connection(error)),
        }
    }
}

fn workspace_endpoint(port: u16) -> String {
    format!("http://127.0.0.1:{port}")
}

fn omp_prompt(endpoint: &str) -> String {
    format!(
        "Use the browser tool with {endpoint} as the explicit app endpoint for my shared Edge or Chrome. \
         List the existing tabs to verify the omp relay connection. Do not open, navigate, or close any tabs."
    )
}

#[cfg(test)]
mod tests {
    use super::{omp_prompt, workspace_endpoint, workspace_port};

    #[test]
    fn copied_prompt_uses_the_workspace_loopback_and_current_share_port() {
        for port in [19242, 61337] {
            let prompt = omp_prompt(&workspace_endpoint(port));
            assert!(prompt.contains(&format!("http://127.0.0.1:{port} ")));
            assert_eq!(prompt.matches("http://").count(), 1);
        }
    }

    #[test]
    fn workspace_port_validates_editable_input() {
        for invalid in ["", "hello", "0", "1023", "65536", "-5000", "1.5"] {
            assert_eq!(workspace_port(invalid), None);
        }
        assert_eq!(workspace_port(" 19242 "), Some(19242));
        assert_eq!(workspace_port("65535"), Some(65535));
    }
}
