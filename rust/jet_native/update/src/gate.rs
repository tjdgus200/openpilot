use crate::{
    disk, manager,
    manifest::{lower_hex, parse_bounded, UsbManifest},
    receiver, Activation, Backend, Error, Manager, Result,
};
use serde_json::{json, Value};
use std::{
    sync::{Arc, Mutex},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

pub const WIFI: u16 = 0x4002;
pub const SELECT: u16 = 0x4003;
pub const BEGIN: u16 = 0x4010;
pub const CHUNK: u16 = 0x4011;
pub const FINISH: u16 = 0x4012;
pub const ACK: u16 = 0x4013;
pub const CHECK: u16 = 0x4014;
pub const BEGIN_RESUME: u16 = 0x4017;
const HELLO_REQ: u16 = 1;
const HELLO_RESP: u16 = 2;
const STATE_REQ: u16 = 12;
const STATE_RESP: u16 = 13;
const PROTOCOL_ERROR: u16 = 14;
const PING: u16 = 15;
const PONG: u16 = 16;

pub struct Reply {
    pub kind: u16,
    pub seq: u32,
    pub payload: Vec<u8>,
}
impl Reply {
    fn json(kind: u16, seq: u32, value: Value) -> Result<Option<Self>> {
        Ok(Some(Self {
            kind,
            seq,
            payload: serde_json::to_vec(&value)?,
        }))
    }
}
struct Selection {
    value: Value,
    commit: String,
}
#[derive(Default)]
struct Lease {
    selected: Option<Selection>,
    received: Option<Instant>,
    requires_park: bool,
    internal: bool,
}
impl Lease {
    fn fresh(&self) -> bool {
        let ttl = Duration::from_secs(if self.requires_park { 1 } else { 5 });
        self.selected.is_some() && self.received.is_some_and(|stamp| stamp.elapsed() < ttl)
    }
}
struct Status {
    state: &'static str,
    fraction: Option<f64>,
    error: &'static str,
    failure_stage: Option<&'static str>,
    failure: Value,
}
impl Status {
    fn state(state: &'static str, fraction: Option<f64>) -> Self {
        Self {
            state,
            fraction,
            error: "",
            failure_stage: None,
            failure: json!({}),
        }
    }
    fn failed(stage: &'static str, error: &'static str, failure: Value) -> Self {
        Self {
            state: "failed",
            fraction: None,
            error,
            failure_stage: Some(stage),
            failure,
        }
    }
}
pub struct Gate {
    manager: Arc<Manager>,
    backend: Arc<dyn Backend>,
    lease: Arc<Mutex<Lease>>,
    status: Arc<Mutex<Status>>,
    receiver: receiver::Receiver,
    usb_started: bool,
    parked_model: Option<(String, u64)>,
    last_seq: Option<u32>,
    worker: Option<JoinHandle<Duration>>,
    next_try: Instant,
    done: bool,
}
impl Gate {
    pub fn new(manager: Manager, backend: Arc<dyn Backend>, parked: bool) -> Result<Self> {
        let recovering = manager.recovery_needed()?;
        let already_ready = !recovering && !parked && manager.runtime_ready();
        if recovering {
            backend.stop_services()?;
            manager.activate(&*backend, &|| false)?;
        }
        if !already_ready {
            disk::remove_file(&manager.config.ready)?;
        }
        let lease = Lease {
            requires_park: parked,
            ..Lease::default()
        };
        Ok(Self {
            manager: Arc::new(manager),
            backend,
            lease: Arc::new(Mutex::new(lease)),
            status: Arc::new(Mutex::new(Status::state(
                if already_ready { "ready" } else { "checking" },
                None,
            ))),
            receiver: receiver::Receiver::new(),
            usb_started: false,
            parked_model: None,
            last_seq: None,
            worker: None,
            next_try: Instant::now(),
            done: already_ready,
        })
    }
    pub(crate) fn limit_parked_model(&mut self, sha256: String, size: u64) {
        self.parked_model = Some((sha256, size));
    }

    fn check_parked_model(&self, model: &Value) -> Result<()> {
        if let Some((sha256, size)) = &self.parked_model {
            if model["sha256"] != *sha256 || model["size"] != *size {
                return Err(Error::Invalid(
                    "Park update cannot change the boot-selected model",
                ));
            }
        }
        Ok(())
    }

    pub fn done(&self) -> bool {
        self.done
    }
    /// Invoke after closing the bootstrap USB handle so the native runtime can claim the device.
    pub fn start_services(&self) -> Result<()> {
        if !self.done || !self.manager.runtime_ready() {
            return Err(Error::Invalid("Boot release is not ready"));
        }
        if let Err(error) = self.backend.start_services() {
            disk::remove_file(&self.manager.config.ready)?;
            return Err(error);
        }
        Ok(())
    }
    pub fn disconnect(&mut self) -> Result<()> {
        self.last_seq = None;
        self.usb_started = false;
        self.lease.lock().unwrap().received = None;
        if !self.receiver.resumable {
            self.receiver.close()?;
        }
        Ok(())
    }
    pub fn telemetry(&self) -> Value {
        let internal = self.lease.lock().unwrap().internal;
        let status = self.status.lock().unwrap();
        let mut value = status.failure.clone();
        value["state"] = json!(status.state);
        value["fraction"] = json!(status.fraction);
        value["error"] = json!(status.error);
        value["failure_stage"] = json!(status.failure_stage);
        value["permission"] = json!(if internal {
            "internal_model"
        } else {
            "park_or_offroad"
        });
        value
    }
    fn select(&mut self, payload: &[u8]) -> Result<()> {
        let value: Value = parse_bounded(payload)?;
        if value == json!({"pause":true}) {
            self.lease.lock().unwrap().received = None;
            return Ok(());
        }
        let (manifest, proof) = if let Some(internal) = value.get("internal") {
            let proof = internal
                .as_object()
                .ok_or(Error::Invalid("Native model ownership proof missing"))?;
            let proof_field = |field| proof.get(field).and_then(Value::as_str).unwrap_or_default();
            if value.as_object().map(|value| value.len()) != Some(2)
                || value.get("manifest").is_none()
                || proof.get("internal") != Some(&Value::Bool(true))
                || !lower_hex(proof_field("token"), 32)
                || !manager::valid_boot_id(proof_field("boot"))
                || !lower_hex(proof_field("release"), 40)
            {
                return Err(Error::Invalid("Native model ownership proof missing"));
            }
            (
                &value["manifest"],
                Some((proof_field("boot"), proof_field("release"))),
            )
        } else {
            (&value, None)
        };
        self.check_parked_model(&manifest["model"])?;
        let commit = self.manager.selected_commit(manifest)?;
        if let Some((boot, release)) = proof {
            if release != commit {
                self.manager.save_wait(boot, &commit)?;
            } else {
                self.manager.clear_wait_on_new_boot(boot)?;
            }
        }
        let mut lease = self.lease.lock().unwrap();
        if !lease
            .selected
            .as_ref()
            .is_some_and(|selection| &selection.value == manifest)
        {
            self.next_try = Instant::now();
        }
        if proof.is_some() {
            lease.requires_park = true;
            lease.internal = true;
        }
        lease.selected = Some(Selection {
            value: manifest.clone(),
            commit,
        });
        lease.received = Some(Instant::now());
        Ok(())
    }
    fn usb(&mut self, kind: u16, payload: &[u8]) -> Result<Value> {
        if self.done || self.worker.is_some() {
            return Err(Error::Invalid("Boot activation already running"));
        }
        self.manager.check_storage()?;
        self.lease.lock().unwrap().selected = None;
        let root = &self.manager.config.root;
        match kind {
            BEGIN | BEGIN_RESUME | CHECK => {
                let manifest = UsbManifest::parse(payload)?;
                self.check_parked_model(&serde_json::to_value(&manifest.model)?)?;
                if kind == CHECK {
                    receiver::trusted(root, &manifest)?;
                    return Ok(json!({"complete":receiver::registered(root, &manifest, true)?}));
                }
                let result = self.receiver.begin(root, manifest, kind == BEGIN_RESUME)?;
                self.usb_started = true;
                Ok(result)
            }
            CHUNK if self.usb_started => self.receiver.chunk(payload),
            FINISH if self.usb_started && payload == b"{}" => self.receiver.finish(root),
            _ => Err(Error::Invalid(
                "USB transfer requires a valid BEGIN and message",
            )),
        }
    }
    pub fn handle(&mut self, kind: u16, seq: u32, payload: &[u8]) -> Result<Option<Reply>> {
        self.collect();
        if kind == HELLO_REQ {
            self.last_seq = Some(seq);
            self.usb_started = false;
            let usb = receiver::usb_enabled(&self.manager.config.root);
            let current = self.manager.current_commit().ok();
            return Reply::json(
                HELLO_RESP,
                seq,
                json!({
                    "protocol":2,"carrot_host":"jetson","carrot_boot_update_v1":true,"carrot_local_release_v1":true,
                    "carrot_wifi_v1":self.backend.wifi_supported(),"engine_state":"none","loaded":null,"sleep_after":0,
                    "carrot_usb_sha256_v1":usb,"carrot_usb_sha256_check_v1":usb,"carrot_usb_sha256_resume_v1":usb,
                    "usb_source_commit":current,"carrot_park_update_gate_v1":self.lease.lock().unwrap().requires_park,
                    "carrot_internal_update_v1":true
                }),
            );
        }
        if self.last_seq.is_some_and(|last| seq <= last) {
            return Ok(None);
        }
        self.last_seq = Some(seq);
        match kind {
            BEGIN | BEGIN_RESUME | CHECK | CHUNK | FINISH => {
                let value = match self.usb(kind, payload) {
                    Ok(mut value) => {
                        value["ok"] = json!(true);
                        value
                    }
                    Err(_) => {
                        self.usb_started = false;
                        let _ = self.receiver.close();
                        json!({"ok":false,"error":"USB package rejected; current release retained"})
                    }
                };
                Reply::json(ACK, seq, value)
            }
            SELECT => {
                if self.select(payload).is_err() {
                    self.lease.lock().unwrap().selected = None;
                    *self.status.lock().unwrap() = Status::failed(
                        "verifying",
                        "Selected release verification failed",
                        json!({}),
                    );
                }
                Ok(None)
            }
            WIFI => {
                self.backend.wifi(payload)?;
                Ok(None)
            }
            STATE_REQ => Reply::json(STATE_RESP, seq, json!({"carrot_update":self.telemetry()})),
            PING => Ok(Some(Reply {
                kind: PONG,
                seq,
                payload: Vec::new(),
            })),
            _ => Reply::json(
                PROTOCOL_ERROR,
                seq,
                json!({"error":"update_required","detail":"Boot release check pending"}),
            ),
        }
    }
    fn collect(&mut self) {
        if self
            .worker
            .as_ref()
            .is_some_and(|worker| worker.is_finished())
        {
            let worker = self.worker.take().unwrap();
            let delay = worker.join().unwrap_or_else(|_| {
                *self.status.lock().unwrap() = Status::failed(
                    "installing",
                    "Jetson update interrupted",
                    json!({"failure_reason":"interrupted"}),
                );
                Duration::from_secs(30)
            });
            self.next_try = Instant::now() + delay;
        }
    }
    pub fn tick(&mut self) -> Result<()> {
        self.collect();
        if !self.done && self.worker.is_none() {
            self.tick_idle()?;
        }
        let mut value = self.telemetry();
        value["updated"] = json!(disk::monotonic());
        disk::atomic_json(&self.manager.config.status, &value, 0o644)
    }
    fn tick_idle(&mut self) -> Result<()> {
        let lease = self.lease.lock().unwrap();
        if !lease.fresh() {
            let mut status = self.status.lock().unwrap();
            if status.state != "failed" {
                *status = Status::state(
                    if lease.requires_park {
                        "waiting_park"
                    } else {
                        "checking"
                    },
                    None,
                );
            }
            return Ok(());
        }
        let selection = lease.selected.as_ref().unwrap();
        if self.manager.current_commit()? == selection.commit {
            if disk::exists(&self.manager.paired_wait())? {
                *self.status.lock().unwrap() = Status::state("waiting_comma_reboot", None);
                return Ok(());
            }
            self.manager.check_storage()?;
            disk::atomic_json(
                &self.manager.config.ready,
                &json!({"boot_id":self.manager.boot_id()?,"source_commit":selection.commit}),
                0o644,
            )?;
            self.receiver.close()?;
            *self.status.lock().unwrap() = Status::state("ready", None);
            self.done = true;
        } else if Instant::now() >= self.next_try {
            let manifest = selection.value.clone();
            let commit = selection.commit.clone();
            drop(lease);
            let lease = Arc::clone(&self.lease);
            let manager = Arc::clone(&self.manager);
            let backend = Arc::clone(&self.backend);
            let status = Arc::clone(&self.status);
            self.worker = Some(thread::spawn(move || {
                install(&manager, &*backend, &lease, &status, &manifest, &commit)
            }));
        }
        Ok(())
    }
}
fn install(
    manager: &Manager,
    backend: &dyn Backend,
    lease: &Mutex<Lease>,
    status: &Mutex<Status>,
    manifest: &Value,
    commit: &str,
) -> Duration {
    let mut stage = if matches!(manifest["delivery"].as_str(), Some("local" | "usb")) {
        "verifying"
    } else {
        "downloading"
    };
    *status.lock().unwrap() = Status::state(stage, Some(0.0));
    let outcome = (|| {
        let progress = |fraction| *status.lock().unwrap() = Status::state(stage, Some(fraction));
        manager.stage(manifest, backend, &progress)?;
        stage = "installing";
        *status.lock().unwrap() = Status::state(stage, None);
        backend.stop_services()?;
        let allowed = || {
            let lease = lease.lock().unwrap();
            // A fresh heartbeat for a different release can never authorize this worker.
            if lease.requires_park {
                lease.fresh()
                    && lease
                        .selected
                        .as_ref()
                        .is_some_and(|value| value.commit == commit)
            } else {
                true
            }
        };
        manager.activate(backend, &allowed)
    })();
    let mut delay = 30;
    let outcome = match outcome {
        Ok(activation)
            if manager.current_commit().as_deref().ok() == Some(commit)
                && activation != Activation::Recovered =>
        {
            Status::state("checking", None)
        }
        Ok(activation) => {
            let failure = match activation {
                Activation::Rejected(failure) => failure,
                _ => json!({"failure_reason":"rollback"}),
            };
            Status::failed(
                stage,
                "Candidate validation failed; previous release retained",
                failure,
            )
        }
        Err(Error::Deferred) => {
            delay = 1;
            Status::state("waiting_park", None)
        }
        Err(Error::Download) if stage == "downloading" => {
            let mut waiting = Status::state("waiting_internet", None);
            waiting.error = "Download unavailable; retrying";
            waiting
        }
        Err(error) => Status::failed(
            stage,
            "Jetson update failed",
            manager::failure(&error, false),
        ),
    };
    *status.lock().unwrap() = outcome;
    Duration::from_secs(delay)
}
