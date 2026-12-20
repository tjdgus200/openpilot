use crate::{Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub(crate) const LIMIT: u64 = 4 << 30;
pub(crate) const JSON_LIMIT: usize = 65536;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Runtime {
    pub arch: String,
    pub l4t: String,
    pub tensorrt: String,
}
impl Runtime {
    pub fn validate(&self) -> Result<()> {
        if (&*self.arch, &*self.l4t, &*self.tensorrt) != ("aarch64", "36.4.7", "10.3.0") {
            return Err(Error::Invalid("Invalid runtime mismatch"));
        }
        Ok(())
    }
}
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Asset {
    pub sha256: String,
    pub size: u64,
}
impl Asset {
    pub fn validate(&self) -> Result<()> {
        if !lower_hex(&self.sha256, 64) || !(1..=LIMIT).contains(&self.size) {
            return Err(Error::Invalid("Invalid asset checksum/length"));
        }
        Ok(())
    }
}
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct RemoteAsset {
    pub sha256: String,
    pub size: u64,
    pub url: String,
}
impl RemoteAsset {
    pub(crate) fn identity(&self) -> Asset {
        Asset {
            sha256: self.sha256.clone(),
            size: self.size,
        }
    }
}
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct UsbManifest {
    pub format: u8,
    pub delivery: String,
    pub integrity: String,
    pub profile: String,
    pub source_commit: String,
    pub runtime: Runtime,
    pub storage_format: u8,
    pub bundle: RemoteAsset,
    pub model: RemoteAsset,
}
impl UsbManifest {
    pub fn parse(payload: &[u8]) -> Result<Self> {
        let manifest: Self = parse_bounded(payload)?;
        manifest.validate()?;
        Ok(manifest)
    }
    pub fn validate(&self) -> Result<()> {
        if self.format != 2
            || self.delivery != "usb"
            || self.integrity != "sha256"
            || self.storage_format != 1
            || !profile(&self.profile)
            || !lower_hex(&self.source_commit, 40)
        {
            return Err(Error::Invalid("Invalid USB release manifest"));
        }
        self.runtime.validate()?;
        for asset in [&self.bundle, &self.model] {
            asset.identity().validate()?;
            https_authority(&asset.url)?;
        }
        Ok(())
    }
    pub fn record(&self) -> Record {
        Record {
            selection: LocalSelection {
                format: 1,
                delivery: "local".into(),
                profile: self.profile.clone(),
                model: self.model.identity(),
            },
            source_commit: self.source_commit.clone(),
            runtime: self.runtime.clone(),
            storage_format: self.storage_format,
            bundle: self.bundle.identity(),
        }
    }
}
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct LocalSelection {
    pub format: u8,
    pub delivery: String,
    pub profile: String,
    pub model: Asset,
}
impl LocalSelection {
    pub(crate) fn validate(&self) -> Result<()> {
        if self.format != 1 || self.delivery != "local" || !profile(&self.profile) {
            return Err(Error::Invalid("Invalid local selection"));
        }
        self.model.validate()
    }
}
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Record {
    pub selection: LocalSelection,
    pub source_commit: String,
    pub runtime: Runtime,
    pub storage_format: u8,
    pub bundle: Asset,
}
impl Record {
    pub(crate) fn validate(&self) -> Result<()> {
        if self.storage_format != 1 || !lower_hex(&self.source_commit, 40) {
            return Err(Error::Invalid("Invalid local release record"));
        }
        self.selection.validate()?;
        self.runtime.validate()?;
        self.bundle.validate()
    }
}
#[derive(Clone, Debug, Deserialize)]
pub(crate) struct SignedManifest {
    pub format: u8,
    pub source_commit: String,
    pub runtime: Runtime,
    pub storage_format: Option<u8>,
    pub bundle: RemoteAsset,
    pub model: RemoteAsset,
    pub signature: String,
}
impl SignedManifest {
    pub fn from_value(value: &Value, protected: bool) -> Result<Self> {
        let manifest: Self = serde_json::from_value(value.clone())?;
        if manifest.format != 1
            || !lower_hex(&manifest.source_commit, 40)
            || (protected && manifest.storage_format != Some(1))
        {
            return Err(Error::Invalid(
                "Invalid signed release manifest or storage format",
            ));
        }
        manifest.runtime.validate()?;
        for asset in [&manifest.bundle, &manifest.model] {
            asset.identity().validate()?;
            nas_url(&asset.url)?;
        }
        Ok(manifest)
    }
}
pub(crate) fn parse_bounded<T: serde::de::DeserializeOwned>(payload: &[u8]) -> Result<T> {
    if payload.is_empty() || payload.len() > JSON_LIMIT {
        return Err(Error::Invalid("Invalid manifest size"));
    }
    Ok(serde_json::from_slice(payload)?)
}
pub(crate) fn lower_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn profile(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value.as_bytes()[0].is_ascii_lowercase()
        && value
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}
fn https_authority(url: &str) -> Result<(&str, &str)> {
    if let Some(rest) = url.strip_prefix("https://") {
        let edge = rest.find(['/', '?']).unwrap_or(rest.len());
        let (authority, path) = rest.split_at(edge);
        if !authority.is_empty()
            && !authority.contains('@')
            && !url
                .bytes()
                .any(|b| b.is_ascii_control() || matches!(b, b'#' | b'\\' | b' '))
        {
            let host = if authority.starts_with('[') {
                authority
                    .split_once(']')
                    .and_then(|(host, _)| host[1..].parse::<std::net::Ipv6Addr>().ok())
                    .is_some()
            } else {
                let host = authority.split(':').next().unwrap();
                !host.is_empty()
                    && host
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.'))
            };
            if host && url::Url::parse(url).is_ok() {
                return Ok((authority, path));
            }
        }
    }
    Err(Error::Invalid("Asset requires a credential-free HTTPS URL"))
}
pub(crate) fn nas_url(url: &str) -> Result<()> {
    let (authority, path) = https_authority(url)?;
    if authority != "upload.shind0.synology.me" || !path.starts_with("/models/") {
        return Err(Error::Invalid(
            "Updates require configured HTTPS NAS model host",
        ));
    }
    Ok(())
}
