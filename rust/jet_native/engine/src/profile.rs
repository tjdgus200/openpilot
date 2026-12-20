//! Model transforms are compiled-in recipes for exact SHA-256 pins.
//! No model deserialization (notably Python pickle) or device-side graph scripting.
use crate::{sha, Result};
use serde_json::Value;
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};

const REGISTRY: [&str; 8] = [
    include_str!("../profiles/ctv3m.json"),
    include_str!("../profiles/fairy-tale-v1-1.json"),
    include_str!("../profiles/flip-flop.json"),
    include_str!("../profiles/light-speed.json"),
    include_str!("../profiles/light-speed-2.json"),
    include_str!("../profiles/n16.json"),
    include_str!("../profiles/n16-kr-v8.json"),
    include_str!("../profiles/springbok.json"),
];
pub fn profile(key: &str) -> Result<Value> {
    for entry in REGISTRY {
        let p: Value = serde_json::from_str(entry).map_err(|e| e.to_string())?;
        if key == p["key"] || key == p["spec"]["sha256"] {
            return Ok(p);
        }
    }
    Err("unknown profile".into())
}
fn transform(p: &Value, source: &Path, dest: &mut File) -> Result<()> {
    let mut src = File::open(source).map_err(|e| e.to_string())?;
    let mut cursor = 0u64;
    let mut copy = vec![0; 1 << 20];
    let mut input = sha2::Sha256::default();
    use sha2::Digest;
    let total = p["spec"]["nbytes"].as_u64().ok_or("nbytes")?;
    if src.metadata().map_err(|e| e.to_string())?.len() != total {
        return Err("source length".into());
    }
    let end = serde_json::json!([total, 0, ""]);
    for edit in p["edits"].as_array().ok_or("edits")?.iter().chain([&end]) {
        let pos = edit[0].as_u64().ok_or("invalid position")?;
        let remove = edit[1].as_u64().ok_or("invalid length")?;
        let hex = edit[2].as_str().ok_or("invalid patch")?;
        if pos < cursor
            || pos > total
            || remove > total - pos
            || remove > copy.len() as u64
            || hex.len() % 2 != 0
            || !hex.is_ascii()
        {
            return Err("invalid edit".into());
        }
        while cursor < pos {
            let n = (pos - cursor).min(copy.len() as u64) as usize;
            src.read_exact(&mut copy[..n]).map_err(|e| e.to_string())?;
            input.update(&copy[..n]);
            dest.write_all(&copy[..n]).map_err(|e| e.to_string())?;
            cursor += n as u64;
        }
        let cut = &mut copy[..remove as usize];
        src.read_exact(cut).map_err(|e| e.to_string())?;
        input.update(cut);
        cursor += remove;
        let mut data = Vec::with_capacity(hex.len() / 2);
        for i in (0..hex.len()).step_by(2) {
            data.push(u8::from_str_radix(&hex[i..i + 2], 16).map_err(|e| e.to_string())?)
        }
        dest.write_all(&data).map_err(|e| e.to_string())?;
    }
    if format!("{:x}", input.finalize()) != p["spec"]["sha256"]
        || src.seek(SeekFrom::End(0)).map_err(|e| e.to_string())? != total
    {
        return Err("source model digest".into());
    }
    dest.sync_all().map_err(|e| e.to_string())
}
/// Only a verified transformed file becomes visible. Reuse the immutable prepared
/// model after a previous successful probe. Cache root is service-owned.
pub fn prepare(key: &str, source: &Path, cache: &Path) -> Result<PathBuf> {
    let p = profile(key)?;
    let compiled = p["prepared"].as_str().ok_or("prepared")?;
    let root = cache.join(compiled);
    fs::create_dir_all(&root).map_err(|e| e.to_string())?;
    if root.is_symlink() || source.is_symlink() || !source.is_file() {
        return Err("invalid cache/source path".into());
    }
    let file = root.join("prepared.onnx");
    if file.is_symlink() {
        return Err("invalid model path".into());
    }
    if file.exists() {
        if sha(&file)? != compiled || sha(source)? != p["spec"]["sha256"] {
            return Err("cache or source digest".into());
        }
        return Ok(root);
    }
    let temp = root.join(format!(".stage-{}", std::process::id()));
    let mut dst = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|e| e.to_string())?;
    let outcome = (|| {
        transform(&p, source, &mut dst)?;
        if sha(&temp)? != compiled {
            return Err("prepared digest".into());
        }
        fs::hard_link(&temp, &file).map_err(|e| e.to_string())?;
        File::open(&root)
            .and_then(|d| d.sync_all())
            .map_err(|e| e.to_string())?;
        Ok(root)
    })();
    let _ = fs::remove_file(&temp);
    outcome
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn registry_unique() {
        let mut seen = std::collections::HashSet::new();
        for s in REGISTRY {
            let p: Value = serde_json::from_str(s).unwrap();
            let k = p["key"].as_str().unwrap();
            assert!(seen.insert(k.to_string()));
            assert_eq!(profile(p["spec"]["sha256"].as_str().unwrap()).unwrap(), p);
            assert_eq!(profile(k).unwrap(), p);
        }
        assert!(profile("../n16").is_err());
    }
}
