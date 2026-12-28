"""CPU-rendered USB diagnosis, independent of comma packets, model and Xorg."""
from io import BytesIO
import math
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'openpilot/selfdrive/carrot/cluster'))
from boot_status import boot_progress, collect
from display_owner import hud_requested, panel_owner
from cluster_system_monitor import SystemStatsSampler


def resource_text(status):
  def metric(key, low, high, unit):
    value = status.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
      return '--' + unit
    return f'{value:.1f}' + unit
  return ' | '.join((metric('temp_c', -20, 150, ' C'),
                     'CPU ' + metric('cpu_percent', 0, 100, '%'),
                     'MEM ' + metric('memory_percent', 0, 100, '%'),
                     'PWR ' + metric('power_w', 0, 200, ' W')))


def lines(status):
  units = status.get('units', {})
  failed = [name for name, value in units.items() if value.get('ActiveState') == 'failed']
  stage = status.get('stage', {})
  storage = status.get('storage', {}).get('state', 'waiting')
  update = status.get('update', {})
  phase = update.get('state', 'waiting')
  phases = {'checking': '콤마 확인 대기', 'checking_usb': 'USB 패키지 확인', 'transferring': 'USB 전송 중',
            'downloading': '다운로드 중', 'verifying': '파일 무결성 검증 중', 'installing': '설치 적용 중',
            'waiting_internet': '인터넷 연결 대기', 'waiting_park': '내부 모델 / P단 승인 대기',
            'waiting_comma_reboot': '업데이트 완료 · 콤마 재부팅 대기',
            'ready': 'USB 승인 완료 · 모델 준비 대기',
            'failed': '업데이트 실패 · 이전 버전 보존', 'waiting': '상태 수신 대기'}
  progress = update.get('fraction')
  phase_text = phases.get(phase, phases['waiting'])
  if type(progress) in (int, float) and 0 <= progress <= 1:
    phase_text += f' {progress:.0%}'
  error = bool(failed or stage.get('error') or storage == 'base-recovery' or phase == 'failed')
  title = ('부팅 상태를 확인해 주세요', 'BOOT NEEDS ATTENTION') if error else ('젯링크 준비 중', 'JETLINK STARTING / WAITING')
  rows = [
    ('시스템 보호', 'SYSTEM STORAGE', storage),
    ('부팅 단계', 'BOOT STAGE', stage.get('stage', 'starting')),
    ('무선 네트워크', 'WI-FI', str(status.get('wifi', 'waiting'))),
    ('접속 주소', 'IP ADDRESS', ' / '.join(status.get('addresses', [])) or 'Waiting for network'),
    ('원격 접속', 'SSH', units.get('ssh', {}).get('ActiveState', 'waiting')),
    ('콤마 USB 서비스', 'COMMA USB SERVICE', units.get('carrot-jetlink', {}).get('ActiveState', 'waiting')),
    ('업데이트 단계', 'UPDATE PHASE', phase_text),
    ('선택된 호스트 모델', 'HOST MODEL', status.get('model', '--')),
    ('DATA 여유 / 전체', 'STORAGE FREE / TOTAL', status.get('storage_free', '--')),
  ]
  reasons = {'validation_failed': '설치 / 실행 검사 실패 · 이전 버전 보존',
             'authentication': '업데이트 인증 확인 실패', 'storage': '저장 공간 / 보호 상태 확인 필요',
             'network': '다운로드 연결 대기', 'update_failed': '업데이트 오류 · 이전 버전 보존'}
  failure_stages = {'checking_usb': 'USB 수신기 확인', 'checking_files': '준비 파일 검사',
                    'downloading': '파일 다운로드', 'transferring': 'USB 전송',
                    'verifying': '파일 검증', 'installing': '설치 적용'}
  failure_reasons = {
    'services_busy': '관련 서비스가 사용 중', 'probe_failed': '실행 검증 실패',
    'probe_timeout': '실행 검증 시간 초과', 'probe_killed': '실행 검증이 종료됨',
    'storage': '저장 공간 또는 보호 상태 문제', 'authentication': '업데이트 인증 실패',
    'bundle': '업데이트 패키지 확인 실패', 'runtime': 'Jetson 런타임 호환성 실패',
    'interrupted': '업데이트가 중단됨', 'rollback': '새 버전 적용 실패, 이전 버전 복구',
    'activation': '새 버전 활성화 실패', 'unknown': '원인을 확인할 수 없음',
  }
  probe_steps = {'import': '모듈 불러오기', 'model': '모델 확인', 'engine': '엔진 준비',
                 'inference': '추론 실행', 'output': '출력 확인', 'hud': 'HUD 시작 검사',
                 'runtime': '런타임 확인', 'unknown': '검증 단계 미상'}
  detail = ''
  if update.get('state') == 'failed':
    parts = []
    failure_stage = failure_stages.get(update.get('failure_stage'))
    failure_reason = failure_reasons.get(update.get('failure_reason'))
    if failure_stage:
      parts.append(failure_stage)
    if failure_reason:
      parts.append(failure_reason)
    elif update.get('reason') in reasons:
      parts.append(reasons[update['reason']])
    probe_step = probe_steps.get(update.get('probe_step'))
    if probe_step:
      parts.append(probe_step)
    probe_exit = update.get('probe_exit')
    if type(probe_exit) is int and -127 <= probe_exit <= 255:
      parts.append(f'종료 코드 {probe_exit}')
    detail = ' · '.join(parts)
  detail = detail or reasons.get(update.get('reason'), '') or ', '.join(failed[:3]) or stage.get('error', '')
  return title, rows, detail, error


def render(status, root=ROOT, size=(1920, 462)):
  from PIL import Image, ImageDraw, ImageFont
  image = Image.new('RGB', size, '#000000')
  draw = ImageDraw.Draw(image)
  font_path = root / 'openpilot/selfdrive/assets/fonts/KaiGenGothicKR-Bold.ttf'
  def font(n):
    return ImageFont.truetype(str(font_path), n)
  title, rows, detail, error = lines(status)
  accent = '#ff8876' if error else '#65d7bb'
  draw.rectangle((0, 0, 12, size[1]), fill=accent)
  draw.rounded_rectangle((26, 10, 768, 94), radius=14, fill='#201612' if error else '#10221f')
  draw.text((42, 17), title[0], font=font(36), fill='white')
  draw.text((44, 64), title[1] if error else rows[6][2], font=font(18), fill=accent)
  # The diagnostic process has no CAN input. USB service startup alone does
  # not establish vehicle telemetry and does not clear this waiting label.
  draw.text((514, 34), 'CAN 데이터 대기', font=font(27), fill=accent)
  status_font = font(22)
  metrics = resource_text(status)
  metrics_x = size[0] - 40 - draw.textlength(metrics, font=status_font)
  uptime = f"BOOT +{status.get('uptime', 0)}s"
  draw.text((metrics_x - 35 - draw.textlength(uptime, font=status_font), 34),
            uptime, font=status_font, fill='#97a9bc')
  draw.text((metrics_x, 34), metrics, font=status_font, fill=accent)
  for index, (ko, en, value) in enumerate(rows):
    x, y = 40 + (index % 3) * 625, 103 + (index // 3) * 88
    draw.text((x, y), ko, font=font(23), fill='#dce7f1')
    draw.text((x, y+27), en, font=font(13), fill='#8198ae')
    value_font = font(21)
    value = str(value)
    while value and draw.textlength(value, font=value_font) > 585:
      value = value[:-4] + '...' if len(value) > 4 else ''
    draw.text((x, y+47), value, font=value_font, fill=accent)
  footer = detail or '콤마 연결과 계기판 화면 준비를 기다립니다'
  draw.text((40, 373), footer[:105], font=font(22), fill=accent)
  draw.text((40, 410), 'Waiting for comma / dashboard. This is a status screen, not driving guidance.',
            font=font(17), fill='#97a9bc')
  return image


def panel_frame(frame):
  from PIL import Image
  # Match cluster_renderer portrait_upload's render/readback transform.
  return frame.transpose(Image.Transpose.ROTATE_270)


def main():
  import cluster_usb_display as usb
  import openpilot.common.usbgpu_bus_lock as bus
  # RAM path exists even if the storage setup failed before mounting /tmp.
  bus.USBGPU_BUS_LOCK_PATH = '/run/carrot-jetlink-display/usb.lock'
  usb._set_cluster_hud_connected = lambda value: None
  usb._usbgpu_reset_protected = lambda: True  # Diagnostics never reset the shared USB path.
  class Panel(usb.TuringUsbDisplay):
    def close(self):
      # Preserve the last diagnostic image until the HUD sends its first frame.
      self._disconnected = True
      super().close()
  # One existing low-rate /proc sampler for this process, including USB retries.
  # No model/GPU work or control socket requests are needed to show these values.
  stats = SystemStatsSampler(refresh_interval_s=1.)
  while True:
    with panel_owner() as acquired:
      if acquired and usb.find_supported_usb_product(0x0092) is not None:
        panel = Panel(brightness=65, display_fps=1, expected_product_id=0x0092)
        try:
          panel.open()
          first_frame = True
          while not hud_requested():
            # Publish the current boot stage before waiting on systemctl or IP.
            status = boot_progress() if first_frame else collect(stats.sample(), handoff=hud_requested)
            if status is None or hud_requested():
              break
            frame = render(status, size=(panel.landscape_width, panel.landscape_height))
            stream = BytesIO()
            panel_frame(frame).save(stream, format='JPEG', quality=82)
            if hud_requested():
              break
            panel.send_jpeg(stream.getvalue())
            first_frame = False
            for _ in range(10):
              if hud_requested():
                break
              time.sleep(.1)
        except Exception as error:
          print('Boot display retry:', type(error).__name__, flush=True)
        finally:
          panel.close()
    time.sleep(1)


if __name__ == '__main__':
  main()
