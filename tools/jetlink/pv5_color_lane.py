"""Read the signalled ego boundary from UNetMultiLane on the existing road warp."""
import numpy as np
from PIL import Image

from openpilot.selfdrive.modeld.constants import ModelConstants
from pv5_lane_review import DISTANCES, HEIGHT, NEAR, WIDTH

UNKNOWN = (0, 0.)
MODEL_WIDTH, MODEL_HEIGHT = 640, 480
# The author's deployment demo maps segmentation lane IDs to these class-head rows.
LANE_IDS = (7, 5, 3, 1, 2, 4, 6, 8)


def road_rgb(packed):
  """Unpack Y00,Y10,Y01,Y11,U,V using the road model's limited-range BT.601."""
  if isinstance(packed, np.ndarray):
    if packed.dtype != np.uint8 or packed.shape != (6, HEIGHT // 2, WIDTH // 2):
      return None
    planes = packed
  elif isinstance(packed, bytes) and len(packed) == 6 * HEIGHT * WIDTH // 4:
    planes = np.frombuffer(packed, np.uint8).reshape(6, HEIGHT // 2, WIDTH // 2)
  else:
    return None
  u = planes[4].astype(np.int32) - 128
  v = planes[5].astype(np.int32) - 128
  chroma = (409 * v, -100 * u - 208 * v, 516 * u)
  rgb = np.empty((HEIGHT, WIDTH, 3), np.uint8)
  for i in range(4):
    y = 298 * (planes[i].astype(np.int32) - 16) + 128
    for channel, delta in enumerate(chroma):
      rgb[i % 2::2, i // 2::2, channel] = np.clip((y + delta) >> 8, 0, 255)
  return rgb


def project_boundary(side, line_yz, probability):
  """Project the big model's calibrated FRD line into the resized full MED image."""
  if side not in (1, 2) or not .5 <= probability <= 1.:
    return None
  coords = np.asarray(line_yz)
  if coords.shape != (33, 2) or coords.dtype.kind not in 'fiu':
    return None
  y, z = (np.interp(DISTANCES, ModelConstants.X_IDXS, column) for column in coords.T)
  if not (np.isfinite(y).all() and np.isfinite(z).all() and np.all(y[NEAR] * (-1 if side == 1 else 1) > .25)):
    return None
  # get_warp_matrix(..., bigmodel_frame=False) produces this fixed virtual camera.
  u = WIDTH / 2 + 910. * y / DISTANCES
  v = 47.6 + 910. * z / DISTANCES
  px = (u + .5) * MODEL_WIDTH / WIDTH - .5
  py = (v + .5) * MODEL_HEIGHT / HEIGHT - .5
  visible = (px >= 16) & (px < MODEL_WIDTH - 17) & (py >= 0) & (py < MODEL_HEIGHT - 1)
  if np.count_nonzero(visible & NEAR) < 3:
    return None
  return np.rint(px[visible]).astype(int), np.rint(py[visible]).astype(int), NEAR[visible]


def _probabilities(logits, axis):
  with np.errstate(over='ignore', under='ignore'):
    weights = np.exp(logits - logits.max(axis=axis, keepdims=True))
  return weights / weights.sum(axis=axis, keepdims=True)


def select_marking(outputs, side, target):
  if not isinstance(outputs, dict) or side not in (1, 2):
    return UNKNOWN
  seg = outputs.get('seg_output')
  cls = outputs.get('cls_output')
  if (not isinstance(seg, np.ndarray) or seg.shape != (1, 9, MODEL_HEIGHT, MODEL_WIDTH)
      or not isinstance(cls, np.ndarray) or cls.shape != (1, 8, 11)
      or seg.dtype != np.float32 or cls.dtype != np.float32):
    return UNKNOWN
  px, py, near = target
  offsets = np.arange(-16, 17)
  # Gather only the corridor; full-frame softmax would duplicate an 11 MB mask.
  logits = seg[0, :, py[:, None], px[:, None] + offsets]
  classes = cls[0, LANE_IDS.index(side)]
  if not (np.isfinite(logits).all() and np.isfinite(classes).all()):
    return UNKNOWN
  type_prob = _probabilities(classes, axis=0)
  kind = int(type_prob.argmax())
  if kind == 0 or type_prob[kind] < .65:
    return UNKNOWN

  seg_prob = _probabilities(logits, axis=2)
  core = np.abs(offsets) <= 5
  target_prob = seg_prob[:, :, side]
  best = target_prob[:, core].max(axis=1)
  # An unrelated boundary crossing the projected line, or a filled road-sized
  # stripe, cannot corroborate the ego-boundary classification.
  rivals = [lane for lane in LANE_IDS if lane != side]
  competing = np.any(seg_prob[:, core, :][:, :, rivals] >= .55)
  broad = np.count_nonzero(target_prob >= .55, axis=1) >= 25
  if competing or np.any((best >= .55) & broad):
    return UNKNOWN
  hit = near & (best >= .55)
  rows = np.unique(py[hit])
  if rows.size < 3 or np.ptp(rows) < 20:
    return UNKNOWN
  return kind, min(float(type_prob[kind]), float(np.median(best[hit])))


def classify_boundaries(packed_road, boundaries, forward):
  """Project requested sides and decode their classes from one shared forward pass."""
  targets = {side: target for side, line, prob in boundaries
             if (target := project_boundary(side, line, prob)) is not None}
  if not targets:
    return {}
  rgb = road_rgb(packed_road)
  if rgb is None:
    return {}
  image = Image.fromarray(rgb).resize((MODEL_WIDTH, MODEL_HEIGHT), Image.Resampling.BILINEAR)
  blob = np.asarray(image).transpose(2, 0, 1)[None].astype(np.float32, order='C')
  blob *= 1. / 255.
  outputs = forward(blob)
  return {side: select_marking(outputs, side, target) for side, target in targets.items()}


def classify_color(packed_road, side, line_yz, probability, forward):
  """Single-side API. Return the author's marking class and confidence, or (0, 0.)."""
  return classify_boundaries(packed_road, [(side, line_yz, probability)], forward).get(side, UNKNOWN)
