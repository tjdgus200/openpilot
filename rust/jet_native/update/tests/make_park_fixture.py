"""Generate synthetic test vectors using the reference checkout's Cap'n Proto schemas."""
import base64
import hashlib
import json
import sys
from pathlib import Path

import capnp

root = Path(sys.argv[1])
cereal = root / "openpilot/cereal"
car_file = root / "opendbc_repo/opendbc/car/car.capnp"
log_file = cereal / "log.capnp"
imports = [str(cereal), str(car_file.parent)]
log = capnp.load(str(log_file), imports=imports)
car = capnp.load(str(car_file), imports=imports)

def schema_info(schema, names):
  node = schema.node.struct
  return {
    "data_words": node.dataWordCount,
    "pointer_words": node.pointerCount,
    "discriminant_offset_u16": node.discriminantOffset,
    "fields": {
      name: {"offset": schema.fields[name].proto.slot.offset, "discriminant": schema.fields[name].proto.discriminantValue}
      for name in names
    },
  }

types = {"carState": car.CarState, "carControl": car.CarControl, "selfdriveState": log.SelfdriveState}

def event(name, bits, *, num_first_segment_words=None, valid=True):
  options = {} if num_first_segment_words is None else {"num_first_segment_words": num_first_segment_words}
  msg = log.Event.new_message(**options)
  msg.valid = valid
  part = msg.init(name)
  for key, value in bits.items():
    setattr(part, key, value)
  return base64.b64encode(msg.to_bytes()).decode("ascii")

parked = {"canValid": True, "canTimeout": False, "vEgoRaw": 0, "gearShifter": "park"}
positive = {"carState": event("carState", parked),
            "carControl": event("carControl", {"enabled": False}),
            "selfdriveState": event("selfdriveState", {"active": False})}
cases = {
  "park": positive,
  "multi_segment": {key: event(key, parked if key == "carState" else {}, num_first_segment_words=1) for key in types},
  "reverse": dict(positive, carState=event("carState", dict(parked, gearShifter="reverse"))),
  "timeout": dict(positive, carState=event("carState", dict(parked, canTimeout=True))),
  "invalid_can": dict(positive, carState=event("carState", dict(parked, canValid=False))),
  "moving": dict(positive, carState=event("carState", dict(parked, vEgoRaw=0.1))),
  "nan_speed": dict(positive, carState=event("carState", dict(parked, vEgoRaw=float("nan")))),
  "active_controls": dict(positive, carControl=event("carControl", {"enabled": True})),
  "active_selfdrive": dict(positive, selfdriveState=event("selfdriveState", {"active": True})),
  "wrong_union": dict(positive, carControl=positive["selfdriveState"]),
  "invalid_event": dict(positive, carControl=event("carControl", {}, valid=False)),
}
data = {
  "sources": {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in [log_file, car_file]},
  "event": schema_info(log.Event.schema, ["valid", *types]),
  "car_state": schema_info(car.CarState.schema, parked),
  "car_control": schema_info(car.CarControl.schema, ["enabled"]),
  "selfdrive_state": schema_info(log.SelfdriveState.schema, ["active"]),
  "gear_park": car.CarState.GearShifter.schema.enumerants["park"],
  "cases": cases,
}
Path(sys.argv[2]).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
