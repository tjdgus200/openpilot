mod disk;
mod gate;
mod manager;
mod manifest;
mod receiver;

pub use gate::{Gate, Reply, ACK, BEGIN, BEGIN_RESUME, CHECK, CHUNK, FINISH, SELECT, WIFI};
pub use manager::{Activation, Backend, Manager, DEFAULT_MANIFEST};
pub use manifest::{Asset, LocalSelection, Record, Runtime, UsbManifest};

use std::{fmt, io, path::PathBuf};

#[derive(Debug)]
pub enum Error {
    Io(io::Error),
    Json(serde_json::Error),
    Invalid(&'static str),
    Deferred,
    Probe {
        reason: &'static str,
        exit: Option<i32>,
    },
    Download,
}
impl From<io::Error> for Error {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}
impl From<serde_json::Error> for Error {
    fn from(error: serde_json::Error) -> Self {
        Self::Json(error)
    }
}
impl fmt::Display for Error {
    fn fmt(&self, writer: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => error.fmt(writer),
            Self::Json(error) => error.fmt(writer),
            Self::Invalid(error) => writer.write_str(error),
            Self::Deferred => writer.write_str("Fresh Park permission required"),
            Self::Probe { reason, .. } => writer.write_str(reason),
            Self::Download => writer.write_str("Download unavailable"),
        }
    }
}
impl std::error::Error for Error {}
pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Clone)]
pub struct Config {
    pub root: PathBuf,
    pub protected_marker: PathBuf,
    pub storage_status: PathBuf,
    pub boot_id: PathBuf,
    pub ready: PathBuf,
    pub status: PathBuf,
    pub lock: PathBuf,
}
impl Default for Config {
    fn default() -> Self {
        Self {
            root: "/opt/carrot-jetlink".into(),
            protected_marker: "/etc/carrot-jetlink-protected.json".into(),
            storage_status: "/run/carrot-storage.json".into(),
            boot_id: "/proc/sys/kernel/random/boot_id".into(),
            ready: "/run/carrot-jetlink-boot-ready.json".into(),
            status: "/run/carrot-jetlink-boot-update.json".into(),
            lock: "/run/carrot-jetlink-update.lock".into(),
        }
    }
}

#[cfg(test)]
mod tests;

#[cfg(target_os = "linux")]
pub mod linux;

#[cfg(any(target_os = "linux", test))]
mod park;
