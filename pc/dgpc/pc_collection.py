"""PC 직접 수거를 기존 결과 이벤트·동별 실물 번호·서식 집계에 연결한다."""
from __future__ import annotations

import hashlib
import json
import uuid

from dgpc import core as C, collection, label_auto
from dgpc.derive import derive

SOURCE = 'PC-COLLECTION'


class LabelsNotChecked(C.UserError):
    """수거한 수량의 실물 배출표 확인이 필요함."""


def revision(con, rid):
    entry = C.one(con, """SELECT json_extract(body_json,'$.pc_req_ver') AS version FROM result_event
        WHERE request_id=? AND device_id=? AND kind='ATTEMPT' AND apply_status='APPLIED' ORDER BY rowid DESC LIMIT 1""", (rid, SOURCE))
    return entry['version'] if entry else 0


def basis(con, req, batch_id=None):
    """batch_id는 다시 확정하기 전의 배차로 대조할 때만 준다."""
    rid = req['id']
    events = C.rows(con, "SELECT event_id FROM result_event WHERE request_id=? AND apply_status='APPLIED' ORDER BY rowid", (rid,))
    active = {'batch_id': batch_id} if batch_id else C.one(con, 'SELECT batch_id FROM active_assignment WHERE request_id=?', (rid,))
    return hashlib.sha256(json.dumps([req['req_ver'], req['status'], active, events], sort_keys=True).encode()).hexdigest()


def missing(con, rid, lines):
    """완료로 닫힌 접수에서 정말 빠진 수거분이 충돌함에서 기다리는 품목(line_id): 앞 팀 파일이 늦게 와서 그 수량이 빠진 채 완료된 경우.
    PC에서 완료한 접수, 마지막 PC 입력보다 먼저 온 기록, 이미 접수 수량을 채운 품목은 같은 수거를 두 번 넣게 되므로 뺀다."""
    typed = C.one(con, """SELECT i.rowid AS imp, json_extract(e.body_json,'$.outcome') AS outcome FROM result_event e JOIN result_import i ON i.id=e.import_id
        WHERE e.request_id=? AND e.device_id=? AND e.kind='ATTEMPT' AND e.apply_status='APPLIED' ORDER BY e.rowid DESC LIMIT 1""", (rid, SOURCE))
    if typed and typed['outcome'] == 'DONE':
        return set()
    short = {line['line_id'] for line in lines if line['previous'] < (line['received'] or 0)}
    waiting = C.rows(con, """SELECT json_extract(e.body_json,'$.line_id') AS line_id FROM result_event e JOIN result_import i ON i.id=e.import_id
        WHERE e.request_id=? AND e.kind='ITEM_RESULT' AND e.apply_status='CONFLICT' AND i.rowid>?
        AND json_extract(e.body_json,'$.qty_collected')>COALESCE(json_extract(e.body_json,'$.counted_from.qty'),0)""", (rid, typed['imp'] if typed else 0))
    return short & {row['line_id'] for row in waiting}


def _visit_waiting(con, rid):
    """수량이 반영된 휴대폰의 방문 결과가 이미 와서 충돌함으로 갔는지(거부한 뒤에도 같다): 더 올 결과가 없으니 담당자가 그 수량까지 함께 입력해야 한다."""
    return bool(C.one(con, """SELECT 1 AS x FROM result_event v WHERE v.request_id=? AND v.kind='ATTEMPT' AND v.apply_status IN ('CONFLICT','REJECTED')
        AND EXISTS (SELECT 1 FROM result_event c WHERE c.request_id=v.request_id AND c.device_id=v.device_id AND c.gen IS v.gen
            AND c.kind='ITEM_RESULT' AND c.apply_status='APPLIED' AND c.device_seq<v.device_seq
            AND NOT EXISTS (SELECT 1 FROM result_event d WHERE d.request_id=v.request_id AND d.device_id=v.device_id AND d.gen IS v.gen
                AND d.kind='ATTEMPT' AND d.device_seq>c.device_seq AND d.device_seq<v.device_seq))""", (rid,)))


def preview(con, req):
    rid = req['id']
    state = req.get('state') or derive(con, req)
    trace = collection.read_traces(con, [{'id': rid}])[rid]
    previous = {line['line_id']: line['qty_collected'] for line in trace['lines']}
    lines, unfinished = [], 0  # unfinished: 방문을 마치지 않은 휴대폰이 보낸 수량. 여기 저장하면 입력한 수량만 남는다
    for line in state['lines']:
        before = previous.get(line['line_id'], 0)
        unfinished += max(0, line['qty_collected'] - before)
        confirmed = max(before, line['qty_confirmed'])
        lines.append({'line_id': line['line_id'], 'name': line['name'], 'spec': line['spec'], 'unit_label': line['unit_label'],
                      'received': line['qty_received'], 'unit_price': line['price'], 'confirmed': confirmed,
                      'previous': before, 'remaining': confirmed - before, 'kind': line['kind']})
    lost = missing(con, rid, lines) if req['status'] == 'DONE' else set()
    for line in lines:
        if line['line_id'] in lost:
            line['missing'] = True
    return {'basis': basis(con, req), 'lines': lines, 'previous_total': sum(line['previous'] for line in lines),
            **({'unfinished': unfinished, **({'visit_waiting': True} if _visit_waiting(con, rid) else {})} if unfinished else {}),
            **({'missing': True} if lost else {})}


def save(con, rid, data, *, guest_entry=None):
    if not isinstance(data, dict):
        raise C.UserError('수거 입력 내용을 확인해 주세요.')
    with C.tx(con):
        req = C.one(con, 'SELECT * FROM request WHERE id=?', (rid,))
        if not req or req['status'] == 'CANCELLED' or req.get('pii_purged_at'):
            raise C.UserError('취소·파기되었거나 없는 접수에는 수거 결과를 입력할 수 없습니다.')
        key = data.get('client_req_id')
        if not isinstance(key, str) or not key.strip() or len(key) > 80:
            raise C.UserError('수거 저장 요청 번호가 없습니다. 입력창을 다시 열어 주세요.')
        # 현장 제출의 업무 기록 번호와 담당자 화면의 직접 입력 번호를 구분한다.
        scope = 'guest-collection/' if guest_entry else 'pc-collection/'
        return C.idempotent(con, C.ACTOR.get(), scope + rid, key, lambda: _save(con, req, data, guest_entry))


def _quantity(value, label, minimum=0):
    if type(value) is not int or not minimum <= value <= 9999:
        raise C.UserError(f'{label} 입력란에 {minimum}~9999 사이의 정수를 적어 주세요.')
    return value


def _field_additions(con, items):
    from dgpc.intake import build_items
    if not isinstance(items, list):
        raise C.UserError('현장 추가 품목 목록을 확인해 주세요.')
    if not items:
        return []
    inputs, quantities = [], []
    units = {'EA': '개', 'PIECE': '쪽', 'SET': '세트', 'L20': '20ℓ당'}
    for item in items:
        if not isinstance(item, dict):
            raise C.UserError('현장 추가 품목을 확인해 주세요.')
        confirmed = _quantity(item.get('confirmed_qty'), '추가 품목의 현장 확인 수량', 1)
        qty = _quantity(item.get('qty'), '이번 수거 개수')
        if qty > confirmed:
            raise C.UserError('이번 수거 개수가 현장 확인 수량을 넘습니다.')
        rate = item.get('fee_rate_id')
        row = {'fee_rate_id': rate, 'qty': confirmed}
        if rate is not None and (not isinstance(rate, str) or not rate.strip()):
            raise C.UserError('수수료표 품목을 다시 골라 주세요.')
        if rate is None:
            name, spec, unit = item.get('name'), item.get('spec', ''), item.get('unit', 'EA')
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not isinstance(spec, str) or len(spec) > 60:
                raise C.UserError('목록에 없는 품목의 이름과 규격을 각각 60자 이내로 입력해 주세요.')
            if not isinstance(unit, str) or unit not in units:
                raise C.UserError('현장 추가 품목의 부과 단위를 확인해 주세요.')
            row.update(name=name.strip(), spec=spec.strip(), unit=unit, unit_label=units[unit])
        inputs.append(row)
        quantities.append(qty)
    return list(zip(build_items(inputs, con), quantities))


def _item_results(lines, items):
    if not isinstance(items, list) or len(items) != len(lines) or not items:
        raise C.UserError('모든 품목의 이번 수거 개수를 확인해 주세요.')
    values = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('line_id'), str) or item['line_id'] in values:
            raise C.UserError('수거 품목이 중복되었거나 올바르지 않습니다.')
        values[item['line_id']] = item
    if set(values) != {line['line_id'] for line in lines}:
        raise C.UserError('현재 접수의 수거 품목을 모두 확인해 주세요.')
    results = []
    for line in lines:
        item = values[line['line_id']]
        confirmed = _quantity(item.get('confirmed_qty', line['confirmed']), '현장 확인 수량')
        qty = _quantity(item.get('qty'), '이번 수거 개수')
        if confirmed < line['previous']:
            raise C.UserError('현장 확인 수량은 이미 수거한 수량보다 줄일 수 없습니다.')
        collected = line['previous'] + qty
        if collected > confirmed:
            raise C.UserError('이번 수거 개수가 남은 수량을 넘습니다.')
        results.append({'line_id': line['line_id'], 'qty_confirmed': confirmed, 'qty_collected': collected})
    return results


def closed_dates(con, req, day):
    """실제 수거일과 예정일 중 마감한 날짜만, 중복 없이 실제 날짜부터 반환한다."""
    return [d for d in dict.fromkeys((day, req.get('planned_date'))) if d and C.close_info(con, d)]


def _save(con, req, data, guest_entry):
    from dgpc.intake import _snapshot
    from dgpc.results import _refresh_status
    rid = req['id']
    C.check_req_ver(con, rid, data.get('req_ver'))
    current = preview(con, req)
    if not isinstance(data.get('basis'), str) or data['basis'] != current['basis']:
        raise C.StaleError('수거 결과나 배정이 바뀌었습니다. 접수를 다시 열어 확인하세요.')
    finished = req['status'] == 'DONE'
    if finished and (guest_entry or not current.get('missing')):
        raise C.UserError('이미 모두 수거한 접수입니다.')
    day = data.get('collected_on')
    if not isinstance(day, str) or not C._date_ok(day) or day < '2020-01-01' or day > C.today_kst():
        raise C.UserError('실제 수거일은 오늘까지의 올바른 날짜로 입력해 주세요.')
    batch = C.one(con, """SELECT b.id FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id
        WHERE a.request_id=? AND b.work_date=?""", (rid, day))
    results = _item_results(current['lines'], data.get('items'))
    additions = _field_additions(con, data.get('field_items', []))
    changed = any(item['qty_confirmed'] != line['confirmed'] for item, line in zip(results, current['lines']))
    results.extend({'line_id': item['line_id'], 'qty_confirmed': item['qty'], 'qty_collected': qty} for item, qty in additions)
    total = sum(item['qty_collected'] for item in results)
    added = total - current['previous_total']
    if added and data.get('labels_checked') is not True:
        raise LabelsNotChecked('이번 수거 수량만큼 실물 배출표를 확인해 주세요.')
    remaining = sum(item['qty_confirmed'] for item in results) - total
    if finished and (remaining or not added):
        raise C.UserError('완료된 접수에는 빠진 수거분만 더할 수 있습니다. 현장 확인 수량을 늘린 만큼 이번 수거 개수를 입력해 주세요.')
    # 완료된 접수에는 한 번만 더 넣을 수 있어, 빠진 품목을 남겨 두면 그 수거분을 넣을 길이 없어진다
    left = [line['name'] for item, line in zip(results, current['lines']) if finished and line.get('missing') and item['qty_collected'] <= line['previous']]
    if left:
        raise C.UserError(f"빠진 수거분이 있는 품목을 모두 함께 입력해 주세요: {', '.join(left)}. 실제로 수거하지 않은 품목이면 충돌함에서 그 기록을 먼저 거부하세요.")
    outcome = 'DONE' if total and remaining == 0 else 'PARTIAL' if total else 'NOT_COLLECTED'
    reason = data.get('reason', '')
    affected = closed_dates(con, req, day)
    if affected and not guest_entry and (not isinstance(reason, str) or not reason.strip()):
        raise C.UserError(f"{', '.join(affected)} 마감 후 수정 사유를 입력해 주세요.")
    if not isinstance(reason, str) or len(reason) > 200 or ((changed or additions or outcome != 'DONE') and not reason.strip()):
        raise C.UserError('현장 변동·일부 수거·미수거 사유를 200자 이내로 입력해 주세요.')
    at = C.now() if day == C.today_kst() else day + 'T03:00:00Z'
    imported = C.now()
    imp = 'pc-' + str(uuid.uuid4())
    version = req['req_ver'] + 1
    sequence = first_sequence = C.one(con, 'SELECT COALESCE(MAX(device_seq),0) AS n FROM result_event')['n']
    con.execute('INSERT INTO request_version VALUES (?,?,?,?,?)',
                (rid, req['req_ver'], json.dumps(_snapshot(con, rid), ensure_ascii=False), 'PC 수거 입력', imported))
    con.execute('UPDATE request SET req_ver=?,updated_at=? WHERE id=?', (version, imported, rid))
    con.execute("INSERT INTO result_import(id,channel,device_id,package_sha256,imported_at) VALUES (?,'USB',?,?,?)",
                (imp, SOURCE, hashlib.sha256(imp.encode()).hexdigest(), imported))

    def event(kind, body):
        nonlocal sequence
        sequence += 1
        event_id = str(uuid.uuid4())
        con.execute('''INSERT INTO result_event(event_id,import_id,device_id,device_seq,request_id,assign_ver,base_req_ver,kind,body_json,apply_status,device_ts)
            VALUES (?,?,?,?,?,0,?,?,?,'APPLIED',?)''',
                    (event_id, imp, SOURCE, sequence, rid, version, kind, json.dumps(body, ensure_ascii=False), at))
        return event_id
    for item, _ in additions:
        event('FIELD_ITEM_ADD', {**item, 'source': 'PC'})
    for item in results:
        event('ITEM_RESULT', {**item, 'reason': 'OTHER' if item['qty_collected'] < item['qty_confirmed'] else '', 'source': 'PC'})
    if reason.strip():
        event('FIELD_MEMO', {'text': 'PC 수거 입력: ' + reason.strip(), 'source': 'PC'})
    visit = {'outcome': outcome, 'source': 'PC', 'pc_req_ver': version, 'worker': C.ACTOR.get()}
    if added:
        visit['labels_checked'] = True
        if guest_entry:
            visit['label_confirmation_source'] = data['label_confirmation_source']
    event_id = event('ATTEMPT', visit)
    # 지난 날짜의 일부·미수거를 뒤늦게 입력해도 그 뒤 날짜로 다시 배정한 것은 남긴다(휴대폰 결과를 늦게 가져온 때와 같음)
    later = C.one(con, """SELECT 1 AS x FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id
        WHERE a.request_id=? AND b.work_date>?""", (rid, day))
    _refresh_status(con, rid, earlier_day=bool(later))
    kept = bool(later and C.one(con, 'SELECT 1 AS x FROM active_assignment WHERE request_id=?', (rid,)))
    done_at = max(at, req['completed_at'] or at) if finished else at  # 앞선 날의 빠진 수거분을 더해도 끝낸 날은 그대로
    con.execute('UPDATE request SET completed_at=?,updated_at=? WHERE id=?', (done_at, imported, rid))
    counts = label_auto.sync(con, [rid], required_visit=(event_id, added) if added else None)
    response = {'id': rid, 'req_ver': version, 'status': outcome, 'collected_on': day, 'added': added, 'total': total,
                'labels_assigned': counts['new_assigned'], 'labels_pending': counts['pending']}
    if not guest_entry:
        response['labels_remaining'] = label_auto.stock_for_collection(con, req['dong'], day)['available']
    if affected:
        response['closed_dates'] = affected
    if kept:
        response['assignment_kept'] = True
    origin = {'guest_entry': guest_entry} if guest_entry else {}
    con.execute('UPDATE result_import SET summary_json=? WHERE id=?', (json.dumps({'source': 'PC', 'applied': sequence - first_sequence, **origin, **response}), imp))
    # 실제 수거는 한 번 기록한다. 두 날짜가 모두 마감됐으면 같은 접수 버전의 예정일 변경 표시만 따로 둔다.
    # QR 결과는 원본의 사유를 보존하며 입력자가 쓰지 않은 글을 만들지 않는다.
    detail = {**origin, 'reason': reason.strip()}
    if guest_entry and affected:
        detail['source'] = '현장 업무 QR 결과'
    C.audit(con, 'request', rid, 'PC_COLLECTION', {**response, 'batch_id': batch['id'] if batch else None,
                                                  **detail, **({'after_close': affected[0]} if affected else {})})
    if len(affected) > 1:
        C.audit(con, 'request', rid, 'COLLECTION_DATE', {**detail, 'req_ver': version, 'collected_on': day,
                                                        'after_close': affected[1]})
    return response
