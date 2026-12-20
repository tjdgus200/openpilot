use crate::{disk, gate::*, Backend, Config, Error, Gate, Manager, Result, Runtime, UsbManifest};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
    sync::Arc,
};

struct Sandbox {
    _directory: disk::TempDir,
    config: Config,
}
impl Sandbox {
    fn new() -> Self {
        let directory = disk::TempDir::new(&std::env::temp_dir(), "jet-update-test").unwrap();
        let root = directory.0.join("host");
        let run = directory.0.join("run");
        fs::create_dir(&root).unwrap();
        fs::create_dir(&run).unwrap();
        fs::create_dir(root.join("updater")).unwrap();
        fs::write(
            root.join("updater/usb-sha256-policy.json"),
            br#"{"format":1,"integrity":"sha256","transport":"usb"}"#,
        )
        .unwrap();
        let boot_id = run.join("boot-id");
        fs::write(&boot_id, "00586ffd-ac6c-49dc-8e65-34e62ccbf9de").unwrap();
        let config = Config {
            root,
            protected_marker: run.join("protected"),
            storage_status: run.join("storage"),
            boot_id,
            ready: run.join("ready"),
            status: run.join("status"),
            lock: run.join("lock"),
        };
        Self {
            _directory: directory,
            config,
        }
    }
    fn gate(&self, parked: bool) -> Gate {
        Gate::new(
            Manager::new(self.config.clone()).unwrap(),
            Arc::new(FixtureBackend),
            parked,
        )
        .unwrap()
    }
}
struct FixtureBackend;
impl Backend for FixtureBackend {
    fn check_runtime(&self, runtime: &Runtime) -> Result<()> {
        runtime.validate()
    }
    fn stop_services(&self) -> Result<()> {
        Ok(())
    }
    fn services_stopped(&self) -> Result<()> {
        Ok(())
    }
    fn start_services(&self) -> Result<()> {
        Ok(())
    }
    fn probe(
        &self,
        _release: &Path,
        _cache: &Path,
        _allowed: &(dyn Fn() -> bool + Sync),
    ) -> Result<()> {
        Err(Error::Probe {
            reason: "probe_failed",
            exit: Some(75),
        })
    }
}

fn usb(bundle: &[u8], model: &[u8]) -> Value {
    fn asset(data: &[u8]) -> Value {
        json!({"size":data.len(),"sha256":format!("{:x}",Sha256::digest(data)),"url":"https://nas.example/model"})
    }
    json!({
        "format":2,"delivery":"usb","integrity":"sha256","profile":"fixture",
        "source_commit":"1234567890123456789012345678901234567890",
        "runtime":{"arch":"aarch64","l4t":"36.4.7","tensorrt":"10.3.0"},
        "storage_format":1,"bundle":asset(bundle),"model":asset(model)
    })
}
fn request(gate: &mut Gate, kind: u16, seq: u32, value: &[u8]) -> Value {
    let reply = gate.handle(kind, seq, value).unwrap().unwrap();
    assert_eq!(reply.seq, seq);
    if (0x4010..=0x4017).contains(&kind) {
        assert_eq!(reply.kind, ACK);
    }
    serde_json::from_slice(&reply.payload).unwrap()
}
fn chunk(index: u8, offset: u64, value: &[u8]) -> Vec<u8> {
    let mut bytes = vec![index];
    bytes.extend(offset.to_le_bytes());
    bytes.extend(value);
    bytes
}
#[test]
#[ignore = "requires eight separately staged release archives"]
fn eight_released_pins_match_archive_source_model_size_and_digest() {
    let out = std::env::var_os("JET_TEST_HOSTS")
        .map(PathBuf::from)
        .expect("set JET_TEST_HOSTS to the eight extracted QA profile directories");
    for key in [
        "ctv3m",
        "fairy-tale-v1-1",
        "flip-flop",
        "light-speed",
        "light-speed-2",
        "n16",
        "n16-kr-v8",
        "springbok",
    ] {
        let path = out.join(key);
        let bytes = fs::read(path.join("usb_host_sha256_release.json")).unwrap();
        let manifest = UsbManifest::parse(&bytes).unwrap();
        let bundle = path.join("host.tar.gz");
        disk::verify_asset(&bundle, &manifest.bundle.identity()).unwrap();
        let gzip = flate2::read::GzDecoder::new(fs::File::open(bundle).unwrap());
        let mut archive = tar::Archive::new(gzip);
        let mut commit = None;
        let mut model = None;
        for entry in archive.entries().unwrap() {
            let mut entry = entry.unwrap();
            let name = entry.path().unwrap();
            if name == Path::new("SOURCE_COMMIT") {
                let mut value = String::new();
                entry.read_to_string(&mut value).unwrap();
                commit = Some(value.trim().to_owned());
            } else if name == Path::new("openpilot/selfdrive/modeld/jetlink/jetson_model.json") {
                let spec: Value = serde_json::from_reader(entry).unwrap();
                model = Some(spec);
            }
        }
        assert_eq!(
            commit.as_deref(),
            Some(manifest.source_commit.as_str()),
            "{key}"
        );
        let model = model.expect("Missing verified model pin");
        // Serving compares the whole ModelSpec, including sparse output slices.
        // Catch an otherwise valid release with the wrong graph contract.
        let profile_path =
            PathBuf::from(std::env::var_os("JET_TEST_PROFILES").unwrap_or_else(|| {
                PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .join("../engine/profiles")
                    .into_os_string()
            }))
            .join(format!("{key}.json"));
        let profile: Value = serde_json::from_slice(&fs::read(profile_path).unwrap()).unwrap();
        assert_eq!(model, profile["spec"], "{key}");
        assert_eq!(model["sha256"], manifest.model.sha256, "{key}");
        assert_eq!(model["nbytes"], manifest.model.size, "{key}");
    }
}
#[test]
fn resume_reconnect_requires_begin_and_restores_offsets() {
    let sandbox = Sandbox::new();
    let manifest = usb(b"bundle", b"model").to_string();
    let mut gate = sandbox.gate(false);
    let hello = request(&mut gate, 1, 1, b"{}");
    assert_eq!(hello["protocol"], 2);
    assert_eq!(hello["carrot_usb_sha256_resume_v1"], true);
    assert_eq!(
        request(&mut gate, CHECK, 2, manifest.as_bytes()),
        json!({"complete":false,"ok":true})
    );
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 3, manifest.as_bytes())["offsets"],
        json!([0, 0])
    );
    assert_eq!(
        request(&mut gate, CHUNK, 4, &chunk(0, 0, b"bu"))["offset"],
        2
    );
    assert_eq!(
        request(&mut gate, CHUNK, 5, &chunk(1, 0, b"m"))["offset"],
        1
    );
    gate.disconnect().unwrap();
    request(&mut gate, 1, 1, b"{}");
    assert!(gate
        .handle(CHUNK, 1, &chunk(0, 2, b"ndle"))
        .unwrap()
        .is_none());
    let mut alternate: Value = serde_json::from_str(&manifest).unwrap();
    alternate["bundle"]["url"] = json!("https://alt.example/bundle");
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 2, alternate.to_string().as_bytes())["offsets"],
        json!([2, 1])
    );
    assert_eq!(
        request(&mut gate, CHUNK, 3, &chunk(0, 2, b"ndle"))["offset"],
        6
    );
    assert_eq!(
        request(&mut gate, CHUNK, 4, &chunk(1, 1, b"odel"))["offset"],
        5
    );
    assert_eq!(
        request(&mut gate, FINISH, 5, b"{}"),
        json!({"complete":true,"ok":true})
    );
    assert_eq!(
        request(&mut gate, CHECK, 6, manifest.as_bytes()),
        json!({"complete":true,"ok":true})
    );
    assert!(!sandbox.config.root.join("current").exists());
    let registered = sandbox.config.root.join("local-releases/fixture");
    fs::write(registered.join("model.onnx"), b"wrong").unwrap();
    assert_eq!(
        request(&mut gate, CHECK, 7, manifest.as_bytes())["ok"],
        false
    );
}
#[test]
fn rejects_corrupt_assets_wrong_offset_and_unauthorized_policy() {
    let sandbox = Sandbox::new();
    let manifest = usb(b"bundle", b"model").to_string();
    let mut gate = sandbox.gate(true);
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 1, manifest.as_bytes())["ok"],
        true
    );
    assert_eq!(
        request(&mut gate, CHUNK, 2, &chunk(0, 1, b"bundle"))["ok"],
        false
    );
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 3, manifest.as_bytes())["offsets"],
        json!([0, 0])
    );
    assert_eq!(
        request(&mut gate, CHUNK, 4, &chunk(0, 0, b"wrongx"))["ok"],
        true
    );
    assert_eq!(
        request(&mut gate, CHUNK, 5, &chunk(1, 0, b"model"))["ok"],
        true
    );
    assert_eq!(request(&mut gate, FINISH, 6, b"{}")["ok"], false);
    assert!(!sandbox.config.root.join("local-releases/fixture").exists());
    fs::remove_file(sandbox.config.root.join("updater/usb-sha256-policy.json")).unwrap();
    assert_eq!(
        request(&mut gate, 1, 7, b"{}")["carrot_usb_sha256_v1"],
        false
    );
    assert_eq!(
        request(&mut gate, BEGIN, 8, manifest.as_bytes())["ok"],
        false
    );
}
#[test]
fn reconnect_without_begin_and_nonresumable_disconnect_discard_bytes() {
    let sandbox = Sandbox::new();
    let manifest = usb(b"bundle", b"model").to_string();
    let mut gate = sandbox.gate(false);
    assert_eq!(
        request(&mut gate, BEGIN, 1, manifest.as_bytes()),
        json!({"ok":true,"complete":false})
    );
    request(&mut gate, CHUNK, 2, &chunk(1, 0, b"mo"));
    gate.disconnect().unwrap();
    assert_eq!(
        request(&mut gate, CHUNK, 1, &chunk(1, 2, b"del"))["ok"],
        false
    );
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 2, manifest.as_bytes())["offsets"],
        json!([0, 0])
    );
}
#[test]
fn rejects_malformed_manifests_and_unprotected_data() {
    let sandbox = Sandbox::new();
    let mut value = usb(b"bundle", b"model");
    for (key, invalid) in [
        ("format", json!(true)),
        ("profile", json!("../fixture")),
        ("storage_format", json!(0)),
    ] {
        let mut bad = value.clone();
        bad[key] = invalid;
        assert!(UsbManifest::parse(bad.to_string().as_bytes()).is_err());
    }
    value["bundle"]["url"] = json!("https://example.com@untrusted.example/file");
    assert!(UsbManifest::parse(value.to_string().as_bytes()).is_err());
    let mut gate = sandbox.gate(false);
    fs::write(&sandbox.config.protected_marker, b"").unwrap();
    fs::write(&sandbox.config.storage_status, br#"{"state":"recovery"}"#).unwrap();
    let manifest = usb(b"bundle", b"model").to_string();
    assert_eq!(
        request(&mut gate, BEGIN_RESUME, 1, manifest.as_bytes())["ok"],
        false
    );
    assert!(!sandbox.config.root.join("usb-incoming").exists());
}
#[test]
fn paired_reboot_barrier_survives_gate_restart() {
    let sandbox = Sandbox::new();
    let original = usb(b"bundle", b"model");
    let manifest = original.to_string();
    let mut gate = sandbox.gate(false);
    request(&mut gate, BEGIN, 1, manifest.as_bytes());
    request(&mut gate, CHUNK, 2, &chunk(0, 0, b"bundle"));
    request(&mut gate, CHUNK, 3, &chunk(1, 0, b"model"));
    request(&mut gate, FINISH, 4, b"{}");
    let boot = "00586ffd-ac6c-49dc-8e65-34e62ccbf9de";
    let proof = |boot: &str, release: Value| {
        json!({"manifest":original,"internal":{
            "internal":true,"token":"00112233445566778899aabbccddeeff","boot":boot,"release":release
        }})
        .to_string()
    };
    gate.handle(
        SELECT,
        5,
        proof(boot, json!("0000000000000000000000000000000000000000")).as_bytes(),
    )
    .unwrap();
    let wait = sandbox.config.root.join("updates/wait-comma-boot.json");
    assert!(wait.is_file());
    drop(gate);
    let mut gate = sandbox.gate(true);
    gate.handle(
        SELECT,
        1,
        proof(boot, original["source_commit"].clone()).as_bytes(),
    )
    .unwrap();
    assert!(wait.is_file());
    gate.handle(
        SELECT,
        2,
        proof(
            "db0b7222-8001-40fe-a94f-ad304c325502",
            original["source_commit"].clone(),
        )
        .as_bytes(),
    )
    .unwrap();
    assert!(!wait.exists());
    gate.disconnect().unwrap();
    gate.tick().unwrap();
    assert_eq!(gate.telemetry()["state"], "waiting_park");
    assert!(!sandbox.config.ready.exists());
}

#[cfg(unix)]
#[test]
fn interrupted_swap_restores_previous_release_and_quarantines_pending() {
    let sandbox = Sandbox::new();
    let root = &sandbox.config.root;
    fs::create_dir_all(root.join("releases/old")).unwrap();
    fs::create_dir_all(root.join("releases/new")).unwrap();
    fs::create_dir(root.join("updates")).unwrap();
    fs::create_dir(root.join("cache")).unwrap();
    let old = root.join("releases/old");
    std::os::unix::fs::symlink(root.join("releases/new"), root.join("current")).unwrap();
    disk::atomic_json(
        &root.join("updates/transaction.json"),
        &json!({"release":old,"last_loaded":null}),
        0o600,
    )
    .unwrap();
    disk::atomic_json(
        &root.join("updates/pending.json"),
        &json!({"bad":"interrupted"}),
        0o600,
    )
    .unwrap();
    let manager = Manager::new(sandbox.config.clone()).unwrap();
    assert_eq!(
        manager.activate(&FixtureBackend, &|| false).unwrap(),
        crate::Activation::Recovered
    );
    assert_eq!(
        fs::read_link(root.join("current")).unwrap(),
        old.canonicalize().unwrap()
    );
    assert!(!root.join("updates/transaction.json").exists());
    assert!(!root.join("updates/pending.json").exists());
    assert!(root.join("updates/interrupted.json").is_file());
}

#[cfg(unix)]
#[test]
fn expired_permission_keeps_pending_probe_failure_rejects_and_restores_current() {
    use crate::{receiver::NAMES, Activation};
    let sandbox = Sandbox::new();
    let root = &sandbox.config.root;
    let manifest = UsbManifest::parse(usb(b"bundle", b"model").to_string().as_bytes()).unwrap();
    let record = manifest.record();
    for name in [
        "releases/old",
        "updates",
        "cache/models",
        "local-releases/fixture",
    ] {
        fs::create_dir_all(root.join(name)).unwrap();
    }
    let new = root.join("releases").join(&manifest.source_commit);
    let pin = new.join("openpilot/selfdrive/modeld/jetlink/jetson_model.json");
    fs::create_dir_all(pin.parent().unwrap()).unwrap();
    fs::write(new.join("SOURCE_COMMIT"), &manifest.source_commit).unwrap();
    fs::write(new.join(".bundle-sha256"), &manifest.bundle.sha256).unwrap();
    disk::atomic_json(
        &pin,
        &json!({"sha256":manifest.model.sha256,"nbytes":manifest.model.size}),
        0o644,
    )
    .unwrap();
    disk::atomic_json(
        &root.join("local-releases/fixture/record.json"),
        &record,
        0o644,
    )
    .unwrap();
    fs::write(
        root.join("local-releases/fixture").join(NAMES[0]),
        b"bundle",
    )
    .unwrap();
    fs::write(root.join("local-releases/fixture").join(NAMES[1]), b"model").unwrap();
    fs::write(
        root.join("cache/models")
            .join(format!("{}.onnx", &manifest.model.sha256[..16])),
        b"model",
    )
    .unwrap();
    let old = root.join("releases/old");
    std::os::unix::fs::symlink(&old, root.join("current")).unwrap();
    let pending = root.join("updates/pending.json");
    disk::atomic_json(&pending, &record.selection, 0o600).unwrap();
    let manager = Manager::new(sandbox.config.clone()).unwrap();
    assert!(matches!(
        manager.activate(&FixtureBackend, &|| false),
        Err(Error::Deferred)
    ));
    assert!(pending.is_file());
    let activation = manager.activate(&FixtureBackend, &|| true).unwrap();
    assert_eq!(
        activation,
        Activation::Rejected(
            json!({"failure_reason":"probe_failed","probe_step":"inference","probe_exit":75})
        )
    );
    assert_eq!(
        fs::read_link(root.join("current")).unwrap(),
        old.canonicalize().unwrap()
    );
    assert!(!root.join("updates/transaction.json").exists());
    assert!(!pending.exists());
    assert!(root.join("updates/rejected.json").is_file());
}
