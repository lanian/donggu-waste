"""현장 결과: 결과 파일 반영(이벤트 한 번만)·충돌함·현장 접수/정정·단독 휴대폰 자료 옮기기.
"""
from __future__ import annotations

import base64
from contextlib import nullcontext
import hashlib
import json
import os
import re
import uuid
import zlib
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import dgproto as P
from dgpc import store as _store, area, collection, label_auto, peer_numbers
from dgpc.core import (ACTOR, StaleError, UserError, _after_close, _date_ok, _int_clamp, _kst_date, _num, _sane_ts, audit, close_info, norm_phone, now, one, require_current_crew,
                       rows, today_kst, tx)
from dgpc.derive import FINAL, derive, restore_unassigned_status
from dgpc.devices import _open_from_device, _require_active_device, crew_at_import
from dgpc.fees import fee_rows, fee_state
from dgpc.collection import event_order, event_time
from dgpc.intake import CANCEL_CODES, _cancel, _insert_item, _insert_request, _reason, _resolve_dong, _snapshot, build_items, validate

def _refresh_status(con, rid, new_attempt: bool = True, new_location: bool = False, earlier_day: bool = False):
    """현장 결과에 따라 업무 상태를 갱신한다. 최종 결과가 나오면 활성 배정을 풀어 재배정할 수 있게 한다.
    new_attempt=False: 이번에 들어온 기록에 수거 결과(ATTEMPT)가 없음. 재방문으로 다시 배정된 접수라면 지난 방문의 결과로
    되돌리지 않는다(도착·연락 기록만 먼저 와도 배정이 풀리고 '미수거'로 돌아가던 문제).
    new_location=True일 때만 이번에 반영된 위치를 원본에 쓴다(주소 정정으로 비운 위치를 과거 기록으로 복원하지 않음).
    earlier_day=True: 이번 수거 결과가 지금 배정보다 앞선 날의 것(_from_earlier_day). 남은 수량이 있으면 결과를 먼저 넣고 다시 배정한 것과
    같게 둔다(지금 배정·상태는 그대로, 완료일만 그 결과의 시각). 오늘 방문이 이미 시작됐으면 남은 수량은 오늘 센 것이라 보지 않는다. 풀어 버리면 예정일은 그대로인 채 배정과 다음 목록에서 말없이 빠진다."""
    r = one(con, "SELECT * FROM request WHERE id=?", (rid,))
    if not r or r["status"] == "CANCELLED":
        return
    st = derive(con, r)
    new = r["status"]
    assigned = bool(one(con, "SELECT 1 AS x FROM active_assignment WHERE request_id=?", (rid,)))
    stale_outcome = not new_attempt and assigned
    if earlier_day and assigned and not new_attempt:
        pass  # 충돌함에서 어제 방문의 품목 기록만 먼저 반영한 때: 오늘 방문은 아직 시작하지 않았다
    elif earlier_day and assigned and st["outcome"] in FINAL - {"DONE"} and (st["remaining_total"] or r["status"] == "IN_PROGRESS"):
        con.execute("UPDATE request SET completed_at=?, updated_at=? WHERE id=?", (_sane_ts(st["outcome_ts"]) or now(), now(), rid))
    elif st["outcome"] in FINAL and not stale_outcome:
        new = st["outcome"]
    elif st["has_field_records"]:
        new = "IN_PROGRESS"
    if new_location and st["field_loc"] and st["field_loc"]["lat"] is not None:
        con.execute("UPDATE request SET lat=?, lon=?, geo_source=? WHERE id=?",
                    (st["field_loc"]["lat"], st["field_loc"]["lon"], "ADDR" if st["field_loc"].get("source") == "ADDR" else "FIELD", rid))
    if new != r["status"]:
        # 완료일 = 휴대폰에서 최종 결과(ATTEMPT)를 남긴 시각. 형식이 틀리거나 미래(+10분 넘음)면 지금
        done_at = _sane_ts(st.get("outcome_ts")) if new in FINAL else None
        con.execute("UPDATE request SET status=?, updated_at=?, completed_at=CASE WHEN ? IN ('DONE','PARTIAL','NOT_COLLECTED','ON_HOLD') THEN ? ELSE completed_at END WHERE id=?",
                    (new, now(), new, done_at or now(), rid))
        audit(con, "request", rid, "STATUS", {"from": r["status"], "to": new})
    if new in FINAL:
        con.execute("DELETE FROM active_assignment WHERE request_id=?", (rid,))


KNOWN_KINDS = {"CONTACT", "FIELD_ITEM_ADD", "ITEM_RESULT", "ATTEMPT", "LOCATION_FIX", "FIELD_MEMO", "PHOTO_META", "REVISIT_APPT", "DIAL_INTENT", "UNLOAD",
               "ARRIVE", "STICKER_CHECK", "FEE_NOTICE", "SMS_INTENT", "NAV_INTENT", "FIELD_INTAKE", "CORRECTION", "CANCEL_REQUEST"}
# v0.12 휴대폰(PC 연결 방식)의 요청 기록: 원본(PC)을 바로 바꾸지 않고 사무실 확인을 거친다
REVIEW_KINDS = {"CORRECTION": "현장 정정 요청 — 사무실 확인 필요", "CANCEL_REQUEST": "현장 취소 요청 — 사무실 확인 필요"}
CORRECTABLE = ("name", "phone", "address", "spot_note", "planned_date")
# 취소된 접수라도 충돌함으로 보내지 않는 기록(연락·사진·도착·문자/길안내 앱 열기 — 결과를 바꾸지 않음)
CANCELLED_OK_KINDS = ("CONTACT", "DIAL_INTENT", "PHOTO_META", "ARRIVE", "SMS_INTENT", "NAV_INTENT")


# 예정일의 건수·상태·금액을 바꾸는 기록. 사진·연락·도착·위치만 온 파일은 마감한 날의 숫자를 바꾸지 않는다
LEDGER_KINDS = ("FIELD_INTAKE", "FIELD_ITEM_ADD", "ITEM_RESULT", "ATTEMPT", "REVISIT_APPT")


def _collected_days(con, rids) -> dict:
    """접수별 {실제 수거일: {(품목 줄, 실물 확인 대기 여부): 수거 개수}}."""
    out = {rid: {} for rid in rids if rid}
    for rid, trace in collection.read_traces(con, [{"id": rid} for rid in out]).items():
        for s in trace["segments"]:
            day, key = out[rid].setdefault(s["date"], {}), (s["line_id"], bool(s.get("unchecked")))
            day[key] = day.get(key, 0) + s["qty"]
    return out


def _mark_closed(con, before: dict, planned: dict, noted: set, **detail):
    """결과 반영으로 마감한 날의 대장이 바뀌었으면 그날 '마감 후 수정'에 접수·날짜마다 한 번 남긴다(다시 마감할 때까지 공유 마감도 STALE).
    before: 반영 전 실제 수거일별 수거량(반영한 접수 모두), planned: 예정일의 숫자를 바꾼 접수 → 반영 전 예정일."""
    after = _collected_days(con, before)
    for rid, old in before.items():
        days = sorted(d for d in old.keys() | after[rid].keys() if d and old.get(d) != after[rid].get(d))
        if rid in planned:
            days += [planned[rid], one(con, "SELECT planned_date FROM request WHERE id=?", (rid,))["planned_date"]]
        for day in dict.fromkeys(days):
            if day and (rid, day) not in noted and close_info(con, day):
                noted.add((rid, day))
                audit(con, "request", rid, "RESULT_LATE", {**detail, "after_close": day})


def _duplicate_result(prev):
    summary = json.loads(prev["summary_json"] or "{}")
    if summary.get("failed"):
        raise UserError("이전에 저장하지 못한 기록이 있어 반영 확인 코드를 발급할 수 없습니다. 휴대폰에 남아 있는 기록으로 새 결과 파일을 만들어 주세요.")
    return {"duplicate_file": True, **summary, "release_code": prev["release_code"], "import_id": prev["id"]}


def prepare_result(con, data: bytes) -> dict:
    """결과 파일 검증·복호(시간이 걸리는 서명 확인)만. 서버는 이 단계를 DB 잠금 밖(조회 전용 연결)에서 한다."""
    sha = hashlib.sha256(data).hexdigest()
    prev = one(con, "SELECT id, summary_json, release_code FROM result_import WHERE package_sha256=?", (sha,))
    if prev:
        return {"sha": sha, "duplicate": _duplicate_result(prev)}
    dev_id, head, payload, release = _open_from_device(con, data, P.TYPE_RESULT)
    if payload.get("schema") != "dg.result/1":
        raise UserError("결과 파일 형식이 아닙니다.")
    return {"sha": sha, "dev_id": dev_id, "payload": payload, "release": release}


def import_result(con, data: bytes, channel: str = "MAIL", prepared: dict | None = None) -> dict:
    prep = prepared or prepare_result(con, data)
    if prep.get("duplicate"):
        return prep["duplicate"]
    sha, dev_id, payload, release = prep["sha"], prep["dev_id"], prep["payload"], prep["release"]
    if one(con, "SELECT 1 AS x FROM result_import WHERE package_sha256=?", (sha,)):  # 잠금 밖에서 검증하는 사이 같은 파일이 먼저 들어옴
        prev = one(con, "SELECT id, summary_json, release_code FROM result_import WHERE package_sha256=?", (sha,))
        return _duplicate_result(prev)
    crew = one(con, "SELECT id FROM crew WHERE device_id=?", (dev_id,))
    imp = str(uuid.uuid4())
    counts = {"applied": 0, "skipped_duplicate": 0, "conflict": 0, "photos_expected": 0}
    touched, attempted, located = set(), set(), set()  # 이번 파일에서 결과(ATTEMPT)·위치(LOCATION_FIX)가 실제 반영된 접수
    late = {}  # 이미 끝난 접수의 판정(접수마다 한 번): 같은 방문의 기록이 반영과 충돌로 갈리지 않게
    planned, closed = {}, set()  # 예정일의 숫자를 바꾼 접수 → 반영 전 예정일, '마감 후 수정'에 남긴 (접수, 마감한 날)
    earlier = {}  # 접수별: 이번 파일의 마지막 수거 결과(ATTEMPT)가 지금 배정보다 앞선 날의 것인지
    with tx(con):
        _require_active_device(con, dev_id)
        before = _collected_days(con, {str(ev.get("request_id") or "") for ev in payload.get("events", []) if isinstance(ev, dict)})
        con.execute("INSERT INTO result_import (id, channel, device_id, package_sha256, imported_at, summary_json, release_code) VALUES (?,?,?,?,?,NULL,?)",
                    (imp, channel, dev_id, sha, now(), release))
        # 휴대폰 기록 세대(v0.13, 백업 복원마다 새 세대): 결과 파일 머리 "gens" = [[세대, 그 세대 첫 번호], …] (없으면 받은 가장 작은 번호)
        for g_, start_ in P.norm_gens(payload.get("gens")):
            _note_gen(con, dev_id, g_, start_)

        def seen(ev):
            # PC가 이 기기·세대의 이 번호를 받았다는 표시(release_info 계산용). 이미 받은 기록(event_id 같음)도 넣는다
            # — 휴대폰이 복원하며 번호를 옮긴 기록도 PC에 있으면 '받음'이다.
            sq = ev.get("seq")
            if isinstance(sq, bool) or not isinstance(sq, int) or sq < 1:
                return
            g_ = P.norm_gen(ev.get("gen"))
            con.execute("INSERT OR IGNORE INTO result_seq (device_id, gen, seq) VALUES (?,?,?)", (dev_id, g_ or "", sq))
            if g_:
                _note_gen(con, dev_id, g_, sq)

        def insert_event(ev, request_id, assign_ver, base_req_ver, kind, body, status, reason):
            # 휴대폰을 백업에서 되살리면 순번이 다시 쓰일 수 있다: event_id가 새것이면 받고 '순번 재사용' 경고만 남긴다(충돌 아님)
            warn = None
            old = one(con, "SELECT event_id FROM result_event WHERE device_id=? AND device_seq=? AND event_id!=? LIMIT 1", (dev_id, ev["seq"], ev["event_id"]))
            if old:
                warn = f"순번 {ev['seq']} 재사용(휴대폰 복원 추정) — 앞 기록 {old['event_id'][:8]}"
                counts["seq_reused"] = counts.get("seq_reused", 0) + 1
            con.execute("""INSERT INTO result_event (event_id, import_id, device_id, device_seq, request_id, assign_ver, base_req_ver, kind,
                body_json, apply_status, conflict_reason, device_ts, warning, gen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ev["event_id"], imp, dev_id, ev["seq"], request_id, assign_ver, base_req_ver, kind, json.dumps(body, ensure_ascii=False),
                         status, reason, ev.get("device_ts"), warn, P.norm_gen(ev.get("gen"))))

        def one_event(ev):
            if not isinstance(ev.get("seq"), int):
                ev["seq"] = int(ev.get("seq") or 0)
            seen(ev)
            if one(con, "SELECT 1 AS x FROM result_event WHERE event_id=?", (ev["event_id"],)):
                counts["skipped_duplicate"] += 1
                return
            if ev["kind"] == "UNLOAD":  # 휴대폰에서 기록한 하차 (접수와 무관, 팀 단위)
                b = ev.get("body") if isinstance(ev.get("body"), dict) else {}
                b["work_date"] = b.get("work_date") or payload.get("work_date") or today_kst()
                measured = _num(b.get("volume_m3")) or _num(b.get("weight_kg"))
                status, why, count = (("REJECTED", "부피·중량이 없는 하차 기록", "ignored") if not measured
                                      else ("APPLIED", None, "unloads") if crew else ("CONFLICT", "팀에 연결되지 않은 휴대폰의 하차 기록", "conflict"))
                insert_event(ev, "", ev.get("assign_ver") or 0, None, "UNLOAD", b, status, why)
                counts[count] = counts.get(count, 0) + 1
                if status == "APPLIED":
                    _add_phone_unload(con, ev["event_id"], crew["id"], b, closed)
                return
            ev.setdefault("request_id", "")
            if not isinstance(ev.get("body"), dict):
                ev["body"] = {}
            req = one(con, "SELECT status, req_ver, origin_device, pii_purged_at, planned_date FROM request WHERE id=?", (ev["request_id"],))
            if (req and req["pii_purged_at"]) or (not req and _store.restored_purge(con, ev["request_id"])):
                # 이미 파기한 접수는 늦은 기록으로 되살리지 않는다. 순번·이벤트 ID는 받아 두어 재전송과 수신 확인을 유지한다.
                insert_event(ev, ev["request_id"], ev.get("assign_ver") or 0, ev.get("base_req_ver"), ev["kind"],
                             {"pii_purged": True}, "REJECTED", "개인정보가 파기된 접수의 기록")
                counts["purged"] = counts.get("purged", 0) + 1
                return
            if ev["kind"] == "FIELD_INTAKE" and ev["request_id"]:  # 휴대폰 현장 접수 → PC 원본에 접수를 만든다(사무실 확인 표시)
                reason, note = None, None
                if one(con, "SELECT 1 AS x FROM request WHERE id=?", (ev["request_id"],)):
                    note = "이미 PC에 있는 접수(다시 만들지 않음)"
                else:
                    try:
                        with tx(con):
                            _field_request(con, ev["request_id"], ev["body"], dev_id, ev.get("device_ts"))
                        counts["field_intakes"] = counts.get("field_intakes", 0) + 1
                        touched.add(ev["request_id"])
                        planned.setdefault(ev["request_id"], None)
                    except UserError as e:
                        reason = f"현장 접수 확인 필요: {e}"
                        counts["review"] = counts.get("review", 0) + 1
                insert_event(ev, ev["request_id"], 0, None, "FIELD_INTAKE", ev["body"] if reason else _strip_request_pii("FIELD_INTAKE", ev["body"]),
                             "CONFLICT" if reason else "APPLIED", reason or note)
                return
            if not ev["request_id"] and ev.get("kind") not in KNOWN_KINDS:
                # 앞으로 생길 팀 단위 기록(알 수 없는 종류): 접수와 무관하게 보관만 하고 병합을 막지 않는다
                insert_event(ev, "", ev.get("assign_ver") or 0, None, str(ev.get("kind") or "?")[:40], ev["body"], "APPLIED", None)
                counts["stored_other"] = counts.get("stored_other", 0) + 1
                return
            reason, info = None, None
            # 이 휴대폰이 현장에서 접수한 건: PC 목록에 들어오기 전(갱신본 0)에 남긴 결과는 배정 기록 없이도 받는다
            own = bool(req) and req.get("origin_device") == dev_id
            if not req:
                reason = "PC에 없는 접수"
            elif req["status"] == "CANCELLED" and ev["kind"] not in CANCELLED_OK_KINDS:
                reason = "취소된 접수의 결과"
            elif ev["kind"] in REVIEW_KINDS:
                reason = REVIEW_KINDS[ev["kind"]]
            elif ev["kind"] in ("ITEM_RESULT", "FIELD_ITEM_ADD", "ATTEMPT", "LOCATION_FIX", "REVISIT_APPT"):
                # 위치 보정·재방문 약속(예정일 변경)도 수거 결과와 같은 팀·갱신본 검사를 거친다
                act = one(con, """SELECT b.assign_ver, b.crew_id FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id
                    WHERE a.request_id=?""", (ev["request_id"],))
                done_before = req and req["status"] in FINAL
                if not crew and not own:
                    reason = "팀에 연결되지 않은 휴대폰의 결과"
                elif act and crew and act["crew_id"] != crew["id"]:
                    reason = "다른 팀에 다시 배정된 접수"
                elif act and ev.get("assign_ver") is not None and ev["assign_ver"] < act["assign_ver"] and not (own and not ev["assign_ver"]):
                    # v0.13: 지금 배정도 같은 팀이면 옛 갱신본의 결과도 반영한다(다른 팀으로 옮겼거나 뺀 경우만 충돌)
                    info = f"이전 갱신본({ev['assign_ver']} < 현재 {act['assign_ver']})의 결과 — 같은 팀 배정 유지로 반영"
                elif not act and not done_before and not own and not one(con, """SELECT 1 AS x FROM assignment_stop s JOIN assignment_batch b ON b.id=s.batch_id
                        WHERE s.request_id=? AND b.crew_id=?""", (ev["request_id"], crew["id"] if crew else "")):
                    reason = "이 팀에 배정된 적 없는 접수"
                elif not act and not done_before and not own and crew and ev.get("assign_ver"):
                    # 그 목록(갱신본) 뒤에 같은 날 새 갱신본이 나왔는데 이 접수가 빠졌으면, 옛 목록의 결과는 사무실이 확인
                    b0 = one(con, """SELECT b.work_date FROM assignment_stop s JOIN assignment_batch b ON b.id=s.batch_id
                        WHERE s.request_id=? AND b.crew_id=? AND b.assign_ver=? ORDER BY b.created_at DESC LIMIT 1""", (ev["request_id"], crew["id"], ev["assign_ver"]))
                    newer = b0 and one(con, "SELECT MAX(assign_ver) AS v FROM assignment_batch WHERE crew_id=? AND work_date=?", (crew["id"], b0["work_date"]))
                    if newer and (newer["v"] or 0) > ev["assign_ver"]:
                        reason = f"새 목록(갱신본 {newer['v']})에서 빠진 접수의 옛 목록 결과"
                if not reason and not act and done_before:
                    rid = ev["request_id"]
                    if rid not in late:
                        late[rid] = _late_result(con, rid, req["status"], payload["events"], dev_id, crew["id"] if crew else None)
                    reason = late[rid]
            if not reason and ev['kind'] in ('ITEM_RESULT', 'FIELD_ITEM_ADD', 'ATTEMPT', 'LOCATION_FIX', 'REVISIT_APPT'):
                reason = _pc_collection_conflict(con, ev, ev['body'])
            if not reason and ev["kind"] == "ITEM_RESULT":
                reason = _missing_line(con, ev["request_id"], ev["body"].get("line_id")) or _count_conflict(con, ev, dev_id, payload["events"])
            if not reason and ev["kind"] == "ATTEMPT":
                reason = _visit_conflict(con, ev, dev_id)
            if ev["kind"] in ("FIELD_ITEM_ADD", "ITEM_RESULT"):  # 충돌함에 들어가는 것도 정리해서 저장(반영할 때 다시 정리)
                _sanitize_item_event(con, ev["kind"], ev["body"])
            status = "CONFLICT" if reason else "APPLIED"
            note = reason or info or (f"접수 수정(버전 {ev.get('base_req_ver')}→{req['req_ver']}) 뒤에 기록된 결과" if req and ev.get("base_req_ver") and ev["base_req_ver"] != req["req_ver"] else None)
            if reason and ev["kind"] in REVIEW_KINDS:
                counts["review"] = counts.get("review", 0) + 1  # 정정·취소 요청: 충돌이 아니라 사무실 확인 대상
            else:
                counts["conflict" if reason else "applied"] += 1
            insert_event(ev, ev["request_id"], ev.get("assign_ver") or 0, ev.get("base_req_ver"), ev["kind"], ev.get("body", {}), status, note)
            if ev["kind"] == "PHOTO_META" and not reason:
                _photo_meta(con, ev["request_id"], ev.get("body", {}), dev_id)
                counts["photos_expected"] += 1
            if not reason:
                touched.add(ev["request_id"])
                if ev["kind"] in LEDGER_KINDS and (ev["kind"] != "REVISIT_APPT" or ev["body"].get("date") != req["planned_date"]):
                    planned.setdefault(ev["request_id"], req["planned_date"])
                if ev["kind"] == "ATTEMPT":
                    attempted.add(ev["request_id"])
                    earlier[ev["request_id"]] = _from_earlier_day(con, ev, dev_id, payload.get("work_date"))
                if ev["kind"] == "LOCATION_FIX":
                    located.add(ev["request_id"])
                if ev["kind"] == "REVISIT_APPT":
                    _apply_revisit(con, ev["request_id"], ev.get("body", {}))
        for ev in payload.get("events", []):
            # 기록 하나가 DB 제약에 걸려도 같은 파일의 다른 결과까지 버리지 않는다: 기록마다 저장점, 실패한 기록은 충돌함으로
            if not isinstance(ev, dict):
                continue
            con.execute("SAVEPOINT ev1")
            try:
                one_event(ev)
                con.execute("RELEASE ev1")
            except Exception as ex:  # noqa: BLE001
                con.execute("ROLLBACK TO ev1"); con.execute("RELEASE ev1")
                counts["conflict"] += 1
                try:
                    seen(ev)
                    rid = str(ev.get("request_id") or "")
                    purged = one(con, "SELECT 1 AS x FROM request WHERE id=? AND pii_purged_at IS NOT NULL", (rid,)) or _store.restored_purge(con, rid)
                    con.execute("""INSERT INTO result_event (event_id, import_id, device_id, device_seq, request_id, assign_ver, base_req_ver, kind,
                        body_json, apply_status, conflict_reason, device_ts, gen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (str(ev.get("event_id") or uuid.uuid4()), imp, dev_id,
                                 ev["seq"] if isinstance(ev.get("seq"), int) and not isinstance(ev.get("seq"), bool) else -int.from_bytes(os.urandom(4), "big") - 1,
                                 rid,
                                 _int_clamp(ev.get("assign_ver"), 0, 10 ** 9), ev.get("base_req_ver") if isinstance(ev.get("base_req_ver"), int) else None,
                                 str(ev.get("kind") or "?")[:40],
                                 json.dumps({"pii_purged": True} if purged else ev.get("body") if isinstance(ev.get("body"), dict) else {}, ensure_ascii=False),
                                 "REJECTED" if purged else "CONFLICT",
                                 f"기록을 반영하지 못함(순번 {ev.get('seq')}): {type(ex).__name__}", ev.get("device_ts"), P.norm_gen(ev.get("gen"))))
                except Exception as conflict_error:  # noqa: BLE001
                    # 기록이 충돌함에도 없으면 수신 순번과 회수 코드가 전송된 것으로 남아서는 안 된다.
                    raise UserError("수거 결과를 저장하지 못해 반영 확인 코드를 발급하지 않았습니다. 같은 파일로 다시 시도하세요.") from conflict_error
        for rid in touched:
            _refresh_status(con, rid, new_attempt=rid in attempted, new_location=rid in located, earlier_day=earlier.get(rid, False))
        assigned = label_auto.sync(con, touched)
        counts.update(labels_assigned=assigned["new_assigned"], labels_pending=assigned["pending"], labels_voided=assigned["voided"])
        con.execute("UPDATE result_import SET summary_json=? WHERE id=?", (json.dumps(counts), imp))
        # 파일 날짜는 회수 출처를 대조할 때만 쓴다. 접수별 갱신본·전송 이력을 대신하지 않는다.
        work_date = payload.get("work_date")
        audit(con, "import", imp, "RESULT", {**counts, **({"work_date": work_date} if _date_ok(work_date) else {})})
        _mark_closed(con, {rid: before.get(rid, {}) for rid in touched}, planned, closed, source="휴대폰 결과")
    return {**counts, "release_code": release, "import_id": imp, **({"closed_dates": sorted({day for _, day in closed})} if closed else {})}


def _note_gen(con, dev_id: str, gen: str, start: int):
    """기기·세대의 첫 번호(작은 쪽을 남김)와 마지막으로 받은 시각."""
    t = now()
    con.execute("""INSERT INTO device_gen (device_id, gen, start_seq, first_seen_at, last_seen_at) VALUES (?,?,?,?,?)
        ON CONFLICT(device_id, gen) DO UPDATE SET start_seq=MIN(device_gen.start_seq, excluded.start_seq), last_seen_at=excluded.last_seen_at""",
                (dev_id, gen, start, t, t))


def _photo_meta(con, rid: str, b: dict, dev_id: str):
    con.execute("INSERT OR IGNORE INTO photo (photo_id, request_id, phase, sha256, bytes, device_id, line_id, taken_at, lat, lon, acc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (b.get("photo_id"), rid, b.get("phase"), b.get("sha256"), b.get("bytes"), dev_id, b.get("line_id"),
                 (b.get("taken_at") or b.get("file_ts") or None), _num(b.get("lat")), _num(b.get("lon")), _num(b.get("acc"))))


def _missing_line(con, rid: str, line_id) -> str | None:
    """수거 결과(ITEM_RESULT)가 가리키는 품목 줄이 지금 접수에 없으면 충돌 이유, 있으면 None.
    있는 줄 = 지워지지 않은 접수 품목 또는 이미 반영된 현장 추가 품목. 없는 줄의 결과를 '반영'으로 두면 계산에서는 조용히 빠져
    사무실이 모르고 지나가므로(예: 목록을 보낸 뒤 접수를 고쳐 품목을 뺌) 충돌함에서 확인하게 한다."""
    if line_id and (one(con, "SELECT 1 AS x FROM request_item WHERE line_id=? AND request_id=? AND removed=0", (line_id, rid))
                    or one(con, """SELECT 1 AS x FROM result_event WHERE request_id=? AND kind='FIELD_ITEM_ADD' AND apply_status='APPLIED'
                        AND json_extract(body_json, '$.line_id')=?""", (rid, line_id))):
        return None
    if line_id and one(con, "SELECT 1 AS x FROM request_item WHERE line_id=? AND request_id=? AND removed=1", (line_id, rid)):
        return "접수 수정으로 빠진 품목의 수거 결과"
    return "접수에 없는 품목 줄의 수거 결과"


RESULT_KINDS = ("ITEM_RESULT", "FIELD_ITEM_ADD", "ATTEMPT", "LOCATION_FIX", "REVISIT_APPT")  # 팀·갱신본을 대조하는 기록


def _result_crew(con, e) -> dict | None:
    """반영된 결과를 낸 팀: 가져온 때 그 휴대폰이 연결돼 있던 팀 → 그 갱신본을 그 휴대폰으로 보낸 팀 → 마지막으로 배정한 팀."""
    crew = crew_at_import(con, e["device_id"], e["import_id"])
    if crew:
        return crew
    sent = rows(con, """SELECT DISTINCT c.id, c.name FROM transfer_bundle t JOIN assignment_batch b ON b.id=t.batch_id
        JOIN assignment_stop s ON s.batch_id=b.id JOIN crew c ON c.id=b.crew_id
        WHERE t.device_id=? AND t.assign_ver=? AND s.request_id=?""", (e["device_id"], e["assign_ver"], e["request_id"]))
    if sent:
        return sent[0] if len(sent) == 1 else None
    return one(con, """SELECT c.id, c.name FROM assignment_stop s JOIN assignment_batch b ON b.id=s.batch_id JOIN crew c ON c.id=b.crew_id
        WHERE s.request_id=? ORDER BY b.created_at DESC, b.rowid DESC LIMIT 1""", (e["request_id"],))


def _newer_dispatch(con, rid: str, last: dict, owner: dict | None, events: list, dev_id: str, crew_id: str | None) -> bool:
    """이 기록이 반영된 마지막 결과(last)보다 나중에 다른 팀에 배차한 방문의 것인지: 그 결과를 반영한 뒤에 확정했거나 수거일이 더 뒤인 목록을 이 휴대폰으로 보냈다.
    갱신본 번호는 날마다 1부터라 같은 번호의 목록이 여럿이면 모두 그래야 한다. 하나라도 확인되지 않으면 False."""
    applied_at = last["resolved_at"] or last["imported_at"]
    seen = one(con, """SELECT MAX(b.work_date) AS d FROM assignment_stop s JOIN assignment_batch b ON b.id=s.batch_id
        WHERE s.request_id=? AND b.crew_id=? AND b.assign_ver=?""", (rid, owner["id"] if owner else "", last["assign_ver"]))["d"]
    for ver in {e["assign_ver"] for e in events}:
        sent = rows(con, """SELECT DISTINCT b.work_date, b.created_at FROM transfer_bundle t JOIN assignment_batch b ON b.id=t.batch_id
            JOIN assignment_stop s ON s.batch_id=b.id WHERE t.device_id=? AND b.crew_id=? AND b.assign_ver=? AND s.request_id=?""", (dev_id, crew_id, ver, rid))
        if not sent or not all(b["created_at"] > applied_at or (seen and b["work_date"] > seen) for b in sent):
            return False
    return True


def _late_result(con, rid: str, status: str, events: list, dev_id: str, crew_id: str | None) -> str | None:
    """최종 결과가 이미 반영돼 배정이 풀린 접수에 온 이 파일의 기록으로 그 결과를 바꾸면 안 되는 이유(없으면 None).
    같은 휴대폰·세대의 기록은 순번으로 앞뒤가 가려지므로 그대로 받는다. 다른 휴대폰의 기록은 같은 팀이 더 나중에 적은 것만 받는다.
    다른 팀의 것은 남은 물건이 있고 그 결과보다 뒤에 배차한 방문일 때만 받는다(결과를 가져오기 전에 그날을 마감해 배정이 풀린 경우 등).
    기기 시각은 틀릴 수 있어 막는 데만 쓴다. PC 직접 수거·미등록폰 결과 뒤에 온 기록은 _pc_collection_conflict 가 가린다."""
    applied = rows(con, """SELECT e.*, i.imported_at FROM result_event e JOIN result_import i ON i.id=e.import_id
        WHERE e.request_id=? AND e.apply_status='APPLIED' ORDER BY i.imported_at, i.rowid, e.device_seq, e.rowid""", (rid,))
    last = next((e for e in reversed(list(event_order(applied))) if e["kind"] == "ATTEMPT"), None)
    if not last or last["device_id"] == "PC-COLLECTION":
        return None
    incoming = [{"device_id": dev_id, "device_seq": e["seq"], "gen": P.norm_gen(e.get("gen")), "kind": e["kind"], "device_ts": e.get("device_ts"),
                 "assign_ver": e.get("assign_ver"), "body_json": json.dumps(e.get("body"))} for e in events
                if isinstance(e, dict) and e.get("request_id") == rid and e.get("kind") in RESULT_KINDS and isinstance(e.get("seq"), int)
                and not one(con, "SELECT 1 AS x FROM result_event WHERE event_id=?", (e.get("event_id"),))]
    others = [e for e in incoming if (dev_id, e["gen"]) != (last["device_id"], last["gen"])]
    if others and last["device_id"] != dev_id:
        owner = _result_crew(con, last)
        if (not owner or owner["id"] != crew_id) and (status == "DONE" or not _newer_dispatch(con, rid, last, owner, others, dev_id, crew_id)):
            return f"다른 팀({owner['name']})의 최종 결과가 이미 반영된 접수" if owner else "다른 휴대폰의 최종 결과가 이미 반영된 접수"
    done_at = event_time(last) or "9999"
    if any((_sane_ts(e["device_ts"]) or "") <= done_at for e in others):
        return "다른 휴대폰(또는 복원 전)의 기록 — 이미 반영된 최종 결과보다 나중에 적은 것인지 휴대폰 시각으로 확인되지 않음"
    if status == "DONE":  # 수량까지 고친 정정이면 남은 수량이 생기거나 수거량이 0이 된다
        items = rows(con, "SELECT * FROM request_item WHERE request_id=? AND removed=0", (rid,))
        after = derive(con, {"id": rid}, {"items": {rid: items}, "events": {rid: applied + incoming}, "links": {}})
        if after["outcome"] in ("NOT_COLLECTED", "ON_HOLD") and not after["remaining_total"] and any(x["qty_collected"] for x in after["lines"]):
            return "이미 모두 수거한 접수 — 남은 품목이 없는데 보류·미수거로 적은 기록"
    return None


def _from_earlier_day(con, ev: dict, dev_id: str, file_date) -> bool:
    """이 수거 결과가 지금 활성 배정보다 앞선 날의 방문인지. 갱신본 번호는 날마다 1부터라 이 휴대폰으로 보낸 목록에서 찾고,
    두 날에 같은 번호를 보냈으면 파일 날짜와 기기 시각으로 가린다. 어제 목록으로 오늘 방문했거나 확실하지 않으면 False(지금 배정의 결과로 본다)."""
    sent = rows(con, """SELECT b.work_date, cur.work_date AS today, MIN(t.displayed_at) AS at FROM active_assignment a
        JOIN assignment_batch cur ON cur.id=a.batch_id JOIN assignment_stop s ON s.request_id=a.request_id
        JOIN assignment_batch b ON b.id=s.batch_id AND b.assign_ver=? JOIN transfer_bundle t ON t.batch_id=b.id AND t.device_id=?
        WHERE a.request_id=? GROUP BY b.work_date""", (ev.get("assign_ver"), dev_id, ev["request_id"]))
    at = _sane_ts(ev.get("device_ts"))
    if not any(d["work_date"] < d["today"] for d in sent) or (at and _kst_date(at) >= sent[0]["today"]):
        return False
    listed = [d["at"] or "" for d in sent if d["work_date"] >= d["today"]]
    return not listed or (_date_ok(file_date) and file_date < sent[0]["today"]) or bool(at and at < min(listed))


def _count_start(body: dict) -> tuple[int, int, str] | None:
    """휴대폰이 이 수량을 어디서부터 셌는지(0.14.82~, web/fees.js countedFrom): (목록에 실려 온 앞 수거분, 그 방문이 시작된 순번, 이어 센 앞 기록 번호). 옛 앱이면 None."""
    c = body.get("counted_from")
    if not isinstance(c, dict) or type(c.get("qty")) is not int or type(c.get("seq")) is not int:
        return None
    return c["qty"], c["seq"], str(c.get("id") or "")


def _counts_in(e: dict, other: dict, known: list[dict] = ()) -> bool:
    """수량 기록 e 의 누계에 other 가 들어 있는지: 같은 휴대폰이 같은 방문에서 이어 센 기록. 백업을 복원한 새 휴대폰은 이어 센 앞 기록 번호를 known 에서 따라간다."""
    for _ in range(len(known) + 1):
        start, same = _count_start(e["body"]), (other["device_id"], other["gen"] or "") == (e["device_id"], e["gen"] or "")
        if not start:
            return same  # 옛 앱은 방문을 가를 근거가 없어 전처럼 이어 센 것으로 본다
        if (same and other["device_seq"] > start[1]) or (start[2] and str(other["event_id"]).startswith(start[2])):
            return True
        e = next((x for x in known if start[2] and str(x["event_id"]).startswith(start[2])), None)
        if not e:
            return False
    return False


def _count_clash(con, e: dict, *, waiting: bool = False, known: list[dict] = ()) -> dict | None:
    """휴대폰의 수거 수량은 목록에 실려 온 앞 수거분에서 이어 센 누계다. 이 기록 e 를 반영하면 서로 모르고 센 수거분이 장부에서 빠지는 경우를 찾는다.
    돌려주는 값: kind(종류), n(빠지는 수거분), now(지금 장부 수량), by(서로 모르는 상대 기록), full(장부가 접수 수량을 다 채웠을 때, 이 기록이 그보다 LESS 줄이는지 MORE 늘리는지).
    EARLIER: 지금 장부의 수거분을 모르고 센 누계라 그것을 지운다. LATER: 나중 기록이 e 를 모르고 세어, 반영해도 더해지지 않는다.
    WAITING: 충돌함에서 기다리는 수거분을 모르고 셌다(waiting=True 일 때만 본다). known: 아직 저장하지 않은 같은 파일의 수량 기록.
    접수 수량을 모두 실었다는 누계는 잃을 것이 없어 받는다."""
    rid, line = e["request_id"], e["body"].get("line_id")
    found = rows(con, """SELECT e.event_id, e.device_id, e.gen, e.device_seq, e.apply_status, e.body_json, i.rowid AS imp FROM result_event e
        JOIN result_import i ON i.id=e.import_id WHERE e.request_id=? AND e.kind='ITEM_RESULT' AND e.apply_status IN ('APPLIED','CONFLICT')
        AND json_extract(e.body_json,'$.line_id')=? ORDER BY i.imported_at, i.rowid, e.device_seq, e.rowid""", (rid, line))
    for x in found:
        x["body"] = json.loads(x["body_json"])
    known = [*found, *known]
    qty = lambda x: min(_int_clamp(x["body"].get("qty_collected")), _int_clamp(x["body"].get("qty_confirmed")))
    added = lambda x: qty(x) - (_count_start(x["body"]) or (0,))[0]
    item = one(con, "SELECT qty FROM request_item WHERE line_id=? AND request_id=?", (line, rid))
    whole = item["qty"] if item else _int_clamp(e["body"].get("qty_confirmed"))
    ledger = [x for x in found if x["apply_status"] == "APPLIED" or x["event_id"] == e["event_id"]]
    if all(x["event_id"] != e["event_id"] for x in ledger):
        ledger.append(e)  # 지금 가져오는 파일의 기록
    ledger = list(event_order(ledger))
    at, last, start = next(n for n, x in enumerate(ledger) if x["event_id"] == e["event_id"]), ledger[-1], _count_start(e["body"])
    if last["event_id"] != e["event_id"]:
        after, typed = _count_start(last["body"]), last["device_id"] == "PC-COLLECTION"
        unseen = typed or (after[0] < qty(e) if after else last["device_id"] != e["device_id"])
        if unseen and added(e) > 0 and qty(last) < whole and not _counts_in(last, e, known):
            return {"kind": "LATER", "n": added(e), "now": qty(last), "by": last, "full": None}
        return None
    if qty(e) == whole:
        return None
    base = next((x for x in reversed(ledger[:at]) if not _counts_in(e, x, known)), None)
    if base:
        # 옛 앱은 앞 수거분보다 적은 누계만 확실하다. PC 입력은 목록이 실어 온 입력 번호로 안다
        seen = start[0] if start else 0 if base["device_id"] == "PC-COLLECTION" and not e["body"].get("pc_collection_ver") else qty(e)
        if qty(base) > seen:
            now = qty(ledger[at - 1])  # 앞 팀 수거분 뒤에 이 휴대폰이 이미 더 센 기록이 있으면 장부는 그 수량이다
            return {"kind": "EARLIER", "n": qty(base), "now": now, "by": base, "full": None if now < whole else "MORE" if qty(e) > now else "LESS"}
    if waiting:
        entered = one(con, "SELECT MAX(i.rowid) AS n FROM result_event e JOIN result_import i ON i.id=e.import_id WHERE e.request_id=? AND e.device_id='PC-COLLECTION'", (rid,))["n"] or 0
        waits = {(x["device_id"], x["gen"], (_count_start(x["body"]) or (None, None))[:2]): x for x in found
                 if x["apply_status"] == "CONFLICT" and x["event_id"] != e["event_id"] and x["imp"] > entered and not _counts_in(e, x, known)}
        if (n := sum(max(0, added(x)) for x in waits.values())):
            return {"kind": "WAITING", "n": n, "now": 0, "by": list(waits.values())[-1], "full": None}
    return None


def _visit_count(events: list[dict], e: dict) -> dict:
    """같은 방문에서 이 품목을 여러 번 눌러 적었으면 마지막 수량으로 판정한다(1, 2, 3으로 나눠 눌러도 3개를 센 것)."""
    key = lambda x: (x["device_id"], x["gen"] or "", x["request_id"], x["body"].get("line_id"), (_count_start(x["body"]) or (None, None))[:2])
    return max((x for x in events if key(x) == key(e)), key=lambda x: x["device_seq"], default=e)


def _count_conflict(con, ev: dict, dev_id: str, events: list) -> str | None:
    """가져온 수거 수량을 그대로 반영하면 앞 수거분이 장부에서 빠지는 경우의 충돌 이유."""
    counts = [{"event_id": str(x.get("event_id")), "device_id": dev_id, "gen": P.norm_gen(x.get("gen")), "device_seq": x["seq"], "request_id": x["request_id"], "body": x["body"]}
              for x in events if isinstance(x, dict) and x.get("kind") == "ITEM_RESULT" and x.get("request_id") == ev["request_id"]
              and type(x.get("seq")) is int and isinstance(x.get("body"), dict)]
    clash = _count_clash(con, _visit_count(counts, next(x for x in counts if x["event_id"] == str(ev["event_id"]))), waiting=True, known=counts)
    if not clash:
        return None
    if clash["kind"] == "LATER":
        return f"이 휴대폰이 나중에 센 수량에 들어 있지 않은 수거분 {clash['n']}개 — PC 수거 처리에 이 수거분을 입력한 뒤 거부하세요"
    if clash["kind"] == "WAITING":
        return f"앞서 수거한 {clash['n']}개가 충돌함에서 기다림 — 휴대폰 수량에는 들어 있지 않으니 그 기록을 먼저 처리하고, PC 수거 처리에 이번 수거분을 입력한 뒤 거부하세요"
    if clash["full"] == "MORE":
        return f"이미 모두 수거한 것으로 반영됨({clash['now']}개) — 이 기록은 그보다 많으니, 더 실은 것이 맞으면 반영하세요"
    if clash["full"]:
        return f"이미 모두 수거한 것으로 반영됨 — 이 기록을 반영하면 {clash['now']}개에서 줄어드니, 지금 수량이 맞으면 거부하세요"
    return f"목록을 보낸 뒤 앞서 수거한 {clash['n']}개가 반영됨 — 휴대폰 수량에는 들어 있지 않으니 PC 수거 처리에 이번 수거분을 입력한 뒤 거부하세요"


class ReplaceNotConfirmed(StaleError):
    """반영하면 이미 수거한 수량이 이 기록의 수량으로 바뀐다. 화면이 숫자를 보이고 확인을 받아 replace=True 로 다시 보낸다."""


def _pending_counts(con, e: dict) -> list[dict]:
    """이 기록을 보낸 휴대폰의 같은 접수 수거 수량 가운데 아직 충돌함에 있는 것(수량과 방문 결과를 다른 파일로 보냈을 수 있다)."""
    return [{**x, "body": json.loads(x["body_json"])} for x in rows(con, """SELECT event_id, device_id, gen, device_seq, request_id, body_json FROM result_event
        WHERE request_id=? AND device_id=? AND kind='ITEM_RESULT' AND apply_status='CONFLICT'""", (e["request_id"], e["device_id"]))]


def _check_visit(con, e: dict):
    """방문 결과만 반영해 막아 둔 수량 없이 상태만 바뀌지 않게 한다(완료된 접수가 앞 팀의 '일부 수거'로 되돌아가는 경우 등)."""
    before = one(con, """SELECT MAX(device_seq) AS n FROM result_event WHERE request_id=? AND device_id=? AND gen IS ? AND kind='ATTEMPT' AND device_seq<?""",
                 (e["request_id"], e["device_id"], e["gen"], e["device_seq"]))["n"] or 0
    counts = [x for x in _pending_counts(con, e) if x["gen"] == e["gen"] and before < x["device_seq"] < e["device_seq"]]
    if any(_count_clash(con, _visit_count(counts, x)) for x in counts):
        raise UserError("같은 방문의 품목 수량이 아직 충돌함에 있습니다. 그 수량을 먼저 처리하세요. PC 수거 처리에 이 수거분을 입력했으면 이 기록도 거부하세요.")


def _check_count(con, e: dict, body: dict, replace: bool):
    """충돌함의 수거 수량을 반영하기 전 확인: 더해지지 않는 수량은 막고, 이미 수거한 수량을 바꾸는 것은 확인을 받는다."""
    count = _visit_count(_pending_counts(con, e), {**e, "body": body})
    clash = _count_clash(con, count)
    if not clash:
        return
    by, typed = clash["by"], clash["by"]["device_id"] == "PC-COLLECTION"
    if not typed and not one(con, """SELECT 1 AS x FROM result_event WHERE request_id=? AND device_id=? AND gen IS ? AND kind='ATTEMPT' AND device_seq>?""",
                             (e["request_id"], by["device_id"], by["gen"], by["device_seq"])):
        todo = f"다른 휴대폰이 방문 도중 보낸 수량 {clash['now'] if clash['kind'] == 'LATER' else clash['n']}개가 있습니다. 그 방문을 마친 결과를 받은 뒤 처리하세요."
    elif clash["full"] == "MORE":
        todo = "더 실은 것이 맞으면 반영하고, 아니면 이 기록을 거부하세요."
    elif clash["full"]:
        todo = "이미 모두 수거한 것으로 되어 있으니, 지금 수량이 맞으면 이 기록을 거부하세요."
    elif typed:
        todo = "PC에 아직 넣지 않은 수거분이면 PC 수거 처리에 입력한 뒤, 이미 넣었으면 그대로 이 기록을 거부하세요."
    else:
        todo = "따로 수거한 것이면 PC 수거 처리에 이 수거분을 입력한 뒤 이 기록은 거부하세요."
    if clash["kind"] == "LATER":
        raise UserError(("PC 수거 입력이" if typed else "휴대폰이 나중에 센 수량이") + f" 이미 반영돼 있어 이 수량은 반영해도 더해지지 않습니다. {todo}")
    if not replace:
        to = min(_int_clamp(count["body"].get("qty_collected")), _int_clamp(count["body"].get("qty_confirmed")))
        change = f"반영하면 이미 수거한 {clash['now']}개가 {to}개로 바뀝니다." if to != clash["now"] else f"반영해도 수거 수량은 {to}개 그대로이고 더해지지 않습니다."
        raise ReplaceNotConfirmed(f"{change} {todo}", replace={"from": clash["now"], "to": to})


def _left_after_done(con, rid: str, dev_id: str, base_req_ver) -> int:
    """휴대폰은 '완료'로 적었지만 지금 접수에 남은 수량. 휴대폰이 받은 버전(base_req_ver) 뒤에 품목을 넣거나 수량을 늘렸을 때,
    이 휴대폰의 품목 기록이 반영되지 않았을 때, 또는 그 뒤 PC 수거 입력이 수량을 바꿨을 때만 센다. 늘어난 수량을 모르고 적게 확인한 만큼도 남은 것으로 본다."""
    lines = derive(con, {"id": rid})["lines"]
    old = one(con, "SELECT snapshot_json FROM request_version WHERE request_id=? AND req_ver=?", (rid, base_req_ver))
    known = {i["line_id"]: i["qty"] for i in json.loads(old["snapshot_json"]).get("items") or []} if old else None
    grown = [l for l in lines if l["kind"] == "RECEIVED" and l["qty_received"] > known.get(l["line_id"], 0)] if old else []
    if not grown and not one(con, """SELECT 1 AS x FROM result_event WHERE request_id=? AND device_id=? AND kind IN ('ITEM_RESULT','FIELD_ITEM_ADD')
            AND apply_status<>'APPLIED' UNION ALL SELECT 1 FROM result_event WHERE request_id=? AND device_id='PC-COLLECTION' AND kind='ATTEMPT'
            AND apply_status='APPLIED' AND json_extract(body_json,'$.pc_req_ver')>?""", (rid, dev_id, rid, base_req_ver or 0)):
        return 0
    return sum(l["remaining"] for l in lines) + sum(max(0, l["qty_received"] - l["qty_confirmed"]) for l in grown)


def _visit_conflict(con, ev: dict, dev_id: str) -> str | None:
    """방문 결과(ATTEMPT)만 반영하면 싣지 않은 품목이 '완료'가 되는 경우의 충돌 이유. 품목 결과는 다른 파일로 먼저 왔을 수도 있다."""
    rid, gen, seq = ev["request_id"], P.norm_gen(ev.get("gen")), ev["seq"]
    if one(con, """SELECT 1 AS x FROM result_event i WHERE i.request_id=?1 AND i.device_id=?2 AND i.gen IS ?3 AND i.device_seq<?4
            AND i.kind IN ('ITEM_RESULT','FIELD_ITEM_ADD') AND i.apply_status<>'APPLIED'
            AND NOT EXISTS (SELECT 1 FROM result_event a WHERE a.request_id=?1 AND a.device_id=?2 AND a.gen IS ?3 AND a.kind='ATTEMPT'
                AND a.device_seq>i.device_seq AND a.device_seq<?4)""", (rid, dev_id, gen, seq)):
        return "같은 방문의 품목 결과가 반영되지 않음 — 품목 결과를 먼저 처리하세요"
    if ev["body"].get("outcome") == "DONE" and (left := _left_after_done(con, rid, dev_id, ev.get("base_req_ver"))):
        return (f"휴대폰은 완료로 적었으나 지금 접수에 남은 품목이 있음({left}개) — "
                "PC 수거 처리에 현장 확인 수량과 실제 수거분을 먼저 입력한 뒤 거부하세요")
    return None


def _add_phone_unload(con, event_id: str, crew_id: str, b: dict, closed: set, note=None):
    """휴대폰의 하차 한 건. 이미 마감한 날이면 그날 '마감 후 수정'에 남기고 closed에 (기록, 날짜)를 더한다."""
    day = b.get("work_date") or today_kst()
    added = con.execute("""INSERT OR IGNORE INTO unload_log (id, crew_id, work_date, at_time, place, volume_m3, weight_kg, note, recorded_at)
        VALUES (?,?,?,?,?,?,?,?,?)""", (event_id, crew_id, day, str(b.get("at_time") or "")[:5], str(b.get("place") or "반입지")[:60],
                                         _num(b.get("volume_m3")) or None, _num(b.get("weight_kg")) or None,
                                         note or ("휴대폰 기록 " + str(b.get("note") or "")).strip()[:200], now())).rowcount
    if added and close_info(con, day):
        closed.add((event_id, day))
        audit(con, "unload", event_id, "RESULT_LATE", {"crew": crew_id, "after_close": day})


def _unload_crew(con, e: dict, b: dict) -> dict | None:
    """충돌함에 있는 하차 기록의 팀: 그날 그 갱신본을 이 휴대폰으로 보낸 팀, 보낸 기록이 없으면 이 휴대폰이 연결된 적 있는 하나뿐인 팀. 확실하지 않으면 None."""
    found = rows(con, """SELECT DISTINCT c.id, c.name FROM transfer_bundle t JOIN assignment_batch b ON b.id=t.batch_id JOIN crew c ON c.id=b.crew_id
        WHERE t.device_id=? AND t.assign_ver=? AND t.work_date=?""", (e["device_id"], e["assign_ver"], b.get("work_date")))
    if not found:
        found = rows(con, """SELECT DISTINCT s.entity_id AS id, c.name FROM audit_log s LEFT JOIN crew c ON c.id=s.entity_id
            WHERE s.entity='crew' AND s.action='SAVE' AND json_extract(s.detail,'$.device_id')=?""", (e["device_id"],))
    return found[0] if len(found) == 1 and found[0]["name"] else None


def _field_item_key(body):
    """수수료표 품목은 규격별 ID, 표외 품목은 입력된 이름·규격·부과 단위로 대조한다."""
    def normalized(k, default=''):
        return ' '.join(str(body.get(k) or default).split()).casefold()
    if body.get('fee_rate_id'):
        return ('catalog', body['fee_rate_id'])
    name = normalized('name')
    return ('free', name, normalized('spec'), normalized('unit', 'EA')) if name else None


def _duplicate_pc_field_item(con, rid, body, base_version, latest):
    key = _field_item_key(body)
    if not key:
        return False
    # 휴대폰이 이미 알고 있던 추가 품목까지 막으면 같은 규격을 다시 발견한 실제 방문을 기록할 수 없다.
    pc_version = body.get('pc_collection_ver')
    known = pc_version if type(pc_version) is int and type(base_version) is int and 0 < pc_version <= min(base_version, latest) else 0
    added = con.execute("""SELECT body_json FROM result_event WHERE request_id=? AND device_id='PC-COLLECTION'
        AND kind='FIELD_ITEM_ADD' AND apply_status='APPLIED' AND base_req_ver>?""", (rid, known))
    return any(_field_item_key(json.loads(row[0])) == key for row in added)


def _pc_collection_conflict(con, event, body, *, review=False):
    rid, kind = event['request_id'], event['kind']
    barrier = one(con, """SELECT json_extract(body_json,'$.pc_req_ver') AS version, json_extract(body_json,'$.outcome') AS outcome
        FROM result_event WHERE request_id=? AND device_id='PC-COLLECTION' AND kind='ATTEMPT' AND apply_status='APPLIED'
        ORDER BY rowid DESC LIMIT 1""", (rid,))
    if not barrier:
        return None
    if barrier['outcome'] == 'DONE' and kind in ('FIELD_ITEM_ADD', 'ITEM_RESULT', 'ATTEMPT'):
        return 'PC에서 이미 수거 완료한 접수입니다. 저장된 품목·수량을 대조한 뒤 이 기록은 거부하세요. 완료 뒤 새로 발생한 수거 건은 별도 접수하세요.'
    version, known = event.get('base_req_ver'), body.get('pc_collection_ver')
    if type(version) is int and version >= barrier['version'] and type(known) is int and known == barrier['version']:
        return None
    warning = 'PC 현장 추가 품목과 중복될 수 있습니다. 기존 수량을 대조하고 실제 추가분은 PC 수거 처리에 입력한 뒤 중복 기록은 거부하세요.'
    if kind == 'FIELD_ITEM_ADD' and _duplicate_pc_field_item(con, rid, body, version, barrier['version']):
        return warning
    if not review:
        if kind in ('ITEM_RESULT', 'ATTEMPT'):
            return 'PC 수거 입력 전의 휴대폰 결과 — PC에 아직 넣지 않은 수거분이면 PC 수거 처리에 입력한 뒤, 이미 넣었으면 그대로 거부하세요.'
        return 'PC 수거 입력 전의 휴대폰 기록 — 내용을 확인한 뒤 반영해 주세요.'
    if kind == 'ATTEMPT':
        # 파일을 나눠 가져올 수 있으므로 같은 기기·세대에서 이 방문(이전 ATTEMPT 이후)의 미반영 추가 품목을 찾는다.
        additions = con.execute("""SELECT a.body_json, a.base_req_ver FROM result_event a
            WHERE a.request_id=? AND a.device_id=? AND a.gen IS ? AND a.kind='FIELD_ITEM_ADD'
              AND a.apply_status!='APPLIED' AND a.device_seq < ?
              AND NOT EXISTS(SELECT 1 FROM result_event prev WHERE prev.request_id=a.request_id AND prev.device_id=a.device_id
                  AND prev.gen IS a.gen AND prev.kind='ATTEMPT' AND prev.device_seq>a.device_seq AND prev.device_seq<?)""",
            (rid, event['device_id'], event['gen'], event['device_seq'], event['device_seq']))
        if any(_duplicate_pc_field_item(con, rid, json.loads(b), v, barrier['version']) for b, v in additions):
            return warning
    return None


def _sanitize_item_event(con, kind: str, b: dict):
    """휴대폰이 보낸 현장 품목·수량을 그대로 믿지 않는다: 수량은 0~9999 정수, 현장 추가 단가는 PC 수수료표로 다시 정한다."""
    if kind == "ITEM_RESULT":
        for k in ("qty_confirmed", "qty_collected"):
            if k in b:
                b[k] = _int_clamp(b[k])
        if b.get("qty_collected", 0) > b.get("qty_confirmed", 0):
            b["qty_collected"] = b.get("qty_confirmed", 0)
        return
    b["qty"] = _int_clamp(b.get("qty"))
    r = fee_rows(con).get(b.get("fee_rate_id") or "")
    if r:
        ok_ = r["status"] == "CONFIRMED"
        b.update(name=r["name"], spec=r["spec"], unit=r["unit"], unit_label=r["unit_label"], unit_price=r["price"],
                 price_status="CONFIRMED" if ok_ else "PENDING", fee_version_id=fee_state(con)["version_id"])
    else:  # 표에 없는 품목: 휴대폰 단가를 쓰지 않고 금액 확인 대기
        b.update(fee_rate_id=None, unit_price=None, price_status="PENDING")


def _scrub_field_item_text(body):
    """파기된 현장 추가 품목의 직접 쓴 설명만 지우고 배출표·정산에 쓰는 값은 보존한다."""
    if not body.get('fee_rate_id'):
        if 'name' in body:
            body['name'] = '(파기)'
        if 'spec' in body:
            body['spec'] = ''


def _apply_revisit(con, rid: str, b: dict, *, office=False):
    """현장에서 통화로 약속한 재방문 날짜·시간을 접수 일정에 반영한다(이전 일정은 버전으로 보존)."""
    r = one(con, "SELECT * FROM request WHERE id=?", (rid,))
    date = b.get("date") or ""
    if not r or r["status"] == "CANCELLED" or not re.fullmatch(r"\d{4}-\d\d-\d\d", date):
        return
    start = b.get("start") if re.fullmatch(r"\d\d:\d\d", b.get("start") or "") else None
    end = b.get("end") if re.fullmatch(r"\d\d:\d\d", b.get("end") or "") else None
    detail = {"date": date, "start": start, "end": end}
    if office:
        detail.update(source="PC", **_after_close(con, rid))
    if (r["planned_date"], r["appt_start"], r["appt_end"]) == (date, start, end):
        if office:
            audit(con, "request", rid, "REVISIT_APPT", detail)
        return
    con.execute("INSERT INTO request_version VALUES (?,?,?,?,?)",
                (rid, r["req_ver"], json.dumps(_snapshot(con, rid), ensure_ascii=False),
                 "후속조치 재방문 약속 확정" if office else "현장 통화로 재방문 약속(휴대폰 기록)", now()))
    con.execute("UPDATE request SET req_ver=req_ver+1, planned_date=?, appt_start=?, appt_end=?, updated_at=? WHERE id=?", (date, start, end, now(), rid))
    released = False
    if date != r["planned_date"]:  # 날짜가 바뀌면 옛 날짜 배정을 푼다(그날 마감 점검·새 날짜 배정이 막히지 않게)
        released = bool(con.execute("DELETE FROM active_assignment WHERE request_id=?", (rid,)).rowcount)
        if released and office:
            restore_unassigned_status(con, rid)
        elif released and r["status"] == "ASSIGNED":
            # 결과 파일·충돌 반영 중: 곧이어 _refresh_status 가 이번 기록까지 보고 상태·완료일·상태 이력을 정한다.
            # 여기서 결과 상태로 먼저 바꾸면 '바뀐 것 없음'이 되어 완료일이 새 방문일로 갱신되지 않는다.
            con.execute("UPDATE request SET status='RECEIVED' WHERE id=?", (rid,))
    audit(con, "request", rid, "REVISIT_APPT", {**detail, **({"released": True} if released else {})})


def _line_name(con, rid, line_id) -> str:
    """품목 줄 ID의 이름·규격. 수정으로 빠진 줄도 찾고, 없으면 같은 접수의 현장 추가 품목에서 찾는다(반영 전 포함). 모르면 빈 글."""
    if not line_id:
        return ""
    item = one(con, "SELECT name, spec FROM request_item WHERE line_id=? AND request_id=?", (line_id, rid)) or one(con, """
        SELECT json_extract(body_json,'$.name') AS name, json_extract(body_json,'$.spec') AS spec FROM result_event
        WHERE request_id=? AND kind='FIELD_ITEM_ADD' AND json_extract(body_json,'$.line_id')=? ORDER BY rowid DESC LIMIT 1""", (rid, line_id))
    return f"{item['name'] or ''} {item['spec'] or ''}".strip() if item else ""


def list_conflicts(con, include_resolved=False):
    sql = """SELECT e.event_id, e.kind, e.body_json, e.conflict_reason, e.apply_status, e.resolved_reason, e.device_ts, e.assign_ver, e.device_id,
        r.receipt_no, r.name, r.status AS request_status, e.request_id, e.import_id, e.warning FROM result_event e LEFT JOIN request r ON r.id=e.request_id
        WHERE e.conflict_reason IS NOT NULL AND e.kind NOT IN ('DIAL_INTENT')"""
    if not include_resolved:
        sql += " AND e.apply_status='CONFLICT'"
    out = rows(con, sql + " ORDER BY e.device_ts")
    for c in out:  # 정정 요청: 지금 PC 원본 값을 나란히 보여 준다
        c["line_name"] = _line_name(con, c["request_id"], json.loads(c["body_json"] or "{}").get("line_id"))
        if c["kind"] == "CORRECTION" and c["request_id"]:
            r = one(con, "SELECT name, phone, address, spot_note, planned_date FROM request WHERE id=?", (c["request_id"],))
            c["current"] = r or {}
        if c["kind"] == "UNLOAD":  # 반영하면 하차가 붙을 팀(None: 알 수 없어 반영하지 못함)
            c["unload_crew"] = (_unload_crew(con, c, json.loads(c["body_json"])) or {}).get("name")
        del c["device_id"]
    return out


def resolve_conflict(con, event_id: str, action: str, reason: str, closed: set | None = None, replace: bool = False) -> list[str]:
    """충돌 기록 하나를 반영·거부한다. 반영으로 숫자가 바뀐 마감한 날을 돌려준다.
    replace: 이미 수거한 수량이 이 기록의 수량으로 바뀌는 것을 담당자가 확인함(없으면 ReplaceNotConfirmed).
    closed: 한꺼번에 처리할 때 이미 '마감 후 수정'에 남긴 (접수, 마감한 날) — 접수·날짜마다 한 번만 남긴다."""
    closed = set() if closed is None else closed
    e = one(con, "SELECT * FROM result_event WHERE event_id=?", (event_id,))
    if not e or e["apply_status"] != "CONFLICT":
        raise UserError("처리할 충돌 기록이 없습니다.")
    if action not in ("APPLY", "REJECT"):
        raise UserError("반영 또는 거부를 골라 주세요.")
    if not (reason or "").strip():
        raise UserError("판단 사유를 적어 주세요.")
    try:
        body = json.loads(e["body_json"] or "{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    with tx(con):
        old = one(con, "SELECT planned_date FROM request WHERE id=?", (e["request_id"],)) or {"planned_date": None}
        before = _collected_days(con, [e["request_id"]]) if action == "APPLY" and e["kind"] in LEDGER_KINDS else {}
        if action == "APPLY" and (one(con, "SELECT 1 AS x FROM request WHERE id=? AND pii_purged_at IS NOT NULL", (e["request_id"],))
                                  or _store.restored_purge(con, e["request_id"])):
            raise UserError("개인정보가 파기된 접수는 현장 기록을 반영할 수 없습니다. [거부]로 정리하세요.")
        if action == "APPLY" and e['kind'] in ('FIELD_ITEM_ADD', 'ITEM_RESULT', 'ATTEMPT'):
            blocked = _pc_collection_conflict(con, e, body, review=True)
            if blocked:
                raise UserError(blocked)
            if e['kind'] == 'ITEM_RESULT' and (missing := _missing_line(con, e['request_id'], body.get('line_id'))):
                raise UserError(f'{missing}라 반영할 수 없습니다. 실제 수거분은 PC 수거 처리에서 확인한 뒤 이 기록은 거부하세요.')
            if e["kind"] == "ITEM_RESULT":
                _check_count(con, e, body, replace)
            if e["kind"] == "ATTEMPT":
                _check_visit(con, e)
            if e["kind"] == "ATTEMPT" and body.get("outcome") == "DONE" and (left := _left_after_done(con, e["request_id"], e["device_id"], e["base_req_ver"])):
                raise UserError(f"지금 접수에 남은 품목이 {left}개 있어 '수거 완료'로 반영할 수 없습니다. 같은 방문의 품목 결과를 먼저 반영하거나, "
                                "PC 수거 처리에 현장 확인 수량과 실제 수거분을 입력한 뒤 이 기록은 거부하세요.")
        if action == "APPLY" and e["kind"] == "UNLOAD":
            if not (_num(body.get("volume_m3")) or _num(body.get("weight_kg"))):
                raise UserError("부피·중량이 없는 하차 기록은 반영할 수 없습니다. 이 기록은 거부하세요.")
            crew = _unload_crew(con, e, body)
            if not crew:
                raise UserError("어느 팀의 하차인지 확인할 수 없어 반영할 수 없습니다. [일일 마감]의 하차 기록에 팀을 골라 직접 입력한 뒤 이 기록은 거부하세요.")
            _add_phone_unload(con, event_id, crew["id"], body, closed)
        con.execute("UPDATE result_event SET apply_status=?, resolved_reason=?, resolved_at=? WHERE event_id=?",
                    ("APPLIED" if action == "APPLY" else "REJECTED", reason.strip(), now(), event_id))
        if action == "APPLY":
            if e["kind"] in ("FIELD_ITEM_ADD", "ITEM_RESULT"):
                # 직접 가져올 때와 똑같이: 수량은 0~9999 정수, 현장 추가 단가는 PC 수수료표(휴대폰 단가를 믿지 않음)
                _sanitize_item_event(con, e["kind"], body)
                con.execute("UPDATE result_event SET body_json=? WHERE event_id=?", (json.dumps(body, ensure_ascii=False), event_id))
            if e["kind"] == "FIELD_INTAKE" and not one(con, "SELECT 1 AS x FROM request WHERE id=?", (e["request_id"],)):
                _field_request(con, e["request_id"], body, e["device_id"], e["device_ts"])
            if e["kind"] == "CORRECTION":
                _apply_correction(con, e["request_id"], body, reason.strip())
            if e["kind"] == "CANCEL_REQUEST":
                code, text, full = _reason(CANCEL_CODES, body.get("code") or "OTHER", body.get("text") or "현장 요청", "취소")
                _cancel(con, e["request_id"], code, text, f"{full} (현장 요청 · 사무실 확인: {reason.strip()})"[:300])
            if e["kind"] == "REVISIT_APPT":
                _apply_revisit(con, e["request_id"], body)
            if e["kind"] == "PHOTO_META":
                _photo_meta(con, e["request_id"], body, e["device_id"])
            if e["request_id"]:
                filed = one(con, "SELECT json_extract(detail,'$.work_date') AS d FROM audit_log WHERE entity='import' AND entity_id=? AND action='RESULT'", (e["import_id"],))
                _refresh_status(con, e["request_id"], new_attempt=e["kind"] == "ATTEMPT", new_location=e["kind"] == "LOCATION_FIX",
                                earlier_day=e["kind"] in ("ATTEMPT", "ITEM_RESULT", "FIELD_ITEM_ADD") and _from_earlier_day(con, e, e["device_id"], filed and filed["d"]))
        if e["kind"] in ("FIELD_INTAKE", "CORRECTION"):  # 처리한 요청 기록에서는 개인정보를 지운다(원본은 접수·버전 이력에)
            con.execute("UPDATE result_event SET body_json=? WHERE event_id=?", (json.dumps(_strip_request_pii(e["kind"], body), ensure_ascii=False), event_id))
        audit(con, "event", event_id, "RESOLVE_" + action, {"reason": reason.strip(), "kind": e["kind"], **({"request": e["request_id"]} if e["request_id"] else {})})
        if e["request_id"] and action == "APPLY":
            label_auto.sync(con, [e["request_id"]])
        if before:
            same = e["kind"] == "REVISIT_APPT" and body.get("date") == old["planned_date"]  # 시간만 정한 약속
            _mark_closed(con, before, {} if same else {e["request_id"]: old["planned_date"]}, closed, reason=reason.strip()[:200])
    return sorted({day for _, day in closed})


def resolve_conflicts_bulk(con, action: str, reason: str, request_id: str = "", import_id: str = "") -> dict:
    """한 접수(또는 한 가져오기)의 남은 충돌을 한 사유로 한꺼번에 반영·거부. 반영할 수 없는 기록(예: 형식이 틀린 정정 요청)은 건너뛰고 이유를 알려 준다."""
    if bool(request_id) == bool(import_id):
        raise UserError("접수 또는 가져오기 하나를 골라 주세요.")
    if action not in ("APPLY", "REJECT"):
        raise UserError("반영 또는 거부를 골라 주세요.")
    if not (reason or "").strip():
        raise UserError("판단 사유를 적어 주세요.")
    col = "request_id" if request_id else "import_id"
    evs = rows(con, f"SELECT event_id, kind FROM result_event WHERE {col}=? AND apply_status='CONFLICT' ORDER BY device_ts, device_seq", (request_id or import_id,))
    if not evs:
        raise UserError("처리할 충돌 기록이 없습니다.")
    done, failed, closed = 0, [], set()
    with tx(con):
        for e in evs:
            try:
                with tx(con):
                    resolve_conflict(con, e["event_id"], action, reason, closed)
                done += 1
            except UserError as ex:
                failed.append({"event_id": e["event_id"], "kind": e["kind"], "error": str(ex)})
        audit(con, "event", request_id or import_id, "RESOLVE_BULK_" + action, {"reason": reason.strip(), "count": done, "failed": len(failed),
                                                                              "by": "request" if request_id else "import"})
    return {"resolved": done, "failed": failed, "closed_dates": sorted({day for _, day in closed})}


# ------------------------------------------------------------------ 휴대폰(PC 연결 방식)의 현장 접수·정정 요청·취소 요청
def _strip_request_pii(kind: str, b: dict) -> dict:
    """반영·거부한 요청 기록에 남길 내용(개인정보 없이). 실제 값은 접수 원본과 버전 이력에 있다."""
    keep = {k: b[k] for k in ("worker", "temp_no") if b.get(k)}
    if kind == "FIELD_INTAKE":
        it = b.get("items")
        return {**keep, "planned_date": b.get("planned_date"), "items": it if isinstance(it, int) else len(it or []), "pii_purged": True}
    if kind == "CORRECTION":
        f = b.get("fields") or {}
        if not isinstance(f, dict):  # 이미 지운 기록(칸 이름만 남음): 그대로
            return {**keep, "fields": f if isinstance(f, str) else ",".join(map(str, f)), **({"date": b["date"]} if b.get("date") else {}),
                    "reason": (b.get("reason") or "")[:100], "pii_purged": True}
        return {**keep, "fields": ",".join(k for k in CORRECTABLE if k in f), **({"date": f["planned_date"]} if f.get("planned_date") else {}),
                "reason": (b.get("reason") or "")[:100], "pii_purged": True}
    return b


def field_intake_dong(con, address, chosen):
    """현장에서 고른 동을 우선하고, 건물 단위 주소 자료가 있으면 그 행정동을 쓴다."""
    detected = area.detect_dong(con, address)
    if detected.get("source") == "ADDR" and detected.get("dong"):
        return detected["dong"]
    if chosen and area.get_dong(con, chosen):
        return chosen
    return detected.get("dong") or ""


def _field_request(con, rid: str, b: dict, dev_id: str, device_ts: str | None = None) -> str:
    """휴대폰 현장 접수로 PC 원본 접수를 만든다(트랜잭션은 호출하는 쪽). 금액은 PC 수수료표로 다시 계산하고,
    PC 표에 없는 품목은 '확인 대기'로 둔다(0원·최저가로 두지 않음). 품목 행 ID는 휴대폰 것을 그대로 써서 현장 결과가 이어진다."""
    if not re.fullmatch(r"[0-9a-f-]{36}", rid or ""):
        raise UserError("접수 ID 형식이 올바르지 않습니다.")
    fr = fee_rows(con)
    items = []
    source_items = b.get("items") or []
    if not isinstance(source_items, list):
        raise UserError("현장 접수의 품목 형식이 올바르지 않습니다.")
    for it in source_items:
        if not isinstance(it, dict):
            raise UserError("현장 접수의 품목 형식이 올바르지 않습니다.")
        x = {"line_id": str(it.get("line_id") or "")[:40] or None, "qty": it.get("qty"), "name": str(it.get("name") or "")[:60],
             "spec": str(it.get("spec") or "")[:60], "unit": str(it.get("unit") or "EA")[:10], "unit_label": str(it.get("unit_label") or "개")[:10]}
        if it.get("fee_rate_id") in fr:
            x["fee_rate_id"] = it["fee_rate_id"]
        elif not x["name"]:
            raise UserError("현장 접수의 품목 이름이 없습니다.")
        items.append(x)
    data = {k: str(b.get(k) or "")[:300] for k in ("name", "phone", "address", "spot_note", "memo", "planned_date")}
    ch = b.get("channel") if b.get("channel") in ("현장", "전화", "방문") else "현장"  # 휴대폰에서 고른 접수 경로
    data.update(channel=ch, items=items, extra_work_min=b.get("extra_work_min"),
                appt_start=b.get("eta") if re.fullmatch(r"\d\d:\d\d", str(b.get("eta") or "")) else None)
    if _num(b.get("lat")) is not None and _num(b.get("lon")) is not None:
        data.update(lat=_num(b["lat"]), lon=_num(b["lon"]), geo_source="ADDR")
    dong_s = str(b.get("dong") or "").strip()[:20]
    data["dong"] = field_intake_dong(con, data["address"], dong_s)
    d = validate(data)
    built = build_items(items, con)
    for it in built:
        if one(con, "SELECT 1 AS x FROM request_item WHERE line_id=?", (it["line_id"],)):
            raise UserError("품목 행 ID가 이미 PC에 있습니다(같은 기록을 다시 보냈는지 확인).")
    dong, _ = _resolve_dong(con, data, d["address"])
    _, receipt = _insert_request(con, d, built, data, dong, rid=rid)
    con.execute("UPDATE request SET origin_device=? WHERE id=?", (dev_id, rid))
    # 접수 시각 = 휴대폰에서 받은 때(PC로 가져온 때가 아님) — 처리 일수·기간 집계가 맞게. 미래 시각은 쓰지 않는다
    if device_ts and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", str(device_ts)) and str(device_ts) <= now():
        con.execute("UPDATE request SET received_at=? WHERE id=?", (device_ts, rid))
    audit(con, "request", rid, "CREATE", {"receipt_no": receipt, "channel": ch, "origin": "FIELD", "device": (dev_id or "")[:8],
                                          **({"temp_no": str(b["temp_no"])[:30]} if b.get("temp_no") else {}), **({"dong": dong} if dong else {})})
    return receipt


def _apply_correction(con, rid: str, b: dict, office_reason: str):
    """현장 정정 요청(이름·연락처·주소·상세 위치·예정일)을 원본에 반영한다. 이전 내용은 버전으로 보존(트랜잭션은 호출하는 쪽)."""
    r = one(con, "SELECT * FROM request WHERE id=?", (rid,))
    if not r:
        raise UserError("접수를 찾을 수 없습니다.")
    if r["status"] == "CANCELLED":
        raise UserError("취소된 접수는 고칠 수 없습니다. [거부]로 정리하세요.")
    f = {k: str(v).strip() for k, v in (b.get("fields") or {}).items() if k in CORRECTABLE and v is not None}
    new = {k: (f[k] if k in f else (r[k] or "")) for k in CORRECTABLE}
    new["phone"] = norm_phone(new["phone"])
    if not new["name"]:
        raise UserError("이름이 비어 있습니다.")
    if not re.fullmatch(r"0\d{8,10}", new["phone"]):
        raise UserError("요청한 연락처 형식이 올바르지 않습니다.")
    if not new["address"]:
        raise UserError("주소가 비어 있습니다.")
    if new["planned_date"] and not re.fullmatch(r"\d{4}-\d\d-\d\d", new["planned_date"]):
        raise UserError("요청한 예정일 형식이 올바르지 않습니다.")
    changed = [k for k in CORRECTABLE if (new[k] or None) != (r[k] or None)]
    if not changed:
        raise UserError("PC 원본과 같은 내용입니다. [거부]로 정리하세요.")
    flag = _after_close(con, rid)
    con.execute("INSERT INTO request_version VALUES (?,?,?,?,?)",
                (rid, r["req_ver"], json.dumps(_snapshot(con, rid), ensure_ascii=False), f"현장 정정 요청 반영: {office_reason}"[:200], now()))
    dong, lat, lon, geo, status = r["dong"], r["lat"], r["lon"], r["geo_source"], r["status"]
    if "address" in changed:  # 주소가 바뀌면 동을 다시 정하고, 이전 주소의 위치는 쓰지 않는다(현장 위치 보정이 있으면 다시 반영됨)
        dong = area.detect_dong(con, new["address"])["dong"] or r["dong"]
        lat = lon = geo = None
    if "planned_date" in changed and con.execute("DELETE FROM active_assignment WHERE request_id=?", (rid,)).rowcount and status == "ASSIGNED":
        status = "RECEIVED"  # 부르는 쪽(resolve_conflict)이 곧이어 _refresh_status 로 지난 수거 결과 상태·완료일을 되살린다
    con.execute("""UPDATE request SET req_ver=req_ver+1, name=?, phone=?, address=?, spot_note=?, planned_date=?, dong=?, lat=?, lon=?, geo_source=?,
        status=?, updated_at=? WHERE id=?""", (new["name"], new["phone"], new["address"], new["spot_note"], new["planned_date"] or None, dong, lat, lon, geo,
                                               status, now(), rid))
    audit(con, "request", rid, "UPDATE", {"reason": f"현장 정정 요청: {office_reason}"[:200], "from_ver": r["req_ver"], "fields": changed, "origin": "FIELD", **flag})


def field_intakes(con) -> list[dict]:
    """휴대폰에서 현장 접수했는데 아직 사무실이 확인하지 않은 접수."""
    return rows(con, """SELECT id, receipt_no, name, address, planned_date, status, received_at, dong FROM request
        WHERE origin_device IS NOT NULL AND field_checked_at IS NULL ORDER BY received_at""")


def check_field_intake(con, rid: str) -> dict:
    """현장 접수를 사무실이 확인했다고 표시(주소·품목·금액을 본 뒤). 내용 수정은 일반 접수 수정으로."""
    r = one(con, "SELECT origin_device, field_checked_at FROM request WHERE id=?", (rid,))
    if not r or not r["origin_device"]:
        raise UserError("휴대폰 현장 접수가 아닙니다.")
    if r["field_checked_at"]:
        raise UserError("이미 확인한 접수입니다.")
    with tx(con):
        con.execute("UPDATE request SET field_checked_at=?, field_checked_by=? WHERE id=?", (now(), ACTOR.get(), rid))
        audit(con, "request", rid, "FIELD_CHECK", {})
    return {"ok": True}


# ------------------------------------------------------------------ 휴대폰 단독 방식 자료 → PC로 옮기기
def decrypt_phone_file(raw: bytes, password: str, file_label: str) -> bytes:
    """휴대폰의 DGB1 봉투를 인증·복호화한다. 호출자가 내부 형식과 용량을 검사한다."""
    if len(raw) < 48 or raw[:4] != b"DGB1":
        raise UserError(f"{file_label} 파일인지 확인해 주세요.")
    key = hashlib.pbkdf2_hmac("sha256", (password or "").encode(), raw[4:20], 600000, 32)
    try:
        return AESGCM(key).decrypt(raw[20:32], raw[32:], b"DGB1")
    except Exception:
        raise UserError("파일 비밀번호가 틀렸거나 파일이 손상되었습니다.")


def open_solo_backup(raw: bytes, password: str) -> dict:
    """휴대폰 단독 방식 백업(.dgb: DGB1 봉투에 든 deflate-raw JSON)을 연다."""
    plain = decrypt_phone_file(raw, password, "휴대폰 단독 백업(.dgb)")
    obj = json.loads(zlib.decompress(plain, -15).decode())
    if obj.get("format") != "dg.backup/1":
        raise UserError("지원하지 않는 백업 형식입니다.")
    return obj


def _solo_receipt(con, rec: str, request_id: str, participating: bool) -> str:
    """참여 PC는 휴대폰 원번호·원본 ID를 함께 보존한다. 단독 PC는 종전 S 순번을 쓴다."""
    exists = lambda x: one(con, "SELECT 1 AS x FROM request WHERE receipt_no=?", (x,))
    if participating:
        candidate = peer_numbers.mobile_receipt(rec, request_id)
        if exists(candidate):
            raise UserError("휴대폰 접수번호가 PC의 다른 접수에 사용되었습니다. 기존 접수를 확인하세요.")
        return candidate
    if not exists(rec):
        return rec
    base = re.sub(r"-(\d+)$", r"-S\1", rec) if re.search(r"-\d+$", rec) else rec + "-S"
    cand, n = base, 2
    while exists(cand):
        cand, n = f"{base}-{n}", n + 1
    return cand


def _solo_items(con, r: dict) -> list[dict]:
    """단독 휴대폰 품목 → PC 수수료표로 다시 계산(build_items). 표에 없는 품목은 이름으로 '금액 확인 대기'. 수량이 틀리면 UserError."""
    fr = fee_rows(con)
    src = r.get("items") or []
    if not isinstance(src, list):
        raise UserError("품목 형식이 올바르지 않습니다.")
    out = []
    for it in src:
        if not isinstance(it, dict):
            raise UserError("품목 형식이 올바르지 않습니다.")
        q = it.get("qty")
        if isinstance(q, bool) or not re.fullmatch(r"\d{1,4}", str(q if q is not None else "").strip()) or int(str(q).strip()) <= 0:
            raise UserError(f"품목 '{str(it.get('name') or '')[:20]}' 수량이 1~9999 정수가 아닙니다({str(q)[:10]}).")
        x = {"line_id": str(it.get("line_id") or "")[:40] or None, "qty": int(str(q).strip()), "name": str(it.get("name") or "")[:60],
             "spec": str(it.get("spec") or "")[:60], "unit": str(it.get("unit") or "EA")[:10], "unit_label": str(it.get("unit_label") or "개")[:10]}
        if it.get("fee_rate_id") in fr:
            x["fee_rate_id"] = it["fee_rate_id"]
        elif not x["name"]:
            raise UserError("품목 이름이 없습니다.")
        out.append(x)
    return build_items(out, con) if out else []


def _solo_check(con, r) -> tuple[dict | None, str | None]:
    """단독 접수 한 건 검사 → (넣을 자료, 오류). 오류가 있으면 그 건만 건너뛴다(미리보기에 행별로 표시)."""
    if not isinstance(r, dict):
        return None, "접수 형식이 올바르지 않습니다."
    if not isinstance(r.get("request_id"), str) or not re.fullmatch(r"[0-9A-Za-z-]{8,64}", r["request_id"]):
        return None, "접수 ID가 없거나 형식이 틀립니다."
    if _store.restored_purge(con, r["request_id"]):
        return None, "이미 개인정보를 파기한 접수입니다."
    if not isinstance(r.get("receipt_no"), str) or not r["receipt_no"].strip():
        return None, "접수번호가 없습니다."
    purged = bool(r.get("pii_purged")) or not (str(r.get("name") or "").strip() and norm_phone(str(r.get("phone") or "")) and str(r.get("address") or "").strip())
    rr = {**r, "name": "(정리됨)", "phone": "00000000000", "address": "(정리됨)", "spot_note": "", "memo": "", "lat": None, "lon": None} if purged else r
    try:
        items = _solo_items(con, r)
        d = validate({**{k: (str(rr.get(k)) if rr.get(k) is not None else None) for k in ("name", "phone", "address", "spot_note", "memo", "planned_date", "appt_start", "appt_end")},
                      "lat": _num(rr.get("lat")), "lon": _num(rr.get("lon")), "extra_work_min": rr.get("extra_work_min"),
                      "items": items or [{"name": "(품목 없음)", "qty": 1}]})  # 품목 없는 취소 건도 옮긴다
    except UserError as e:
        return None, str(e)
    if not items:
        items = build_items([{"name": "(품목 없음)", "qty": 1}], con)
    return {"r": r, "rr": rr, "d": d, "items": items, "purged": purged}, None


def prepare_solo(raw: bytes, password: str) -> dict:
    """단독 백업 열기(PBKDF2 60만 회 — 오래 걸림). 서버는 DB 잠금 밖에서 한다."""
    return open_solo_backup(raw, password)


def import_solo(con, raw: bytes, password: str, crew_id: str | None = None, preview: bool = False, opened: dict | None = None) -> dict:
    """단독 방식 휴대폰의 접수·현장 기록·사진을 PC 원본으로 옮긴다. 같은 접수(같은 ID)는 다시 들어오지 않는다.
    접수마다 검사해서 틀린 건(수량 0·접수번호 없음 등)은 미리보기에 행별 오류로 보여 주고 옮길 때 건너뛴다."""
    obj = opened or open_solo_backup(raw, password)
    state = obj.get("state") or {}
    if state.get("mode") != "SOLO":
        raise UserError("휴대폰 단독 방식의 백업이 아닙니다.")
    reqs = state.get("requests") or []
    events = [e for e in (state.get("events") or []) if isinstance(e, dict) and e.get("event_id")]
    photos = obj.get("photos") or {}
    if not isinstance(reqs, list) or not isinstance(photos, dict):
        raise UserError("단독 백업 형식이 올바르지 않습니다.")
    source_ids = [r["request_id"] for r in reqs if isinstance(r, dict) and isinstance(r.get("request_id"), str) and r["request_id"]]
    if len(set(source_ids)) != len(source_ids):
        raise UserError("한 단독 백업에 같은 접수 ID가 여러 번 들어 있습니다. 원본 접수를 확인하세요.")
    checked, errors = [], []
    for r in reqs:
        c, err = _solo_check(con, r)
        if err:
            errors.append({"request_id": str((r or {}).get("request_id") or "")[:8] if isinstance(r, dict) else "", "receipt_no": str((r or {}).get("receipt_no") or "") if isinstance(r, dict) else "",
                           "error": err})
        else:
            checked.append(c)
    # 단독 휴대폰마다 기기 표시를 따로(순번이 1부터라 여러 대를 가져오면 겹친다): 가장 이른 기록 ID로 만든 고정 값
    first = min(events, key=lambda e: e.get("seq") if isinstance(e.get("seq"), int) else 0)["event_id"] if events else \
        ",".join(sorted(str(r.get("request_id")) for r in reqs if isinstance(r, dict)))
    solo_dev = "SOLO:" + hashlib.sha256(str(first).encode()).hexdigest()[:12]
    info = {"requests": len(reqs), "invalid": len(errors), "errors": errors, "events": len(events),
            "photos": len(photos), "unloads": sum(1 for e in events if e.get("kind") == "UNLOAD"), "created_at": obj.get("created_at")}
    with (nullcontext() if preview else tx(con)):
        # 다른 가져오기가 같은 휴대폰 ID를 먼저 등록했을 수 있다. 저장할 때는 쓰기 잠금 안에서 판정한다.
        new = [c for c in checked if not one(con, "SELECT 1 AS x FROM request WHERE id=?", (c["r"]["request_id"],))]
        info.update(new=len(new), already=len(checked) - len(new))
        if preview:
            return info
        sha = hashlib.sha256(raw).hexdigest()
        imp = str(uuid.uuid4())
        newids = {c["r"]["request_id"] for c in new}
        purgedids = {c["r"]["request_id"] for c in new if c["purged"]}
        located = set()
        closed: set[tuple[str, str]] = set()  # 이미 마감한 날에 들어간 하차
        line_map: dict[tuple[str, str], str] = {}
        counts = {"requests": 0, "events": 0, "photos_recovered": 0, "unloads_applied": 0, "skipped": 0, "renamed": 0}
        if crew_id:
            require_current_crew(con, crew_id)
        if one(con, "SELECT 1 AS x FROM result_import WHERE package_sha256=?", (sha,)):
            return {**info, "duplicate_file": True}
        con.execute("INSERT INTO result_import (id, channel, device_id, package_sha256, imported_at, summary_json, release_code) VALUES (?,?,?,?,?,NULL,NULL)",
                    (imp, "USB", "SOLO", sha, now()))
        participating = peer_numbers.current_issuer(con) is not None
        for c in new:
            r, d, purged = c["r"], c["d"], c["purged"]
            dong_s = str(r.get("dong") or "").strip()[:20] or None
            original_receipt = peer_numbers.bounded_source(r["receipt_no"].strip(), r["request_id"])
            rec = _solo_receipt(con, original_receipt, r["request_id"], participating)
            counts["renamed"] += rec != original_receipt
            received = r.get("received_at") if isinstance(r.get("received_at"), str) else None
            if participating:
                levy = peer_numbers.mobile_levy_no(original_receipt, received, r["request_id"])
            else:
                dcode = (one(con, "SELECT code FROM dong WHERE name=?", (dong_s,)) or {}).get("code") if dong_s else None
                levy = _store.next_levy_no(con, _store.levy_year(received), dcode)
            rv = r.get("req_ver")
            updated = _sane_ts(r.get("updated_at")) or now()
            cancelled = r.get("status") == "CANCELLED"
            # 휴대폰은 취소 시각(cancelled_at)만 적고 사유 코드는 없다. 취소일이 비면 완료일 기준 집계·마감의 취소 건 조회에서 빠지므로
            # 시각이 없거나 틀린 옛 백업은 마지막 수정 시각을 쓰고, 코드는 직접 쓴 사유와 함께 '기타'로 둔다.
            con.execute("""INSERT INTO request (id, receipt_no, req_ver, name, phone, address, spot_note, memo, lat, lon, geo_source,
                planned_date, appt_start, appt_end, extra_work_min, must_today, urgent, priority, status, cancel_reason, cancel_code, cancelled_at,
                received_at, updated_at, dong, levy_no, pii_purged_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,?,?,?,?,?,?,?,?,?)""",
                        (r["request_id"], rec, rv if isinstance(rv, int) and rv > 0 else 1, d["name"], d["phone"], d["address"], d["spot_note"], d["memo"],
                         d["lat"], d["lon"], ({"ADDR": "ADDR", "GPS": "FIELD"}.get(r.get("geo_source"), "MANUAL")) if d["lat"] is not None else None,
                         d["planned_date"] or None, None, None, d["extra_work_min"],
                         "CANCELLED" if cancelled else "RECEIVED", None if purged else (str(r.get("cancel_reason"))[:200] if r.get("cancel_reason") else None),
                         "OTHER" if cancelled else None, (_sane_ts(r.get("cancelled_at")) or updated) if cancelled else None,
                         _sane_ts(r.get("received_at")) or now(), updated, dong_s,
                         levy,
                         (r.get("pii_purged") if isinstance(r.get("pii_purged"), str) else now()) if purged else None))
            for it in c["items"]:
                # 품목 행 ID는 PC 전체에서 하나여야 한다. 이미 쓰인 ID는 새 ID로 바꾸고, 그 접수의 현장 기록·사진이 가리키는 행 ID도 함께 바꾼다.
                lid = it["line_id"]
                if one(con, "SELECT 1 AS x FROM request_item WHERE line_id=?", (lid,)):
                    line_map[(r["request_id"], lid)] = it["line_id"] = str(uuid.uuid4())
                    counts["lines_renumbered"] = counts.get("lines_renumbered", 0) + 1
                _insert_item(con, r["request_id"], it)
            for v in r.get("versions") or []:
                if not isinstance(v, dict):
                    continue
                snap = v.get("snapshot") or {}
                if purged and isinstance(snap, dict):
                    snap = {k: x for k, x in snap.items() if k not in ("name", "phone", "address", "spot_note", "memo", "lat", "lon", "cancel_reason")}
                vv = v.get("req_ver")
                con.execute("INSERT OR IGNORE INTO request_version VALUES (?,?,?,?,?)",
                            (r["request_id"], vv if isinstance(vv, int) else 1, json.dumps(snap, ensure_ascii=False), "(파기)" if purged else str(v.get("reason") or "휴대폰 단독 수정")[:200],
                             _sane_ts(v.get("at")) or now()))
            counts["requests"] += 1
        for e in events:
            if one(con, "SELECT 1 AS x FROM result_event WHERE event_id=?", (e["event_id"],)):
                counts["skipped"] += 1
                continue
            body = e.get("body") if isinstance(e.get("body"), dict) else {}
            seq = e.get("seq") if isinstance(e.get("seq"), int) else 0
            if e.get("kind") == "UNLOAD":
                ok_ = bool(crew_id) and (_num(body.get("volume_m3")) or _num(body.get("weight_kg")))
                con.execute("""INSERT INTO result_event (event_id, import_id, device_id, device_seq, request_id, assign_ver, base_req_ver, kind,
                    body_json, apply_status, conflict_reason, device_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (e["event_id"], imp, solo_dev, seq, "", 0, None, "UNLOAD", json.dumps(body, ensure_ascii=False),
                             "APPLIED" if ok_ else "REJECTED", None if ok_ else "수거팀을 고르지 않아 하차 기록을 붙일 곳이 없음", e.get("ts")))
                if ok_:
                    day = body.get("work_date") if _date_ok(str(body.get("work_date") or "")) else today_kst()
                    _add_phone_unload(con, e["event_id"], crew_id, {**body, "work_date": day}, closed, "휴대폰 단독 기록")
                    counts["unloads_applied"] += 1
                continue
            if e.get("request_id") not in newids:  # 이미 PC에 있던 접수의 기록은 덮어쓰지 않음
                counts["skipped"] += 1
                continue
            if (e["request_id"], body.get("line_id")) in line_map:
                body = {**body, "line_id": line_map[(e["request_id"], body["line_id"])]}
            if isinstance(body.get("labels_from"), dict):  # 배출표 확인 범위도 품목 행 ID로 적혀 있다
                body = {**body, "labels_from": {line_map.get((e["request_id"], lid), lid): start for lid, start in body["labels_from"].items()}}
            kind = str(e.get("kind") or "?")[:40]
            private_event = e["request_id"] in purgedids and kind in ("FIELD_INTAKE", "CORRECTION", "CANCEL_REQUEST", "FIELD_MEMO", "LOCATION_FIX", "PHOTO_META")
            if private_event:
                # 단독 백업도 파기 경계를 유지한다. 익명 수거·금액 기록은 남기되 위치·메모·사진·정정 원문은 되살리지 않는다.
                body = {"pii_purged": True}
            else:
                if e["request_id"] in purgedids:
                    body = dict(body)
                    for key in ("text", "lat", "lon", "acc", "note", "location_note", "number_note"):
                        if key in body:
                            body[key] = None if key in ("lat", "lon", "acc") else ""
                    body["pii_purged"] = True
                if kind in ("FIELD_ITEM_ADD", "ITEM_RESULT"):  # 휴대폰 단가·수량을 그대로 믿지 않음(PC 수수료표, 0~9999)
                    body = dict(body)
                    _sanitize_item_event(con, kind, body)
                    if kind == "FIELD_ITEM_ADD" and e["request_id"] in purgedids:
                        _scrub_field_item_text(body)
            con.execute("""INSERT INTO result_event (event_id, import_id, device_id, device_seq, request_id, assign_ver, base_req_ver, kind,
                body_json, apply_status, conflict_reason, device_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (e["event_id"], imp, solo_dev, seq, e["request_id"], 0, e.get("base_req_ver") if isinstance(e.get("base_req_ver"), int) else None, kind,
                         json.dumps(body, ensure_ascii=False), "REJECTED" if private_event else "APPLIED", "개인정보가 파기된 접수의 기록" if private_event else None, e.get("ts")))
            counts["events"] += 1
            if private_event:
                counts["purged"] = counts.get("purged", 0) + 1
                continue
            if kind == "LOCATION_FIX":
                located.add(e["request_id"])
            if kind == "PHOTO_META":
                data = None
                if body.get("photo_id") in photos:
                    try:
                        data = base64.b64decode(photos[body["photo_id"]])
                    except (TypeError, ValueError):
                        data = None
                good = data is not None and hashlib.sha256(data).hexdigest() == body.get("sha256")
                con.execute("INSERT OR IGNORE INTO photo (photo_id, request_id, phase, sha256, bytes, device_id, data, recovery_status, recovered_at, line_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (body.get("photo_id"), e["request_id"], body.get("phase"), body.get("sha256"), body.get("bytes"), "SOLO", data if good else None,
                             "RECOVERED" if good else "EXPECTED", now() if good else None, body.get("line_id")))
                counts["photos_recovered"] += good
            elif kind == "REVISIT_APPT":
                _apply_revisit(con, e["request_id"], body)
        for rid in newids:
            _refresh_status(con, rid, new_location=rid in located)
        assigned = label_auto.sync(con, newids)
        counts.update(labels_assigned=assigned["new_assigned"], labels_pending=assigned["pending"], labels_voided=assigned["voided"])
        con.execute("UPDATE result_import SET summary_json=? WHERE id=?", (json.dumps({"source": "SOLO", **counts, "invalid": len(errors)}), imp))
        audit(con, "import", imp, "SOLO", {**counts, "invalid": len(errors)})
    return {**info, **counts, **({"closed_dates": sorted({day for _, day in closed})} if closed else {})}
