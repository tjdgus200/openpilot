use crate::scene::{Anchor, Color, Painter, HEIGHT, WIDTH};
use std::fmt::Write;

pub struct Svg {
    body: String,
    gradients: usize,
}

impl Svg {
    pub fn new() -> Self {
        Self {
            body: format!(
                r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" height="{HEIGHT}">"#
            ),
            gradients: 0,
        }
    }

    pub fn finish(mut self) -> String {
        self.body.push_str("</svg>\n");
        self.body
    }
}

fn rgb(Color(r, g, b, _): Color) -> String {
    format!("#{r:02x}{g:02x}{b:02x}")
}

fn opacity(c: Color) -> f32 {
    f32::from(c.3) / 255.0
}

impl Painter for Svg {
    fn rect(&mut self, x: f32, y: f32, w: f32, h: f32, color: Color) {
        let _ = write!(
            self.body,
            r#"<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{}" fill-opacity="{}"/>"#,
            rgb(color),
            opacity(color)
        );
    }

    fn gradient(&mut self, x: f32, y: f32, w: f32, h: f32, left: Color, right: Color) {
        self.gradients += 1;
        let id = self.gradients;
        let _ = write!(
            self.body,
            r#"<defs><linearGradient id="g{id}"><stop offset="0" stop-color="{}" stop-opacity="{}"/><stop offset="1" stop-color="{}" stop-opacity="{}"/></linearGradient></defs><rect x="{x}" y="{y}" width="{w}" height="{h}" fill="url(#g{id})"/>"#,
            rgb(left),
            opacity(left),
            rgb(right),
            opacity(right)
        );
    }

    fn triangle(&mut self, [[ax, ay], [bx, by], [cx, cy]]: [[f32; 2]; 3], color: Color) {
        let _ = write!(
            self.body,
            r#"<polygon points="{ax},{ay} {bx},{by} {cx},{cy}" fill="{}"/>"#,
            rgb(color)
        );
    }

    fn circle(&mut self, x: f32, y: f32, radius: f32, color: Color) {
        let _ = write!(
            self.body,
            r#"<circle cx="{x}" cy="{y}" r="{radius}" fill="{}"/>"#,
            rgb(color)
        );
    }

    fn line(&mut self, [x1, y1]: [f32; 2], [x2, y2]: [f32; 2], thickness: f32, color: Color) {
        let _ = write!(
            self.body,
            r#"<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke-width="{thickness}" stroke="{}"/>"#,
            rgb(color)
        );
    }

    fn measure(&self, text: &str, size: f32) -> f32 {
        size * text
            .chars()
            .map(|c| if c.is_ascii() { 0.63 } else { 1.0 })
            .sum::<f32>()
    }

    fn text(
        &mut self,
        text: &str,
        x: f32,
        y: f32,
        size: f32,
        max_width: f32,
        anchor: Anchor,
        color: Color,
    ) {
        if text.is_empty() {
            return;
        }
        let anchor = match anchor {
            Anchor::Left => "start",
            Anchor::Center => "middle",
            Anchor::Right => "end",
        };
        let text_width = text
            .chars()
            .map(|c| if c.is_ascii() { 0.63 } else { 1.0 })
            .sum::<f32>();
        let size = size.min(max_width / text_width);
        let escaped = text
            .replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;");
        let _ = write!(
            self.body,
            r#"<text x="{x}" y="{y}" font-family="KaiGen Gothic KR, Noto Sans KR, sans-serif" font-weight="bold" font-size="{size}" dominant-baseline="central" text-anchor="{anchor}" fill="{}">{escaped}</text>"#,
            rgb(color)
        );
    }
}
