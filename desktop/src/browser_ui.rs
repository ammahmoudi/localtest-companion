use crate::{icons, share, style};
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
    port: PortInput,
    scan: Option<Receiver<Result<Vec<u16>, String>>>,
    relays: Vec<u16>,
    selection: Option<u16>,
    session: Option<ShareSession>,
    error: Option<ShareError>,
    review: Option<ShareRoute>,
}

#[derive(Clone, Copy)]
struct ShareRoute {
    relay: u16,
    workspace_port: u16,
}

struct ShareSession {
    route: ShareRoute,
    tunnel: share::Tunnel,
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
            review: None,
        };
        view.refresh(&cc.egui_ctx);
        view
    }

    pub fn save(&self, storage: &mut dyn eframe::Storage) {
        storage.set_string(HOST_KEY, self.host().to_owned());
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
                    style::status(ui, "Sharing", p.accent);
                } else {
                    ui.spinner();
                    style::status(ui, "Connecting", p.warning);
                }
                if ui.add(style::destructive("Stop sharing")).clicked() {
                    self.session = None;
                    self.error = None;
                } else if ready && ui.add(style::quiet("Copy workspace endpoint")).clicked() {
                    ui.ctx().copy_text(format!("http://127.0.0.1:{port}"));
                }
            });
        });
    }

    pub fn render(&mut self, ui: &mut egui::Ui) {
        ui.scope(|ui| {
            ui.set_max_width(ui.available_width().min(560.));
            if let Some(session) = &self.session {
                style::section(ui, |ui| {
                    ui.label(RichText::new("Share route").size(17.).strong());
                    self.route_summary(ui, session.route);
                });
            } else {
                ui.add_enabled_ui(self.review.is_none(), |ui| {
                    self.source(ui);
                    self.destination(ui);
                });
            }
        });
        if let Some(route) = self.review {
            self.confirm(ui.ctx(), route);
        }
    }

    fn source(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        style::section(ui, |ui| {
            ui.horizontal(|ui| {
                ui.add(icons::browser(p.muted));
                ui.label(
                    RichText::new("Browser relay on this device")
                        .size(17.)
                        .strong(),
                );
            });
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
                            ui.label(RichText::new("No omp relay detected").color(p.warning));
                        }
                    }
                    (false, [port]) => {
                        ui.label(RichText::new("Ready").color(p.accent));
                        ui.monospace(format!("Local port {port}"));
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
        });
    }

    fn destination(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        style::section(ui, |ui| {
            ui.label(RichText::new("Coder workspace").size(17.).strong());
            ui.add_space(4.);
            if ui.available_width() >= 440. {
                ui.columns(2, |columns| {
                    self.host_field(&mut columns[0], p);
                    self.port_field(&mut columns[1], p);
                });
            } else {
                self.host_field(ui, p);
                ui.add_space(8.);
                self.port_field(ui, p);
            }
            if let Some(ShareError::Connection(error)) = &self.error {
                ui.add_space(4.);
                ui.label(RichText::new(error).color(p.danger));
                ui.label(
                    RichText::new("Check the SSH alias and port. Stop any previous tunnel using the same port.")
                        .color(p.muted),
                );
            }
            ui.add_space(8.);
            ui.label(
                RichText::new("Shares the entire signed-in browser profile, not just one tab")
                    .color(p.warning),
            );
            let route = self.review_route();
            let enabled = route.is_some();
            let button = style::primary("Review share").has_popup(true);
            if ui.add_enabled(enabled, button).clicked() {
                self.review = route;
            }
        });
    }

    fn host_field(&mut self, ui: &mut egui::Ui, p: style::Palette) {
        let invalid = |host: &str| !host.is_empty() && !share::valid_host(host);
        let label = ui.label("OpenSSH host alias");
        let was_invalid = invalid(self.host());
        let field = style::field(ui, &mut self.host, ui.available_width())
            .id_salt(HOST_KEY)
            .hint("e.g. dev.coder")
            .monospace(true)
            .invalid(was_invalid);
        ui.add(field).labelled_by(label.id);
        if invalid(self.host()) {
            ui.label(
                RichText::new("Enter a host alias without spaces or command-line options.")
                    .color(p.danger),
            );
        } else {
            ui.label(
                RichText::new("Use the alias you connect to from this device.").color(p.muted),
            );
        }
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

    fn review_route(&self) -> Option<ShareRoute> {
        if self.scan.is_some() || !share::valid_host(self.host()) {
            return None;
        }
        Some(ShareRoute {
            relay: self.selection?,
            workspace_port: workspace_port(self.port.as_str())?,
        })
    }

    fn route_summary(&self, ui: &mut egui::Ui, route: ShareRoute) {
        let p = style::Palette::from_ui(ui);
        ui.horizontal_wrapped(|ui| {
            ui.label(RichText::new("This device").color(p.muted));
            ui.monospace(format!("Relay on port {}", route.relay));
        });
        ui.horizontal_wrapped(|ui| {
            ui.label(RichText::new("Coder workspace").color(p.muted));
            ui.monospace(self.host());
            ui.monospace(format!("http://127.0.0.1:{}", route.workspace_port));
        });
    }

    fn confirm(&mut self, ctx: &egui::Context, route: ShareRoute) {
        let width = (ctx.content_rect().width() - 48.).clamp(0., 400.);
        let result = egui::Modal::new(egui::Id::unique("browser-share-confirmation")).show(ctx, |ui| {
            ui.set_width(width);
            ui.label(RichText::new("Share this browser profile?").size(21.).strong());
            self.route_summary(ui, route);
            ui.add_space(8.);
            ui.label(
                "Processes in this workspace can control your entire signed-in browser profile. \
                 Pages still open on this device and use its network. Stop sharing to revoke access.",
            );
            ui.add_space(8.);
            ui.horizontal_wrapped(|ui| {
                let cancel = ui.add(style::secondary("Cancel")).clicked();
                let confirm = ui
                    .add(style::primary("Share browser profile"))
                    .clicked();
                (cancel, confirm)
            })
            .inner
        });
        let (cancel, confirm) = result.inner;
        if cancel || confirm || result.should_close() {
            self.review = None;
        }
        if confirm {
            self.error = None;
            match share::Tunnel::start(self.host(), route.relay, route.workspace_port) {
                Ok(tunnel) => self.session = Some(ShareSession { route, tunnel }),
                Err(error) => self.error = Some(ShareError::Connection(error)),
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
