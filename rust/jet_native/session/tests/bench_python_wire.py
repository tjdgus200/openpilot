"""Windows in-memory protocol-2 USB framing baseline, with no libusb or inference."""
import json
import statistics
import sys
import time

sys.path.insert(0, sys.argv[1])
from jetlink import protocol as p
from jetlink.transport.base import StreamTransport

COUNT = 2000
payload = bytes(655612)
request = p.pack_header(8, 7, len(payload)) + payload
request += bytes(-len(request) % p.GADGET_TX_ALIGN)
reply = bytes(74340)


class UsbMemory(StreamTransport):
    packet_size = 1024
    read_chunk = 256 * 1024
    rx_align = p.GADGET_TX_ALIGN
    read_slack = 1024

    def __init__(self):
        super().__init__(rx_size=2 << 20)
        self.input = memoryview(request)
        self.pos = 0
        self.output = bytearray(32 + len(reply) + 1)

    def _read_into(self, dest, timeout):
        size = min(self._clamp_read(dest), len(self.input) - self.pos)
        dest[:size] = self.input[self.pos:self.pos + size]
        self.pos += size
        return size

    def _write(self, buffers):
        pos = 0
        for view in buffers:
            self.output[pos:pos + len(view)] = view
            pos += len(view)
        return pos

    def close(self):
        pass


def sample(link):
    link.pos = 0
    request = link.recv()
    assert request.seq == 7 and len(request.payload) == len(payload)
    link.send(9, 7, (reply,))


link = UsbMemory()
for i in range(100):
    sample(link)
rounds = []
for i in range(5):
    start = time.perf_counter_ns()
    for j in range(COUNT):
        sample(link)
    rounds.append((time.perf_counter_ns() - start) / COUNT / 1000)
assert p.unpack_header(link.output) == (p.MAGIC, 2, 9, 7, 0, len(reply), 0)
print(json.dumps({"frames_per_round": COUNT, "median_us": statistics.median(rounds), "rounds_us": rounds}))
