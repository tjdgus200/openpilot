"""Generate packet fixtures using the pinned JetLink Python implementation."""
import json
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])

from jetlink import protocol as p
from jetlink import request_chunks as c
from jetlink.transport.base import Message


def wire(kind, sequence, body=b"", flags=0):
    return p.pack_header(kind, sequence, len(body), flags) + body


def hx(data):
    return data.hex()


frame = p.pack_infer_req(42, p.Flag.RESET_QUEUES | p.Flag.WANT_STATE) + b"\x01\x02\x03\x04"
transport_packets = c.packets(p.Msg.INFER_REQ, 11, [frame])
envelope = transport_packets[0]
_, _, kind, seq, flags, length, _ = p.unpack_header(envelope)
assembled = c.Receiver().accept(Message(kind, seq, flags, memoryview(envelope)[32 : 32 + length]), 10)
assert bytes(assembled.payload) == frame

# Distinct images verify that repeated prefixes and a duplicate full request are not inferred twice.
large = p.pack_infer_req(77, p.Flag.RESET_QUEUES) + b"A" * (c.DATA_BYTES + 12)
parts = c.packets(p.Msg.INFER_REQ, 17, [large])
parts_data = [packet[32:32 + p.unpack_header(packet)[5]] for packet in parts]
receiver = c.Receiver()
assert receiver.accept(Message(c.MESSAGE, 17, 0, memoryview(parts_data[0])), 16) is None
assert receiver.accept(Message(c.MESSAGE, 17, 0, memoryview(parts_data[0])), 16) is None
assert bytes(receiver.accept(Message(c.MESSAGE, 17, 0, memoryview(parts_data[1])), 16).payload) == large
assert receiver.accept(Message(c.MESSAGE, 17, 0, memoryview(parts_data[1])), 17) is None

result = {
    "ping": hx(wire(p.Msg.PING, 5)),
    "pong": hx(wire(p.Msg.PONG, 5)),
    "not_ready": hx(p.pack_infer_resp(0, p.Status.NOT_READY, 0, 0, 0)),
    "bad_shape": hx(p.pack_infer_resp(0, p.Status.BAD_SHAPE, 0, 0, 0)),
    "frame": hx(frame),
    "envelope": hx(envelope[:32 + length]),
    "gadget_align": p.GADGET_TX_ALIGN,
    "chunk_data_size": c.DATA_BYTES,
    "large_envelope_headers": [hx(payload[:c.HEADER.size]) for payload in parts_data],
    "inference_prefix": hx(p.pack_infer_resp(42, p.Status.OK, 100, 20, 0)[:16]),
    "response_pad_header": hx(p.pack_header(p.Msg.INFER_RESP, 11, 992, p.Flag.PADDED)),
}

Path(__file__).with_name("python_wire.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
