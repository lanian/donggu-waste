// 앱 모듈과 보관함이 준비되기 전에도 초기 화면만으로 수동 복구가 가능하다.
(() => {
  const root = document.getElementById('mobile-start');
  if (!root) return;
  const started = performance.now();
  const handle = setInterval(() => {
    const current = document.getElementById('start-elapsed');
    if (!current) { clearInterval(handle); return; }
    current.textContent = Math.floor((performance.now() - started) / 1000) + '초 경과';
  }, 1000);
  const failed = (event) => {
    if (!root.isConnected || event.target?.tagName !== 'SCRIPT') return;
    document.getElementById('start-stage').textContent = '앱 파일을 불러오지 못했습니다.';
    document.getElementById('start-help').textContent = '연결을 확인한 뒤 다시 불러오세요. 앱을 삭제하면 미전송 기록이 사라질 수 있습니다.';
  };
  addEventListener('error', failed, true);
  document.getElementById('start-retry').addEventListener('click', (event) => {
    event.preventDefault();
    location.reload();
  });
  addEventListener('load', () => removeEventListener('error', failed, true), { once: true });
})();
