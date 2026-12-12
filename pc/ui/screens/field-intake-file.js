import { btn, grid, h, kst } from '../core.js';

export function fieldIntakeFileCard(active, afterApply) {
  const picker = h('input', { type: 'file', accept: '.dgintake', 'aria-label': '현장 접수 파일' });
  const password = h('input', { type: 'password', autocomplete: 'off', maxlength: 512, 'aria-label': '파일 비밀번호' });
  const status = h('p', { role: 'status', class: 'small' });
  const error = h('p', { role: 'alert', class: 'err' });
  const details = h('div');
  const preview = btn('미리보기', showPreview);
  let generation = 0;

  const card = h('section', { class: 'card', 'aria-label': '배차 없는 현장 접수 가져오기' },
    h('h2', {}, '배차 없는 현장 접수 가져오기'),
    h('p', { class: 'muted' }, '휴대폰에서 내보낸 .dgintake 파일을 선택하고, 내보낼 때 정한 파일 비밀번호를 입력하세요.'),
    h('div', { class: 'row' }, h('label', {}, '현장 접수 파일 ', picker),
      h('label', {}, '파일 비밀번호 ', password), preview),
    status, error, details);
  function reset() {
    ++generation;
    status.textContent = ''; error.textContent = ''; details.replaceChildren();
    preview.disabled = false;
  }
  const current = (version) => version === generation && active() && card.isConnected;
  picker.addEventListener('change', reset);
  password.addEventListener('input', reset);

  async function send(raw, pass, token) {
    const headers = { 'Content-Type': 'application/octet-stream', 'X-DG-CSRF': '1', 'X-DG-Pass': pass };
    if (token) headers['X-DG-Review'] = token;
    const response = await fetch('/api/import/field-intakes' + (token ? '' : '?preview=1'), {
      method: 'POST', credentials: 'same-origin', headers, body: raw,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || '파일을 가져오지 못했습니다. 다시 시도해 주세요.');
    return data;
  }

  async function showPreview() {
    reset();
    const version = generation;
    try {
      const file = picker.files[0];
      if (!file) { picker.focus(); throw new Error('휴대폰 현장 접수 파일을 선택하세요.'); }
      if (file.size > 2 * 1024 * 1024) throw new Error('현장 접수 파일은 2MB까지 가져올 수 있습니다.');
      const passBytes = new TextEncoder().encode(password.value);
      if (!passBytes.length || passBytes.length > 512) { password.focus(); throw new Error('휴대폰에서 정한 파일 비밀번호를 입력하세요.'); }
      const pass = btoa(String.fromCharCode(...passBytes));
      preview.disabled = true;
      status.textContent = '접수 내용을 확인하고 있습니다…';
      const raw = await file.arrayBuffer();
      if (!current(version)) return;
      const result = await send(raw, pass);
      if (!current(version)) return;
      status.textContent = `${result.work_date} · 새 접수 ${result.new}건 · 이미 반영 ${result.already}건`;
      const checkDong = result.rows.filter(row => row.check_dong).length;
      if (checkDong) status.textContent += ` · 행정동 확인 ${checkDong}건. 반영 후 ‘현장 접수 확인’에서 담당 동을 확인하세요.`;
      const apply = btn('확인한 접수 반영', async () => {
        if (!current(version)) return;
        apply.disabled = picker.disabled = password.disabled = preview.disabled = true;
        error.textContent = '';
        status.textContent = '확인한 접수를 PC에 반영하고 있습니다…';
        try {
          const saved = await send(raw, pass, result.preview_token);
          if (!current(version)) return;
          picker.value = ''; password.value = ''; reset();
          status.textContent = `새 접수 ${saved.added}건 반영 · 이미 반영 ${saved.already}건. 접수 목록의 ‘현장 접수 확인’에서 확인하세요.`;
          afterApply();
        } catch (err) {
          if (!current(version)) return;
          reset(); error.textContent = err.message + ' 파일을 다시 미리 보세요.';
        } finally {
          picker.disabled = password.disabled = preview.disabled = false;
        }
      }, 'primary');
      details.replaceChildren(grid(['순번', '접수 시각', '처리', '접수 내용'], result.rows.map((row, i) =>
        [i + 1, kst(row.received_at), row.duplicate ? '이미 반영' : row.check_dong ? '행정동 확인 필요' : '미배정으로 접수', row.detail])),
      result.new ? apply : h('p', {}, '파일의 모든 접수가 이미 PC에 있습니다.'));
    } catch (err) {
      if (current(version)) { status.textContent = ''; error.textContent = err.message; }
    } finally {
      if (current(version)) preview.disabled = false;
    }
  }
  return card;
}
