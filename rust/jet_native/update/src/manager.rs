use crate::{
    disk,
    manifest::{
        lower_hex, nas_url, Asset, LocalSelection, RemoteAsset, Runtime, SignedManifest,
        UsbManifest,
    },
    receiver, Config, Error, Result,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

pub const DEFAULT_MANIFEST: &str =
    "https://upload.shind0.synology.me/models/jetlink-host-stable/manifest.json";
const SIGNING_KEY: &str = "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAEhNI8j6VWOnj0/JAD+CbNLSnJVZUzCgqWmE57QO8YOw=\n-----END PUBLIC KEY-----\n";

pub trait Backend: Send + Sync + 'static {
    fn check_runtime(&self, runtime: &Runtime) -> Result<()>;
    fn stop_services(&self) -> Result<()>;
    fn services_stopped(&self) -> Result<()>;
    fn start_services(&self) -> Result<()>;
    /// Execute an isolated native candidate, cancelling and reaping its process group on expiry.
    /// Return an error if the candidate has no compatible native probe.
    fn probe(
        &self,
        release: &Path,
        cache: &Path,
        allowed: &(dyn Fn() -> bool + Sync),
    ) -> Result<()>;
    fn wifi(&self, _payload: &[u8]) -> Result<()> {
        Err(Error::Invalid("Wi-Fi provisioning unavailable"))
    }
    fn wifi_supported(&self) -> bool {
        false
    }
}

pub struct Manager {
    pub config: Config,
    _lock: File,
}
#[derive(Debug, PartialEq)]
pub enum Activation {
    Idle,
    Applied,
    Recovered,
    Rejected(Value),
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Checkpoint {
    release: PathBuf,
    last_loaded: Option<String>,
}

struct Release {
    commit: String,
    runtime: Runtime,
    bundle: Asset,
    model: Asset,
}
impl Manager {
    pub fn new(config: Config) -> Result<Self> {
        disk::owned(&config.root, true)?;
        let lock = disk::lock(&config.lock)?;
        Ok(Self {
            config,
            _lock: lock,
        })
    }
    pub fn boot_id(&self) -> Result<String> {
        Ok(disk::read_text(&self.config.boot_id, 256)?.trim().into())
    }
    pub fn boot_enabled(&self) -> Result<bool> {
        let marker = self.config.root.join("boot-update-required");
        if !disk::exists(&marker)? {
            return Ok(false);
        }
        disk::owned(&marker, false)?;
        Ok(disk::read_text(&marker, 256)?.trim() != self.boot_id()?)
    }
    pub fn current_commit(&self) -> Result<String> {
        let commit: String = disk::read_text(&self.config.root.join("current/SOURCE_COMMIT"), 256)?
            .trim()
            .into();
        if !lower_hex(&commit, 40) {
            return Err(Error::Invalid("Invalid current source commit"));
        }
        Ok(commit)
    }
    pub fn runtime_ready(&self) -> bool {
        (|| -> Result<bool> {
            let ready: Value = disk::read_json(&self.config.ready)?;
            Ok(ready["boot_id"] == self.boot_id()?
                && ready["source_commit"] == self.current_commit()?)
        })()
        .unwrap_or(false)
    }
    pub(crate) fn protected(&self) -> Result<bool> {
        disk::exists(&self.config.protected_marker)
    }
    pub(crate) fn check_storage(&self) -> Result<()> {
        if self.protected()? {
            let storage: Value = disk::read_json(&self.config.storage_status)?;
            if storage["state"] != "protected" {
                return Err(Error::Invalid("Protected DATA storage unavailable"));
            }
        }
        Ok(())
    }
    fn updates(&self) -> Result<PathBuf> {
        let path = self.config.root.join("updates");
        disk::mkdir_owned(&path, 0o755)?;
        Ok(path)
    }
    pub(crate) fn paired_wait(&self) -> PathBuf {
        self.config.root.join("updates/wait-comma-boot.json")
    }
    pub(crate) fn save_wait(&self, boot: &str, source_commit: &str) -> Result<()> {
        self.updates()?;
        let path = self.paired_wait();
        let value = json!({"boot":boot,"source_commit":source_commit});
        if !disk::exists(&path)? || disk::read_json::<Value>(&path)? != value {
            disk::atomic_json(&path, &value, 0o600)?;
        }
        Ok(())
    }
    pub(crate) fn clear_wait_on_new_boot(&self, boot: &str) -> Result<()> {
        let path = self.paired_wait();
        if disk::exists(&path)? {
            let value: Value = disk::read_json(&path)?;
            let prior = value["boot"]
                .as_str()
                .filter(|b| valid_boot_id(b))
                .ok_or(Error::Invalid("Invalid paired reboot checkpoint"))?;
            if prior != boot {
                disk::remove_file(&path)?;
                disk::sync_dir(disk::parent(&path)?)?;
            }
        }
        Ok(())
    }
    pub fn selected_commit(&self, value: &Value) -> Result<String> {
        self.check_storage()?;
        let root = &self.config.root;
        match value["delivery"].as_str() {
            Some("usb") => {
                let manifest: UsbManifest = serde_json::from_value(value.clone())?;
                receiver::trusted(root, &manifest)?;
                if !receiver::registered(root, &manifest, false)? {
                    return Err(Error::Invalid(
                        "Transfer verified USB package before selection",
                    ));
                }
                Ok(manifest.source_commit)
            }
            Some("local") => {
                let selection = serde_json::from_value(value.clone())?;
                Ok(receiver::resolve(root, &selection)?.1.source_commit)
            }
            _ => Ok(self.signed(value)?.source_commit),
        }
    }
    fn signed(&self, value: &Value) -> Result<SignedManifest> {
        let manifest = SignedManifest::from_value(value, self.protected()?)?;
        // Canonicalize the complete manifest, including unknown signed metadata, before checking
        // the release key pinned in the installed binary. Verification never consults candidate files.
        let mut signed = value.clone();
        signed
            .as_object_mut()
            .ok_or(Error::Invalid("Invalid signed manifest"))?
            .remove("signature");
        let sorted = canonical_signed_json(&signed)?;
        let signature = STANDARD
            .decode(&manifest.signature)
            .map_err(|_| Error::Invalid("Invalid release signature"))?;
        if signature.len() != 64 || STANDARD.encode(&signature) != manifest.signature {
            return Err(Error::Invalid(
                "Invalid release signature length or encoding",
            ));
        }
        let temp = disk::TempDir::new(&self.updates()?, "signature")?;
        let payload = temp.0.join("payload.json");
        let key = temp.0.join("signer.pem");
        let sig = temp.0.join("signature");
        fs::write(&payload, sorted)?;
        fs::write(&key, SIGNING_KEY)?;
        fs::write(&sig, &signature)?;
        let status = Command::new("/usr/bin/openssl")
            .args(["pkeyutl", "-verify", "-pubin", "-rawin", "-inkey"])
            .arg(key)
            .arg("-sigfile")
            .arg(sig)
            .arg("-in")
            .arg(payload)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()?;
        if !status.success() {
            return Err(Error::Invalid("Release signature verification failed"));
        }
        Ok(manifest)
    }
    pub fn stage_url(
        &self,
        url: &str,
        backend: &dyn Backend,
        progress: &dyn Fn(f64),
    ) -> Result<()> {
        self.check_storage()?;
        nas_url(url)?;
        let temp = disk::TempDir::new(&self.updates()?, "signed-manifest")?;
        let path = temp.0.join("manifest.json");
        download(url, &path, 65536, 30)?;
        self.stage(&disk::read_json(&path)?, backend, progress)
    }
    pub fn stage(
        &self,
        value: &Value,
        backend: &dyn Backend,
        progress: &dyn Fn(f64),
    ) -> Result<()> {
        self.check_storage()?;
        let root = &self.config.root;
        let (selection, release, bundle, source_model, model_remote, _signed_temp) =
            match value["delivery"].as_str() {
                Some("usb") | Some("local") => {
                    let selection: LocalSelection = if value["delivery"] == "usb" {
                        let manifest: UsbManifest = serde_json::from_value(value.clone())?;
                        receiver::trusted(root, &manifest)?;
                        if !receiver::registered(root, &manifest, false)? {
                            return Err(Error::Invalid(
                                "Transfer verified USB package before selection",
                            ));
                        }
                        manifest.record().selection
                    } else {
                        serde_json::from_value(value.clone())?
                    };
                    let (directory, local) = receiver::resolve(root, &selection)?;
                    let release = Release {
                        commit: local.source_commit.clone(),
                        runtime: local.runtime.clone(),
                        bundle: local.bundle.clone(),
                        model: selection.model.clone(),
                    };
                    backend.check_runtime(&release.runtime)?;
                    receiver::verify_assets(&directory, &local)?;
                    (
                        serde_json::to_value(selection)?,
                        release,
                        directory.join("host.tar.gz"),
                        Some(directory.join("model.onnx")),
                        None,
                        None,
                    )
                }
                _ => {
                    let signed = self.signed(value)?;
                    if self.current_commit()? == signed.source_commit {
                        return Ok(());
                    }
                    backend.check_runtime(&signed.runtime)?;
                    let release = Release {
                        commit: signed.source_commit,
                        runtime: signed.runtime,
                        bundle: signed.bundle.identity(),
                        model: signed.model.identity(),
                    };
                    let bundle = self.updates()?.join(format!("{}.tar.gz", release.commit));
                    fetch(&signed.bundle, &bundle)?;
                    progress(1.0);
                    (
                        value.clone(),
                        release,
                        bundle,
                        None,
                        Some(signed.model),
                        None::<disk::TempDir>,
                    )
                }
            };
        let releases = root.join("releases");
        disk::mkdir_owned(&releases, 0o755)?;
        let candidate = releases.join(&release.commit);
        if !disk::exists(&candidate)? {
            let temporary = disk::TempDir::new(&releases, "local")?;
            disk::extract_bundle(&bundle, &temporary.0)?;
            check_bundle(&temporary.0, &release)?;
            disk::atomic_bytes(
                &temporary.0.join(".bundle-sha256"),
                release.bundle.sha256.as_bytes(),
                0o644,
            )?;
            disk::chmod(&temporary.0, 0o755)?;
            disk::sync_dir(&temporary.0)?;
            fs::rename(&temporary.0, &candidate)?;
            disk::sync_dir(&releases)?;
        }
        check_extracted(&candidate, &release)?;
        let model = self.model_path(&release.model);
        fs::create_dir_all(disk::parent(&model)?)?;
        if disk::exists(&model)? && fs::symlink_metadata(&model)?.is_symlink() {
            return Err(Error::Invalid("Invalid model cache symlink"));
        }
        if let Some(source) = source_model {
            if disk::verify_asset(&model, &release.model).is_err() {
                disk::atomic_write(&model, 0o644, |file| {
                    io::copy(&mut File::open(source)?, file)?;
                    Ok(())
                })?;
                disk::verify_asset(&model, &release.model)?;
            }
        } else if let Some(remote) = model_remote {
            fetch(&remote, &model)?;
        }
        disk::model_owner(&model)?;
        disk::atomic_json(&self.updates()?.join("pending.json"), &selection, 0o600)?;
        if selection["delivery"] != "local" {
            self.update_status("staged", Some(&release.commit), None)?;
        }
        progress(1.0);
        disk::sync_filesystem();
        Ok(())
    }
    fn model_path(&self, model: &Asset) -> PathBuf {
        self.config
            .root
            .join("cache/models")
            .join(format!("{}.onnx", &model.sha256[..16]))
    }
    fn pending_release(&self, value: &Value, backend: &dyn Backend) -> Result<Release> {
        self.check_storage()?;
        let release = if value["delivery"] == "local" {
            let selection: LocalSelection = serde_json::from_value(value.clone())?;
            let (_, local) = receiver::resolve(&self.config.root, &selection)?;
            Release {
                commit: local.source_commit,
                runtime: local.runtime,
                bundle: local.bundle,
                model: selection.model,
            }
        } else {
            let signed = self.signed(value)?;
            Release {
                commit: signed.source_commit,
                runtime: signed.runtime,
                bundle: signed.bundle.identity(),
                model: signed.model.identity(),
            }
        };
        backend.check_runtime(&release.runtime)?;
        check_extracted(
            &self.config.root.join("releases").join(&release.commit),
            &release,
        )?;
        disk::verify_asset(&self.model_path(&release.model), &release.model)?;
        Ok(release)
    }
    fn update_status(&self, state: &str, commit: Option<&str>, error: Option<&str>) -> Result<()> {
        let mut value = json!({"state":state,"updated":disk::unix_time()});
        if let Some(commit) = commit {
            value["source_commit"] = json!(commit);
        }
        if let Some(error) = error {
            value["error"] = json!(error);
        }
        disk::atomic_json(&self.config.root.join("updates/status.json"), &value, 0o644)
    }
    fn validated_release_path(&self, path: &Path) -> Result<PathBuf> {
        disk::owned(path, true)?;
        let actual = path.canonicalize()?;
        let parent = self.config.root.join("releases").canonicalize()?;
        if actual.parent() != Some(parent.as_path()) {
            return Err(Error::Invalid("Invalid recovery release directory"));
        }
        Ok(actual)
    }
    fn restore(&self, checkpoint: &Checkpoint, scratch: &str) -> Result<()> {
        let old = self.validated_release_path(&checkpoint.release)?;
        disk::replace_current(&self.config.root, &old, scratch)?;
        let remembered = self.config.root.join("cache/last-loaded.json");
        match &checkpoint.last_loaded {
            Some(model) => {
                disk::atomic_bytes(&remembered, model.as_bytes(), 0o644)?;
                disk::model_owner(&remembered)?;
            }
            None => {
                disk::remove_file(&remembered)?;
                disk::sync_dir(disk::parent(&remembered)?)?;
            }
        }
        Ok(())
    }
    pub fn recovery_needed(&self) -> Result<bool> {
        disk::exists(&self.config.root.join("updates/transaction.json"))
    }
    pub fn activate(
        &self,
        backend: &dyn Backend,
        allowed: &(dyn Fn() -> bool + Sync),
    ) -> Result<Activation> {
        self.check_storage()?;
        let updates = self.config.root.join("updates");
        let pending = updates.join("pending.json");
        let transaction = updates.join("transaction.json");
        let interrupted = disk::exists(&transaction)?;
        if !interrupted && !disk::exists(&pending)? {
            return Ok(Activation::Idle);
        }
        disk::owned(&updates, true)?;
        backend.services_stopped()?;
        if interrupted {
            disk::owned(&transaction, false)?;
            let checkpoint = disk::read_json(&transaction)?;
            self.restore(&checkpoint, "current.recovery")?;
            if disk::exists(&pending)? {
                fs::rename(&pending, updates.join("interrupted.json"))?;
            }
            self.update_status("recovered", None, None)?;
            disk::sync_filesystem();
            disk::remove_file(&transaction)?;
            disk::sync_dir(&updates)?;
            return Ok(Activation::Recovered);
        }
        disk::owned(&pending, false)?;
        let release = self.pending_release(&disk::read_json(&pending)?, backend)?;
        let current = self.config.root.join("current");
        let candidate =
            self.validated_release_path(&self.config.root.join("releases").join(&release.commit))?;
        let previous = self.validated_release_path(&current.canonicalize()?)?;
        let remembered = self.config.root.join("cache/last-loaded.json");
        let previous_model = if disk::exists(&remembered)? {
            Some(disk::read_text(&remembered, 32768)?)
        } else {
            None
        };
        let saved = Checkpoint {
            release: previous,
            last_loaded: previous_model,
        };
        disk::atomic_json(&transaction, &saved, 0o600)?;
        let mut probing = false;
        let result = (|| {
            ensure_allowed(allowed)?;
            probing = true;
            backend.probe(&candidate, &self.config.root.join("cache"), allowed)?;
            probing = false;
            ensure_allowed(allowed)?;
            disk::atomic_json(&updates.join("previous.json"), &saved, 0o600)?;
            backend.services_stopped()?;
            ensure_allowed(allowed)?;
            disk::replace_current(&self.config.root, &candidate, "current.next")?;
            self.update_status("applied", Some(&release.commit), None)?;
            disk::remove_file(&pending)?;
            disk::sync_filesystem();
            disk::remove_file(&transaction)?;
            disk::sync_dir(&updates)
        })();
        match result {
            Ok(()) => Ok(Activation::Applied),
            Err(error) => {
                disk::remove_file(&self.config.root.join("current.next"))?;
                self.restore(&saved, "current.rollback")?;
                let deferred = matches!(error, Error::Deferred);
                let (state, status_error) = if deferred {
                    ("waiting_park", "Fresh Park permission required")
                } else {
                    ("rejected", "Candidate validation failed")
                };
                self.update_status(state, None, Some(status_error))?;
                if !deferred && disk::exists(&pending)? {
                    fs::rename(&pending, updates.join("rejected.json"))?;
                }
                disk::sync_filesystem();
                disk::remove_file(&transaction)?;
                disk::sync_dir(&updates)?;
                if deferred {
                    Err(error)
                } else {
                    Ok(Activation::Rejected(failure(&error, probing)))
                }
            }
        }
    }
}
fn ensure_allowed(allowed: &(dyn Fn() -> bool + Sync)) -> Result<()> {
    if allowed() {
        Ok(())
    } else {
        Err(Error::Deferred)
    }
}
pub(crate) fn valid_boot_id(value: &str) -> bool {
    value.len() == 36
        && value
            .bytes()
            .all(|b| b == b'-' || b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn check_bundle(path: &Path, release: &Release) -> Result<()> {
    let source = path.join("SOURCE_COMMIT");
    disk::owned(&source, false)?;
    if disk::read_text(&source, 256)?.trim() != release.commit {
        return Err(Error::Invalid("Bundle source identity mismatch"));
    }
    let pin = path.join("openpilot/selfdrive/modeld/jetlink/jetson_model.json");
    let pin = if disk::exists(&pin)? {
        pin
    } else {
        pin.with_file_name("cinque_v2.json")
    };
    disk::owned(&pin, false)?;
    let spec: Value = disk::read_json(&pin)?;
    if spec["sha256"] != release.model.sha256 || spec["nbytes"] != release.model.size {
        return Err(Error::Invalid(
            "Bundle model contract differs from manifest",
        ));
    }
    Ok(())
}
fn check_extracted(path: &Path, release: &Release) -> Result<()> {
    disk::owned(path, true)?;
    let stamp = path.join(".bundle-sha256");
    disk::owned(&stamp, false)?;
    if disk::read_text(&stamp, 128)? != release.bundle.sha256 {
        return Err(Error::Invalid(
            "Existing release has a different bundle identity",
        ));
    }
    check_bundle(path, release)
}
fn canonical_signed_json(value: &Value) -> Result<String> {
    fn encode(value: &Value, out: &mut String) -> Result<()> {
        match value {
            Value::Object(map) => {
                out.push('{');
                let mut keys = map.keys().collect::<Vec<_>>();
                keys.sort_unstable();
                for (i, key) in keys.into_iter().enumerate() {
                    if i != 0 {
                        out.push(',');
                    }
                    encode(&json!(key), out)?;
                    out.push(':');
                    encode(&map[key], out)?;
                }
                out.push('}');
            }
            Value::Array(array) => {
                out.push('[');
                for (i, item) in array.iter().enumerate() {
                    if i != 0 {
                        out.push(',');
                    }
                    encode(item, out)?;
                }
                out.push(']');
            }
            Value::String(_) => {
                use std::fmt::Write as _;
                for character in serde_json::to_string(value)?.chars() {
                    if character.is_ascii() && character != '\u{7f}' {
                        out.push(character);
                    } else {
                        let mut utf16 = [0; 2];
                        for word in character.encode_utf16(&mut utf16) {
                            write!(out, "\\u{word:04x}").unwrap();
                        }
                    }
                }
            }
            Value::Number(number) if number.is_f64() => {
                return Err(Error::Invalid(
                    "Unsupported floating point signed release metadata",
                ));
            }
            _ => out.push_str(&value.to_string()),
        }
        Ok(())
    }
    let mut output = String::new();
    encode(value, &mut output)?;
    Ok(output)
}
fn download(url: &str, path: &Path, limit: u64, seconds: u64) -> Result<()> {
    nas_url(url)?;
    let status = Command::new("/usr/bin/curl")
        .arg("-q")
        .args([
            "--fail",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--max-time",
        ])
        .arg(seconds.to_string())
        .arg("--max-filesize")
        .arg(limit.to_string())
        .arg("--output")
        .arg(path)
        .arg("--")
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()?;
    if !status.success() {
        return Err(Error::Download);
    }
    if fs::metadata(path)?.len() > limit {
        return Err(Error::Invalid("Oversized download"));
    }
    Ok(())
}
fn fetch(remote: &RemoteAsset, path: &Path) -> Result<()> {
    let wanted = remote.identity();
    if disk::verify_asset(path, &wanted).is_ok() {
        return Ok(());
    }
    let directory = disk::parent(path)?;
    let temp = disk::TempDir::new(directory, "download")?;
    let file = temp.0.join("asset");
    download(&remote.url, &file, wanted.size, 45)?;
    disk::verify_asset(&file, &wanted)?;
    disk::chmod(&file, 0o644)?;
    File::open(&file)?.sync_all()?;
    fs::rename(&file, path)?;
    disk::sync_dir(directory)
}
pub(crate) fn failure(error: &Error, probing: bool) -> Value {
    if probing {
        if let Error::Probe { reason, exit } = error {
            let mut output = json!({"failure_reason":reason});
            if let Some(exit) = exit.filter(|&n| (-127..=255).contains(&n)) {
                let code = if (81..=87).contains(&exit) {
                    exit - 10
                } else {
                    exit
                };
                let step = match code {
                    71 => "import",
                    72 => "hud",
                    73 => "model",
                    74 => "engine",
                    75 => "inference",
                    76 => "output",
                    77 => "runtime",
                    _ => "unknown",
                };
                output["probe_step"] = json!(step);
                output["probe_exit"] = json!(exit);
            }
            return output;
        }
        return json!({"failure_reason":"probe_failed"});
    }
    let text = error.to_string().to_ascii_lowercase();
    let reason = if text.contains("signature") || text.contains("permission") {
        "authentication"
    } else if ["space", "storage", "read-only file system", "disk quota"]
        .iter()
        .any(|word| text.contains(word))
    {
        "storage"
    } else if ["tensorrt", "l4t", "runtime mismatch", "architecture"]
        .iter()
        .any(|word| text.contains(word))
    {
        "runtime"
    } else if ["checksum", "manifest", "bundle", "sha256", "integrity"]
        .iter()
        .any(|word| text.contains(word))
    {
        "bundle"
    } else if text.contains("services") {
        "services_busy"
    } else {
        "activation"
    };
    json!({"failure_reason":reason})
}
