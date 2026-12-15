"""Materialize a source-only reference from a checked immutable Git revision."""
from pathlib import Path
import subprocess,sys,tarfile,io
REV="873bc6903d90d6fc15ac19b73cad327e9629eba6"
def snapshot(repo):
  dest=Path(__file__).resolve().parent/'reference'
  paths=['tools/jetlink/*.py','opendbc_repo/opendbc/car/hyundai/*.py','openpilot/selfdrive/controls/lib/pv5_lead_departure_notice.py','openpilot/selfdrive/selfdrived/pv5_lane_startup.py','openpilot/common/pv5_lane_mount.py','openpilot/cereal/*.capnp','opendbc_repo/opendbc/car/*.capnp','openpilot/selfdrive/carrot/cluster/*.py','openpilot/selfdrive/carrot/radar/*.py','opendbc_repo/opendbc/car/crc.py','openpilot/common/pv5*.py']
  paths+=['opendbc_repo/opendbc/car/radar_lead_filter.py','opendbc_repo/opendbc/dbc/generator/hyundai/hyundai_canfd_radar.py','opendbc_repo/opendbc/can/*.py']
  paths+=['opendbc_repo/opendbc/car/radar_tracks.py','openpilot/common/filter_simple.py','opendbc_repo/opendbc/car/interfaces.py']
  paths+=['openpilot/selfdrive/modeld/pv5_lane_height.py']
  files=subprocess.check_output(['git','-C',repo,'archive','--format=tar',REV,'--',*paths])
  with tarfile.open(fileobj=io.BytesIO(files)) as tf:
    for item in tf:
      if item.isfile() and item.name.endswith(('.py','.capnp')):
        path=dest/item.name
        assert path.resolve().is_relative_to(dest.resolve())
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(tf.extractfile(item).read())
  print('Snapshot',REV,'files',sum(p.is_file() for p in dest.rglob('*')))
if __name__=='__main__':snapshot(sys.argv[1])
