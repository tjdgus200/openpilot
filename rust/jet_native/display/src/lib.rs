use serde::Serialize;
use serde_json::Value;
use std::{
    fs::{File, Metadata},
    io::Read,
    path::Path,
};

mod camera;
#[cfg(target_os = "linux")]
pub mod media;
mod wire;
pub use camera::{CameraPreview, CameraStream};
use wire::{base64, bit, float_slot, u16_slot, u32_slot, Message};

pub const SNAPSHOT_PATH: &str = "/dev/shm/carrot-jetlink-hud.packet";
const MAX_BYTES: usize = 512 * 1024 + 8;
const MOTION_TTL: f64 = 0.3;
const LDW_CRITICAL_TTL_NS: u64 = 250_000_000;
const LDW_CRITICAL: &str = "pv5OemLaneDepartureBsd/permanent";

#[derive(Debug, Default, Serialize)]
pub struct Frame {
    pub packet_fresh: bool,
    pub pv5: bool,
    pub onroad: Option<bool>,
    pub parked_display: bool,
    pub orientation: u8,
    pub mirror: bool,
    pub brightness: Option<u8>,
    pub screen_mode: i32,
    pub metric: Option<bool>,
    pub korean: bool,
    pub light: bool,
    pub swap: bool,
    pub speed: Option<f64>,
    pub gear: Option<&'static str>,
    pub blink: [bool; 2],
    pub bsd: [bool; 2],
    pub bsd_bracket: [bool; 2],
    pub ldw: [bool; 2],
    pub side_object: [bool; 2],
    pub steering_warning: u64,
    pub enabled: Option<bool>,
    pub cruise_speed: Option<f64>,
    pub battery: Battery,
    pub model_frame_id: Option<u32>,
    pub path: Vec<[f32; 2]>,
    pub alert: Option<Alert>,
    pub dashboard_supported: bool,
    pub preview_dashboard: bool,
    pub camera: Option<CameraPreview>,
}

#[derive(Debug, Default, Serialize)]
pub struct Battery {
    pub soc: Option<f64>,
    pub power: Option<f64>,
    pub max_temp: Option<f64>,
    pub min_temp: Option<f64>,
    pub coolant: Option<f64>,
    pub used: Option<f64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Alert {
    pub status: u16,
    pub size: u16,
    pub title: String,
    pub detail: String,
    pub kind: String,
    pub attention_scale: f32,
}

struct Car {
    speed: f32,
    cluster_speed: f32,
    gear: Option<&'static str>,
    blink: [bool; 2],
    bsd: [bool; 2],
    cruise_speed: Option<f32>,
}

struct Selfdrive {
    enabled: bool,
    alert: Option<Alert>,
}

#[derive(Clone, Copy)]
struct Pulse {
    started: Option<f64>,
}

impl Pulse {
    fn shown(&mut self, active: bool, flash: bool, now: f64) -> bool {
        if !active || !flash {
            self.started = None;
            return active;
        }
        if self.started.is_none_or(|start| now < start) {
            self.started = Some(now);
        }
        ((now - self.started.unwrap_or(now)).rem_euclid(0.4) * 10.0 + 1e-8) as u32 % 4 < 2
    }
}

pub struct Reader {
    cached: Option<(PacketSignature, Packet)>,
    cluster_seen: bool,
    camera_preview: Option<camera::CameraReader>,
    initial_soc: Option<f64>,
    bsd_pulse: [Pulse; 2],
    ldw_pulse: [Pulse; 2],
    attention: Option<(String, f64)>,
    source_onroad_started: Option<f64>,
    last_selfdrive: Option<(f64, bool)>,
    last_speed: Option<(f64, f64, f64, usize)>,
}

impl Default for Reader {
    fn default() -> Self {
        Self {
            cached: None,
            cluster_seen: false,
            camera_preview: None,
            initial_soc: None,
            bsd_pulse: [Pulse { started: None }; 2],
            ldw_pulse: [Pulse { started: None }; 2],
            attention: None,
            source_onroad_started: None,
            last_selfdrive: None,
            last_speed: None,
        }
    }
}

#[derive(PartialEq)]
struct PacketSignature {
    len: u64,
    modified: Option<std::time::SystemTime>,
    #[cfg(unix)]
    identity: (u64, u64, i64, i64),
}

impl From<Metadata> for PacketSignature {
    fn from(meta: Metadata) -> Self {
        #[cfg(unix)]
        use std::os::unix::fs::MetadataExt;
        Self {
            len: meta.len(),
            modified: meta.modified().ok(),
            #[cfg(unix)]
            identity: (meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec()),
        }
    }
}

pub struct Packet {
    received_at: f64,
    record: Value,
    car: Option<Car>,
    selfdrive: Option<Selfdrive>,
    pv5: bool,
    model_frame_id: Option<u32>,
    path: Vec<[f32; 2]>,
}

impl Packet {
    pub fn parse(bytes: &[u8], now: f64) -> Option<Self> {
        if bytes.len() > MAX_BYTES {
            return None;
        }
        let received_at = f64::from_le_bytes(bytes.get(..8)?.try_into().ok()?);
        if !((0.0..0.5).contains(&(now - received_at))) {
            return None;
        }
        let record: Value = serde_json::from_slice(bytes.get(8..)?).ok()?;
        if record["version"].as_u64() != Some(1) || finite(&record["sent"])? <= 0.0 {
            return None;
        }
        for name in ["events", "params", "mono", "received", "valid", "alive"] {
            record[name].as_object()?;
        }
        let car = decode(&record, "carState", 21, |msg, event| {
            let data = msg.data(event);
            let gear = match u16_slot(data, 5)? {
                1 => Some("P"),
                2 => Some("D"),
                3 => Some("N"),
                4 => Some("R"),
                5 => Some("S"),
                6 => Some("L"),
                7 => Some("B"),
                8 => Some("E"),
                9 => Some("M"),
                _ => None,
            };
            Some(Car {
                speed: float_slot(data, 0)?,
                cluster_speed: float_slot(data, 14)?,
                gear,
                blink: [bit(data, 69), bit(data, 70)],
                bsd: [bit(data, 352), bit(data, 353)],
                cruise_speed: float_slot(data, 19)
                    .filter(|v| (0.0..=72.22).contains(v) && *v > 0.0),
            })
        });
        let selfdrive = decode(&record, "selfdriveState", 128, |msg, event| {
            let data = msg.data(event);
            let (size, status) = (u16_slot(data, 3)?, u16_slot(data, 2)?);
            if size > 3 || status > 2 {
                return None;
            }
            let alert = if size == 0 && status != 2 {
                None
            } else {
                Some(Alert {
                    status,
                    size,
                    title: alert_text(msg.text(event, 0)?),
                    detail: alert_text(msg.text(event, 1)?),
                    kind: msg.text(event, 2)?.chars().take(120).collect(),
                    attention_scale: 0.0,
                })
            };
            Some(Selfdrive {
                enabled: bit(data, 16),
                alert,
            })
        });
        let pv5 = decode(&record, "carParams", 67, |msg, event| {
            let data = msg.data(event);
            // notCar occupies bit 992 in the pinned schema. Require the bit's
            // containing byte so shortened/unrecognized CarParams cannot opt in.
            Some(data.len() > 124 && !bit(data, 992) && msg.text(event, 1)? == "KIA_PV5")
        }) == Some(true);
        let (model_frame_id, path) = decode(&record, "modelV2", 73, |msg, event| {
            let frame_id = u32_slot(msg.data(event), 0);
            let path = msg
                .nested(event, 0)
                .and_then(|position| {
                    let x = msg.floats(position, 0, 33)?;
                    let y = msg.floats(position, 1, 33)?;
                    (x.len() == y.len() && x.len() > 1)
                        .then(|| x.into_iter().zip(y).map(|(x, y)| [x, y]).collect())
                })
                .unwrap_or_default();
            Some((frame_id, path))
        })
        .unwrap_or_default();
        Some(Self {
            received_at,
            record,
            car,
            selfdrive,
            pv5,
            model_frame_id,
            path,
        })
    }

    fn elapsed(&self, now: f64) -> f64 {
        now - self.received_at
    }

    fn age(&self, service: &str, now: f64) -> Option<f64> {
        let source = finite(&self.record["sent"])? - finite(&self.record["received"][service])?;
        (source >= 0.0).then(|| source + self.elapsed(now))
    }

    fn lease(&self, ns: &Value, maximum: u64, now: f64) -> bool {
        ns.as_u64().is_some_and(|ns| {
            ns <= maximum && (self.elapsed(now) * 1e9).round_ties_even() < ns as f64
        })
    }

    fn sides(&self, key: &str, maximum: u64, now: f64) -> [bool; 2] {
        let hint = &self.record[key];
        match hint[0].as_u64() {
            Some(mask @ 1..=3) if self.lease(&hint[1], maximum, now) => {
                [mask & 1 != 0, mask & 2 != 0]
            }
            _ => [false; 2],
        }
    }

    fn param(&self, key: &str) -> Option<String> {
        let wire = self.record["params"][key].as_str()?;
        if wire.len() > 128 {
            return None;
        }
        String::from_utf8(base64(wire)?).ok()
    }

    fn flag(&self, key: &str) -> Option<bool> {
        match self.param(key)?.as_str() {
            "1" | "True" => Some(true),
            "0" | "False" => Some(false),
            _ => None,
        }
    }

    fn battery(&self, now: f64) -> Battery {
        let battery = &self.record["battery_hud"];
        if battery["version"].as_u64() != Some(1) {
            return Battery::default();
        }
        let field = |bucket: &str, name: &str, min: f64, max: f64| {
            let sample_age = finite(&self.record["sent"])? - finite(&battery["sampled_at"])?;
            let item = &battery[bucket][name];
            let reading = finite(&item["value"])?;
            let measurement_age = finite(&item["age_s"])?;
            let ttl = if bucket == "can_estimates" || item["source"] == "can" {
                0.5
            } else {
                60.0
            };
            if (0.0..=5.0).contains(&sample_age)
                && measurement_age >= 0.0
                && sample_age + measurement_age + self.elapsed(now) <= ttl
                && (min..=max).contains(&reading)
            {
                Some(reading)
            } else {
                None
            }
        };
        let mut readings = Battery {
            soc: field("can_estimates", "can_soc_235_percent", 0.0, 100.0),
            power: field("can_estimates", "can_pack_power_kw", -500.0, 500.0),
            max_temp: field("fields", "max_temp_c", -50.0, 130.0),
            min_temp: field("fields", "min_temp_c", -50.0, 130.0),
            coolant: field("fields", "coolant_inlet_c", -50.0, 130.0),
            used: None,
        };
        if readings
            .min_temp
            .zip(readings.max_temp)
            .is_some_and(|(min, max)| min > max)
        {
            readings.min_temp = None;
            readings.max_temp = None;
        }
        readings
    }
}

fn finite(value: &Value) -> Option<f64> {
    value.as_f64().filter(|v| v.is_finite())
}

fn alert_text(value: &str) -> String {
    value
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(400)
        .collect()
}

fn decode<T>(
    record: &Value,
    service: &str,
    discriminant: u16,
    f: impl FnOnce(&Message<'_>, wire::Structure) -> Option<T>,
) -> Option<T> {
    if record["alive"][service].as_bool() != Some(true)
        || record["valid"][service].as_bool() != Some(true)
    {
        return None;
    }
    let bytes = base64(record["events"][service].as_str()?)?;
    let message = Message::parse(&bytes)?;
    let event = message.payload(discriminant, record["mono"][service].as_u64()?)?;
    f(&message, event)
}

impl Reader {
    /// Opt-in renderer for replay capture only. Default/live/panel admission is unchanged.
    pub fn with_camera_preview() -> Self {
        Self {
            camera_preview: Some(camera::CameraReader::default()),
            ..Self::default()
        }
    }
    pub fn read(&mut self, path: &Path, now: f64) -> Frame {
        let next = File::open(path).ok().and_then(|file| {
            let metadata = file.metadata().ok()?;
            if !metadata.is_file() || metadata.len() > MAX_BYTES as u64 {
                return None;
            }
            let signature = metadata.into();
            if self
                .cached
                .as_ref()
                .is_some_and(|(old, _)| *old == signature)
            {
                return self.cached.take();
            }
            let mut bytes = Vec::new();
            file.take((MAX_BYTES + 1) as u64)
                .read_to_end(&mut bytes)
                .ok()?;
            Some((signature, Packet::parse(&bytes, now)?))
        });
        let frame = self.classify(next.as_ref().map(|(_, packet)| packet), now);
        self.cached = next;
        frame
    }

    pub fn classify(&mut self, packet: Option<&Packet>, now: f64) -> Frame {
        let Some(packet) = packet.filter(|p| (0.0..0.5).contains(&p.elapsed(now))) else {
            self.last_speed = None;
            self.bsd_pulse = [Pulse { started: None }; 2];
            self.ldw_pulse = [Pulse { started: None }; 2];
            self.attention = None;
            return Frame::default();
        };
        let parked_display =
            packet.lease(&packet.record["pv5_park_offroad_ns"], 1_500_000_000, now);
        if packet.record.get("pv5_park_offroad_ns").is_some() && !parked_display {
            return self.classify(None, now);
        }
        let onroad = packet.flag("IsOnroad");
        let mut frame = Frame {
            packet_fresh: true,
            pv5: packet.pv5,
            onroad,
            parked_display,
            orientation: if packet.param("ClusterHudOrientation").as_deref() == Some("2") {
                2
            } else {
                0
            },
            mirror: packet.flag("ClusterHudMirror") == Some(true),
            brightness: packet
                .param("ClusterHudBrightness")
                .and_then(|v| v.parse().ok())
                .filter(|v| (1..=100).contains(v)),
            metric: packet.flag("IsMetric").or(Some(true)),
            korean: packet
                .param("LanguageSetting")
                .is_none_or(|v| !matches!(v.as_str(), "en" | "main_en")),
            light: packet
                .param("ClusterHudTheme")
                .is_some_and(|v| v == "2" || v == "light"),
            swap: packet.flag("ClusterHudPanelLayout") == Some(true),
            screen_mode: packet
                .param("ClusterHudScreenMode")
                .and_then(|v| v.parse().ok())
                .unwrap_or(8),
            ..Frame::default()
        };
        // The bench renderer implements only a subset of the default battery
        // layout. Suppress dashboard fields for other modes and stopped sessions.
        frame.dashboard_supported = frame.pv5
            && frame.screen_mode == 8
            && onroad == Some(true)
            && !parked_display
            && packet
                .param("ClusterHudCameraViewMode")
                .is_none_or(|v| v == "0");

        let fresh_car = packet
            .car
            .as_ref()
            .filter(|_| packet.age("carState", now).is_some_and(|a| a <= MOTION_TTL));
        if let Some(car) = fresh_car {
            self.cluster_seen |= car.cluster_speed != 0.0;
            let meters_per_second = if self.cluster_seen {
                car.cluster_speed
            } else {
                car.speed
            };
            frame.speed = Some((f64::from(meters_per_second) * 3.6).clamp(0.0, 260.0));
            frame.gear = car.gear;
            frame.blink = car.blink;
            frame.cruise_speed = car.cruise_speed.map(|v| f64::from(v) * 3.6);
            if let (Some(speed), Some(age)) = (frame.speed, packet.age("carState", now)) {
                self.last_speed = Some((speed, now - age, packet.received_at, 0));
            }
            for side in 0..2 {
                frame.bsd[side] = car.bsd[side]
                    || (frame.pv5
                        && packet.lease(&packet.record["pv5_early_bsd_ns"][side], 65_000_000, now));
                frame.bsd_bracket[side] =
                    self.bsd_pulse[side].shown(frame.bsd[side], frame.blink[side], now);
            }
        } else if let Some((speed, sample, previous, mut misses)) = self.last_speed {
            misses += usize::from(packet.received_at != previous);
            if misses <= 5 && (0.0..=MOTION_TTL).contains(&(now - sample)) {
                frame.speed = Some(speed);
                self.last_speed = Some((speed, sample, packet.received_at, misses));
            } else {
                self.last_speed = None;
            }
            self.bsd_pulse = [Pulse { started: None }; 2];
        }

        if frame.pv5 && fresh_car.is_some() {
            let ldw = packet.sides("pv5_ldw", 300_000_000, now);
            for (index, active) in ldw.into_iter().enumerate() {
                frame.ldw[index] =
                    self.ldw_pulse[index].shown(active, active, now) && !frame.bsd[index];
            }
            if onroad == Some(true)
                && !ldw.contains(&true)
                && !frame.bsd.contains(&true)
                && packet.age("carState", now).is_some_and(|a| a <= 0.15)
            {
                frame.side_object = packet.sides("pv5_side_object", 150_000_000, now);
            }
        } else {
            self.ldw_pulse = [Pulse { started: None }; 2];
        }
        if (0.0..=0.3).contains(&packet.elapsed(now)) {
            frame.steering_warning = packet.record["steering_warning"]
                .as_u64()
                .filter(|n| (1..=3).contains(n))
                .unwrap_or(0);
        }
        if frame.pv5 {
            frame.battery = packet.battery(now);
            if let Some(soc) = frame.battery.soc {
                if fresh_car.is_some() {
                    self.initial_soc.get_or_insert(soc);
                    frame.battery.used = self
                        .initial_soc
                        .map(|initial| ((initial - soc) * 10.0).round_ties_even() / 10.0);
                }
            }
        }
        if fresh_car.is_some()
            && (onroad == Some(true))
            && frame.gear != Some("R")
            && packet.age("modelV2", now).is_some_and(|a| a <= 0.5)
        {
            frame.model_frame_id = packet.model_frame_id;
            frame.path.clone_from(&packet.path);
        }

        let selfdrive = packet
            .selfdrive
            .as_ref()
            .zip(packet.age("selfdriveState", now));
        self.update_alerts(&mut frame, packet, selfdrive, now);
        if frame.alert.is_some() {
            frame.side_object = [false; 2];
        }
        if let Some(reader) = &mut self.camera_preview {
            let mode = match packet.param("ClusterHudCameraViewMode").as_deref() {
                Some("2" | "camera" | "road-camera" | "road_camera" | "mode2" | "mode-2") => 2,
                Some("3" | "wide-camera" | "wide_camera" | "wide" | "mode3" | "mode-3") => 3,
                Some("4" | "auto-camera" | "auto_camera" | "camera-auto" | "mode4" | "mode-4") => 4,
                _ => 0,
            };
            frame.preview_dashboard = mode != 0
                && frame.pv5
                && frame.screen_mode == 8
                && frame.onroad == Some(true)
                && !frame.parked_display;
            if let Some(car) = fresh_car.filter(|car| car.gear == Some("D")).filter(|_| {
                frame.preview_dashboard && !frame.alert.as_ref().is_some_and(|a| a.status == 2)
            }) {
                frame.camera = reader.preview(
                    mode,
                    (f64::from(car.speed) * 3.6).clamp(0.0, 260.0),
                    &packet.record["cameras"],
                    finite(&packet.record["sent"]).unwrap_or_default(),
                    packet.received_at,
                    now,
                );
            }
        }
        frame
    }

    fn update_alerts(
        &mut self,
        frame: &mut Frame,
        packet: &Packet,
        selfdrive: Option<(&Selfdrive, f64)>,
        now: f64,
    ) {
        if frame.onroad == Some(false) {
            self.source_onroad_started = None;
            self.last_selfdrive = None;
            self.cluster_seen = false;
        }
        if let Some((state, age)) = selfdrive.filter(|(_, age)| *age <= 0.5) {
            self.last_selfdrive = Some((now - age, state.enabled));
            frame.enabled = Some(state.enabled);
            frame.alert.clone_from(&state.alert);
        }
        if frame.onroad == Some(true) {
            let start = *self.source_onroad_started.get_or_insert(now);
            frame.alert = match self.last_selfdrive {
                None if now - start > 5.0 => Some(synthetic(
                    0,
                    "openpilot Unavailable",
                    "Waiting to start",
                    "clusterSelfdriveStartup",
                )),
                Some((stamp, true))
                    if (5.0..15.0).contains(&(now - stamp)) && now - stamp > 5.0 =>
                {
                    Some(synthetic(
                        2,
                        "TAKE CONTROL IMMEDIATELY",
                        "System Unresponsive",
                        "clusterSelfdriveTimeout",
                    ))
                }
                Some((stamp, _)) if now - stamp > 5.0 => Some(synthetic(
                    0,
                    "System Unresponsive",
                    "Reboot Device",
                    "clusterSelfdriveReboot",
                )),
                _ => frame.alert.take(),
            };
        }
        if frame
            .alert
            .as_ref()
            .is_some_and(|alert| alert.kind == LDW_CRITICAL)
            && !(packet.lease(
                &packet.record["pv5_ldw_critical_ns"],
                LDW_CRITICAL_TTL_NS,
                now,
            ) && packet.age("selfdriveState", now).is_some_and(|a| a <= 0.25))
        {
            frame.alert = None;
        }
        // This notice needs a separate model/episode identity check. Do not
        // show an unconfirmed lane-change completion from the relay alone.
        if frame
            .alert
            .as_ref()
            .is_some_and(|alert| alert.status < 2 && alert.kind.starts_with("laneChangeComplete"))
        {
            frame.alert = None;
        }
        let Some(alert) = &mut frame.alert else {
            self.attention = None;
            return;
        };
        let kind = alert.kind.split('/').next().unwrap_or("");
        if matches!(
            kind,
            "driverDistracted1"
                | "driverDistracted2"
                | "driverDistracted3"
                | "driverUnresponsive1"
                | "driverUnresponsive2"
                | "driverUnresponsive3"
        ) {
            if self.attention.as_ref().is_none_or(|(old, _)| old != kind) {
                self.attention = Some((kind.to_string(), now));
            }
            let start = self.attention.as_ref().map_or(now, |(_, start)| *start);
            alert.attention_scale =
                (1.0 - 0.18 * (1.0 - ((now - start) / 0.36).clamp(0.0, 1.0)).powi(3)) as f32;
        } else {
            self.attention = None;
        }
    }
}

fn synthetic(status: u16, title: &str, detail: &str, kind: &str) -> Alert {
    Alert {
        status,
        size: if status == 2 { 3 } else { 2 },
        title: title.to_string(),
        detail: detail.to_string(),
        kind: kind.to_string(),
        attention_scale: 0.0,
    }
}
