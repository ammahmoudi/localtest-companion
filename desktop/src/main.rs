#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod browser_ui;
mod icons;
mod localtest;
mod projects_ui;
mod share;
mod style;

use eframe::egui::{self, RichText};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Page {
    Projects,
    Browser,
    Jobs,
    Settings,
}

impl Page {
    const ALL: [Self; 4] = [Self::Projects, Self::Browser, Self::Jobs, Self::Settings];

    fn label(self) -> &'static str {
        match self {
            Self::Projects => "Projects",
            Self::Browser => "Browser sharing",
            Self::Jobs => "Coder jobs",
            Self::Settings => "Settings",
        }
    }

    fn icon(self, color: egui::Color32) -> egui::Image<'static> {
        match self {
            Self::Projects => icons::projects(color),
            Self::Browser => icons::browser(color),
            Self::Jobs => icons::jobs(color),
            Self::Settings => icons::settings(color),
        }
    }

    fn description(self) -> &'static str {
        match self {
            Self::Projects => "Run and inspect Coder projects on your selected Linux runtime.",
            Self::Browser => "Give a trusted workspace temporary access to Edge or Chrome.",
            Self::Jobs => "Ask a connected local project to run a registered action.",
            Self::Settings => "Choose where Localtest runs and check its tools.",
        }
    }
}

fn use_sidebar(width: f32) -> bool {
    width >= 980.
}

struct Desktop {
    page: Page,
    dark: bool,
    browser: browser_ui::BrowserShare,
    console: projects_ui::Console,
}

impl Desktop {
    fn new(cc: &eframe::CreationContext<'_>) -> Self {
        egui_extras::install_image_loaders(&cc.egui_ctx);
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
            console: projects_ui::Console::new(cc.storage),
        }
    }

    fn navigate(&mut self, ui: &mut egui::Ui, full_width: bool) {
        let p = style::Palette::from_ui(ui);
        for page in Page::ALL {
            let active = page == self.page;
            let color = if active { p.accent } else { p.text };
            let button = if full_width {
                egui::Button::new(())
                    .left_text((page.icon(color), RichText::new(page.label()).color(color)))
                    .min_size(egui::vec2(ui.available_width(), 40.))
            } else {
                egui::Button::image_and_text(
                    page.icon(color),
                    RichText::new(page.label()).color(color),
                )
                .min_size(egui::vec2(0., 36.))
            };
            if ui
                .add(button.frame_when_inactive(active).selected(active))
                .clicked()
            {
                self.page = page;
            }
        }
    }

    fn brand(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        ui.add(icons::link(p.accent));
        ui.label(RichText::new("Localtest").size(21.).strong());
    }

    fn sidebar(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        ui.horizontal(|ui| self.brand(ui));
        ui.label(RichText::new("Companion").size(13.).color(p.muted));
        ui.add_space(24.);
        self.navigate(ui, true);
        ui.with_layout(egui::Layout::bottom_up(egui::Align::Min), |ui| {
            ui.label(
                RichText::new(if cfg!(windows) {
                    "Windows desktop"
                } else {
                    "Linux desktop"
                })
                .size(12.)
                .color(p.muted),
            );
            self.theme_button(ui);
        });
    }

    fn theme_button(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        let (image, label) = if self.dark {
            (icons::sun(p.muted), "Light appearance")
        } else {
            (icons::moon(p.muted), "Dark appearance")
        };
        if ui
            .add(egui::Button::image_and_text(image, label).frame_when_inactive(false))
            .clicked()
        {
            self.dark = !self.dark;
            style::apply(ui.ctx(), self.dark);
        }
    }

    fn compact_navigation(&mut self, ui: &mut egui::Ui) {
        let p = style::Palette::from_ui(ui);
        egui::Frame::new()
            .fill(p.surface)
            .inner_margin(egui::Margin::symmetric(12, 8))
            .show(ui, |ui| {
                ui.set_min_width(ui.available_width());
                ui.horizontal_wrapped(|ui| {
                    self.brand(ui);
                    self.theme_button(ui);
                });
                ui.horizontal_wrapped(|ui| self.navigate(ui, false));
            });
    }

    fn content(&mut self, ui: &mut egui::Ui, compact: bool) {
        let p = style::Palette::from_ui(ui);
        if compact {
            self.compact_navigation(ui);
        }
        egui::Frame::new()
            .fill(p.base)
            .inner_margin(egui::Margin::same(if compact { 12 } else { 24 }))
            .show(ui, |ui| {
                if self.browser.active() {
                    self.browser.status_bar(ui);
                    ui.add_space(4.);
                }
                page_scroll(ui, self.page.label(), |ui| {
                    ui.label(
                        RichText::new(self.page.label())
                            .size(if compact { 25. } else { 30. })
                            .strong(),
                    );
                    ui.label(
                        RichText::new(self.page.description())
                            .size(15.)
                            .color(p.muted),
                    );
                    ui.add_space(12.);
                    match self.page {
                        Page::Projects => self.console.projects(ui),
                        Page::Browser => self.browser.render(ui),
                        Page::Jobs => self.console.jobs(ui, self.browser.host()),
                        Page::Settings => self.console.diagnostics(ui),
                    }
                });
            });
        if self.console.take_open_settings() {
            self.page = Page::Settings;
        }
    }
}

fn page_scroll(
    ui: &mut egui::Ui,
    page: &'static str,
    render: impl FnOnce(&mut egui::Ui),
) -> egui::scroll_area::ScrollAreaOutput<()> {
    egui::ScrollArea::vertical()
        .id_salt(page)
        .auto_shrink([false, false])
        .show(ui, |ui| {
            // set_max_width assigns a width; it does not cap the existing viewport.
            ui.set_max_width(ui.available_width().min(1100.));
            render(ui);
        })
}

impl eframe::App for Desktop {
    fn logic(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        self.browser.poll(ctx);
    }

    fn ui(&mut self, ui: &mut egui::Ui, _: &mut eframe::Frame) {
        let p = style::Palette::from_ui(ui);
        let wide = use_sidebar(ui.available_width());
        if wide {
            egui::Panel::left("localtest-sidebar")
                .exact_size(202.)
                .resizable(false)
                .frame(
                    egui::Frame::new()
                        .fill(p.surface)
                        .inner_margin(egui::Margin::symmetric(12, 16)),
                )
                .show(ui, |ui| self.sidebar(ui));
        }
        egui::CentralPanel::no_frame().show(ui, |ui| self.content(ui, !wide));
    }

    fn save(&mut self, storage: &mut dyn eframe::Storage) {
        storage.set_string("dark-mode", self.dark.to_string());
        self.browser.save(storage);
        self.console.save(storage);
    }
}

fn main() -> eframe::Result {
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1080., 780.])
            .with_min_inner_size([360., 380.]),
        ..Default::default()
    };
    eframe::run_native(
        "Localtest Companion",
        options,
        Box::new(|cc| Ok(Box::new(Desktop::new(cc)))),
    )
}

#[cfg(test)]
mod tests {
    use super::{egui, page_scroll, style, use_sidebar};

    #[test]
    fn cards_fit_inside_the_scroll_viewport_with_a_sidebar_and_scrollbar() {
        for width in [360., 680., 1128., 1600.] {
            let ctx = egui::Context::default();
            let text = "/very-long-workspace-path".repeat(12);
            for _ in 0..2 {
                let input = egui::RawInput {
                    screen_rect: Some(egui::Rect::from_min_size(
                        egui::Pos2::ZERO,
                        egui::vec2(width, 420.),
                    )),
                    ..Default::default()
                };
                let mut frame = ctx.run_ui(input, |ui| {
                    if use_sidebar(width) {
                        egui::Panel::left("sidebar").exact_size(202.).show(ui, |_| {});
                    }
                    egui::CentralPanel::default().show(ui, |ui| {
                        let output = page_scroll(ui, "test-page", |ui| {
                            for _ in 0..8 {
                                style::surface(ui, |ui| {
                                    ui.heading("Workspace connection");
                                    ui.label(&text);
                                });
                            }
                        });
                        let available = output.inner_rect.width().min(1100.);
                        assert!(
                            (output.content_size.x - available).abs() <= 1.,
                            "a card extends past the page at {width}px: content {}, available {available}",
                            output.content_size.x,
                        );
                        assert!(output.content_size.y > output.inner_rect.height());
                    });
                });
                frame.textures_delta.clear();
            }
        }
    }

    #[test]
    fn narrow_windows_use_visible_top_navigation() {
        for width in [360., 600., 800., 979.] {
            assert!(!super::use_sidebar(width));
        }
        for width in [980., 1128., 1440.] {
            assert!(super::use_sidebar(width));
        }
    }
}
