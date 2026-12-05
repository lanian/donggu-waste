// 설정의 확인 버튼과 자동 업데이트 알림이 같은 서비스 워커와 저장 보호를 사용한다.
import { btn, h, locking, pendingPhotos, reloadWhenSafe, saveFailed, settleWrites, st, toast, writesPending } from './core.js';
import { isUnlocked } from './store.js';

const captions = {
  idle: '', checking: '새 버전을 확인하고 있습니다.', latest: '최신 버전입니다.',
  first: '오프라인에서 쓸 앱을 처음 준비하고 있습니다.', installing: '새 버전을 받는 중입니다.',
  ready: '새 버전을 적용할 수 있습니다.', applying: '저장을 마치는 중…',
  offline: '인터넷에 연결한 뒤 다시 확인하세요.', failed: '업데이트를 확인하지 못했습니다. 연결 상태를 확인하고 다시 눌러 주세요.',
  downloadFailed: '새 버전을 받지 못했습니다. 연결 상태와 남은 저장 공간을 확인한 뒤 다시 눌러 주세요.',
  unsupported: '이 브라우저에서는 업데이트를 확인할 수 없습니다.',
};
const labels = {checking:'확인 중…', first:'준비 중…', installing:'받는 중…', ready:'지금 업데이트', applying:'적용 중…'};
const disabledPhases = new Set(['checking', 'first', 'installing', 'applying', 'unsupported']);
let phase = 'idle', message = '', workers, registration, registering, requested = false;
let banner, bannerText, bannerAction;
const watched = new WeakSet();

function paintCard(panel) {
  const action = panel.querySelector('button');
  action.textContent = labels[phase] || '업데이트 확인';
  action.setAttribute('aria-disabled', String(disabledPhases.has(phase)));
  action.classList.toggle('primary', phase === 'ready');
  panel.querySelector('[role="status"]').textContent = message;
}

function showPhase(next, note = captions[next]) {
  phase = next;
  message = note;
  const panel = document.querySelector('.app-update-card');
  if (panel) paintCard(panel);
  if (next !== 'ready' && next !== 'applying') {
    banner?.remove();
    return;
  }
  if (!banner) {
    bannerText = h('span');
    bannerAction = btn('업데이트', applyUpdate, 'primary');
    banner = h('div', {class:'update', role:'status'}, bannerText, bannerAction);
  }
  bannerText.textContent = next === 'applying' ? note : '새 버전이 있습니다. ';
  bannerAction.disabled = next === 'applying';
  if (!banner.isConnected) document.body.append(banner);
}

export function settingsUpdateCard(version) {
  const panel = h('section', {class:'card app-update-card', 'aria-label':'앱 업데이트'},
    h('div', {}, h('h3', {}, '앱 업데이트'), h('p', {class:'small'}, '현재 버전 ' + version)),
    btn('업데이트 확인', () => phase === 'ready' ? applyUpdate() : checkForUpdate()),
    h('p', {class:'small', role:'status', 'aria-atomic':'true'}));
  paintCard(panel);
  return panel;
}

// update() 완료 뒤에도 앱 파일을 받는 중일 수 있다. 설치를 마치고 대기하는 워커만 적용한다.
function syncWorkerState() {
  if (!registration) return false;
  const {active, waiting, installing} = registration;
  const worker = installing || waiting;
  if (worker && !watched.has(worker)) {
    const source = registration;
    watched.add(worker);
    worker.addEventListener('statechange', () => {
      if (source !== registration) return;
      if (syncWorkerState()) return;
      if (worker.state === 'redundant' && ['first', 'installing', 'ready'].includes(phase))
        showPhase(navigator.onLine === false ? 'offline' : 'downloadFailed');
      else if (worker.state === 'activated' && phase === 'first') showPhase('idle');
    });
  }
  if (active && waiting && waiting.state === 'installed') {
    if (phase !== 'applying') showPhase('ready');
    return true;
  }
  if (worker && worker.state !== 'redundant') {
    if (phase !== 'applying') showPhase(active ? 'installing' : 'first');
    return true;
  }
  return false;
}

async function registerApp() {
  if (registration && (registration.active || registration.installing || registration.waiting))
    return registration;
  if (!registering) {
    registering = workers.register('./sw.js').then(reg => {
      registration = reg;
      reg.addEventListener('updatefound', syncWorkerState);
      syncWorkerState();
      return reg;
    }).finally(() => { registering = null; });
  }
  return registering;
}

async function checkForUpdate() {
  if (disabledPhases.has(phase) || syncWorkerState()) return;
  if (navigator.onLine === false) return showPhase('offline');
  showPhase('checking');
  let timer;
  try {
    const check = registerApp().then(reg => reg.waiting || reg.installing ? reg : reg.update());
    await Promise.race([check, new Promise((_, reject) => { timer = setTimeout(reject, 20000); })]);
    if (!syncWorkerState() && phase === 'checking')
      showPhase(registration.active && workers.controller ? 'latest' : 'failed');
  } catch (error) {
    if (phase !== 'checking' || syncWorkerState()) return;
    if (error?.name === 'InvalidStateError') registration = null;
    showPhase(navigator.onLine === false ? 'offline' : 'failed');
  } finally {
    clearTimeout(timer);
  }
}

async function applyUpdate() {
  if (phase !== 'ready') return;
  const worker = registration?.waiting, owner = st;
  if (!worker) {
    if (!syncWorkerState()) showPhase('failed');
    return;
  }
  function blocked(reason) { showPhase('ready', reason); toast(reason, 'bad'); }
  const unlock = pendingPhotos.length ? '잠금을 풀어 방금 찍은 사진을 저장한 뒤 업데이트하세요.' : '잠금을 푼 뒤 업데이트하세요.';
  if (!isUnlocked() || locking) return blocked(unlock);
  showPhase('applying');
  await settleWrites();
  if (!isUnlocked() || locking || st !== owner) return blocked(unlock);
  if (writesPending()) return blocked(saveFailed ? '저장되지 않은 기록이 있어 지금은 업데이트하지 않습니다. 결과를 먼저 보내 주세요.' :
    '사진·기록 저장이 끝난 뒤 다시 눌러 주세요.');
  if (registration?.waiting !== worker) {
    showPhase('failed');
    syncWorkerState();
    return;
  }
  try {
    requested = true;
    worker.postMessage('SKIP_WAITING');
  } catch {
    requested = false;
    showPhase('failed');
    syncWorkerState();
  }
}

export function startAppUpdates() {
  try { workers = navigator.serviceWorker; } catch { /* 이 환경에서 사용 불가 */ }
  if (!workers?.register) return showPhase('unsupported');
  let previous = workers.controller, reloading = false;
  workers.addEventListener('controllerchange', () => {
    const controller = workers.controller;
    // 첫 설치의 제어권 인수는 열린 입력 화면을 유지한다. 기존 워커의 교체만 다시 연다.
    const replacing = controller && (previous || requested);
    previous = controller;
    if (replacing && !reloading) {
      reloading = true;
      reloadWhenSafe();
    } else if (controller && phase === 'first') showPhase('idle');
  });
  registerApp().catch(() => {});  // 설정에서 다시 누르면 등록부터 재시도한다.
}
