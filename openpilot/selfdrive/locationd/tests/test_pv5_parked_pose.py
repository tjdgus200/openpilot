from types import SimpleNamespace

from openpilot.selfdrive.locationd.locationd import ParkedPoseRecovery


def odometry(eof, epoch=0):
  return SimpleNamespace(timestampEof=eof, parkedDashcamResumeMonoTime=epoch)


def test_reset_once_after_actual_pause_even_if_first_publication_is_missed():
  recovery = ParkedPoseRecovery()
  assert not recovery.new_session(odometry(1_000_000_000))
  assert recovery.new_session(odometry(3_100_000_000, 3_000_000_000))
  assert not recovery.new_session(odometry(3_150_000_000, 3_000_000_000))
  assert not recovery.new_session(odometry(2_000_000_000))
  assert recovery.new_session(odometry(9_000_000_000, 9_000_000_000))


def test_legacy_stream_and_process_start_do_not_discard_normal_priors():
  recovery = ParkedPoseRecovery()
  assert not recovery.new_session(odometry(5_000_000_000, 1_000_000_000))
  assert not recovery.new_session(odometry(50_000_000_000))
  assert not recovery.new_session(odometry(50_010_000_000, 60_000_000_000))
  assert not recovery.pending


def test_invalid_camera_frames_do_not_hide_an_actual_odometry_gap():
  recovery = ParkedPoseRecovery()
  recovery.new_session(odometry(1_000_000_000))
  assert not recovery.new_session(odometry(1_900_000_000), valid=False)
  assert not recovery.new_session(odometry(2_550_000_000, 2_500_000_000), valid=False)
  assert not recovery.pending
  assert recovery.new_session(odometry(2_600_000_000, 2_500_000_000))
  assert not recovery.new_session(odometry(2_650_000_000, 2_500_000_000))


def test_invalid_first_marked_frame_cannot_reset_the_estimator():
  recovery = ParkedPoseRecovery()
  recovery.new_session(odometry(1_000_000_000))
  assert not recovery.new_session(odometry(4_050_000_000, 4_000_000_000), valid=False)
  assert recovery.resume_ns == 0
  assert recovery.new_session(odometry(4_100_000_000, 4_000_000_000))
  assert recovery.resume_ns == 4_000_000_000


def test_short_pedal_cycles_keep_the_existing_filter():
  recovery = ParkedPoseRecovery()
  recovery.new_session(odometry(1_000_000_000))
  assert not recovery.new_session(odometry(1_850_000_000, 1_800_000_000))
  assert not recovery.new_session(odometry(2_200_000_000, 2_150_000_000))
  assert not recovery.pending


def test_only_new_sensor_samples_and_post_resume_odometry_can_requalify():
  recovery = ParkedPoseRecovery()
  recovery.new_session(odometry(1_000_000_000))
  assert recovery.new_session(odometry(3_000_000_001, 3_000_000_000))
  assert recovery.pending == {"accelerometer", "gyroscope", "cameraOdometry"}
  for sensor in ("accelerometer", "gyroscope"):
    assert not recovery.accepts(sensor, SimpleNamespace(timestamp=2_999_999_999))
    assert recovery.accepts(sensor, SimpleNamespace(timestamp=3_000_000_000))
  assert not recovery.accepts("cameraOdometry", odometry(3_099_999_999))
  assert recovery.accepts("cameraOdometry", odometry(3_100_000_000))
