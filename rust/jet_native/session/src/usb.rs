//! Synchronous JetLink host on Linux using the system libusb 1.0.
//!
//! An interface is claimed only after the active configuration supplies bulk IN
//! and OUT endpoints. The device and claim are owned by this value.

use crate::{Backend, Framing, Session};
use std::ffi::{c_char, c_int, c_uint, c_void};
use std::io::{self, ErrorKind, Read, Write};
use std::ptr::{self, NonNull};

pub const JETLINK_VID: u16 = 0x1209;
pub const JETLINK_PID: u16 = 0x0001;
const TRANSFER_TIMEOUT_MS: c_uint = 2000;
const USB_ERROR_TIMEOUT: c_int = -7;

type Opaque = c_void;

#[repr(C)]
struct DeviceDescriptor {
    first_bytes: [u8; 8],
    vendor: u16,
    product: u16,
    tail_bytes: [u8; 6],
}

#[repr(C)]
struct EndpointDescriptor {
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
    first_bytes: [u8; 2],
    number: u8,
    alt: u8,
    endpoint_count: u8,
    tail_bytes: [u8; 4],
    endpoints: *const EndpointDescriptor,
    extra: *const u8,
    extra_length: c_int,
}

#[repr(C)]
struct Interface {
    altsettings: *const InterfaceDescriptor,
    alt_count: c_int,
}

#[repr(C)]
struct ConfigDescriptor {
    first_bytes: [u8; 4],
    interface_count: u8,
    tail_bytes: [u8; 4],
    interfaces: *const Interface,
    extra: *const u8,
    extra_length: c_int,
}

#[link(name = "dl")]
extern "C" {
    fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(library: *mut c_void, name: *const c_char) -> *mut c_void;
    fn dlclose(library: *mut c_void) -> c_int;
}

struct Library(NonNull<c_void>);

impl Library {
    fn open() -> io::Result<Self> {
        // RTLD_NOW | RTLD_LOCAL. The soname is provided by Jetson's libusb
        // runtime and does not require libusb development headers.
        let handle = unsafe { dlopen(c"libusb-1.0.so.0".as_ptr(), 2) };
        NonNull::new(handle)
            .map(Self)
            .ok_or_else(|| io::Error::new(ErrorKind::NotFound, "libusb-1.0.so.0 unavailable"))
    }
}

impl Drop for Library {
    fn drop(&mut self) {
        unsafe {
            dlclose(self.0.as_ptr());
        }
    }
}

struct Api {
    _library: Library,
    init: unsafe extern "C" fn(*mut *mut Opaque) -> c_int,
    exit: unsafe extern "C" fn(*mut Opaque),
    list: unsafe extern "C" fn(*mut Opaque, *mut *const *mut Opaque) -> isize,
    free_list: unsafe extern "C" fn(*const *mut Opaque, c_int),
    descriptor: unsafe extern "C" fn(*mut Opaque, *mut DeviceDescriptor) -> c_int,
    config: unsafe extern "C" fn(*mut Opaque, *mut *const ConfigDescriptor) -> c_int,
    free_config: unsafe extern "C" fn(*const ConfigDescriptor),
    open: unsafe extern "C" fn(*mut Opaque, *mut *mut Opaque) -> c_int,
    close: unsafe extern "C" fn(*mut Opaque),
    claim: unsafe extern "C" fn(*mut Opaque, c_int) -> c_int,
    release: unsafe extern "C" fn(*mut Opaque, c_int) -> c_int,
    bulk: unsafe extern "C" fn(*mut Opaque, u8, *mut u8, c_int, *mut c_int, c_uint) -> c_int,
}

impl Api {
    fn open() -> io::Result<Self> {
        let library = Library::open()?;
        // Each lookup is tied to the exact libusb ABI function signature in Api.
        // The library is retained for the full lifetime of all function pointers.
        macro_rules! symbol {
            ($name:literal) => {{
                let name = concat!($name, "\0");
                let address = unsafe { dlsym(library.0.as_ptr(), name.as_ptr().cast()) };
                if address.is_null() {
                    return Err(io::Error::new(
                        ErrorKind::NotFound,
                        concat!("missing ", $name),
                    ));
                }
                unsafe { std::mem::transmute::<*mut c_void, _>(address) }
            }};
        }
        Ok(Self {
            init: symbol!("libusb_init"),
            exit: symbol!("libusb_exit"),
            list: symbol!("libusb_get_device_list"),
            free_list: symbol!("libusb_free_device_list"),
            descriptor: symbol!("libusb_get_device_descriptor"),
            config: symbol!("libusb_get_active_config_descriptor"),
            free_config: symbol!("libusb_free_config_descriptor"),
            open: symbol!("libusb_open"),
            close: symbol!("libusb_close"),
            claim: symbol!("libusb_claim_interface"),
            release: symbol!("libusb_release_interface"),
            bulk: symbol!("libusb_bulk_transfer"),
            _library: library,
        })
    }
}

fn usb_status(code: c_int, operation: &str) -> io::Result<()> {
    if code == 0 {
        return Ok(());
    }
    let kind = match code {
        -3 => ErrorKind::PermissionDenied,
        -4 => ErrorKind::NotConnected,
        -5 => ErrorKind::NotFound,
        -6 => ErrorKind::ResourceBusy,
        USB_ERROR_TIMEOUT => ErrorKind::TimedOut,
        -10 => ErrorKind::Interrupted,
        _ => ErrorKind::Other,
    };
    Err(io::Error::new(
        kind,
        format!("{operation}: libusb status {code}"),
    ))
}

pub struct UsbHost {
    api: Api,
    context: *mut Opaque,
    handle: *mut Opaque,
    interface: c_int,
    claimed: bool,
    ep_in: u8,
    ep_out: u8,
}

impl UsbHost {
    pub fn open_default() -> io::Result<Self> {
        Self::open(JETLINK_VID, JETLINK_PID, 0)
    }

    pub fn open(vendor: u16, product: u16, interface: u8) -> io::Result<Self> {
        let mut host = Self {
            api: Api::open()?,
            context: ptr::null_mut(),
            handle: ptr::null_mut(),
            interface: interface.into(),
            claimed: false,
            ep_in: 0,
            ep_out: 0,
        };
        // All libusb handles are cleared on Drop, including partial open failures.
        unsafe {
            usb_status((host.api.init)(&mut host.context), "initialize USB context")?;
            let mut devices = ptr::null();
            let count = (host.api.list)(host.context, &mut devices);
            if count < 0 {
                usb_status(count as c_int, "enumerate USB devices")?;
            }
            let opened = host.open_listed(devices, count as usize, vendor, product, interface);
            (host.api.free_list)(devices, 1);
            opened?;
            usb_status(
                (host.api.claim)(host.handle, host.interface),
                "claim USB interface",
            )?;
            host.claimed = true;
        }
        Ok(host)
    }

    /// Run a connected USB session. Call open_default again after disconnect
    /// and pass the same Session to preserve the selected engine cache.
    pub fn serve(&mut self, session: &mut Session<impl Backend>) -> io::Result<()> {
        session.serve(self, Framing::UsbHost)
    }

    unsafe fn open_listed(
        &mut self,
        list: *const *mut Opaque,
        count: usize,
        vendor: u16,
        product: u16,
        interface: u8,
    ) -> io::Result<()> {
        let mut found = None;
        for index in 0..count {
            let device = *list.add(index);
            let mut descriptor = std::mem::MaybeUninit::<DeviceDescriptor>::uninit();
            if (self.api.descriptor)(device, descriptor.as_mut_ptr()) != 0 {
                continue;
            }
            let descriptor = descriptor.assume_init();
            if (descriptor.vendor, descriptor.product) == (vendor, product)
                && found.replace(device).is_some()
            {
                return Err(io::Error::new(
                    ErrorKind::InvalidInput,
                    "multiple matching JetLink USB devices",
                ));
            }
        }
        let device = found
            .ok_or_else(|| io::Error::new(ErrorKind::NotFound, "JetLink USB gadget absent"))?;
        let mut config = ptr::null();
        usb_status(
            (self.api.config)(device, &mut config),
            "read active USB configuration",
        )?;
        let endpoints = bulk_endpoints(&*config, interface);
        (self.api.free_config)(config);
        (self.ep_in, self.ep_out) = endpoints?;
        usb_status(
            (self.api.open)(device, &mut self.handle),
            "open JetLink USB gadget",
        )
    }

    fn transfer(&self, endpoint: u8, bytes: *mut u8, length: usize) -> io::Result<usize> {
        let length = c_int::try_from(length)
            .map_err(|_| io::Error::new(ErrorKind::InvalidInput, "USB transfer too large"))?;
        let mut transferred = 0;
        // libusb reports actual bytes even on timeout. Preserve partial
        // progress to avoid replaying a write or losing bytes on a read.
        let result = unsafe {
            (self.api.bulk)(
                self.handle,
                endpoint,
                bytes,
                length,
                &mut transferred,
                TRANSFER_TIMEOUT_MS,
            )
        };
        if result != USB_ERROR_TIMEOUT || transferred == 0 {
            usb_status(result, "USB bulk transfer")?;
        }
        if !(0..=length).contains(&transferred) {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "USB transfer returned invalid size",
            ));
        }
        Ok(transferred as usize)
    }
}

unsafe fn bulk_endpoints(config: &ConfigDescriptor, number: u8) -> io::Result<(u8, u8)> {
    // These arrays are owned by the successful libusb configuration allocation
    // and valid until free_config_descriptor. The gadget uses alternate zero.
    for i in 0..usize::from(config.interface_count) {
        let interface = &*config.interfaces.add(i);
        for alt in 0..interface.alt_count.max(0) as usize {
            let descriptor = &*interface.altsettings.add(alt);
            if descriptor.number != number || descriptor.alt != 0 {
                continue;
            }
            let (mut ep_in, mut ep_out) = (None, None);
            for index in 0..usize::from(descriptor.endpoint_count) {
                let ep = &*descriptor.endpoints.add(index);
                if ep.attributes & 3 == 2 {
                    if ep.address & 0x80 != 0 {
                        ep_in = Some(ep.address);
                    } else {
                        ep_out = Some(ep.address);
                    }
                }
            }
            if let Some(pair) = ep_in.zip(ep_out) {
                return Ok(pair);
            }
        }
    }
    Err(io::Error::new(
        ErrorKind::NotFound,
        "USB interface has no bulk endpoint pair",
    ))
}

impl Read for UsbHost {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        self.transfer(self.ep_in, bytes.as_mut_ptr(), bytes.len())
    }
}

impl Write for UsbHost {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.transfer(self.ep_out, bytes.as_ptr().cast_mut(), bytes.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Drop for UsbHost {
    fn drop(&mut self) {
        unsafe {
            if self.claimed {
                (self.api.release)(self.handle, self.interface);
            }
            if !self.handle.is_null() {
                (self.api.close)(self.handle);
            }
            if !self.context.is_null() {
                (self.api.exit)(self.context);
            }
        }
    }
}
