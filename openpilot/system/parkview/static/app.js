(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const tabs = { live: $('tab-live'), status: $('tab-status') };
  const panels = { live: $('panel-live'), status: $('panel-status') };
  const state = { paired: true, activeTab: 'live', camera: 'road', streaming: false, view: null, frameUrl: null, frameTimer: 0, frameAbort: null, statusTimer: 0, statusAbort: null, lastStatusAt: 0, lastFrameAt: 0, statusParked: false,
    audioContext: null, audioWanted: false, audioMuted: false, audioUnsupported: false, audioFailed: false, audioGeneration: 0, audioTimer: 0, audioAbort: null, audioNextTime: 0, audioSources: new Set() };
  const modeCopy = {
    parked: ['주차 상태', '주차 중입니다. 영상 기능을 사용할 수 있습니다.', 'ok'],
    low_power: ['저전력 대기', '영상 시작을 누르면 주차 카메라가 켜집니다.', 'ok'],
    onroad: ['주행 상태', '차량 상태를 볼 수 있습니다. 영상은 P단에서 사용할 수 있습니다.', 'ok'],
    unavailable: ['주차 확인 대기', '최근 차량 신호를 기다리고 있습니다.', 'warning']
  };

  function setConnection(kind, label) {
    const node = $('connection'); node.className = `connection ${kind}`;
    $('connectionText').textContent = label;
  }
  function clearStatusRows() {
    const empty = document.createElement('div'); empty.className = 'status-empty'; empty.textContent = '표시할 차량 상태 정보가 없습니다.'; $('statusGroups').replaceChildren(empty);
  }
  function setPairing(needed) {
    state.paired = !needed;
    $('pairing').hidden = !needed;
    document.querySelector('.tabs').hidden = needed;
    Object.values(panels).forEach((panel) => { panel.hidden = needed || panel.id !== `panel-${state.activeTab}`; });
    if (needed) {
      stopStream('연결 키를 확인해 주세요.'); clearStatusRows();
      state.lastStatusAt = 0; state.statusParked = false;
      $('statusUpdated').textContent = '확인 필요'; $('modeTitle').textContent = '연결 필요';
      $('modeDescription').textContent = '연결 키를 입력해 차량 상태를 다시 확인하세요.'; $('modeCard').className = 'mode-card is-warning';
    }
  }
  function clearFrame() {
    if (state.frameUrl) URL.revokeObjectURL(state.frameUrl);
    state.frameUrl = null;
    state.lastFrameAt = 0;
    $('frame').removeAttribute('src'); $('frame').hidden = true; $('placeholder').hidden = false; $('frameBadge').hidden = true;
  }
  function setAudioStatus(message, kind = '') {
    const status = $('audioLiveStatus');
    status.textContent = message;
    status.classList.toggle('is-live', kind === 'live');
    status.classList.toggle('is-error', kind === 'error');
  }
  function updateAudioControls() {
    const button = $('audioMuteToggle');
    if (state.camera !== 'driver') {
      setAudioStatus('실내 카메라를 선택하면 마이크 오디오를 사용할 수 있습니다.');
      button.disabled = true;
      button.textContent = '마이크 음소거';
      button.setAttribute('aria-pressed', 'false');
      return;
    }
    if (state.audioUnsupported) {
      setAudioStatus('이 서버는 마이크 오디오를 지원하지 않습니다.', 'error');
      button.disabled = true;
      return;
    }
    if (state.audioFailed) {
      button.disabled = true;
      return;
    }
    if (!state.streaming || !state.view) {
      setAudioStatus('실내 영상을 시작하면 마이크 오디오가 재생됩니다.');
      button.disabled = true;
      return;
    }
    button.disabled = false;
    button.textContent = state.audioMuted ? '오디오 다시 켜기' : '마이크 음소거';
    button.setAttribute('aria-pressed', String(state.audioMuted));
    if (state.audioMuted) setAudioStatus('마이크 오디오가 음소거되었습니다.');
  }
  function clearAudioSources() {
    for (const source of state.audioSources) {
      source.onended = null;
      try { source.stop(); } catch (_) { /* already ended */ }
      try { source.disconnect(); } catch (_) { /* already disconnected */ }
    }
    state.audioSources.clear();
  }
  function stopAudio({ closeContext = false, message = '' } = {}) {
    state.audioGeneration++;
    clearTimeout(state.audioTimer); state.audioTimer = 0;
    if (state.audioAbort) state.audioAbort.abort();
    state.audioAbort = null;
    clearAudioSources();
    state.audioNextTime = 0;
    if (closeContext && state.audioContext) {
      const context = state.audioContext;
      state.audioContext = null;
      try { context.close().catch(() => {}); } catch (_) { /* already closed */ }
    }
    if (message) setAudioStatus(message, state.audioFailed || state.audioUnsupported ? 'error' : '');
  }
  function activateAudioFromGesture() {
    if (state.camera !== 'driver' || state.audioUnsupported || state.audioFailed) return;
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) {
      state.audioFailed = true;
      setAudioStatus('이 브라우저에서 마이크 오디오를 재생할 수 없습니다.', 'error');
      updateAudioControls();
      return;
    }
    try {
      if (!state.audioContext || state.audioContext.state === 'closed') state.audioContext = new Audio();
      state.audioWanted = true;
      state.audioMuted = false;
      state.audioNextTime = state.audioContext.currentTime;
      // Call resume synchronously inside the user's camera/start click for autoplay permission.
      const resumed = state.audioContext.resume();
      if (resumed && typeof resumed.catch === 'function') resumed.catch(() => failAudio('브라우저 오디오를 시작할 수 없습니다.'));
      setAudioStatus('실내 마이크 연결 중');
      updateAudioControls();
    } catch (_) { failAudio('브라우저 오디오를 시작할 수 없습니다.'); }
  }
  function failAudio(message, unsupported = false) {
    state.audioWanted = false;
    state.audioUnsupported = state.audioUnsupported || unsupported;
    state.audioFailed = !state.audioUnsupported;
    stopAudio({ closeContext: true });
    setAudioStatus(state.audioUnsupported ? '이 서버는 마이크 오디오를 지원하지 않습니다.' : message, 'error');
    updateAudioControls();
  }
  function queueAudioPoll(delay = 0) {
    if (!state.audioWanted || state.audioMuted || !state.streaming || !state.view || state.camera !== 'driver' || state.audioTimer || state.audioAbort) return;
    state.audioTimer = setTimeout(() => { state.audioTimer = 0; pollAudio(); }, delay);
  }
  function schedulePcm(bytes) {
    const context = state.audioContext;
    if (!context || context.state === 'closed') return;
    if (bytes.byteLength === 0 || (bytes.byteLength & 1) || bytes.byteLength > 1600) throw new Error('invalid PCM chunk');
    const count = bytes.byteLength >> 1;
    const duration = count / 16000;
    const now = context.currentTime;
    const queued = Math.max(0, state.audioNextTime - now);
    if (queued + duration > 0.25) return;
    const pcm = new DataView(bytes);
    const buffer = context.createBuffer(1, count, 16000);
    const channel = buffer.getChannelData(0);
    for (let i = 0; i < count; i++) channel[i] = pcm.getInt16(i * 2, true) / 32768;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    source.onended = () => { state.audioSources.delete(source); try { source.disconnect(); } catch (_) {} };
    const startAt = Math.max(now + 0.015, state.audioNextTime || now);
    source.start(startAt);
    state.audioSources.add(source);
    state.audioNextTime = startAt + duration;
    setAudioStatus('실내 마이크 실시간 오디오', 'live');
  }
  async function pollAudio() {
    if (!state.audioWanted || state.audioMuted || !state.streaming || !state.view || state.camera !== 'driver' || document.hidden) return;
    const context = state.audioContext;
    if (!context || context.state === 'closed') return;
    const generation = state.audioGeneration;
    const controller = new AbortController(); state.audioAbort = controller;
    const timeout = setTimeout(() => controller.abort(), 1200);
    let retryDelay = 40;
    try {
      const response = await fetch(`/api/audio?view=${encodeURIComponent(state.view)}`, { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
      if (generation !== state.audioGeneration || controller.signal.aborted) return;
      if (response.status === 401) { setPairing(true); return; }
      if (response.status === 409) { stopStream('주차 또는 영상 연결이 종료되었습니다.'); return; }
      if (response.status === 404) { failAudio('이 서버는 마이크 오디오를 지원하지 않습니다.', true); return; }
      if (response.status === 204) {
        setAudioStatus('실내 마이크 준비 중');
      } else if (!response.ok) {
        throw new Error('audio request failed');
      } else {
        const bytes = await response.arrayBuffer();
        if (generation !== state.audioGeneration || controller.signal.aborted) return;
        schedulePcm(bytes);
      }
    } catch (error) {
      if (generation === state.audioGeneration && state.audioWanted && state.streaming) {
        failAudio('마이크 오디오 연결이 끊겼습니다.');
      }
    } finally {
      clearTimeout(timeout);
      if (state.audioAbort === controller) state.audioAbort = null;
      if (generation === state.audioGeneration && state.audioWanted && !state.audioMuted && state.streaming && state.view && state.camera === 'driver') {
        const queued = Math.max(0, state.audioNextTime - (state.audioContext?.currentTime || 0));
        queueAudioPoll(Math.max(retryDelay, queued > 0.075 ? Math.ceil((queued - 0.04) * 1000) : 0));
      }
    }
  }
  function toggleAudio() {
    if (state.camera !== 'driver' || !state.streaming || !state.view || state.audioUnsupported || state.audioFailed) return;
    if (!state.audioMuted) {
      state.audioMuted = true; state.audioWanted = false;
      stopAudio({ message: '마이크 오디오가 음소거되었습니다.' });
      updateAudioControls();
      return;
    }
    state.audioMuted = false; state.audioWanted = true;
    activateAudioFromGesture();
    queueAudioPoll();
    updateAudioControls();
  }
  function stopStream(message = '영상 연결 전', exitFullscreen = true) {
    if (exitFullscreen && document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(() => {});
    state.generation = (state.generation || 0) + 1;
    if (state.openAbort) state.openAbort.abort();
    state.streaming = false;
    state.audioWanted = false; state.audioMuted = false;
    stopAudio({ closeContext: true });
    clearTimeout(state.frameTimer); state.frameTimer = 0;
    if (state.frameAbort) state.frameAbort.abort(); state.frameAbort = null;
    clearFrame();
    const view = state.view; state.view = null;
    $('streamToggle').textContent = '영상 시작'; $('streamToggle').classList.remove('stop'); $('streamToggle').disabled = false;
    $('streamStatus').textContent = message; $('livePill').classList.remove('is-live'); $('livePill').innerHTML = '<i aria-hidden="true"></i> 대기 중';
    $('viewerTitle').textContent = message.includes('주차') ? '주차 상태에서만 사용할 수 있어요' : '영상을 시작해 주세요';
    $('viewerMessage').textContent = message.includes('주차') ? '차량이 주차 상태인지 확인한 뒤 다시 시도해 주세요.' : '주차 중일 때만 영상 연결을 시작할 수 있습니다.';
    updateAudioControls();
    if (view) sendStop(view);
  }
  function sendStop(view) {
    const body = JSON.stringify({ view });
    try {
      if (navigator.sendBeacon) {
        const sent = navigator.sendBeacon('/api/stop', new Blob([body], { type: 'application/json' }));
        if (sent) return;
      }
    } catch (_) { /* keepalive fetch below */ }
    fetch('/api/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body, keepalive: true, credentials: 'same-origin' }).catch(() => {});
  }
  async function startStream() {
    if (!state.paired || state.streaming) return;
    if (!state.lastStatusAt || Date.now() - state.lastStatusAt > 3500) await refreshStatus();
    if (document.hidden || state.activeTab !== 'live' || state.streaming) return;
    if (!state.statusParked) { stopStream('주차 상태를 확인할 수 없습니다.'); return; }
    state.streaming = true; $('streamToggle').disabled = true; $('streamStatus').textContent = '영상 연결을 준비하고 있습니다.';
    $('viewerTitle').textContent = '영상 연결 중'; $('viewerMessage').textContent = '첫 화면을 기다리고 있습니다.';
    const generation = state.generation = (state.generation || 0) + 1;
    const open = state.openAbort = new AbortController();
    const timeout = setTimeout(() => open.abort(), 4500);
    try {
      const response = await fetch('/api/view', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ camera: state.camera }), credentials: 'same-origin', cache: 'no-store', signal: open.signal });
      if (generation !== state.generation) return;
      if (response.status === 401) { setPairing(true); return; }
      if (!response.ok) throw new Error(response.status === 409 ? '주차 상태에서만 사용할 수 있습니다.' : '영상 연결에 실패했습니다.');
      const data = await response.json();
      if (!state.streaming || generation !== state.generation) { if (data.view) sendStop(data.view); return; }
      if (typeof data.view !== 'string' || !data.view) throw new Error('영상 연결 응답이 올바르지 않습니다.');
      state.view = data.view; $('streamToggle').disabled = false; $('streamToggle').textContent = '영상 종료'; $('streamToggle').classList.add('stop');
      $('livePill').classList.add('is-live'); $('livePill').innerHTML = '<i aria-hidden="true"></i> 연결 중';
      updateAudioControls();
      if (state.camera === 'driver' && state.audioWanted && !state.audioMuted) queueAudioPoll();
      nextFrame(0);
    } catch (error) { if (state.generation === generation) stopStream('영상 연결을 확인할 수 없습니다.'); }
    finally { clearTimeout(timeout); if (state.openAbort === open) state.openAbort = null; }
  }
  async function nextFrame(delay = 0) {
    if (!state.streaming || !state.view || state.activeTab !== 'live' || document.hidden) return;
    state.frameTimer = setTimeout(async () => {
      if (!state.streaming || !state.view) return;
      const generation = state.generation;
      const controller = new AbortController(); state.frameAbort = controller;
      let timedOut = false; let retryDelay = 50;
      const requestTimeout = setTimeout(() => { timedOut = true; controller.abort(); }, 1800);
      try {
        const response = await fetch(`/api/frame?view=${encodeURIComponent(state.view)}`, { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
        if (response.status === 401) { setPairing(true); return; }
        if (generation !== state.generation || controller.signal.aborted) return;
        if (response.status === 409) { stopStream('주차 또는 영상 연결이 종료되었습니다.'); return; }
        if (response.status === 204) {
          if (state.lastFrameAt && Date.now() - state.lastFrameAt < 250) retryDelay = 10;
          if (!$('frame').hidden && Date.now() - state.lastFrameAt > 1200) clearFrame();
          if ($('frame').hidden) {
            $('streamStatus').textContent = '카메라 준비 중'; $('viewerTitle').textContent = '카메라 준비 중'; $('viewerMessage').textContent = '화면이 준비되면 영상이 표시됩니다.';
            $('livePill').classList.remove('is-live'); $('livePill').innerHTML = '<i aria-hidden="true"></i> 대기 중';
          }
        } else if (!response.ok) throw new Error('영상을 불러오지 못했습니다.');
        else {
          const blob = await response.blob();
          if (!state.streaming || controller.signal.aborted) return;
          clearFrame(); state.frameUrl = URL.createObjectURL(blob); $('frame').src = state.frameUrl; $('frame').hidden = false; $('placeholder').hidden = true; $('frameBadge').hidden = false;
          state.lastFrameAt = Date.now(); $('streamStatus').textContent = '실시간 영상'; $('livePill').classList.add('is-live'); $('livePill').innerHTML = '<i aria-hidden="true"></i> 실시간'; retryDelay = 0;
        }
      } catch (error) {
        if ((error.name !== 'AbortError' || timedOut) && state.streaming && state.generation === generation) {
          clearFrame(); $('streamStatus').textContent = '연결이 끊겼습니다. 다시 연결을 확인합니다.'; $('viewerTitle').textContent = '카메라 재연결 중'; $('viewerMessage').textContent = '새 화면을 기다리고 있습니다.';
          retryDelay = 250;
        }
      } finally { clearTimeout(requestTimeout); if (state.frameAbort === controller) state.frameAbort = null; }
      if (state.streaming && state.generation === generation) nextFrame(retryDelay);
    }, delay);
  }
  function renderStatus(data) {
    state.lastStatusAt = Date.now(); state.statusMode = typeof data.mode === 'string' ? data.mode : 'unavailable';
    const copy = modeCopy[state.statusMode]; const parked = data.parked === true && (state.statusMode === 'parked' || state.statusMode === 'low_power');
    state.statusParked = parked;
    if (!copy) {
      $('modeTitle').textContent = state.statusMode || '상태 확인 불가'; $('modeDescription').textContent = '차량에서 전달한 상태를 확인해 주세요.';
      $('modeCard').className = 'mode-card is-warning';
    } else {
      $('modeTitle').textContent = copy[0]; $('modeDescription').textContent = copy[1]; $('modeCard').className = `mode-card ${copy[2] === 'ok' ? '' : `is-${copy[2]}`}`;
    }
    if (!parked && state.streaming) stopStream('주차 상태를 확인할 수 없습니다.');
    const groups = Array.isArray(data.groups) ? data.groups : [];
    const root = $('statusGroups'); root.replaceChildren();
    let count = 0;
    groups.forEach((group) => {
      if (!group || typeof group.title !== 'string' || !Array.isArray(group.items)) return;
      const section = document.createElement('section'); section.className = 'status-group';
      const heading = document.createElement('h2'); heading.textContent = group.title; section.append(heading);
      group.items.forEach((item) => {
        if (!item || typeof item.label !== 'string') return;
        const row = document.createElement('div'); row.className = 'status-row';
        const label = document.createElement('span'); label.textContent = item.label;
        const value = document.createElement('span');
        if (typeof item.value === 'string' && item.value.trim()) value.textContent = item.value;
        else { value.textContent = '알 수 없음'; value.className = 'unknown'; }
        row.append(label, value); section.append(row); count++;
      }); root.append(section);
    });
    if (!count) { const empty = document.createElement('div'); empty.className = 'status-empty'; empty.textContent = '표시할 차량 상태 정보가 없습니다.'; root.append(empty); }
    $('statusUpdated').textContent = '방금 확인';
    $('statusGroups').classList.remove('is-historical'); $('modeCard').classList.remove('is-historical');
    if (!state.streaming) setConnection('online', state.statusMode === 'unavailable' ? '차량 신호 확인 중' : '차량 연결됨');
  }
  async function refreshStatus() {
    if (!state.paired || document.hidden) return;
    if (state.statusAbort) state.statusAbort.abort();
    const controller = new AbortController(); state.statusAbort = controller;
    let timedOut = false;
    const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 3000);
    try {
      const path = state.activeTab === 'status' ? '/api/status?details=1' : '/api/status';
      const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
      if (response.status === 401) { setPairing(true); setConnection('offline', '연결 필요'); return; }
      if (!response.ok) throw new Error('status');
      const data = await response.json();
      if (!controller.signal.aborted && !document.hidden) renderStatus(data);
    } catch (error) {
      if (state.statusAbort !== controller || document.hidden || (error.name === 'AbortError' && !timedOut)) return;
      state.lastStatusAt = 0; state.statusMode = 'unavailable';
      state.statusParked = false;
      $('modeTitle').textContent = '상태 확인 불가'; $('modeDescription').textContent = '연결이 끊겼거나 정보가 오래되었습니다.'; $('modeCard').className = 'mode-card is-error';
      $('modeCard').classList.add('is-historical');
      $('statusUpdated').textContent = '업데이트 안 됨 · 이전 값'; $('statusGroups').classList.add('is-historical');
      setConnection('offline', '연결 확인 필요');
    if (state.streaming) stopStream('차량 상태 연결을 확인할 수 없습니다.');
    } finally { clearTimeout(timeout); if (state.statusAbort === controller) state.statusAbort = null; }
  }
  function selectTab(name) {
    if (state.activeTab === name) return;
    state.activeTab = name;
    Object.entries(tabs).forEach(([key, tab]) => { const selected = key === name; tab.classList.toggle('is-active', selected); tab.setAttribute('aria-selected', String(selected)); tab.tabIndex = selected ? 0 : -1; panels[key].hidden = !selected; });
    if (name !== 'live' && state.streaming) stopStream('화면을 벗어나 영상 연결을 종료했습니다.');
    refreshStatus();
  }
  tabs.live.addEventListener('click', () => selectTab('live'));
  tabs.status.addEventListener('click', () => selectTab('status'));
  for (const [name, tab] of Object.entries(tabs)) {
    tab.addEventListener('keydown', (event) => {
      const target = { ArrowLeft: name === 'live' ? 'status' : 'live', ArrowRight: name === 'live' ? 'status' : 'live', Home: 'live', End: 'status' }[event.key];
      if (target) { event.preventDefault(); selectTab(target); tabs[target].focus(); }
    });
  }
  document.querySelectorAll('.camera-button').forEach((button) => button.addEventListener('click', () => {
    if (state.camera === button.dataset.camera) return;
    const wasStreaming = state.streaming;
    state.audioWanted = false; state.audioMuted = false; state.audioUnsupported = false; state.audioFailed = false;
    stopAudio({ closeContext: true });
    if (wasStreaming) stopStream('카메라를 전환하고 있습니다.', false);
    state.camera = button.dataset.camera;
    document.querySelectorAll('.camera-button').forEach((other) => { const active = other === button; other.classList.toggle('is-active', active); other.setAttribute('aria-pressed', String(active)); });
    updateAudioControls();
    if (wasStreaming) {
      if (state.camera === 'driver') activateAudioFromGesture();
      startStream();
    }
  }));
  $('streamToggle').addEventListener('click', () => {
    if (state.streaming) { stopStream(); return; }
    if (state.camera === 'driver') activateAudioFromGesture();
    startStream();
  });
  $('audioMuteToggle').addEventListener('click', toggleAudio);
  $('fullscreenToggle').addEventListener('click', async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await $('panel-live').requestFullscreen();
    } catch (_) { $('streamStatus').textContent = '전체 화면을 사용할 수 없습니다.'; }
  });
  document.addEventListener('fullscreenchange', () => {
    const active = !!document.fullscreenElement;
    $('fullscreenToggle').textContent = active ? '전체 화면 종료' : '전체 화면';
    $('fullscreenToggle').setAttribute('aria-pressed', String(active));
  });
  $('refreshStatus').addEventListener('click', refreshStatus);
  $('pairForm').addEventListener('submit', async (event) => {
    event.preventDefault(); const button = event.currentTarget.querySelector('button'); const key = $('pairKey').value;
    button.disabled = true; $('pairError').hidden = true;
    try {
      const response = await fetch('/api/pair', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key }), credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) throw new Error('연결 키를 확인할 수 없습니다.');
      $('pairKey').value = ''; setPairing(false); setConnection('online', '차량 연결됨'); resume();
    } catch (error) { $('pairError').textContent = error.message; $('pairError').hidden = false; }
    finally { button.disabled = false; }
  });
  function suspend() {
    if (state.streaming) stopStream('화면이 닫혀 영상 연결을 종료했습니다.');
    else stopAudio({ closeContext: true });
    if (state.statusAbort) state.statusAbort.abort(); clearInterval(state.statusTimer);
    state.lastStatusAt = 0; state.statusParked = false;
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) suspend();
    else resume();
  });
  window.addEventListener('pagehide', suspend);
  function resume() {
    clearInterval(state.statusTimer);
    refreshStatus();
    state.statusTimer = setInterval(() => { if (!state.statusAbort) refreshStatus(); }, 2000);
  }
  window.addEventListener('pageshow', (event) => { if (event.persisted) resume(); });

  // Pairing secrets may arrive only in the fragment; erase it before any request.
  const fragment = new URLSearchParams(location.hash.slice(1)); const incomingKey = fragment.get('key');
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);
  if (incomingKey) {
    fetch('/api/pair', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key: incomingKey }), credentials: 'same-origin', cache: 'no-store' })
      .then((response) => { if (!response.ok) throw new Error('pair'); setPairing(false); resume(); })
      .catch(() => { setPairing(true); setConnection('offline', '연결 키 확인 필요'); $('pairError').textContent = '연결 키를 확인할 수 없습니다. 다시 입력해 주세요.'; $('pairError').hidden = false; });
  } else {
    resume();
  }
})();
