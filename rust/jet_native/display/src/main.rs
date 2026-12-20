#[cfg(target_os = "linux")]
mod native;
mod scene;
mod svg;
#[cfg(target_os = "linux")]
mod usb;

use jet_display::Reader;
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::ExitCode,
};

const USAGE: &str = "jet-display --inspect PACKET MONOTONIC_SECONDS [--svg FILE]\n\
                     jet-display --window --font FILE [--packet FILE] [--raylib ABSOLUTE_SO] [--fps 10]\n\
                     jet-display --capture-camera --packet FILE --now SECONDS --font FILE --output PNG\n\
                     Window output is a local preview. It does not open a vehicle USB panel.";

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}\n{USAGE}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), String> {
    let mut args = env::args_os().skip(1);
    match args.next().as_ref().and_then(|s| s.to_str()) {
        Some("--help") => {
            println!("{USAGE}");
            Ok(())
        }
        Some("--inspect") => {
            let path = PathBuf::from(args.next().ok_or("missing packet path")?);
            let now: f64 = args
                .next()
                .and_then(|s| s.to_str()?.parse().ok())
                .ok_or("invalid current monotonic time")?;
            if !now.is_finite() || now < 0.0 {
                return Err("invalid current monotonic time".into());
            }
            let frame = Reader::default().read(&path, now);
            if let Some(flag) = args.next() {
                if flag != "--svg" {
                    return Err("expected --svg FILE".into());
                }
                let output = PathBuf::from(args.next().ok_or("missing SVG path")?);
                if args.next().is_some() || output == path {
                    return Err("invalid SVG output path".into());
                }
                let mut svg = svg::Svg::new();
                scene::draw(&mut svg, &frame);
                // Refuse to replace files during an offline replay.
                use std::io::Write;
                fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(output)
                    .and_then(|mut f| f.write_all(svg.finish().as_bytes()))
                    .map_err(|e| e.to_string())?;
            }
            println!(
                "{}",
                serde_json::to_string_pretty(&frame).map_err(|e| e.to_string())?
            );
            Ok(())
        }
        Some(mode @ ("--window" | "--panel" | "--capture" | "--capture-camera")) => {
            let mut font = None;
            let mut packet = None;
            let mut raylib = None;
            let mut fps = 10;
            let mut jpeg = None;
            let mut output = None;
            let mut now = None;
            while let Some(flag) = args.next() {
                let value = args.next().ok_or("missing window option value")?;
                match flag.to_str() {
                    Some("--font") => font = Some(PathBuf::from(value)),
                    Some("--packet") => packet = Some(PathBuf::from(value)),
                    Some("--raylib") => raylib = Some(PathBuf::from(value)),
                    Some("--turbojpeg") => jpeg = Some(PathBuf::from(value)),
                    Some("--output") => output = Some(PathBuf::from(value)),
                    Some("--now") => {
                        now = value
                            .to_str()
                            .and_then(|s| s.parse::<f64>().ok())
                            .filter(|v| v.is_finite() && *v >= 0.0)
                    }
                    Some("--fps") => {
                        fps = value
                            .to_str()
                            .and_then(|s| s.parse().ok())
                            .ok_or("invalid FPS")?
                    }
                    _ => return Err("unknown window option".into()),
                }
            }
            if !(5..=30).contains(&fps) {
                return Err("expected FPS 5–30".into());
            }
            let font = font.as_deref().ok_or("--font FILE is required")?;
            match mode {
                "--panel"
                    if packet.is_none()
                        && output.is_none()
                        && now.is_none()
                        && [10, 15, 20, 25, 30].contains(&fps) =>
                {
                    panel(
                        font,
                        raylib.as_deref(),
                        jpeg.as_deref().ok_or("--turbojpeg FILE is required")?,
                        fps,
                    )
                }
                "--capture" | "--capture-camera" if jpeg.is_none() => capture(
                    packet.as_deref().ok_or("--packet FILE is required")?,
                    now.ok_or("--now MONOTONIC_SECONDS is required")?,
                    font,
                    raylib.as_deref(),
                    output.as_deref().ok_or("--output PNG is required")?,
                    mode == "--capture-camera",
                ),
                "--window" if now.is_none() && output.is_none() && jpeg.is_none() => {
                    window(packet.as_deref(), font, raylib.as_deref(), fps)
                }
                _ => Err("options do not match the selected output mode".into()),
            }
        }
        _ => Err("choose --inspect or --window".into()),
    }
}

#[cfg(target_os = "linux")]
fn window(
    packet: Option<&Path>,
    font: &Path,
    raylib: Option<&Path>,
    fps: i32,
) -> Result<(), String> {
    native::run(packet, font, raylib, fps)
}

#[cfg(not(target_os = "linux"))]
fn window(_: Option<&Path>, _: &Path, _: Option<&Path>, _: i32) -> Result<(), String> {
    Err("window preview requires Linux".into())
}

#[cfg(target_os = "linux")]
fn capture(
    packet: &Path,
    now: f64,
    font: &Path,
    raylib: Option<&Path>,
    output: &Path,
    camera_preview: bool,
) -> Result<(), String> {
    native::capture(packet, now, font, raylib, output, camera_preview)
}

#[cfg(not(target_os = "linux"))]
fn capture(_: &Path, _: f64, _: &Path, _: Option<&Path>, _: &Path, _: bool) -> Result<(), String> {
    Err("native capture requires Linux".into())
}

#[cfg(target_os = "linux")]
fn panel(font: &Path, raylib: Option<&Path>, jpeg: &Path, fps: i32) -> Result<(), String> {
    native::run_panel(font, raylib, jpeg, fps)
}

#[cfg(not(target_os = "linux"))]
fn panel(_: &Path, _: Option<&Path>, _: &Path, _: i32) -> Result<(), String> {
    Err("USB panel output requires Linux".into())
}
