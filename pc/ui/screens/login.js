// PC 화면: 로그인
import { api, btn, go, h, post, render, setBoot, wrap } from '../core.js';

async function screenLogin(initialState) {
  const st = initialState ?? await api('state', { timeoutMs: 10_000 });
  // 다른 PC: 첫 관리자는 서버 PC 본체에서만 만들 수 있다(서버도 막는다). 양식 대신 안내와 다시 확인 단추만 보인다.
  if (st.setup_needed && st.setup_here === false) {
    return h('main', { class: 'login-wrap' },
      h('div', { class: 'login card' }, h('h1', { class: 'sr-only' }, '첫 관리자 설정 필요'),
        h('div', { class: 'brand' }, h('span', { class: 'logo' }, '동'), h('div', {}, h('strong', {}, '동구 대형폐기물 관리시스템'), h('small', {}, '접수·배차·수거 업무 (PC)'))),
        h('p', {}, '아직 관리자 계정이 없습니다. 첫 관리자 계정은 서버 PC 본체에서 업무 화면을 열어 만드세요.'),
        h('p', { class: 'muted' }, '본체에서 만든 뒤 아래 단추를 누르면 이 PC에서 로그인할 수 있습니다.'),
        btn('다시 확인', () => { setBoot(null); render(); }, 'primary block')));
  }
  const user = h('input', { placeholder: '아이디', autocomplete: 'username', value: st.setup_needed ? 'admin' : '' });
  const dname = st.setup_needed ? h('input', { placeholder: '이름 (예: 홍길동 주무관)' }) : null;
  const pw = h('input', { type: 'password', placeholder: '비밀번호', autocomplete: st.setup_needed ? 'new-password' : 'current-password' });
  const pw2 = st.setup_needed ? h('input', { type: 'password', placeholder: '비밀번호 한 번 더', autocomplete: 'new-password' }) : null;
  const msg = h('p', { class: 'msg' });
  const go1 = wrap(async () => {
    if (st.setup_needed && pw.value !== pw2.value) throw new Error('두 번 입력한 비밀번호가 다릅니다.');
    // 새 쿠키가 적용되기 전에 이전 로그인에서 대기하던 외형 저장을 폐기한다.
    setBoot(null, { sessionChanged: true });
    if (st.setup_needed) {
      await post('setup', { username: user.value, display_name: dname.value, password: pw.value });
      setBoot(null);
      return go('#/settings/start');
    } else await post('login', { username: user.value, password: pw.value });
    setBoot(null); render();
  }, msg);
  (pw2 || pw).addEventListener('keydown', (e) => { if (e.key === 'Enter') go1(); });
  user.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); (dname || pw).focus(); } });
  pw.addEventListener('keydown', (e) => { if (e.key === 'Enter' && pw2) { e.preventDefault(); pw2.focus(); } });
  setTimeout(() => {
    const target = st.setup_needed ? dname : user;
    const active = document.activeElement;
    const editing = target.closest('.login')?.contains(active) && active.matches('input, button, select, textarea, a');
    if (target.isConnected && !editing) target.focus();
  }, 30);
  return h('main', { class: 'login-wrap' },
    h('section', { class: 'login-intro', 'aria-labelledby': 'login-intro-title' },
      h('p', { class: 'login-eyebrow' }, 'DONGGU WASTE MANAGEMENT'),
      h('h2', { class: 'login-intro-title', id: 'login-intro-title' }, '매일의 수거 업무를', h('br'), '더 명확하게.'),
      h('p', { class: 'login-intro-copy' }, '접수부터 배차, 수거와 마감까지.', h('br'), '동구 대형폐기물 업무를 한곳에서 관리합니다.'),
      h('ol', { class: 'login-flow', 'aria-label': '주요 업무 흐름' },
        ...['접수 확인', '배차·수거', '정산·마감'].map((label, index) => h('li', {}, h('span', { class: 'login-flow-index', 'aria-hidden': 'true' }, String(index + 1).padStart(2, '0')), h('span', { class: 'login-flow-label' }, label))))),
    h('div', { class: 'login card' }, h('h1', { class: 'sr-only' }, st.setup_needed ? '관리자 계정 만들기' : '로그인'),
    h('div', { class: 'brand' }, h('span', { class: 'logo' }, '동'), h('div', {}, h('strong', {}, '동구 대형폐기물 관리시스템'), h('small', {}, '접수·배차·수거 업무 (PC)'))),
    h('p', { class: 'muted' }, st.setup_needed ? '시작 설정 1단계 · 운영 관리자 계정을 만드세요. 비밀번호는 10자 이상이며, 아이디를 넣거나 같은 글자를 되풀이할 수 없습니다. 다음 화면에서 수거팀을 설정합니다.' : '아이디와 비밀번호를 입력하세요.'),
    h('label', { class: 'f' }, '아이디', user), dname && h('label', { class: 'f' }, '이름', dname), h('label', { class: 'f' }, '비밀번호', pw), pw2 && h('label', { class: 'f' }, '비밀번호 확인', pw2),
    btn(st.setup_needed ? '관리자 계정 만들기' : '로그인', go1, 'primary block'), msg,
    h('p', { class: 'muted small' }, '이 화면은 이 PC 안에서만 열립니다. 자료는 암호화된 DB에 저장되고, 모든 변경은 작업자와 함께 기록됩니다.')));
}

// ------------------------------------------------------------ 내 계정 (비밀번호 변경)

export {
  screenLogin,
};
