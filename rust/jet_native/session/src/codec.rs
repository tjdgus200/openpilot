//! Carrot's protocol-2 compact navigation map and pinned output projections.

use crate::{
    chunks::crc32, EngineRequest, FRAME_DEFERRED_MAP, FRAME_LZ4, FRAME_PACKED_MAP, FRAME_PROJECT,
    FRAME_RESET,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::time::{Duration, Instant};

const MAP_PIXELS: usize = 65536;
const UPDATE_LEN: usize = 24;
const REF_LEN: usize = 16;
const MAX_TTL_MS: u32 = 350;
pub const DRIVE_COUNT: usize = 2066;
pub const FULL_COUNT: usize = 18580;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Model {
    N16,
    KrV8,
}

impl Model {
    fn model_sha(self) -> &'static str {
        match self {
            Self::N16 => "01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a",
            Self::KrV8 => "82c9330e32bee3909aff9bd34461c51c2b2b4f5434ec06721b2b3b6332a4392e",
        }
    }

    fn spec_sha(self) -> &'static str {
        match self {
            Self::N16 => "63b2097c114bade03c5ec7ded978d73032a93bb525c03f9b78eddf49809f8b71",
            Self::KrV8 => "3be7977c36fc4071b7cc8fe8c091cd83935582d43fd6284d64fd92e9ed4abf4f",
        }
    }

    fn projection_cap(self) -> &'static str {
        match self {
            Self::N16 => "carrot_n16_driving_output_v1",
            Self::KrV8 => "carrot_n16_kr_v8_driving_output_v1",
        }
    }

    fn projection(self) -> Value {
        json!({"schema":1, "model_sha256":self.model_sha(), "spec_sha256":self.spec_sha(),
               "dtype":"float32-le", "start":0, "count":DRIVE_COUNT, "full_count":FULL_COUNT})
    }

    fn map_cap(self, exact: bool) -> &'static str {
        match (self, exact) {
            (Self::N16, false) => "carrot_n16_deferred_map_v1",
            (Self::N16, true) => "carrot_n16_exact_map_v1",
            (Self::KrV8, _) => "carrot_n16_kr_v8_exact_map_v1",
        }
    }

    fn map_descriptor(self, exact: bool) -> Value {
        let mut result = json!({"version":1, "model":self.model_sha(), "spec":self.spec_sha(),
                                "pixels":MAP_PIXELS, "max_ttl_ms":MAX_TTL_MS});
        if exact || self == Self::KrV8 {
            result["mode"] = json!("inline-seed-exact");
        }
        result
    }
}

fn size_of_shape(shape: &Value) -> Option<usize> {
    let dimensions = shape.as_array()?;
    if dimensions.is_empty() {
        return None;
    }
    dimensions.iter().try_fold(1usize, |size, axis| {
        let axis = usize::try_from(axis.as_u64()?).ok()?;
        (axis != 0).then_some(())?;
        size.checked_mul(axis).filter(|size| *size <= 16 << 20)
    })
}

struct Layout {
    image_len: usize,
    map_offset: usize,
    packed_len: usize,
}

impl Layout {
    fn read(spec: &Value) -> Option<Self> {
        let shapes = &spec["input_shapes"];
        let image = shapes["new_img"].as_array()?;
        let hw = image.get(image.len().checked_sub(2)?..)?;
        let image_len = size_of_shape(&json!(hw))?.checked_mul(12)?;
        if shapes["nav_map"] != json!([1, 1, 256, 256]) {
            return None;
        }
        let map_offset = ["desire", "traffic_convention", "action_t"]
            .into_iter()
            .try_fold(0usize, |sum, field| {
                sum.checked_add(size_of_shape(&shapes[field])?)
            })?
            .checked_mul(4)?;
        let navigation = match shapes.get("navigation") {
            Some(shape) => size_of_shape(shape)?.checked_mul(4)?,
            None => 0,
        };
        let packed_len = map_offset
            .checked_add(MAP_PIXELS * 4)?
            .checked_add(navigation)?;
        Some(Self {
            image_len,
            map_offset,
            packed_len,
        })
    }

    fn compact_len(&self) -> usize {
        self.packed_len - MAP_PIXELS * 3
    }
}

fn pin_model(spec: &Value, request: &EngineRequest) -> Option<Model> {
    let model = [Model::N16, Model::KrV8]
        .into_iter()
        .find(|model| request.sha256 == model.model_sha())?;
    let mut canonical = spec.clone();
    canonical.sort_all_objects();
    let canonical = serde_json::to_vec(&canonical).ok()?;
    (format!("{:x}", Sha256::digest(canonical)) == model.spec_sha()).then_some(model)
}

struct CachedMap {
    id: u64,
    route: u64,
    expiry: Instant,
    pixels: Vec<u8>,
}

fn get_u64(bytes: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(bytes[offset..offset + 8].try_into().expect("u64"))
}

impl CachedMap {
    fn new(update: &[u8], pixels: &[u8]) -> Option<Self> {
        use crate::wire::get_u32;
        if update.len() != UPDATE_LEN || pixels.len() != MAP_PIXELS {
            return None;
        }
        let id = get_u64(update, 0);
        let route = get_u64(update, 8);
        let ttl = get_u32(update, 16);
        if id == 0
            || route == 0
            || !(1..=MAX_TTL_MS).contains(&ttl)
            || crc32(pixels) != get_u32(update, 20)
        {
            return None;
        }
        Some(Self {
            id,
            route,
            expiry: Instant::now() + Duration::from_millis(ttl.into()),
            pixels: pixels.to_vec(),
        })
    }
}

#[derive(Default)]
pub(crate) struct Codec {
    projection: [bool; 2],
    deferred: [bool; 2],
    n16_exact: bool,
    model: Option<Model>,
    layout: Option<Layout>,
    cached: Option<CachedMap>,
    expanded: Vec<u8>,
}

impl Codec {
    pub(crate) fn reset(&mut self) {
        self.projection = [false; 2];
        self.deferred = [false; 2];
        self.n16_exact = false;
        self.model = None;
        self.layout = None;
        self.cached = None;
        self.expanded.clear();
    }

    pub(crate) fn negotiate(&mut self, offer: &Value, hello: &mut Value) {
        for (index, model) in [Model::N16, Model::KrV8].into_iter().enumerate() {
            let key = model.projection_cap();
            let descriptor = model.projection();
            self.projection[index] = offer[key] == descriptor;
            if self.projection[index] {
                hello[key] = descriptor;
            }
            let key = model.map_cap(false);
            let descriptor = model.map_descriptor(false);
            self.deferred[index] = offer[key] == descriptor;
            if self.deferred[index] {
                hello[key] = descriptor;
            }
        }
        let key = Model::N16.map_cap(true);
        let descriptor = Model::N16.map_descriptor(true);
        self.n16_exact = self.deferred[0] && offer[key] == descriptor;
        if self.n16_exact {
            hello[key] = descriptor;
        }
    }

    pub(crate) fn select_spec(&mut self, request: &EngineRequest, spec: &Value) {
        self.layout = Layout::read(spec);
        self.model = self.layout.as_ref().and_then(|_| pin_model(spec, request));
        self.cached = None;
    }

    pub(crate) fn projected(&self) -> bool {
        match self.model {
            Some(Model::N16) => self.projection[0],
            Some(Model::KrV8) => self.projection[1],
            None => false,
        }
    }

    fn deferred(&self) -> bool {
        match self.model {
            Some(Model::N16) => self.deferred[0],
            Some(Model::KrV8) => self.deferred[1],
            None => false,
        }
    }

    pub(crate) fn stage(&mut self, seq: u32, data: &[u8]) -> bool {
        self.cached = None;
        if !self.deferred[0]
            || self.model != Some(Model::N16)
            || data.len() != UPDATE_LEN + MAP_PIXELS
        {
            return false;
        }
        self.cached = CachedMap::new(&data[..UPDATE_LEN], &data[UPDATE_LEN..])
            .filter(|cache| cache.id == u64::from(seq));
        self.cached.is_some()
    }

    /// Return a full raw frame to the engine after all packet validation.
    pub(crate) fn decode<'a>(&'a mut self, raw: &'a [u8], flags: u32) -> Option<&'a [u8]> {
        let deferred = flags & FRAME_DEFERRED_MAP != 0;
        if !deferred {
            self.cached = None;
        }
        if flags & FRAME_PROJECT != 0 && !self.projected() {
            self.cached = None;
            return None;
        }
        if flags & FRAME_PACKED_MAP == 0 {
            return (!deferred).then_some(raw);
        }
        if deferred && (!self.deferred() || flags & (FRAME_LZ4 | FRAME_RESET) != 0) {
            self.cached = None;
            return None;
        }
        let layout = self.layout.as_ref()?;
        if flags & FRAME_LZ4 != 0 {
            return None;
        }

        if raw.len() < layout.image_len {
            return None;
        }
        let (image, packed) = raw.split_at(layout.image_len);
        let mut context = packed;
        if deferred {
            let exact = self.model == Some(Model::KrV8) || self.n16_exact;
            if exact && packed.len() == UPDATE_LEN + layout.compact_len() {
                context = &packed[UPDATE_LEN..];
                self.cached = CachedMap::new(
                    &packed[..UPDATE_LEN],
                    &context[layout.map_offset..layout.map_offset + MAP_PIXELS],
                );
                self.cached.as_ref()?;
            } else if packed.len() == layout.packed_len - MAP_PIXELS * 4 + REF_LEN {
                let reference = &packed[layout.map_offset..layout.map_offset + REF_LEN];
                let cache = self.cached.as_ref().filter(|cache| {
                    get_u64(reference, 0) == cache.id
                        && get_u64(reference, 8) == cache.route
                        && Instant::now() < cache.expiry
                });
                let Some(cache) = cache else {
                    self.cached = None;
                    return None;
                };
                self.expanded.clear();
                self.expanded.extend_from_slice(image);
                self.expanded
                    .extend_from_slice(&packed[..layout.map_offset]);
                expand_pixels(&mut self.expanded, &cache.pixels);
                self.expanded
                    .extend_from_slice(&packed[layout.map_offset + REF_LEN..]);
                return Some(&self.expanded);
            } else {
                self.cached = None;
                return None;
            }
        }
        if context.len() != layout.compact_len() {
            return None;
        }
        let end = layout.map_offset + MAP_PIXELS;
        self.expanded.clear();
        self.expanded.extend_from_slice(image);
        self.expanded
            .extend_from_slice(&context[..layout.map_offset]);
        expand_pixels(&mut self.expanded, &context[layout.map_offset..end]);
        self.expanded.extend_from_slice(&context[end..]);
        Some(&self.expanded)
    }
}

fn expand_pixels(output: &mut Vec<u8>, pixels: &[u8]) {
    output.reserve(pixels.len() * 4);
    for pixel in pixels {
        output.extend_from_slice(&f32::from(*pixel).to_le_bytes());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spec(model: Model) -> Value {
        let raw = match model {
            Model::N16 => include_str!("../tests/n16.json"),
            Model::KrV8 => include_str!("../tests/n16-kr-v8.json"),
        };
        serde_json::from_str(raw).unwrap()
    }

    fn select(codec: &mut Codec, model: Model, spec: &Value) {
        codec.select_spec(
            &EngineRequest {
                sha256: model.model_sha().to_owned(),
                nbytes: spec["nbytes"].as_u64().unwrap(),
                frame_skip: spec["frame_skip"].as_u64().unwrap() as u32,
            },
            spec,
        );
    }

    fn negotiate(codec: &mut Codec, model: Model, exact: bool) {
        let mut offer = json!({});
        let proj = model.projection_cap();
        let map = model.map_cap(false);
        offer[proj] = model.projection();
        offer[map] = model.map_descriptor(false);
        if exact {
            offer[model.map_cap(true)] = model.map_descriptor(true);
        }
        let mut hello = json!({});
        codec.negotiate(&offer, &mut hello);
        assert_eq!(hello[proj], offer[proj]);
        assert_eq!(hello[map], offer[map]);
    }

    fn map_update(seq: u64, pixels: &[u8]) -> Vec<u8> {
        let mut update = Vec::new();
        update.extend(seq.to_le_bytes());
        update.extend(2u64.to_le_bytes());
        update.extend(100u32.to_le_bytes());
        update.extend(crc32(pixels).to_le_bytes());
        update
    }

    fn fixture(spec: &Value) -> (Vec<u8>, Vec<u8>, Vec<u8>, Vec<u8>) {
        let layout = Layout::read(spec).unwrap();
        let prefix = vec![9; layout.image_len];
        let mut compact = vec![0x3c; layout.map_offset];
        let pixels: Vec<_> = (0..MAP_PIXELS).map(|i| i as u8).collect();
        let tail = vec![0x4b; layout.compact_len() - compact.len() - pixels.len()];
        compact.extend(&pixels);
        compact.extend(&tail);

        let mut decoded = prefix.clone();
        decoded.extend(&compact[..layout.map_offset]);
        for pixel in &pixels {
            decoded.extend(f32::from(*pixel).to_le_bytes());
        }
        decoded.extend(tail);
        (prefix, compact, pixels, decoded)
    }

    #[test]
    fn ordinary_compact_map_and_projection_pin_both_models() {
        for model in [Model::N16, Model::KrV8] {
            let spec = spec(model);
            let mut codec = Codec::default();
            negotiate(&mut codec, model, false);
            select(&mut codec, model, &spec);
            assert!(codec.projected());
            let (mut frame, compact, _, decoded) = fixture(&spec);
            frame.extend(compact);
            assert_eq!(
                codec
                    .decode(&frame, FRAME_PACKED_MAP | FRAME_PROJECT)
                    .unwrap(),
                decoded
            );
            let mut modified = spec;
            modified["frame_skip"] = json!(5);
            select(&mut codec, model, &modified);
            assert!(!codec.projected());
            assert!(codec
                .decode(&frame, FRAME_PROJECT | FRAME_PACKED_MAP)
                .is_none());
        }
    }

    #[test]
    fn exact_seed_and_reference_are_bit_preserving_and_clear_on_raw() {
        for model in [Model::N16, Model::KrV8] {
            let spec = spec(model);
            let mut codec = Codec::default();
            negotiate(&mut codec, model, model == Model::N16);
            select(&mut codec, model, &spec);
            let (image, compact, pixels, decoded) = fixture(&spec);
            let offset = Layout::read(&spec).unwrap().map_offset;
            let flags = FRAME_PACKED_MAP | FRAME_DEFERRED_MAP;
            let mut seed = image.clone();
            seed.extend(map_update(7, &pixels));
            seed.extend(&compact);
            assert!(codec.decode(&seed, flags | FRAME_RESET).is_none());
            assert_eq!(codec.decode(&seed, flags).unwrap(), decoded);

            let mut reference = image;
            reference.extend(&compact[..offset]);
            reference.extend(7u64.to_le_bytes());
            reference.extend(2u64.to_le_bytes());
            reference.extend(&compact[offset + pixels.len()..]);
            assert_eq!(codec.decode(&reference, flags).unwrap(), decoded);
            assert_eq!(codec.decode(&decoded, 0).unwrap(), decoded);
            assert!(codec.decode(&reference, flags).is_none());
            assert_eq!(codec.decode(&seed, flags).unwrap(), decoded);
            codec.cached.as_mut().unwrap().expiry = Instant::now();
            assert!(codec.decode(&reference, flags).is_none());
        }
    }

    #[test]
    fn classic_n16_staging_checks_sequence_route_and_crc() {
        let model = Model::N16;
        let spec = spec(model);
        let mut codec = Codec::default();
        negotiate(&mut codec, model, false);
        select(&mut codec, model, &spec);
        let (mut image, compact, pixels, decoded) = fixture(&spec);
        let mut stage = map_update(7, &pixels);
        stage.extend(&pixels);
        assert!(!codec.stage(8, &stage));
        assert!(codec.stage(7, &stage));
        let offset = Layout::read(&spec).unwrap().map_offset;
        image.extend(&compact[..offset]);
        image.extend(7u64.to_le_bytes());
        image.extend(2u64.to_le_bytes());
        image.extend(&compact[offset + pixels.len()..]);
        let flags = FRAME_PACKED_MAP | FRAME_DEFERRED_MAP;
        assert_eq!(codec.decode(&image, flags).unwrap(), decoded);
        *stage.last_mut().unwrap() ^= 1;
        assert!(!codec.stage(7, &stage));
        assert!(codec.decode(&image, flags).is_none());
        codec.reset();
        assert!(!codec.projected());
        assert!(!codec.stage(7, &stage));
    }
}
