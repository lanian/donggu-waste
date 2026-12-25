"""동간 업무 요청·응답: 다른 PC의 접수(조회 사본)에 대한 변경은 원본 PC에 요청으로만 보낸다.

원본을 두 군데서 고치지 않기 위한 규칙
- 접수를 처음 받은 PC(원본 PC)만 업무 표를 고친다. 다른 PC는 조회 사본을 고치지 않고 요청을 큐에 넣는다.
- 요청은 도착만으로 반영되지 않는다. 원본 PC 담당자가 승인하면 이미 있는 업무 함수(일정 변경·동 지정·취소·수납·환불 신청)를
  그대로 불러 반영한다. 이 모듈은 업무 표에 직접 쓰지 않고, 금액도 스스로 정하거나 고치지 않는다.
- 요청에는 요청 PC가 본 원본 변경 순번(base_revision)과 접수 버전(base_req_ver)이 들어 있다. 원본이 그 뒤에 바뀌었으면
  반영하지 않고 요청 원문과 사유를 그대로 둔 채 '충돌'로 표시한다. 같은 번호로 다른 내용이 다시 와도 마찬가지다.
- 같은 요청은 몇 번을 다시 보내도 한 번만 반영된다(요청 PC는 최종 결과를 받을 때까지 교환마다 다시 묻는다).
- 요청에 담는 것은 종류별로 정한 업무 항목뿐이다(이름·연락처·주소 없음). 사람이 적은 사유 글은 변경 이력 본문에 넣지 않는다.

상태: QUEUED(보낼 차례) → PENDING(원본 PC 검토 대기) → APPROVED | REJECTED | CONFLICT(최종)
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re

from dgpc import finance, intake, payments, peer_records, privacy
from dgpc.core import UserError, _date_ok, audit, now, one, rows, today_kst, tx

MAX_COMMANDS = 50          # 한 번 교환에 싣는 요청 수
MAX_TEXT = 200             # 사람이 적는 사유·메모 글자 수
LIST_LIMIT = 300
_FINAL = ("APPROVED", "REJECTED", "CONFLICT")
_OPEN = ("QUEUED", "PENDING")
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_COMMAND_KEYS = frozenset({"id", "request_id", "action", "data", "base_revision", "base_req_ver", "actor", "created_at"})
_REPLY_KEYS = frozenset({"id", "status", "reason", "at"})
# 조회 사본의 현재 동과 업무 요청을 쓸 때의 동이 모두 양쪽 PC의 현재 범위에 있어야 한다.
_COPY_SCOPE = """(l.scope='*' OR (l.scope=m.dong AND l.scope=a.dong))
                 AND (c.scope='*' OR (c.scope=m.dong AND c.scope=a.dong))"""
_ORIGIN_CONFLICT = peer_records._conflict("a.request_id", {})

WORK = frozenset({"ADMIN", "INTAKE"})   # 서버의 WORK(접수·수정·수납·환불 신청)와 같은 역할
DONG_WORK = WORK | {"DONG"}             # 동 담당자는 DB에 지정된 담당 동의 접수만
REQUEST_ROLES = DONG_WORK               # 요청을 남길 수 있는 역할(검토는 원본 PC에서 종류별 역할로 다시 본다)

# auto: 승인하면 기존 업무 함수를 불러 반영. False 는 담당자가 기존 화면에서 직접 처리한 뒤 '처리 완료'만 남기는 정정 요청.
# roles: 원본 PC에서 승인·반려할 수 있는 역할(같은 일을 하는 기존 API 경로의 역할과 같게 둔다).
ACTIONS = {
    "SCHEDULE": {"label": "일정 변경", "auto": True, "roles": DONG_WORK},
    "DONG": {"label": "담당 동 이관", "auto": True, "roles": WORK},
    "CANCEL": {"label": "접수 취소", "auto": True, "roles": DONG_WORK},
    "PAYMENT": {"label": "수납 기록", "auto": True, "roles": WORK},
    "REFUND": {"label": "환불 신청", "auto": True, "roles": WORK},
    "DISPATCH_FIX": {"label": "배차 정정 요청", "auto": False, "roles": DONG_WORK},
    "COLLECTION_FIX": {"label": "수거 정정 요청", "auto": False, "roles": DONG_WORK},
    "PAYMENT_FIX": {"label": "수납 정정 요청", "auto": False, "roles": WORK},
    "REFUND_FIX": {"label": "환불 정정 요청", "auto": False, "roles": WORK},
}
_NOT_ALLOWED = "현재 권한으로 요청할 수 없는 접수입니다."
_BAD_FORMAT = "이 PC에서 처리할 수 없는 요청 형식입니다. 두 PC의 프로그램 버전을 확인하세요."


def setup_schema(con):
    """요청 표. 보낸 요청(out)과 받은 요청(in)을 한 표에 두고 (방향, 상대 PC, 요청 번호)로 구분한다. 여러 번 불러도 같다."""
    con.execute("""CREATE TABLE IF NOT EXISTS peer_action (
        direction TEXT NOT NULL CHECK (direction IN ('out','in')), peer_id TEXT NOT NULL, id TEXT NOT NULL,
        request_id TEXT NOT NULL, receipt_no TEXT NOT NULL DEFAULT '', dong TEXT, scope TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL, data_json TEXT NOT NULL, digest TEXT NOT NULL,
        base_revision INTEGER NOT NULL, base_req_ver INTEGER NOT NULL, actor TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('QUEUED','PENDING','APPROVED','REJECTED','CONFLICT')),
        reason TEXT NOT NULL DEFAULT '', conflict_json TEXT, result_json TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT,
        poll_round INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (direction, peer_id, id))""")
    if "poll_round" not in {row[1] for row in con.execute("PRAGMA table_info(peer_action)")}:
        con.execute("ALTER TABLE peer_action ADD COLUMN poll_round INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_action_open ON peer_action(direction, peer_id, status, created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_action_request ON peer_action(request_id)")
    # 권한 회수·파기 뒤에도 뒤늦은 재전송으로 두 번째 수납이나 환불 신청을 만들 수 없게 한다.
    # 재전송 식별값·무결성 해시·처리 결과만 남기고 접수번호와 모든 사람이 쓴 글은 버린다.
    con.execute("""CREATE TABLE IF NOT EXISTS peer_action_receipt (
        peer_id TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
        decided_at TEXT, PRIMARY KEY(peer_id,id))""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS peer_action_remember AFTER DELETE ON peer_action
        WHEN OLD.direction='in' BEGIN
            INSERT OR IGNORE INTO peer_action_receipt(peer_id,id,digest,status,decided_at)
            VALUES(OLD.peer_id,OLD.id,OLD.digest,
                   CASE WHEN OLD.status IN ('APPROVED','REJECTED','CONFLICT') THEN OLD.status ELSE 'REJECTED' END,
                   COALESCE(OLD.decided_at,OLD.updated_at));
        END""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS peer_action_origin_purge AFTER UPDATE OF pii_purged_at ON request
        WHEN NEW.pii_purged_at IS NOT NULL BEGIN
            DELETE FROM peer_action WHERE direction='in' AND request_id=NEW.id;
        END""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS peer_action_copy_purge AFTER DELETE ON peer_record_received
        WHEN EXISTS(SELECT 1 FROM peer_record_suppressed WHERE lineage=OLD.lineage) BEGIN
            DELETE FROM peer_action WHERE direction='out' AND peer_id=OLD.peer_id AND request_id=OLD.rid;
        END""")


def clear_peer(con, peer_id: str):
    """권한 회수·범위 변경·복원: 그 상대와 주고받은 요청을 모두 지운다(보류 중인 요청과 예전 요청 글 포함).
    이미 반영된 업무는 접수 버전과 변경 이력에 남아 있다. 지운 뒤 같은 요청이 다시 와도 사람의 승인 없이는 반영되지 않는다."""
    with tx(con):
        con.execute("DELETE FROM peer_action WHERE peer_id=?", (peer_id,))


def clear_sent(con, peer_id: str):
    """그 상대에게서 받을 범위가 없어졌거나 오래 받지 못했을 때: 그 상대의 사본을 보고 내가 보낸 요청만 지운다.
    그 상대가 보내 이 PC가 검토할 받은 요청은 이 PC가 그 상대에게 준 범위로 받은 것이므로 남긴다
    (준 범위를 바꾸거나 연결을 해제할 때 clear_peer 가 지운다). 지우면 사람의 결정 없이 '반려'로 답하게 된다."""
    with tx(con):
        con.execute("DELETE FROM peer_action WHERE direction='out' AND peer_id=?", (peer_id,))


# ------------------------------------------------------------------ 요청 내용 검사 (요청 PC·원본 PC가 같은 규칙으로)
def _line(value, what: str, *, required=False, limit=MAX_TEXT) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise UserError(f"{what}: 한 줄 글로 적어 주세요.")
    value = value.strip()
    if required and not value:
        raise UserError(f"{what}: 내용을 적어 주세요.")
    if len(value) > limit:
        raise UserError(f"{what}: {limit}자 이내로 적어 주세요.")
    return value


def _fields(data, allowed: tuple) -> dict:
    if not isinstance(data, dict) or not set(data) <= set(allowed):
        raise UserError("요청 내용에 넣을 수 없는 항목이 있습니다.")
    return data


def _code(codes: dict, code, text: str, what: str) -> str:
    if not isinstance(code, str) or code not in codes:
        raise UserError(f"{what} 사유를 골라 주세요.")
    if code == "OTHER" and not text:
        raise UserError(f"{what} 사유를 직접 적어 주세요 (기타).")
    return code


def _amount(value) -> int:
    amount = payments._won(value)
    if not 0 < amount <= 1_000_000_000:
        raise UserError("금액을 1원 이상으로 적어 주세요.")
    return amount


def _schedule(data) -> dict:
    d = _fields(data, ("planned_date", "code", "text"))
    day = d.get("planned_date")
    if not isinstance(day, str) or not _date_ok(day):
        raise UserError("바꿀 수거 예정일을 골라 주세요.")
    text = _line(d.get("text"), "예정일 변경 사유")
    return {"planned_date": day, "code": _code(intake.POSTPONE_CODES, d.get("code"), text, "예정일 변경"), "text": text}


def _dong(data) -> dict:
    d = _fields(data, ("dong", "reason"))
    return {"dong": _line(d.get("dong"), "옮길 행정동", required=True, limit=20), "reason": _line(d.get("reason"), "이관 사유", required=True)}


def _cancel(data) -> dict:
    d = _fields(data, ("code", "reason"))
    text = _line(d.get("reason"), "취소 사유")
    return {"code": _code(intake.CANCEL_CODES, d.get("code"), text, "취소"), "reason": text}


def _payment(data) -> dict:
    d = _fields(data, ("amount", "method", "paid_on", "receipt_ref"))
    if d.get("method") not in payments.PAY_METHODS:
        raise UserError("납부 방법을 골라 주세요.")
    day = d.get("paid_on") or today_kst()
    if not isinstance(day, str) or not _date_ok(day):
        raise UserError("납부일을 날짜로 골라 주세요.")
    return {"amount": _amount(d.get("amount")), "method": d["method"], "paid_on": day,
            "receipt_ref": _line(d.get("receipt_ref"), "영수증 번호", limit=40)}


def _refund(data) -> dict:
    d = _fields(data, ("amount", "note"))
    return {"amount": _amount(d.get("amount")), "note": _line(d.get("note"), "환불 사유", required=True)}


def _note(data) -> dict:
    return {"note": _line(_fields(data, ("note",)).get("note"), "정정 요청 내용", required=True)}


_NORMALIZE = {"SCHEDULE": _schedule, "DONG": _dong, "CANCEL": _cancel, "PAYMENT": _payment, "REFUND": _refund,
              "DISPATCH_FIX": _note, "COLLECTION_FIX": _note, "PAYMENT_FIX": _note, "REFUND_FIX": _note}


def _normalize(action, data) -> dict:
    """종류별로 정해진 항목만 남긴 요청 내용. 정해지지 않은 항목이 있으면 받지 않는다(임의 자료·개인정보가 실리지 않게)."""
    if not isinstance(action, str) or action not in ACTIONS:
        raise UserError("요청 종류를 골라 주세요.")
    return _NORMALIZE[action](data)


def _precheck(action: str, data: dict, record: dict):
    """요청 PC가 가진 조회 사본으로 미리 걸러 낼 수 있는 것만 본다. 최종 판단은 원본 PC의 업무 함수가 한다."""
    status = record.get("status")
    if action == "SCHEDULE":
        if status in ("DONE", "CANCELLED"):
            raise UserError("수거 완료·취소된 접수는 예정일을 바꿀 수 없습니다.")
        if data["planned_date"] == record.get("planned_date"):
            raise UserError("지금 예정일과 같은 날짜입니다.")
    elif action == "DONG" and data["dong"] == record.get("dong"):
        raise UserError("이미 그 행정동의 접수입니다.")
    elif action in ("CANCEL", "PAYMENT") and status == "CANCELLED":
        raise UserError("이미 취소된 접수입니다.")
    elif action == "REFUND" and data["amount"] > (record.get("paid_total") or 0):
        raise UserError(f"환불 금액은 납부 확인 금액({record.get('paid_total') or 0:,}원) 이하로 적어 주세요.")


# ------------------------------------------------------------------ 권한 (세션에 적힌 값이 아니라 DB의 계정·담당 동·상대 PC 승인 상태)
def _account(con, user, roles, dong) -> dict:
    uid = (user.get("user_id") or user.get("id")) if isinstance(user, dict) else None
    u = one(con, "SELECT id, username, role, active FROM app_user WHERE id=?", (uid,)) if isinstance(uid, str) else None
    if not u or not u["active"] or u["role"] not in roles:
        raise UserError("이 업무 요청을 처리할 권한이 없습니다.")
    if u["role"] == "DONG":
        mine = {r["name"] for r in rows(con, "SELECT d.name FROM app_user_dong a JOIN dong d ON d.id=a.dong_id WHERE a.user_id=?", (uid,))}
        if not dong or dong not in mine:
            raise UserError("담당 동의 접수만 처리할 수 있습니다.")
    return u


def _covers(scope, dong) -> bool:
    return scope == "*" or (bool(dong) and scope == dong)


def _partner_scope(con, peer_id):
    """지금 승인되어 있고 이 PC의 동기화가 켜져 있을 때만 그 상대에게 허용한 범위. 아니면 None."""
    row = one(con, "SELECT p.scope FROM peer_partner p, peer_local l WHERE l.id=1 AND l.enabled=1 AND p.node_id=?", (peer_id,))
    return row["scope"] if row else None


def _authorized_original(con, peer_id, scope, rid):
    req = one(con, """SELECT r.id,r.receipt_no,r.dong,r.status,r.req_ver,p.scope AS grant_scope FROM request r
        JOIN peer_partner p ON p.node_id=? JOIN peer_local l ON l.id=1 AND l.enabled=1
        WHERE r.id=? AND r.pii_purged_at IS NULL AND (p.scope='*' OR p.scope=r.dong)
          AND (?='*' OR ?=r.dong) AND NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id)""",
               (peer_id, rid, scope, scope))
    if req and req["status"] in ("DONE", "CANCELLED") and privacy.purge_candidates(con, ids=[rid]):
        return None
    return req


def _may_read_action(con, peer_id, scope, row):
    req = _authorized_original(con, peer_id, scope, row["request_id"])
    return bool(req and _covers(row["scope"], req["dong"]) and _covers(scope, row["dong"])
                and _covers(req["grant_scope"], row["dong"]))


def _require_single_origin(con, rid):
    if peer_records.duplicate_sources(con, rid):
        raise UserError("중복 원본을 먼저 확인하고 정리한 뒤 업무 요청을 처리하세요.")


def _origin_revision(con, scope: str, rid: str):
    """원본 PC가 그 공유 범위에서 가진 접수의 현재 변경 순번. 요청 PC가 받은 사본의 revision 과 같은 좌표(peer_records)."""
    row = one(con, "SELECT seq FROM peer_record_head WHERE scope=? AND rid=?", (scope, rid))
    return row["seq"] if row else None


def _stale(con, row: dict, req: dict | None) -> str:
    """요청 PC가 본 뒤 원본이 바뀌었으면 그 이유(충돌 글), 아니면 빈 글."""
    if not req:
        return "원본 PC에 접수가 없습니다."
    if req["req_ver"] != row["base_req_ver"]:
        return "요청을 보낸 뒤 원본 접수가 수정되었습니다. 상대 PC가 최신 내용을 받은 다음 다시 요청해야 합니다."
    if _origin_revision(con, row["scope"], row["request_id"]) != row["base_revision"]:
        return "요청을 보낸 뒤 원본의 배정·수거·수납 상태가 바뀌었습니다. 상대 PC가 최신 내용을 받은 다음 다시 요청해야 합니다."
    return ""


def _mirrored(con, peer_id: str, rid: str) -> dict | None:
    permitted = one(con, """SELECT m.dong FROM peer_record_received m JOIN peer_partner p ON p.node_id=m.peer_id
        JOIN peer_local l ON l.id=1 AND l.enabled=1 WHERE m.peer_id=? AND m.rid=?
        AND julianday(p.last_ok)>=julianday('now','-30 days') AND (l.scope='*' OR l.scope=m.dong)""", (peer_id, rid))
    if permitted is None:
        return None
    try:
        return peer_records.get_received(con, peer_id, rid)
    except (KeyError, ValueError):
        return None


# ------------------------------------------------------------------ 요청 PC: 큐에 넣기 · 보내기 · 응답 받기
def _digest(command: dict) -> str:
    body = [command[k] for k in ("request_id", "action", "data", "base_revision", "base_req_ver", "actor", "created_at")]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def queue_action(con, peer_id, rid, action, data, *, actor) -> dict:
    """다른 PC가 원본인 접수에 대한 업무 요청을 큐에 넣는다. 이 PC의 자료는 아무것도 바뀌지 않는다."""
    clean = _normalize(action, data)
    with tx(con):
        if not isinstance(peer_id, str) or not isinstance(rid, str) or _partner_scope(con, peer_id) is None:
            raise UserError("동기화가 켜져 있고 승인된 상대 PC의 접수인지 확인하세요.")
        record = _mirrored(con, peer_id, rid)
        if not record:
            raise UserError("현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.")
        u = _account(con, actor, REQUEST_ROLES, record.get("dong"))
        _require_single_origin(con, rid)
        _precheck(action, clean, record)
        command = {"id": _new_id(), "request_id": rid, "action": action, "data": clean, "base_revision": record["revision"],
                   "base_req_ver": record["req_ver"], "actor": u["username"], "created_at": now()}
        if one(con, f"""SELECT 1 AS x FROM peer_action WHERE direction='out' AND peer_id=? AND request_id=? AND action=?
                        AND status IN ({_marks(_OPEN)})""", (peer_id, rid, action, *_OPEN)):
            raise UserError("같은 요청이 이미 원본 PC의 처리를 기다리고 있습니다.")
        con.execute("""INSERT INTO peer_action (direction, peer_id, id, request_id, receipt_no, dong, action, data_json, digest,
                           base_revision, base_req_ver, actor, status, created_at, updated_at)
                       VALUES ('out',?,?,?,?,?,?,?,?,?,?,?,'QUEUED',?,?)""",
                    (peer_id, command["id"], rid, record.get("receipt_no") or "", record.get("dong"), action, _json(clean), _digest(command),
                     command["base_revision"], command["base_req_ver"], command["actor"], command["created_at"], command["created_at"]))
        audit(con, "peer_action", command["id"], "QUEUE", {"action": action})
    return {"id": command["id"], "status": "QUEUED", "action": action, "request_id": rid, "base_revision": command["base_revision"]}


def _new_id() -> str:
    import uuid
    return str(uuid.uuid4())


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _command(row: dict) -> dict:
    return {"id": row["id"], "request_id": row["request_id"], "action": row["action"], "data": json.loads(row["data_json"]),
            "base_revision": row["base_revision"], "base_req_ver": row["base_req_ver"], "actor": row["actor"], "created_at": row["created_at"]}


def outbound(con, peer_id) -> list:
    """현재도 허용된 사본에 대해 새 요청을 먼저 보내고 검토 대기 중인 요청은 결과를 다시 묻는다."""
    found = rows(con, f"""WITH eligible AS (SELECT a.*,
        ROW_NUMBER() OVER (PARTITION BY a.status ORDER BY a.poll_round,a.created_at,a.id) AS turn
        FROM peer_action a
        JOIN peer_record_received m ON m.peer_id=a.peer_id AND m.rid=a.request_id
        JOIN peer_record_cursor c ON c.peer_id=m.peer_id JOIN peer_partner p ON p.node_id=m.peer_id
        JOIN peer_local l ON l.id=1 AND l.enabled=1
        WHERE a.direction='out' AND a.peer_id=? AND a.status IN ({_marks(_OPEN)}) AND {_COPY_SCOPE}
          AND julianday(p.last_ok)>=julianday('now','-30 days')
          AND NOT {_ORIGIN_CONFLICT})
        SELECT * FROM eligible ORDER BY CASE WHEN status='QUEUED' AND turn<=? THEN 0
            WHEN status='PENDING' AND turn<=? THEN 1 WHEN status='QUEUED' THEN 2 ELSE 3 END,turn
        LIMIT ?""", (peer_id, *_OPEN, MAX_COMMANDS - MAX_COMMANDS // 5, MAX_COMMANDS // 5, MAX_COMMANDS))
    return [_command(r) for r in found]


def _wire(condition):
    if not condition:
        raise ValueError("연결 PC의 업무 요청 형식이 올바르지 않습니다.")


def _wire_text(value, limit, *, empty=False) -> bool:
    return isinstance(value, str) and len(value) <= limit and (empty or bool(value.strip())) and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _wire_time(value) -> bool:
    if not _wire_text(value, 40):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _wire_id(value) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def accept_replies(con, peer_id, replies, *, complete=False, changes=()) -> int:
    """원본 PC의 응답을 보낸 요청에 반영한다. 이미 최종 상태인 요청은 다시 바꾸지 않는다. 바뀐 건수를 돌려준다.
    명시적 삭제는 해당 묶음에서, 새 범위에서 사라진 사본은 마지막 묶음에서 처리 완료 사유까지 정리한다."""
    _wire(isinstance(replies, list) and len(replies) <= MAX_COMMANDS)
    seen = set()
    for reply in replies:
        _wire(isinstance(reply, dict) and reply.keys() == _REPLY_KEYS and _wire_id(reply["id"]) and reply["id"] not in seen)
        _wire(reply["status"] in ("PENDING", *_FINAL) and _wire_text(reply["reason"], 400, empty=True))
        _wire(reply["at"] is None or _wire_time(reply["at"]))
        seen.add(reply["id"])
    changed = 0
    with tx(con):
        for reply in replies:
            final = reply["status"] in _FINAL
            changed += con.execute(f"""UPDATE peer_action SET status=?, reason=?, decided_at=?, updated_at=?
                                       WHERE direction='out' AND peer_id=? AND id=? AND status IN ({_marks(_OPEN)})
                                         AND (status<>? OR reason<>?)""",
                                   (reply["status"], reply["reason"], reply["at"] if final else None, now(), peer_id, reply["id"], *_OPEN,
                                    reply["status"], reply["reason"])).rowcount
        waiting = [reply["id"] for reply in replies if reply["status"] == "PENDING"]
        if waiting:
            next_round = con.execute("""SELECT COALESCE(MAX(poll_round),0)+1 FROM peer_action
                WHERE direction='out' AND peer_id=? AND status='PENDING'""", (peer_id,)).fetchone()[0]
            con.execute("""UPDATE peer_action SET poll_round=? WHERE direction='out' AND peer_id=? AND status='PENDING'
                AND id IN (SELECT value FROM json_each(?))""", (next_round, peer_id, _json(waiting)))
        affected = [change["id"] for change in changes]
        gone = rows(con, f"""SELECT a.id FROM peer_action a WHERE a.direction='out' AND a.peer_id=? AND (
            EXISTS (SELECT 1 FROM peer_record_cursor c WHERE c.peer_id=a.peer_id AND c.scope!='*' AND c.scope IS NOT a.dong)
            OR ((? OR a.request_id IN (SELECT value FROM json_each(?))) AND NOT EXISTS (
                SELECT 1 FROM peer_record_received m JOIN peer_record_cursor c ON c.peer_id=m.peer_id
                JOIN peer_local l ON l.id=1 AND l.enabled=1
                WHERE m.peer_id=a.peer_id AND m.rid=a.request_id AND {_COPY_SCOPE})))""", (peer_id, complete, _json(affected)))
        for row in gone:
            con.execute("DELETE FROM peer_action WHERE direction='out' AND peer_id=? AND id=?", (peer_id, row["id"]))
            audit(con, "peer_action", row["id"], "DROP")
        changed += len(gone)
    return changed


# ------------------------------------------------------------------ 원본 PC: 받기 · 결정
def _check_commands(peer_id, scope, commands):
    _wire(_wire_id(peer_id) and _wire_text(scope, 20) and scope == scope.strip())
    _wire(isinstance(commands, list) and len(commands) <= MAX_COMMANDS)
    seen = set()
    for c in commands:
        _wire(isinstance(c, dict) and c.keys() == _COMMAND_KEYS)
        _wire(_wire_id(c["id"]) and len(c["id"]) <= 64 and c["id"] not in seen and _wire_id(c["request_id"]))
        _wire(_wire_text(c["action"], 40) and isinstance(c["data"], dict) and len(_json(c["data"])) <= 4000)
        _wire(type(c["base_revision"]) is int and 0 <= c["base_revision"] <= 2**53 and type(c["base_req_ver"]) is int and 1 <= c["base_req_ver"] <= 2**53)
        _wire(_wire_text(c["actor"], 60) and _wire_time(c["created_at"]))
        seen.add(c["id"])


def _reply(row: dict) -> dict:
    return {"id": row["id"], "status": row["status"], "reason": row["reason"] or "", "at": row["decided_at"]}


def _refused(command: dict, reason: str) -> dict:
    return {"id": command["id"], "status": "REJECTED", "reason": reason, "at": now()}


def _summary(row):
    return {"id": row["id"], "status": row["status"], "reason": "", "at": row["decided_at"]}


def can_release_replies(con, peer_id, scope, replies):
    """TLS 응답 직전에 업무 결정 글의 현재 권한·상태를 다시 본다. 파기된 건에는 처리 표시만 허용한다."""
    if not isinstance(replies, list) or len(replies) > MAX_COMMANDS:
        return False
    for reply in replies:
        if (not isinstance(reply, dict) or reply.keys() != _REPLY_KEYS or not _wire_id(reply["id"])
                or not _wire_text(reply["reason"], 400, empty=True) or reply["status"] not in ("PENDING", *_FINAL)
                or (reply["at"] is not None and not _wire_time(reply["at"]))):
            return False
        if reply["status"] == "REJECTED" and reply["reason"] in (_NOT_ALLOWED, _BAD_FORMAT):
            continue
        row = one(con, "SELECT * FROM peer_action WHERE direction='in' AND peer_id=? AND id=?", (peer_id,reply["id"]))
        if row and _may_read_action(con, peer_id, scope, row):
            if _reply(row) == reply:
                continue
        if not row:
            row = one(con, "SELECT * FROM peer_action_receipt WHERE peer_id=? AND id=?", (peer_id,reply["id"]))
        if not row or row["status"] not in _FINAL or _summary(row) != reply:
            return False
    return True


def handle_incoming(con, peer_id, scope, commands) -> list:
    """상대 PC가 보낸 요청을 검토 큐에 넣고 요청마다 지금 상태를 돌려준다. 업무 표는 건드리지 않는다.
    scope 는 이 PC가 그 상대에게 실제로 허용한 범위("*" 또는 동 이름). 형식이 틀린 묶음은 ValueError(아무것도 저장하지 않음)."""
    _check_commands(peer_id, scope, commands)
    replies = []
    with tx(con):
        for command in commands:
            known = one(con, "SELECT * FROM peer_action WHERE direction='in' AND id=?", (command["id"],))
            if known:
                replies.append(_repeat(con, peer_id, scope, known, command))
                continue
            retired = one(con, "SELECT * FROM peer_action_receipt WHERE peer_id=? AND id=?", (peer_id,command["id"]))
            if retired:
                replies.append(_summary(retired) if retired["digest"] == _digest(command) else _refused(command, _NOT_ALLOWED))
                continue
            try:
                same = command["action"] in ACTIONS and _normalize(command["action"], command["data"]) == command["data"]
            except UserError:
                same = False
            if not same:
                replies.append(_refused(command, _BAD_FORMAT))
                continue
            req = _authorized_original(con, peer_id, scope, command["request_id"])
            if not req:
                replies.append(_refused(command, _NOT_ALLOWED))   # 없는 접수와 범위 밖 접수를 같은 글로(있는지 알려 주지 않음)
                continue
            if peer_records.duplicate_sources(con, req["id"]):
                replies.append(_refused(command, _NOT_ALLOWED))
                continue
            row = {"request_id": req["id"], "scope": scope, "base_revision": command["base_revision"], "base_req_ver": command["base_req_ver"]}
            conflict = _stale(con, row, req) if ACTIONS[command["action"]]["auto"] else ""
            at = now()
            con.execute("""INSERT INTO peer_action (direction, peer_id, id, request_id, receipt_no, dong, scope, action, data_json, digest,
                               base_revision, base_req_ver, actor, status, reason, created_at, updated_at, decided_at)
                           VALUES ('in',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (peer_id, command["id"], req["id"], req["receipt_no"], req["dong"], scope, command["action"], _json(command["data"]),
                         _digest(command), command["base_revision"], command["base_req_ver"], command["actor"],
                         "CONFLICT" if conflict else "PENDING", conflict, command["created_at"], at, at if conflict else None))
            audit(con, "peer_action", command["id"], "CONFLICT" if conflict else "RECEIVE", {"action": command["action"], "request": req["id"]})
            replies.append({"id": command["id"], "status": "CONFLICT" if conflict else "PENDING", "reason": conflict, "at": at if conflict else None})
    return replies


def _repeat(con, peer_id: str, scope: str, known: dict, command: dict) -> dict:
    """이미 받은 번호의 요청. 같은 내용이면 지금 상태만 알려 주고, 다른 내용이면 처음 원문을 둔 채 새 원문을 따로 보존해 충돌로 표시한다."""
    if known["peer_id"] != peer_id or known["request_id"] != command["request_id"]:
        return _refused(command, _NOT_ALLOWED)
    same = known["digest"] == _digest(command)
    if not _may_read_action(con, peer_id, scope, known):
        return _summary(known) if same and known["status"] in _FINAL else _refused(command, _NOT_ALLOWED)
    if same:
        return _reply(known)
    try:
        if _normalize(command["action"], command["data"]) != command["data"]:
            return _refused(command, _BAD_FORMAT)
    except UserError:
        return _refused(command, _BAD_FORMAT)
    if not known["conflict_json"]:
        note = "같은 요청 번호로 다른 내용이 다시 도착했습니다. 처음 받은 내용과 다시 온 내용을 모두 보존했습니다."
        pending = known["status"] == "PENDING"
        con.execute("""UPDATE peer_action SET conflict_json=?, status=?, reason=?, decided_at=?, updated_at=? WHERE direction='in' AND peer_id=? AND id=?""",
                    (_json({k: command[k] for k in ("request_id", "action", "data", "base_revision", "base_req_ver", "actor", "created_at")}),
                     "CONFLICT" if pending else known["status"], note if pending else known["reason"],
                     now() if pending else known["decided_at"], now(), peer_id, known["id"]))
        audit(con, "peer_action", known["id"], "DUPLICATE", {"action": known["action"], "request": known["request_id"]})
        known = one(con, "SELECT * FROM peer_action WHERE direction='in' AND peer_id=? AND id=?", (peer_id, known["id"]))
    return _reply(known)


def _apply(con, row: dict, req: dict, data: dict, note: str) -> dict:
    """승인된 요청을 기존 업무 함수로 반영한다(버전 보존·마감 뒤 표시·환불 결재선 등은 그 함수들이 그대로 한다)."""
    rid, action = row["request_id"], row["action"]
    if action == "SCHEDULE":
        res = intake.reschedule_requests(con, [rid], data["planned_date"], data["code"], data["text"])
        return {"changed": res["changed"], "warnings": res["warnings"]}
    if action == "DONG":
        return {"changed": intake.set_requests_dong(con, [rid], data["dong"], data["reason"])["changed"]}
    if action == "CANCEL":
        res = intake.cancel_request(con, rid, data["reason"], data["code"], req_ver=req["req_ver"])
        return {"field_notice_needed": res["field_notice_needed"], "refund_needed": res["refund_needed"]}
    if action == "PAYMENT":
        ps = payments.add_payment(con, rid, {"amount": data["amount"], "method": data["method"], "paid_on": data["paid_on"],
                                              "receipt_ref": data["receipt_ref"], "note": "동간 업무 요청",
                                              "reason": note or "동간 업무 요청 승인"})
        return {"paid": ps["paid"], "pay_status": ps["status"]}
    if action == "REFUND":   # 신청만 만든다. 결재(신청자와 다른 팀장·관리자)와 지급 기록은 기존 환불 화면에서
        return {"refund_case": finance.request_refund(con, {"request_id": rid, "cause": "MANUAL", "amount": data["amount"], "note": data["note"]})}
    raise UserError("자동으로 반영할 수 없는 요청입니다.")


def decide(con, action_id, user, approve, reason) -> dict:
    """받은 요청을 승인·반려한다(원본 PC). 승인 직전에 같은 트랜잭션에서 다시 확인한다:
    사용자 역할·담당 동(DB) → 요청을 보낸 PC가 아직 승인된 상대이고 접수가 그 허용 범위 안인지 → 원본이 요청 뒤에 바뀌지 않았는지.
    바뀌었으면 반영하지 않고 CONFLICT 로 기록해 그 상태를 돌려준다. 반영 중 업무 오류가 나면 요청은 검토 대기로 남는다."""
    if type(approve) is not bool:
        raise UserError("승인 또는 반려를 골라 주세요.")
    note = _line(reason, "사유")
    if not approve and not note:
        raise UserError("반려 사유를 적어 주세요.")
    with tx(con):
        row = one(con, "SELECT * FROM peer_action WHERE direction='in' AND id=?", (action_id,)) if isinstance(action_id, str) else None
        if not row:
            raise UserError("처리할 업무 요청을 찾을 수 없습니다.")
        spec = ACTIONS[row["action"]]
        req = one(con, "SELECT id, dong, req_ver FROM request WHERE id=?", (row["request_id"],))
        u = _account(con, user, spec["roles"], req["dong"] if req else None)
        if u["role"] == "DONG" and row["dong"] != req["dong"]:
            _account(con, user, spec["roles"], row["dong"])
        if row["status"] != "PENDING":
            raise UserError("이미 처리가 끝난 요청입니다." if row["status"] != "CONFLICT" else
                            "충돌로 표시된 요청입니다. 필요한 내용은 접수 화면에서 직접 처리하고, 상대 PC는 최신 내용으로 다시 요청해야 합니다.")
        status, result, applied = "REJECTED", None, False
        if approve:
            if not _may_read_action(con, row["peer_id"], row["scope"], row):
                raise UserError("요청을 보낸 PC의 연결·공유 범위가 바뀌어 승인할 수 없습니다. 반려하거나 연결 설정을 확인하세요.")
            _require_single_origin(con, row["request_id"])
            conflict = _stale(con, row, req) if spec["auto"] else ""
            if conflict:
                status, note = "CONFLICT", conflict
            else:
                status = "APPROVED"
                if spec["auto"]:
                    result, applied = _apply(con, row, req, json.loads(row["data_json"]), note), True
        at = now()
        stored = {k: v for k, v in (result or {}).items() if k != "warnings"}
        con.execute("""UPDATE peer_action SET status=?, reason=?, result_json=?, decided_at=?, decided_by=?, updated_at=?
                       WHERE direction='in' AND peer_id=? AND id=? AND status='PENDING'""",
                    (status, note, _json(stored) if result is not None else None, at, u["username"], at, row["peer_id"], row["id"]))
        audit(con, "peer_action", row["id"], {"APPROVED": "APPROVE", "REJECTED": "REJECT", "CONFLICT": "CONFLICT"}[status],
              {"action": row["action"], "request": row["request_id"], **({"reason": note} if note and status != "CONFLICT" else {})})
    return {"id": row["id"], "status": status, "applied": applied, "manual": status == "APPROVED" and not spec["auto"],
            "reason": note, "result": result}


# ------------------------------------------------------------------ 화면용 목록
def list_actions(con, dong=None) -> list:
    """보낸 요청(out)과 받은 요청(in). dong 을 주면 그 동의 접수만(받은 요청은 원본 접수의 현재 동 기준).
    보낸 요청은 지금 그 상대에게서 받은 사본이 있는 접수만 보여 준다. 받은 요청에는 원본의 현재 값(current)과 요청 뒤 변경 여부(stale)를 붙인다."""
    found = rows(con, f"""SELECT a.*, p.label AS peer_label, r.id AS cur_id, r.dong AS cur_dong, r.planned_date AS cur_date, r.status AS cur_status,
                                r.req_ver AS cur_ver, r.paid_total AS cur_paid, r.pay_status AS cur_pay,
                                {_ORIGIN_CONFLICT} AS origin_conflict
                         FROM peer_action a JOIN peer_partner p ON p.node_id=a.peer_id
                         JOIN peer_local l ON l.id=1 AND l.enabled=1
                         LEFT JOIN request r ON a.direction='in' AND r.id=a.request_id
                         LEFT JOIN peer_record_received m ON a.direction='out' AND m.rid=a.request_id AND m.peer_id=a.peer_id
                         LEFT JOIN peer_record_cursor c ON c.peer_id=m.peer_id
                         WHERE ((r.id IS NOT NULL AND r.pii_purged_at IS NULL AND (a.scope='*' OR a.scope=r.dong)
                                 AND (p.scope='*' OR (p.scope=r.dong AND p.scope=a.dong))
                                 AND NOT EXISTS(SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id))
                             OR (m.rid IS NOT NULL AND {_COPY_SCOPE}
                                 AND julianday(p.last_ok)>=julianday('now','-30 days')))
                           AND (? IS NULL OR (a.dong=? AND COALESCE(r.dong,m.dong)=?))
                         ORDER BY CASE WHEN a.direction='in' AND a.status='PENDING' THEN 0
                             WHEN a.status IN ('PENDING','QUEUED') THEN 1 ELSE 2 END,
                             CASE WHEN a.status IN ('PENDING','QUEUED') THEN a.created_at END,
                             a.updated_at DESC, a.id LIMIT ?""", (dong, dong, dong, LIST_LIMIT))
    due = {r["cur_id"] for r in found if r["cur_status"] in ("DONE", "CANCELLED")}
    expired = {r["id"] for r in privacy.purge_candidates(con, ids=due)} if due else set()
    out = []
    for r in found:
        if r["cur_id"] in expired:
            continue
        incoming = r["direction"] == "in"
        spec = ACTIONS.get(r["action"], {"label": r["action"], "auto": False, "roles": frozenset()})
        req = {"req_ver": r["cur_ver"]} if r["cur_id"] else None
        out.append({
            "id": r["id"], "peer_id": r["peer_id"], "peer_label": r["peer_label"], "direction": r["direction"], "request_id": r["request_id"], "receipt_no": r["receipt_no"],
            "dong": r["cur_dong"] if incoming and r["cur_id"] else r["dong"], "action": r["action"], "label": spec["label"], "auto": spec["auto"],
            "roles": sorted(spec["roles"]), "data": json.loads(r["data_json"]), "actor": r["actor"], "status": r["status"],
            "origin_conflict": bool(r["origin_conflict"]),
            "base_revision": r["base_revision"], "base_req_ver": r["base_req_ver"], "reason": r["reason"],
            "conflict": json.loads(r["conflict_json"]) if r["conflict_json"] else None,
            "result": json.loads(r["result_json"]) if r["result_json"] else None,
            "created_at": r["created_at"], "updated_at": r["updated_at"], "decided_at": r["decided_at"], "decided_by": r["decided_by"],
            "current": ({"status": r["cur_status"], "planned_date": r["cur_date"], "dong": r["cur_dong"], "req_ver": r["cur_ver"],
                         "paid_total": r["cur_paid"], "pay_status": r["cur_pay"]} if incoming and r["cur_id"] else None),
            "stale": bool(incoming and r["status"] == "PENDING" and spec["auto"] and _stale(con, r, req)),
        })
    return out
