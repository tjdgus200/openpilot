//! Read the three pinned cereal Event unions used by the independent Park gate.
//! Layout is emitted by pycapnp from d29895d424 into tests/park_fixture.json.
use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::Value;

const SNAPSHOT_LIMIT: usize = 512 * 1024 + 8;
const EVENT_LIMIT: usize = 128 * 1024;
const LEASE: f64 = 0.25;
const PARSED_EVENTS: [&str; 3] = ["carState", "carControl", "selfdriveState"];

pub(crate) fn parked(packet: &[u8], now: f64) -> bool {
    validate(packet, now).is_some()
}
fn validate(packet: &[u8], now: f64) -> Option<()> {
    if packet.len() > SNAPSHOT_LIMIT {
        return None;
    }
    let received = f64::from_le_bytes(packet.get(..8)?.try_into().ok()?);
    let age = now - received;
    if !(0.0..LEASE).contains(&age) {
        return None;
    }
    let packet: Value = serde_json::from_slice(packet.get(8..)?).ok()?;
    let sent = packet["sent"].as_f64()?;
    for name in PARSED_EVENTS {
        let transport_age = sent - packet["received"][name].as_f64()?;
        if packet["valid"][name] != true
            || packet["alive"][name] != true
            || !(0.0..LEASE).contains(&transport_age)
            || !(0.0..LEASE).contains(&(age + transport_age))
        {
            return None;
        }
    }
    let event = |name: &str| {
        let encoded = packet["events"][name].as_str()?;
        if encoded.len() > (EVENT_LIMIT + 2) / 3 * 4 {
            return None;
        }
        let bytes = STANDARD.decode(encoded).ok()?;
        if bytes.len() > EVENT_LIMIT {
            return None;
        }
        Some(bytes)
    };
    let state = event("carState")?;
    let data = event_data(&state, 21, (39, 15))?;
    if !bit(data, 74)?
        || bit(data, 358)?
        || read16(data, 5)? != 1
        || f32::from_bits(read32(data, 8 * 4)?) != 0.0
    {
        return None;
    }
    let control = event("carControl")?;
    if bit(event_data(&control, 22, (4, 6))?, 0)? {
        return None;
    }
    let selfdrive = event("selfdriveState")?;
    if bit(event_data(&selfdrive, 128, (9, 3))?, 17)? {
        return None;
    }
    Some(())
}
fn bit(bytes: &[u8], offset: usize) -> Option<bool> {
    Some(bytes.get(offset / 8)? & (1u8 << (offset % 8)) != 0)
}
fn read16(bytes: &[u8], word: usize) -> Option<u16> {
    let offset = word.checked_mul(2)?;
    Some(u16::from_le_bytes(
        bytes.get(offset..offset + 2)?.try_into().ok()?,
    ))
}
fn read32(bytes: &[u8], offset: usize) -> Option<u32> {
    Some(u32::from_le_bytes(
        bytes.get(offset..offset.checked_add(4)?)?.try_into().ok()?,
    ))
}

struct Segments<'a>(Vec<&'a [u8]>);
impl<'a> Segments<'a> {
    fn read(message: &'a [u8]) -> Option<Self> {
        let count = read32(message, 0)?.checked_add(1)? as usize;
        if !(1..=64).contains(&count) {
            return None;
        }
        let mut position = (count + 1).next_multiple_of(2) * 4;
        let mut segments = Vec::with_capacity(count);
        for i in 0..count {
            let end =
                position.checked_add((read32(message, 4 * (i + 1))? as usize).checked_mul(8)?)?;
            segments.push(message.get(position..end)?);
            position = end;
        }
        (position == message.len()).then_some(Self(segments))
    }
    fn word(&self, seg: usize, index: usize) -> Option<u64> {
        let position = index.checked_mul(8)?;
        Some(u64::from_le_bytes(
            self.0
                .get(seg)?
                .get(position..position.checked_add(8)?)?
                .try_into()
                .ok()?,
        ))
    }
    fn structure(
        &self,
        mut seg: usize,
        mut index: usize,
        layout: (usize, usize),
    ) -> Option<(usize, usize, &'a [u8])> {
        let mut tag = self.word(seg, index)?;
        let mut direct = None;
        if tag & 3 == 2 {
            let double_far = tag & 4 != 0;
            index = ((tag as u32) >> 3) as usize;
            seg = (tag >> 32) as usize;
            tag = self.word(seg, index)?;
            if double_far {
                if tag & 7 != 2 {
                    return None;
                }
                let target = tag;
                tag = self.word(seg, index.checked_add(1)?)?;
                if tag as u32 != 0 {
                    return None;
                }
                seg = (target >> 32) as usize;
                direct = Some(((target as u32) >> 3) as usize);
            }
        }
        if tag == 0 || tag & 3 != 0 {
            return None;
        }
        let words = ((tag >> 32) & 65535) as usize;
        let pointers = (tag >> 48) as usize;
        if (words, pointers) != layout {
            return None;
        }
        let start = match direct {
            Some(start) => start,
            None => index
                .checked_add(1)?
                .checked_add_signed(((tag as u32 as i32) >> 2) as isize)?,
        };
        let data_end = start.checked_add(words)?;
        let end = data_end.checked_add(pointers)?;
        let segment = self.0.get(seg)?;
        segment.get(start.checked_mul(8)?..end.checked_mul(8)?)?;
        let data = segment.get(start * 8..data_end * 8)?;
        Some((seg, data_end, data))
    }
}
fn event_data(message: &[u8], variant: u16, layout: (usize, usize)) -> Option<&[u8]> {
    let segments = Segments::read(message)?;
    let (seg, pointer, event) = segments.structure(0, 0, (2, 1))?;
    // Event.valid defaults to true, so the stored bit is inverted.
    if read16(event, 4)? != variant || bit(event, 80)? {
        return None;
    }
    Some(segments.structure(seg, pointer, layout)?.2)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fixture() -> Value {
        serde_json::from_str(include_str!("../tests/park_fixture.json")).unwrap()
    }
    fn snapshot(events: &Value) -> Value {
        json!({"sent":80.15,
            "valid":{"carState":true,"carControl":true,"selfdriveState":true},
            "alive":{"carState":true,"carControl":true,"selfdriveState":true},
            "received":{"carState":80.1,"carControl":80.07,"selfdriveState":80.05},
            "events":events
        })
    }
    fn packet(stamp: f64, body: &Value) -> Vec<u8> {
        let mut output = stamp.to_le_bytes().to_vec();
        output.extend(serde_json::to_vec(body).unwrap());
        output
    }
    #[test]
    fn independent_pinned_schema_event_variants() {
        let fixture = fixture();
        for (name, events) in fixture["cases"].as_object().unwrap() {
            assert_eq!(
                parked(&packet(100.0, &snapshot(events)), 100.09),
                matches!(name.as_str(), "park" | "multi_segment"),
                "{name}"
            );
        }
    }
    #[test]
    fn stale_future_dead_invalid_and_combined_expiration_rejected() {
        let fixture = fixture();
        let body = snapshot(&fixture["cases"]["park"]);
        for (stamp, now) in [
            (100.0, 100.25),
            (100.0, 99.99),
            (100.0, 100.16),
            (f64::NAN, 100.0),
        ] {
            assert!(!parked(&packet(stamp, &body), now));
        }
        for key in ["valid", "alive"] {
            let mut changed = body.clone();
            changed[key]["carControl"] = json!(false);
            assert!(!parked(&packet(100.0, &changed), 100.05));
        }
        for stamp in [79.9, 80.2] {
            let mut changed = body.clone();
            changed["received"]["carState"] = json!(stamp);
            assert!(!parked(&packet(100.0, &changed), 100.05));
        }
        for bad in ["@@@@", "", "AAAA"] {
            let mut changed = body.clone();
            changed["events"]["carControl"] = json!(bad);
            assert!(!parked(&packet(100.0, &changed), 100.05));
        }
    }
}
