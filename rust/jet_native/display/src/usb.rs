// SPDX-License-Identifier: GPL-3.0-or-later
//! TURZX 9.2 USB JPEG framing based on the pinned Carrot driver and
//! turing-smart-screen-python protocol (Copyright 2021 Matthieu Houdebine).
use crate::native::{load_api, Library};
use std::{
    ffi::{c_int, c_long, c_ulong, c_void, CString},
    fs::{File, OpenOptions},
    os::{fd::AsRawFd, unix::ffi::OsStrExt, unix::fs::OpenOptionsExt},
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

pub const PANEL_HEIGHT: i32 = 462;
const VID: u16 = 0x1cbe;
const PID: u16 = 0x0092;
const TIMEOUT_MS: u32 = 2000;
const MAX_JPEG: usize = 1024 * 1024;
const DES_KEY: [u8; 8] = *b"slv3tuzx";

load_api! {
    struct Crypto;
    sha256: "SHA256"(*const u8, usize, *mut u8) -> *mut u8;
    key: "DES_set_key_unchecked"(*const u8, *mut u32);
    encrypt: "DES_ncbc_encrypt"(*const u8, *mut u8, c_long, *const u32, *mut u8, c_int);
}

impl Crypto {
    fn open() -> Result<Self, String> {
        Self::load(
            Library::open(c"libcrypto.so.3").or_else(|_| Library::open(c"libcrypto.so.1.1"))?,
        )
    }

    fn packet(&self, command: u8, stamp: u32, field: &[u8]) -> Vec<u8> {
        let mut plain = [0u8; 504];
        plain[0] = command;
        plain[2..4].copy_from_slice(&[0x1a, 0x6d]);
        plain[4..8].copy_from_slice(&stamp.to_le_bytes());
        plain[8..8 + field.len()].copy_from_slice(field);
        let mut encrypted = vec![0u8; 512];
        let mut key_schedule = [0u32; 32];
        let mut iv = DES_KEY;
        unsafe {
            (self.key)(DES_KEY.as_ptr(), key_schedule.as_mut_ptr());
            (self.encrypt)(
                plain.as_ptr(),
                encrypted.as_mut_ptr(),
                plain.len() as c_long,
                key_schedule.as_ptr(),
                iv.as_mut_ptr(),
                1,
            );
        }
        encrypted[510..].copy_from_slice(&[0xa1, 0x1a]);
        encrypted
    }
}

load_api! {
    struct TurboJpeg;
    init: "tjInitCompress"() -> *mut c_void;
    destroy: "tjDestroy"(*mut c_void) -> c_int;
    free: "tjFree"(*mut u8);
    compress: "tjCompress2"(*mut c_void, *const u8, c_int, c_int, c_int, c_int,
                            *mut *mut u8, *mut c_ulong, c_int, c_int, c_int) -> c_int;
}

pub struct JpegEncoder {
    api: TurboJpeg,
    encoder: *mut c_void,
    buffer: *mut u8,
    capacity: c_ulong,
}

impl JpegEncoder {
    pub fn open(path: &Path) -> Result<Self, String> {
        if !path.is_absolute() || !path.is_file() {
            return Err("--turbojpeg requires an existing absolute library path".into());
        }
        use std::io::Read;
        let mut bytes = Vec::new();
        File::open(path)
            .map_err(|e| e.to_string())?
            .take(2 * 1024 * 1024 + 1)
            .read_to_end(&mut bytes)
            .map_err(|e| e.to_string())?;
        if bytes.len() > 2 * 1024 * 1024 {
            return Err("TurboJPEG library exceeds expected size".into());
        }
        let crypto = Crypto::open()?;
        let mut digest = [0u8; 32];
        if unsafe { (crypto.sha256)(bytes.as_ptr(), bytes.len(), digest.as_mut_ptr()) }.is_null() {
            return Err("TurboJPEG integrity check failed".into());
        }
        let hex = digest
            .iter()
            .map(|v| format!("{v:02x}"))
            .collect::<String>();
        if hex != "7aff9f95459048afcf24b4768552b4211cff65c0bf006b3be4a0dead5e75be58" {
            return Err(
                "TurboJPEG library does not match the established Jetson package hash".into(),
            );
        }
        let path = CString::new(path.as_os_str().as_bytes()).map_err(|e| e.to_string())?;
        let api = TurboJpeg::load(Library::open(&path)?)?;
        let encoder = unsafe { (api.init)() };
        if encoder.is_null() {
            return Err("TurboJPEG initialization failed".into());
        }
        Ok(Self {
            api,
            encoder,
            buffer: null_mut(),
            capacity: 0,
        })
    }

    pub fn encode(&mut self, rgba: &[u8], width: i32, height: i32) -> Result<&[u8], String> {
        if width != 1920 || height != PANEL_HEIGHT || rgba.len() != (width * height * 4) as usize {
            return Err("invalid TURZX framebuffer size".into());
        }
        let result = unsafe {
            (self.api.compress)(
                self.encoder,
                rgba.as_ptr(),
                width,
                0,
                height,
                7,
                &mut self.buffer,
                &mut self.capacity,
                2,
                92,
                0,
            )
        };
        if result != 0
            || self.buffer.is_null()
            || !(4..=MAX_JPEG as c_ulong).contains(&self.capacity)
        {
            return Err("TurboJPEG produced an invalid frame".into());
        }
        let bytes = unsafe { std::slice::from_raw_parts(self.buffer, self.capacity as usize) };
        if !bytes.starts_with(&[0xff, 0xd8]) || !bytes.ends_with(&[0xff, 0xd9]) {
            return Err("invalid JPEG markers".into());
        }
        Ok(bytes)
    }
}

impl Drop for JpegEncoder {
    fn drop(&mut self) {
        unsafe {
            if !self.buffer.is_null() {
                (self.api.free)(self.buffer);
            }
            (self.api.destroy)(self.encoder);
        }
    }
}

#[repr(C)]
struct Endpoint {
    length: u8,
    descriptor_type: u8,
    address: u8,
    attributes: u8,
    max_packet: u16,
    interval: u8,
    refresh: u8,
    synch_address: u8,
    extra: *const u8,
    extra_length: c_int,
}
#[repr(C)]
struct InterfaceDescriptor {
    length: u8,
    descriptor_type: u8,
    number: u8,
    alt: u8,
    count: u8,
    class: u8,
    subclass: u8,
    protocol: u8,
    interface: u8,
    endpoints: *const Endpoint,
    extra: *const u8,
    extra_length: c_int,
}
#[repr(C)]
struct Interface {
    alternatives: *const InterfaceDescriptor,
    count: c_int,
}
#[repr(C)]
struct Configuration {
    length: u8,
    descriptor_type: u8,
    total_length: u16,
    count: u8,
    value: u8,
    config: u8,
    attributes: u8,
    max_power: u8,
    interfaces: *const Interface,
    extra: *const u8,
    extra_length: c_int,
}

load_api! {
    struct Usb;
    init: "libusb_init"(*mut *mut c_void) -> c_int;
    exit: "libusb_exit"(*mut c_void);
    open: "libusb_open_device_with_vid_pid"(*mut c_void, u16, u16) -> *mut c_void;
    close: "libusb_close"(*mut c_void);
    device: "libusb_get_device"(*mut c_void) -> *mut c_void;
    config: "libusb_get_active_config_descriptor"(*mut c_void, *mut *const Configuration) -> c_int;
    free_config: "libusb_free_config_descriptor"(*const Configuration);
    claim: "libusb_claim_interface"(*mut c_void, c_int) -> c_int;
    release: "libusb_release_interface"(*mut c_void, c_int) -> c_int;
    transfer: "libusb_bulk_transfer"(*mut c_void, u8, *mut u8, c_int, *mut c_int, u32) -> c_int;
}

extern "C" {
    fn flock(fd: c_int, operation: c_int) -> c_int;
    fn getuid() -> u32;
    fn localtime_r(time: *const c_long, tm: *mut LocalTime) -> *mut LocalTime;
    fn mktime(tm: *mut LocalTime) -> c_long;
}

#[repr(C)]
struct LocalTime {
    second: c_int,
    minute: c_int,
    hour: c_int,
    day: c_int,
    month: c_int,
    year: c_int,
    weekday: c_int,
    yearday: c_int,
    dst: c_int,
    gmt_offset: c_long,
    zone: *const i8,
}

fn packet_timestamp() -> Result<u32, String> {
    let unix = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|e| e.to_string())?;
    let seconds = unix.as_secs() as c_long;
    // Read the same time-zone and local-midnight basis as the vendor Python driver.
    let mut local: LocalTime = unsafe { std::mem::zeroed() };
    if unsafe { localtime_r(&seconds, &mut local) }.is_null() {
        return Err("cannot resolve local clock".into());
    }
    (local.hour, local.minute, local.second, local.dst) = (0, 0, 0, -1);
    let midnight = unsafe { mktime(&mut local) };
    let delta = (seconds - midnight) * 1000 + c_long::from(unix.subsec_millis());
    u32::try_from(delta).map_err(|_| "invalid panel timestamp".into())
}

struct BusLock<'a>(&'a File);
impl<'a> BusLock<'a> {
    fn try_lock(file: &'a File) -> Result<Self, String> {
        if unsafe { flock(file.as_raw_fd(), 2 | 4) } != 0 {
            return Err(std::io::Error::last_os_error().to_string());
        }
        Ok(Self(file))
    }
}
impl Drop for BusLock<'_> {
    fn drop(&mut self) {
        unsafe {
            flock(self.0.as_raw_fd(), 8);
        }
    }
}

struct Owner {
    _lock: File,
    bus: File,
}

impl Owner {
    fn acquire() -> Result<Self, String> {
        let standard = PathBuf::from("/run/carrot-jetlink-display");
        let directory = if standard.is_dir() {
            standard
        } else {
            PathBuf::from(format!("/tmp/carrot-jetlink-display-{}", unsafe {
                getuid()
            }))
        };
        // A bench process must not request handover from any existing owner.
        // Require the existing owner directory to avoid creating a second lock.
        let lock = OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .open(directory.join("owner.lock"))
            .map_err(|e| format!("panel owner lock unavailable: {e}"))?;
        if unsafe { flock(lock.as_raw_fd(), 2 | 4) } != 0 {
            return Err("TURZX panel already has an owner".into());
        }
        let bus = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o666)
            .open("/tmp/carrot_usbgpu_bus.lock")
            .map_err(|e| format!("USB bus lock unavailable: {e}"))?;
        Ok(Self { _lock: lock, bus })
    }
}

pub struct Panel {
    crypto: Crypto,
    usb: Usb,
    owner: Owner,
    context: *mut c_void,
    device: *mut c_void,
    claimed: bool,
    input: u8,
    output: u8,
    brightness: Option<u8>,
    orientation: Option<u8>,
}

fn transfer(
    usb: &Usb,
    device: *mut c_void,
    endpoint: u8,
    bytes: &mut [u8],
    timeout: u32,
) -> Result<usize, i32> {
    let mut actual = 0;
    let status = unsafe {
        (usb.transfer)(
            device,
            endpoint,
            bytes.as_mut_ptr(),
            bytes.len() as c_int,
            &mut actual,
            timeout,
        )
    };
    if status != 0 {
        Err(status)
    } else if actual < 0 || actual as usize > bytes.len() {
        Err(-99)
    } else {
        Ok(actual as usize)
    }
}

impl Panel {
    pub fn open(fps: u8) -> Result<Self, String> {
        let mut panel = Self {
            crypto: Crypto::open()?,
            usb: Usb::load(Library::open(c"libusb-1.0.so.0")?)?,
            owner: Owner::acquire()?,
            context: null_mut(),
            device: null_mut(),
            claimed: false,
            input: 0,
            output: 0,
            brightness: None,
            orientation: None,
        };
        {
            let _bus = BusLock::try_lock(&panel.owner.bus)?;
            if unsafe { (panel.usb.init)(&mut panel.context) } != 0 {
                return Err("libusb initialization failed".into());
            }
            panel.device = unsafe { (panel.usb.open)(panel.context, VID, PID) };
            if panel.device.is_null() {
                return Err("TURZX 9.2 panel unavailable".into());
            }
            (panel.input, panel.output) = panel.endpoints()?;
            if unsafe { (panel.usb.claim)(panel.device, 0) } != 0 {
                return Err("TURZX interface is busy or inaccessible".into());
            }
            panel.claimed = true;
        }
        panel.command(10, &[], true)?;
        thread::sleep(Duration::from_millis(200));
        panel.command(15, &[fps], false)?;
        thread::sleep(Duration::from_millis(50));
        // Hold the backlight off until the caller has submitted its first frame.
        panel.brightness(0)?;
        Ok(panel)
    }

    fn endpoints(&self) -> Result<(u8, u8), String> {
        let device = unsafe { (self.usb.device)(self.device) };
        let mut config = null();
        if unsafe { (self.usb.config)(device, &mut config) } != 0 || config.is_null() {
            return Err("TURZX active USB configuration unavailable".into());
        }
        let endpoints = (|| {
            let c = unsafe { &*config };
            if c.count == 0 || c.interfaces.is_null() {
                return None;
            }
            let interfaces =
                unsafe { std::slice::from_raw_parts(c.interfaces, usize::from(c.count)) };
            let intf = interfaces.iter().find_map(|interface| {
                if interface.count <= 0 || interface.alternatives.is_null() {
                    return None;
                }
                unsafe {
                    std::slice::from_raw_parts(interface.alternatives, interface.count as usize)
                }
                .iter()
                .find(|desc| desc.number == 0 && desc.alt == 0)
            })?;
            if intf.count == 0 || intf.endpoints.is_null() {
                return None;
            }
            let endpoints =
                unsafe { std::slice::from_raw_parts(intf.endpoints, usize::from(intf.count)) };
            let bulk = |input| {
                endpoints
                    .iter()
                    .find(|ep| ep.attributes & 3 == 2 && (ep.address & 0x80 != 0) == input)
                    .map(|ep| ep.address)
            };
            Some((bulk(true)?, bulk(false)?))
        })();
        unsafe {
            (self.usb.free_config)(config);
        }
        endpoints.ok_or_else(|| "TURZX active bulk endpoints unavailable".into())
    }

    fn write(&self, mut bytes: Vec<u8>, acknowledged: bool) -> Result<(), String> {
        // Existing renderer serializes each bulk operation with the shared bus
        // lock. With the nonblocking bench lock, contention never delays inference.
        for _ in 0..3 {
            let _bus = BusLock::try_lock(&self.owner.bus)?;
            let mut stale = [0; 512];
            match transfer(&self.usb, self.device, self.input, &mut stale, 2) {
                Err(-7) => break,
                Ok(_) => (),
                Err(status) => return Err(format!("TURZX input drain failed ({status})")),
            }
        }
        {
            let _bus = BusLock::try_lock(&self.owner.bus)?;
            let count = transfer(&self.usb, self.device, self.output, &mut bytes, TIMEOUT_MS)
                .map_err(|err| format!("TURZX bulk write failed ({err})"))?;
            if count != bytes.len() {
                return Err("TURZX USB bulk write was short".into());
            }
        }
        if acknowledged {
            let mut response = [0; 512];
            let _bus = BusLock::try_lock(&self.owner.bus)?;
            let count = transfer(
                &self.usb,
                self.device,
                self.input,
                &mut response,
                TIMEOUT_MS,
            )
            .map_err(|err| format!("TURZX acknowledgement failed ({err})"))?;
            if count == 0 {
                return Err("TURZX returned an empty acknowledgement".into());
            }
        }
        Ok(())
    }

    fn command(&self, cmd: u8, fields: &[u8], acknowledged: bool) -> Result<(), String> {
        self.write(
            self.crypto.packet(cmd, packet_timestamp()?, fields),
            acknowledged,
        )
    }

    pub fn settings(&mut self, brightness: u8, orientation: u8) -> Result<(), String> {
        if self.orientation != Some(orientation) {
            self.command(10, &[], false)?;
            thread::sleep(Duration::from_millis(20));
            self.command(13, &[orientation], false)?;
            self.orientation = Some(orientation);
        }
        self.brightness(brightness)
    }

    fn brightness(&mut self, percent: u8) -> Result<(), String> {
        let value = (u16::from(percent.min(100)) * 102 / 100) as u8;
        if self.brightness != Some(value) {
            self.command(14, &[value], false)?;
            self.brightness = Some(value);
        }
        Ok(())
    }

    pub fn frame(&self, jpeg: &[u8]) -> Result<(), String> {
        self.write(
            jpeg_payload(&self.crypto, packet_timestamp()?, jpeg)?,
            false,
        )
    }
}

impl Drop for Panel {
    fn drop(&mut self) {
        if self.claimed {
            let _ = self.brightness(0);
            unsafe {
                (self.usb.release)(self.device, 0);
            }
        }
        if !self.device.is_null() {
            unsafe {
                (self.usb.close)(self.device);
            }
        }
        if !self.context.is_null() {
            unsafe {
                (self.usb.exit)(self.context);
            }
        }
    }
}

fn jpeg_payload(crypto: &Crypto, stamp: u32, jpeg: &[u8]) -> Result<Vec<u8>, String> {
    if !(4..=MAX_JPEG).contains(&jpeg.len())
        || !jpeg.starts_with(&[0xff, 0xd8])
        || !jpeg.ends_with(&[0xff, 0xd9])
    {
        return Err("TURZX JPEG frame outside wire bounds".into());
    }
    let mut payload = crypto.packet(101, stamp, &(jpeg.len() as u32).to_be_bytes());
    payload.extend_from_slice(jpeg);
    Ok(payload)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn des_envelopes_match_existing_python_driver() {
        let crypto = Crypto::open().expect("OpenSSL DES runtime");
        for (command, fields, expected) in [
            (
                10,
                b"".as_slice(),
                include_bytes!("../tests/fixtures/turing-10.bin"),
            ),
            (
                13,
                b"\x02".as_slice(),
                include_bytes!("../tests/fixtures/turing-13.bin"),
            ),
            (
                14,
                b"\x51".as_slice(),
                include_bytes!("../tests/fixtures/turing-14.bin"),
            ),
            (
                15,
                b"\x0a".as_slice(),
                include_bytes!("../tests/fixtures/turing-15.bin"),
            ),
            (
                101,
                b"\x00\x00\x00\x04".as_slice(),
                include_bytes!("../tests/fixtures/turing-101.bin"),
            ),
        ] {
            assert_eq!(&crypto.packet(command, 1250, fields), expected);
        }
        let jpeg = [0xff, 0xd8, 0xff, 0xd9];
        let payload = jpeg_payload(&crypto, 1250, &jpeg).unwrap();
        assert_eq!(
            &payload[..512],
            include_bytes!("../tests/fixtures/turing-101.bin")
        );
        assert_eq!(&payload[512..], &jpeg);
        assert!(jpeg_payload(&crypto, 1250, b"not a jpeg").is_err());
        assert!(jpeg_payload(&crypto, 1250, &vec![0; MAX_JPEG + 1]).is_err());
    }
}
