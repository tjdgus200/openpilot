use crate::{
    disk,
    manifest::{Asset, LocalSelection, Record, UsbManifest},
    Error, Result,
};
use serde_json::{json, Value};
use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
};

pub(crate) const NAMES: [&str; 2] = ["host.tar.gz", "model.onnx"];
const CHUNK_LIMIT: usize = 256 * 1024;
const CHUNK_HEADER: usize = 9;

pub(crate) fn usb_enabled(root: &Path) -> bool {
    fn check(root: &Path) -> Result<bool> {
        let updater = root.join("updater");
        let policy = updater.join("usb-sha256-policy.json");
        disk::owned(root, true)?;
        disk::owned(&updater, true)?;
        disk::owned(&policy, false)?;
        let value: Value = serde_json::from_slice(&disk::read_bytes(&policy, 256)?)?;
        Ok(value == json!({"format":1,"integrity":"sha256","transport":"usb"}))
    }
    check(root).unwrap_or(false)
}
pub(crate) fn trusted(root: &Path, manifest: &UsbManifest) -> Result<()> {
    manifest.validate()?;
    if !usb_enabled(root) {
        return Err(Error::Invalid(
            "SHA-256 USB delivery requires local owner permission",
        ));
    }
    Ok(())
}
pub(crate) fn resolve(root: &Path, selection: &LocalSelection) -> Result<(PathBuf, Record)> {
    selection.validate()?;
    let catalog = root.join("local-releases");
    let directory = catalog.join(&selection.profile);
    for path in [root, &catalog, &directory] {
        disk::owned(path, true)?;
    }
    let file = directory.join("record.json");
    disk::owned(&file, false)?;
    let record: Record = disk::read_json(&file)?;
    record.validate()?;
    if record.selection != *selection {
        return Err(Error::Invalid("Local release has another model identity"));
    }
    Ok((directory, record))
}
pub(crate) fn verify_assets(directory: &Path, record: &Record) -> Result<()> {
    for (name, asset) in NAMES
        .into_iter()
        .zip([&record.bundle, &record.selection.model])
    {
        let path = directory.join(name);
        disk::owned(&path, false)?;
        disk::verify_asset(&path, asset)?;
    }
    Ok(())
}
pub(crate) fn registered(root: &Path, manifest: &UsbManifest, verify_files: bool) -> Result<bool> {
    let record = manifest.record();
    if !disk::exists(&root.join("local-releases").join(&record.selection.profile))? {
        return Ok(false);
    }
    let (path, existing) = resolve(root, &record.selection)?;
    if existing != record {
        return Err(Error::Invalid(
            "USB profile already identifies another release",
        ));
    }
    if verify_files {
        verify_assets(&path, &existing)?;
    }
    Ok(true)
}

pub(crate) struct Receiver {
    directory: Option<disk::TempDir>,
    manifest: Option<UsbManifest>,
    assets: Option<[Asset; 2]>,
    offsets: [u64; 2],
    pub resumable: bool,
}
impl Receiver {
    pub fn new() -> Self {
        Self {
            directory: None,
            manifest: None,
            assets: None,
            offsets: [0; 2],
            resumable: false,
        }
    }
    pub fn close(&mut self) -> Result<()> {
        if let Some(directory) = self.directory.take() {
            disk::owned(&directory.0, true)?;
            fs::remove_dir_all(&directory.0)?;
        }
        self.manifest = None;
        self.assets = None;
        self.resumable = false;
        self.offsets = [0; 2];
        Ok(())
    }
    pub fn begin(&mut self, root: &Path, value: UsbManifest, resume: bool) -> Result<Value> {
        trusted(root, &value)?;
        if registered(root, &value, true)? {
            self.close()?;
            self.manifest = Some(value);
            return Ok(json!({"complete":true}));
        }
        if let Some(directory) = self.directory.as_ref().filter(|_| {
            resume
                && self.resumable
                && self
                    .manifest
                    .as_ref()
                    .is_some_and(|old| old.record() == value.record())
        }) {
            disk::owned(&directory.0, true)?;
            for (index, name) in NAMES.iter().enumerate() {
                let path = directory.0.join(name);
                disk::owned(&path, false)?;
                if fs::metadata(path)?.len() != self.offsets[index] {
                    return Err(Error::Invalid("USB staging length changed"));
                }
            }
            self.manifest = Some(value);
            return Ok(json!({"complete":false, "offsets":self.offsets}));
        }
        self.close()?;
        let incoming = root.join("usb-incoming");
        disk::mkdir_owned(&incoming, 0o700)?;
        let required = 2 * (value.bundle.size + value.model.size) + (4 << 30);
        if disk::available(&incoming)? < required {
            return Err(Error::Invalid("Insufficient USB package storage space"));
        }
        for previous in fs::read_dir(&incoming)? {
            let previous = previous?;
            if previous
                .file_name()
                .to_string_lossy()
                .starts_with("receive-")
            {
                disk::owned(&previous.path(), true)?;
                fs::remove_dir_all(previous.path())?;
            }
        }
        let directory = disk::TempDir::new(&incoming, "receive")?;
        for name in NAMES {
            let path = directory.0.join(name);
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&path)?;
            disk::chmod(&path, 0o600)?;
        }
        self.assets = Some([value.bundle.identity(), value.model.identity()]);
        self.directory = Some(directory);
        self.manifest = Some(value);
        self.resumable = resume;
        if resume {
            Ok(json!({"complete":false,"offsets":self.offsets}))
        } else {
            Ok(json!({"complete":false}))
        }
    }
    pub fn chunk(&mut self, payload: &[u8]) -> Result<Value> {
        let directory = self
            .directory
            .as_ref()
            .ok_or(Error::Invalid("No active USB transfer"))?;
        if !(CHUNK_HEADER + 1..=CHUNK_LIMIT + CHUNK_HEADER).contains(&payload.len()) {
            return Err(Error::Invalid("Invalid USB chunk length"));
        }
        let index = payload[0] as usize;
        let offset = u64::from_le_bytes(payload[1..CHUNK_HEADER].try_into().unwrap());
        let data = &payload[CHUNK_HEADER..];
        let assets = self
            .assets
            .as_ref()
            .ok_or(Error::Invalid("No active USB assets"))?;
        if index >= NAMES.len()
            || offset != self.offsets[index]
            || offset + data.len() as u64 > assets[index].size
        {
            return Err(Error::Invalid("USB chunk offset/length mismatch"));
        }
        let path = directory.0.join(NAMES[index]);
        disk::owned(&path, false)?;
        let mut file = OpenOptions::new().append(true).open(path)?;
        if file.metadata()?.len() != offset {
            return Err(Error::Invalid("USB staging length changed"));
        }
        file.write_all(data)?;
        self.offsets[index] += data.len() as u64;
        Ok(json!({"index":index,"offset":self.offsets[index]}))
    }
    pub fn finish(&mut self, root: &Path) -> Result<Value> {
        let manifest = self
            .manifest
            .as_ref()
            .ok_or(Error::Invalid("No USB manifest"))?;
        trusted(root, manifest)?;
        let Some(directory) = self.directory.as_ref() else {
            if !registered(root, manifest, true)? {
                return Err(Error::Invalid("USB registration disappeared"));
            }
            return Ok(json!({"complete":true}));
        };
        let record = manifest.record();
        for (index, asset) in [&record.bundle, &record.selection.model]
            .into_iter()
            .enumerate()
        {
            if self.offsets[index] != asset.size {
                return Err(Error::Invalid("USB asset checksum/length mismatch"));
            }
            let path = directory.0.join(NAMES[index]);
            disk::owned(&path, false)?;
            disk::verify_asset(&path, asset)?;
            disk::chmod(&path, 0o644)?;
            OpenOptions::new().write(true).open(path)?.sync_all()?;
        }
        let catalog = root.join("local-releases");
        disk::mkdir_owned(&catalog, 0o755)?;
        let target = catalog.join(&record.selection.profile);
        if disk::exists(&target)? {
            return Err(Error::Invalid("USB profile registered concurrently"));
        }
        disk::atomic_json(&directory.0.join("record.json"), &record, 0o644)?;
        disk::chmod(&directory.0, 0o755)?;
        disk::sync_dir(&directory.0)?;
        fs::rename(&directory.0, &target)?;
        self.directory = None;
        disk::sync_dir(&catalog)?;
        disk::sync_dir(&root.join("usb-incoming"))?;
        Ok(json!({"complete":true}))
    }
}
