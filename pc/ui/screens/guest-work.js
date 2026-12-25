import { api, btn, chip, h } from '../core.js';
import qrcode from '/web/vendor/qrcode.mjs';

function acknowledgment(result) {
  const qr = qrcode(0, 'M');
  qr.addData(result.ack, 'Byte');
  qr.make();
  const text = h('textarea', {readonly:true, rows:3, 'aria-label':'PC 반영 확인 코드', value:result.ack});
  return h('section', {}, h('h3', {}, '휴대폰에서 PC 반영 확인'),
    h('p', {}, '이 파일의 기록을 모두 반영했습니다. 휴대폰 배차의 현장 기록에서 [PC 반영 확인 QR 읽기]를 누르세요.'),
    h('img', {src:qr.createDataURL(5, 20), alt:'PC 반영 확인 QR', style:'max-width:100%;height:auto;image-rendering:pixelated'}),
    result.ack_pc ? h('p', {}, '이전 배차 연결용 PC 지문 '+result.ack_pc+' · 휴대폰에 표시된 지문과 대조하세요.') : null,
    h('details', {}, h('summary', {}, '카메라 없이 확인 코드 사용'), text,
      btn('확인 코드 복사', async () => {
        try { await navigator.clipboard.writeText(result.ack); }
        catch { text.focus(); text.select(); }
      })));
}

const closedNotice = date => h('p', {class:'notice warn'}, '이미 마감한 날('+date+')의 결과입니다. 수거 결과와 하차는 마감 후 수정으로 표시됩니다. 반영한 뒤 ',
  h('a', {href:'#/close?date='+date}, '일일 마감'), '에서 다시 [마감 기록]을 누르세요.');

// 파일을 읽고 미리보는 동안 새 파일을 고르거나 취소할 수 있다. 반영 중에는 같은 선택을 유지한다.
export function guestWorkCard(active, afterApply) {
  const output = h('div'), status = h('p', { role: 'status', class: 'small' });
  const error = h('p', { role: 'alert', class: 'err' });
  const picker = h('input', { type: 'file', accept: '.dgwork', 'aria-label': '현장 업무 결과 파일',
    onchange: () => {
      const file = picker.files[0]; picker.value = '';
      if (file && !picker.disabled) preview(file);
    } });
  const card = h('section', { class: 'card', 'aria-label': '현장 업무 결과 확인' },
    h('h2', {}, '현장 업무 결과 확인'),
    h('p', { class: 'muted' }, '수거팀이 보낸 현장 업무 결과 파일(.dgwork)을 고르세요. 내용을 확인하고 반영하면 PC 업무 기록에 저장됩니다.'),
    h('label', { class: 'btnlike primary' }, '현장 결과 파일 고르기', picker), status, error, output);
  let generation = 0, request;
  function clear() {
    ++generation;
    request?.abort();
    status.textContent = ''; error.textContent = ''; output.replaceChildren();
  }
  const cancel = () => { clear(); picker.focus(); };
  async function preview(file, confirmedLabels = [], finished = []) {
    clear();
    const mine = generation;
    const current = () => mine === generation && active() && card.isConnected;
    const controller = request = new AbortController();
    const cancelButton = btn('취소', cancel);
    status.textContent = '현장 결과를 확인하는 중…';
    output.append(cancelButton);
    try {
      if (!/\.dgwork$/i.test(file.name))
        throw new Error('휴대폰에서 만든 현장 업무 결과 파일(.dgwork)을 선택하세요.');
      if (file.size > 4 * 1024 * 1024) throw new Error('현장 결과 파일은 4MB까지 열 수 있습니다.');
      const raw = await file.text();
      if (!current()) return;
      let envelope;
      try { envelope = JSON.parse(raw); } catch { /* 파일 일부가 담긴 파서 오류는 표시하지 않는다. */ }
      if (envelope?.schema !== 'dg.guest-return/1' || Object.keys(envelope).length !== 4 ||
          !['ticket', 'iv', 'ciphertext'].every(k => typeof envelope[k] === 'string' && envelope[k]))
        throw new Error('현장 업무 결과 파일 형식이 맞지 않습니다. 휴대폰에서 만든 .dgwork 파일을 선택하세요.');
      const body = {file:envelope, request_ack:true, confirmed_labels:confirmedLabels, ...(finished.length ? {finished} : {})};
      const result = await api('guest-work-preview', { method: 'POST', body,
        signal: controller.signal, retry: false });
      if (!current()) return;
      const ended = result.rows.filter(row => row.finished).length;
      const fresh = result.rows.filter(row => !row.duplicate && !row.held && !row.finished).length;
      const held = result.rows.filter(row => row.held).length;
      const heldText = (ended ? ' · 보류 끝내기 ' + ended + '건' : '') + (held ? ' · 보류 ' + held + '건' : '');
      status.textContent = result.crew + ' · ' + result.work_date + ' · 반영 예정 ' + fresh + '건'+heldText;
      const list = h('ul', { 'aria-label': '현장 기록별 반영 내용' }, ...result.rows.map(row =>
        h('li', {}, h('strong', {}, row.label), ' ', row.duplicate ? chip('이미 반영', 'neutral') : null,
          row.held ? chip('보류', 'warn') : null,
          row.finished ? chip('PC에서 처리함', 'info') : null,
          h('p', { style: 'white-space:pre-wrap' }, row.detail),
          row.held ? h('p', {}, row.held) : null,
          row.confirm_labels ? btn('이 건의 실물 배출표 확인', () => {
            if (!picker.disabled) preview(file, [...new Set([...confirmedLabels, row.confirm_labels])], finished);
          }) : null,
          row.can_finish ? btn('PC에서 처리함 · 보류 끝내기', () => {
            if (!picker.disabled) preview(file, confirmedLabels, [...new Set([...finished, row.can_finish])]);
          }) : null)));
      const again = () => preview(file, confirmedLabels, finished);
      const apply = btn('확인한 결과 반영', async () => {
        if (!current() || picker.disabled) return;
        picker.disabled = apply.disabled = cancelButton.disabled = true;
        status.textContent = '확인한 현장 결과를 반영하는 중…';
        try {
          const saved = await api('guest-work-apply', { method: 'POST', retry: false,
            body: { ...body, preview_token: result.preview_token } });
          if (!current()) return;
          clear();
          status.textContent = '반영 ' + saved.applied + '건 · 이미 반영 ' + saved.duplicates + '건' +
            (saved.finished ? ' · 보류 끝냄 '+saved.finished+'건' : '') + (saved.held ? ' · 보류 '+saved.held+'건' : '');
          if (result.closed && saved.applied) output.append(closedNotice(result.work_date));
          if (saved.ack) output.append(acknowledgment(saved));
          if (saved.held) output.append(h('p', {}, '보류 사유를 해결한 뒤 같은 파일을 다시 확인하세요.'), btn('다시 미리보기', again, 'primary'));
          picker.disabled = false; picker.focus();
          afterApply();
        } catch (e) {
          if (!current()) return;
          picker.disabled = cancelButton.disabled = false;
          status.textContent = '';
          error.textContent = e.message;
          output.replaceChildren(btn('다시 미리보기', again, 'primary'), cancelButton);
          output.querySelector('button').focus();
        }
      }, 'primary');
      output.replaceChildren(...(result.closed && fresh ? [closedNotice(result.work_date)] : []), list,
        h('div', { class: 'row' }, fresh || ended ? apply : null, held ? btn('다시 미리보기', again) : null, cancelButton));
      if (result.ack) output.append(acknowledgment(result));
    } catch (e) {
      if (!current()) return;
      status.textContent = '';
      error.textContent = e.message;
      const canRetry = e instanceof TypeError || e.status >= 500;
      output.replaceChildren(...(canRetry ? [btn('다시 미리보기', () => preview(file, confirmedLabels, finished), 'primary')] : []), cancelButton);
    }
  }
  return card;
}
