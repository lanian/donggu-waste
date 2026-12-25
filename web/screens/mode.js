// 휴대폰 화면: 사용 방식 선택
import { appLogo, ask, btn, commit, go, h, render, st } from '../core.js';

function screenMode() {
  const pick = async (mode, route = '#/home') => {
    if (mode === 'SOLO' && !(await ask('이 휴대폰만으로 쓰면 접수 원본이 이 휴대폰에만 저장됩니다. 분실·고장·데이터 삭제 시 원본까지 사라지므로 매일 백업 파일을 만들어 안전한 곳에 보관해야 합니다.', '이 휴대폰만으로 시작', { title: '이 휴대폰만으로 사용' }))) return;
    st.mode = mode;
    if (await commit()) { go(route); render(); }
  };
  return h('main', {},
    h('header', { class: 'bar' }, appLogo(), h('h1', { class: 'bar-title' }, '사용 방식 선택')),
    h('section', { class: 'card mode-card' },
      h('h2', {}, '수거팀 현장 업무'),
      h('p', { class: 'small' }, '시작 설정 2단계 · 배차 받기'),
      h('p', {}, '팀 목록 QR이 인쇄된 배차표와 별도 열쇠 쪽지가 있으면 두 장을 준비하세요. 팀과 날짜를 확인한 뒤 수거를 기록할 수 있습니다.'),
      btn('종이 배차표에서 목록 받기', () => pick('PC', '#/guest-list/paper'), 'primary big'),
      btn('수거팀으로 시작', () => pick('PC'), 'big'),
      h('p', { class: 'small' }, '개인 휴대폰으로 바로 시작하세요. 기기 등록은 설정에서 선택할 수 있습니다.'),
      h('p', { class: 'small' }, '기관 업무폰이면 시작한 뒤 설정 → 관리자 설정 → [기기 등록]을 하세요. 등록해 두어야 잃어버렸을 때 PC에서 [분실 처리]로 막을 수 있습니다.')),
    h('section', { class: 'card mode-card' },
      h('h2', {}, '이 휴대폰만으로 사용'),
      h('p', {}, '전화 접수 등록부터 연락·수거 기록까지 이 휴대폰에서 모두 합니다. PC가 필요 없습니다.'),
      h('p', { class: 'small' }, '원본이 이 휴대폰에만 있으므로 매일 암호화 백업이 필요합니다. 여러 휴대폰이 같은 접수를 나눠 처리할 수는 없습니다.'),
      btn('이 휴대폰만으로 사용', () => pick('SOLO'), 'big')),
    h('p', { class: 'small' }, '사용 방식은 자료가 없을 때만 설정 화면에서 바꿀 수 있습니다.'));
}

// ------------------------------------------------------------ 단독 모드 홈

export {
  screenMode,
};
