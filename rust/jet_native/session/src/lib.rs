//! Native JetLink v2 host session. USB device discovery is Linux-only.

mod chunks;
mod codec;
mod display;
#[cfg(target_os = "linux")]
pub mod usb;
mod wire;

use serde_json::{json, Value};
use std::io::{self, Read, Write};
use std::time::Instant;

pub use display::HudMailbox;
pub use wire::{Framing, Packet, Wire};

pub const FRAME_RESET: u32 = 1;
pub const FRAME_STATE: u32 = 2;
pub const FRAME_PACKED_MAP: u32 = 8;
pub const FRAME_LZ4: u32 = 16;
pub const FRAME_PROJECT: u32 = 32;
pub const FRAME_DEFERRED_MAP: u32 = 64;
pub const UPLOAD_CHUNK_BYTES: usize = 4 << 20;
const HUD: u16 = 0x4000;
const NAVI: u16 = 0x4001;
const WIFI: u16 = 0x4002;
const DEAD_MAP: u16 = 0x4021;

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct EngineRequest {
    pub sha256: String,
    pub nbytes: u64,
    pub frame_skip: u32,
}

impl EngineRequest {
    fn parse(value: &Value) -> Option<Self> {
        let sha256 = value["sha256"].as_str()?;
        if sha256.len() != 64
            || !sha256
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            return None;
        }
        let nbytes = value["nbytes"].as_u64()?;
        let frame_skip = match value.get("frame_skip") {
            Some(value) => u32::try_from(value.as_u64()?).ok()?,
            None => 4,
        };
        (frame_skip > 0).then(|| Self {
            sha256: sha256.to_owned(),
            nbytes,
            frame_skip,
        })
    }

    fn same_model(&self, other: &Self) -> bool {
        self.sha256 == other.sha256 && self.frame_skip == other.frame_skip
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum InferStatus {
    NotReady = 1,
    BadShape = 2,
    Failed = 3,
    NotFinite = 4,
}

#[derive(Clone, Copy)]
pub struct Inference<'a> {
    pub frame_id: u32,
    pub flags: u32,
    /// Warped uint8 tensor bytes followed by the little-endian packed context.
    /// The session expands compact and deferred maps before the callback.
    pub bytes: &'a [u8],
}

pub struct InferenceResult {
    /// Complete float32 vector in wire order. Recurrent feedback is owned by the backend.
    pub output: Vec<f32>,
    pub gpu_us: u32,
    pub queue_us: u32,
}

pub trait Backend {
    fn describe(&self) -> Value;
    fn loaded(&self) -> Option<&EngineRequest>;
    /// Return ENGINE_RESP JSON including the exact ModelSpec when ready.
    fn select(&mut self, request: &EngineRequest) -> Value;
    /// Validate the packet layout before applying FRAME_RESET or changing recurrent state.
    fn infer(&mut self, input: Inference<'_>) -> Result<InferenceResult, InferStatus>;

    fn reset(&mut self) {}
    fn inventory(&self) -> Value {
        json!([])
    }
    fn telemetry(&self) -> Value {
        json!({})
    }
    fn new_client(&mut self, _offer: &Value) {}
    fn disconnect(&mut self) {}

    /// Allowlist the USB-side extension handlers the backend actually provides.
    fn extension(&mut self, _packet: &Packet) -> Option<Packet> {
        None
    }

    fn upload_chunk(
        &mut self,
        _request: &EngineRequest,
        _offset: u64,
        _bytes: &[u8],
    ) -> Result<(), String> {
        Err("engine upload unavailable".into())
    }

    fn upload_done(&mut self, request: &EngineRequest) -> Value {
        engine_status("failed", &request.sha256, "engine upload unavailable")
    }
}

pub fn engine_status(state: &str, sha256: &str, detail: &str) -> Value {
    json!({"state": state, "sha256": sha256, "detail": detail, "chunk": UPLOAD_CHUNK_BYTES})
}

pub struct Session<B> {
    backend: B,
    wanted: Option<EngineRequest>,
    engine_state: Value,
    last_seq: u32,
    frames: u64,
    chunks: chunks::Receiver,
    display: Option<HudMailbox>,
    usb: bool,
    codec: codec::Codec,
    lz4: bool,
}

impl<B: Backend> Session<B> {
    pub fn new(backend: B) -> Self {
        Self {
            backend,
            wanted: None,
            engine_state: json!({"state":"none"}),
            last_seq: 0,
            frames: 0,
            chunks: chunks::Receiver::default(),
            display: None,
            usb: false,
            codec: codec::Codec::default(),
            lz4: false,
        }
    }

    pub fn backend(&self) -> &B {
        &self.backend
    }
    pub fn backend_mut(&mut self) -> &mut B {
        &mut self.backend
    }
    pub fn set_display(&mut self, display: HudMailbox) {
        self.display = Some(display);
    }

    /// Serve a connected link. Reuse this session for a new stream to retain the loaded engine.
    pub fn serve(&mut self, stream: &mut (impl Read + Write), framing: Framing) -> io::Result<()> {
        self.usb = framing == Framing::UsbHost;
        self.clear_connection(0);
        let result = self.pump(stream, framing);
        self.backend.disconnect();
        self.clear_connection(0);
        result
    }

    fn pump(&mut self, stream: &mut (impl Read + Write), framing: Framing) -> io::Result<()> {
        let mut wire = wire::Wire::new(framing);
        let mut request = Packet::default();
        while wire.read(stream, &mut request)? {
            if let Some(response) = self.handle_packet(&request)? {
                wire.write(stream, &response)?;
            }
        }
        Ok(())
    }

    /// Process an already decoded message, useful for recorded-wire replay.
    pub fn handle_packet(&mut self, packet: &Packet) -> io::Result<Option<Packet>> {
        if packet.kind == 1 {
            self.clear_connection(packet.seq);
            return Ok(Some(self.hello(packet)));
        }
        if packet.seq <= self.last_seq {
            return Ok(None);
        }
        if packet.kind == chunks::MESSAGE {
            // This revision assigned the same number to the disabled HUD Wi-Fi
            // request. CarrotSession dispatches this number as a chunk envelope.
            return match self.chunks.accept(packet) {
                Ok(Some(full)) => self.dispatch_complete(&full),
                Ok(None) => Ok(None),
                Err(error) => {
                    self.chunks.clear();
                    Err(error)
                }
            };
        }
        if self.chunks.active() && !matches!(packet.kind, 0x4015 | 0x4040) {
            self.chunks.clear();
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "interrupted chunked request",
            ));
        }
        self.dispatch_complete(packet)
    }

    fn dispatch_complete(&mut self, packet: &Packet) -> io::Result<Option<Packet>> {
        if packet.kind != DEAD_MAP {
            return Ok(self.dispatch(packet));
        }
        if !self.codec.stage(packet.seq, &packet.payload) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid or unnegotiated map staging",
            ));
        }
        self.last_seq = packet.seq;
        Ok(None)
    }

    fn clear_connection(&mut self, seq: u32) {
        self.last_seq = seq;
        self.wanted = None;
        self.engine_state = json!({"state":"none"});
        self.frames = 0;
        self.chunks.clear();
        self.codec.reset();
        self.lz4 = false;
    }

    fn hello(&mut self, packet: &Packet) -> Packet {
        let value = parse_json(&packet.payload).unwrap_or(Value::Null);
        self.backend.new_client(&value["client"]);
        let description = self.backend.describe();
        self.lz4 = description["carrot_lz4_v1"] == true;
        let hud = self.usb && self.display.is_some();
        let navi = hud
            && self
                .display
                .as_ref()
                .is_some_and(HudMailbox::supports_navigation);
        let mut hello = json!({
            "protocol": 2, "stateful_v2": true,
            "carrot_nav_u8_v1": true, "carrot_lz4_v1": self.lz4,
            "carrot_host": if self.usb { "jetson" } else { "unknown" },
            "engine_state": "none", "loaded": self.loaded_sha(),
            "frames_served": 0, "cached_models": self.backend.inventory(),
            "sleep_after": 0.0, "telemetry": self.telemetry(),
            "carrot_hud_v1": hud, "carrot_hud_usb_v2": hud,
            "carrot_navi_v1": navi, "carrot_navi_pump_v1": navi,
            "carrot_navi_map_demand_v1": navi,
            "carrot_hud_wifi_v1": false, "carrot_hud_rate_v1": false,
            "carrot_wifi_v1": false, "carrot_model_library_v1": false,
            "carrot_park_update_v1": false, "carrot_internal_update_v1": false,
        });
        if self.usb {
            hello["carrot_request_chunks_v1"] = chunks::descriptor();
        }
        if let Some(values) = description.as_object() {
            hello
                .as_object_mut()
                .expect("hello object")
                .extend(values.clone());
        }
        hello["carrot_nav_u8_v1"] = json!(true);
        self.codec.negotiate(&value["client"], &mut hello);
        if let Some(version) = hello["runtime_version"]
            .as_str()
            .filter(|_| hello["backend"] == "trt")
        {
            hello["trt_version"] = json!(version);
        }
        Packet::json(2, packet.seq, &hello)
    }

    fn loaded_sha(&self) -> Option<&str> {
        self.backend.loaded().map(|engine| engine.sha256.as_str())
    }

    fn telemetry(&self) -> Value {
        let mut telemetry = self.backend.telemetry();
        if !telemetry.is_object() {
            telemetry = json!({});
        }
        if let Some(display) = &self.display {
            display.append_telemetry(&mut telemetry);
        }
        telemetry
    }

    fn dispatch(&mut self, packet: &Packet) -> Option<Packet> {
        self.last_seq = packet.seq;
        let seq = packet.seq;
        Some(match packet.kind {
            3 => {
                let Some(request) = parse_json(&packet.payload)
                    .as_ref()
                    .and_then(EngineRequest::parse)
                else {
                    return Some(Packet::error(seq, "ValueError", "invalid model request"));
                };
                let state = self.backend.select(&request);
                self.set_engine_state(&request, state);
                self.wanted = Some(request);
                Packet::json(4, seq, &self.engine_state)
            }
            5 => return self.upload_chunk(packet),
            6 => {
                let Some(request) = self.wanted.clone() else {
                    return Some(Packet::error(seq, "no_model", "send ENGINE_REQ first"));
                };
                let state = self.backend.upload_done(&request);
                self.set_engine_state(&request, state);
                Packet::json(4, seq, &self.engine_state)
            }
            8 => self.infer(packet),
            12 => {
                let mut telemetry = self.telemetry();
                telemetry["engine_state"] = self.engine_state["state"].clone();
                telemetry["detail"] =
                    json!(self.engine_state["detail"].as_str().unwrap_or_default());
                telemetry["loaded"] = json!(self.loaded_sha());
                telemetry["frames_served"] = json!(self.frames);
                Packet::json(13, seq, &telemetry)
            }
            15 => Packet::new(16, seq, 0, Vec::new()),
            17 => self.backend.extension(packet).unwrap_or_else(|| {
                Packet::json(
                    18,
                    seq,
                    &json!({"ok": false, "detail": "shutdown unavailable"}),
                )
            }),
            HUD | NAVI => {
                if self.usb {
                    if let Some(display) = &self.display {
                        if packet.kind == HUD {
                            let _ = display.write(&packet.payload);
                        } else {
                            display.forward_navigation(&packet.payload);
                        }
                    }
                }
                return None;
            }
            WIFI | 0x4032 => return self.backend.extension(packet),
            0x4015 => self
                .backend
                .extension(packet)
                .unwrap_or_else(|| Packet::json(0x4016, seq, &json!({"accepted": false}))),
            0x4030 => self
                .backend
                .extension(packet)
                .unwrap_or_else(|| Packet::json(0x4031, seq, &json!({"ready": false}))),
            0x4040 => self.backend.extension(packet).unwrap_or_else(|| {
                Packet::json(0x4041, seq, &json!({"error": "model library unavailable"}))
            }),
            kind => Packet::error(seq, "unknown_message", &format!("type {kind}")),
        })
    }

    fn set_engine_state(&mut self, request: &EngineRequest, mut state: Value) {
        if state["state"] == "ready"
            && request.nbytes != 0
            && state["spec"]["nbytes"].as_u64() != Some(request.nbytes)
        {
            state = engine_status(
                "failed",
                &request.sha256,
                "ready model size differs from request",
            );
        }
        self.codec.select_spec(request, &state["spec"]);
        self.engine_state = state;
    }

    fn upload_chunk(&mut self, packet: &Packet) -> Option<Packet> {
        let seq = packet.seq;
        let Some(request) = &self.wanted else {
            return Some(Packet::error(seq, "no_model", "send ENGINE_REQ first"));
        };
        if packet.payload.len() < 8 {
            return Some(Packet::error(seq, "bad_upload", "missing chunk offset"));
        }
        let offset = u64::from_le_bytes(packet.payload[..8].try_into().expect("offset"));
        let bytes = &packet.payload[8..];
        if offset > request.nbytes || bytes.len() as u64 > request.nbytes - offset {
            return Some(Packet::error(
                seq,
                "bad_upload",
                "chunk exceeds declared model size",
            ));
        }
        self.backend
            .upload_chunk(request, offset, bytes)
            .err()
            .map(|detail| Packet::error(seq, "bad_upload", &detail))
    }

    fn infer(&mut self, packet: &Packet) -> Packet {
        use wire::get_u32;
        let seq = packet.seq;
        let ready = self.engine_state["state"] == "ready"
            && self
                .backend
                .loaded()
                .zip(self.wanted.as_ref())
                .is_some_and(|(loaded, wanted)| loaded.same_model(wanted));
        if !ready {
            return inference_response(seq, 0, InferStatus::NotReady as u32, 0, 0, 0);
        }
        if packet.payload.len() < 8 {
            return inference_response(seq, 0, InferStatus::BadShape as u32, 0, 0, 0);
        }
        let frame_id = get_u32(&packet.payload, 0);
        let flags = get_u32(&packet.payload, 4);
        if flags & FRAME_LZ4 != 0 && !self.lz4 {
            return inference_response(seq, 0, InferStatus::BadShape as u32, 0, 0, 0);
        }
        let started = Instant::now();
        let Some(bytes) = self.codec.decode(&packet.payload[8..], flags) else {
            return inference_response(seq, 0, InferStatus::BadShape as u32, 0, 0, 0);
        };
        let request = Inference {
            frame_id,
            flags: flags & !(FRAME_PACKED_MAP | FRAME_DEFERRED_MAP | FRAME_PROJECT),
            bytes,
        };
        let result = match self.backend.infer(request) {
            Ok(result) => result,
            Err(InferStatus::BadShape) => {
                return inference_response(seq, 0, InferStatus::BadShape as u32, 0, 0, 0)
            }
            Err(status) => {
                return inference_response(seq, frame_id, status as u32, 0, 0, elapsed_us(started))
            }
        };
        let projected = flags & FRAME_PROJECT != 0;
        if projected && result.output.len() != codec::FULL_COUNT {
            self.backend.reset();
            return Packet::error(
                seq,
                "ValueError",
                "Full output size changed before projection",
            );
        }
        let mut status = 0;
        if result.output.iter().any(|number| !number.is_finite()) {
            status = InferStatus::NotFinite as u32;
            self.backend.reset();
        }
        let mut response = inference_response(
            seq,
            frame_id,
            status,
            result.gpu_us,
            result.queue_us,
            elapsed_us(started),
        );
        let output_len = if projected && status == 0 {
            response.flags = FRAME_PROJECT;
            codec::DRIVE_COUNT
        } else {
            result.output.len()
        };
        response.payload.reserve(output_len * 4);
        for number in result.output.into_iter().take(output_len) {
            response.payload.extend_from_slice(&number.to_le_bytes());
        }
        if flags & (1 << 12) != 0 {
            response.payload.extend_from_slice(&[0; 19]);
        } else if flags & (3 << 10) != 0 {
            response
                .payload
                .extend_from_slice(&[0, 0, 0, 0, 0, 255, 0, 0, 0, 0]);
        }
        if flags & FRAME_STATE != 0 {
            response
                .payload
                .extend(serde_json::to_vec(&self.telemetry()).expect("telemetry JSON"));
        }
        self.frames = self.frames.saturating_add(1);
        response
    }
}

fn parse_json(payload: &[u8]) -> Option<Value> {
    (payload.len() <= 65536)
        .then(|| serde_json::from_slice(payload).ok())
        .flatten()
}

fn elapsed_us(start: Instant) -> u32 {
    u32::try_from(start.elapsed().as_micros()).unwrap_or(u32::MAX)
}

fn inference_response(
    seq: u32,
    frame: u32,
    status: u32,
    gpu: u32,
    queue: u32,
    total: u32,
) -> Packet {
    let mut payload = Vec::with_capacity(20);
    for value in [frame, status, gpu, queue, total] {
        payload.extend_from_slice(&value.to_le_bytes());
    }
    Packet::new(9, seq, 0, payload)
}
