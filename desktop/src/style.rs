use eframe::egui::{self, Color32, RichText};
use shadcn_egui::{
    FontName, Style, Theme,
    components::{
        button::{Button, ButtonVariant},
        input::Input,
    },
};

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
                base: c(26, 27, 29),
                surface: c(32, 33, 35),
                subtle: c(40, 41, 44),
                border: c(58, 60, 63),
                text: c(239, 239, 237),
                muted: c(172, 173, 176),
                accent: c(173, 199, 255),
                selected: c(48, 57, 78),
                primary: c(238, 239, 242),
                on_primary: c(28, 29, 33),
                warning: c(239, 198, 129),
                danger: c(251, 165, 157),
            }
        } else {
            Self {
                base: c(252, 252, 250),
                surface: c(246, 246, 243),
                subtle: c(238, 238, 234),
                border: c(218, 219, 215),
                text: c(28, 29, 33),
                muted: c(87, 89, 95),
                accent: c(40, 79, 156),
                selected: c(231, 236, 248),
                primary: c(39, 43, 52),
                on_primary: c(255, 255, 255),
                warning: c(116, 72, 15),
                danger: c(158, 40, 41),
            }
        }
    }

    pub fn from_ui(ui: &egui::Ui) -> Self {
        Self::new(ui.visuals().dark_mode)
    }

    fn kit(dark: bool) -> shadcn_egui::Palette {
        let p = Self::new(dark);
        shadcn_egui::Palette {
            background: p.base,
            foreground: p.text,
            card: p.surface,
            card_foreground: p.text,
            popover: p.base,
            popover_foreground: p.text,
            primary: p.primary,
            primary_foreground: p.on_primary,
            secondary: p.subtle,
            secondary_foreground: p.text,
            muted: p.surface,
            muted_foreground: p.muted,
            accent: p.selected,
            accent_foreground: p.accent,
            destructive: if dark {
                Color32::from_rgb(122, 42, 41)
            } else {
                p.danger
            },
            destructive_foreground: Color32::WHITE,
            border: p.border,
            input: p.border,
            ring: p.accent,
            ..if dark {
                shadcn_egui::Palette::dark()
            } else {
                shadcn_egui::Palette::light()
            }
        }
    }
}

pub fn apply(ctx: &egui::Context, dark: bool) {
    let mut theme = Theme::new(Style::nova(), Palette::kit(false), Palette::kit(true), 7.);
    if let Some(plex) = shadcn_egui::fonts::files(FontName::IbmPlexSans) {
        theme = theme.fonts(plex, None);
    }
    theme.apply(ctx);
    for (mode, dark) in [(egui::Theme::Light, false), (egui::Theme::Dark, true)] {
        let p = Palette::new(dark);
        ctx.style_mut_of(mode, |s| {
            s.spacing.item_spacing = egui::vec2(8., 8.);
            s.spacing.button_padding = egui::vec2(12., 6.);
            s.spacing.interact_size.y = 34.;
            s.interaction.selectable_labels = false;
            s.visuals.hyperlink_color = p.accent;
            s.visuals.error_fg_color = p.danger;
            s.visuals.warn_fg_color = p.warning;
        });
    }
    set_mode(ctx, dark);
}

pub fn set_mode(ctx: &egui::Context, dark: bool) {
    ctx.set_theme(if dark {
        egui::Theme::Dark
    } else {
        egui::Theme::Light
    });
}

pub fn section(ui: &mut egui::Ui, content: impl FnOnce(&mut egui::Ui)) {
    ui.add_space(8.);
    ui.separator();
    ui.add_space(8.);
    ui.scope(content);
    ui.add_space(8.);
}

pub fn surface(ui: &mut egui::Ui, content: impl FnOnce(&mut egui::Ui)) {
    let p = Palette::from_ui(ui);
    egui::Frame::new()
        .fill(p.surface)
        .stroke(egui::Stroke::new(1_f32, p.border))
        .corner_radius(6)
        .inner_margin(egui::Margin::same(16))
        .show(ui, |ui| {
            ui.set_min_width(ui.available_width());
            content(ui);
        });
}

pub fn primary(text: &str) -> Button {
    Button::new(text)
}

pub fn secondary(text: &str) -> Button {
    Button::new(text).variant(ButtonVariant::Outline)
}
pub fn quiet(text: &str) -> Button {
    Button::new(text).variant(ButtonVariant::Ghost)
}
pub fn destructive(text: &str) -> Button {
    Button::new(text).variant(ButtonVariant::Destructive)
}

pub fn field<'a>(ui: &egui::Ui, value: &'a mut dyn egui::TextBuffer, max_width: f32) -> Input<'a> {
    Input::new(value).max_width(ui.available_width().min(max_width).max(0.))
}

pub fn status(ui: &mut egui::Ui, text: &str, color: Color32) {
    let (dot, _) = ui.allocate_exact_size(egui::vec2(8., 8.), egui::Sense::hover());
    ui.painter().circle_filled(dot.center(), 3., color);
    ui.label(RichText::new(text).color(color));
}
