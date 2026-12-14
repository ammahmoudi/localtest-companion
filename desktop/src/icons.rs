use eframe::egui::{self, Color32};

// Microsoft Fluent System Icons, MIT licensed. The SVGs are included in the
// executable and egui's SVG loader caches them per requested size.
macro_rules! fluent_icon {
    ($name:ident, $file:literal) => {
        pub fn $name(color: Color32) -> egui::Image<'static> {
            egui::Image::new(egui::include_image!(concat!(
                "../assets/fluent/",
                $file,
                ".svg"
            )))
            .fit_to_exact_size(egui::vec2(18., 18.))
            .tint(color)
        }
    };
}

fluent_icon!(projects, "folder");
fluent_icon!(browser, "window");
fluent_icon!(jobs, "code");
fluent_icon!(settings, "settings");
fluent_icon!(link, "link");
fluent_icon!(sun, "weather_sunny");
fluent_icon!(moon, "weather_moon");
fluent_icon!(refresh, "arrow_sync");
fluent_icon!(copy, "copy");
fluent_icon!(arrow_right, "arrow_right");
