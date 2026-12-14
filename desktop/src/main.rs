#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod browser_ui;
mod localtest;
mod projects_ui;
mod share;
mod style;

use eframe::egui::{self, RichText};
use egui_phosphor::regular as icon;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Page {
    Projects,
    Browser,
    Jobs,
    Diagnostics,
}

impl Page {
    const ALL: [Self; 4] = [Self::Projects, Self::Browser, Self::Jobs, Self::Diagnostics];

    fn label(self) -> &'static str {
        match self {
            Self::Projects => "Projects",
            Self::Browser => "Browser sharing",
            Self::Jobs => "Coder jobs",
            Self::Diagnostics => "Diagnostics",
        }
    }

    fn icon(self) -> &'static str {
        match self {
            Self::Projects => icon::FOLDERS,
            Self::Browser => icon::BROWSER,
            Self::Jobs => icon::TERMINAL_WINDOW,
            Self::Diagnostics => icon::WRENCH,
        }
    }

    fn description(self) -> &'static str {
        match self {
            Self::Projects => "Run and inspect the local copies of your Coder projects.",
            Self::Browser => "Give a trusted workspace temporary access to Edge or Chrome.",
            Self::Jobs => "Ask a connected local project to run a registered action.",
            Self::Diagnostics => {
                "Check the tools available on the machine that runs your projects."
            }
        }
    }
}

struct Desktop {
    page: Page,
    dark: bool,
    browser: browser_ui::BrowserShare,
    console: projects_ui::Console,
}

impl Desktop {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        let mut fonts = egui::FontDefinitions::default();
        egui_phosphor::add_to_fonts(&mut fonts, egui_phosphor::Variant::Regular);
        cc.egui_ctx.set_fonts(fonts);
        let dark = cc
            .storage
            .and_then(|s| s.get_string("dark-mode"))
            .as_deref()
            == Some("true");
        style::apply(&cc.egui_ctx, dark);
        Self {
            page: Page::Projects,
            dark,
            browser: browser_ui::BrowserShare::new(cc),
            console: projects_ui::Console::default(),
        }
    }

    fn sidebar(&mut self, ui: &mut egui::Ui) {
        ui.set_min_width(194.);
        let palette = style::Palette::from_ui(ui);
        ui.horizontal(|ui| {
            ui.label(
                RichText::new(icon::LINK_SIMPLE_HORIZONTAL)
                    .size(24.)
                    .color(palette.accent),
            );
            ui.vertical(|ui| {
                ui.label(RichText::new("Localtest").size(21.).strong());
                ui.label(RichText::new("Companion").size(12.).color(palette.muted));
            });
        });
        ui.add_space(28.);
        ui.label(
            RichText::new("Workspace tools")
                .size(13.)
                .color(palette.muted),
        );
        for page in Page::ALL {
            let active = page == self.page;
            let label = format!("{}   {}", page.icon(), page.label());
            let button = egui::Button::new("")
                .left_text(RichText::new(label).color(if active {
                    palette.accent
                } else {
                    palette.text
                }))
                .min_size(egui::vec2(ui.available_width(), 40.))
                .frame_when_inactive(active)
                .selected(active);
            if ui.add(button).clicked() {
                self.page = page;
            }
        }
        ui.with_layout(egui::Layout::bottom_up(egui::Align::Min), |ui| {
            ui.label(
                RichText::new(format!(
                    "Desktop · {}",
                    if cfg!(windows) { "Windows" } else { "Linux" }
                ))
                .size(12.)
                .color(palette.muted),
            );
            self.theme_button(ui);
        });
    }

    fn theme_button(&mut self, ui: &mut egui::Ui) {
        let label = if self.dark {
            format!("{}  Light appearance", icon::SUN)
        } else {
            format!("{}  Dark appearance", icon::MOON)
        };
        if ui.button(label).clicked() {
            self.dark = !self.dark;
            style::apply(ui.ctx(), self.dark);
        }
    }

    fn compact_navigation(&mut self, ui: &mut egui::Ui) {
        ui.horizontal_wrapped(|ui| {
            egui::ComboBox::from_id_salt("navigation")
                .selected_text(self.page.label())
                .show_ui(ui, |ui| {
                    for page in Page::ALL {
                        ui.selectable_value(&mut self.page, page, page.label());
                    }
                });
            self.theme_button(ui);
        });
    }

    fn content(&mut self, ui: &mut egui::Ui, compact: bool) {
        let palette = style::Palette::from_ui(ui);
        egui::Frame::new()
            .fill(palette.base)
            .inner_margin(egui::Margin::same(if compact { 16 } else { 28 }))
            .show(ui, |ui| {
                if compact {
                    self.compact_navigation(ui);
                    ui.add_space(8.);
                }
                // Stop stays visible on every screen, even if a form or its output scrolls.
                if self.browser.active() && self.page != Page::Browser {
                    self.browser.status_bar(ui);
                    ui.add_space(4.);
                }
                ui.label(RichText::new(self.page.label()).size(30.).strong());
                ui.label(
                    RichText::new(self.page.description())
                        .size(15.)
                        .color(palette.muted),
                );
                ui.add_space(12.);
                egui::ScrollArea::vertical()
                    .id_salt(self.page.label())
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        ui.set_max_width(1050.);
                        match self.page {
                            Page::Projects => self.console.projects(ui),
                            Page::Browser => self.browser.render(ui),
                            Page::Jobs => self.console.jobs(ui, self.browser.host()),
                            Page::Diagnostics => self.console.diagnostics(ui),
                        }
                    });
            });
    }
}

impl eframe::App for Desktop {
    fn logic(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        self.browser.poll(ctx);
    }

    fn ui(&mut self, ui: &mut egui::Ui, _: &mut eframe::Frame) {
        let palette = style::Palette::from_ui(ui);
        let compact = ui.available_width() < 740.;
        if !compact {
            egui::Panel::left("localtest-sidebar")
                .exact_size(226.)
                .resizable(false)
                .frame(
                    egui::Frame::new()
                        .fill(palette.surface)
                        .inner_margin(egui::Margin::symmetric(16, 20)),
                )
                .show(ui, |ui| self.sidebar(ui));
        }
        egui::CentralPanel::no_frame().show(ui, |ui| self.content(ui, compact));
    }

    fn save(&mut self, storage: &mut dyn eframe::Storage) {
        storage.set_string("dark-mode", self.dark.to_string());
        self.browser.save(storage);
    }
}

fn main() -> eframe::Result {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1080., 790.])
            .with_min_inner_size([480., 500.]),
        ..Default::default()
    };
    eframe::run_native(
        "Localtest Companion",
        options,
        Box::new(|cc| Ok(Box::new(Desktop::new(cc)))),
    )
}
