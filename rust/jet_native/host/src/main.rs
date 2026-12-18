//! Jetson inference entrypoint and hardware-independent v2 replay.
//! Never substitute CPU inference for an unavailable device provider.
use jet_engine::{
    profile::{prepare, profile},
    Engine, Fault,
};
use jet_session::{
    Backend, EngineRequest, Framing, HudMailbox, InferStatus, Inference, InferenceResult, Session,
};
use serde_json::{json, Value};
use std::{
    env, fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    time::Duration,
};

struct Driver {
    run: Engine,
    identity: EngineRequest,
    description: Value,
    active: bool,
}

impl Driver {
    fn from_engine(run: Engine, description: Value) -> Result<Self, String> {
        let spec = &run.spec;
        let identity = EngineRequest {
            sha256: spec["sha256"].as_str().ok_or("invalid sha")?.to_string(),
            nbytes: spec["nbytes"].as_u64().ok_or("invalid nbytes")?,
            frame_skip: u32::try_from(spec["frame_skip"].as_u64().ok_or("invalid frame_skip")?)
                .map_err(|e| e.to_string())?,
        };
        Ok(Self {
            run,
            identity,
            description,
            active: false,
        })
    }
}
impl Backend for Driver {
    fn describe(&self) -> Value {
        self.description.clone()
    }
    fn loaded(&self) -> Option<&EngineRequest> {
        // HELLO reports the resident engine, even during a reconnect. This is
        // independent of the ENGINE_REQ selection required for each connection.
        Some(&self.identity)
    }
    fn select(&mut self, r: &EngineRequest) -> Value {
        if r.sha256 != self.identity.sha256
            || r.frame_skip != self.identity.frame_skip
            || (r.nbytes != 0 && r.nbytes != self.identity.nbytes)
        {
            self.disconnect();
            return jet_session::engine_status(
                "failed",
                &r.sha256,
                "model not selected in paired release",
            );
        }
        if !self.active {
            self.run.reset()
        }
        self.active = true;
        json!({"state":"ready","sha256":self.identity.sha256,"detail":"","chunk":jet_session::UPLOAD_CHUNK_BYTES,"spec":self.run.spec})
    }
    fn reset(&mut self) {
        self.run.reset()
    }
    fn disconnect(&mut self) {
        self.active = false;
        self.reset()
    }
    fn new_client(&mut self, _: &Value) {
        self.disconnect()
    }
    fn infer(&mut self, r: Inference<'_>) -> Result<InferenceResult, InferStatus> {
        if !self.active {
            return Err(InferStatus::NotReady);
        }
        let timing = self
            .run
            .step(r.bytes, (r.flags & jet_session::FRAME_RESET) != 0)
            .map_err(|fault| match fault {
                Fault::BadFrame => InferStatus::BadShape,
                Fault::NonFinite => InferStatus::NotFinite,
                Fault::Failed(_) => InferStatus::Failed,
            })?;
        // ORT wall time includes device transfers, not a CUDA event. Don't mislabel it as GPU time.
        Ok(InferenceResult {
            output: self.run.output(),
            queue_us: ((timing.prep / 1000).min(u32::MAX as u64)) as u32,
            gpu_us: 0,
        })
    }
}
struct Duplex;
impl Read for Duplex {
    fn read(&mut self, b: &mut [u8]) -> io::Result<usize> {
        io::stdin().read(b)
    }
}
impl Write for Duplex {
    fn write(&mut self, b: &[u8]) -> io::Result<usize> {
        let mut out = io::stdout().lock();
        out.write_all(b)?;
        out.flush()?;
        Ok(b.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        io::stdout().flush()
    }
}

fn probe(engine: &mut Engine) -> Result<(), String> {
    let mut fixture = vec![0u8; engine.input_len()];
    for (i, x) in fixture[..jet_engine::IMAGE].iter_mut().enumerate() {
        *x = (i % 251) as u8
    }
    fixture[jet_engine::IMAGE..jet_engine::IMAGE + 4].copy_from_slice(&1f32.to_le_bytes());
    let mut first = None;
    for reset in [true, false, true] {
        engine
            .step(&fixture, reset)
            .map_err(|e| format!("probe error {e:?}"))?;
        if reset {
            let now = engine.hashes();
            if first.as_ref().is_some_and(|a| a != &now) {
                return Err("recurrent reset failed".into());
            }
            first = Some(now)
        }
    }
    engine.reset();
    Ok(())
}
fn device(release: &Path, cache: &Path) -> Result<Engine, String> {
    if !cfg!(target_arch = "aarch64") || !Path::new("/etc/nv_tegra_release").is_file() {
        return Err("Jetson hardware required".into());
    }
    if !release.is_absolute() || !cache.is_absolute() {
        return Err("absolute roots required".into());
    }
    let pin = release.join("openpilot/selfdrive/modeld/jetlink/jetson_model.json");
    let spec: Value = serde_json::from_slice(&fs::read(pin).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    let digest = spec["sha256"].as_str().ok_or("missing pin")?;
    let c = profile(digest)?;
    if c["spec"] != spec {
        return Err("release does not match compiled profile".into());
    }
    let src = cache.join("models").join(format!("{}.onnx", &digest[..16]));
    let prepared = prepare(digest, &src, &cache.join("jet-native"))?;
    // This path is owned by the trusted base image, not provided by a USB sender.
    let so = Path::new("/opt/carrot-jetlink/native/lib/libonnxruntime.so");
    Engine::load(so, &prepared, &c, true)
}
fn describe_device(model: &str, package: &str, source: &str) -> Result<Value, String> {
    let model = model.trim_end_matches(['\0', '\n', ' ']);
    let version = package.trim().split(['-', '+']).next().unwrap_or_default();
    let source = source.trim();
    if !model.to_ascii_lowercase().contains("orin")
        || model.len() > 160
        || model.chars().any(char::is_control)
        || !(version == "10.3.0" || version.starts_with("10.3.0."))
        || !version
            .split('.')
            .all(|x| !x.is_empty() && x.bytes().all(|c| c.is_ascii_digit()))
        || source.len() != 40
        || !source.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err("unsupported device, runtime or release".into());
    }
    Ok(
        json!({"backend":"trt","runtime_version":version,"device":model,
        "carrot_source_commit":source,"carrot_lz4_v1":false,"carrot_native_host_v1":true}),
    )
}
fn installed_description(release: &Path) -> Result<Value, Box<dyn std::error::Error>> {
    let model = fs::read_to_string("/proc/device-tree/model")?;
    let version = std::process::Command::new("/usr/bin/dpkg-query")
        .args(["-W", "-f=${Version}", "libnvinfer10"])
        .output()?;
    if !version.status.success() {
        return Err("cannot read TensorRT version".into());
    }
    Ok(describe_device(
        &model,
        std::str::from_utf8(&version.stdout)?,
        &fs::read_to_string(release.join("SOURCE_COMMIT"))?,
    )?)
}
fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args().collect();
    match args.get(1).map(String::as_str) {
        Some("replay") if args.len() == 5 => {
            if Path::new("/etc/nv_tegra_release").exists() {
                return Err("PC replay only".into());
            }
            let p = profile(&args[4])?;
            let engine = Engine::load(Path::new(&args[2]), Path::new(&args[3]), &p, false)?;
            let desc = json!({"backend":"ort-cpu-offline","device":"PC replay","carrot_lz4_v1":false});
            let mut session = Session::new(Driver::from_engine(engine, desc)?);
            session.serve(&mut Duplex, Framing::Stream)?;
        }
        Some(action @ ("probe" | "serve")) if args.len() == 4 => {
            let release = PathBuf::from(&args[2]);
            let cache = PathBuf::from(&args[3]);
            if action == "serve" {verify_ready(&release)?;}
            let desc = installed_description(&release)?;
            let mut engine = device(&release, &cache)?;
            probe(&mut engine)?;
            if action == "probe" {
                println!("native-gpu-probe-ok");
                return Ok(());
            }
            let mut session = Session::new(Driver::from_engine(engine, desc)?);
            session.set_display(HudMailbox::jetson_default()?);
            loop {
                verify_ready(&release)?;
                if let Ok(mut usb) = jet_session::usb::UsbHost::open_default() {
                    let _ = usb.serve(&mut session);
                }
                std::thread::sleep(Duration::from_millis(500));
            }
        }
        _ => return Err("jet-host replay /absolute/libonnxruntime.so PC_FIXTURES PROFILE | probe RELEASE CACHE | serve RELEASE CACHE".into()),
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn verified_device_and_source() {
        let sha = "b".repeat(40);
        let desc =
            describe_device("NVIDIA Jetson Orin Nano\0", "10.3.0.30-1+cuda12.5", &sha).unwrap();
        assert_eq!(desc["device"], "NVIDIA Jetson Orin Nano");
        assert_eq!(desc["runtime_version"], "10.3.0.30");
        assert_eq!(desc["carrot_source_commit"], sha);
        assert!(describe_device("Jetson", "10.3.0", &sha).is_err());
        assert!(describe_device("Orin", "10.3.01", &sha).is_err());
        assert!(describe_device("Orin", "10.3.0", "").is_err());
    }
}
fn verify_ready(root: &Path) -> Result<(), Box<dyn std::error::Error>> {
    let ready: Value = serde_json::from_slice(&fs::read("/run/carrot-jetlink-boot-ready.json")?)?;
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
    let source = fs::read_to_string(root.join("SOURCE_COMMIT"))?;
    if ready["boot_id"] != boot.trim()
        || ready["source_commit"] != source.trim()
        || root.canonicalize()? != Path::new("/opt/carrot-jetlink/current").canonicalize()?
    {
        return Err("boot gate closed".into());
    }
    Ok(())
}
fn main() {
    if let Err(e) = run() {
        eprintln!("jet-host: {e}");
        std::process::exit(1)
    }
}
