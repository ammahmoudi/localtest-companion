use eframe::egui::{self, Color32, RichText};

#[derive(Clone, Copy)]
pub struct Palette {
    pub base: Color32,
    pub surface: Color32,
    pub subtle: Color32,
    pub border: Color32,
    pub text: Color32,
    pub muted: Color32,
    pub accent: Color32,
    pub selected: Color32,
    pub primary: Color32,
    pub on_primary: Color32,
    pub warning: Color32,
    pub danger: Color32,
}

impl Palette {
    fn new(dark: bool) -> Self {
        let c = Color32::from_rgb;
        if dark {
            Self {
                base: c(28, 29, 31),
                surface: c(35, 36, 39),
                subtle: c(45, 47, 51),
                border: c(65, 69, 76),
                text: c(241, 243, 246),
                muted: c(173, 181, 193),
                accent: c(153, 202, 252),
                selected: c(45, 65, 91),
                primary: c(153, 202, 252),
                on_primary: c(17, 35, 57),
                warning: c(244, 202, 139),
                danger: c(255, 164, 157),
            }
        } else {
            Self {
                base: c(245, 246, 248),
                surface: c(255, 255, 255),
                subtle: c(235, 239, 244),
                border: c(207, 214, 223),
                text: c(25, 30, 39),
                muted: c(70, 83, 101),
                accent: c(15, 91, 158),
                selected: c(221, 235, 251),
                primary: c(15, 108, 189),
                on_primary: c(255, 255, 255),
                warning: c(124, 76, 11),
                danger: c(161, 41, 44),
            }
        }
    }

    pub fn from_ui(ui: &egui::Ui) -> Self {
        Self::new(ui.visuals().dark_mode)
    }
}

pub fn apply(ctx: &egui::Context, dark: bool) {
    let p = Palette::new(dark);
    let mut visuals = if dark {
        egui::Visuals::dark()
    } else {
        egui::Visuals::light()
    };
    visuals.panel_fill = p.base;
    visuals.window_fill = p.surface;
    visuals.extreme_bg_color = p.surface;
    visuals.faint_bg_color = p.subtle;
    visuals.hyperlink_color = p.accent;
    visuals.error_fg_color = p.danger;
    visuals.warn_fg_color = p.warning;
    visuals.selection.bg_fill = p.selected;
    visuals.selection.stroke = egui::Stroke::new(1.5_f32, p.accent);
    visuals.widgets.noninteractive.fg_stroke.color = p.text;
    for (state, background, border) in [
        (&mut visuals.widgets.inactive, p.surface, p.border),
        (&mut visuals.widgets.hovered, p.subtle, p.accent),
        (&mut visuals.widgets.active, p.selected, p.accent),
        (&mut visuals.widgets.open, p.subtle, p.accent),
    ] {
        state.bg_fill = background;
        state.weak_bg_fill = background;
        state.bg_stroke = egui::Stroke::new(1_f32, border);
        state.fg_stroke.color = p.text;
        state.corner_radius = egui::CornerRadius::same(6);
    }
    let theme = if dark {
        egui::Theme::Dark
    } else {
        egui::Theme::Light
    };
    ctx.set_visuals_of(theme, visuals);
    ctx.set_theme(theme);
    ctx.all_styles_mut(|s| {
        s.spacing.item_spacing = egui::vec2(8., 8.);
        s.spacing.button_padding = egui::vec2(12., 6.);
        s.spacing.interact_size.y = 36.;
        s.interaction.selectable_labels = false;
        s.text_styles
            .insert(egui::TextStyle::Body, egui::FontId::proportional(14.));
    });
}

pub fn surface(ui: &mut egui::Ui, content: impl FnOnce(&mut egui::Ui)) {
    let p = Palette::from_ui(ui);
    egui::Frame::new()
        .fill(p.surface)
        .stroke(egui::Stroke::new(1_f32, p.border))
        .corner_radius(10)
        .inner_margin(egui::Margin::same(16))
        .show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            content(ui);
        });
}

pub fn primary(ui: &egui::Ui, text: &str, enabled: bool) -> egui::Button<'static> {
    let p = Palette::from_ui(ui);
    egui::Button::new(RichText::new(text.to_owned()).strong().color(if enabled {
        p.on_primary
    } else {
        p.muted
    }))
    .fill(if enabled { p.primary } else { p.subtle })
}

pub fn status(ui: &mut egui::Ui, text: &str, color: Color32) {
    let (dot, _) = ui.allocate_exact_size(egui::vec2(9., 9.), egui::Sense::hover());
    ui.painter().circle_filled(dot.center(), 3.5, color);
    ui.label(RichText::new(text).strong().color(color));
}
