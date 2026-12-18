//! Design-space scene shared by the native presenter and offline SVG replay.
use jet_display::{Alert, CameraPreview, Frame};

pub const WIDTH: i32 = 1920;
pub const HEIGHT: i32 = 480;

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct Color(pub u8, pub u8, pub u8, pub u8);

const WHITE: Color = Color(255, 255, 255, 255);
const BLACK: Color = Color(0, 0, 0, 255);
const CRITICAL: Color = Color(183, 0, 24, 255);
const MUTED: Color = Color(155, 160, 165, 255);
const AMBER: Color = Color(255, 205, 70, 255);
const BSD: Color = Color(255, 30, 30, 255);
const LDW: Color = Color(255, 150, 30, 255);
const SIDE: Color = Color(106, 231, 245, 255);

#[derive(Clone, Copy, Debug)]
pub enum Anchor {
    Left,
    Center,
    Right,
}

pub trait Painter {
    fn camera(&mut self, _: &CameraPreview, _: [f32; 4]) -> bool {
        false
    }
    fn rect(&mut self, x: f32, y: f32, w: f32, h: f32, color: Color);
    fn gradient(&mut self, x: f32, y: f32, w: f32, h: f32, left: Color, right: Color);
    fn triangle(&mut self, points: [[f32; 2]; 3], color: Color);
    fn circle(&mut self, x: f32, y: f32, radius: f32, color: Color);
    fn line(&mut self, from: [f32; 2], to: [f32; 2], thickness: f32, color: Color);
    fn measure(&self, text: &str, size: f32) -> f32;
    fn text(
        &mut self,
        text: &str,
        x: f32,
        y: f32,
        size: f32,
        max_width: f32,
        anchor: Anchor,
        color: Color,
    );
}

pub fn draw(p: &mut impl Painter, frame: &Frame) {
    if let Some(alert) = frame.alert.as_ref().filter(|a| a.status == 2) {
        // Critical is final and opaque. No lower-priority drawing survives.
        p.rect(0.0, 0.0, WIDTH as f32, HEIGHT as f32, CRITICAL);
        draw_attention(
            p,
            960.0,
            94.0,
            136.0
                * if alert.attention_scale > 0.0 {
                    alert.attention_scale
                } else {
                    1.0
                },
        );
        let (title, detail) = alert_copy(alert, frame.korean);
        let title = if title.is_empty() {
            tr(frame, "즉시 직접 운전하세요", "TAKE CONTROL IMMEDIATELY")
        } else {
            title
        };
        let title_y = if detail.is_empty() { 270.0 } else { 244.0 };
        p.text(title, 960.0, title_y, 84.0, 1760.0, Anchor::Center, WHITE);
        p.text(detail, 960.0, 350.0, 44.0, 1760.0, Anchor::Center, WHITE);
        return;
    }

    let (background, ink, panel, faint) = if frame.light {
        (
            Color(244, 246, 248, 255),
            Color(20, 24, 28, 255),
            Color(250, 251, 252, 255),
            Color(104, 112, 120, 255),
        )
    } else {
        (
            BLACK,
            Color(238, 242, 247, 255),
            Color(18, 23, 29, 255),
            Color(150, 160, 172, 255),
        )
    };
    p.rect(0.0, 0.0, WIDTH as f32, HEIGHT as f32, background);
    let driving_x = if frame.swap { 796.0 } else { 0.0 };
    let dashboard = frame.dashboard_supported || frame.preview_dashboard;
    let camera_drawn = frame.camera.as_ref().is_some_and(|camera| {
        let rect = [driving_x, 0.0, 1124.0, HEIGHT as f32];
        if !p.camera(camera, rect) {
            return false;
        }
        p.rect(rect[0], rect[1], rect[2], rect[3], Color(0, 0, 0, 32));
        true
    });
    if dashboard {
        if frame.gear == Some("R") {
            p.text("R", 620.0, 250.0, 175.0, 240.0, Anchor::Center, ink);
            p.rect(818.0, 158.0, 3.0, 182.0, faint);
            p.text(
                tr(frame, "후진", "Reverse"),
                885.0,
                225.0,
                62.0,
                900.0,
                Anchor::Left,
                ink,
            );
            p.text(
                tr(
                    frame,
                    "차량 후방 카메라와 주변을 확인하세요",
                    "Check the vehicle’s rear camera and surroundings",
                ),
                885.0,
                300.0,
                29.0,
                950.0,
                Anchor::Left,
                ink,
            );
        } else {
            draw_battery(
                p,
                frame,
                if frame.swap { 4.0 } else { 1124.0 },
                panel,
                ink,
                faint,
            );
            let convert = |speed: f64| {
                if frame.metric == Some(false) {
                    speed / 1.609344
                } else {
                    speed
                }
            };
            let displayed = frame
                .speed
                .map(|s| format!("{:.0}", convert(s)))
                .unwrap_or_else(|| "--".into());
            let unit = match frame.metric {
                Some(true) => "km/h",
                Some(false) => "mph",
                None => "",
            };
            let x = driving_x + 28.0;
            let size = if displayed.len() >= 3 { 88.0 } else { 100.0 };
            p.text(&displayed, x, 302.0, size, 220.0, Anchor::Left, ink);
            if frame.speed.is_some() {
                let unit_x = x + p.measure(&displayed, size) + 9.0;
                p.text(unit, unit_x, 320.0, 27.0, 100.0, Anchor::Left, ink);
                let mut gear_x = x;
                if let Some(speed) = frame.cruise_speed {
                    let set = format!("{:.0}", convert(speed));
                    p.text("SET", x, 377.0, 26.0, 80.0, Anchor::Left, MUTED);
                    let value_x = x + p.measure("SET", 26.0) + 6.0;
                    p.text(&set, value_x, 375.0, 38.0, 110.0, Anchor::Left, MUTED);
                    gear_x = value_x + p.measure(&set, 38.0) + 12.0;
                    p.rect(gear_x, 366.0, 2.0, 18.0, Color(133, 147, 158, 255));
                    gear_x += 13.0;
                }
                p.text(
                    frame.gear.unwrap_or(""),
                    gear_x,
                    375.0,
                    36.0,
                    70.0,
                    Anchor::Left,
                    ink,
                );
            }
        }
        for (side, active) in frame.blink.into_iter().enumerate() {
            if active {
                let (x, direction) = if side == 0 {
                    (610.0, -1.0)
                } else {
                    (1310.0, 1.0)
                };
                let color = Color(95, 255, 136, 255);
                let head = [
                    [x + direction * 45.0, 72.0],
                    [x - direction * 3.0, 34.0],
                    [x - direction * 3.0, 110.0],
                ];
                p.triangle(
                    if side == 0 {
                        [head[0], head[2], head[1]]
                    } else {
                        head
                    },
                    color,
                );
                p.rect(x - 24.0, 61.0, 48.0, 22.0, color);
            }
        }
    }
    if frame.preview_dashboard
        && frame.gear == Some("D")
        && frame.speed.is_some()
        && !camera_drawn
        && frame.alert.is_none()
        && frame.steering_warning == 0
    {
        p.rect(driving_x, 0.0, 1124.0, 32.0, BLACK);
        p.text(
            tr(frame, "카메라 영상 연결 대기", "Camera preview unavailable"),
            driving_x + 562.0,
            16.0,
            22.0,
            1084.0,
            Anchor::Center,
            AMBER,
        );
    }
    if !frame.packet_fresh || !dashboard || frame.speed.is_none() {
        let message = if !frame.packet_fresh || (dashboard && frame.speed.is_none()) {
            tr(
                frame,
                "콤마 데이터 연결 대기 · 차량 정보 없음",
                "Waiting for comma data · Vehicle data unavailable",
            )
        } else {
            tr(
                frame,
                "네이티브 시험 화면에서 지원하지 않는 모드",
                "Display mode unavailable in native preview",
            )
        };
        p.rect(0.0, 0.0, 1920.0, 32.0, BLACK);
        p.text(message, 960.0, 16.0, 22.0, 1880.0, Anchor::Center, AMBER);
    }
    if dashboard {
        for side in 0..2 {
            if frame.bsd[side] || frame.ldw[side] {
                let core = if frame.bsd[side] { BSD } else { LDW };
                let tint = Color(core.0, core.1, core.2, 96);
                let clear = Color(core.0, core.1, core.2, 0);
                gradient(p, side, 0.0, 480.0, tint, clear);
                if frame.bsd_bracket[side] || frame.ldw[side] {
                    for (width, alpha) in [(48.0, 76), (24.0, 255)] {
                        let ink = Color(core.0, core.1, core.2, alpha);
                        p.rect(
                            if side == 0 { 0.0 } else { 1920.0 - width },
                            width,
                            width,
                            480.0 - 2.0 * width,
                            ink,
                        );
                        gradient(p, side, 0.0, width, ink, clear);
                        gradient(p, side, 480.0 - width, width, ink, clear);
                    }
                }
            } else if frame.side_object[side] {
                let x = if side == 0 { 0.0 } else { 1838.0 };
                p.rect(x, 218.0, 82.0, 44.0, Color(6, 30, 45, 230));
                p.rect(if side == 0 { x } else { x + 77.0 }, 218.0, 5.0, 44.0, SIDE);
                p.text(
                    tr(frame, "옆 물체", "SIDE"),
                    x + 41.0,
                    240.0,
                    19.0,
                    76.0,
                    Anchor::Center,
                    SIDE,
                );
            }
        }
    }
    if let Some(alert) = frame.alert.as_ref() {
        draw_notice(p, frame, alert, driving_x);
    } else if dashboard && frame.steering_warning > 0 {
        draw_steering(
            p,
            frame.steering_warning,
            if frame.gear == Some("R") {
                960.0
            } else {
                driving_x + 562.0
            },
        );
    }
}

fn tr<'a>(frame: &Frame, ko: &'a str, en: &'a str) -> &'a str {
    if frame.korean {
        ko
    } else {
        en
    }
}

fn gradient(p: &mut impl Painter, side: usize, y: f32, h: f32, outer: Color, inner: Color) {
    let (x, left, right) = if side == 0 {
        (0.0, outer, inner)
    } else {
        (1280.0, inner, outer)
    };
    p.gradient(x, y, 640.0, h, left, right);
}

fn draw_attention(p: &mut impl Painter, x: f32, y: f32, height: f32) {
    p.triangle(
        [
            [x, y - height * 0.5],
            [x - height * 0.58, y + height * 0.5],
            [x + height * 0.58, y + height * 0.5],
        ],
        Color(255, 225, 91, 255),
    );
    let ink = Color(37, 27, 14, 255);
    p.rect(
        x - height * 0.065,
        y - height * 0.15,
        height * 0.13,
        height * 0.37,
        ink,
    );
    p.circle(x, y + height * 0.35, height * 0.064, ink);
}

fn alert_copy(alert: &Alert, korean: bool) -> (&str, &str) {
    if korean {
        match alert.kind.as_str() {
            "clusterSelfdriveStartup" => return ("오픈파일럿 사용 불가", "시작 대기 중"),
            "clusterSelfdriveTimeout" => return ("즉시 직접 운전하세요", "시스템 응답 없음"),
            "clusterSelfdriveReboot" => return ("시스템 응답 없음", "기기를 재부팅하세요"),
            _ => {}
        }
    }
    (&alert.title, &alert.detail)
}

fn draw_notice(p: &mut impl Painter, frame: &Frame, alert: &Alert, driving_x: f32) {
    let (mut title, mut detail) = alert_copy(alert, frame.korean);
    if title.is_empty() {
        title = detail;
        detail = "";
    }
    if title.is_empty() {
        return;
    }
    let (title_size, detail_size, width) = match alert.size {
        1 => (42.0, 24.0, 924.0),
        2 => (48.0, 28.0, 996.0),
        _ => (56.0, 32.0, 1024.0),
    };
    let x = driving_x + 562.0;
    if alert.attention_scale > 0.0 {
        draw_attention(
            p,
            x,
            114.0,
            (if alert.size == 3 { 118.0 } else { 96.0 }) * alert.attention_scale,
        );
    }
    let (title_y, detail_y) = if detail.is_empty() {
        (240.0, 240.0)
    } else if alert.size == 1 {
        (218.0, 267.0)
    } else {
        (210.0, 276.0)
    };
    let color = if alert.status == 1 { AMBER } else { WHITE };
    // Contrast plate replaces the legacy text-outline shader in the bench scene.
    p.rect(
        x - width / 2.0,
        title_y - title_size / 2.0 - 7.0,
        width,
        detail_y - title_y + title_size / 2.0 + detail_size / 2.0 + 14.0,
        Color(0, 0, 0, 178),
    );
    p.text(
        title,
        x,
        title_y,
        title_size,
        width - 24.0,
        Anchor::Center,
        color,
    );
    p.text(
        detail,
        x,
        detail_y,
        detail_size,
        width - 24.0,
        Anchor::Center,
        WHITE,
    );
}

fn temperature(v: Option<f64>) -> Color {
    let Some(v) = v else { return MUTED };
    match v.round_ties_even() as i32 {
        ..=4 => Color(95, 175, 255, 255),
        5..=9 => Color(160, 215, 255, 255),
        31..=34 => Color(255, 215, 70, 255),
        35.. => Color(255, 80, 80, 255),
        _ => WHITE,
    }
}

fn shown(v: Option<f64>, decimals: usize, suffix: &str) -> String {
    v.map_or_else(
        || format!("--{suffix}"),
        |v| {
            let n = format!("{v:.decimals$}");
            let n = if decimals > 0 {
                n.trim_end_matches('0').trim_end_matches('.')
            } else {
                &n
            };
            format!("{n}{suffix}")
        },
    )
}

fn draw_battery(
    p: &mut impl Painter,
    frame: &Frame,
    x: f32,
    panel: Color,
    ink: Color,
    faint: Color,
) {
    let b = &frame.battery;
    p.rect(x, 1.0, 792.0, 478.0, panel);
    p.text(
        tr(frame, "배터리", "Battery"),
        x + 24.0,
        32.0,
        27.0,
        250.0,
        Anchor::Left,
        ink,
    );
    p.text("SOC", x + 24.0, 76.0, 20.0, 110.0, Anchor::Left, faint);
    p.text(
        &shown(b.soc, 2, "%"),
        x + 277.2,
        121.0,
        66.0,
        245.0,
        Anchor::Right,
        ink,
    );
    let separator = x + (285.12 + 768.0) / 2.0;
    let max_x = (x + 285.12 + separator) * 0.5;
    let min_x = (separator + x + 768.0) * 0.5;
    if frame.light {
        p.rect(x + 285.12, 86.0, 482.88, 70.0, Color(18, 23, 29, 255));
    }
    for (cx, v, label) in [
        (max_x, b.max_temp, tr(frame, "최고", "Max")),
        (min_x, b.min_temp, tr(frame, "최저", "Min")),
    ] {
        p.text(label, cx, 76.0, 22.0, 210.0, Anchor::Center, faint);
        p.text(
            &shown(v, 0, "°C"),
            cx,
            121.0,
            66.0,
            220.0,
            Anchor::Center,
            temperature(v),
        );
    }
    p.text("|", separator, 121.0, 66.0, 24.0, Anchor::Center, MUTED);
    let spread = b.max_temp.zip(b.min_temp).map(|(max, min)| max - min);
    p.text(
        &format!("{} {}", tr(frame, "편차", "Spread"), shown(spread, 0, "°C")),
        separator + 16.0,
        169.0,
        20.0,
        210.0,
        Anchor::Left,
        faint,
    );
    let (used, label) = if b.used.is_some_and(|v| v < 0.0) {
        (b.used.map(f64::abs), tr(frame, "증가", "Gain"))
    } else {
        (b.used, tr(frame, "사용", "Used"))
    };
    p.text(
        &format!("{label} {}", shown(used, 1, "%")),
        x + 237.6,
        169.0,
        28.0,
        210.0,
        Anchor::Right,
        faint,
    );
    for (y, label, value, color) in [
        (
            201.0,
            tr(frame, "배터리 출력", "Pack power"),
            shown(b.power, 2, " kW"),
            ink,
        ),
        (
            231.0,
            tr(frame, "냉각수", "Coolant"),
            shown(b.coolant, 0, "°C"),
            temperature(b.coolant),
        ),
    ] {
        p.line([x + 24.0, y - 15.0], [x + 768.0, y - 15.0], 1.0, faint);
        p.text(label, x + 24.0, y, 20.0, 320.0, Anchor::Left, ink);
        p.text(&value, x + 768.0, y, 28.0, 320.0, Anchor::Right, color);
    }
}

fn draw_steering(p: &mut impl Painter, stage: u64, x: f32) {
    let (title, detail, width, height, back, accent) = match stage {
        1 => (
            "조향 요구량 높음",
            "",
            500.0,
            76.0,
            Color(77, 46, 9, 255),
            Color(255, 184, 66, 255),
        ),
        2 => (
            "전방 주시, 조향 요구량 높음",
            "",
            620.0,
            76.0,
            Color(156, 18, 27, 255),
            Color(255, 78, 85, 255),
        ),
        3 => (
            "조향각 한계",
            "직접 조향하세요",
            660.0,
            112.0,
            Color(156, 18, 27, 255),
            Color(255, 78, 85, 255),
        ),
        _ => return,
    };
    let left = x - width * 0.5;
    p.rect(left, 82.0, width, height, back);
    p.rect(left + 14.0, 99.0, 5.0, height - 34.0, accent);
    p.text(
        title,
        x + 5.0,
        82.0 + height * if detail.is_empty() { 0.5 } else { 0.34 },
        if detail.is_empty() { 46.0 } else { 40.0 },
        width - 44.0,
        Anchor::Center,
        WHITE,
    );
    p.text(
        detail,
        x + 5.0,
        82.0 + height * 0.73,
        32.0,
        width - 44.0,
        Anchor::Center,
        WHITE,
    );
}
