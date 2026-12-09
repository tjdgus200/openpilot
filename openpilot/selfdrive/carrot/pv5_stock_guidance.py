"""Translate the PV5 receiver's validated native turn into a navigation instruction."""
import math
from dataclasses import dataclass

# Keys are CarState.vehicleNaviTurnInfo, not raw cluster icons.
_TURNS = {
  1: ("turn", "left", "좌회전", "Left turn", "左转"),
  2: ("turn", "right", "우회전", "Right turn", "右转"),
  3: ("fork", "left", "좌측 분기", "Left fork", "左侧分岔"),
  4: ("fork", "right", "우측 분기", "Right fork", "右侧分岔"),
  6: ("notification", "straight", "요금소", "Tollgate", "收费站"),
  7: ("turn", "uturn", "유턴", "U-turn", "掉头"),
  8: ("arrive", "straight", "목적지", "Destination", "目的地"),
  9: ("continue", "straight", "직진", "Continue straight", "直行"),
}
_SLIGHT_LEFT = ("turn", "slight left", "좌측 방향", "Slight left", "向左前方")
_EXIT_RIGHT = ("off ramp", "right", "우측 출구", "Right exit", "右侧出口")
_ENTRY_RIGHT = ("on ramp", "right", "고속도로 진입", "Highway entry", "进入高速")


@dataclass(frozen=True)
class StockTurn:
  code: int
  icon: int
  distance: float
  source_stamp: int  # native pandad CLOCK_BOOTTIME
  stamp: int  # same sample on the comma Python monotonic clock

  @classmethod
  def read(cls, state, now_boot_ns, now_mono_ns):
    if not (state.canValid and not state.canTimeout and state.vehicleNaviTurnValid):
      return None
    code, icon = state.vehicleNaviTurnInfo, state.vehicleNaviTurnDisplayType
    distance, stamp = state.vehicleNaviTurnDistance, state.vehicleNaviTurnMonoTime
    age = now_boot_ns - stamp
    if (code not in _TURNS or not math.isfinite(distance) or distance < 0
        or stamp <= 0 or not 0 <= age < 2_000_000_000 or now_mono_ns <= age):
      return None
    return cls(code, icon, distance, stamp, now_mono_ns - age)

  def continues(self, previous):
    # A countdown can restart for another junction with exactly the same icon.
    return (previous is not None and self.code == previous.code and self.icon == previous.icon
            and self.source_stamp >= previous.source_stamp and self.distance <= previous.distance)

  def populate(self, instruction, route_id, language):
    maneuver = _TURNS[self.code]
    if self.code == 1 and self.icon in (0x47, 0x0D):
      maneuver = _SLIGHT_LEFT
    elif self.icon == 0xA1:
      maneuver = _ENTRY_RIGHT
    elif self.icon in (0xA4, 0x11, 0x51, 0x93, 0x95) or (self.icon == 0x2C and self.code in (2, 4)):
      maneuver = _EXIT_RIGHT
    kind, modifier, ko, en, zh = maneuver
    instruction.maneuverPrimaryText = {"ko": ko, "zh": zh}.get(language, en)
    instruction.maneuverType = kind
    instruction.maneuverModifier = modifier
    instruction.maneuverDistance = self.distance
    instruction.allManeuvers = [dict(type=kind, modifier=modifier, distance=self.distance)]
    instruction.pv5VehicleRouteId = route_id
    instruction.pv5VehicleMonoTime = self.stamp
