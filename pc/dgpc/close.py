"""마감: 마감 점검 요약·이월·마감 기록(회차)·팀장 확인.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import uuid

from dgpc import area, backup as _bk, close_receipt_store, close_receipt_view, label_auto, peer_close as _peer, peer_records, privacy as _pv
from dgpc.assign import finished_elsewhere, list_unloads
from dgpc.auditlog import _with_note
from dgpc.core import ACTOR, KST, LABELS, UserError, _date_ok, _secs, audit, close_info, get_setting, idempotent, now, one, rows, today_kst, tx
from dgpc.derive import collected_amount, derive, payment_core, payment_status, prefetch, restore_unassigned_status, settled_partial_ids
from dgpc.devices import crew_request_ids
from dgpc.intake import _snapshot
from dgpc.results import field_intakes, list_conflicts

LOG = logging.getLogger("dgpc")
# 마감 뒤 보유기간 지난 개인정보 정리가 실패했을 때 담당자에게 보일 안내(마감 기록 자체는 남는다)
PII_PURGE_FAILED = ("보유기간이 지난 개인정보를 이번 마감에서 정리하지 못했습니다. 마감 기록은 남았습니다. "
                    "설정 → 개인정보에서 [파기 실행]을 다시 누르고, 계속 실패하면 운영 관리자에게 알리세요.")

# ------------------------------------------------------------------ 일일 마감
CARRY_KIND = {"RECEIVED": "미배정", "ASSIGNED": "결과 없음", "IN_PROGRESS": "최종 결과 없음", "PARTIAL": "일부 수거 · 재방문 약속 없음",
              "NOT_COLLECTED": "미수거 · 재방문 약속 없음", "ON_HOLD": "보류 · 재방문 약속 없음"}


def carry_candidates(con, work_date: str, dong=None) -> list[dict]:
    """마감 때 다음 업무일로 넘길 접수: 그날 예정인데 끝나지 않은 건(미배정, 결과 없음, 재방문 약속 없는 일부·미수거·보류).
    재방문 약속이 있는 건은 이미 그 날짜로 옮겨져 있어 여기에 나오지 않는다."""
    out = []
    candidates = rows(con, """SELECT id, receipt_no, name, status, dong FROM request WHERE planned_date=?
            AND (? IS NULL OR dong=?) AND status NOT IN ('DONE','CANCELLED') ORDER BY receipt_no""", (work_date, dong, dong))
    settled = settled_partial_ids(con, [r["id"] for r in candidates if r["status"] == "PARTIAL"])
    for r in candidates:
        if r["id"] in settled:
            continue
        out.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "status": r["status"], "dong": r["dong"],
                    "kind": CARRY_KIND.get(r["status"], r["status"]), "to": area.next_working_day(con, work_date, r["dong"])})
    return out


def _carry(con, c: dict, work_date: str):
    """한 건을 다음 업무일로 옮긴다(이전 일정은 버전으로 보존, 활성 배정은 풀어 다시 배정할 수 있게)."""
    r = one(con, "SELECT * FROM request WHERE id=?", (c["id"],))
    con.execute("INSERT INTO request_version VALUES (?,?,?,?,?)",
                (r["id"], r["req_ver"], json.dumps(_snapshot(con, r["id"]), ensure_ascii=False), f"마감 이월 ({work_date} → {c['to']})", now()))
    released = con.execute("DELETE FROM active_assignment WHERE request_id=?", (r["id"],)).rowcount
    con.execute("UPDATE request SET req_ver=req_ver+1, planned_date=?, updated_at=? WHERE id=?", (c["to"], now(), r["id"]))
    restore_unassigned_status(con, r["id"])  # 결과 없이 넘기는 재방문 건은 지난 결과(일부 수거 등)로, 나머지는 접수로
    audit(con, "request", r["id"], "CARRY", {"reason": "마감 이월", "from": work_date, "to": c["to"], "kind": c["kind"], **({"released": True} if released else {})})


def _unload_text(con, uid: str) -> str:
    u = one(con, "SELECT c.name, u.volume_m3, u.weight_kg FROM unload_log u JOIN crew c ON c.id=u.crew_id WHERE u.id=?", (uid,))
    return " · ".join([u["name"], *([f"{u['volume_m3']:g}m³"] if u["volume_m3"] else []), *([f"{u['weight_kg']:,.10g}kg"] if u["weight_kg"] else [])]) if u else ""


def _post_close_edits(con, work_date: str, dong=None) -> list[dict]:
    """마감한 뒤 그날 접수·수납·환불 지급을 고쳤거나 하차를 넣은 기록(변경 이력의 '마감 후 수정' 표시)."""
    out = []
    for a in rows(con, """SELECT id, entity, entity_id, action, detail, at, actor FROM audit_log
            WHERE after_close=? AND entity IN ('request','payment','refund','unload') ORDER BY id""", (work_date,)):
        if a["entity"] == "unload":  # 접수가 아니라 팀의 기록이라 담당 동으로 거르지 않는다
            out.append({"at": a["at"], "actor": a["actor"], "entity": "unload", "request_id": None, "receipt_no": "", "action": a["action"],
                        "reason": _unload_text(con, a["entity_id"])})
            continue
        d = json.loads(_with_note(con, a)["detail"] or "{}")
        rid = a["entity_id"] if a["entity"] == "request" else d.get("request")
        rq = one(con, "SELECT receipt_no, dong FROM request WHERE id=?", (rid,)) if rid else None
        if dong and (not rq or rq["dong"] != dong):
            continue
        out.append({"at": a["at"], "actor": a["actor"], "entity": a["entity"], "request_id": rid, "receipt_no": rq["receipt_no"] if rq else "",
                    # 환불의 PAY 는 '지급'(수납의 '납부'와 다름). 대사 반영은 사유 대신 출처를 보인다
                    "action": "REFUND_PAY" if a["entity"] == "refund" and a["action"] == "PAY" else a["action"],
                    "reason": d.get("reason") or (f"{d['amount']:,}원" if a["entity"] == "refund" and isinstance(d.get("amount"), int) else "")
                    or (f"출처 {d['source']}" if d.get("source") else "")})
    return out


def reclose_days(con, since: str, until: str) -> list[str]:
    """마감한 뒤 접수·수납·환불·수거 결과·하차나 공유받은 집계가 바뀌었는데 아직 다시 마감하지 않은 날(오래된 순)."""
    office = _peer.local(con)
    dong = office["scope"] if office and office["scope"] != "*" else None
    edited = {r["d"] for r in rows(con, """SELECT DISTINCT a.after_close AS d FROM audit_log a
        WHERE a.after_close BETWEEN ? AND ? AND +a.entity IN ('request','payment','refund','unload')  -- +: 종류 색인 대신 '마감 후 수정' 색인으로 찾는다
        AND a.id>COALESCE((SELECT MAX(c.id) FROM audit_log c WHERE c.entity='day' AND c.entity_id=a.after_close AND c.action='CLOSE'),0)
        AND (? IS NULL OR a.entity='unload' OR EXISTS (SELECT 1 FROM request r WHERE r.dong=? AND r.id=CASE WHEN a.entity='request' THEN a.entity_id
            ELSE json_extract(a.detail,'$.request') END))""", (since, until, dong, dong))}
    return sorted(edited | _peer.changed_closes(con, since, until))


def _recovery_visits(con, batch_ids, dong=None):
    """전송 이력으로 확인되는 최종 결과와 PC 직접 수거를 접수·회차에 연결한다."""
    return rows(con, """WITH visits AS (
        SELECT s.request_id, b.id AS batch_id, b.crew_id, b.work_date, b.created_at,
            r.planned_date, r.receipt_no, r.name, r.status, a.batch_id AS active_batch_id
        FROM assignment_batch b JOIN assignment_stop s ON s.batch_id=b.id
        JOIN request r ON r.id=s.request_id LEFT JOIN active_assignment a ON a.request_id=r.id
        WHERE b.id IN (SELECT value FROM json_each(?)) AND r.status<>'CANCELLED' AND (? IS NULL OR r.dong=?)
    ), attempts AS (
        SELECT e.event_id,e.request_id,e.assign_ver,e.device_id,e.base_req_ver,
            i.imported_at,COALESCE(e.resolved_at,i.imported_at) AS applied_at,
            CASE WHEN julianday(e.device_ts)<=julianday(i.imported_at,'+10 minutes')
                AND e.device_ts>='2020' THEN julianday(e.device_ts) END AS device_at,
            log.id AS import_audit_id,json_extract(log.detail,'$.work_date') AS file_date
        FROM result_event e JOIN result_import i ON i.id=e.import_id
        LEFT JOIN audit_log log ON log.entity='import' AND log.entity_id=i.id AND log.action='RESULT'
        WHERE e.request_id IN (SELECT request_id FROM visits)
            AND e.kind='ATTEMPT' AND e.apply_status='APPLIED' AND e.assign_ver>0
            AND e.device_id=i.device_id
            AND json_extract(e.body_json,'$.outcome') IN ('DONE','PARTIAL','NOT_COLLECTED','ON_HOLD')
    ), origins AS (
        SELECT e.event_id,e.request_id,e.applied_at,e.file_date,e.device_at,b.id AS batch_id,b.work_date,
            COUNT(*) OVER (PARTITION BY e.event_id) AS candidates
        FROM attempts e JOIN assignment_stop s ON s.request_id=e.request_id
        JOIN assignment_batch b ON b.id=s.batch_id AND b.assign_ver=e.assign_ver
        LEFT JOIN request_version v ON v.request_id=e.request_id AND v.req_ver=e.base_req_ver-1
        WHERE EXISTS (SELECT 1 FROM transfer_bundle t
            LEFT JOIN audit_log sent ON sent.entity='bundle' AND sent.entity_id=t.id AND sent.action='DISPLAY'
            WHERE t.batch_id=b.id
            AND t.work_date=b.work_date AND t.assign_ver=b.assign_ver AND t.device_id=e.device_id
            AND t.displayed_at<=e.imported_at AND (v.at IS NULL OR t.displayed_at>=v.at)
            AND (sent.id IS NULL OR e.import_audit_id IS NULL OR sent.id<e.import_audit_id)
            AND (e.device_at IS NULL OR julianday(t.displayed_at)<=e.device_at)
            AND (json_type(sent.detail,'$.stop_versions') IS NULL OR EXISTS (
                SELECT 1 FROM json_each(sent.detail,'$.stop_versions') AS stop
                WHERE stop.key=e.request_id AND (e.base_req_ver IS NULL OR stop.value=e.base_req_ver))))
    ), judged AS (
        -- 날짜마다 갱신본 번호가 다시 시작한다. 접수·갱신본·기기만으로 후보가 둘이면 임의로 택하지 않는다.
        SELECT *, candidates=1 AND (CASE WHEN file_date IS NULL THEN device_at IS NOT NULL ELSE file_date=work_date END) AS verified
        FROM origins
    ), mobile AS (
        SELECT request_id,batch_id,MAX(CASE WHEN verified THEN applied_at END) AS at,
            MAX(NOT verified) AS uncertain
        FROM judged GROUP BY request_id,batch_id
    ), earlier AS (
        -- 일하는 중에 목록을 다시 보낸 날: 같은 팀이 앞 갱신본으로 끝낸 결과를 새 목록 뒤에 가져왔으면 더 기다릴 결과가 없다.
        -- 새 목록보다 먼저 반영된 결과는 재방문 전의 것이라 치지 않는다.
        SELECT v.request_id,v.batch_id,MAX(j.applied_at) AS at
        FROM visits v JOIN judged j ON j.request_id=v.request_id AND j.batch_id<>v.batch_id AND j.verified
        JOIN assignment_batch b ON b.id=j.batch_id AND b.crew_id=v.crew_id AND b.work_date=v.work_date
        WHERE j.applied_at>v.created_at GROUP BY v.request_id,v.batch_id
    ), pc_entry AS (
        SELECT v.request_id,v.batch_id,MAX(e.at) AS at,
            MAX(CASE WHEN json_type(e.detail,'$.guest_entry')='text' THEN e.at END) AS guest_at
        FROM visits v JOIN audit_log e ON e.entity_id=v.request_id AND e.entity='request' AND e.action='PC_COLLECTION'
        LEFT JOIN request_version prior ON prior.request_id=v.request_id AND prior.req_ver=json_extract(e.detail,'$.req_ver')-1
        WHERE json_extract(e.detail,'$.collected_on')=v.work_date AND (
            json_extract(e.detail,'$.batch_id')=v.batch_id OR (
                json_type(e.detail,'$.batch_id') IS NULL
                AND json_extract(prior.snapshot_json,'$.active_crew_id')=v.crew_id
                AND json_extract(prior.snapshot_json,'$.planned_date')=v.work_date AND v.created_at<=e.at
                AND (SELECT COUNT(*) FROM assignment_stop s JOIN assignment_batch b ON b.id=s.batch_id
                    WHERE s.request_id=v.request_id AND b.crew_id=v.crew_id AND b.work_date=v.work_date AND b.created_at<=e.at)=1
            ) OR (
                -- 마감으로 이월한 뒤 실제 수거일로 입력했으면 배정이 이미 풀려 있다. 이월하기 직전에 맡았던 팀의 그날 방문으로 본다.
                COALESCE(json_type(e.detail,'$.batch_id'),'null')='null'
                AND EXISTS (SELECT 1 FROM audit_log c WHERE c.entity='request' AND c.entity_id=v.request_id AND c.action='CARRY'
                    AND c.id<e.id AND c.at>=v.created_at AND json_extract(c.detail,'$.from')=v.work_date)
                AND v.crew_id=(SELECT json_extract(x.snapshot_json,'$.active_crew_id') FROM request_version x
                    WHERE x.request_id=v.request_id AND x.req_ver<json_extract(e.detail,'$.req_ver')
                        AND json_extract(x.snapshot_json,'$.planned_date')=v.work_date ORDER BY x.req_ver DESC LIMIT 1)
            )
        ) GROUP BY v.request_id,v.batch_id
    )
    SELECT v.request_id,v.batch_id,v.receipt_no,v.name,v.status='DONE' AND v.active_batch_id IS NULL AS finished,
        CASE WHEN p.guest_at IS NOT NULL AND (m.at IS NULL OR p.guest_at>m.at) THEN p.guest_at ELSE m.at END AS mobile_at,
        p.at AS pc_at,m.uncertain,x.at AS earlier_at
    FROM visits v LEFT JOIN mobile m ON m.request_id=v.request_id AND m.batch_id=v.batch_id
    LEFT JOIN pc_entry p ON p.request_id=v.request_id AND p.batch_id=v.batch_id
    LEFT JOIN earlier x ON x.request_id=v.request_id AND x.batch_id=v.batch_id
    WHERE m.at IS NOT NULL OR m.uncertain OR p.at IS NOT NULL OR x.at IS NOT NULL OR v.active_batch_id=v.batch_id
        OR (v.active_batch_id IS NULL AND v.planned_date=v.work_date)
        OR EXISTS (SELECT 1 FROM audit_log e WHERE e.entity='request' AND e.entity_id=v.request_id AND e.action='CARRY'
            AND e.at>=v.created_at AND json_extract(e.detail,'$.from')=v.work_date)
    ORDER BY v.receipt_no""", (json.dumps(batch_ids), dong, dong))


def _team_recovery(con, work_date, crew_id=None, dong=None):
    batches = rows(con, """SELECT b.id AS batch_id,b.work_date,b.crew_id,c.name AS crew,b.assign_ver,
        t.displayed_at AS sent_at,t.receipt_confirmed_at,
        (SELECT g.at FROM audit_log g WHERE g.entity_id=b.id AND g.entity='guest_work_list' AND g.action='ISSUE'
            ORDER BY g.id DESC LIMIT 1) AS guest_issued_at
        FROM assignment_batch b JOIN crew c ON c.id=b.crew_id
        LEFT JOIN transfer_bundle t ON t.id=(
            SELECT id FROM transfer_bundle WHERE batch_id=b.id AND device_id=c.device_id
                AND work_date=b.work_date AND assign_ver=b.assign_ver AND displayed_at IS NOT NULL
            ORDER BY displayed_at DESC,rowid DESC LIMIT 1
        ) WHERE b.work_date=? AND b.status='ACTIVE'""" + (" AND b.crew_id=?" if crew_id is not None else "") +
        " ORDER BY c.name,b.id", (work_date,) if crew_id is None else (work_date, crew_id))
    grouped = {b["batch_id"]: [] for b in batches}
    if grouped:
        for visit in _recovery_visits(con, list(grouped), dong):
            grouped[visit["batch_id"]].append(visit)
    if dong:
        batches = [b for b in batches if grouped[b["batch_id"]]]
    outstanding = []
    for b in batches:
        visits = grouped[b["batch_id"]]
        waiting = [v for v in visits if not v["mobile_at"] and not v["pc_at"] and not v["earlier_at"]]
        # 전날 목록의 늦은 결과처럼 이 배정 밖에서 이미 끝난 접수는 휴대폰 목록에서도 빠지므로, 받을 결과로 세지 않는다
        elsewhere = finished_elsewhere(con, b, [v["request_id"] for v in waiting if v["finished"]])
        visits = [v for v in visits if v["request_id"] not in elsewhere]
        waiting = [v for v in waiting if v["request_id"] not in elsewhere]
        applied = sum(bool(v["mobile_at"]) for v in visits)
        pc = sum(bool(v["pc_at"]) and not v["mobile_at"] for v in visits)
        earlier = sum(bool(v["earlier_at"]) and not v["mobile_at"] and not v["pc_at"] for v in visits)
        last = max((at for v in visits for at in (v["mobile_at"], v["pc_at"], v["earlier_at"]) if at), default=None)
        stage = "EMPTY" if not visits else "COMPLETE" if not waiting else "PARTIAL" if applied or pc or earlier else "WAITING"
        if b["sent_at"]:
            receipt = "CONFIRMED" if b["receipt_confirmed_at"] else "UNCONFIRMED"
        else:
            receipt = "GUEST_ISSUED" if b["guest_issued_at"] else "UNSENT"
            b["sent_at"] = b["guest_issued_at"]
        b.update(total=len(visits), applied=applied, earlier=earlier, pc=pc, missing=len(waiting),
                 uncertain=sum(bool(v["uncertain"]) for v in waiting), last_applied_at=last,
                 stage=stage, receipt_status=receipt)
        outstanding.extend({"id": v["request_id"], "receipt_no": v["receipt_no"], "name": v["name"]} for v in waiting)
    return batches, outstanding


def _missing_teams(recovery):
    return [{k: b[k] for k in ("crew_id", "crew", "sent_at", "work_date", "assign_ver", "missing")}
            for b in recovery if b["sent_at"] and b["missing"]]


def crews_without_result(con, work_date: str) -> list[dict]:
    return _missing_teams(_team_recovery(con, work_date)[0])


def _peer_view(con, work_date: str) -> dict | None:
    """공유 범위와 중복 접수 수, 마감 내역을 같은 DB 시점에서 확인한다."""
    with _peer.reading(con):
        me = _peer.local(con)
        if not me:
            return None
        peers = [p["node_id"] for p in rows(con, """SELECT node_id FROM peer_partner WHERE state!='REVOKED'
            AND julianday(last_ok)>=julianday('now','-30 days')""")]
        duplicates = peer_records.duplicate_count_for_date(con, work_date, allowed_peers=peers,
            allowed_dongs=None if me["scope"] == "*" else [me["scope"]])
        return _peer.overview(con, work_date, duplicates=duplicates)


def day_summary(con, work_date: str, crew_id: str | None = None) -> dict:
    """crew_id: None = 전체(사무실), 문자열 = 그 팀 범위. 빈 문자열(팀이 연결되지 않은 수거팀 계정)은 아무 접수도 보이지 않는다."""
    scoped = crew_id is not None
    office = _peer.local(con)
    scope = office["scope"] if office else None
    dong = office["scope"] if office and office["scope"] != "*" else None
    reqs = rows(con, "SELECT * FROM request WHERE planned_date=? AND (? IS NULL OR dong=?)", (work_date, dong, dong))
    if scoped:
        mine = crew_request_ids(con, crew_id)
        reqs = [r for r in reqs if r["id"] in mine]
    # 다른 동으로 이관했거나 동을 정하지 못한 이 PC의 원본은 담당 동 마감이 세지 않는다(누가 마감할지는 peer_close). 조용히 빠지지 않게 알린다
    outside = rows(con, "SELECT r.id, r.receipt_no, r.dong, r.status FROM request r WHERE r.planned_date=? AND COALESCE(r.dong,'')<>?"
                   + _peer._not_retired(con) + " ORDER BY r.receipt_no", (work_date, dong)) if dong and not scoped else []
    holds = label_auto.day_holds(con, work_date, dong=dong, allowed=mine if scoped else None)
    by_status: dict[str, int] = {}
    pending_fee, revisit, cancelled_collected = [], [], []
    result_recovery, no_result = _team_recovery(con, work_date, crew_id, dong)
    pre = prefetch(con, [r["id"] for r in reqs], ("items", "events", "links", "payments", "partial"))
    derived = {}
    settled = settled_partial_ids(con, [r["id"] for r in reqs if r["status"] == "PARTIAL"])
    for r in reqs:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        st = derived[r["id"]] = derive(con, r, pre)
        if st["fee"]["pending_count"] and r["status"] != "CANCELLED":
            pending_fee.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "count": st["fee"]["pending_count"]})
        # 취소는 그대로 두되(취소된 접수의 결과는 충돌함에서 사람이 반영한 것) 실제로 실어 온 물건의 수수료·환불을 놓치지 않게 드러낸다
        if r["status"] == "CANCELLED" and (qty := sum(line["qty_collected"] for line in st["lines"])):
            cancelled_collected.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "qty": qty, "amount": collected_amount(st),
                                        "paid": payment_core(r, st["fee"]["final"], pre["payments"][r["id"]], pre["partial"][r["id"]], state=st)["paid"]})
        if r["status"] in ("PARTIAL", "NOT_COLLECTED", "ON_HOLD") and r["id"] not in settled:
            revisit.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "status": r["status"], "remaining": st["remaining_total"],
                            "next_date": r["planned_date"] if r["planned_date"] != work_date else None, "appt": [r["appt_start"], r["appt_end"]] if r["appt_start"] else None})
    # 휴대폰 v0.10 기록 확인: 스티커 없음·불일치, 추가 금액 고지 거부, 미수거인데 사진도 사진 없는 사유도 없음
    sticker_issues, fee_refused, no_evidence = [], [], []
    for r in reqs:
        if r["status"] == "CANCELLED":
            continue
        fx = derived[r["id"]]["field"]
        bad = [v for v in fx["stickers"].values() if v["result"] in ("MISSING", "MISMATCH")]
        if bad:
            sticker_issues.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "count": len(bad),
                                   "kinds": sorted({LABELS["sticker"]["MISSING"] if v["result"] == "MISSING" else LABELS["sticker"]["MISMATCH"] for v in bad}),
                                   "left": sum(1 for v in bad if v["decision"] == "LEAVE")})
        if any(n["response"] == "REFUSED" for n in fx["fee_notices"]):
            last = [n for n in fx["fee_notices"] if n["response"] == "REFUSED"][-1]
            fee_refused.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "extra": last["extra"]})
        if r["status"] == "NOT_COLLECTED" and not fx["no_photo_reason"] and not one(con, "SELECT 1 AS x FROM photo WHERE request_id=?", (r["id"],)):
            no_evidence.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"]})
    ids = {r["id"] for r in reqs}
    photos = [x for x in rows(con, """SELECT p.photo_id, p.request_id, r.receipt_no FROM photo p JOIN request r ON r.id=p.request_id
        WHERE r.planned_date=? AND p.recovery_status!='RECOVERED'""", (work_date,)) if x["request_id"] in ids]
    conflicts = [c for c in list_conflicts(con) if c["request_id"] in ids]
    unpaid = []
    for r in reqs:
        if r["status"] in ("DONE", "PARTIAL", "NOT_COLLECTED", "ON_HOLD", "CANCELLED"):
            ps = payment_core(r, derived[r["id"]]["fee"]["final"], pre["payments"][r["id"]], pre["partial"][r["id"]],
                              state=derived[r["id"]])
            if ps["status"] in ("UNPAID", "UNDERPAID", "OVERPAID_REVIEW", "AMOUNT_PENDING", "PAID_AMOUNT_PENDING", "REFUND_NEEDED", "OVERREFUNDED_REVIEW"):
                unpaid.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "status": ps["status"], "calculated": ps["calculated"],
                               "levied": ps["levied"], "paid": ps["paid"]})
    if not scoped:  # 예정일이 없거나 다른 날인 접수라도 이날 취소했고 환불할 돈이 남았으면 함께 본다
        d0 = dt.datetime.fromisoformat(work_date).replace(tzinfo=KST).astimezone(dt.timezone.utc)
        rng = (d0.strftime("%Y-%m-%dT%H:%M:%SZ"), (d0 + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for r in rows(con, """SELECT * FROM request WHERE status='CANCELLED' AND cancelled_at>=? AND cancelled_at<? AND COALESCE(planned_date,'')!=?
                AND pay_status='REFUND_NEEDED' AND (? IS NULL OR dong=?)""", (*rng, work_date, dong, dong)):
            ps = payment_status(con, r["id"])
            if ps["status"] == "REFUND_NEEDED":
                unpaid.append({"id": r["id"], "receipt_no": r["receipt_no"], "name": r["name"], "status": ps["status"], "calculated": ps["calculated"],
                               "levied": ps["levied"], "paid": ps["paid"]})
    unloads = [u for u in list_unloads(con, work_date) if not scoped or u["crew_id"] == crew_id]
    # 동별 현황 (오늘 건수·완료·미처리·한도 대비)
    dongs = []
    by_dong: dict[str, list] = {}
    for r in reqs:
        by_dong.setdefault(r["dong"] or "", []).append(r)
    for d in area.list_dongs(con):
        if dong and d["name"] != dong:
            continue
        lst = by_dong.pop(d["name"], [])
        if not lst and not d["active"]:
            continue
        live = [r for r in lst if r["status"] != "CANCELLED"]
        dongs.append({"dong": d["name"], "total": len(live), "done": sum(r["status"] == "DONE" for r in live),
                      "open": sum(r["status"] not in ("DONE",) for r in live), "limit": d["daily_limit"], "limit_m3": d["daily_limit_m3"],
                      "m3": round(sum(area.request_volume(con, r["id"]) for r in live), 2) if d["daily_limit_m3"] else None,
                      "crew": d["crew_name"], "working": area.working_reason(con, work_date, d) is None})
    for name, lst in by_dong.items():  # 동 미지정·지운 동
        live = [r for r in lst if r["status"] != "CANCELLED"]
        dongs.append({"dong": name or None, "total": len(live), "done": sum(r["status"] == "DONE" for r in live), "open": sum(r["status"] != "DONE" for r in live),
                      "limit": None, "limit_m3": None, "m3": None, "crew": None, "working": True})
    closes = rows(con, """SELECT id, seq, closed_at, closed_by, note, carried_json, status, approved_by, approved_at, approve_note, approval_required,
            json_extract(summary_json, '$.completion') AS completion, json_extract(summary_json, '$.unchecked') AS unchecked
        FROM day_close_log WHERE work_date=? AND (? IS NULL OR office_scope=? OR office_scope IS NULL)
        ORDER BY seq""", (work_date, scope, scope))
    for c in closes:
        moved = json.loads(c.pop("carried_json") or "[]")
        c["carried"] = len(moved)
        if not scoped:  # 이월하면 예정일이 바뀌어 '이월 대상'에서 사라진다. 팀장이 확인할 때 볼 수 있게 회차에 남긴 목록을 준다
            c["carried_items"] = _carried_items(con, moved)
        c["approval_required"] = bool(c["approval_required"])
        c["unchecked"] = json.loads(c["unchecked"]) if c["unchecked"] else None  # 연결되지 않은 동 PC를 사유로 넘긴 본청 회차
        # 단독 마감 회차: 마감 뒤 자동 백업 결과(성공·파일·실패 사유)를 회차와 함께 보여 준다. 팀장 확인 회차는 확인 때 백업하므로 없음
        completion = c.pop("completion")
        c["backup"] = None if c["approval_required"] else _round_backup(completion)
        c["pii_purge_error"] = _round_purge_error(completion)
    cap = area.capacity_settings(con)
    crews_nr = _missing_teams(result_recovery)
    archive = close_receipt_view.archive(con, work_date) if not office and not scoped else None
    return {"work_date": work_date, "total": len(reqs), "by_status": by_status, "no_result": no_result, "pending_fee": pending_fee,
            "label_holds": holds, "labels_pending": sum(h["pending"] for h in holds),
            "crews_no_result": crews_nr, "result_recovery": result_recovery,
            "revisit": revisit, "photos_missing": len(photos), "conflicts": len(conflicts),
            "unconfirmed_bundles": sum(b["receipt_status"] == "UNCONFIRMED" for b in result_recovery),
            "field_intakes": sum(1 for r in field_intakes(con) if not dong or r["dong"] == dong),
            "payments": unpaid, "cancelled_collected": cancelled_collected, "unloads": unloads, "sticker_issues": sticker_issues, "fee_refused": fee_refused, "no_evidence": no_evidence,
            "unload_total": {"volume_m3": round(sum(u["volume_m3"] or 0 for u in unloads), 2), "weight_kg": round(sum(u["weight_kg"] or 0 for u in unloads), 1)},
            "carry": [] if scoped else carry_candidates(con, work_date, dong), "outside_scope": outside, "dongs": dongs,
            "capacity": {"limit": cap["daily_count"], "booked": sum(1 for r in reqs if r["status"] != "CANCELLED")},
            "working": area.working_reason(con, work_date),
            "post_close_edits": [] if scoped else _post_close_edits(con, work_date, dong),
            "peer": None if scoped else _peer_view(con, work_date),  # 기관망 공유 마감(단독 PC는 None)
            **({"receipt_archive": archive} if archive else {}),
            "closes": closes, "closed": closes[-1] if closes else None, "close_approval_required": get_setting(con, "close_approval_required")}


def close_day(con, work_date: str, note: str = "", close_secs=None, *, client_req_id=None, unchecked_reason: str = "", unchecked_nodes=()) -> dict:
    """미처리 건 이월과 마감 회차를 한 번 기록한 뒤, 1인 마감이면 커밋된 DB를 백업한다.
    unchecked_reason: 연결되지 않는 동 PC(unchecked_nodes = 담당자가 화면에서 본 상대)를 확인하지 못하고 본청이 마감하는 사유."""
    with tx(con):
        result = idempotent(con, ACTOR.get(), "close", client_req_id,
                            lambda: _record_day(con, work_date, note, close_secs, unchecked_reason, unchecked_nodes))
    if result.get("approval_required", True):
        return result
    # 요청 키를 재사용한 경우 지금 열려 있는 날짜·회차와 무관하게 원래 회차의 결과를 반환한다.
    round_key = (result["work_date"], result["seq"])
    # 파일을 내보내기 시작하는 것과 실제 완료는 구분한다. 강제 종료 후 재전송해도 같은 백업을 두 번 만들지 않는다.
    with tx(con):
        saved = one(con, """SELECT json_extract(summary_json, '$.completion') AS completion
            FROM day_close_log WHERE work_date=? AND seq=?""", round_key)
        if saved["completion"]:
            return {**result, **json.loads(saved["completion"])}
        _set_completion(con, round_key, {"pii_purge": None, "backup": {"ok": False,
            "error": "마감은 기록되었습니다. 자동 백업 완료 여부는 설정 → 백업의 실행 결과와 보관 목록에서 확인해 주세요."}})
    return {**result, **_finish_close(con, "CLOSE_SOLO", round_key)}


def _carried_items(con, moved: list[dict]) -> list[dict]:
    """회차가 옮긴 접수. 옮긴 날·사유는 마감 때 남긴 값, 이름·동은 지금 접수의 값(개인정보를 정리했으면 정리된 값)."""
    names = {r["id"]: r for r in rows(con, "SELECT id, name, dong FROM request WHERE id IN (SELECT value FROM json_each(?))",
                                      (json.dumps([m["id"] for m in moved]),))} if moved else {}
    return [{"id": m["id"], "receipt_no": m["receipt_no"], "name": names.get(m["id"], {}).get("name"), "dong": names.get(m["id"], {}).get("dong"),
             "kind": m.get("kind"), "to": m["to"]} for m in moved]


def _round_backup(completion_json) -> dict | None:
    """회차에 남긴 자동 백업 결과에서 화면에 보일 것만(성공 여부·파일 이름·실패 사유). 기록이 없으면 None."""
    try:
        backup = (json.loads(completion_json) or {}).get("backup") if completion_json else None
    except ValueError:
        return None
    return {k: backup[k] for k in ("ok", "file", "error") if k in backup} if isinstance(backup, dict) else None


def _round_purge_error(completion_json) -> str | None:
    """회차에 남긴 마감 뒤 개인정보 정리 실패 안내. 정리됐거나 기록이 없으면 None."""
    try:
        value = (json.loads(completion_json) or {}).get("pii_purge_error") if completion_json else None
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def retry_close_backup(con, work_date: str) -> dict:
    """단독 마감 회차의 자동 백업만 다시 실행한다. 마감 회차와 이월은 새로 만들지 않고, 그 회차에 남긴 백업 결과만 바꾼다.
    이미 백업이 끝난 회차면 새 백업을 만들지 않고 그 결과를 돌려준다(already)."""
    with tx(con):
        c = close_info(con, work_date)
        if not c:
            raise UserError("아직 마감 기록이 없습니다. 먼저 마감을 기록하세요.")
        if c["approval_required"]:
            raise UserError("팀장 확인을 받는 회차는 팀장 확인 때 백업합니다. 백업만 따로 하려면 설정 → 백업에서 실행하세요.")
        round_key = (work_date, c["seq"])
        saved = _round_backup(one(con, "SELECT json_extract(summary_json, '$.completion') AS completion FROM day_close_log WHERE id=?", (c["id"],))["completion"])
        if saved and saved.get("ok"):
            return {"work_date": work_date, "seq": c["seq"], "backup": saved, "already": True}
    out = {}

    def record_result(result):
        out["backup"] = {k: v for k, v in result.items() if k in ("ok", "file", "error")}
        con.execute("""UPDATE day_close_log SET summary_json=json_set(summary_json, '$.completion',
            json_set(COALESCE(json_extract(summary_json, '$.completion'), json('{}')), '$.backup', json(?))) WHERE work_date=? AND seq=?""",
                    (json.dumps(out["backup"], ensure_ascii=False), *round_key))

    _bk.make_auto(con, "CLOSE_SOLO_RETRY", on_record=record_result)
    return {"work_date": work_date, "seq": c["seq"], "already": False,
            "backup": out.get("backup") or {"ok": False, "error": "자동 백업 결과를 확인하지 못했습니다. 설정 → 백업의 실행 결과를 확인해 주세요."}}


def _set_completion(con, round_key, completion):
    con.execute("""UPDATE day_close_log SET summary_json=json_set(summary_json, '$.completion', json(?))
        WHERE work_date=? AND seq=?""", (json.dumps(completion, ensure_ascii=False), *round_key))


def _require_labels(holds):
    if holds:
        count = sum(h["pending"] for h in holds)
        raise UserError(f"마감 보류 · 수거 기록 {len(holds)}건의 배출표 {count}장이 미확정입니다. "
                        "배출표 관리에서 실물 확인과 수거일 당시 행정동 재고를 대조하세요.")


def _record_day(con, work_date, note, close_secs, unchecked_reason="", unchecked_nodes=()):
    if not _date_ok(work_date or ""):
        raise UserError("마감할 날짜를 골라 주세요.")
    if work_date > today_kst():  # 미래 날짜를 마감하면 배정이 풀리고 예정일이 옮겨진다
        raise UserError("아직 오지 않은 날은 마감할 수 없습니다.")
    s = day_summary(con, work_date)
    _require_labels(s["label_holds"])
    peer = s.pop("peer")
    reason = unchecked_reason.strip()[:200] if isinstance(unchecked_reason, str) else ""
    skipped = _peer.require_ready(peer, reason=reason, seen=unchecked_nodes if isinstance(unchecked_nodes, (list, tuple)) else ())
    if skipped:
        s["unchecked"] = {"reason": reason, "peers": [{k: u[k] for k in ("label", "group", "last_ok", "checked_at", "seq")} for u in skipped]}
    carry = s["carry"]
    for k in ("closed", "closes", "post_close_edits", "dongs", "receipt_archive"):
        s.pop(k, None)
    for k in ("sticker_issues", "fee_refused", "no_evidence", "cancelled_collected", "outside_scope"):  # 요약에는 건수만
        s[k] = len(s.get(k) or [])
    with tx(con):
        for c in carry:
            _carry(con, c, work_date)
        previous = one(con, "SELECT MAX(seq) AS n FROM day_close_log WHERE work_date=?", (work_date,))["n"] or 0
        previous = max(previous, close_receipt_store.next_floor(con, work_date))
        seq = previous + 1
        closed_at = now()
        con.execute("""INSERT INTO day_close_log (id, work_date, seq, closed_at, closed_by, summary_json, note, status, approval_required, carried_json, office_scope)
            VALUES (?,?,?,?,?,?,?,'RECORDED',?,?,?)""", (str(uuid.uuid4()), work_date, seq, closed_at, ACTOR.get(), json.dumps(s, ensure_ascii=False), (note or "")[:300],
                s["close_approval_required"], json.dumps([{"id": c["id"], "receipt_no": c["receipt_no"], "to": c["to"], "kind": c["kind"]} for c in carry], ensure_ascii=False),
                peer["scope"] if peer else ""))
        audit(con, "day", work_date, "CLOSE", {"seq": seq, "open_items": len(s["no_result"]) + len(s["revisit"]) + s["conflicts"] + s["photos_missing"],
                                               "carried": len(carry), "approval_required": s["close_approval_required"], **_secs("close_secs", close_secs),
                                               **({"unchecked": [u["label"] for u in skipped], "reason": reason} if skipped else {})})
        if peer:
            _peer.freeze(con, work_date, seq, carry, refs=_peer.refs_without(peer, skipped), closed_at=closed_at)
    warns = [f"{c['crew']}: 갱신본 {c['assign_ver']}에 반영되지 않은 결과가 {c['missing']}건 있습니다." for c in s["crews_no_result"]]
    return {**s, "seq": seq, "carried": carry, "warnings": warns, "approval_required": s["close_approval_required"]}


def approve_close(con, work_date: str, note: str = "") -> dict:
    """팀장 확인(두 번째 단계). 마감을 기록한 사람은 확인할 수 없다. 다시 마감하면 새 회차를 다시 확인해야 한다."""
    with tx(con):
        c = close_info(con, work_date)
        if not c:
            raise UserError("아직 마감 기록이 없습니다. 담당자가 먼저 마감을 기록해야 합니다.")
        if c["status"] == "APPROVED":
            raise UserError("이미 확인한 마감입니다.")
        if not c["approval_required"]:
            raise UserError("이 회차는 담당자 1인 마감으로 완료되었습니다.")
        if not get_setting(con, "close_approval_required"):
            raise UserError("현재 일일 마감에서 팀장 확인을 사용하지 않습니다.")
        if c["closed_by"] and c["closed_by"] == ACTOR.get():
            raise UserError("마감을 기록한 사람은 확인할 수 없습니다. 팀장(검토자)이 확인해 주세요.")
        _peer.require_ready(_peer_view(con, work_date), approving=True)
        office = _peer.local(con)
        dong = office["scope"] if office and office["scope"] != "*" else None
        _require_labels(label_auto.day_holds(con, work_date, dong=dong))
        con.execute("UPDATE day_close_log SET status='APPROVED', approved_by=?, approved_at=?, approve_note=? WHERE id=?",
                    (ACTOR.get(), now(), (note or "")[:300], c["id"]))
        unchecked = json.loads(c["summary_json"]).get("unchecked")
        audit(con, "day", work_date, "APPROVE", {"seq": c["seq"], **({"unchecked": [p["label"] for p in unchecked["peers"]]} if unchecked else {})})
        out = close_info(con, work_date)
    return {**out, **_finish_close(con, "CLOSE_APPROVE")}


def _finish_close(con, reason, round_key=None):
    # 마감 완료 후 보유기간 지난 개인정보·접속 기록 정리와 백업. 실패해도 마감 기록은 남긴다.
    out = {}
    try:
        out["pii_purge"] = _pv.purge_pii(con, trigger=reason)["count"]
        _pv.purge_old_access(con)
    except Exception as e:  # noqa: BLE001 — 정리가 실패해도 마감은 남기되, 조용히 넘기지 않는다(개인정보 보유기간 준수)
        # 로그에는 예외 종류만 남긴다(메시지에 접수 내용이 섞일 수 있어 쓰지 않음)
        LOG.error("마감 뒤 개인정보 정리 실패 (%s): %s", reason, type(e).__name__)
        out["pii_purge"] = None
        out["pii_purge_error"] = PII_PURGE_FAILED

    def record_result(result):
        out["backup"] = {k: v for k, v in result.items() if k in ("ok", "file", "error")}
        if round_key:
            _set_completion(con, round_key, out)

    _bk.make_auto(con, reason, on_record=record_result)
    return out
