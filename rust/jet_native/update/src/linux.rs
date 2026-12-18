//! Fixed Linux service and hardware boundaries for the Jetson updater.
use crate::{
    disk, manager, manifest, receiver, Backend, Config, Error, Gate, Manager, Result, Runtime,
    UsbManifest,
};
use jet_session::{usb::UsbHost, Framing, Packet, Wire};
use serde_json::{json, Value};
use std::{
    ffi::OsStr,
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt},
        process::{CommandExt, ExitStatusExt},
    },
    path::Path,
    process::{Command, ExitStatus, Stdio},
    sync::Arc,
    thread,
    time::{Duration, Instant},
};

const INFERENCE: &str = "carrot-jetlink.service";
const HUD: &str = "carrot-jetlink-hud.service";
const UPDATER: &str = "/opt/carrot-jetlink/updater/bin/jet-update";
const PARK_REQUEST: &str = "/run/carrot-jetlink-display/park-update.json";
const PARK_RECOVERY: &str = "/run/carrot-jetlink-park-update.json";
const POWER_STATUS: &str = "/run/carrot-jetlink-power.json";

pub struct LinuxBackend {
    config: Config,
}
impl LinuxBackend {
    pub fn new(config: Config) -> Result<Self> {
        if std::env::consts::ARCH != "aarch64"
            || !Path::new("/etc/nv_tegra_release").is_file()
            || unsafe { libc::geteuid() } != 0
        {
            return Err(Error::Invalid(
                "Native updater requires a root Jetson aarch64 service",
            ));
        }
        Ok(Self { config })
    }
    fn ensure_native_units(&self) -> Result<()> {
        for (unit, binary) in [(INFERENCE, "jet-host"), (HUD, "jet-display")] {
            let wanted = self.config.root.join("current/bin").join(binary);
            let output = service_show(unit, "ExecStart")?;
            let path = output
                .split_once("path=")
                .and_then(|(_, rest)| rest.split_once(" ;"))
                .map(|(path, _)| path);
            if path.map(Path::new) != Some(wanted.as_path()) || output.matches("path=").count() != 1
            {
                return Err(Error::Invalid(
                    "Native inference/HUD services are not installed",
                ));
            }
            for property in ["ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost"] {
                if !service_show(unit, property)?.trim().is_empty() {
                    return Err(Error::Invalid("Unreviewed inference/HUD service hooks"));
                }
            }
        }
        Ok(())
    }
    fn ensure_native_release(&self, path: &Path) -> Result<()> {
        disk::owned(path, true)?;
        let source = path.join("SOURCE_COMMIT");
        disk::owned(&source, false)?;
        if !manifest::lower_hex(disk::read_text(&source, 256)?.trim(), 40) {
            return Err(Error::Invalid("Invalid native release source identity"));
        }
        disk::owned(&path.join("bin"), true)?;
        for name in ["jet-host", "jet-display"] {
            ensure_aarch64_elf(&path.join("bin").join(name))?;
        }
        Ok(())
    }
}
impl Backend for LinuxBackend {
    fn check_runtime(&self, requested: &Runtime) -> Result<()> {
        requested.validate()?;
        let output = run(
            Command::new("/usr/bin/dpkg-query").args([
                "-W",
                "-f=${Version}\n",
                "nvidia-l4t-core",
                "libnvinfer10",
            ]),
            5,
            &|| true,
            None,
            true,
        )?;
        let text = String::from_utf8_lossy(&output.stdout);
        let mut versions = text.lines();
        if !output.status.success()
            || !versions
                .next()
                .is_some_and(|line| line.starts_with("36.4.7-"))
            || !versions.next().is_some_and(|line| {
                line.starts_with("10.3.0.") || line.starts_with("10.3.0-") || line == "10.3.0"
            })
            || versions.next().is_some()
        {
            return Err(Error::Invalid("Installed L4T/TensorRT runtime mismatch"));
        }
        Ok(())
    }
    fn stop_services(&self) -> Result<()> {
        self.ensure_native_units()?;
        systemctl("stop", &[INFERENCE, HUD], 45)
    }
    fn services_stopped(&self) -> Result<()> {
        self.ensure_native_units()?;
        for unit in [INFERENCE, HUD] {
            let state = service_show(unit, "ActiveState")?;
            if !matches!(state.trim(), "inactive" | "failed") {
                return Err(Error::Invalid(
                    "Activation requires stopped inference and HUD services",
                ));
            }
        }
        Ok(())
    }
    fn start_services(&self) -> Result<()> {
        self.ensure_native_units()?;
        self.ensure_native_release(&self.config.root.join("current").canonicalize()?)?;
        power_once(&self.config)?;
        systemctl("start", &[INFERENCE, HUD], 45)
    }
    fn probe(
        &self,
        release: &Path,
        cache: &Path,
        allowed: &(dyn Fn() -> bool + Sync),
    ) -> Result<()> {
        self.ensure_native_release(release)?;
        // This installed helper never executes files from the candidate as root.
        power_once(&self.config)?;
        if !allowed() {
            return Err(Error::Deferred);
        }
        let owner = unsafe { libc::getpwnam(c"jetlink".as_ptr()) };
        if owner.is_null() {
            return Err(Error::Invalid(
                "Missing unprivileged jetlink service account",
            ));
        }
        let uid = unsafe { (*owner).pw_uid };
        if uid == 0 {
            return Err(Error::Invalid("Invalid jetlink service account identity"));
        }
        let result = run(
            Command::new("/usr/sbin/runuser")
                .args(["-u", "jetlink", "--"])
                .arg(release.join("bin/jet-host"))
                .arg("probe")
                .arg(release)
                .arg(cache)
                .current_dir(release),
            960,
            allowed,
            None,
            false,
        );
        let result = match result {
            Err(Error::Io(error)) if error.kind() == io::ErrorKind::TimedOut => {
                return Err(Error::Probe {
                    reason: "probe_timeout",
                    exit: None,
                });
            }
            result => result?,
        };
        if result.status.success() {
            return Ok(());
        }
        let code = result
            .status
            .code()
            .or_else(|| result.status.signal().map(|sig| -sig));
        let reason = match code {
            Some(81..=87) => "probe_timeout",
            Some(..=-1 | 137 | 143) => "probe_killed",
            _ => "probe_failed",
        };
        Err(Error::Probe { reason, exit: code })
    }
}

fn ensure_aarch64_elf(path: &Path) -> Result<()> {
    disk::owned(path, false)?;
    let mut file = File::open(path)?;
    let mode = file.metadata()?.mode();
    let mut header = [0; 20];
    if mode & 0o111 == 0
        || mode & 0o6000 != 0
        || file.read_exact(&mut header).is_err()
        || &header[..7] != b"\x7fELF\x02\x01\x01"
        || !(2..=3).contains(&u16::from_le_bytes([header[16], header[17]]))
        || u16::from_le_bytes([header[18], header[19]]) != 183
    {
        return Err(Error::Invalid(
            "Release is missing an executable native AArch64 host or HUD",
        ));
    }
    Ok(())
}
fn service_show(unit: &str, field: &str) -> Result<String> {
    let output = run(
        Command::new("/usr/bin/systemctl").args(["show", "--value", "--property", field, unit]),
        5,
        &|| true,
        None,
        true,
    )?;
    if !output.status.success() {
        return Err(Error::Invalid("Native service configuration unavailable"));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}
fn systemctl(action: &str, units: &[&str], timeout: u64) -> Result<()> {
    let output = run(
        Command::new("/usr/bin/systemctl").arg(action).args(units),
        timeout,
        &|| true,
        None,
        false,
    )?;
    if !output.status.success() {
        return Err(Error::Invalid(
            "Native services failed to reach desired state",
        ));
    }
    Ok(())
}

struct Output {
    status: ExitStatus,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}
fn run(
    command: &mut Command,
    seconds: u64,
    allowed: &(dyn Fn() -> bool + Sync),
    input: Option<&[u8]>,
    capture: bool,
) -> Result<Output> {
    command.process_group(0);
    command.stdin(if input.is_some() {
        Stdio::piped()
    } else {
        Stdio::null()
    });
    command.stdout(if capture {
        Stdio::piped()
    } else {
        Stdio::null()
    });
    command.stderr(if capture {
        Stdio::piped()
    } else {
        Stdio::null()
    });
    let mut child = command.spawn()?;
    let deadline = Instant::now() + Duration::from_secs(seconds);
    let result = (|| {
        if let Some(input) = input {
            child
                .stdin
                .take()
                .ok_or(Error::Invalid("Missing command input"))?
                .write_all(input)?;
        }
        loop {
            if !allowed() {
                return Err(Error::Deferred);
            }
            if Instant::now() >= deadline {
                return Err(io::Error::from(io::ErrorKind::TimedOut).into());
            }
            if let Some(status) = child.try_wait()? {
                return Ok(status);
            }
            thread::sleep(Duration::from_millis(50));
        }
    })();
    let status = match result {
        Ok(status) => status,
        Err(error) => {
            unsafe {
                libc::kill(-(child.id() as i32), libc::SIGKILL);
            }
            let _ = child.wait();
            return Err(error);
        }
    };
    // Fixed system utilities write only short responses. Large output is treated as a timeout
    // before collection, and a leftover descendant cannot hold the pipes open indefinitely.
    let stdout = child
        .stdout
        .take()
        .map_or_else(|| Ok(Vec::new()), take_pipe)?;
    let stderr = child
        .stderr
        .take()
        .map_or_else(|| Ok(Vec::new()), take_pipe)?;
    Ok(Output {
        status,
        stdout,
        stderr,
    })
}
fn take_pipe(mut pipe: impl Read + std::os::fd::AsRawFd) -> Result<Vec<u8>> {
    if unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) } == -1 {
        return Err(io::Error::last_os_error().into());
    }
    let mut buffer = Vec::new();
    if let Err(error) = pipe.by_ref().take(65537).read_to_end(&mut buffer) {
        if error.kind() != io::ErrorKind::WouldBlock {
            return Err(error.into());
        }
    }
    if buffer.len() > 65536 {
        return Err(Error::Invalid("Oversized native command output"));
    }
    Ok(buffer)
}
pub fn enter_boot(manager: Manager, backend: Arc<LinuxBackend>, parked: bool) -> Result<()> {
    if !manager.boot_enabled()? {
        return Err(Error::Invalid("Boot gate is disabled this boot"));
    }
    backend.ensure_native_units()?;
    // Reject incompatible installed runtimes before releasing USB readiness, even on stable boot.
    if !manager.recovery_needed()? {
        backend.ensure_native_release(&manager.config.root.join("current").canonicalize()?)?;
    }
    if parked && !enter_park(&manager, &backend)? {
        return Ok(());
    }
    let model = if parked {
        Some(current_model(&manager.config)?)
    } else {
        None
    };
    let mut gate = Gate::new(manager, backend, parked)?;
    if let Some((sha256, size)) = model {
        gate.limit_parked_model(sha256, size);
    }
    let mut packet = Packet::default();
    while !gate.done() {
        gate.tick()?;
        if gate.done() {
            break;
        }
        let mut usb = match UsbHost::open_default() {
            Ok(usb) => usb,
            Err(_) => {
                thread::sleep(Duration::from_secs(1));
                continue;
            }
        };
        let mut wire = Wire::new(Framing::UsbHost);
        while !gate.done() {
            match wire.read(
                &mut ReadCycle {
                    usb: &mut usb,
                    received: false,
                },
                &mut packet,
            ) {
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                    gate.tick()?;
                    continue;
                }
                Ok(true) => {}
                _ => break,
            }
            match gate.handle(packet.kind, packet.seq, &packet.payload) {
                Ok(Some(reply)) => {
                    if wire
                        .write(
                            &mut usb,
                            &Packet::new(reply.kind, reply.seq, 0, reply.payload),
                        )
                        .is_err()
                    {
                        break;
                    }
                }
                Ok(None) => {}
                Err(_) => break,
            }
            gate.tick()?;
        }
        drop(usb);
        if !gate.done() {
            gate.disconnect()?;
            thread::sleep(Duration::from_secs(1));
        }
    }
    gate.start_services()?;
    if parked {
        disk::remove_file(Path::new(PARK_RECOVERY))?;
        disk::remove_file(Path::new(PARK_REQUEST))?;
    }
    Ok(())
}
struct ReadCycle<'a> {
    usb: &'a mut UsbHost,
    received: bool,
}
impl Read for ReadCycle<'_> {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        match self.usb.read(bytes) {
            Ok(count) => {
                self.received |= count != 0;
                Ok(count)
            }
            Err(error) if !self.received && error.kind() == io::ErrorKind::TimedOut => {
                Err(io::ErrorKind::WouldBlock.into())
            }
            Err(error) => Err(error),
        }
    }
}

fn private_request(path: &Path, uid: u32) -> Result<Value> {
    let source = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = source.metadata()?;
    if !meta.is_file() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
        return Err(Error::Invalid("Invalid private Park update request"));
    }
    let mut bytes = Vec::new();
    source
        .take((manifest::JSON_LIMIT + 1) as u64)
        .read_to_end(&mut bytes)?;
    manifest::parse_bounded(&bytes)
}
fn current_model(config: &Config) -> Result<(String, u64)> {
    let current = config.root.join("current");
    let path = current.join("openpilot/selfdrive/modeld/jetlink/jetson_model.json");
    let path = if path.is_file() {
        path
    } else {
        path.with_file_name("cinque_v2.json")
    };
    disk::owned(&path, false)?;
    let model: Value = disk::read_json(&path)?;
    let sha = model["sha256"]
        .as_str()
        .filter(|sha| manifest::lower_hex(sha, 64))
        .ok_or(Error::Invalid("Invalid current model checksum"))?;
    let size = model
        .get("nbytes")
        .or_else(|| model.get("size"))
        .and_then(Value::as_u64)
        .filter(|&size| (1..=manifest::LIMIT).contains(&size))
        .ok_or(Error::Invalid("Invalid current model size"))?;
    Ok((sha.to_owned(), size))
}
fn valid_internal(proof: &Value) -> bool {
    proof["internal"] == true
        && proof["token"]
            .as_str()
            .is_some_and(|v| manifest::lower_hex(v, 32))
        && proof["boot"].as_str().is_some_and(manager::valid_boot_id)
        && proof["release"]
            .as_str()
            .is_some_and(|v| manifest::lower_hex(v, 40))
}
fn runtime_parked(uid: u32) -> bool {
    fn read(uid: u32) -> Result<bool> {
        let path = "/dev/shm/carrot-jetlink-hud.packet";
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let meta = file.metadata()?;
        if !meta.is_file() || meta.uid() != uid || meta.mode() & 0o022 != 0 {
            return Ok(false);
        }
        let mut packet = Vec::new();
        file.take(512 * 1024 + 9).read_to_end(&mut packet)?;
        Ok(crate::park::parked(&packet, disk::monotonic()))
    }
    read(uid).unwrap_or(false)
}
fn enter_park(manager: &Manager, backend: &LinuxBackend) -> Result<bool> {
    manager.check_storage()?;
    if !receiver::usb_enabled(&manager.config.root) {
        return Err(Error::Invalid("Park update owner policy is unavailable"));
    }
    let boot = manager.boot_id()?;
    let recovery = Path::new(PARK_RECOVERY);
    let existing =
        disk::exists(recovery)? && private_request(recovery, 0)? == json!({"boot_id":boot});
    if !existing {
        let owner = unsafe { libc::getpwnam(c"jetlink".as_ptr()) };
        if owner.is_null() {
            return Err(Error::Invalid(
                "Missing unprivileged jetlink service account",
            ));
        }
        let uid = unsafe { (*owner).pw_uid };
        if uid == 0 {
            return Err(Error::Invalid("Invalid jetlink service account identity"));
        }
        let path = Path::new(PARK_REQUEST);
        if !disk::exists(path)? {
            return Ok(false);
        }
        let request = private_request(path, uid)?;
        let Some(received) = request["received"].as_f64() else {
            return Ok(false);
        };
        if request["boot_id"] != boot || !(0.0..3.0).contains(&(disk::monotonic() - received)) {
            return Ok(false);
        }
        let manifest: UsbManifest = serde_json::from_value(request["manifest"].clone())?;
        receiver::trusted(&manager.config.root, &manifest)?;
        let (sha256, size) = current_model(&manager.config)?;
        if sha256 != manifest.model.sha256
            || size != manifest.model.size
            || manager.current_commit()? == manifest.source_commit
        {
            return Err(Error::Invalid(
                "Park update requires a new boot-selected-model-compatible release",
            ));
        }
        if !(0.0..3.0).contains(&(disk::monotonic() - received)) {
            return Ok(false);
        }
        let admitted = if request.get("internal").is_some() {
            valid_internal(&request["internal"])
        } else {
            runtime_parked(uid)
        };
        if !admitted {
            return Ok(false);
        }
        disk::atomic_json(recovery, &json!({"boot_id":boot}), 0o600)?;
    }
    systemctl("stop", &[INFERENCE, HUD], 45)?;
    backend.services_stopped()?;
    disk::remove_file(&manager.config.ready)?;
    Ok(true)
}
pub fn installed_binary() -> &'static OsStr {
    OsStr::new(UPDATER)
}

pub fn power_once(config: &Config) -> Result<()> {
    let status = Path::new(POWER_STATUS);
    let _lock = disk::lock(&status.with_extension("lock"))?;
    let boot_id = disk::read_text(&config.boot_id, 256)?.trim().to_owned();
    if disk::exists(status)? {
        disk::owned(status, false)?;
        let previous: Value = disk::read_json(status)?;
        if previous["boot_id"] == boot_id {
            return if previous["state"] == "ready" {
                Ok(())
            } else {
                Err(Error::Invalid(
                    "Installed Jetson startup power validation failed",
                ))
            };
        }
    }
    let result = power_apply();
    let report = json!({"version":1,"updated":disk::monotonic(),"boot_id":boot_id,
        "state":result.as_ref().map_or_else(|state| *state, |_| "ready")});
    disk::atomic_json(status, &report, 0o644)?;
    result.map_err(|_| Error::Invalid("Installed Jetson startup power validation failed"))
}
fn power_apply() -> std::result::Result<(), &'static str> {
    let board =
        disk::read_text(Path::new("/proc/device-tree/model"), 256).map_err(|_| "setup_failed")?;
    let compatibility = disk::read_text(Path::new("/proc/device-tree/compatible"), 512)
        .map_err(|_| "setup_failed")?;
    if !board.contains("Orin Nano") || !compatibility.contains("tegra234") {
        return Err("unsupported_board");
    }
    let config =
        disk::read_text(Path::new("/etc/nvpmodel.conf"), 65536).map_err(|_| "setup_failed")?;
    let profiles = power_profiles(&config)?;
    let mut super_modes = profiles.iter().filter(|(_, name)| name == "MAXN_SUPER");
    let target = super_modes.next().ok_or("super_profile_missing")?;
    if super_modes.next().is_some() {
        return Err("super_profile_missing");
    }
    if selected_power()? != *target {
        let output = run(
            Command::new("/usr/sbin/nvpmodel")
                .arg("-m")
                .arg(target.0.to_string()),
            8,
            &|| true,
            Some(b"NO\n"),
            true,
        )
        .map_err(|_| "mode_apply_failed")?;
        let combined = format!(
            "{}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        )
        .to_ascii_lowercase();
        if combined.contains("reboot required") || combined.contains("reboot is required") {
            return Err("reboot_required");
        }
        if !output.status.success() || combined.contains("nvpm error") {
            return Err("mode_apply_failed");
        }
    }
    if selected_power()? != *target {
        return Err("mode_verify_failed");
    }
    let clocks = run(
        &mut Command::new("/usr/bin/jetson_clocks"),
        8,
        &|| true,
        Some(b"NO\n"),
        false,
    )
    .map_err(|_| "clock_apply_failed")?;
    if !clocks.status.success() {
        return Err("clock_apply_failed");
    }
    let mut gpu_found = false;
    let devices = fs::read_dir("/sys/class/devfreq").map_err(|_| "setup_failed")?;
    for entry in devices {
        let entry = entry.map_err(|_| "setup_failed")?;
        if !["gpu", "ga10b", "gv11b"]
            .iter()
            .any(|name| entry.file_name().to_string_lossy().contains(name))
        {
            continue;
        }
        gpu_found = true;
        let read = |file| {
            disk::read_text(&entry.path().join(file), 64)
                .ok()
                .and_then(|v| v.trim().parse::<u64>().ok())
        };
        if read("cur_freq").is_none() || read("max_freq").is_none_or(|hz| hz < 1_000_000_000) {
            return Err("firmware_clock_limit");
        }
    }
    if !gpu_found {
        return Err("firmware_clock_limit");
    }
    Ok(())
}
fn selected_power() -> std::result::Result<(u32, String), &'static str> {
    let output = run(
        Command::new("/usr/sbin/nvpmodel").arg("-q"),
        8,
        &|| true,
        Some(b"NO\n"),
        true,
    )
    .map_err(|_| "mode_verify_failed")?;
    if !output.status.success() {
        return Err("mode_verify_failed");
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let (_, raw) = text
        .rsplit_once("NV Power Mode:")
        .ok_or("mode_verify_failed")?;
    let mut lines = raw.trim().lines();
    let name = lines.next().ok_or("mode_verify_failed")?.trim().into();
    let id = lines
        .next()
        .and_then(|v| v.trim().parse().ok())
        .ok_or("mode_verify_failed")?;
    if lines.next().is_some() {
        return Err("mode_verify_failed");
    }
    Ok((id, name))
}
fn power_profiles(text: &str) -> std::result::Result<Vec<(u32, String)>, &'static str> {
    let uncommented = text
        .lines()
        .map(|line| line.split('#').next().unwrap())
        .collect::<Vec<_>>()
        .join("\n");
    let mut profiles = Vec::new();
    for section in uncommented.split('<').skip(1) {
        let Some((header, _)) = section.split_once('>') else {
            return Err("setup_failed");
        };
        let Some(fields) = header
            .trim_start()
            .strip_prefix("POWER_MODEL")
            .filter(|s| s.starts_with(char::is_whitespace))
        else {
            continue;
        };
        let normalized = fields.replace('=', " = ");
        let tokens: Vec<_> = normalized.split_whitespace().collect();
        let field = |name| {
            tokens
                .windows(3)
                .find_map(|w| (w[0] == name && w[1] == "=").then_some(w[2]))
        };
        let id = field("ID")
            .and_then(|id| id.parse().ok())
            .ok_or("setup_failed")?;
        let name = field("NAME")
            .filter(|name| {
                (1..=64).contains(&name.len())
                    && name
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
            })
            .ok_or("setup_failed")?;
        if profiles.len() >= 32 || profiles.iter().any(|(old, _)| *old == id) {
            return Err("setup_failed");
        }
        profiles.push((id, name.to_owned()));
    }
    Ok(profiles)
}
