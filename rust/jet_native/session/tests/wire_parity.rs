use jet_session::{
    engine_status, Backend, EngineRequest, Framing, InferStatus, Inference, InferenceResult,
    Packet, Session,
};
use serde_json::{json, Value};
use std::io::{self, Cursor, Read, Write};

#[derive(Default)]
struct CountingEngine {
    model: Option<EngineRequest>,
    calls: usize,
    resets: usize,
    disconnects: usize,
    output_len: usize,
    spec: Value,
    nonfinite_tail: bool,
}

impl Backend for CountingEngine {
    fn describe(&self) -> Value {
        json!({"backend":"trt","runtime_version":"fixture"})
    }

    fn loaded(&self) -> Option<&EngineRequest> {
        self.model.as_ref()
    }

    fn select(&mut self, request: &EngineRequest) -> Value {
        self.model = Some(request.clone());
        let mut state = engine_status("ready", &request.sha256, "");
        state["spec"] = self.spec.clone();
        state
    }

    fn infer(&mut self, input: Inference<'_>) -> Result<InferenceResult, InferStatus> {
        if input.bytes.is_empty() {
            return Err(InferStatus::BadShape);
        }
        self.resets += usize::from(input.flags & 1 != 0);
        self.calls += 1;
        let mut output = vec![1.0; self.output_len.max(1)];
        if self.nonfinite_tail {
            *output.last_mut().unwrap() = f32::NAN;
        }
        Ok(InferenceResult {
            output,
            gpu_us: 100,
            queue_us: 20,
        })
    }

    fn reset(&mut self) {
        self.resets += 1;
    }

    fn disconnect(&mut self) {
        self.disconnects += 1;
    }
}

fn fixture() -> Value {
    serde_json::from_str(include_str!("python_wire.json")).unwrap()
}

fn hex(value: &Value) -> Vec<u8> {
    value
        .as_str()
        .unwrap()
        .as_bytes()
        .chunks_exact(2)
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}

fn select() -> Packet {
    Packet::json(
        3,
        2,
        &json!({"sha256": "a".repeat(64), "nbytes": 0, "frame_skip":4}),
    )
}

fn packet_bytes(packet: Packet, aligned: bool) -> Vec<u8> {
    let mut result = Vec::new();
    result.extend(b"JLNK");
    result.extend(2u16.to_le_bytes());
    result.extend(packet.kind.to_le_bytes());
    result.extend(packet.seq.to_le_bytes());
    result.extend(packet.flags.to_le_bytes());
    result.extend((packet.payload.len() as u32).to_le_bytes());
    result.extend([0; 12]);
    result.extend(packet.payload);
    if aligned {
        result.resize(result.len().next_multiple_of(16384), 0);
    }
    result
}

struct Link {
    input: Cursor<Vec<u8>>,
    output: Vec<u8>,
    usb: bool,
}

impl Read for Link {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if self.usb {
            assert_eq!(buffer.len() % 1024, 0);
        }
        let limit = if self.usb {
            buffer.len()
        } else {
            buffer.len().min(7)
        };
        let count = self.input.read(&mut buffer[..limit])?;
        if count == 0 && self.usb {
            return Err(io::ErrorKind::NotConnected.into());
        }
        Ok(count)
    }
}

impl Write for Link {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.output.extend(buffer);
        Ok(buffer.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn replies(wire: &[u8]) -> Vec<Packet> {
    let mut packets = Vec::new();
    let mut offset = 0;
    while offset < wire.len() {
        let hdr = &wire[offset..offset + 32];
        assert_eq!(&hdr[..4], b"JLNK");
        let kind = u16::from_le_bytes(hdr[6..8].try_into().unwrap());
        let seq = u32::from_le_bytes(hdr[8..12].try_into().unwrap());
        let flags = u32::from_le_bytes(hdr[12..16].try_into().unwrap());
        let length = u32::from_le_bytes(hdr[16..20].try_into().unwrap()) as usize;
        let payload = wire[offset + 32..offset + 32 + length].to_vec();
        packets.push(Packet::new(kind, seq, flags, payload));
        offset += 32 + length + usize::from(flags & 128 != 0);
    }
    packets
}

#[test]
fn python_ping_through_fragmented_stream() {
    let f = fixture();
    let mut session = Session::new(CountingEngine::default());
    let mut link = Link {
        input: Cursor::new(hex(&f["ping"])),
        output: Vec::new(),
        usb: false,
    };
    session.serve(&mut link, Framing::Stream).unwrap();
    assert_eq!(link.output, hex(&f["pong"]));
    assert_eq!(session.backend().disconnects, 1);
}

#[test]
fn hello_handover_preserves_engine_but_requires_new_selection() {
    let mut session = Session::new(CountingEngine::default());
    let hello = Packet::json(1, 1, &json!({"client":{"name":"comma"}}));
    session.handle_packet(&hello).unwrap();
    session.handle_packet(&select()).unwrap();
    let infer = Packet::new(8, 3, 0, hex(&fixture()["frame"]));
    assert_eq!(session.handle_packet(&infer).unwrap().unwrap().kind, 9);
    assert!(session.handle_packet(&infer).unwrap().is_none());
    assert_eq!(session.backend().calls, 1);
    assert_eq!(session.backend().resets, 1);
    let response = session.handle_packet(&hello).unwrap().unwrap();
    let value: Value = serde_json::from_slice(&response.payload).unwrap();
    assert_eq!(value["loaded"], "a".repeat(64));
    assert_eq!(value["frames_served"], 0);
    assert_eq!(value["trt_version"], "fixture");
    assert_eq!(
        session.handle_packet(&infer).unwrap().unwrap().payload,
        hex(&fixture()["not_ready"])
    );
}

#[test]
fn usb_round_trip_matches_python_chunk_and_padding() {
    let f = fixture();
    let alignment = f["gadget_align"].as_u64().unwrap() as usize;
    let mut bytes = packet_bytes(Packet::json(1, 1, &json!({})), true);
    bytes.extend(packet_bytes(select(), true));
    let mut envelope = hex(&f["envelope"]);
    envelope.resize(envelope.len().next_multiple_of(alignment), 0);
    bytes.extend(&envelope);
    bytes.extend(&envelope);
    let mut link = Link {
        input: Cursor::new(bytes),
        output: Vec::new(),
        usb: true,
    };
    let mut session = Session::new(CountingEngine {
        output_len: 243,
        ..Default::default()
    });
    let result = session.serve(&mut link, Framing::UsbHost);
    assert_eq!(result.unwrap_err().kind(), io::ErrorKind::NotConnected);
    let packets = replies(&link.output);
    assert_eq!(
        packets.iter().map(|p| p.kind).collect::<Vec<_>>(),
        [2, 4, 9]
    );
    let hello: Value = serde_json::from_slice(&packets[0].payload).unwrap();
    assert_eq!(
        hello["carrot_request_chunks_v1"],
        json!({"version":1,"wire_bytes":32768,"max_bytes":1048576})
    );
    assert_eq!(&packets[2].payload[..16], hex(&f["inference_prefix"]));
    assert_eq!(session.backend().calls, 1);
    assert_eq!(session.backend().disconnects, 1);
    // 20 byte inference status + 970B equivalent outputs/state completes one
    // USB packet before the sender's one terminating pad byte.
    assert_eq!(packets[2].payload.len(), 992 + 2);
    assert_eq!(packets[2].flags, 0);
}

#[test]
fn output_ending_on_usb_packet_sets_python_pad_rule() {
    let f = fixture();
    let mut bytes = packet_bytes(select(), true);
    let mut frame = hex(&f["frame"]);
    frame[4] = 1; // reset, omit the two-byte state JSON
    bytes.extend(packet_bytes(Packet::new(8, 11, 0, frame), true));
    let mut link = Link {
        input: Cursor::new(bytes),
        output: Vec::new(),
        usb: true,
    };
    let mut session = Session::new(CountingEngine {
        output_len: 243,
        ..Default::default()
    });
    let _ = session.serve(&mut link, Framing::UsbHost);
    let first = replies(&link.output)[0].payload.len() + 32;
    assert_eq!(
        &link.output[first..first + 32],
        hex(&f["response_pad_header"])
    );
    assert_eq!(link.output.last(), Some(&0));
}

#[test]
fn python_multichunk_replay_and_crc_failure() {
    let f = fixture();
    let size = f["chunk_data_size"].as_u64().unwrap() as usize;
    let mut first = hex(&f["large_envelope_headers"][0]);
    first.extend(77u32.to_le_bytes());
    first.extend(1u32.to_le_bytes());
    first.resize(16 + size, b'A');
    let mut last = hex(&f["large_envelope_headers"][1]);
    last.resize(16 + 20, b'A');
    let chunk = Packet::new(0x4020, 17, 0, first);
    let complete = Packet::new(0x4020, 17, 0, last);
    let mut session = Session::new(CountingEngine::default());
    session.handle_packet(&select()).unwrap();
    assert!(session.handle_packet(&chunk).unwrap().is_none());
    assert!(session.handle_packet(&chunk).unwrap().is_none());
    assert_eq!(session.handle_packet(&complete).unwrap().unwrap().kind, 9);
    assert!(session.handle_packet(&complete).unwrap().is_none());
    assert_eq!(session.backend().calls, 1);

    let new_seq = Packet::new(0x4020, 18, 0, chunk.payload);
    let mut corrupt = Packet::new(0x4020, 18, 0, complete.payload);
    *corrupt.payload.last_mut().unwrap() = b'B';
    assert!(session.handle_packet(&new_seq).unwrap().is_none());
    assert_eq!(
        session.handle_packet(&corrupt).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    assert_eq!(session.backend().calls, 1);
}

#[test]
fn invalid_layout_is_rejected_before_reset() {
    let mut session = Session::new(CountingEngine::default());
    session.handle_packet(&select()).unwrap();
    let request = Packet::new(8, 4, 0, vec![0; 7]);
    let response = session.handle_packet(&request).unwrap().unwrap();
    assert_eq!(response.payload, hex(&fixture()["bad_shape"]));
    assert_eq!(session.backend().calls, 0);
    assert_eq!(session.backend().resets, 0);
}

#[test]
fn malformed_or_oversized_header_aborts_without_backend_access() {
    let mut session = Session::new(CountingEngine::default());
    let mut bytes = hex(&fixture()["ping"]);
    bytes[16..20].copy_from_slice(&(16u32 * 1024 * 1024 + 1).to_le_bytes());
    let mut link = Link {
        input: Cursor::new(bytes),
        output: Vec::new(),
        usb: false,
    };
    assert_eq!(
        session
            .serve(&mut link, Framing::Stream)
            .unwrap_err()
            .kind(),
        io::ErrorKind::InvalidData
    );
    assert_eq!(session.backend().calls, 0);
    assert_eq!(session.backend().disconnects, 1);
}

#[test]
fn usb_mid_message_timeout_retains_bytes_and_errors_latch_wire() {
    use jet_session::Wire;

    struct TimeoutRead {
        input: Cursor<Vec<u8>>,
        stage: u8,
    }

    impl Read for TimeoutRead {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            self.stage += 1;
            match self.stage {
                1 => self.input.read(&mut buffer[..13]),
                2 | 4 => Err(io::ErrorKind::TimedOut.into()),
                3 => self.input.read(&mut buffer[..1011]),
                5 => self.input.read(buffer),
                _ => Err(io::ErrorKind::NotConnected.into()),
            }
        }
    }

    let payload = vec![0x5a; 1025];
    let fixture = packet_bytes(Packet::new(8, 17, 0, payload.clone()), true);
    let mut transport = TimeoutRead {
        input: Cursor::new(fixture),
        stage: 0,
    };
    let mut wire = Wire::new(Framing::UsbHost);
    let mut packet = Packet::default();
    assert!(wire.read(&mut transport, &mut packet).unwrap());
    assert_eq!(packet, Packet::new(8, 17, 0, payload));
    assert_eq!(
        wire.read(&mut transport, &mut packet).unwrap_err().kind(),
        io::ErrorKind::NotConnected
    );
    assert_eq!(
        wire.read(&mut transport, &mut packet).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    assert_eq!(transport.stage, 6);
}

#[test]
fn pinned_projected_wire_result_checks_full_vector_and_nbytes() {
    let spec: Value = serde_json::from_str(include_str!("n16-kr-v8.json")).unwrap();
    let model = &spec["sha256"];
    let key = "carrot_n16_kr_v8_driving_output_v1";
    let descriptor = json!({
        "schema": 1, "model_sha256": model,
        "spec_sha256": "3be7977c36fc4071b7cc8fe8c091cd83935582d43fd6284d64fd92e9ed4abf4f",
        "dtype": "float32-le", "start": 0, "count": 2066, "full_count": 18580
    });
    let mut client = json!({"client":{}});
    client["client"][key] = descriptor.clone();

    let mut session = Session::new(CountingEngine {
        output_len: 18580,
        spec: spec.clone(),
        ..Default::default()
    });
    let hello = session
        .handle_packet(&Packet::json(1, 1, &client))
        .unwrap()
        .unwrap();
    let hello: Value = serde_json::from_slice(&hello.payload).unwrap();
    assert_eq!(hello[key], descriptor);
    let mut request = json!({"sha256":model, "nbytes":1, "frame_skip":4});
    let response = session
        .handle_packet(&Packet::json(3, 2, &request))
        .unwrap()
        .unwrap();
    let response: Value = serde_json::from_slice(&response.payload).unwrap();
    assert_eq!(response["state"], "failed");

    let mut raw = hex(&fixture()["frame"]);
    raw[4] = 32;
    let skipped = session
        .handle_packet(&Packet::new(8, 3, 0, raw.clone()))
        .unwrap()
        .unwrap();
    assert_eq!(skipped.payload, hex(&fixture()["not_ready"]));

    request["nbytes"] = spec["nbytes"].clone();
    session
        .handle_packet(&Packet::json(3, 4, &request))
        .unwrap();
    let projected = session
        .handle_packet(&Packet::new(8, 5, 0, raw.clone()))
        .unwrap()
        .unwrap();
    assert_eq!(
        (projected.flags, projected.payload.len()),
        (32, 20 + 2066 * 4)
    );

    session.backend_mut().nonfinite_tail = true;
    let nonfinite = session
        .handle_packet(&Packet::new(8, 6, 0, raw))
        .unwrap()
        .unwrap();
    assert_eq!(
        (nonfinite.flags, nonfinite.payload.len()),
        (0, 20 + 18580 * 4)
    );
    assert_eq!(
        u32::from_le_bytes(nonfinite.payload[4..8].try_into().unwrap()),
        4
    );
    assert_eq!(session.backend().resets, 1);
}
