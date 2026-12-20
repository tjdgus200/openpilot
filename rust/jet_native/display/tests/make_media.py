"""Generate a synthetic navigation media event for the offline fragment test."""
from pathlib import Path
import sys
import capnp
root = Path(sys.argv[1])
schema = root / "openpilot/cereal"
log = capnp.load(str(schema / "log.capnp"), imports=[str(schema), str(root / "opendbc_repo/opendbc/car")])
print(log.Event.schema.fields["carrotNaviMedia"].proto.discriminantValue)
event = log.Event.new_message()
event.logMonoTime = 100_000_000_000
e = event.init("carrotNaviMedia")
e.sessionId = "synthetic"
e.name = "example"
e.kind = "render"
e.sequence = 13
e.present = True
e.messageType = 3
e.flags = 1
e.payload = bytes(range(256))
for name in ("sequence", "messageType", "flags", "present"):
    print(name, e.schema.fields[name].proto.slot.offset)
Path(sys.argv[2]).write_bytes(event.to_bytes())
