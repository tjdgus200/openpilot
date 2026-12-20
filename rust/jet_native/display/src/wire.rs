//! The HUD relay forwards unpacked cereal Event messages. This reader only
//! follows struct and byte-list pointers and bounds every access by segment.
pub fn base64(input: &str) -> Option<Vec<u8>> {
    fn value(byte: u8) -> Option<u8> {
        Some(match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return None,
        })
    }
    if input.len() % 4 != 0 {
        return None;
    }
    let mut output = Vec::with_capacity(input.len() / 4 * 3);
    let mut chunks = input.as_bytes().chunks_exact(4).peekable();
    while let Some(chunk) = chunks.next() {
        let [a, b, c, d] = <[u8; 4]>::try_from(chunk).ok()?;
        let (a, b) = (value(a)?, value(b)?);
        output.push((a << 2) | (b >> 4));
        match (c, d) {
            (b'=', b'=') if chunks.peek().is_none() && b & 15 == 0 => break,
            (c, b'=') if chunks.peek().is_none() => {
                let c = value(c)?;
                if c & 3 != 0 {
                    return None;
                }
                output.push((b << 4) | (c >> 2));
            }
            (c, d) => {
                let (c, d) = (value(c)?, value(d)?);
                output.extend([(b << 4) | (c >> 2), (c << 6) | d]);
            }
        }
    }
    Some(output)
}

fn read_u32(bytes: &[u8], offset: usize) -> Option<u32> {
    let data = bytes.get(offset..offset.checked_add(4)?)?;
    Some(u32::from_le_bytes(data.try_into().ok()?))
}

pub struct Message<'a> {
    segments: Vec<&'a [u8]>,
}

#[derive(Clone, Copy)]
struct Address {
    segment: usize,
    word: usize,
}

#[derive(Clone, Copy)]
struct Pointer {
    tag: u64,
    content: Address,
}

#[derive(Clone, Copy)]
pub struct Structure {
    address: Address,
    data_words: usize,
    pointer_words: usize,
}

impl<'a> Message<'a> {
    pub fn parse(bytes: &'a [u8]) -> Option<Self> {
        let count = usize::try_from(read_u32(bytes, 0)?).ok()?.checked_add(1)?;
        if count > 512 {
            return None;
        }
        let mut start = ((count + 2) & !1) * 4;
        if start > bytes.len() {
            return None;
        }
        let mut segments = Vec::with_capacity(count);
        for index in 0..count {
            let size = (read_u32(bytes, (index + 1) * 4)? as usize).checked_mul(8)?;
            let end = start.checked_add(size)?;
            segments.push(bytes.get(start..end)?);
            start = end;
        }
        (start == bytes.len()).then_some(Self { segments })
    }

    fn bytes(&self, address: Address, count: usize) -> Option<&'a [u8]> {
        let start = address.word.checked_mul(8)?;
        self.segments
            .get(address.segment)?
            .get(start..start.checked_add(count)?)
    }

    fn word(&self, address: Address) -> Option<u64> {
        Some(u64::from_le_bytes(self.bytes(address, 8)?.try_into().ok()?))
    }

    fn pointer(&self, mut address: Address) -> Option<Pointer> {
        for _ in 0..8 {
            let tag = self.word(address)?;
            if tag == 0 {
                return None;
            }
            if tag & 3 != 2 {
                let shift = ((tag as u32 as i32) >> 2) as isize;
                let word = address.word.checked_add(1)?.checked_add_signed(shift)?;
                return Some(Pointer {
                    tag,
                    content: Address { word, ..address },
                });
            }
            address = Address {
                segment: (tag >> 32) as usize,
                word: ((tag as u32) >> 3) as usize,
            };
            if tag & 4 != 0 {
                let far = self.word(address)?;
                let tag = self.word(Address {
                    word: address.word + 1,
                    ..address
                })?;
                if far & 7 != 2 || tag as u32 > 1 {
                    return None;
                }
                return Some(Pointer {
                    tag,
                    content: Address {
                        segment: (far >> 32) as usize,
                        word: ((far as u32) >> 3) as usize,
                    },
                });
            }
        }
        None
    }

    fn structure(&self, address: Address) -> Option<Structure> {
        let Pointer { tag, content } = self.pointer(address)?;
        if tag & 3 != 0 {
            return None;
        }
        let data_words = ((tag >> 32) & 0xffff) as usize;
        let pointer_words = (tag >> 48) as usize;
        self.bytes(content, (data_words + pointer_words) * 8)?;
        Some(Structure {
            address: content,
            data_words,
            pointer_words,
        })
    }

    fn slot(&self, parent: Structure, slot: usize) -> Option<Address> {
        (slot < parent.pointer_words).then_some(Address {
            word: parent.address.word + parent.data_words + slot,
            ..parent.address
        })
    }

    pub fn nested(&self, parent: Structure, slot: usize) -> Option<Structure> {
        self.structure(self.slot(parent, slot)?)
    }

    pub fn data(&self, item: Structure) -> &'a [u8] {
        // A Structure can only be constructed after validating these bounds.
        self.bytes(item.address, item.data_words * 8)
            .unwrap_or_default()
    }

    pub fn text(&self, parent: Structure, slot: usize) -> Option<&'a str> {
        let address = self.slot(parent, slot)?;
        if self.word(address)? == 0 {
            return Some("");
        }
        let Pointer { tag, content } = self.pointer(address)?;
        if tag & 3 != 1 || (tag >> 32) & 7 != 2 {
            return None;
        }
        let bytes = self.bytes(content, (tag >> 35) as usize)?;
        let decoded = std::str::from_utf8(bytes.strip_suffix(&[0])?).ok()?;
        (!decoded.contains('\0')).then_some(decoded)
    }

    pub fn floats(&self, parent: Structure, slot: usize, max: usize) -> Option<Vec<f32>> {
        let Pointer { tag, content } = self.pointer(self.slot(parent, slot)?)?;
        if tag & 3 != 1 || (tag >> 32) & 7 != 4 {
            return None;
        }
        let length = (tag >> 35) as usize;
        if length > max {
            return None;
        }
        let values = self
            .bytes(content, length * 4)?
            .chunks_exact(4)
            .map(|b| f32::from_le_bytes(b.try_into().expect("four bytes")))
            .collect::<Vec<_>>();
        values.iter().all(|v| v.is_finite()).then_some(values)
    }

    // Event.carrotNaviMedia has discriminant 107 in the pinned log schema.
    pub(crate) fn media_payload(&self) -> Option<Structure> {
        let event = self.structure(Address {
            segment: 0,
            word: 0,
        })?;
        let mono = u64::from_le_bytes(self.data(event).get(..8)?.try_into().ok()?);
        self.payload(107, mono)
    }
    pub fn payload(&self, discriminant: u16, timestamp: u64) -> Option<Structure> {
        let root = self.structure(Address {
            segment: 0,
            word: 0,
        })?;
        let data = self.data(root);
        let mono = u64::from_le_bytes(data.get(..8)?.try_into().ok()?);
        // Event.valid defaults to true, so wire bit 80 set means invalid.
        if u16_slot(data, 4) != Some(discriminant)
            || bit(data, 80)
            || mono != timestamp
            || mono == 0
        {
            return None;
        }
        self.nested(root, 0)
    }
}

pub fn u16_slot(data: &[u8], slot: usize) -> Option<u16> {
    let start = slot.checked_mul(2)?;
    Some(u16::from_le_bytes(
        data.get(start..start + 2)?.try_into().ok()?,
    ))
}

pub fn u32_slot(data: &[u8], slot: usize) -> Option<u32> {
    read_u32(data, slot.checked_mul(4)?)
}

pub fn float_slot(data: &[u8], slot: usize) -> Option<f32> {
    let value = f32::from_bits(u32_slot(data, slot)?);
    value.is_finite().then_some(value)
}

pub fn bit(data: &[u8], offset: usize) -> bool {
    data.get(offset / 8)
        .is_some_and(|byte| *byte & (1 << (offset % 8)) != 0)
}
