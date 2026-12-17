"""Read-only display identity; independent of model/runtime imports."""
import json
import ipaddress
import math
from pathlib import Path
import time

from openpilot.common.jetlink_peer import classify_auto_peer, is_mac_peer, may_provision
from openpilot.common.jetlink_update_failure import failure_fields

LINK_STATUS = Path('/dev/shm/carrot-jetlink.json')
MODEL_STATUS = Path('/dev/shm/carrot-jetlink-model.json')
HOST_LABELS = {'jetson': 'jetSON', 'mac': 'MAC'}
UPDATE_FAILURE_LABELS = {'checking_usb': 'USB 업데이트 확인', 'checking_files': '캐시 파일 검사',
                         'downloading': '다운로드', 'transferring': 'USB 전송',
                         'verifying': '파일 검증', 'installing': '설치'}
FAILURE_REASON_LABELS = {
  'services_busy': '서비스 사용 중', 'probe_failed': '실행 검사 실패',
  'probe_timeout': '실행 검사 시간 초과', 'probe_killed': '실행 검사 중단',
  'storage': '저장 공간', 'authentication': '인증', 'bundle': '패키지 무결성',
  'runtime': '실행 환경', 'interrupted': '작업 중단', 'rollback': '복구',
  'activation': '적용', 'unknown': '원인 미상', 'usb_check': 'USB 수신기 거부(등록 조회)',
  'usb_begin': 'USB 수신기 거부(전송 시작)', 'usb_chunk': 'USB 수신기 거부(데이터 전송)', 'usb_finish': 'USB 수신기 거부(최종 등록)',
  'usb_incomplete': 'USB 전송 미완료', 'usb_ack': 'USB 응답 오류', 'usb_timeout': 'USB 시간 초과',
  'usb_link': 'USB 연결', 'download_hash': '다운로드 해시 불일치', 'download_http': '다운로드 응답',
  'cache': '캐시', 'selection': '릴리스 선택 거부', 'host_verify': '젯슨 내부 파일 검사 실패',
  'host_install': '젯슨 설치 실패', 'model_hash': '모델 크기 또는 해시 불일치',
  'bundle_hash': '패키지 크기 또는 해시 불일치', 'model_pin': '모델 정보 불일치',
  'release_conflict': '기존 설치본 불일치', 'file_policy': '파일 소유권 또는 권한',
  'unpack': '압축 해제 차단', 'model_cache': '모델 캐시 경로', 'catalog': '패키지 등록 정보',
}
PROBE_STEP_LABELS = {'import': '모듈 로드', 'model': '모델', 'engine': '엔진', 'inference': '추론',
                     'output': '출력', 'hud': 'HUD', 'runtime': '실행', 'unknown': '세부 단계 미상'}


def _failure_detail(value, *, detailed=True):
  fields = failure_fields(value)
  parts = []
  reason = FAILURE_REASON_LABELS.get(fields.get('failure_reason'))
  if reason:
    parts.append(reason)
  step = PROBE_STEP_LABELS.get(fields.get('probe_step'))
  if step:
    parts.append(step)
  exit_code = fields.get('probe_exit')
  if type(exit_code) is int:
    parts.append(f'코드 {exit_code}')
  package = fields.get('failure_package')
  if detailed and package in ('main', 'lane'):
    parts.append('주행 패키지' if package == 'main' else '차선 색상')
  return ' · '.join(parts)


def update_failure_phase(value):
  stage = value.get('failure_stage')
  return UPDATE_FAILURE_LABELS.get(stage) if isinstance(stage, str) else None


def update_badge(value, *, detailed=False):
  if not isinstance(value, dict):
    value = {}
  state = value.get('state')
  if state == 'receiver_required':
    return 'Jetson USB 업데이트 수신기 설치 필요', 'loading'
  if state == 'waiting_internet':
    return 'Jetson 업데이트 필요 · 인터넷 연결 대기', 'loading'
  if state == 'connecting_download':
    return 'Jetson 업데이트 다운로드 서버 응답 대기', 'loading'
  if state == 'retrying_download':
    return 'Jetson 업데이트 다운로드 일시 지연 · 재시도 대기', 'loading'
  if state == 'downloading':
    fraction = value.get('fraction')
    percent = ''
    if type(fraction) in (int, float) and 0 < fraction <= 1:
      tenths = int(fraction * 1000)
      percent = f' {tenths / 10:.1f}%' if tenths else ' 0.1% 미만'
    return f'Jetson 업데이트 다운로드 중{percent}', 'loading'
  if state in ('checking_files', 'transferring'):
    fraction = value.get('fraction')
    percent = f' {int(fraction * 100)}%' if isinstance(fraction, (int, float)) and 0 <= fraction <= 1 else ''
    action = '파일 검사' if state == 'checking_files' else 'USB 전송'
    return f'Jetson 업데이트 {action} 중{percent}', 'loading'
  if state == 'waiting_park':
    return 'Jetson 업데이트 대기 · 내부 모델/P단 확인', 'loading'
  if state == 'waiting_jetson_reboot':
    return 'Jetson 모델 변경 · 젯슨 재부팅 필요', 'loading'
  if state == 'handoff_rejected':
    return 'Jetson 업데이트 전환 거부 · 재시도 대기', 'error'
  if state == 'handoff_pending':
    return 'Jetson 업데이트 전환 확인 중', 'loading'
  if state == 'waiting_comma_reboot':
    return 'Jetson 업데이트 완료 · 콤마 재부팅 대기', 'loading'
  if state == 'verifying':
    return 'Jetson 업데이트 검증·적용 중', 'loading'
  if state == 'installing':
    return 'Jetson 업데이트 설치 중', 'loading'
  if state == 'failed':
    phase = update_failure_phase(value)
    detail = _failure_detail(value, detailed=detailed)
    where = f' {phase}' if phase else ''
    suffix = f' · {detail}' if detail else ''
    return f'Jetson 업데이트{where} 실패{suffix} · 재시도 대기', 'error'
  return 'Jetson 업데이트 확인 중', 'loading'


def _read(path):
  try:
    value = json.loads(path.read_text())
    return value if isinstance(value, dict) else {}
  except (OSError, ValueError):
    return {}


def host_label(peer, mode='usb'):
  if not isinstance(peer, dict):
    return 'Jetlink'
  if mode == 'auto':
    mode = classify_auto_peer(peer, 'usb') or 'auto'
  if mode in ('ios', 'android') and may_provision(peer, mode):
    return 'iOS' if mode == 'ios' else 'Android'
  host = peer.get('carrot_host')
  if isinstance(host, str) and host in HOST_LABELS:
    return HOST_LABELS[host]
  # Compatibility with the already-installed server, before host metadata.
  device = str(peer.get('device', '')).lower()
  if peer.get('backend') == 'trt' and 'orin' in device:
    return 'jetSON'
  if mode == 'usb' and is_mac_peer(peer):
    return 'MAC'
  return 'Jetlink'


def read_status():
  """One packet owns these two records; this is not a time-based status cache."""
  return _read(LINK_STATUS), _read(MODEL_STATUS)


def fresh_value(value, now, *, handshake=False, preparing=False):
  if not isinstance(value, dict):
    return {}
  try:
    # HELLO blocks for 3s in auto probing, or 5s in the normal path. A 3s
    # display lease falsely declares a dead daemon during that bounded wait.
    # Cover HELLO + the 2s reconnect pause; all other reports still expire at 3s.
    limit = 8 if handshake and value.get('state') == 'connecting' else 3
    preparation = value.get('preparation') or {}
    if (handshake and value.get('state') == 'connecting' and isinstance(preparation, dict)
        and preparation.get('stage') in ('usb-setup', 'network-setup')):
      # Display-only lease covers the bounded 15s setup, 5s NCM and reconnect.
      # Model/HUD/control data retain their independent original freshness.
      limit = 22
    update = value.get('host_update') or {}
    if preparing and value.get('state') == 'updating' and isinstance(update, dict):
      phase = update.get('state')
      if phase in ('connecting_download', 'downloading', 'checking_files'):
        limit = 35
      elif update.get('integrity') == 'sha256':
        # USB updater waits for an ACK before publishing the next stage.
        if phase in ('checking_usb', 'verifying'):
          limit = 125
        elif phase == 'transferring':
          limit = 35
    if isinstance(value, dict) and 0 <= now - value['updated'] < limit:
      return value
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return {}


def _fresh(path, now=None, *, handshake=False, preparing=False):
  value = _read(path)
  return fresh_value(value, time.monotonic() if now is None else now, handshake=handshake, preparing=preparing)


def jetson_connection_state(snapshot, now: float, *, model_output_fresh: bool) -> str:
  if snapshot is None:
    return 'unknown'
  link = fresh_value(snapshot[0], now, handshake=True, preparing=True)
  state = link.get('state')
  if state == 'waiting':
    return state
  if host_label(link.get('peer'), link.get('transport', 'usb')) != 'jetSON':
    return 'unknown'
  if state == 'ready':
    model = fresh_value(snapshot[1], now)
    digest = link.get('sha256')
    if model_output_fresh and isinstance(digest, str) and digest and model.get('sha256') == digest and model.get('active') is True:
      return 'active'
    return 'ready'
  if state in ('connecting', 'loading', 'updating'):
    return state
  if state in ('retrying', 'blocked', 'stopped'):
    return 'error'
  return 'unknown'


def preparation_text(link, model):
  if model.get('active'):
    return ''
  preparation = link.get('preparation') or {}
  phase = preparation.get('stage') if isinstance(preparation, dict) else None
  if link.get('state') == 'connecting':
    return {'usb-setup': 'USB 연결 준비 중', 'network-setup': 'USB 통신 준비 중',
            'runtime-handoff': '실행 프로그램 시작 중', 'park-handoff-requested': '젯슨 업데이트 전환 확인 중',
            'waiting-host': '응답 대기 중',
            'usb-probe': '응답 확인 중', 'transport-selection': '연결 장치 확인 중'}.get(phase, '연결 대기')
  if link.get('state') == 'loading':
    if phase == 'waiting':
      message = str(preparation.get('message') or '')
      if 'ignition off' in message.lower():
        return '시동 끄고 모델 준비 필요'
      return '모델 준비 보류'
    if phase == 'waiting-park':
      return '모델 준비 대기 · P단/정차 확인'
    return '모델 준비 중'
  if link.get('state') == 'ready' and model:
    return '콤마 영상 준비 중' if model.get('warp_preparing') else '모델 전환 대기'
  return ''


def diagnostics(snapshot=None):
  """Only current telemetry can report health or an address; HELLO is identity."""
  saved, saved_model = read_status() if snapshot is None else snapshot
  now = time.monotonic()
  link = fresh_value(saved, now, handshake=True, preparing=True)
  model = fresh_value(saved_model, now)
  failed_update = saved.get('host_update_failure')
  stamp = failed_update.get('updated') if isinstance(failed_update, dict) else None
  recent_failure = type(stamp) in (int, float) and 0 <= now - stamp < 35
  if saved.get('state') in ('connecting', 'retrying') and recent_failure and not model.get('active'):
    text, style = update_badge(failed_update, detailed=True)
    result = {'label': 'jetSON', 'state': 'retrying', 'severity': 'error' if style == 'error' else 'warning',
              'reason': text, 'addresses': [], 'temp_c': None, 'active': False, 'fresh': True, 'update': True}
    if _failure_detail(failed_update):
      result['update_failure'] = failure_fields(failed_update)
    return result
  if not saved.get('peer') and saved.get('state') not in ('connecting', 'loading', 'retrying', 'blocked') and not model.get('active'):
    return None
  result = {'label': host_label(saved.get('peer'), saved.get('transport', 'usb')), 'state': link.get('state', 'disconnected'),
            'severity': 'unknown', 'reason': preparation_text(link, model), 'addresses': [], 'temp_c': None,
            'active': bool(model.get('active')), 'fresh': False}
  preparation = link.get('preparation') or {}
  if link.get('state') == 'loading' and isinstance(preparation, dict) and preparation.get('stage') == 'waiting':
    result['reason'] = (result['reason'] + ' · ' + str(preparation.get('message') or '')[:160]).rstrip(' ·')
  if link.get('state') == 'updating' and result['label'] == 'jetSON':
    current_update = link.get('host_update') or {}
    text, style = update_badge(current_update, detailed=True)
    if isinstance(current_update, dict) and current_update.get('state') == 'failed':
      result['update_failure'] = failure_fields(current_update)
    elif recent_failure and style != 'error' and failed_update.get('state') == 'failed':
      previous = update_failure_phase(failed_update)
      detail = _failure_detail(failed_update)
      if previous or detail:
        text += ' · 직전 실패: ' + ' · '.join(filter(None, (previous, detail)))
        result['update_failure'] = failure_fields(failed_update)
    result.update(severity='error' if style == 'error' else 'warning', reason=text, fresh=True, active=False, update=True)
    return result
  model_error = str(model.get('error') or '')[:240] if not model.get('active') else ''
  if model_error:
    result.update(severity='error', reason=model_error)
  # A current waiting report confirms the optional host is absent, including
  # startup before modeld's first report. A remembered HELLO is not a fault.
  # Keep current model failures/active-session conflicts and stale link state
  # visible; only explicit, fresh absence is quiet.
  if link.get('state') == 'waiting' and not model.get('active') and not model_error:
    result.update(reason='Host not connected')
    return result
  if result['state'] in ('retrying', 'stopped', 'disconnected', 'waiting', 'blocked'):
    result.update(severity='error', reason=str(link.get('error') or 'Host connection unavailable')[:240])
    return result
  telemetry = link.get('telemetry') or {}
  health = telemetry.get('carrot_health') if isinstance(telemetry, dict) else None
  try:
    age = now - float(link['telemetry_updated']) + float(health['age_s'])
    if not 0 <= age < 3:
      return result
  except (KeyError, TypeError, ValueError):
    return result
  result.update(fresh=True, severity=health.get('severity', 'unknown'), reason=str(health.get('reason', ''))[:240])
  from openpilot.common.hud_quality_status import quality_status
  quality = quality_status((link.get('telemetry') or {}).get('carrot_hud_quality'))
  if quality:
    result['hud_quality'] = quality
  from openpilot.common.input_fusion_status import status as input_status
  comparison = input_status(telemetry.get('carrot_input_fusion'))
  if comparison:
    result['input_fusion'] = comparison
  if result['severity'] not in ('ok', 'warning', 'error', 'unknown'):
    result['severity'] = 'unknown'
  temperature = health.get('temp_c')
  if isinstance(temperature, (int, float)) and math.isfinite(temperature) and -20 <= temperature <= 150:
    result['temp_c'] = temperature
  entries = health.get('addresses')
  for entry in (entries[:8] if isinstance(entries, list) else []):
    try:
      address = ipaddress.ip_address(entry['address'])
      if not address.is_loopback and not address.is_unspecified and not address.is_link_local:
        result['addresses'].append(str(address))
    except (KeyError, TypeError, ValueError):
      continue
  if model_error:
    result.update(severity='error', reason=model_error)
  elif result['severity'] == 'ok' and not result['active']:
    result['reason'] = preparation_text(link, model) or result['reason']
  return result


def badge(snapshot=None):
  snapshot = read_status() if snapshot is None else snapshot
  now = time.monotonic()
  link = fresh_value(snapshot[0], now, handshake=True, preparing=True)
  model = fresh_value(snapshot[1], now)
  label = host_label(link.get('peer'), link.get('transport', 'usb'))
  if link.get('state') == 'updating' and label == 'jetSON':
    return update_badge(link.get('host_update') or {})
  health = diagnostics(snapshot)
  if health:
    label = health['label']
    if health.get('update'):
      if health['state'] == 'retrying':
        return update_badge(snapshot[0].get('host_update_failure'))
      return health['reason'], 'error' if health['severity'] == 'error' else 'loading'
    if health['state'] == 'waiting' and health['severity'] == 'unknown':
      return None
    if health['severity'] == 'error':
      return f'{label} ERROR', 'error'
    if health['severity'] == 'warning':
      return f'{label} HOT', 'loading'
    if label == 'jetSON' and link.get('state') == 'ready' and (not health['fresh'] or health['severity'] == 'unknown'):
      return f'{label} DATA?', 'loading'
  if model.get('active'):
    return (f'{label} 사용 중' if label == 'jetSON' else label), 'active'
  progress = preparation_text(link, model)
  if progress:
    return f'{label} {progress}', 'loading'
  state = link.get('state')
  if state == 'ready':
    return f'{label} READY', 'ready'
  if state == 'connecting':
    return f'{label} 연결 대기', 'loading'
  if state == 'loading':
    return f'{label} 모델 준비 중', 'loading'
  if state == 'retrying':
    return f'{label} RETRY', 'error'
  return None
