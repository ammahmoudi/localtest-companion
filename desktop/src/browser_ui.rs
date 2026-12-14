use crate::{share, style};
use eframe::egui::{self, RichText};
use egui_phosphor::regular as icon;
use std::{
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
    time::Duration,
};

const HOST_KEY: &str = "workspace-ssh-alias";
const PORT_KEY: &str = "workspace-listen-port";

pub struct BrowserShare {
    host: String,
    port: String,
    scan: Option<Receiver<Result<Vec<u16>, String>>>,
    relays: Vec<u16>,
    selection: Option<u16>,
    tunnel: Option<share::Tunnel>,
    error: Option<String>,
    approve: bool,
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
            port: saved(PORT_KEY)
                .filter(|s| workspace_port(s).is_some())
                .unwrap_or_else(|| share::DEFAULT_WORKSPACE_PORT.to_string()),
            scan: None,
            relays: Vec::new(),
            selection: None,
            tunnel: None,
            error: None,
            approve: false,
        };
        view.refresh(&cc.egui_ctx);
        view
    }

    pub fn save(&self, storage: &mut dyn eframe::Storage) {
        storage.set_string(HOST_KEY, self.host().to_owned());
        if workspace_port(&self.port).is_some() {
            storage.set_string(PORT_KEY, self.port.trim().to_owned());
        }
    }

    pub fn host(&self) -> &str {
        self.host.trim()
    }

    pub fn active(&self) -> bool {
        self.tunnel.is_some()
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
                        self.error = Some(error);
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
        if let Some(tunnel) = &mut self.tunnel {
            if let Err(error) = tunnel.poll() {
                self.tunnel = None;
                self.error = Some(error);
            } else {
                ctx.request_repaint_after(Duration::from_millis(150));
            }
        }
    }

    pub fn status_bar(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        let (status, tone) = match &self.tunnel {
            Some(share) if share.ready => ("Sharing", p.accent),
            Some(_) => ("Connecting", p.warning),
            None => ("Not sharing", p.muted),
        };
        style::surface(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                style::status(ui, status, tone);
                if let Some(share) = &self.tunnel {
                    if !share.ready {
                        ui.spinner();
                    }
                    ui.separator();
                    ui.label(RichText::new(self.host()).monospace().color(p.muted));
                    if ui
                        .button(RichText::new("Stop sharing").strong().color(p.danger))
                        .clicked()
                    {
                        self.tunnel = None;
                        self.error = None;
                    }
                } else {
                    ui.label(
                        RichText::new("Your browser is not shared by this app").color(p.muted),
                    );
                }
            });
            if self.tunnel.as_ref().is_some_and(|share| share.ready) {
                ui.horizontal_wrapped(|ui| {
                    let endpoint = format!("http://127.0.0.1:{}", self.port.trim());
                    ui.label(RichText::new(&endpoint).monospace().color(p.accent));
                    if ui
                        .button(format!("{}  Copy workspace endpoint", icon::COPY))
                        .clicked()
                    {
                        ui.ctx().copy_text(endpoint);
                    }
                });
            }
            if let Some(error) = &self.error {
                ui.label(RichText::new(error).color(p.danger));
                ui.label(RichText::new("Check the SSH alias and port. Stop any previous tunnel using the same port.").color(p.muted));
            }
        });
    }

    pub fn render(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        self.status_bar(ui);
        ui.add_space(8.);
        style::surface(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(
                    RichText::new(format!("{}  This device", icon::BROWSER))
                        .size(17.)
                        .strong(),
                );
                ui.label(RichText::new(icon::ARROW_RIGHT).color(p.accent));
                ui.label(
                    RichText::new(format!("{}  Coder workspace", icon::TERMINAL_WINDOW))
                        .size(17.)
                        .strong(),
                );
            });
            ui.label(RichText::new("Pages stay in your browser and use this device’s network. SSH carries the browser commands.").color(p.muted));
        });
        ui.add_space(8.);

        let editing = !self.active();
        let valid_host = share::valid_host(self.host());
        let valid_port = workspace_port(&self.port).is_some();
        style::surface(ui, |ui| {
            ui.label(RichText::new("Browser relay").size(17.).strong());
            ui.add_enabled_ui(editing, |ui| {
                ui.horizontal_wrapped(|ui| {
                    if self.scan.is_some() {
                        ui.spinner();
                        ui.label("Looking for relays…");
                    } else if self.relays.is_empty() {
                        ui.label(RichText::new("No omp relay detected").color(p.warning));
                    } else if self.relays.len() == 1 {
                        style::status(
                            ui,
                            &format!("Ready · local port {}", self.relays[0]),
                            p.accent,
                        );
                    } else {
                        egui::ComboBox::from_id_salt("browser-relay")
                            .selected_text(self.selection.map_or_else(
                                || "Choose a relay".into(),
                                |port| format!("Local port {port}"),
                            ))
                            .show_ui(ui, |ui| {
                                for &port in &self.relays {
                                    ui.selectable_value(
                                        &mut self.selection,
                                        Some(port),
                                        format!("Local port {port}"),
                                    );
                                }
                            });
                    }
                    if ui
                        .add_enabled(
                            self.scan.is_none(),
                            egui::Button::new(format!("{}  Refresh", icon::ARROWS_CLOCKWISE)),
                        )
                        .clicked()
                    {
                        self.refresh(ui.ctx());
                    }
                });
            });
            ui.label(
                RichText::new(if self.relays.len() > 1 {
                    "Close other browser profiles if you can’t identify yours by port."
                } else {
                    "Open Edge or Chrome with the omp relay extension enabled."
                })
                .color(p.muted),
            );
        });
        ui.add_space(8.);

        style::surface(ui, |ui| {
            ui.label(RichText::new("Workspace connection").size(17.).strong());
            let label = ui.label("OpenSSH host alias");
            ui.add_enabled(
                editing,
                egui::TextEdit::singleline(&mut self.host)
                    .hint_text("e.g. dev.coder")
                    .desired_width(300.)
                    .font(egui::TextStyle::Monospace),
            )
            .labelled_by(label.id);
            if !self.host().is_empty() && !valid_host {
                ui.label(
                    RichText::new("Enter a host alias without spaces or command-line options.")
                        .color(p.danger),
                );
            } else {
                ui.label(
                    RichText::new(
                        "Use the same alias that connects from a terminal on this device.",
                    )
                    .color(p.muted),
                );
            }
            ui.collapsing("Advanced", |ui| {
                let label = ui.label("Workspace loopback port");
                ui.add_enabled(
                    editing,
                    egui::TextEdit::singleline(&mut self.port)
                        .desired_width(110.)
                        .char_limit(5)
                        .font(egui::TextStyle::Monospace),
                )
                .labelled_by(label.id);
                ui.label(
                    RichText::new(if valid_port {
                        "Change this only if the workspace port is already in use."
                    } else {
                        "Enter a whole number between 1024 and 65535."
                    })
                    .color(if valid_port { p.muted } else { p.danger }),
                );
            });
            if !valid_port {
                ui.label(RichText::new("Correct the workspace port in Advanced.").color(p.danger));
            }
            if editing {
                ui.add_space(8.);
                ui.label(
                    RichText::new(
                        "This shares a signed-in browser profile, not an individual tab.",
                    )
                    .color(p.warning),
                );
                let enabled =
                    self.scan.is_none() && self.selection.is_some() && valid_host && valid_port;
                if ui
                    .add_enabled(enabled, style::primary(ui, "Review share", enabled))
                    .clicked()
                {
                    self.approve = true;
                }
            }
        });

        if self.approve {
            let mut closed = false;
            let result = egui::Modal::new(egui::Id::unique("browser-share-confirmation")).show(ui.ctx(), |ui| {
                ui.set_width(385.);
                ui.label(RichText::new("Share this browser profile?").size(21.).strong());
                ui.label(format!("Workspace: {}", self.host()));
                if let Some(port) = self.selection { ui.label(format!("Local omp relay: {port}   ·   Workspace port: {}", self.port.trim())); }
                ui.label("Processes in that workspace will be able to interact with this signed-in profile. Stop sharing to revoke access.");
                ui.horizontal(|ui| {
                    if ui.button("Cancel").clicked() { closed = true; }
                    if ui.add(style::primary(ui, "Share browser profile", true)).clicked() {
                        closed = true;
                        if let (Some(relay), Some(port)) = (self.selection, workspace_port(&self.port)) {
                            self.error = None;
                            match share::Tunnel::start(self.host(), relay, port) {
                                Ok(tunnel) => self.tunnel = Some(tunnel),
                                Err(error) => self.error = Some(error),
                            }
                        }
                    }
                });
            });
            if closed || result.should_close() {
                self.approve = false;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::workspace_port;

    #[test]
    fn workspace_port_validates_editable_input() {
        for invalid in ["", "hello", "0", "1023", "65536", "-5000", "1.5"] {
            assert_eq!(workspace_port(invalid), None);
        }
        assert_eq!(workspace_port(" 19242 "), Some(19242));
        assert_eq!(workspace_port("65535"), Some(65535));
    }
}
