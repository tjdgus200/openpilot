use serde_json::{json, Value};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
#[cfg(target_os = "linux")]
use std::os::linux::net::SocketAddrExt;
#[cfg(target_os = "linux")]
use std::os::unix::net::{SocketAddr, UnixDatagram};
use std::path::PathBuf;

pub struct HudMailbox {
    path: PathBuf,
    #[cfg(target_os = "linux")]
    navi: Option<(UnixDatagram, SocketAddr)>,
}

impl HudMailbox {
    pub fn new(path: PathBuf) -> Self {
        Self {
            path,
            #[cfg(target_os = "linux")]
            navi: None,
        }
    }

    #[cfg(target_os = "linux")]
    pub fn jetson_default() -> io::Result<Self> {
        let mut mailbox = Self::new(PathBuf::from("/dev/shm/carrot-jetlink-hud.packet"));
        let socket = UnixDatagram::unbound()?;
        socket.set_nonblocking(true)?;
        mailbox.navi = Some((
            socket,
            SocketAddr::from_abstract_name("carrot-jetlink-navi")?,
        ));
        Ok(mailbox)
    }

    pub fn supports_navigation(&self) -> bool {
        #[cfg(target_os = "linux")]
        return self.navi.is_some();
        #[cfg(not(target_os = "linux"))]
        false
    }

    pub fn write(&self, payload: &[u8]) -> io::Result<()> {
        if payload.is_empty() || payload.len() > 512 * 1024 {
            return Ok(());
        }
        static TEMP_ID: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let id = TEMP_ID.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let temp = self
            .path
            .with_extension(format!("tmp.{}.{id}", std::process::id()));
        {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&temp)?;
            let result = file
                .write_all(&monotonic()?.to_le_bytes())
                .and_then(|_| file.write_all(payload));
            if let Err(error) = result {
                drop(file);
                let _ = fs::remove_file(&temp);
                return Err(error);
            }
        }
        if let Err(error) = fs::rename(&temp, &self.path) {
            let _ = fs::remove_file(&temp);
            return Err(error);
        }
        Ok(())
    }

    pub(crate) fn forward_navigation(&self, payload: &[u8]) {
        #[cfg(target_os = "linux")]
        if payload.len() > 24 && payload.len() <= 24 + 32 * 1024 {
            if let Some((socket, address)) = &self.navi {
                let _ = socket.send_to_addr(payload, address);
            }
        }
        #[cfg(not(target_os = "linux"))]
        let _ = payload;
    }

    pub(crate) fn append_telemetry(&self, value: &mut Value) {
        value["carrot_hud_connected"] = json!(false);
        let mut payload = Vec::new();
        let path = self.path.with_file_name("carrot-jetlink-hud-status.json");
        if fs::File::open(path)
            .and_then(|file| file.take(16 * 1024 + 1).read_to_end(&mut payload))
            .is_err()
            || payload.len() > 16 * 1024
        {
            return;
        }
        let Ok(status) = serde_json::from_slice::<Value>(&payload) else {
            return;
        };
        let (Ok(now), Some(stamp)) = (monotonic(), status["updated"].as_f64()) else {
            return;
        };
        if (0.0..2.0).contains(&(now - stamp)) {
            value["carrot_hud_connected"] = json!(true);
            if let Some(request) = status["map_requested"].as_bool() {
                value["carrot_navi_map_requested"] = json!(request);
            }
        }
    }
}

#[cfg(target_os = "linux")]
fn monotonic() -> io::Result<f64> {
    use std::os::raw::{c_int, c_long};
    #[repr(C)]
    struct TimeSpec {
        sec: c_long,
        nsec: c_long,
    }
    extern "C" {
        fn clock_gettime(clock: c_int, result: *mut TimeSpec) -> c_int;
    }
    let mut stamp = TimeSpec { sec: 0, nsec: 0 };
    // CLOCK_MONOTONIC is the same boot-relative clock used by Python's reader.
    if unsafe { clock_gettime(1, &mut stamp) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(stamp.sec as f64 + stamp.nsec as f64 / 1e9)
}

#[cfg(not(target_os = "linux"))]
fn monotonic() -> io::Result<f64> {
    use std::sync::OnceLock;
    use std::time::Instant;
    static START: OnceLock<Instant> = OnceLock::new();
    Ok(START.get_or_init(Instant::now).elapsed().as_secs_f64())
}
