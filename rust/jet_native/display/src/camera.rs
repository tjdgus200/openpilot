//! Offline HUD camera previews carried by the existing v1 relay snapshot.
use crate::wire::base64;
use serde::Serialize;
use serde_json::Value;

const WIDTH: u16 = 384;
const HEIGHT: u16 = 240;
const JPEG_LIMIT: usize = 20 * 1024;
const IMAGE_TTL: f64 = 0.3;
const CAPTURE_TTL: f64 = 0.35;

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
pub enum CameraStream {
    Road,
    Wide,
}

#[derive(Debug, Serialize)]
pub struct CameraPreview {
    pub stream: CameraStream,
    pub frame_id: u32,
    pub source_width: u16,
    pub source_height: u16,
    pub image_age: f64,
    pub zoom_factor: f32,
    pub capture_age: Option<f64>,
    #[serde(skip)]
    pub jpeg: Vec<u8>,
}

#[derive(Clone, Copy)]
struct Observation {
    id: u32,
    source_stamp: f64,
    released_at: f64,
    camera_capture: Option<f64>,
}

#[derive(Default)]
pub(crate) struct CameraReader {
    selected_wide: bool,
    observed: [Option<Observation>; 2],
}

impl CameraReader {
    pub fn preview(
        &mut self,
        mode: u8,
        raw_speed_kph: f64,
        cameras: &Value,
        sent: f64,
        received: f64,
        now: f64,
    ) -> Option<CameraPreview> {
        self.selected_wide = match mode {
            2 => false,
            3 => true,
            4 if self.selected_wide => raw_speed_kph < 56.0,
            4 => raw_speed_kph <= 36.0,
            _ => return None,
        };
        let (name, stream) = if self.selected_wide {
            ("wide", CameraStream::Wide)
        } else {
            ("road", CameraStream::Road)
        };
        let data = &cameras[name];
        if data["width"].as_u64() != Some(u64::from(WIDTH))
            || data["height"].as_u64() != Some(u64::from(HEIGHT))
        {
            return None;
        }
        let id = u32::try_from(data["frame"].as_u64()?).ok()?;
        let stamp = data["time"].as_f64()?;
        let age = sent - stamp;
        if !(0.0..IMAGE_TTL).contains(&age) {
            return None;
        }

        let (source_width, source_height, mut capture) = if data.get("capture_time").is_some() {
            let capture = data["capture_time"].as_f64()?;
            let capture_age = sent - capture;
            if !(0.0..=CAPTURE_TTL).contains(&capture_age) {
                return None;
            }
            (
                dimension(&data["source_width"])?,
                dimension(&data["source_height"])?,
                Some((capture, received - capture_age)),
            )
        } else {
            (WIDTH, HEIGHT, None)
        };
        let mut released_at = received - age;
        let cache = &mut self.observed[usize::from(self.selected_wide)];
        if let Some(previous) = cache {
            let identity = capture.map_or(stamp, |(capture, _)| capture);
            if previous.id == id && previous.source_stamp == identity {
                // A repeated relay message may convey the same underlying image
                // with a new receiver header. It must not renew either lease.
                released_at = released_at.min(previous.released_at);
                if let Some((_, local)) = &mut capture {
                    *local = local.min(previous.camera_capture.unwrap_or(*local));
                }
            }
        }
        let frame_age = now - released_at;
        let capture_age = capture.map(|(_, local)| now - local);
        if !(0.0..IMAGE_TTL).contains(&frame_age)
            || capture_age.is_some_and(|age| !(0.0..=CAPTURE_TTL).contains(&age))
        {
            return None;
        }

        let encoded = data["jpeg"].as_str()?;
        if encoded.len() > JPEG_LIMIT.div_ceil(3) * 4 {
            return None;
        }
        let jpeg = base64(encoded)?;
        if jpeg.len() > JPEG_LIMIT || !baseline_preview_dimensions(&jpeg) {
            return None;
        }
        *cache = Some(Observation {
            id,
            source_stamp: capture.map_or(stamp, |(stamp, _)| stamp),
            released_at,
            camera_capture: capture.map(|(_, local)| local),
        });
        let ratio = (raw_speed_kph / 56.0).clamp(0.0, 1.0);
        let zoom_factor = if self.selected_wide {
            (1.0 + 0.55 * ratio * ratio * (3.0 - 2.0 * ratio)) as f32
        } else {
            1.0
        };
        Some(CameraPreview {
            stream,
            frame_id: id,
            source_width,
            source_height,
            image_age: frame_age,
            zoom_factor,
            capture_age,
            jpeg,
        })
    }
}

fn dimension(value: &Value) -> Option<u16> {
    let value = u16::try_from(value.as_u64()?).ok()?;
    (1..=4096).contains(&value).then_some(value)
}

fn baseline_preview_dimensions(bytes: &[u8]) -> bool {
    let Some(mut rest) = bytes.strip_prefix(&[0xff, 0xd8]) else {
        return false;
    };
    if !rest.ends_with(&[0xff, 0xd9]) {
        return false;
    }
    // Inspect dimensions before calling the native JPEG decoder, so a valid
    // small envelope cannot request a very large decoded image allocation.
    let mut valid_start = false;
    while let Some(marker) = rest.strip_prefix(&[0xff]) {
        let Some((&kind, fields)) = marker.split_first() else {
            return false;
        };
        if kind == 0xff {
            rest = marker;
            continue;
        }
        let Some(header) = fields.get(..2) else {
            return false;
        };
        let size = usize::from(u16::from_be_bytes([header[0], header[1]]));
        if size < 2 || fields.len() < size {
            return false;
        }
        match kind {
            0xc0 if !valid_start && size == 17 => {
                let height = u16::from_be_bytes([fields[3], fields[4]]);
                let width = u16::from_be_bytes([fields[5], fields[6]]);
                if (width, height) != (WIDTH, HEIGHT) || fields[2] != 8 || fields[7] != 3 {
                    return false;
                }
                valid_start = true;
            }
            0xc0..=0xcf if !matches!(kind, 0xc4 | 0xcc) => return false,
            0xda => return valid_start && fields.len() > size + 2,
            _ => (),
        }
        rest = &fields[size..];
    }
    false
}
