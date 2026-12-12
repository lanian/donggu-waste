"""확정 배차를 보존하며 변경된 방문의 재계산과 휴대폰 목록 교체를 추적한다."""
from __future__ import annotations

import json

from dgpc.core import audit, one, rows


def affects_route(before, after, old_items, new_items):
    """연락처·메모, 품목 표시 순서와 줄 ID는 노선이나 적재량을 바꾸지 않는다."""
    def load(items):
        return sorted((item.get('fee_rate_id') or '', item['name'], item.get('spec') or '',
                       item.get('unit') or '', item['qty']) for item in items)

    fields = ('dong', 'address', 'spot_note', 'lat', 'lon', 'appt_start', 'appt_end', 'extra_work_min')
    return any((before[k] or None) != (after[k] or None) for k in fields) or load(old_items) != load(new_items)


def _issued(con, crew, day):
    """같은 날·팀의 현장 업무용과 조회용 QR 각각의 마지막 발급. 발급은 수신 확인과 별개다."""
    return rows(con, """SELECT i.entity, i.entity_id, i.id, json_extract(i.detail, '$.count') AS n
        FROM audit_log i WHERE i.id IN (
            SELECT MAX(g.id) FROM assignment_batch b JOIN audit_log g ON g.entity_id=b.id
            WHERE b.crew_id=? AND b.work_date=? AND g.entity IN ('guest_work_list','guest_list')
              AND g.action='ISSUE' AND json_extract(g.detail, '$.entry_until') IS NULL
            GROUP BY g.entity)""", (crew, day))


def flag(con, batch_id, rid, action):
    """접수 수정과 같은 트랜잭션에서 기록한다. 기존 인쇄 이력과 수신 확인 자료는 남긴다."""
    audit(con, 'batch', batch_id, action, {'request_id': rid})
    con.execute('UPDATE transfer_bundle SET frames_json=NULL WHERE batch_id=? AND frames_json IS NOT NULL', (batch_id,))


def review_existing(con):
    """구조 22까지는 배차 확정 뒤 접수 정정 기록만 남았다. 새 장부를 처음 열 때 한 번 대조한다."""
    changes = rows(con, """SELECT s.batch_id, s.request_id, a.batch_id AS active, i.id, i.action,
            json_extract(i.detail,'$.from_ver') AS ver, json_extract(i.detail,'$.released') AS released
        FROM assignment_batch b JOIN assignment_stop s ON s.batch_id=b.id
        JOIN audit_log i ON i.entity='request' AND i.entity_id=s.request_id
        LEFT JOIN active_assignment a ON a.request_id=s.request_id
        WHERE b.status='ACTIVE' AND i.action IN ('SET_DONG','UPDATE','RESCHEDULE','CANCEL')
          AND i.id > (SELECT MAX(id) FROM audit_log WHERE entity='batch' AND entity_id=b.id
                      AND action IN ('CONFIRM','EDIT'))
        ORDER BY i.id""")
    first, latest = {}, {}
    for change in changes:
        key = change['batch_id'], change['request_id']
        first.setdefault(key, change)
        latest[key] = change
    for (batch, rid), start in first.items():
        last = latest[batch, rid]
        if last['active'] != batch:
            if not (last['action'] == 'CANCEL' or last['released']):
                continue
            action = 'VISIT_REMOVED'
        else:
            action = 'ROUTE_REVIEW'
            previous = one(con, 'SELECT snapshot_json FROM request_version WHERE request_id=? AND req_ver=?',
                           (rid, start['ver']))
            if previous:
                current = one(con, 'SELECT * FROM request WHERE id=?', (rid,))
                items = rows(con, 'SELECT * FROM request_item WHERE request_id=? AND removed=0', (rid,))
                try:
                    old = json.loads(previous['snapshot_json'])
                    if not affects_route(old, current, old['items'], items):
                        action = 'LIST_CHANGED'
                except (KeyError, ValueError, TypeError, AttributeError):
                    pass  # 과거 자료가 불완전하면 안전하게 재계산을 요청한다.
        # 새로 추가하는 감사 순번 대신 당시의 변경 순번을 써서 이미 교체한 QR을 또 요구하지 않는다.
        audit(con, 'batch', batch, action, {'request_id': rid, 'legacy_change_id': last['id']})
        con.execute("""UPDATE transfer_bundle SET frames_json=NULL WHERE batch_id=? AND frames_json IS NOT NULL
            AND id IN (SELECT entity_id FROM audit_log WHERE entity='bundle' AND action='DISPLAY' AND id<?)""",
                    (batch, last['id']))


def notice_needed(con, assignment):
    if not assignment:
        return False
    if one(con, 'SELECT 1 FROM transfer_bundle WHERE batch_id=? LIMIT 1', (assignment['batch_id'],)):
        return True
    return any(issued['n'] for issued in _issued(con, assignment['crew_id'], assignment['work_date']))


def pending(con, batch_id):
    # 새 차수로 확정했거나 해당 접수가 빠지면 이전 표식이 다음 배차를 가로막지 않는다.
    return bool(one(con, """SELECT 1 FROM audit_log i JOIN active_assignment a
        ON a.batch_id=i.entity_id AND a.request_id=json_extract(i.detail,'$.request_id')
        WHERE i.entity_id=? AND i.entity='batch' AND i.action='ROUTE_REVIEW' LIMIT 1""", (batch_id,)))


def replacements(con, batch):
    """같은 초에 취소·재발급해도 감사 순번으로 구별한다. 한 종류 발급으로 다른 종류까지 지우지 않는다."""
    issued = _issued(con, batch['crew_id'], batch['work_date'])
    bundle = batch['bundles'][0]['id'] if batch['bundles'] else None
    if not issued and not bundle:
        return [], False
    change = one(con, """SELECT MAX(COALESCE(json_extract(detail,'$.legacy_change_id'),id)) AS last,
            MAX(CASE WHEN action!='LIST_CHANGED' THEN COALESCE(json_extract(detail,'$.legacy_change_id'),id) END) AS visit,
            (SELECT MAX(id) FROM audit_log WHERE entity='bundle' AND entity_id=? AND action='DISPLAY') AS sent
        FROM audit_log WHERE entity_id=? AND entity='batch'
          AND action IN ('ROUTE_REVIEW','VISIT_REMOVED','LIST_CHANGED')""", (bundle, batch['id']))
    guest = []
    for item in issued:
        # 조회 전용 QR은 접수 버전을 사용하지 않는다. 현장 업무는 버전이 다르면 결과를 받을 수 없다.
        changed = change['visit'] if item['entity'] == 'guest_list' else change['last']
        if item['n'] and (item['entity_id'] != batch['id'] or item['id'] < (changed or 0)):
            guest.append(item['entity'])
    return guest, bool(bundle and (change['last'] or 0) > (change['sent'] or 0))
