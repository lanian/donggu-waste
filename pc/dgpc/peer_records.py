"""PC 원본 접수의 동별 변경 전송과 출처별 조회 사본.

변경 색인에는 접수 ID·공유 동·순번만 둔다. 한 동에서 같은 접수가 여러 번 바뀌면
마지막 순번만 남는다. 전송 때 현재 관할과 파기 여부를 한 읽기 트랜잭션에서 확인한다.
수신 사본은 원본 업무 표와 연결하지 않는다.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import hmac
import json
import re
import secrets

from dgpc import core, derive


MAX_CHANGES = 50
MAX_BATCH_BYTES = 1024 * 1024
MAX_SEQUENCE = 2**53 - 1
_IDENTIFIER = re.compile(r"[-a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_REFUND_STATES = ("DRAFT", "REQUESTED", "APPROVED", "REJECTED", "PAID", "VOID")
_PAY_STATES = ("NONE", "AMOUNT_PENDING", "PAID_AMOUNT_PENDING", "UNPAID", "UNDERPAID", "PAID",
               "OVERPAID_REVIEW", "REFUND_NEEDED", "OVERREFUNDED_REVIEW", "EXEMPT")
_REQUEST_FIELDS = (
    "id", "receipt_no", "levy_no", "req_ver", "dong", "name", "phone", "address", "status", "channel",
    "planned_date", "appt_start", "appt_end", "received_at", "updated_at", "completed_at", "cancelled_at", "pii_purged_at",
)
_ITEM_FIELDS = ("line_id", "kind", "name", "spec", "unit", "unit_label", "fee_rate_id", "price",
                "qty_received", "qty_confirmed", "qty_collected")
_RECORD_FIELDS = frozenset(_REQUEST_FIELDS) | {
    "dong_id", "dong_code", "crew_id", "crew_name", "fee_final", "levied", "paid_total", "pay_status", "items", "refunds",
}


def setup_schema(con):
    """store 이전 트랜잭션 안에서 전송 색인·수신 표를 만들고 기존 접수를 등록한다."""
    con.execute("""CREATE TABLE IF NOT EXISTS peer_record_head (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, rid TEXT NOT NULL, UNIQUE(scope,rid))""")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_record_head_scope ON peer_record_head(scope,seq)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_record_head_rid ON peer_record_head(rid)")
    con.execute("""CREATE VIEW IF NOT EXISTS peer_record_audience AS
        SELECT '*' AS scope, id AS rid FROM request UNION ALL
        SELECT dong, id FROM request WHERE dong NOT IN ('','*')""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_record_cursor (
        peer_id TEXT PRIMARY KEY, scope TEXT NOT NULL, seq INTEGER NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_record_received (
        peer_id TEXT NOT NULL REFERENCES peer_record_cursor(peer_id) ON DELETE CASCADE, rid TEXT NOT NULL,
        seq INTEGER NOT NULL, dong TEXT, received_at TEXT NOT NULL, record_json TEXT NOT NULL, lineage TEXT NOT NULL,
        PRIMARY KEY(peer_id,rid))""")
    con.execute("CREATE TABLE IF NOT EXISTS peer_record_seed (id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL)")
    if not con.execute("SELECT 1 FROM peer_record_seed WHERE id=1").fetchone():
        # 도입 전 DB와 그 백업에도 같은 PC 개인키가 있다. 용도를 분리한 파생키로 기존 접수의 연속성을 보존한다.
        signing = con.execute("SELECT pem FROM pc_key WHERE name='sign'").fetchone()
        seed = (hmac.digest(signing[0], b"dg/existing-pc/record-purge-kdf/v1", "sha256")
                if signing and isinstance(signing[0], bytes) and signing[0].startswith(b"-----BEGIN PRIVATE KEY-----")
                else secrets.token_bytes(32))
        con.execute("INSERT INTO peer_record_seed VALUES(1,?)", (seed,))
    con.execute("""CREATE TABLE IF NOT EXISTS peer_record_birth (
        rid TEXT PRIMARY KEY REFERENCES request(id) ON DELETE CASCADE, nonce BLOB NOT NULL)""")
    # 이후 생성한 원본은 별도 난수를 가진다. 같은 DB에서 갈라진 두 PC가 동일 휴대폰 파일을 새로 받는 경우도 구분한다.
    con.execute("""CREATE TRIGGER IF NOT EXISTS peer_record_new_origin AFTER INSERT ON request BEGIN
        INSERT INTO peer_record_birth(rid,nonce) VALUES(NEW.id, randomblob(32)) ON CONFLICT(rid) DO NOTHING;
        END""")
    con.execute("CREATE TABLE IF NOT EXISTS peer_record_seen (witness TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE IF NOT EXISTS peer_record_suppressed (lineage TEXT PRIMARY KEY)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_record_received_dong ON peer_record_received(dong,received_at DESC,peer_id,rid)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_record_received_order ON peer_record_received(received_at DESC,peer_id,rid)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_peer_record_received_rid ON peer_record_received(rid,peer_id)")
    con.execute("""CREATE INDEX IF NOT EXISTS ix_peer_record_received_plan
        ON peer_record_received(json_extract(record_json,'$.planned_date'),rid)""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_record_retired (
        rid TEXT PRIMARY KEY REFERENCES request(id) ON DELETE CASCADE, keep_peer TEXT NOT NULL, retired_at TEXT NOT NULL)""")
    con.execute("""CREATE VIEW IF NOT EXISTS peer_record_origin AS
        SELECT r.id AS rid, 'local' AS peer_id, r.dong, r.planned_date FROM request r
        WHERE NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id)
        UNION ALL SELECT rid,peer_id,dong,json_extract(record_json,'$.planned_date') FROM peer_record_received""")
    con.execute("""INSERT INTO peer_record_head(scope,rid) SELECT scope,rid FROM peer_record_audience WHERE 1
        ON CONFLICT(scope,rid) DO NOTHING""")

    def mark(name, event, table, selector, *, when="", reopen=False):
        condition = " WHEN " + when if when else ""
        # 정리한 원본의 업무 내용이 다시 바뀌면 이전 확인은 효력이 없다. 같은 트랜잭션에서 다시 공유한다.
        invalidate = (f"""DELETE FROM peer_record_retired WHERE rid IN (SELECT rid FROM peer_record_audience WHERE {selector})
            AND EXISTS (SELECT 1 FROM request r WHERE r.id=peer_record_retired.rid AND r.pii_purged_at IS NULL);"""
                      if reopen else "")
        con.execute(f"""CREATE TRIGGER IF NOT EXISTS peer_mark_{name} {event} ON {table}{condition} BEGIN
            INSERT INTO peer_record_head(scope,rid) SELECT scope,rid FROM peer_record_audience WHERE {selector}
            ON CONFLICT(scope,rid) DO UPDATE SET seq=excluded.seq;
            {invalidate}
        END""")

    mark("created", "AFTER INSERT", "request", "rid=NEW.id")
    columns = [r[1] for r in con.execute("PRAGMA table_info(request)")]
    changed = " OR ".join(f'OLD."{k}" IS NOT NEW."{k}"' for k in columns)
    mark("changed", "AFTER UPDATE", "request", "rid=NEW.id", when=changed, reopen=True)
    mark("deleted", "BEFORE DELETE", "request", "rid=OLD.id")
    # 이전 관할에는 건의 ID만 남긴다. 이후 새 관할에서 일어나는 변경은 이전 관할 순번을 건드리지 않는다.
    con.execute("""CREATE TRIGGER IF NOT EXISTS peer_mark_left_dong AFTER UPDATE OF dong ON request
        WHEN OLD.dong NOT IN ('','*') AND OLD.dong IS NOT NEW.dong BEGIN
        INSERT INTO peer_record_head(scope,rid) VALUES(OLD.dong,OLD.id)
        ON CONFLICT(scope,rid) DO UPDATE SET seq=excluded.seq;
        END""")
    for table in ("request_item", "result_event", "item_link", "payment", "refund_case", "active_assignment",
                  "numbered_label", "numbered_label_allocation"):
        # 번호 원장은 전송하지 않는다. 이미 정리한 접수에 사용 근거가 생기거나 바뀔 때만 다시 확인한다.
        guard = " AND rid IN (SELECT rid FROM peer_record_retired)" if table.startswith("numbered_label") else ""
        mark(table + "_ins", "AFTER INSERT", table, "rid=NEW.request_id" + guard, reopen=True)
        mark(table + "_upd", "AFTER UPDATE", table, "rid IN (OLD.request_id, NEW.request_id)" + guard, reopen=True)
        mark(table + "_del", "AFTER DELETE", table, "rid=OLD.request_id" + guard, reopen=True)
    mark("crew_name", "AFTER UPDATE OF name", "crew",
         "rid IN (SELECT a.request_id FROM active_assignment a JOIN assignment_batch b ON b.id=a.batch_id WHERE b.crew_id=NEW.id)",
         when="NEW.name IS NOT OLD.name")
    mark("batch_crew", "AFTER UPDATE OF crew_id", "assignment_batch",
         "rid IN (SELECT request_id FROM active_assignment WHERE batch_id=NEW.id)", when="NEW.crew_id IS NOT OLD.crew_id")
    mark("dong_registered", "AFTER INSERT", "dong", "rid IN (SELECT id FROM request WHERE dong=NEW.name)")
    mark("dong_removed", "AFTER DELETE", "dong", "rid IN (SELECT id FROM request WHERE dong=OLD.name)")
    mark("dong_renamed", "AFTER UPDATE OF name", "dong",
         "rid IN (SELECT id FROM request WHERE dong IN (OLD.name, NEW.name))", when="NEW.name IS NOT OLD.name")
    mark("dong_code", "AFTER UPDATE OF code", "dong",
         "rid IN (SELECT id FROM request WHERE dong=NEW.name)", when="NEW.code IS NOT OLD.code")


@contextmanager
def _atomic(con):
    # 저장점은 단독 호출과 기존 읽기/쓰기 트랜잭션 안에서 모두 동작한다.
    con.execute("SAVEPOINT peer_record_batch")
    try:
        yield
        con.execute("RELEASE peer_record_batch")
    except BaseException:
        con.execute("ROLLBACK TO peer_record_batch")
        con.execute("RELEASE peer_record_batch")
        raise


def _require(condition, message="연결 PC의 접수 자료 형식이 올바르지 않습니다."):
    if not condition:
        raise ValueError(message)


def _integer(value, low=0, high=MAX_SEQUENCE):
    return type(value) is int and low <= value <= high


def _text(value, limit=MAX_BATCH_BYTES, *, empty=False):
    return isinstance(value, str) and len(value) <= limit and (empty or bool(value.strip())) and "\x00" not in value


def _id(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _peer_id(value):
    return _id(value) and value != "local"


def _scope(scope):
    _require(_text(scope, 20) and scope == scope.strip(), "공유할 행정동을 확인해 주세요.")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _size(value):
    try:
        return len(_json(value).encode("utf-8"))
    except (UnicodeError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("연결 PC의 자료를 읽을 수 없습니다.") from exc


def _proof(con, secret, rid, receipt_no):
    # 이 원본의 암호화 DB와 백업만 가진 비밀에서 접수마다 다른 파기 증명을 만든다.
    birth = con.execute("SELECT nonce FROM peer_record_birth WHERE rid=?", (rid,)).fetchone()
    data = b"dg/record-purge/v1\x00" + _json([rid, receipt_no, birth[0].hex() if birth else ""]).encode("utf-8")
    return hmac.digest(secret, data, "sha256").hex()


def _lineage(rid, proof):
    return hashlib.sha256(b"dg/record-commit/v1\x00" + rid.encode("ascii") + b"\x00" + bytes.fromhex(proof)).hexdigest()


def _witness(peer, rid, lineage):
    return hashlib.sha256(b"dg/record-seen/v1\x00" + _json([peer, rid, lineage]).encode("utf-8")).hexdigest()


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _timestamp(value):
    if not _text(value, 64):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _check_item(item):
    _require(isinstance(item, dict) and item.keys() == set(_ITEM_FIELDS))
    _require(_text(item["line_id"], 512) and item["kind"] in ("RECEIVED", "FIELD") and _text(item["name"]))
    _require(_text(item["spec"], empty=True) and _text(item["unit_label"]))
    for key in ("unit", "fee_rate_id"):
        _require(item[key] is None or _text(item[key], 512, empty=True))
    _require(item["price"] is None or _integer(item["price"]))
    for key in ("qty_received", "qty_confirmed", "qty_collected"):
        _require(_integer(item[key], 0, 9999))
    _require(item["qty_collected"] <= item["qty_confirmed"])


def _check_record(record, rid, scope):
    _require(isinstance(record, dict) and record.keys() == _RECORD_FIELDS and record["id"] == rid)
    _require(scope == "*" or record["dong"] == scope, "허용한 행정동 밖의 접수가 포함되어 있습니다.")
    _require(record["pii_purged_at"] is None and _integer(record["req_ver"], 1))
    for key in ("receipt_no", "name", "address", "channel"):
        _require(_text(record[key]))
    _require(isinstance(record["phone"], str) and re.fullmatch(r"0[0-9]{8,10}", record["phone"]) is not None)
    for key in ("levy_no", "dong", "dong_code", "dong_id", "crew_id", "crew_name"):
        _require(record[key] is None or _text(record[key], empty=True))
    _require(isinstance(record["status"], str) and record["status"] in core.LABELS["status"] and record["pay_status"] in _PAY_STATES)
    _require(_timestamp(record["received_at"]) and _timestamp(record["updated_at"]))
    for key in ("completed_at", "cancelled_at"):
        _require(record[key] is None or _timestamp(record[key]))
    _require(record["planned_date"] is None or core._date_ok(record["planned_date"]))
    for key in ("appt_start", "appt_end"):
        _require(record[key] is None or (isinstance(record[key], str) and re.fullmatch(r"\d\d:\d\d", record[key])))
    for key in ("fee_final", "levied"):
        _require(record[key] is None or _integer(record[key]))
    _require(_integer(record["paid_total"], -MAX_SEQUENCE))
    _require(isinstance(record["items"], list) and len(record["items"]) <= MAX_BATCH_BYTES // 128)
    line_ids = set()
    for item in record["items"]:
        _check_item(item)
        _require(item["line_id"] not in line_ids)
        line_ids.add(item["line_id"])
    refunds = record["refunds"]
    _require(isinstance(refunds, list) and len(refunds) <= len(_REFUND_STATES))
    statuses = set()
    for row in refunds:
        _require(isinstance(row, dict) and row.keys() == {"status", "amount", "count"})
        _require(row["status"] in _REFUND_STATES and row["status"] not in statuses)
        _require(_integer(row["count"], 1) and _integer(row["amount"], 1))
        statuses.add(row["status"])


def _snapshot(con, rid, scope):
    # 관할과 파기 여부는 이름·주소와 품목을 읽기 전에 적용한다.
    fields = ", ".join("r." + k for k in _REQUEST_FIELDS)
    row = core.one(con, f"""SELECT {fields}, d.id AS dong_id,d.code AS dong_code,c.id AS crew_id,c.name AS crew_name,
            r.reduction_code,r.reduction_rate,r.reduction_round_unit FROM request r
        LEFT JOIN dong d ON d.name=r.dong LEFT JOIN active_assignment a ON a.request_id=r.id
        LEFT JOIN assignment_batch b ON b.id=a.batch_id LEFT JOIN crew c ON c.id=b.crew_id
        WHERE r.id=? AND r.pii_purged_at IS NULL AND (?='*' OR r.dong=?)
        AND NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id)""", (rid, scope, scope))
    if row is None:
        return None
    pre = derive.prefetch(con, [rid], ("items", "events", "links", "payments", "partial"))
    state = derive.derive(con, row, pre)
    final = state["fee"]["final"]
    payment = derive.payment_core(row, final, pre["payments"][rid], pre["partial"][rid], state=state)
    record = {k: row[k] for k in (*_REQUEST_FIELDS, "dong_id", "dong_code", "crew_id", "crew_name")}
    record.update(fee_final=final, levied=payment["levied"], paid_total=payment["paid"], pay_status=payment["status"])
    record["items"] = [{k: line[k] for k in _ITEM_FIELDS} for line in state["lines"]]
    record["refunds"] = core.rows(con, f"""SELECT status, COUNT(*) AS count, SUM(amount) AS amount FROM {derive.REFUND_LEDGER}
        WHERE request_id=? GROUP BY status ORDER BY status""", (rid,))
    return record


def export_changes(con, peer_id: str, scope: str, after: int, *, limit=MAX_CHANGES) -> dict:
    """검증된 상대의 현재 공유 범위를 받는다. 이후 읽기·재전송은 저장 상태를 바꾸지 않는다."""
    _require(_peer_id(peer_id))
    _scope(scope)
    _require(_integer(after) and _integer(limit, 1, MAX_CHANGES))
    with _atomic(con):
        latest = con.execute("SELECT COALESCE(MAX(seq),0) FROM peer_record_head WHERE scope=?", (scope,)).fetchone()[0]
        _require(after <= latest, "상대가 받은 순번이 원본보다 큽니다. 두 PC의 복원·연결 상태를 확인해 주세요.")
        heads = con.execute("""SELECT seq,rid FROM peer_record_head WHERE scope=? AND seq>?
            ORDER BY seq LIMIT ?""", (scope, after, limit + 1)).fetchall()
        secret = con.execute("SELECT secret FROM peer_record_seed WHERE id=1").fetchone()[0]
        changes = []
        used = _size({"after": after, "upto": MAX_SEQUENCE, "changes": [], "more": False})
        for seq, rid in heads[:limit]:
            _require(_integer(seq, 1) and _id(rid))
            record = _snapshot(con, rid, scope)
            change = {"seq": seq, "id": rid, "op": "delete"}
            if record is not None:
                change.update(op="upsert", record=record, lineage=_lineage(rid, _proof(con, secret, rid, record["receipt_no"])))
            else:
                purged = con.execute("""SELECT receipt_no FROM request r WHERE id=? AND pii_purged_at IS NOT NULL
                    AND (?='*' OR dong=?) AND NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id)""",
                    (rid,scope,scope)).fetchone()
                if purged:
                    change.update(op="purge", proof=_proof(con, secret, rid, purged[0]))
            used += _size(change) + bool(changes)
            if used > MAX_BATCH_BYTES:
                _require(changes, "접수 한 건이 PC 간 전송 크기를 넘습니다. 원본 PC에서 접수 내용을 확인해 주세요.")
                break
            if record is not None:
                _check_record(record, rid, scope)
            changes.append(change)
        return {"after": after, "upto": changes[-1]["seq"] if changes else after,
                "changes": changes, "more": len(heads) > len(changes)}


def _check_batch(batch, scope):
    _require(isinstance(batch, dict) and batch.keys() == {"after", "upto", "changes", "more"})
    after, upto = batch["after"], batch["upto"]
    _require(_integer(after) and _integer(upto, after) and type(batch["more"]) is bool)
    changes = batch["changes"]
    _require(isinstance(changes, list) and len(changes) <= MAX_CHANGES)
    prev, ids = after, set()
    for change in changes:
        _require(isinstance(change, dict) and change.get("op") in ("delete", "upsert", "purge"))
        keys = {"seq", "id", "op"}
        if change["op"] == "upsert":
            keys.update(("record", "lineage"))
            _require(_digest(change.get("lineage")))
        if change["op"] == "purge":
            keys.add("proof")
            _require(_digest(change.get("proof")))
        _require(change.keys() == keys and _integer(change["seq"], prev + 1, upto))
        rid = change["id"]
        _require(_id(rid) and rid not in ids)
        ids.add(rid)
        if change["op"] == "upsert":
            _check_record(change["record"], rid, scope)
        prev = change["seq"]
    _require(prev == upto and (changes or not batch["more"]))
    _require(_size(batch) <= MAX_BATCH_BYTES, "연결 PC의 접수 묶음이 너무 큽니다.")


def apply_changes(con, peer_id: str, scope: str, batch: dict) -> int:
    """전체 묶음과 수신 순번을 함께 저장한다. 재전송은 이미 받은 순번을 응답한다."""
    _require(_peer_id(peer_id))
    _scope(scope)
    _check_batch(batch, scope)
    with _atomic(con):
        # 읽기보다 먼저 쓰기 잠금을 얻어 동시에 도착한 두 묶음이 같은 순번을 읽지 않게 한다.
        con.execute("""INSERT INTO peer_record_cursor(peer_id,scope,seq) VALUES(?,?,0)
            ON CONFLICT(peer_id) DO NOTHING""", (peer_id, scope))
        stored_scope, current = con.execute("SELECT scope,seq FROM peer_record_cursor WHERE peer_id=?", (peer_id,)).fetchone()
        _require(stored_scope == scope, "PC 공유 동이 변경되었습니다. 기존 수신 자료와 순번을 먼저 정리해 주세요.")
        if batch["upto"] <= current:
            return current
        _require(batch["after"] == current, "접수 묶음의 시작 순번이 다릅니다. 마지막 수신 순번부터 다시 받아 주세요.")
        for change in batch["changes"]:
            rid = change["id"]
            if change["op"] == "delete":
                con.execute("DELETE FROM peer_record_received WHERE peer_id=? AND rid=?", (peer_id, rid))
            elif change["op"] == "purge":
                lineage = _lineage(rid, change["proof"])
                seen = con.execute("SELECT 1 FROM peer_record_seen WHERE witness=?", (_witness(peer_id, rid, lineage),)).fetchone()
                if seen:
                    con.execute("INSERT INTO peer_record_suppressed VALUES(?) ON CONFLICT(lineage) DO NOTHING", (lineage,))
                    con.execute("DELETE FROM peer_record_received WHERE rid=? AND lineage=?", (rid, lineage))
                else:
                    # 첫 연결에서 이미 파기된 접수를 만나면 순번만 확인한다. 기존 사본과 증명이 다르면 보존한다.
                    stored = con.execute("SELECT 1 FROM peer_record_received WHERE peer_id=? AND rid=?", (peer_id,rid)).fetchone()
                    _require(not stored, "원본의 파기 증명이 기존 접수와 다릅니다.")
            else:
                rec, lineage = change["record"], change["lineage"]
                if con.execute("SELECT 1 FROM peer_record_suppressed WHERE lineage=?", (lineage,)).fetchone():
                    continue
                con.execute("INSERT INTO peer_record_seen VALUES(?) ON CONFLICT(witness) DO NOTHING", (_witness(peer_id,rid,lineage),))
                saved = con.execute("""INSERT INTO peer_record_received(peer_id,rid,seq,dong,received_at,record_json,lineage)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(peer_id,rid) DO UPDATE SET seq=excluded.seq, dong=excluded.dong,
                    received_at=excluded.received_at, record_json=excluded.record_json
                    WHERE excluded.lineage=peer_record_received.lineage AND
                    json_extract(excluded.record_json,'$.req_ver')>=json_extract(peer_record_received.record_json,'$.req_ver')""",
                    (peer_id, rid, change["seq"], rec["dong"], rec["received_at"], _json(rec), lineage))
                _require(saved.rowcount == 1, "이미 받은 원본 지문 또는 접수의 수정 버전이 맞지 않습니다.")
        con.execute("UPDATE peer_record_cursor SET seq=? WHERE peer_id=?", (batch["upto"], peer_id))
        return batch["upto"]


def received_cursor(con, peer_id: str) -> int:
    _require(_peer_id(peer_id))
    row = con.execute("SELECT seq FROM peer_record_cursor WHERE peer_id=?", (peer_id,)).fetchone()
    return row[0] if row else 0


def clear_peer(con, peer_id: str):
    """등록 해제·관할 변경 때 해당 출처의 사본과 수신 순번을 한 번에 지운다."""
    _require(_peer_id(peer_id))
    with _atomic(con):
        con.execute("DELETE FROM peer_record_received WHERE peer_id=?", (peer_id,))
        con.execute("DELETE FROM peer_record_cursor WHERE peer_id=?", (peer_id,))


_STAGE = {"RECEIVED": 0, "ASSIGNED": 1, "IN_PROGRESS": 2, "NOT_COLLECTED": 3, "ON_HOLD": 3, "PARTIAL": 3, "DONE": 4, "CANCELLED": 4}


def _covers(kept, lost) -> bool:
    """남는 접수(kept)에 지우려는 사본(lost)의 내용이 모두 있는지. 배정·수거·납부는 접수 버전을 올리지 않으므로 함께 견준다."""
    def refunded(record):
        return sum(x["amount"] for x in record["refunds"] if x["status"] == "PAID")

    def collected(record):
        return sum(x["qty_collected"] for x in record["items"])
    if kept["req_ver"] < lost["req_ver"] or kept["paid_total"] < lost["paid_total"] or refunded(kept) < refunded(lost):
        return False
    if collected(kept) < collected(lost):
        return False
    if kept["status"] == lost["status"] or (_STAGE[lost["status"]] < 3 and kept["req_ver"] > lost["req_ver"]):
        return True
    return _STAGE[kept["status"]] > _STAGE[lost["status"]]


def last_copies(con, leaving, keeping) -> list[dict]:
    """leaving 에게서 받은 사본을 지우면 이 PC에서 사라지는 접수. 이 PC의 원본이나 keeping 의 사본에 같은 내용이 있으면 뺀다.
    only=False 는 남는 쪽이 뒤처진 것(버전·상태·납부). 이름·연락처·주소는 돌려주지 않는다."""
    leaving, keeping = _json(list(leaving)), _json(list(keeping))
    rest, found = {}, {}
    for rid, raw in con.execute("""SELECT k.rid,k.record_json FROM peer_record_received k WHERE k.peer_id IN (SELECT value FROM json_each(?))
            AND k.rid IN (SELECT rid FROM peer_record_received WHERE peer_id IN (SELECT value FROM json_each(?)))""", (keeping, leaving)):
        rest.setdefault(rid, []).append(json.loads(raw))
    for peer, rid, raw, own in con.execute("""SELECT s.peer_id,s.rid,s.record_json,EXISTS(SELECT 1 FROM request r WHERE r.id=s.rid)
            FROM peer_record_received s WHERE s.peer_id IN (SELECT value FROM json_each(?))
            ORDER BY json_extract(s.record_json,'$.planned_date') DESC,s.rid,s.peer_id""", (leaving,)).fetchall():
        lost = json.loads(raw)
        mine = _snapshot(con, rid, "*") if own else None
        kept = rest.get(rid, []) + ([mine] if mine else [])
        if any(_covers(record, lost) for record in kept) or (rid in found and _covers(found[rid][0], lost)):
            continue
        found[rid] = (lost, {**{k: lost[k] for k in ("receipt_no", "planned_date", "status", "paid_total")}, "peer_id": peer, "only": not kept})
    return [item for _, item in found.values()]


def _access_params(allowed_dongs, allowed_peers):
    params = {}
    for key, values in (("dongs", allowed_dongs), ("peers", allowed_peers)):
        if values is None:
            continue
        values = [values] if isinstance(values, str) else list(values)
        if key == "peers":
            _require(all(_peer_id(v) for v in values))
        else:
            _require(all(_text(v, 20) for v in values))
        params[key] = _json(values)
    return params


def _visible(alias, params):
    sql = ""
    if "dongs" in params:
        sql += f" AND {alias}.dong IN (SELECT value FROM json_each(:dongs))"
    if "peers" in params:
        sql += f" AND ({alias}.peer_id='local' OR {alias}.peer_id IN (SELECT value FROM json_each(:peers)))"
    return sql


def _conflict(rid_sql, params):
    # 각 출처에서 ID 색인을 직접 사용한다. 결과를 합친 뷰에 바깥 ID를 비교하면 예정일의 매 건마다 전체 장부를 훑는다.
    local_scope = " AND own.dong IN (SELECT value FROM json_each(:dongs))" if "dongs" in params else ""
    return f"""EXISTS (SELECT 1 FROM request own WHERE own.id={rid_sql} {local_scope}
        AND NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=own.id)
        UNION ALL SELECT 1 FROM peer_record_received remote WHERE remote.rid={rid_sql} {_visible("remote", params)}
        LIMIT 1 OFFSET 1)"""


def duplicate_sources(con, rid, *, allowed_dongs=None, allowed_peers=None) -> list[str]:
    """같은 불변 ID를 가진 원본 출처만 반환한다. 표시용 접수·부과번호는 비교하지 않는다."""
    _require(_id(rid))
    params = _access_params(allowed_dongs, allowed_peers)
    params["rid"] = rid
    sql = f"""SELECT o.peer_id FROM peer_record_origin o WHERE o.rid=:rid {_visible("o", params)}
        ORDER BY o.peer_id!='local', o.peer_id"""
    sources = [r[0] for r in con.execute(sql, params)]
    return sources if len(sources) >= 2 else []


def duplicate_count_for_date(con, day, *, allowed_dongs=None, allowed_peers=None) -> int:
    """수거 예정일에 관련된 미해결 중복 ID 수. 두 원본의 예정일이 다르면 양쪽 날에 걸린다."""
    _require(core._date_ok(day))
    params = _access_params(allowed_dongs, allowed_peers)
    params["day"] = day
    sql = f"""WITH candidates AS (
        SELECT DISTINCT d.rid FROM peer_record_origin d WHERE d.planned_date=:day {_visible("d", params)})
        SELECT COUNT(*) FROM candidates c WHERE {_conflict("c.rid", params)}"""
    return con.execute(sql, params).fetchone()[0]


def list_received(con, *, dong=None, q="", allowed_dongs=None, allowed_peers=None, limit=None, offset=0, unfinished=False) -> list:
    _require(dong is None or _text(dong, 20, empty=True))
    _require(_text(q, 512, empty=True))
    _require((limit is None or _integer(limit, 1, 201)) and _integer(offset))
    if dong and allowed_dongs is None:
        allowed_dongs = [dong]
    params = _access_params(allowed_dongs, allowed_peers)
    sql = f"""SELECT r.peer_id,r.seq,json_remove(r.record_json,'$.items','$.refunds'),{_conflict("r.rid", params)}
        FROM peer_record_received r WHERE 1 {_visible("r", params)}"""
    if dong is not None:
        sql += " AND r.dong=:dong"
        params["dong"] = dong
    if q.strip():
        fields = ("receipt_no", "levy_no", "dong", "crew_name", "name", "phone", "address")
        sql += " AND (" + " OR ".join(f"instr(lower(json_extract(r.record_json,'$.{k}')),lower(:q))>0" for k in fields) + ")"
        params["q"] = q.strip()
    if unfinished:
        sql += " AND json_extract(r.record_json,'$.status') NOT IN ('DONE','CANCELLED')"
    sql += " ORDER BY r.received_at DESC,r.peer_id,r.rid"
    if limit is not None or offset:
        sql += " LIMIT :page_size OFFSET :page_offset"
        params.update(page_size=-1 if limit is None else limit, page_offset=offset)
    return [{**json.loads(raw), "peer_id": peer, "revision": seq, "origin_conflict": bool(conflict)}
            for peer, seq, raw, conflict in con.execute(sql, params)]


def get_received(con, peer_id: str, rid: str, *, allowed_dongs=None, allowed_peers=None) -> dict:
    _require(_peer_id(peer_id) and _id(rid))
    params = _access_params(allowed_dongs, allowed_peers)
    params.update(peer=peer_id, rid=rid)
    sql = f"""SELECT r.seq,r.record_json,{_conflict("r.rid", params)} FROM peer_record_received r
        WHERE r.peer_id=:peer AND r.rid=:rid {_visible("r", params)}"""
    row = con.execute(sql, params).fetchone()
    if row is None:
        raise KeyError("수신한 접수를 찾을 수 없습니다.")
    return {**json.loads(row[1]), "peer_id": peer_id, "revision": row[0], "origin_conflict": bool(row[2])}


def retirement_status(con, rid) -> dict:
    """관리자용 원본 중복 정리 가능 여부. 사본이나 원본 업무 자료는 변경하지 않는다."""
    _require(_id(rid))
    with _atomic(con):
        marker = con.execute("SELECT keep_peer FROM peer_record_retired WHERE rid=?", (rid,)).fetchone()
        result = {"retired": bool(marker), "eligible": False, "keep_peer": marker[0] if marker else None, "reason": ""}
        if marker:
            return result
        owner = core.one(con, """SELECT p.node_id,r.status,r.pii_purged_at FROM request r,peer_local p
            WHERE r.id=? AND p.id=1 AND p.enabled=1""", (rid,))
        if not owner:
            return dict(result, reason="이 PC에서 관리하는 원본 접수가 필요합니다.")
        keeper = core.one(con, """SELECT p.node_id,p.state,
            julianday(p.last_ok) BETWEEN julianday('now','-30 days') AND julianday('now','+10 minutes') AS fresh
            FROM peer_record_received s JOIN peer_partner p ON p.node_id=s.peer_id
            WHERE s.rid=? ORDER BY p.node_id LIMIT 1""", (rid,))
        if not keeper or keeper["node_id"] >= owner["node_id"]:
            return dict(result, reason="식별자가 가장 작은 원본 PC에 접수를 보존합니다.")
        result["keep_peer"] = keeper["node_id"]
        if keeper["state"] != "OK" or not keeper["fresh"]:
            return dict(result, reason="보존할 상대 PC의 동기화를 완료한 뒤 다시 확인해 주세요.")
        if owner["status"] != "CANCELLED" or owner["pii_purged_at"]:
            return dict(result, reason="이 PC에서 취소한 미파기 접수만 중복 정리할 수 있습니다.")
        paid = con.execute("""SELECT COALESCE(SUM(CASE kind WHEN 'PAY' THEN amount ELSE -amount END),0)
            FROM payment WHERE request_id=? AND NULLIF(void_reason,'') IS NULL""", (rid,)).fetchone()[0]
        open_refund = con.execute("""SELECT 1 FROM refund_case WHERE request_id=? AND status IN ('DRAFT','REQUESTED','APPROVED')
            LIMIT 1""", (rid,)).fetchone()
        if paid or open_refund:
            return dict(result, reason="납부 잔액과 진행 중인 환불 건을 먼저 확인해 주세요.")
        collected = con.execute("""SELECT 1 FROM result_event WHERE request_id=?1 AND apply_status='APPLIED'
            AND kind IN ('ITEM_RESULT','ATTEMPT') AND CASE WHEN NOT json_valid(body_json) THEN 1
            WHEN kind='ITEM_RESULT' THEN CAST(json_extract(body_json,'$.qty_collected') AS INTEGER)>0
            ELSE json_extract(body_json,'$.outcome') IN ('DONE','PARTIAL') END
            UNION ALL SELECT 1 FROM numbered_label_allocation WHERE request_id=?1 AND voided_at IS NULL
            UNION ALL SELECT 1 FROM numbered_label WHERE request_id=?1 AND status='USED' LIMIT 1""", (rid,)).fetchone()
        if collected:
            return dict(result, reason="수거 수량이나 사용한 배출표가 있는 원본은 보존합니다.")
        return dict(result, eligible=True)


def retire_duplicate(con, rid, keep_peer, reason):
    """소유 PC 관리자가 중복 원본의 공유·통합 집계만 종료한다. 취소·수납 원장은 보존한다."""
    if not _id(rid) or not _peer_id(keep_peer) or not _text(reason, 300):
        raise core.UserError("정리할 접수와 보존할 PC, 확인 사유(300자 이내)를 입력해 주세요.")
    with core.tx(con):
        if not con.execute("""SELECT 1 FROM app_user WHERE username=? AND role='ADMIN' AND active=1""",
                           (core.ACTOR.get(),)).fetchone():
            raise core.UserError("원본 PC의 관리자만 중복을 정리할 수 있습니다.")
        status = retirement_status(con, rid)
        if status["keep_peer"] != keep_peer:
            raise core.UserError("보존할 원본 PC가 바뀌었습니다. 중복 접수를 다시 확인해 주세요.")
        if status["retired"]:
            return status
        if not status["eligible"]:
            raise core.UserError(status["reason"])
        con.execute("INSERT INTO peer_record_retired(rid,keep_peer,retired_at) VALUES(?,?,?)", (rid, keep_peer, core.now()))
        scopes = con.execute("SELECT scope FROM peer_record_head WHERE rid=?", (rid,)).fetchall()
        con.executemany("""INSERT INTO peer_record_head(scope,rid) VALUES(?,?)
            ON CONFLICT(scope,rid) DO UPDATE SET seq=excluded.seq""", [(s, rid) for (s,) in scopes])
        core.audit(con, "request", rid, "RETIRE_DUPLICATE", {"keep_peer": keep_peer, "reason": reason.strip(), **core._after_close(con, rid)})
        return {"retired": True, "eligible": False, "keep_peer": keep_peer, "reason": ""}
