// 휴대폰 화면: 단독 자료, 기기 연결 기록과 배차 QR·현장 접수 백업·복원
import * as B from '../backup.js';
import * as F from '../field.js';
import * as S from '../store.js';
import { ago, ask, backBtn, btn, commit, emptyState, ERR, errMsg, flowSteps, footBar, go, h, isSolo, msgBox, pcStops, say, setSt, settleWrites, st, toast, todayKST, ui } from '../core.js';
import { APP_VERSION } from '../app.js';
import { closeCheckBox } from './stoplist.js';

async function guestRecords() {
  const [journal, list] = await Promise.all([S.getSecure('guestWorkJournal'), S.getSecure('guestList')]);
  return B.guestSnapshot(journal ?? [], list, todayKST());
}

async function screenBackup() {
  const owner = st;
  const work = await guestRecords().catch(() => null);
  if (!owner || owner !== st) return h('main');
  const active = () => st === owner && S.isUnlocked() && make.isConnected;
  const BSTEPS = ['비밀번호 정하기', '파일 만들기', '안전한 곳에 보관'];
  let flow = flowSteps(BSTEPS, ui.backupDone ? 2 : 0);
  ui.backupDone = false;
  // 정리 뒤 남긴 미회수 사진(keptPhotos)도 담는다: 빠뜨리면 휴대폰을 잃었을 때 그 사진은 복구할 수 없다
  const photoIds = F.backupPhotoIds(st);
  const msg = msgBox();
  const pw1 = h('input', { type: 'password', placeholder: '백업 비밀번호 (12자 이상)', class: 'search', autocomplete: 'new-password' });
  const pw2 = h('input', { type: 'password', placeholder: '한 번 더', class: 'search', autocomplete: 'new-password' });
  const withPhotos = h('input', { type: 'checkbox', checked: true });
  const make = btn('암호화 백업 파일 만들기', async () => {
    if (pw1.value.length < 12) return say(msg, '백업 비밀번호는 12자 이상으로 정해 주세요(PC 백업과 같은 기준).', true);
    if (pw1.value !== pw2.value) return say(msg, '두 번 입력한 비밀번호가 다릅니다.', true);
    make.disabled = restore.disabled = true; say(msg, '암호화하는 중…');
    try {
      await settleWrites();
      if (!active()) return;
      const guest = await guestRecords();
      const hasGuest = !!(guest.journal.length || guest.list);
      const photos = {}, gone = [];
      if (withPhotos.checked) for (const pid of F.backupPhotoIds(owner)) {
        const b = await S.getSecureBytes('ph:' + pid);
        if (b) photos[pid] = B.b64(b); else gone.push(pid);
      }
      // 사진 없이 만든 백업을 복원한 휴대폰에는 사진 기록만 있고 원본이 없다. 그 사진 때문에 백업을 통째로 못 만들면
      // 남은 기록·사진까지 지킬 수 없으므로, 빠지는 장수를 알리고 물은 뒤 나머지만 담는다(말없이 빼지는 않는다).
      if (gone.length) {
        if (!active()) return;
        const kept = Object.keys(photos).length;
        const text = `사진 ${gone.length}장의 원본이 이 휴대폰에 없습니다(사진 없이 만든 백업을 복원했거나 저장되지 않은 사진). ` +
          `그 사진을 빼고 ${kept ? `나머지 ${kept}장과 ` : ''}기록을 백업할까요?`;
        if (!(await ask(text, '빼고 백업', { title: '원본이 없는 사진' }))) { if (active()) say(msg, '백업을 만들지 않았습니다.'); return; }
        if (!active()) return;
      }
      const at = new Date().toISOString();
      const { intakeDraft, ...state } = owner;
      const bytes = await B.makeBackup({ format: 'dg.backup/1', created_at: at, app_version: APP_VERSION, state, photos,
        ...(hasGuest ? {guest} : {}) }, pw1.value);
      if (!active()) return;
      const name = `DG_B_${todayKST().replace(/-/g, '')}_${at.slice(11, 16).replace(':', '')}.dgb`;
      const file = new File([bytes], name, { type: 'application/octet-stream' });
      let sent = false;
      // 공유 창은 개인 메신저·클라우드로 바로 보낼 수 있어 단독 방식에서만 쓴다(PC 연결 방식은 내려받기만)
      if (isSolo() && !hasGuest && navigator.canShare && navigator.canShare({ files: [file] })) {
        try { await navigator.share({ files: [file], title: '수거 업무 백업' }); sent = true; }
        catch (e) { if (e.name === 'AbortError') { say(msg, '백업을 취소했습니다.'); make.disabled = false; return; } }
      }
      if (!sent) { const u = URL.createObjectURL(file); const a = h('a', { href: u, download: name }); document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(u), 30000); }
      if (!active()) return;
      st.lastBackupAt = at; await commit();
      pw1.value = pw2.value = '';
      ui.backupDone = true; flow.replaceWith(flow = flowSteps(BSTEPS, 2));
      say(msg, `백업 파일 ${name} (${(bytes.length / 1024).toFixed(0)}KB)을 만들었습니다. ` +
        (hasGuest ? B.guestTotals(guest)+' 포함. ' : '') + (gone.length ? `원본이 없는 사진 ${gone.length}장은 담지 못했습니다. ` : '') +
        '업무 메일이나 승인된 저장 매체에 보관하세요.');
    } catch (e) { say(msg, '백업 실패: ' + errMsg(e), true); }
    finally { make.disabled = restore.disabled = false; }
  }, 'primary big');

  const fileIn = h('input', { type: 'file', accept: '.dgb,application/octet-stream' });
  const rpw = h('input', { type: 'password', placeholder: '백업 비밀번호', class: 'search', autocomplete: 'off' });
  const rmsg = msgBox();
  const restore = btn('백업에서 복원', async () => {
    const file = fileIn.files && fileIn.files[0];
    if (!file) return say(rmsg, '백업 파일을 골라 주세요.', true);
    make.disabled = restore.disabled = true;
    say(rmsg, '확인하는 중…');
    try {
      const obj = await B.openBackup(new Uint8Array(await file.arrayBuffer()), rpw.value);
      if (!active()) return;
      const guest = obj.guest ? B.guestSnapshot(obj.guest.journal, obj.guest.list, todayKST()) : null;
      const n = (obj.state.requests || []).length;
      if ((obj.state.mode || 'SOLO') !== st.mode) { say(rmsg, '다른 사용 방식(PC 연결/단독)의 백업입니다. 같은 방식에서만 복원할 수 있습니다.', true); return; }
      const when = obj.created_at.slice(0, 16).replace('T', ' ');
      const text = isSolo() ? `${when} 백업 (접수 ${n}건)으로 저장된 단독 자료를 바꿉니다. 지금 휴대폰에만 저장된 단독 기록은 사라집니다. 작성 중인 일반 접수 초안은 유지됩니다.`
        : `${when} 백업 (기록 ${(obj.state.events || []).length}건)을 이 휴대폰 자료와 합칩니다. 지금 휴대폰의 기록·PC 반영 확인은 그대로 남고, 기록 번호는 이어서 씁니다(PC에 이미 보낸 번호를 다시 쓰지 않음).`;
      const info = guest ? ' '+B.guestTotals(guest)+'을 현재 기록과 합칩니다. 현재 배차는 유지합니다.' :
        isSolo() ? '' : ' 이 파일에는 배차 QR 기록과 배차 없는 현장 접수가 없습니다.';
      // 파일에도 이 휴대폰에도 원본이 없는 사진은 복원해도 보낼 수 없다. PC가 이미 회수한 사진은 원본이 없어도 되므로 세지 않는다.
      const recovered = new Set([...(obj.state.recoveredPhotos || []), ...(st.recoveredPhotos || [])]);
      let lacking = 0;
      for (const pid of F.backupPhotoIds(obj.state)) {
        if (recovered.has(pid) || (obj.photos || {})[pid]) continue;
        if (!(await S.getSecureBytes('ph:' + pid).catch(() => null))) lacking++;
      }
      if (!active()) return;
      const photoNote = !lacking ? '' : ` ${isSolo() ? '사진' : 'PC가 아직 회수하지 않은 사진'} ${lacking}장의 원본이 이 파일에도 이 휴대폰에도 없습니다. 복원해도 그 사진은 보낼 수 없습니다.`;
      if (!(await ask(text + info + photoNote, '복원하기', { title: '백업에서 복원' }))) { say(rmsg, ''); return; }
      await settleWrites();
      if (!active()) return;
      const field = guest ? B.mergeGuest(await guestRecords(), guest) : {};
      const merged = F.mergeRestore(owner, { ...emptyState(), ...obj.state, mode: obj.state.mode || owner.mode });
      const state = { ...emptyState(), ...merged, lastBackupAt: obj.created_at };
      // 일반 접수 초안은 파일에 넣지 않는다. 기기에 남아 있는 편집본도 복원으로 덮어쓰지 않는다.
      state.intakeDraft = owner.intakeDraft ?? null;
      const photos = Object.entries(obj.photos || {}).map(([pid,b]) => ['ph:' + pid, B.unb64(b)]);
      await S.restoreSecure({state, ...field}, photos, active);
      if (st !== owner || !S.isUnlocked()) return;
      setSt(state);
      toast(guest ? '복원했습니다 · '+B.guestTotals(guest) :
        isSolo() ? `복원했습니다 (접수 ${n}건)` : `복원했습니다 (기록 ${st.events.length}건 · 다음 기록 번호 ${st.seq + 1})`); go('#/home');
    } catch (e) { say(rmsg, e?.name === 'QuotaExceededError' ? ERR.STORAGE_LOW : errMsg(e), true); }
    finally { make.disabled = restore.disabled = false; }
  }, 'big');

  pw1.addEventListener('input', () => flow.replaceWith(flow = flowSteps(BSTEPS, pw1.value.length >= 12 ? 1 : 0)));
  return h('main', { class: 'with-dock' },
    h('header', { class: 'bar' }, backBtn(), h('h1', { class: 'bar-title' }, '백업·복원')),
    isSolo() ? closeCheckBox() : null,  // 단독 방식의 하루 마감(백업) 화면에도 해당하는 마감 점검
    flow,
    isSolo() ? null : h('section', { class: 'card callout info' }, h('h2', {}, 'PC 연결 방식의 안전용 백업'),
      h('p', { class: 'small' }, '휴대폰 고장·초기화에 대비한 예비본입니다. 업무 PC에 반영할 파일은 [결과 보내기]에서 만드세요. 받은 목록과 주민 정보가 포함되므로 승인된 보안 매체에만 보관하세요.')),
    h('section', { class: 'card' }, h('h2', {}, h('span', { class: 'stepno' }, '1'), '백업 만들기'),
      h('p', { class: 'small' }, `마지막 백업: ${ago(st.lastBackupAt)} · ` + (isSolo() ? `접수 ${st.requests.length}건` : `목록 ${pcStops().length}곳 · 기록 ${st.events.length}건`) + ` · 사진 ${photoIds.length}장`),
      !work ? h('p',{class:'msg err'},'현장 기록을 읽지 못했습니다. 현재 상태로는 백업할 수 없습니다.') :
        (work.journal.length || work.list) ? h('p',{class:'small'},B.guestTotals(work)+' · 배차 QR과 현장 접수의 사진은 기록과 함께 저장됩니다.') : null,
      st.intakeDraft ? h('p', { class: 'callout warn small' }, '작성 중인 일반 접수 초안은 이 휴대폰에만 남습니다. 다른 폰으로 옮기려면 먼저 접수를 저장하세요.') : null,
      h('p', { class: 'small' }, '백업 파일은 백업 비밀번호로 암호화됩니다. 비밀번호를 잊으면 복원할 수 없으니 기관 기준에 따라 따로 보관하세요. 개인 메일·메신저·공개 클라우드에는 올리지 마세요.'),
      pw1, pw2, h('label', { class: 'check' }, withPhotos, work?.journal.length ? ' 일반 사진도 포함' : ' 사진 포함'), msg),
    isSolo() ? h('section', { class: 'card' }, h('h2', {}, 'PC로 옮기기'), h('p', { class: 'small' }, '이 백업을 승인된 보안 매체로 PC에 옮긴 뒤 [결과 가져오기 → 휴대폰 단독 방식 자료 옮기기]에서 열면 단독 방식의 접수·수거 기록·사진·하차가 반영됩니다. 기존 접수는 덮어쓰지 않습니다.'),
      work?.journal.length ? h('p', { class: 'small' }, '배차 QR의 기록과 배차 없는 현장 접수는 휴대폰에서 별도 결과 파일을 만들어 PC로 전달하세요.') : null) : null,
    h('section', { class: 'card' }, h('h2', {}, isSolo() ? '복원 (새 휴대폰으로 옮길 때)' : '복원 (이 휴대폰 자료가 지워졌을 때)'), fileIn, rpw, restore, rmsg),
    footBar(make));
}

// ------------------------------------------------------------ 지도 (온라인 바탕 지도, 개인정보는 보내지 않음)

export {
  screenBackup,
};
