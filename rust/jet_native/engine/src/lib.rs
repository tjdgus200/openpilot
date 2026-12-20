//! Native recurrent driving model runner. Both replay and server use Engine::step.
#[cfg(not(all(target_os = "linux", target_endian = "little")))]
compile_error!("Requires little endian Linux");
mod runtime;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, ffi::CString, fs::File, io::Read, path::Path, time::Instant};
type Result<T> = std::result::Result<T, String>;
type Bank = BTreeMap<CString, Tensor>;
pub const IMAGE: usize = 2 * 6 * 128 * 256;
const FIELDS: [&str; 5] = [
    "desire",
    "traffic_convention",
    "action_t",
    "nav_map",
    "navigation",
];

struct Tensor {
    shape: Vec<i64>,
    half: bool,
    words: Vec<u32>,
    bytes: usize,
}
impl Tensor {
    fn from_contract(desc: &Value) -> Result<Self> {
        let half = match desc["dtype"].as_str() {
            Some("FLOAT16") => true,
            Some("FLOAT") => false,
            _ => return Err("unsupported dtype".into()),
        };
        let shape: Vec<i64> =
            serde_json::from_value(desc["shape"].clone()).map_err(|e| e.to_string())?;
        if shape.is_empty() || shape.len() > 6 {
            return Err("shape rank".into());
        }
        let mut bytes = if half { 2usize } else { 4usize };
        for &n in &shape {
            if !(1..=1 << 22).contains(&n) {
                return Err("invalid dimension".into());
            }
            bytes = bytes
                .checked_mul(n as usize)
                .filter(|&n| n <= 16 << 20)
                .ok_or("size overflow")?;
        }
        Ok(Self {
            shape,
            half,
            words: vec![0; bytes.div_ceil(4)],
            bytes,
        })
    }
    fn bytes(&self) -> &[u8] {
        // Vec<u32> provides aligned storage for both element types.
        unsafe { std::slice::from_raw_parts(self.words.as_ptr().cast(), self.bytes) }
    }
    fn finite(&self) -> bool {
        if self.half {
            self.words
                .iter()
                .all(|&v| (v & 0x7c00) != 0x7c00 && (v & 0x7c000000) != 0x7c000000)
        } else {
            self.words.iter().all(|&v| f32::from_bits(v).is_finite())
        }
    }
}

fn bank(io: &Value, expected: &Value) -> Result<Bank> {
    let fields = io.as_object().ok_or("missing IO")?;
    if fields.len() > 12 || fields.len() != expected.as_object().ok_or("missing spec")?.len() {
        return Err("incorrect field count".into());
    }
    fields
        .iter()
        .map(|(k, v)| {
            if v["shape"] != expected[k] || k.is_empty() || k.len() > 64 {
                return Err(format!("shape mismatch: {k}"));
            }
            let key = CString::new(k.as_str()).map_err(|e| e.to_string())?;
            let t = Tensor::from_contract(v)?;
            if t.half != matches!(k.as_str(), "new_img" | "state_img_q" | "next_state_img_q") {
                return Err(format!("dtype mismatch: {k}"));
            }
            Ok((key, t))
        })
        .collect()
}
pub fn sha(path: &Path) -> Result<String> {
    let mut f = File::open(path).map_err(|e| e.to_string())?;
    let mut buf = vec![0; 1 << 20];
    let mut h = Sha256::new();
    loop {
        let n = f.read(&mut buf).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(format!("{:x}", h.finalize()))
}
fn pixel(v: u8) -> u16 {
    if v == 0 {
        return 0;
    }
    let bits = (v as f32).to_bits();
    (((bits >> 23) - 112) << 10 | ((bits >> 13) & 1023)) as u16
}

pub struct Engine {
    runner: runtime::Runtime,
    inputs: Bank,
    outputs: Bank,
    pairs: Vec<(CString, CString)>,
    fields: Vec<CString>,
    pixels: [u16; 256],
    length: usize,
    pub spec: Value,
}
pub struct Timing {
    pub prep: u64,
    pub engine: u64,
    pub feedback: u64,
    pub total: u64,
}
#[derive(Debug, PartialEq)]
pub enum Fault {
    BadFrame,
    NonFinite,
    Failed(String),
}
impl Engine {
    // Contract is deployment metadata. Production callers must check it against
    // their immutable registry, not select a library or a model from USB JSON.
    pub fn load(so: &Path, root: &Path, c: &Value, gpu: bool) -> Result<Self> {
        let graph = root.join("prepared.onnx");
        if sha(&graph)? != c["prepared"] {
            return Err("prepared model integrity".into());
        }
        let spec = c["spec"].clone();
        let inputs = bank(&c["io"]["input"], &spec["input_shapes"])?;
        let outputs = bank(&c["io"]["output"], &spec["output_shapes"])?;
        if inputs.get(c"new_img").map(|t| t.bytes) != Some(2 * IMAGE)
            || outputs
                .get(c"outputs")
                .is_none_or(|t| !matches!(t.bytes, 73808 | 74320))
        {
            return Err("invalid driving model layout".into());
        }
        let mut pairs = Vec::new();
        for (k, t) in &inputs {
            let field = k.to_str().map_err(|e| e.to_string())?;
            if field.starts_with("state_") {
                let out = CString::new(format!("next_{field}")).unwrap();
                let o = outputs.get(&out).ok_or("missing feedback")?;
                if o.shape != t.shape || o.half != t.half {
                    return Err("incompatible feedback".into());
                }
                pairs.push((k.clone(), out));
            }
        }
        let nav = inputs.contains_key(c"nav_map");
        let fields: Vec<_> = FIELDS[..if nav { 5 } else { 3 }]
            .iter()
            .map(|s| CString::new(*s).unwrap())
            .collect();
        if pairs.len() != if nav { 5 } else { 3 }
            || pairs.len() + 1 != outputs.len()
            || pairs.len() + fields.len() + 1 != inputs.len()
        {
            return Err("unsupported extra IO".into());
        }
        let mut length = IMAGE;
        for (key, expected) in fields.iter().zip([8, 2, 2, 65536, 47]) {
            let t = inputs.get(key).ok_or("missing packed field")?;
            if t.bytes != 4 * expected {
                return Err("packed size".into());
            }
            length += t.bytes;
        }
        let runner = runtime::Runtime::open(so, &graph, gpu)?;
        Ok(Self {
            runner,
            inputs,
            outputs,
            pairs,
            fields,
            pixels: std::array::from_fn(|i| pixel(i as u8)),
            length,
            spec,
        })
    }
    pub fn reset(&mut self) {
        for (k, _) in &self.pairs {
            self.inputs.get_mut(k).unwrap().words.fill(0)
        }
    }
    pub fn input_len(&self) -> usize {
        self.length
    }
    pub fn output(&self) -> Vec<f32> {
        self.outputs[c"outputs"]
            .words
            .iter()
            .map(|&v| f32::from_bits(v))
            .collect()
    }
    pub fn hashes(&self) -> BTreeMap<String, String> {
        let mut h = BTreeMap::new();
        h.insert(
            "outputs".to_owned(),
            format!("{:x}", Sha256::digest(self.outputs[c"outputs"].bytes())),
        );
        for (k, out) in &self.pairs {
            h.insert(
                out.to_str().unwrap().to_owned(),
                format!("{:x}", Sha256::digest(self.inputs[k].bytes())),
            );
        }
        h
    }
    pub fn step(&mut self, raw: &[u8], reset: bool) -> std::result::Result<Timing, Fault> {
        let start = Instant::now();
        if raw.len() != self.length {
            return Err(Fault::BadFrame);
        }
        if reset {
            self.reset()
        }
        let mut tail = &raw[IMAGE..];
        for key in &self.fields {
            let t = self.inputs.get_mut(key).unwrap();
            let (part, rest) = tail.split_at(t.bytes);
            for (w, b) in t.words.iter_mut().zip(part.chunks_exact(4)) {
                *w = u32::from_le_bytes(b.try_into().unwrap());
            }
            if !t.finite() {
                self.reset();
                return Err(Fault::NonFinite);
            }
            tail = rest;
        }
        let image = &mut self.inputs.get_mut(c"new_img").unwrap().words;
        for (word, p) in image.iter_mut().zip(raw[..IMAGE].chunks_exact(2)) {
            *word =
                u32::from(self.pixels[p[0] as usize]) | u32::from(self.pixels[p[1] as usize]) << 16;
        }
        let a = start.elapsed().as_nanos() as u64;
        if let Err(e) = self.runner.execute(&mut self.inputs, &mut self.outputs) {
            self.reset();
            return Err(Fault::Failed(e));
        }
        let b = start.elapsed().as_nanos() as u64;
        if !self.outputs.values().all(Tensor::finite) {
            self.reset();
            return Err(Fault::NonFinite);
        }
        for (k, out) in &self.pairs {
            // Run is synchronous and all outputs have already been validated.
            // Rotate the two equal-layout allocations. Never copy the full feature queue.
            std::mem::swap(
                &mut self.inputs.get_mut(k).unwrap().words,
                &mut self.outputs.get_mut(out).unwrap().words,
            );
        }
        let end = start.elapsed().as_nanos() as u64;
        Ok(Timing {
            prep: a,
            engine: b - a,
            feedback: end - b,
            total: end,
        })
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn byte_conversion() {
        for b in 1..=255 {
            let h = pixel(b);
            assert_eq!(
                f32::from_bits(((u32::from(h >> 10) + 112) << 23) | (u32::from(h & 1023) << 13)),
                b as f32
            )
        }
        assert_eq!(pixel(0), 0);
    }
    #[test]
    fn half_finite() {
        let mut t =
            Tensor::from_contract(&serde_json::json!({"dtype":"FLOAT16","shape":[2]})).unwrap();
        for x in 0..=65535u32 {
            for shift in [0, 16] {
                t.words[0] = x << shift;
                assert_eq!(t.finite(), ((x >> 10) & 31) != 31);
            }
        }
    }
}
pub mod profile;
