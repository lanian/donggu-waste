import { TEXT_SIZES, btn, currentTextSize, h, handoff, msgBox, photoJpeg, render, say, setTextSize, startCamera, stepFlush, stopCamera, toast } from '../core.js';
import { markAcknowledged, removableWorkIds, removeAcknowledged, verifyWorkAck } from '../guest-ack.js';
import { collectEntry, collectionNeedsReason, createWorkFile, draftForKind, editingInRange, intakeEntry, outcome, unloadEntry, updateWorkDraft, workDrafts, workFileRanges } from '../guest-work.js';
import { draftName, fieldIntakeRoute, frozenDraft, recordGroupDate, recordGroupName, recordStage, savedCollection } from './guest-records.js';
import { localIntakeFileActions } from './local-intake-file.js';
import { feeCatalogue, pickSeveralFees } from './guest-fee-picker.js';

import { guestVisits, isGuestWork as workList } from '../guest-list.js';
import { BUILTIN_FEES } from '../fees-data.js';
import { DONGGU_DONGS, suggestDong } from '../juso.js';
import { matchText, qtyText, quoteFees, won } from '../fees.js';
const newItem = (addition) => addition ? {name:'', qty:'1', collected:'1'} : {name:'', qty:'1'};
const pickupCount = (value, min = 0) => {
  const count = Number(value);
  return /^\d+$/.test(String(value)) && count >= min && count <= 9999 ? count : null;
};
const labelBasis = values => JSON.stringify([values.confirmed, values.qty, values.additions]);
const collectedCount = values => [...values.qty, ...values.additions.map(row => row.collected)].reduce((n, qty) => n + (Number(qty) || 0), 0);
function recordedOutcome(entry, acknowledged) {
  const labels = collectedCount(entry) > 0 && !entry.labels_checked && !acknowledged ? ' · 배출표 확인 대기' : '';
  return outcome(entry) + labels + (entry.photos?.length ? ' · 사진 '+entry.photos.length+'장' : '');
}

// 한 폼으로 수거·접수·하차를 기록한다. 입력 도중 잠긴 경우에도 같은 초안 ID로 다시 연다.
function editWork({body, group, draft, address, update, active, finish, confirm, onRecordBack, backLabel, readOnly = false}) {
  const records = !!onRecordBack;
  const form = h('form', {class:'guest-work-form'}), content = h('div'), message = msgBox();
  const kind = draft.kind, values = structuredClone(draft.values);
  const title = {collection:'수거 결과',intake:'현장 접수',unload:'하차 기록'}[kind];
  const heading = h('h2', {tabindex:'-1'}, kind === 'collection' ? draft.seq+'번 수거 결과' : title);
  let summary, reasonInput, reasonError;
  const connected = () => active() && form.isConnected;
  const checkVisit = current => {
    if (kind === 'collection' && current.archivedStops?.includes(draft.seq))
      throw new Error('이 방문은 PC 반영 후 정리한 기록입니다. 배차 화면을 다시 여세요.');
  };
  // 연속 입력을 합치고, 완료·취소는 이미 시작한 초안 쓰기 뒤에 처리한다.
  let pending = Promise.resolve(), generation = 0, closing = false, dispatchChanged = false;
  let refreshLabels, refreshItems, focusInvalidItem, processingPhoto = false;
  const flushKey = Symbol('guest-work-draft');
  // 뒤로 가기·자동 잠금·업데이트도 초안 뒤에 이어지는 최종 저장까지 기다린다.
  const afterDraft = write => {
    const operation = pending.catch(() => {}).then(write);
    const flush = () => operation;
    const clear = () => { if (stepFlush.get(flushKey) === flush) stepFlush.delete(flushKey); };
    stepFlush.set(flushKey, flush);
    operation.then(clear, clear);
    return operation;
  };
  const saveDraft = () => {
    if (closing || readOnly) return;
    refreshItems?.();
    refreshLabels?.();
    const generationAtInput = ++generation, snapshot = structuredClone(values);
    pending = afterDraft(async () => {
      if (generationAtInput !== generation) return;
      await update(group.ticket, current => {
        checkVisit(current);
        updateWorkDraft(current, {...draft, values:snapshot});
      });
    });
    pending.catch(e => { if (connected()) say(message, e.message, true); });
  };
  function input(label, model, prop, options = {}) {
    const field = h('input', {type:'text', autocomplete:'off', ...options});
    field.value = model[prop];
    field.addEventListener('input', () => { model[prop] = field.value; saveDraft(); });
    return h('label', {}, label, field);
  }
  function pickupQuantity(confirmedLabel, model, prop, {name, ariaLabel, id, min = 0, getUnit}) {
    const quantityLabel = input(h('span',{class:'pickup-quantity-title'},name), model, prop,
      {inputmode:'numeric','aria-label':ariaLabel});
    const field = quantityLabel.querySelector('input'), confirmedField = confirmedLabel.querySelector('input');
    const remaining = h('p', {class:'pickup-remaining', id, 'aria-live':'polite'});
    for (const target of [confirmedField, field]) target.setAttribute('aria-describedby', id);
    const limitOf = () => pickupCount(confirmedField.value, min);
    function action(text, choose, label) {
      return btn(text, event => {
        const button = event.currentTarget;
        button.focus({preventScroll:true});
        if (closing || button.getAttribute('aria-disabled') === 'true') return;
        const count = pickupCount(model[prop]), next = choose(limitOf(), count);
        if (next === count) return;
        model[prop] = String(next);
        saveDraft();
      }, 'ghost', {'aria-label':label});
    }
    const less = action('−', (_, count) => count - 1, '수거 수량 줄이기');
    const more = action('+', (_, count) => count + 1, '수거 수량 늘리기');
    const all = action('전량 수거', limit => limit);
    const none = action('미수거', () => 0);
    function refresh() {
      const limit = limitOf(), count = pickupCount(model[prop]);
      const invalidCount = count === null || (limit !== null && count > limit);
      const valid = limit !== null && !invalidCount;
      confirmedField.setAttribute('aria-invalid', String(limit === null));
      field.setAttribute('aria-invalid', String(invalidCount));
      // 직접 입력 중에는 원문을 두고, 버튼으로 변경된 값만 현재 입력칸에 반영한다.
      const value = String(model[prop] ?? '');
      if (field.value !== value) field.value = value;
      less.setAttribute('aria-disabled', String(!valid || count === 0));
      more.setAttribute('aria-disabled', String(!valid || count === limit));
      all.setAttribute('aria-disabled', String(limit === null));
      none.setAttribute('aria-disabled', String(limit === null));
      let description;
      if (limit === null) description = '현장 수량을 '+min+'~9999 사이의 정수로 입력하세요.';
      else if (invalidCount) description = '수거 수량을 0~'+limit+' 사이의 정수로 입력하세요.';
      else description = '남음 '+qtyText(limit-count,getUnit());
      remaining.dataset.state = valid ? (limit === count ? 'complete' : 'remaining') : 'invalid';
      if (remaining.textContent !== description) remaining.textContent = description;
      return {confirmed:limit, collected:valid ? count : null};
    }
    return {
      controls:h('div',{class:'pickup-quantity-controls'},less,quantityLabel,more),
      status:h('div',{class:'pickup-row-status'},h('div',{class:'pickup-row-actions'},all,none),remaining), refresh,
    };
  }
  function itemList(rows, addition) {
    const cards = h('div', {class:'guest-item-cards', role:'group', 'aria-label':'담은 품목'});
    const listTitle = h('h3', {class:'guest-item-list-title'}, addition ? '현장 추가 품목' : '담은 품목');
    const summary = h('p', {class:'guest-item-total', role:'status'}), quantities = [], views = new Map();
    const table = BUILTIN_FEES, official = new Map(table.rows.map(rate => [rate.id, rate]));
    const selectedRate = row => row.fee_version_id === table.version_id && official.get(row.fee_rate_id);
    const applyRate = (row, rate) => Object.assign(row, {name:rate.name, fee_rate_id:rate.id, fee_version_id:table.version_id});
    const blank = row => !row.name.trim() && !row.fee_rate_id && !row.fee_version_id &&
      String(row.qty) === '1' && (!addition || String(row.collected) === '1');
    let editing = rows.find(row => !row.name.trim()) || (rows.length === 1 ? rows[0] : null);
    const filter = h('input', {type:'search', 'aria-label':'담은 품목 찾기', placeholder:'담은 품목명·규격 찾기', autocomplete:'off'});
    const countLabel = h('span', {role:'status'});
    const filterBar = h('label', {class:'guest-item-filter'}, countLabel, filter);
    function filterCards() {
      filterBar.hidden = rows.length < 8;
      if (filterBar.hidden) filter.value = '';
      const query = filter.value.trim();
      let shown = 0;
      for (const [row, view] of views) {
        const matches = !query || matchText(row.name + ' ' + (selectedRate(row)?.spec || ''), query);
        view.card.hidden = !matches;
        if (matches) shown++;
      }
      countLabel.textContent = query ? '전체 ' + rows.length + '개 중 ' + shown + '개 표시' : '전체 ' + rows.length + '개';
    }
    filter.addEventListener('input', filterCards);
    function open(row) {
      editing = row;
      for (const view of views.values()) view.expand();
    }
    function calculate() {
      for (const view of views.values()) view.update();
      const entered = rows.filter(row => row.name.trim());
      listTitle.hidden = !entered.length;
      summary.hidden = !entered.length;
      if (!entered.length) return;
      if (entered.some(row => pickupCount(row.qty, 1) === null)) {
        summary.textContent = '품목 수량은 1~9999 사이의 정수로 입력하세요.';
        return;
      }
      try {
        const chosen = entered.filter(selectedRate), quote = quoteFees(table, chosen);
        const pending = entered.length - chosen.length + quote.pendingCount;
        const amount = pending ? '단가 확인 대기 ' + pending + '종 · 확정 소계 ' + won(quote.confirmedSubtotal) : won(quote.total);
        summary.textContent = (addition ? '추가 품목 예상액' : '예상 수수료') + ' (감면 전) · ' + amount;
      } catch (error) { summary.textContent = error.message; }
    }
    function itemCard(row, index) {
      const field = h('input', {type:'text', value:row.name, maxlength:60, autocomplete:'off', placeholder:'예: 의자, 매트리스, ㅈㄹ'});
      const qty = input('품목 수량',row,'qty',{inputmode:'numeric'}), qtyField = qty.querySelector('input');
      const choices = h('div'), panelId = 'guest-item-editor-' + index;
      const title = h('strong'), detail = h('span', {class:'guest-item-detail'}), amount = h('b');
      const heading = btn([h('span', {class:'guest-item-copy'},title,detail), amount], () => {
        open(editing === row ? null : row);
      }, 'ghost guest-item-summary', {'aria-controls':panelId});
      const nameLabel = h('label', {}, '품목명', field);
      const panel = h('div', {id:panelId, class:'guest-item-editor'}, nameLabel, choices);
      let catalogue, previousOpen;
      function showChoices() {
        if (readOnly) return;
        const rate = selectedRate(row);
        if (rate) {
          choices.replaceChildren(btn('규격 다시 선택', () => {
            delete row.fee_rate_id; delete row.fee_version_id;
            saveDraft(); showChoices();
            (choices.querySelector('.guest-fee-option') || field).focus();
          }, 'ghost guest-fee-change'));
        } else {
          catalogue ??= feeCatalogue(match => {
            applyRate(row, match); field.value = row.name;
            saveDraft(); showChoices(); qtyField.focus();
          });
          choices.replaceChildren(catalogue.element);
          catalogue.search(row.name);
        }
      }
      field.addEventListener('input', () => {
        row.name = field.value;
        delete row.fee_rate_id; delete row.fee_version_id;
        saveDraft(); showChoices();
      });
      if (addition) {
        const quantity = pickupQuantity(qty, row, 'collected', {
          name:'추가 품목 수거 수량', id:'pickup-added-remaining-'+index, min:1,
          getUnit:() => selectedRate(row)?.unit_label || '개',
        });
        quantities.push(quantity);
        panel.append(h('div', {class:'pickup-pair'},qty,quantity.controls), quantity.status);
      } else panel.append(qty);
      if (rows.length > 1 || addition) panel.append(btn('품목 삭제', () => {
        if (closing || readOnly) return;
        rows.splice(index, 1);
        editing = rows[index] || rows[index-1] || null;
        paint(); saveDraft();
        const nextView = views.get(editing);
        if (filter.value && (!nextView || nextView.card.hidden)) {
          open(null); filter.focus();
        } else (nextView?.field || add).focus();
      }, 'ghost guest-item-remove'));
      function update() {
        const rate = selectedRate(row), count = pickupCount(row.qty, 1), unit = rate?.unit_label || '개';
        const qtyTextValue = count === null ? '수량 확인' : qtyText(count, unit);
        title.textContent = row.name.trim() || '새 품목';
        const detailText = [rate?.spec, row.name.trim() ? qtyTextValue : '이름 또는 규격 선택'];
        if (addition && row.name.trim()) detailText.push('수거 ' + (pickupCount(row.collected) === null ? '수량 확인' : qtyText(Number(row.collected), unit)));
        detail.textContent = detailText.filter(Boolean).join(' · ');
        amount.textContent = !row.name.trim() ? '' : count === null ? '수량 확인' :
          rate?.status === 'CONFIRMED' ? won(rate.price * count) : '단가 확인 대기';
        qtyField.setAttribute('aria-invalid', String(count === null));
        if (row.name.trim()) field.removeAttribute('aria-invalid');
      }
      function expand() {
        const expanded = editing === row;
        heading.setAttribute('aria-expanded', String(expanded)); panel.hidden = !expanded;
        if (expanded && !previousOpen) showChoices();
        previousOpen = expanded;
      }
      const label = (addition ? '추가 품목 ' : '품목 ') + (index + 1);
      const card = h('fieldset', {class:'guest-item-card' + (addition ? ' pickup-added-item' : '')},
        h('legend', {}, label), heading, panel);
      views.set(row, {card, field, qtyField, panel, heading, update, expand});
      expand();
      return card;
    }
    function paint() {
      quantities.length = 0; views.clear();
      cards.replaceChildren(...rows.map(itemCard));
      next.hidden = addition && !rows.length;
      filterCards();
      calculate();
    }
    function addOne() {
      if (closing || readOnly) return;
      const empty = rows.find(row => !row.name.trim());
      if (empty) {
        filter.value = ''; filterCards(); open(empty); views.get(empty).field.focus(); return;
      }
      if (rows.length >= 100) { say(message,'품목은 100개까지 추가할 수 있습니다.',true); return; }
      filter.value = ''; editing = newItem(addition); rows.push(editing);
      paint(); saveDraft(); views.get(editing).field.focus();
    }
    const add = btn(addition ? '현장 품목 추가' : '품목 추가', addOne, 'big');
    const next = addition ? btn('다음 품목 추가', addOne, 'ghost big') : add;
    const bulk = btn('여러 품목 담기', async () => {
      if (closing || readOnly) return;
      const empty = rows.filter(blank);
      const capacity = 100 - rows.length + empty.length;
      if (capacity <= 0) { say(message,'품목은 100개까지 추가할 수 있습니다.',true); return; }
      const existing = new Set(rows.map(selectedRate).filter(Boolean).map(rate => rate.id));
      const rates = await pickSeveralFees(existing, capacity);
      if (!rates.length || closing || readOnly || !connected()) return;
      let first;
      for (const rate of rates) {
        const row = empty.shift() || newItem(addition);
        if (!rows.includes(row)) rows.push(row);
        applyRate(row, rate); first ??= row;
      }
      filter.value = ''; editing = null; paint(); saveDraft(); views.get(first).heading.focus();
      toast(rates.length + '개 품목을 담았습니다.');
    }, 'ghost big');
    focusInvalidItem = () => {
      for (const [row, view] of views) {
        const quantity = pickupCount(row.qty, 1), collected = pickupCount(row.collected);
        let target, text;
        if (!row.name.trim()) { target = view.field; text = '품목명을 입력하거나 규격을 선택하세요.'; }
        else if (quantity === null) { target = view.qtyField; text = '품목 수량을 1~9999 사이의 정수로 입력하세요.'; }
        else if (addition && (collected === null || collected > quantity)) {
          target = view.panel.querySelector('.pickup-quantity-controls input');
          text = '수거 수량을 0~' + quantity + ' 사이의 정수로 입력하세요.';
        }
        if (target) {
          if (view.card.hidden) { filter.value = ''; filterCards(); }
          open(row); say(message, text, true); target.setAttribute('aria-invalid', 'true');
          target.focus({preventScroll:true}); target.scrollIntoView({block:'center'}); return true;
        }
      }
      return false;
    };
    refreshItems = calculate;
    paint();
    return {element:h('div', {class:'guest-item-list'}, addition ? null : bulk, listTitle, summary, filterBar, cards, next), add, bulk, quantities};
  }
  if (kind === 'collection') {
    form.classList.add('pickup-form');
    const lines = h('div', {class:'pickup-lines'});
    const quantities = draft.stop.items.map((it,i) => {
      const name = [it.name,it.spec].filter(Boolean).join(' · ');
      const confirmed = input('현장 확인 수량',values.confirmed,i,{inputmode:'numeric','aria-label':name+' 현장 확인 수량'});
      const quantity = pickupQuantity(confirmed, values.qty, i, {
        name:'수거 수량', ariaLabel:name+' 수거 수량', id:'pickup-remaining-'+i, getUnit:() => it.unit,
      });
      lines.append(h('fieldset', {class:'pickup-item'}, h('legend', {}, name, h('span',{class:'pickup-batch'},'배차 '+qtyText(it.qty,it.unit))),
        h('div',{class:'pickup-pair'},confirmed,quantity.controls), quantity.status));
      return quantity;
    });
    const additions = itemList(values.additions,true);
    const check = h('input', {type:'checkbox'});
    const caption = h('span');
    const totals = h('strong');
    summary = h('div', {class:'pickup-total',role:'status','aria-label':'현장 수거 수량','aria-atomic':'true'},
      h('span',{},'수거 / 현장 확인'), totals);
    const reasonHint = h('small');
    const reasonLabel = input(h('span',{class:'pickup-label-title'},'변동·미수거 사유',reasonHint),
      values,'reason',{maxlength:200,placeholder:'예: 의자 1개 미배출','aria-label':'변동·미수거 사유'});
    reasonInput = reasonLabel.querySelector('input');
    reasonError = msgBox('', {id:'pickup-reason-error',hidden:true});
    const labelHint = h('p',{class:'small pickup-label-hint',id:'pickup-label-hint'},
      '실물 확인 전에도 저장할 수 있습니다. PC에서 실물과 재고를 확인한 뒤 수거를 확정합니다.');
    check.setAttribute('aria-describedby',labelHint.id);
    refreshLabels = () => {
      const counts = [...quantities,...additions.quantities].map(quantity => quantity.refresh());
      const total = key => counts.some(row => row[key] === null) ? '—' : counts.reduce((sum,row) => sum+row[key],0);
      const actual = total('collected'), confirmed = total('confirmed');
      const reading = actual+' / '+confirmed;
      if (totals.textContent !== reading) totals.textContent = reading;
      const required = collectionNeedsReason(draft.stop,values.confirmed,values.qty,values.additions);
      reasonHint.textContent = required ? '필수' : '선택';
      reasonInput.setAttribute('aria-required', String(required));
      if (!required || String(values.reason).trim()) {
        reasonError.hidden = true; reasonInput.removeAttribute('aria-invalid'); reasonInput.removeAttribute('aria-describedby');
      }
      check.disabled = actual === '—' || actual <= 0;
      if (check.disabled || values.labelsSignature !== labelBasis(values)) delete values.labelsSignature;
      check.checked = !!values.labelsSignature;
      labelHint.hidden = check.disabled || check.checked;
      caption.textContent = '실물 배출표 확인 · ' + (actual === '—' ? '수거 수량 확인 필요' : '이번 수거 '+actual+'장');
    };
    check.addEventListener('change', () => {
      values.labelsSignature = check.checked ? labelBasis(values) : null;
      saveDraft();
    });
    refreshLabels();
    function collectAll(collect) {
      if (closing) return;
      values.confirmed.forEach((qty,i) => {
        if (!collect || pickupCount(qty) !== null) values.qty[i] = collect ? qty : '0';
      });
      for (const item of values.additions) {
        if (!collect || pickupCount(item.qty, 1) !== null) item.collected = collect ? String(item.qty) : '0';
      }
      saveDraft();
    }
    const reasonNotice = h('p',{class:'small',role:'status',hidden:true});
    reasonInput.addEventListener('input', () => { reasonNotice.hidden = true; });
    const reasons = h('div',{class:'pickup-reasons'}, ['미배출','수량 변경','적재 공간 부족'].map(phrase =>
      btn(phrase, event => {
        event.currentTarget.focus({preventScroll:true});
        if (closing || reasonInput.value.includes(phrase)) return;
        const before = reasonInput.value;
        const next = before + (before.trim() ? ', ' : '') + phrase;
        if (next.length > reasonInput.maxLength) {
          reasonNotice.textContent = '변동·미수거 사유는 200자 이내로 입력하세요.';
          reasonNotice.hidden = false;
          return;
        }
        reasonNotice.hidden = true;
        reasonInput.value = values.reason = next;
        saveDraft();
      }, 'ghost')));
    const slots = h('div', {class:'pickup-photo-pair'});
    const shortcuts = h('div',{class:'pickup-shortcuts'},additions.add, additions.bulk,
      btn('전·후 사진 보기', () => { if (!processingPhoto) slots.querySelector('button')?.focus(); }, 'ghost big'));
    content.append(shortcuts, h('section',{class:'pickup-section'}, h('h3',{},'수거 품목'),
      h('div', {class:'pickup-bulk'}, btn('모두 수거', () => collectAll(true)),
        btn('모두 미수거', () => collectAll(false))),
      lines, additions.element,
      h('label',{class:'pickup-label-check'},check,caption),labelHint),
      h('section',{class:'pickup-section pickup-reason'},reasonLabel,reasons,reasonNotice,reasonError));
    values.photos ??= [];
    const photos = h('fieldset', {class:'pickup-photos'}, h('legend', {}, '현장 사진'),
      h('p', {class:'small'}, '전·후 각 1장 · PC 0.14.55 이상에서 결과 파일로 확인'), slots);
    for (const [phase, title] of [['BEFORE','수거 전 사진'], ['AFTER','수거 후 사진']]) {
      const file = h('input', {type:'file', accept:'image/*', capture:'environment', hidden:true, 'aria-label':title+' 첨부'});
      const pick = btn(title+' 첨부', () => { handoff(); file.click(); }, 'big');
      const preview = h('div', {class:'thumbs'});
      function paintPhoto() {
        const photo = values.photos.find(p => p.phase === phase);
        pick.textContent = title + (photo ? ' 교체' : ' 첨부');
        preview.replaceChildren();
        if (photo) preview.append(h('img', {src:'data:image/jpeg;base64,'+photo.jpeg, alt:title}),
          btn(title+' 삭제', () => {
            values.photos = values.photos.filter(p => p.phase !== phase);
            paintPhoto(); saveDraft(); pick.focus();
          }, 'ghost'));
      }
      file.addEventListener('change', () => {
        const selected = file.files[0]; file.value = '';
        if (!selected || closing || processingPhoto || !connected()) return;
        processingPhoto = true; photos.disabled = true; submit.disabled = back.disabled = discard.disabled = true;
        say(message, '사진을 준비하고 있습니다.');
        const photoKey = Symbol('guest-photo');
        const operation = (async () => {
          try {
            const jpeg = await photoJpeg(selected, 1280, 240 * 1024);
            const url = await new Promise((resolve, reject) => {
              const reader = new FileReader();
              reader.onload = () => resolve(reader.result);
              reader.onerror = () => reject(reader.error);
              reader.readAsDataURL(jpeg);
            });
            values.photos = [...values.photos.filter(p => p.phase !== phase), {phase, jpeg:url.split(',')[1]}];
            if (connected()) paintPhoto();
            // 화면을 바꿔도 결과는 선택한 초안에 저장한다. update가 로그인 세션과 배차·초안 ID를 대조한다.
            saveDraft(); await pending;
            if (connected()) say(message, title+' 첨부 완료');
          } catch (error) {
            const hint = error.name === 'InvalidStateError' ? '다시 촬영하거나 다른 사진을 골라 주세요.' :
              error.name === 'QuotaExceededError' ? '휴대폰 저장 공간을 확보한 뒤 결과를 다시 저장하세요.' : error.message;
            if (connected()) say(message, '사진 첨부를 완료하지 못했습니다. ' + (hint || '다시 시도해 주세요.'), true);
          } finally {
            stepFlush.delete(photoKey);
            processingPhoto = false; photos.disabled = false; submit.disabled = back.disabled = discard.disabled = false;
          }
        })();
        stepFlush.set(photoKey, () => operation);
      });
      paintPhoto();
      slots.append(h('div',{class:'pickup-photo-slot'},file,pick,preview));
    }
    content.append(photos);
  } else if (kind === 'intake') {
    const district = input('행정동',values,'dong',{maxlength:20,list:'guest-dongs',placeholder:'모르면 비워 두세요'});
    const field = district.querySelector('input');
    const choices = h('datalist',{id:'guest-dongs'}, DONGGU_DONGS.map(value => h('option',{value})));
    const note = h('div',{role:'status',class:'small'});
    const choose = value => {
      field.value = value;
      field.dispatchEvent(new Event('input'));
      field.focus();
    };
    function checkDong() {
      const name = field.value.trim();
      note.replaceChildren();
      if (!name || DONGGU_DONGS.includes(name)) return;
      const {candidates} = suggestDong({emdNm:name});
      note.append(h('p',{class:'warnp'},'행정동 확인 필요 · 담당 동을 고르거나 PC에서 확인하세요.'),
        ...candidates.map(value => btn(value, () => choose(value), 'ghost')),
        btn('PC에서 확인', () => choose(''), 'ghost'));
    }
    field.addEventListener('input',checkDong);
    checkDong();
    content.append(input('신청인',values,'name',{maxlength:60}), input('연락처',values,'phone',{type:'tel',maxlength:20}),
      input('배출 주소',values,'address',{maxlength:300}), district, choices, note, itemList(values.items,false).element);
  } else {
    content.append(input('하차지',values,'site',{maxlength:120}),input('하차 중량(kg)',values,'weight_kg',{inputmode:'decimal'}));
  }
  const submit = h('button', {type:'submit',class:'btn primary big'}, title+' 저장');
  const back = btn(backLabel, async () => {
    if (closing || processingPhoto) return;
    closing = true;
    try {
      await pending;
      if (connected()) {
        if (dispatchChanged) render();
        else finish();
      }
    }
    catch (e) { if (connected()) say(message,e.message,true); }
    finally { closing = false; }
  }, 'ghost big');
  const discard = btn('초안 버리기', async () => {
    if (closing || processingPhoto || !await confirm('초안을 버릴까요?',title+' 입력 내용을 지웁니다. 저장을 마친 기록은 보관됩니다.','초안 버리기','danger')) return;
    closing = true;
    try {
      await afterDraft(() => update(group.ticket, current => updateWorkDraft(current, draft, {remove:true})));
      if (connected()) finish();
    } catch (e) { if (connected()) say(message,e.message,true); } finally { closing = false; }
  }, 'ghost big');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (closing || processingPhoto || readOnly || dispatchChanged) return;
    closing = true; submit.disabled = true;
    try {
      const invalidQuantity = form.querySelector('.pickup-item .pickup-pair input[aria-invalid="true"]');
      if (invalidQuantity) {
        invalidQuantity.focus({preventScroll:true});
        invalidQuantity.scrollIntoView({block:'center'});
        return;
      }
      if (focusInvalidItem?.()) return;
      const entry = kind === 'collection' ? collectEntry(draft.id,draft.stop,values) :
        kind === 'intake' ? intakeEntry(draft.id,values) : unloadEntry(draft.id,values);
      if (kind === 'collection' && collectedCount(entry) > 0)
        entry.labels_checked = values.labelsSignature === labelBasis(values);
      if (group.local_intake) entry.received_at = draft.received_at;
      else workFileRanges([entry]);
      await afterDraft(() => update(group.ticket, current => {
        checkVisit(current);
        const index = current.entries.findIndex(e => e.id === entry.id || (kind==='collection' && e.kind===kind && e.seq===entry.seq));
        // 신규 초안을 먼저 비운다. 원본을 넣은 뒤에는 같은 ID가 수정 초안으로 판정된다.
        updateWorkDraft(current, draft, {remove:true});
        if (index < 0) current.entries.push(entry);
        else {
          if (index < current.exported || current.entries[index].id !== entry.id) throw new Error('이 방문의 결과가 이미 저장되었습니다. 목록을 다시 여세요.');
          current.entries[index] = entry;
        }
      }, kind === 'collection' ? 'save-visit' : ''));
      if (connected()) { toast(group.local_intake ? '현장 접수를 휴대폰에 저장했습니다.' : title+' 저장 완료'); finish(); }
    } catch (e) {
      if (connected() && kind === 'collection' && e.field === 'reason') {
        reasonError.hidden = false; say(reasonError,e.message,true);
        reasonInput.setAttribute('aria-invalid','true'); reasonInput.setAttribute('aria-describedby',reasonError.id);
        reasonInput.focus(); reasonInput.scrollIntoView({block:'center'});
      } else if (connected()) {
        if (e.code === 'STORE_SOURCE_CHANGED') {
          dispatchChanged = true;
          for (const control of form.querySelectorAll('input, textarea, select, button')) {
            if (control !== back && control.id !== 'pickup-screen-size') control.disabled = true;
          }
        }
        say(message,e.message,true);
        if (kind === 'collection') { message.tabIndex = -1; message.focus(); message.scrollIntoView({block:'center'}); }
      }
    }
    finally { closing=false; submit.disabled=dispatchChanged; }
  });
  if (kind === 'collection') {
    const size = h('select', {id:'pickup-screen-size', onchange:event => setTextSize(event.currentTarget.value)},
      ...TEXT_SIZES.map(([value, label]) => h('option', {value}, label)));
    size.value = currentTextSize();
    const head = h('header',{class:'pickup-head'},h('div',{},heading,address ? h('p',{},address) : null,
      h('span',{class:'pickup-crew'},records ? group.crew+' · 발급 '+group.issue_no+'번' : group.crew),
      group.entry_until || records ? h('p',{},'실제 수거일 '+group.work_date) : null),
      h('div',{class:'pickup-size'},h('label',{for:size.id},'화면 크기'),size));
    form.append(head, content, message, h('div',{class:'pickup-secondary'},back,discard),
      h('div',{class:'footbar pickup-footer'},summary,submit));
  } else {
    form.append(heading);
    if (records || kind === 'intake') form.append(h('p',{class:'small'},recordGroupName(group)+' · '+recordGroupDate(group)));
    form.append(content, message, submit, back, discard);
  }
  if (readOnly) {
    for (const control of form.querySelectorAll('input, textarea, select, button')) {
      if (control !== back && control !== discard && control.id !== 'pickup-screen-size' &&
          !control.matches('.guest-item-summary, .guest-item-filter input')) control.disabled = true;
    }
    say(message,'원본을 이미 결과 파일에 담았습니다. 초안 내용을 확인한 뒤 보관하거나 버릴 수 있습니다.');
  }
  body.replaceChildren(form); heading.focus();
  onRecordBack?.(() => back.click());
}

export function guestWorkControls({list, groups, update, body, active, finish, confirm, sending = false, onRecordBack}) {
  const records = !!onRecordBack;
  const current = workList(list) ? (groups.find(g => !g.local_intake && g.ticket === list.ticket) || {
    ticket:list.ticket, return_key:list.return_key, crew:list.crew, work_date:list.work_date, issue_no:list.issue_no,
    entries:[], exported:0, draft:null, revision:0, entry_until:list.entry_until,
  }) : null;
  const start = (kind, stop, previous, group = current) => {
    const existing = draftForKind(group, kind === 'intake' && previous ? 'intakeEdit' : kind);
    if (existing) { resume(group, existing); return; }
    const draft = {id:previous?.id ?? crypto.randomUUID(),kind};
    if (group.local_intake) draft.received_at = previous?.received_at || new Date().toISOString();
    if (kind === 'collection') {
      draft.seq = stop.seq;
      draft.stop = {seq:stop.seq,items:stop.items};
      draft.values = {confirmed:previous?.confirmed?.map(String) ?? stop.items.map(it=>String(it.qty)),
        qty:previous?.qty.map(String) ?? stop.items.map(()=>'0'), additions:structuredClone(previous?.additions || []),
        reason:previous?.reason || '', photos:structuredClone(previous?.photos || [])};
      if (previous?.labels_checked) draft.values.labelsSignature = labelBasis(draft.values);
    } else if (kind === 'intake') draft.values = previous ?
      {name:previous.name,phone:previous.phone,address:previous.address,dong:previous.dong,items:structuredClone(previous.items)} :
      {name:'',phone:'',address:'',dong:'',items:[newItem(false)]};
    else draft.values = {site:previous?.site || '',weight_kg:previous?.weight_kg ?? ''};
    openDraft(group,draft,stop?.address);
  };
  const visits = guestVisits(list, groups);
  const sameVisit = (group,seq) => group.ticket === list?.ticket || visits.get(seq)?.group.ticket === group.ticket;
  function openDraft(group,draft,address) {
    const backLabel = records || (group.local_intake && location.hash === fieldIntakeRoute) ? '현장 기록으로 돌아가기' :
      sending ? '보내기로 돌아가기' : '배차로 돌아가기';
    editWork({body,group,draft,address,update,active,confirm,onRecordBack,backLabel,readOnly:frozenDraft(group, draft),
      finish:() => finish(draft.kind === 'collection' && sameVisit(group,draft.seq) ? draft.seq : undefined)});
  }
  function resume(group, draft) {
    const address = sameVisit(group,draft.seq) && list.stops.find(stop => stop.seq === draft.seq)?.address;
    openDraft(group,draft,address);
  }
  function stopControls(stop) {
    if (!current) return null;
    const visit = visits.get(stop.seq), previous = visit?.entry;
    const source = visit?.group || current;
    if (visit?.archived) return {status:'PC 반영 확인 · 방문 기록 정리 완료',tone:'done'};
    if (source.closed) return null;
    const ack = previous && source.acknowledged?.includes(previous.id);
    const status = previous ? recordedOutcome(previous,ack) : '미기록';
    const complete = previous && (previous.labels_checked || ack) && outcome(previous) === '수거 완료';
    const tone = previous ? (complete ? 'done' : 'attention') : 'pending';
    if (previous && visit.index < source.exported)
      return {status,tone,transfer:ack ? 'PC 반영 확인' : '결과 파일에 담았습니다.'};
    const visitDraft = draftForKind(source, 'collection');
    const editing = visitDraft?.kind === 'collection' && visitDraft.seq === stop.seq;
    const label = editing ? '이어쓰기' : previous ? '수정' : '기록';
    const draftStatus = previous ? status+' · 수정 중' : '작성 중';
    return {status:editing ? draftStatus : status,tone:editing ? 'editing' : tone,
      action:btn(records ? '수거 결과 '+label : label, () => editing ? resume(source, visitDraft) : start('collection',stop,previous,source),
        records ? 'primary big' : 'dispatch-record',
        {'aria-label':stop.seq+'번 수거 결과 '+label,disabled:!!(source.delivery || (visitDraft && !editing))})};
  }
  function savedEdit(group, entry, index, stop, acknowledged) {
    const hint = text => h('p', {class:'small'}, text);
    if (index < group.exported) return hint(acknowledged ?
      '정정이 필요하면 PC 담당자에게 요청하세요. 반영된 수거 내역은 PC의 접수 상세 → 현장 결과에서 확인합니다.' :
      '고칠 내용은 PC 담당자에게 알려 주세요. 반영 여부는 PC의 결과 가져오기 → 현장 업무 결과 확인에서 확인합니다.');
    if (group.delivery) return hint('결과 파일 전달 중입니다. 파일 전달을 마친 뒤 전송 상태를 확인하세요.');
    if (!stop) return hint('현재 배차에서 찾을 수 없는 방문입니다. 이전 배차의 기록을 고치려면 결과 파일을 보내기 전에 PC 담당자에게 알려 주세요.');
    const action = stopControls(stop)?.action;
    if (!action || visits.get(stop.seq)?.entry?.id !== entry.id) return hint('이 방문의 최신 기록은 배차 목록에서 확인하세요.');
    if (!action.disabled) return action;
    const draft = draftForKind(group, 'collection');
    const name = draft.kind === 'unload' ? '하차 기록' : draft.seq+'번 수거 결과';
    return h('div', {}, action, hint('작성 중인 '+name+'부터 마치면 이 수거 결과를 수정할 수 있습니다.'));
  }
  const actions = current && !list.entry_until && !current.closed ? h('div', {class:'guest-work-actions'},
    btn('하차 기록 추가', () => start('unload'),'big',{disabled:!!(draftForKind(current, 'unload') || current.delivery)})) : null;
  function readAck(group) {
    const video = h('video', {playsinline:true, muted:true, class:'cam'}), message = msgBox();
    const title = h('h2', {tabindex:'-1'}, 'PC 반영 확인 QR 읽기');
    const code = h('textarea', {rows:3, maxlength:320, 'aria-label':'PC 반영 확인 코드', autocapitalize:'none', spellcheck:'false'});
    const visible = () => active() && video.isConnected;
    let checking = false, previous = '';
    async function receive(text) {
      if (checking || !visible()) return;
      checking = true;
      try {
        const proof = await verifyWorkAck(group, text);
        if (!visible()) return;
        stopCamera();
        if (proof.fingerprint && !group.ack_pc &&
            !await confirm('이전 배차의 PC 확인', '결과를 반영한 PC 화면과 이 지문이 같은지 확인하세요. '+proof.fingerprint, '지문 일치', 'primary')) return;
        if (!visible()) return;
        await update(group.ticket, target => markAcknowledged(target, proof));
        if (visible()) { toast('PC 반영 확인 '+proof.ids.length+'건'); finish(); }
      } catch (e) {
        if (visible()) say(message, e.message, true);
      } finally { checking = false; }
    }
    async function camera() {
      if (checking || !visible()) return;
      previous = ''; say(message, 'PC 화면의 반영 확인 QR을 비추세요.');
      try { await startCamera(video, text => {
        if (!checking && text !== previous) { previous = text; receive(text); }
      }); }
      catch (e) { if (visible()) say(message, e.message+' 아래에 확인 코드를 붙여넣어도 됩니다.', true); }
    }
    const back = () => { stopCamera(); finish(); };
    body.replaceChildren(title, h('p', {}, group.crew+' · '+group.work_date), video, message,
      btn('카메라 다시 열기', camera, 'big'),
      h('details', {}, h('summary', {}, '카메라 없이 확인 코드 입력'), code,
        btn('확인 코드 적용', () => receive(code.value), 'big')),
      btn(sending ? '보내기로 돌아가기' : records ? '현장 기록으로 돌아가기' : '배차로 돌아가기', back, 'ghost big'));
    onRecordBack?.(back);
    title.focus(); camera();
  }
  function history(group) {
    if (group.local_intake) {
      const title = recordGroupName(group)+' · '+recordGroupDate(group);
      const edit = draftForKind(group,'intakeEdit');
      const rows = group.entries.map((entry,i) => h('li',{},entry.address+' · '+entry.items.map(it => it.name+' '+it.qty+'개').join(', '),
        !sending && !edit && !group.delivery && i >= group.exported ? btn('현장 접수 수정',() => start('intake',null,entry,group),'ghost') : null));
      return h(records ? 'div' : 'section', records ? {} : {class:'card guest-work-log','aria-label':title},
        !records ? h(sending ? 'h2' : 'h3',{},title) : null,
        !records ? h('p',{},'휴대폰 저장 '+group.entries.length+'건 · 파일에 담음 '+group.exported+'건') : null,
        ...(!records ? workDrafts(group).map(draft => btn('입력 중인 '+draftName(group,draft)+
          (frozenDraft(group,draft) ? ' 초안 확인' : ' 이어쓰기'), () => resume(group,draft),'big',{disabled:!!group.delivery})) : []),
        rows.length ? (sending ? h('details',{},h('summary',{},'저장한 접수 보기'),h('ul',{},rows)) : h('ul',{class:'record-entries'},rows)) : null,
        group.entries.length ? localIntakeFileActions({group,update,active,finish,confirm}) : null);
    }
    const past = group.ticket !== current?.ticket;
    const title = sending ? group.crew+' · '+group.work_date+' · 발급 '+group.issue_no+'번' :
      past ? group.crew+' · '+group.work_date+' 현장 기록' : '이 배차의 현장 기록';
    const panel = {class:'card guest-work-log','aria-label':title};
    const heading = h(sending ? 'h2' : 'h3',{},title);
    if (group.closed) return h('section',panel,heading,h('p',{role:'status'},
      'PC 반영 확인 후 정리 완료'+(group.archivedCount ? ' '+group.archivedCount+'건' : '')));
    const msg = msgBox(), files = [];
    const acknowledged = new Set(group.acknowledged);
    const removable = removableWorkIds(group);
    const ranges = workFileRanges(group.entries);
    for (const [from,end] of ranges) {
      const suffix=ranges.length>1 ? ' ('+(from+1)+'~'+end+'건)' : '';
      const editing = editingInRange(group,from,end);
      const earlierPending = from > group.exported || editing;
      if (editing) files.push(h('p',{class:'small',role:'status'},
        '수정 중인 기록이 있습니다. 현장 기록에서 수정을 저장하거나 초안을 버린 뒤 파일을 만드세요.'));
      async function deliver(share, button) {
        if (button.disabled) return;
        button.disabled=true;
        const attempt=crypto.randomUUID();
        let reserved=false, delivered=false, failure='';
        try {
          const envelope=await createWorkFile({...group,entries:group.entries.slice(from,end)});
          if (!active() || !button.isConnected) return;
          const afterCleanup = group.archivedCount ? '_'+group.archivedCount+'건정리후' : '';
          const file=new File([JSON.stringify(envelope)],'수거결과_'+group.work_date+'_'+group.issue_no+afterCleanup+'_'+(from+1)+'-'+end+'.dgwork',{type:'application/octet-stream'});
          if (share && !navigator.canShare?.({files:[file]})) throw new DOMException('파일 공유 불가','NotAllowedError');
          await update(group.ticket, target => {
            if (target.exported < from || JSON.stringify(target.entries.slice(from,end)) !== JSON.stringify(group.entries.slice(from,end)))
              throw new Error('기록이 바뀌었습니다. 배차 화면을 다시 여세요.');
            if (target.exported >= end) return false;
            // 실제 전달 전에는 원본만 고정한다. 브라우저가 종료돼도 같은 파일로 이어갈 수 있다.
            const reservation=target.delivery ?? {from,end,attempts:[]};
            if (reservation.from!==from || reservation.end!==end) throw new Error('먼저 전달 중인 결과 파일을 저장하세요.');
            reservation.attempts.push(attempt);
            target.delivery=reservation;
            reserved=true;
          },'prepare');
          if (!active() || !button.isConnected) throw new DOMException('화면 전환','AbortError');
          handoff();
          if (share) {
            await navigator.share({files:[file],title:'수거 결과 파일'});
          } else {
            const url=URL.createObjectURL(file), link=h('a',{href:url,download:file.name});
            document.body.append(link); link.click(); link.remove(); setTimeout(()=>URL.revokeObjectURL(url),30000);
          }
          delivered=true;
        } catch (e) {
          failure=e.name==='AbortError' ? '공유를 취소했습니다. 파일은 다시 보낼 수 있습니다.' :
            e.name==='NotAllowedError' ? '이 환경에서는 파일을 공유할 수 없습니다. [결과 파일 저장]을 사용하세요.' : e.message;
        } finally {
          try {
            if (reserved) await update(group.ticket, target => {
              const reservation=target.delivery;
              if (!reservation?.attempts.includes(attempt)) return false;
              if (delivered) {
                target.exported=Math.max(target.exported,end);
                delete target.delivery;
              } else {
                reservation.attempts=reservation.attempts.filter(id=>id!==attempt);
                if (!reservation.attempts.length) delete target.delivery;
              }
            },'settle');
            if (active() && button.isConnected) {
              if (delivered) { toast('PC에서 결과 파일을 열어 확인·반영하세요'); finish(); }
              else if (failure) say(msg,failure,true);
            }
          } catch (e) {
            if (active() && button.isConnected) say(msg,'전달 상태를 저장하지 못했습니다. 같은 파일을 다시 저장하세요. '+e.message,true);
          } finally { button.disabled=false; }
        }
      }
      files.push(btn('결과 파일 저장'+suffix,e=>deliver(false,e.currentTarget),'primary big',{disabled:earlierPending}));
      if (navigator.canShare) files.push(btn('결과 파일 공유'+suffix,e=>deliver(true,e.currentTarget),'big',{disabled:earlierPending}));
    }
    const savedRows = group.entries.length ? h('ul', {class:records ? 'record-entries' : null}, ...group.entries.map((entry,i) => {
        const stage = records ? recordStage(group,i,acknowledged) : '';
        const state = records ? ' · '+stage :
          i < group.exported ? (acknowledged.has(entry.id) ? ' · PC 반영 확인' : ' · PC 확인 대기') : '';
        if (entry.kind === 'collection') {
          const result = recordedOutcome(entry, acknowledged.has(entry.id));
          if (records) {
            const stop = sameVisit(group,entry.seq) ? list.stops.find(stop => stop.seq === entry.seq) : null;
            return savedCollection(entry, stop, result, stage, savedEdit(group, entry, i, stop, acknowledged.has(entry.id)));
          }
          return h('li',{},entry.seq+'번 · '+result+state);
        }
        const isIntake = entry.kind === 'intake', label = isIntake ? '현장 접수' : '하차 기록';
        const detail = isIntake ? entry.address+' · '+entry.items.map(it=>it.name+' '+it.qty+'개').join(', ') :
          entry.site+' · '+entry.weight_kg+'kg';
        return h('li',{},label+' · '+detail+state, !sending && i>=group.exported && !draftForKind(group,isIntake ? 'intakeEdit' : entry.kind) && !group.delivery ?
          btn(label+' 수정',()=>start(entry.kind,null,entry,group),'ghost') : null);
      })) : null;
    return h(records ? 'div' : 'section', records ? {} : panel, records ? null : heading,
      !records && (sending || group.entries.length) ? h('p',{},sending && group.archivedCount ? '현재 보관 중 · ' : '',
        '저장 '+group.entries.length+'건 · 파일에 담은 기록 '+group.exported+'건 · PC 반영 확인 '+acknowledged.size+'건') : null,
      !records && group.archivedCount ? h('p',{class:'small'},'PC 반영 확인 후 정리한 기록 '+group.archivedCount+'건') : null,
      !records && group.delivery ? h('p',{class:'small',role:'status'},'전달을 마치려면 같은 결과 파일을 다시 저장하거나 공유하세요.') : null,
      ...(!records && !sending ? workDrafts(group).map(draft => btn('입력 중인 '+draftName(group,draft)+
        (frozenDraft(group, draft) ? ' 초안 확인' : ' 이어쓰기'),()=>resume(group, draft),'primary big',{disabled:!!group.delivery})) : []),
      !sending ? savedRows : null,
      ...files, group.entries.length ? h('p',{class:'small'},'파일을 PC 담당자에게 전달하세요. PC의 [결과 가져오기 → 현장 업무 결과 확인]에서 반영합니다.') : null,
      group.exported > acknowledged.size && !group.delivery ? btn('PC 반영 확인 QR 읽기', () => readAck(group), 'big') : null,
      group.exported > acknowledged.size ? h('p',{class:'small'},group.archivedCount ?
        '정리한 건이 섞인 이전 QR은 남은 기록으로 새 결과 파일을 저장하고 PC에서 다시 열어 확인하세요.' :
        'PC에서 같은 결과 파일을 다시 열면 반영 확인 QR을 다시 받을 수 있습니다.') : null,
      removable.length ? btn('반영한 기록 정리', async () => {
        const remaining = group.entries.length - removable.length;
        const detail = group.crew+'의 PC 반영을 확인한 '+removable.length+'건을 이 휴대폰에서 지웁니다.' +
          (remaining ? ' 나머지 '+remaining+'건은 보관합니다.' : '') + (workDrafts(group).length ? ' 입력 중인 초안도 보관합니다.' : '');
        if (!await confirm('확인된 현장 기록을 정리할까요?',detail,'반영 확인 후 정리','danger')) return;
        try {
          await update(group.ticket, target => {
            removeAcknowledged(target, removable);
            const visitsFinished = past || list.stops.every(stop => target.archivedStops.includes(stop.seq));
            if (visitsFinished && !target.entries.length && !workDrafts(target).length) {
              target.closed=true;
              delete target.return_key; delete target.ack_pc;
            }
          });
          if (active()) finish();
        } catch (e) { if (active()) say(msg,e.message,true); }
      },'ghost big') : null,
      sending && savedRows ? h('details',{},h('summary',{},'저장한 기록 보기'),savedRows) : null,
      sending && workDrafts(group).length ? h('p',{class:'small'},'작성 중인 초안은 배차와 현장 기록에서 저장하면 보낼 수 있습니다.') : null, msg);
  }
  let visible = groups.filter(g=>!g.closed && (g.entries.length || workDrafts(g).length));
  if (sending && current) {
    const past = visible.filter(g=>g.ticket !== current.ticket);
    visible = current.entries.length ? [current, ...past] : [...past, current];
  }
  return {actions, stopControls, get logs() { return records ? [] : visible.map(history); }, resumeDraft:resume, detailsFor:history,
    openIntake:(group = current) => start('intake', null, null, group)};
}
