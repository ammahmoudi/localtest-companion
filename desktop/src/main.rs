#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod share;

use eframe::egui::{self, Color32, RichText};
use std::{
    sync::mpsc::{self, Receiver, TryRecvError},
    thread,
    time::Duration,
};

const BG: Color32 = Color32::from_rgb(15, 20, 25);
const PANEL: Color32 = Color32::from_rgb(23, 30, 37);
const BORDER: Color32 = Color32::from_rgb(57, 72, 81);
const TEXT: Color32 = Color32::from_rgb(235, 243, 244);
const MUTED: Color32 = Color32::from_rgb(164, 183, 190);
const GREEN: Color32 = Color32::from_rgb(127, 231, 183);
const AMBER: Color32 = Color32::from_rgb(246, 202, 125);
const RED: Color32 = Color32::from_rgb(255, 164, 155);
const HOST_KEY: &str = "workspace-ssh-alias";
const PORT_KEY: &str = "workspace-listen-port";

struct Desktop {
    host: String,
    workspace_port: u16,
    ports: Vec<u16>,
    relay: Option<u16>,
    scan: Option<Receiver<Result<Vec<u16>, String>>>,
    tunnel: Option<share::Tunnel>,
    error: Option<String>,
}

impl Desktop {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let mut visuals = egui::Visuals::dark();
        visuals.panel_fill = BG;
        visuals.extreme_bg_color = BG;
        visuals.override_text_color = Some(TEXT);
        visuals.selection.bg_fill = Color32::from_rgb(41, 101, 80);
        visuals.selection.stroke.color = GREEN;
        cc.egui_ctx.set_visuals(visuals);
        cc.egui_ctx.style_mut(|s| {
            s.spacing.item_spacing = egui::vec2(12., 11.);
            s.spacing.interact_size.y = 36.;
            s.spacing.button_padding = egui::vec2(14., 7.);
            s.spacing.window_margin = egui::Margin::same(18);
        });
        let mut app = Self {
            host: cc
                .storage
                .and_then(|s| s.get_string(HOST_KEY))
                .unwrap_or_default(),
            workspace_port: cc
                .storage
                .and_then(|s| s.get_string(PORT_KEY))
                .and_then(|port| port.parse().ok())
                .filter(|&port| port != 0)
                .unwrap_or(share::DEFAULT_WORKSPACE_PORT),
            ports: Vec::new(),
            relay: None,
            scan: None,
            tunnel: None,
            error: None,
        };
        app.refresh(&cc.egui_ctx);
        app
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

    fn update_connection(&mut self, ctx: &egui::Context) {
        if let Some(scan) = &self.scan {
            match scan.try_recv() {
                Ok(result) => {
                    self.scan = None;
                    match result {
                        Ok(ports) => {
                            if ports.len() == 1 {
                                self.relay = ports.first().copied();
                            } else if self.relay.is_some_and(|port| !ports.contains(&port)) {
                                self.relay = None;
                            }
                            self.ports = ports;
                        }
                        Err(error) => {
                            self.ports.clear();
                            self.relay = None;
                            self.error = Some(error);
                        }
                    }
                }
                Err(TryRecvError::Disconnected) => {
                    self.scan = None;
                    self.ports.clear();
                    self.relay = None;
                    self.error =
                        Some("Relay discovery stopped unexpectedly. Refresh to try again.".into());
                }
                Err(TryRecvError::Empty) => {}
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

    fn render(&mut self, ui: &mut egui::Ui) {
        let ctx = ui.ctx().clone();
        let (status, color, detail) = match &self.tunnel {
            Some(tunnel) if tunnel.ready => (
                "Sharing",
                GREEN,
                "This workspace can reach your signed-in browser profile.",
            ),
            Some(_) => (
                "Connecting",
                AMBER,
                "Checking the workspace connection and its loopback endpoint.",
            ),
            None => (
                "Not sharing",
                MUTED,
                "Your browser is not shared by this app.",
            ),
        };
        ui.label(
            RichText::new("LOCALTEST COMPANION")
                .size(14.)
                .strong()
                .color(GREEN),
        );
        ui.label(RichText::new("Browser sharing").size(36.).strong());
        ui.label(
            RichText::new("Use your laptop browser from a trusted Coder workspace.")
                .size(16.)
                .color(MUTED),
        );
        ui.add_space(8.);

        panel(ui, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new(status).size(20.).strong().color(color));
                if self.tunnel.as_ref().is_some_and(|tunnel| !tunnel.ready) {
                    ui.spinner();
                }
                if self.tunnel.is_some()
                    && ui
                        .button(RichText::new("Stop sharing").strong().color(RED))
                        .clicked()
                {
                    self.tunnel = None;
                    self.error = None;
                }
            });
            ui.label(detail);
            if let Some(error) = &self.error {
                ui.label(RichText::new(error).color(RED));
                ui.label(RichText::new("Check SSH in your local terminal. If the share-edge shortcut is running, stop it or use another port.").color(MUTED));
            }
            if self.tunnel.as_ref().is_some_and(|tunnel| tunnel.ready) {
                ui.horizontal_wrapped(|ui| {
                    let endpoint = format!("http://127.0.0.1:{}", self.workspace_port);
                    ui.label(RichText::new(&endpoint).monospace().color(GREEN));
                    if ui.button("Copy workspace endpoint").clicked() {
                        ctx.copy_text(endpoint);
                    }
                });
            }
        });

        let can_edit = self.tunnel.is_none();
        panel(ui, |ui| {
            ui.label(
                RichText::new("01   Browser on this device")
                    .size(20.)
                    .strong(),
            );
            ui.label(
                RichText::new("Open Edge or Chrome with the omp relay extension enabled.")
                    .color(MUTED),
            );
            ui.add_enabled_ui(can_edit, |ui| {
                ui.horizontal_wrapped(|ui| {
                    if self.scan.is_some() {
                        ui.spinner();
                        ui.label("Looking for local relays…");
                    } else if self.ports.is_empty() {
                        ui.label(RichText::new("No browser relay detected").color(AMBER));
                    } else if self.ports.len() == 1 {
                        ui.label(
                            RichText::new(format!("omp relay ready · port {}", self.ports[0]))
                                .color(GREEN),
                        );
                    } else {
                        egui::ComboBox::from_id_salt("local-relay")
                            .selected_text(self.relay.map_or_else(
                                || "Choose a relay port".into(),
                                |port| format!("Relay port {port}"),
                            ))
                            .show_ui(ui, |ui| {
                                for &port in &self.ports {
                                    ui.selectable_value(
                                        &mut self.relay,
                                        Some(port),
                                        format!("Relay port {port}"),
                                    );
                                }
                            });
                        ui.label(
                            "Close other browser profiles if you aren't sure which port to choose.",
                        );
                    }
                    if ui
                        .add_enabled(self.scan.is_none(), egui::Button::new("Refresh"))
                        .clicked()
                    {
                        self.refresh(&ctx);
                    }
                });
            });
        });

        panel(ui, |ui| {
            ui.label(RichText::new("02   Coder workspace").size(20.).strong());
            let label = ui.label("OpenSSH host alias");
            ui.add_enabled(
                can_edit,
                egui::TextEdit::singleline(&mut self.host)
                    .hint_text("e.g. dev.coder")
                    .desired_width(350.)
                    .font(egui::TextStyle::Monospace),
            )
            .labelled_by(label.id);
            ui.label(
                RichText::new("Use the same alias that connects from a terminal on this device.")
                    .color(MUTED),
            );
            ui.collapsing("Advanced", |ui| {
                ui.horizontal(|ui| {
                    let label = ui.label("Workspace loopback port");
                    ui.add_enabled(
                        can_edit,
                        egui::DragValue::new(&mut self.workspace_port).range(1024..=u16::MAX),
                    )
                    .labelled_by(label.id);
                });
            });
            ui.add_space(4.);
            ui.label(
                RichText::new("Shares the entire browser profile, not just one tab.")
                    .strong()
                    .color(AMBER),
            );
            ui.label(RichText::new("Only share with a workspace you trust. Stop sharing or close this app to disconnect.").color(MUTED));
            if can_edit {
                let host = self.host.trim();
                let enabled =
                    self.scan.is_none() && self.relay.is_some() && share::valid_host(host);
                let color = if enabled { BG } else { MUTED };
                let fill = if enabled { GREEN } else { PANEL };
                let start =
                    egui::Button::new(RichText::new("Share browser profile").strong().color(color))
                        .fill(fill);
                if ui.add_enabled(enabled, start).clicked()
                    && let Some(port) = self.relay
                {
                    self.error = None;
                    match share::Tunnel::start(host, port, self.workspace_port) {
                        Ok(tunnel) => self.tunnel = Some(tunnel),
                        Err(error) => self.error = Some(error),
                    }
                }
            }
        });
    }
}

fn panel(ui: &mut egui::Ui, content: impl FnOnce(&mut egui::Ui)) {
    egui::Frame::new()
        .fill(PANEL)
        .stroke(egui::Stroke::new(1_f32, BORDER))
        .corner_radius(12)
        .inner_margin(egui::Margin::same(17))
        .show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            content(ui);
        });
}

impl eframe::App for Desktop {
    fn update(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        self.update_connection(ctx);
        egui::CentralPanel::default().show(ctx, |ui| {
            egui::ScrollArea::vertical()
                .auto_shrink([false, false])
                .show(ui, |ui| {
                    egui::Frame::new()
                        .inner_margin(egui::Margin::same(24))
                        .show(ui, |ui| {
                            ui.vertical_centered(|ui| {
                                ui.set_max_width(700.);
                                ui.with_layout(egui::Layout::top_down(egui::Align::Min), |ui| {
                                    self.render(ui)
                                });
                            });
                        });
                });
        });
    }

    fn save(&mut self, storage: &mut dyn eframe::Storage) {
        storage.set_string(HOST_KEY, self.host.trim().to_owned());
        storage.set_string(PORT_KEY, self.workspace_port.to_string());
    }
}

fn main() -> eframe::Result {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([780., 710.])
            .with_min_inner_size([440., 440.]),
        ..Default::default()
    };
    eframe::run_native(
        "Localtest Companion",
        options,
        Box::new(|cc| Ok(Box::new(Desktop::new(cc)))),
    )
}
