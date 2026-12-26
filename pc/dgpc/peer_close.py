"""기관망 공유 마감: 본청과 동 PC가 따로 기록한 일일 마감의 날짜별 집계를 주고받는다.

- 이 PC의 공유 설정은 peer_local(id=1, enabled, scope), 승인한 상대는 peer_partner(node_id, label, scope)에서 읽는다.
  peer_local.scope 는 이 PC의 담당 범위('*' = 본청, 아니면 행정동 이름), peer_partner.scope 는 이 PC가 그 상대에게
  내주기로 승인한 범위다. 실제로 주고받는 범위는 인증된 연결에서 협상한 값을 호출하는 쪽이 넘긴다.
  공유를 켜지 않은 단독 PC에서는 이 모듈이 아무 일도 하지 않는다.
- 주고받는 것은 이 PC가 원본인 접수의 건수·금액 집계뿐이다(이름·연락처·주소·접수번호 없음, 다른 PC에서 받은 조회 사본 제외).
  받은 자료도 허용한 숫자 칸만 저장한다.
- 집계는 마감 회차를 기록하는 트랜잭션에서 얼려 두고(freeze), 그 뒤 자료가 바뀌면 '마감 후 수정'(STALE)으로 알린다.
  다시 마감하면 새 회차의 집계가 얼려져 다시 CLOSED 가 된다.
- 받는 쪽은 상대·날짜마다 한 행을 통째로 바꿔 쓴다(더하지 않음). 같은 목록이 다시 와도 집계가 늘지 않는다.

연동 규약(동기화 담당이 부르는 것): setup_schema · outbound · can_release · ingest · wanted · clear_peer
마감 화면·기록(close.py)이 부르는 것: local · overview · require_ready · freeze
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import re
import secrets

from dgpc import store as _store
from dgpc import close_receipt_store as receipt_store, close_receipt_view as receipt_view
from dgpc.core import UserError, _date_ok, flush_dirty, is_readonly, now, one, rows, today_kst, tx, write

KIND, VERSION = "dg-peer-close", 2
WINDOW_DAYS = 35      # 목록이 빠짐없이 설명하는 최근 기간(오늘 포함). 이 안에서 목록에 없는 날은 업무·마감이 없는 날이다
MAX_WANT = 31         # 한 번에 따로 요청할 수 있는 더 오래된 날짜
MAX_RECENT_OLD = 20   # 기간 밖이지만 최근에 다시 마감·수정된 날짜
MAX_DAYS = WINDOW_DAYS + 1 + MAX_WANT + MAX_RECENT_OLD
WANT_KEEP_DAYS = 30
# 상대 PC의 주소에 접속하지 못했을 때 동기화가 peer_partner.message에 남기는 글. 꺼진 PC로 볼 수 있는 것은 이 글뿐이다
NO_ANSWER = "양쪽 PC의 실행 상태·연결 카드·기관망 주소를 확인하세요."
# 이만큼 연결되지 않아야 사유를 적고 그 PC 없이 마감할 수 있다. 동기화는 30초마다 다시 시도하고 한 곳에 최대 20초를 쓰므로,
# 켜져 있는 PC는 여러 곳이 함께 꺼져 있어도 그 안에 다시 연결된다
UNREACHABLE_MINUTES = 10
# 연결이 안 되는 동안 상대가 먼저 걸어 왔다. 켜져 있어 마감 뒤에도 고칠 수 있으므로 꺼진 PC로 보지 않는다(peer_sync 가 적는다)
ONE_WAY = "상대 PC는 켜져 있지만 이 PC에서 연결하지 못했습니다. 상대 PC의 연결 카드 주소·포트와 방화벽을 확인하세요."
# 접속한 뒤 인증·수신에 실패했거나, 마지막으로 온전히 받은 뒤 켜져 있던 것을 아는 상대가 다시 답하지 않는다. 가진 숫자가 최종인지 알 수 없다
UNFINISHED = "상대 PC와 연결을 마치지 못했습니다. 두 PC의 프로그램 상태와 연결 카드의 주소·포트, 방화벽을 확인하세요."
# 켜져 있던 것을 아는 상대를, 이 PC를 다시 켜거나 카드를 다시 승인한 뒤 아직 연결해 보지 않았다. 그동안은 사유로도 넘어가지 않는다
RECHECKING = "상대 PC와 다시 연결해 보고 있습니다. 잠시 뒤 다시 확인하세요."

STATES = ("CLOSED", "STALE", "OPEN", "NONE")
# 동이 마감하고 그 최종 숫자를 받은 뒤 꺼진 PC. 본청 마감은 그 숫자로 확정하고, 돌아와서 숫자가 다르면 다시 마감할 날이 된다
CLOSED_AWAY = "마감됨 · 지금은 연결되지 않음 (최종 숫자 받음)"
REASON = {"CLOSED": "마감됨", "NONE": "업무·마감 없음", "OPEN": "마감 전 · 원본 PC에서 마감을 기록하세요.",
          "STALE": "마감 후 수정됨 · 원본 PC에서 다시 마감하세요.",
          "MISSING": "선택한 날짜에 받은 자료 없음 · 동기화 후 수신 상태를 새로고침하세요.",
          "OUTDATED": "원본에 변경이 있습니다. 선택한 날짜를 다시 수신하세요.",
          "WAITING": "연결 대기 · 양쪽 PC의 연결을 확인하고 동기화하세요.",
          "SYNCING": "자료 수신 중 · 수신이 끝나면 새로고침하세요.",
          "AWAITING_FIGURES": "집계 수신 중",
          "RECEIPT_MISMATCH": "마감 확인증과 집계 불일치",
          "UPDATE_REQUIRED": "프로그램 버전이 다릅니다. 두 PC를 같은 버전으로 업데이트한 뒤 동기화하세요.",
          "REVOKED": "상대 PC에서 연결을 해제했습니다. 참여 동과 공유 설정을 확인하세요.",
          "CONFLICT": "같은 원본 자료를 사용하는 PC가 여럿입니다. 보존할 원본을 확인하고 중복 연결을 해제하세요."}
BLOCKING = set(REASON) - {"CLOSED", "NONE"}
COUNTS = ("total", "done", "open", "carried", "cancelled", "levied", "paid", "refund_due_n", "refund_due", "refund_paid_n", "refund_paid")
PAY_KEYS = ("EXEMPT", "UNPAID", "UNDERPAID", "PAID", "OVERPAID_REVIEW", "AMOUNT_PENDING", "PAID_AMOUNT_PENDING", "REFUND_NEEDED",
            "OVERREFUNDED_REVIEW")
PAY_ATTENTION = tuple(k for k in PAY_KEYS if k not in ("EXEMPT", "PAID"))  # 마감 화면 '수납 확인 필요'와 같은 기준

_TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_LINEAGE = re.compile(r"[0-9a-f]{8,64}")
_OWN = ("peer_close_local", "peer_close_frozen", "peer_close_source", "peer_close_day", "peer_close_want")
_SCHEMA = (
    # 이 PC 자료의 계보 표시. 백업·복원을 거쳐도 이어지므로, 원본 PC와 그 복구본을 같은 원본 자료로 알아본다
    "CREATE TABLE IF NOT EXISTS peer_close_local (id INTEGER PRIMARY KEY CHECK (id=1), lineage TEXT NOT NULL)",
    # 마감 회차마다 얼린 집계(동 이름 → 숫자). refs_json: 본청이 그 회차에서 확인한 동 자료의 지문
    """CREATE TABLE IF NOT EXISTS peer_close_frozen (work_date TEXT NOT NULL, seq INTEGER NOT NULL, frozen_at TEXT NOT NULL,
        source_seq INTEGER NOT NULL, figures_json TEXT NOT NULL, refs_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (work_date, seq))""",
    # 상대 PC별 마지막 수신 상태. home = 상대의 담당 범위, scope = 받은 집계의 범위(NULL = 겹치는 범위 없음),
    # checked_at = 온전한 새 목록을 마지막으로 받은 시각, first_at = 이 상대의 목록을 처음 받은 시각(둘 다 이 PC 시계)
    """CREATE TABLE IF NOT EXISTS peer_close_source (peer_id TEXT PRIMARY KEY, home TEXT NOT NULL, scope TEXT, lineage TEXT NOT NULL,
        source_seq INTEGER NOT NULL, source_at TEXT NOT NULL, complete_mark TEXT, checked_at TEXT, first_at TEXT NOT NULL,
        attempted_at TEXT NOT NULL, window_from TEXT, window_to TEXT, more INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS peer_close_day (peer_id TEXT NOT NULL, work_date TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('CLOSED','STALE','OPEN','NONE')), seq INTEGER NOT NULL, closed_at TEXT,
        confirmed INTEGER NOT NULL DEFAULT 0, frozen INTEGER NOT NULL DEFAULT 0, digest TEXT NOT NULL, figures_json TEXT NOT NULL,
        live_json TEXT, source_seq INTEGER NOT NULL, received_at TEXT NOT NULL, PRIMARY KEY (peer_id, work_date))""",
    # 마감 화면에서 열어 본, 최근 기간 밖의 날짜. 다음 수신 때 상대에게 따로 요청한다
    "CREATE TABLE IF NOT EXISTS peer_close_want (work_date TEXT PRIMARY KEY, requested_at TEXT NOT NULL)",
)


class PeerDataError(UserError):
    """받은 마감 자료를 반영할 수 없음(형식·범위). 아무것도 저장하지 않는다."""


class PeerVersionError(PeerDataError):
    """상대 PC가 호환되지 않는 마감 자료를 보냈다."""


# ------------------------------------------------------------------ 구조·설정
def setup_schema(con):
    """이 모듈의 표를 만든다. 여러 번 불러도 같다(이전 단계 트랜잭션 안에서 불러도 된다)."""
    with tx(con):
        for statement in _SCHEMA:
            con.execute(statement)
        con.execute("INSERT OR IGNORE INTO peer_close_local (id, lineage) VALUES (1, ?)", (secrets.token_hex(16),))


def _tables(con) -> set[str]:
    return {r["name"] for r in rows(con, "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'peer|_%' ESCAPE '|'")}


def local(con) -> dict | None:
    """공유를 켠 PC면 {'scope': '*' 또는 동 이름}, 단독 PC(표 없음·꺼짐·범위 없음)면 None."""
    if not {"peer_local", "peer_partner", *_OWN} <= _tables(con):
        return None
    try:
        me = one(con, "SELECT enabled, scope FROM peer_local WHERE id=1")
    except _store.dbapi.OperationalError:  # 공유 설정 표의 구조가 다르면 단독 PC로 본다(마감을 막지 않는다)
        return None
    if not me or not me["enabled"] or not isinstance(me["scope"], str) or not me["scope"].strip():
        return None
    return {"scope": me["scope"].strip()}


def _partners(con) -> list[dict]:
    """승인한 상대(peer_partner 의 행). grant = 이 PC가 그 상대에게 내주기로 한 범위, synced = 연결에 성공한 적 있음."""
    out = []
    for p in rows(con, f"""SELECT node_id, label, scope, state, last_ok, message,
            julianday(last_ok)<julianday('now','-30 days') AS expired,
            last_ok IS NULL OR julianday(last_ok)<=julianday('now','-{UNREACHABLE_MINUTES} minutes') AS quiet
            FROM peer_partner ORDER BY label, node_id"""):
        if isinstance(p["node_id"], str) and isinstance(p["scope"], str) and p["scope"].strip():
            grant = p["scope"].strip()
            out.append({"node_id": p["node_id"], "grant": grant, "synced": bool(p["last_ok"]), "state": p["state"],
                        "expired": bool(p["expired"]), "last_ok": p["last_ok"],
                        "no_answer": p["state"] == "WAITING" and p["message"] == NO_ANSWER,
                        "unreachable": p["state"] == "WAITING" and p["message"] in (NO_ANSWER, ONE_WAY, UNFINISHED) and bool(p["quiet"]),
                        "label": str(p.get("label") or "").strip()[:50] or _scope_name(grant)})
    return out


def _scope_name(scope: str) -> str:
    return "본청" if scope == "*" else scope


def _ts(value: str) -> dt.datetime:
    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


@contextlib.contextmanager
def reading(con):
    """여러 조회가 같은 시점의 자료를 보게 한다. 쓰기 연결이면 다른 기록과 차례를 지킨다."""
    if con.in_transaction:
        yield
    elif is_readonly(con):
        con.execute("BEGIN")
        try:
            yield
        finally:
            con.execute("COMMIT")
    else:
        with tx(con):
            yield


# ------------------------------------------------------------------ 집계 (개인정보 없음)
def _blank() -> dict:
    return {**dict.fromkeys(COUNTS, 0), "pay": {}}


def _not_retired(con) -> str:
    """같은 현장 접수가 여러 PC에 들어와 다른 PC 것을 남기기로 정리한 접수(peer_record_retired)는 어느 집계에도 넣지 않는다.
    정리하면 얼려 둔 집계와 달라져 그 날짜가 '마감 후 수정'이 되고, 다시 마감·동기화하면 반영된다."""
    if "peer_record_retired" not in _tables(con):
        return ""
    return " AND NOT EXISTS (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id)"


def _live(con, dates, dong: str | None = None) -> dict:
    """예정일별·동별 지금 집계 {날짜: {동 이름('' = 동 미지정): 숫자}}. dong 을 주면 그 동만.
    이 PC의 접수(request)만 센다. 다른 PC에서 받은 조회 사본은 따로 보관되므로 여기에 섞이지 않는다."""
    dates = sorted(set(dates))
    if not dates:
        return {}
    where, args = "r.planned_date IN (SELECT value FROM json_each(?))" + _not_retired(con), [json.dumps(dates)]
    if dong is not None:
        where, args = where + " AND r.dong=?", [*args, dong]
    out: dict = {}

    def cell(row):
        return out.setdefault(row["d"], {}).setdefault(row["dong"], _blank())

    for r in rows(con, f"""SELECT r.planned_date AS d, COALESCE(r.dong,'') AS dong, r.status, COALESCE(r.pay_status,'') AS pay,
            COUNT(*) AS n, SUM(COALESCE(r.levied,0)) AS levied, SUM(COALESCE(r.paid_total,0)) AS paid
            FROM request r WHERE {where} GROUP BY 1,2,3,4""", args):
        f = cell(r)
        if r["status"] == "CANCELLED":
            f["cancelled"] += r["n"]
        else:
            f["total"] += r["n"]
            f["levied"] += r["levied"]
            f["done" if r["status"] == "DONE" else "open"] += r["n"]
        f["paid"] += r["paid"]
        if r["pay"] in PAY_KEYS:
            f["pay"][r["pay"]] = f["pay"].get(r["pay"], 0) + r["n"]
    for r in rows(con, f"""SELECT r.planned_date AS d, COALESCE(r.dong,'') AS dong, c.status='PAID' AS paid, COUNT(*) AS n, SUM(c.amount) AS amount
            FROM refund_case c JOIN request r ON r.id=c.request_id
            WHERE {where} AND c.status IN ('DRAFT','REQUESTED','APPROVED','PAID') GROUP BY 1,2,3""", args):
        f, key = cell(r), "refund_paid" if r["paid"] else "refund_due"
        f[key + "_n"] += r["n"]
        f[key] += r["amount"]
    return out


def _scoped(figures: dict, dong: str | None) -> dict:
    return figures if dong is None else {k: v for k, v in figures.items() if k == dong}


def _basis(figures: dict) -> str:
    """마감 뒤 바뀌었는지 견줄 값. 이월 건수는 마감 회차에만 있으므로 뺀다."""
    kept = {}
    for name, f in figures.items():
        row = {k: f.get(k, 0) for k in COUNTS if k != "carried"}
        pay = {k: n for k, n in (f.get("pay") or {}).items() if n}
        if any(row.values()) or pay:
            kept[name] = {**row, "pay": pay}
    return json.dumps(kept, ensure_ascii=False, sort_keys=True)


def _sum(figures: dict) -> dict:
    total = _blank()
    for f in figures.values():
        for k in COUNTS:
            total[k] += f.get(k, 0)
        for k, n in (f.get("pay") or {}).items():
            total["pay"][k] = total["pay"].get(k, 0) + n
    total["pay_attention"] = sum(total["pay"].get(k, 0) for k in PAY_ATTENTION)
    return total


def _day_details(day):
    value = json.loads(day["live_json"]) if day and day["live_json"] else None
    if value and value.get("v") == VERSION:
        return value
    return {"live": value, "reviewed": {}, "transfers": {}}  # v1의 live_json은 수정 후 숫자뿐이다.


def receipt_digest(dong: str, figures: dict, snapshot: dict) -> str:
    """본청에 한 번만 합산할 기여분과, 동이 이 회차에서 실제로 본 숫자를 함께 고정한다."""
    if not isinstance(snapshot, dict):
        raise ValueError("마감 때 검토한 집계를 확인하세요.")
    reviewed = snapshot.get("reviewed", {})
    contribution = receipt_store.summary_digest(dong, figures, reviewed)
    try:
        evidence = _review_evidence(snapshot, reviewed)
    except PeerDataError:
        raise ValueError("마감 때 검토한 숫자 집계를 확인하세요.") from None
    if not evidence:
        return contribution  # 숫자 검토표가 없던 회차의 서명 형식을 보존한다.
    payload = json.dumps([contribution, evidence], sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(b"dg/close-reviewed-figures/v1\0" + payload).hexdigest()


def _digest(state, seq, closed_at, figures) -> str:
    body = json.dumps([state, seq, closed_at, figures], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:32]


def _source_seq(con) -> int:
    """원본 확인 지점: 변경 이력의 마지막 번호(접수·수납·환불·마감 기록이 모두 여기를 지난다)."""
    return one(con, "SELECT COALESCE(MAX(id),0) AS n FROM audit_log")["n"]


def _edited_since(con, day, source_seq, dong):
    """숫자가 같은 수정도 지정 동에서 실제로 마감 후 수정한 경우 다시 확인한다. 하차는 공유하는 집계에 없으므로 세지 않는다."""
    return bool(one(con, """SELECT 1 AS edited FROM audit_log a
        WHERE a.id>? AND a.after_close=? AND a.entity<>'unload' AND (? IS NULL OR EXISTS (
            SELECT 1 FROM request r WHERE r.dong=? AND r.id=CASE WHEN a.entity='request' THEN a.entity_id
                ELSE json_extract(a.detail,'$.request') END)) LIMIT 1""", (source_seq, day, dong, dong)))


def can_release(con, manifest: dict) -> bool:
    """전송 직전 같은 원본 변경 지점인지 확인한다. 송신 권한·연결 세대 검사는 전송 서비스가 맡는다."""
    source = manifest.get("source", {})
    return source.get("seq") == _revision(con)


def _revision(con):
    # 업무 이력과 원본 색인의 변경을 모두 포함한다. 수납·배정 변화는 접수 버전만으로 구별할 수 없다.
    return _source_seq(con) + con.execute("SELECT COALESCE(MAX(seq),0) FROM peer_record_head").fetchone()[0]


def _transfer_marks(con, home, dates, dong):
    """원본에서 날짜·현 담당 동별로 계산한 동일 지문을 본청과 해당 동에게 보낸다."""
    marks = {}
    if home != "*" and dates:
        for day, name, rid, seq in con.execute("""SELECT r.planned_date,COALESCE(r.dong,''),r.id,h.seq FROM request r
            JOIN peer_record_head h ON h.rid=r.id AND h.scope='*' WHERE r.planned_date IN (SELECT value FROM json_each(?))
            AND COALESCE(r.dong,'')<>? AND (? IS NULL OR r.dong=?) AND NOT EXISTS
            (SELECT 1 FROM peer_record_retired x WHERE x.rid=r.id) ORDER BY r.id""", (json.dumps(dates), home, dong, dong)):
            group = marks.setdefault(day, {})
            if name not in group:
                group[name] = hashlib.sha256()
            group[name].update(json.dumps([rid, seq]).encode())
    return {day: {name: h.hexdigest() for name, h in group.items()} for day, group in marks.items()}


def _carried_by_dong(con, carried) -> dict:
    ids = [c["id"] for c in carried or [] if isinstance(c, dict) and c.get("id")]
    if not ids:
        return {}
    return {r["dong"]: r["n"] for r in rows(con, """SELECT COALESCE(dong,'') AS dong, COUNT(*) AS n FROM request
        WHERE id IN (SELECT value FROM json_each(?)) GROUP BY 1""", (json.dumps(ids),))}


# ------------------------------------------------------------------ 마감 기록과 함께 (close.py)
def freeze(con, work_date: str, seq: int, carried=(), *, refs=None, closed_at=None) -> bool:
    """마감 회차를 기록하는 트랜잭션 안에서 그 회차의 집계를 얼린다. 단독 PC면 아무것도 하지 않는다."""
    me = local(con)
    if not me:
        return False
    if _store.is_dirty_tracked(con):
        flush_dirty(con)  # 얼리는 값이 커밋 뒤의 접수 요약 열과 같도록, 이월로 바뀐 접수를 먼저 맞춘다
    figures = _live(con, [work_date], None if me["scope"] == "*" else me["scope"]).get(work_date, {})
    for name, n in _carried_by_dong(con, carried).items():
        figures.setdefault(name, _blank())["carried"] = n
    con.execute("INSERT OR REPLACE INTO peer_close_frozen (work_date, seq, frozen_at, source_seq, figures_json, refs_json) VALUES (?,?,?,?,?,?)",
                (work_date, seq, now(), _source_seq(con), json.dumps(figures, ensure_ascii=False), json.dumps(refs or {})))
    if me["scope"] != "*" and closed_at is not None:
        receipt_store.freeze(con, work_date, seq, me["scope"], figures, closed_at,
                             reviewed=(refs or {}).get("reviewed", {}), signed_digest=receipt_digest(me["scope"], figures, refs or {}))
    return True


# ------------------------------------------------------------------ 보내기
def outbound(con, scope: str, *, want=None) -> dict:
    """상대에게 줄 마감 목록 한 장. scope = 그 상대와 협상한 송신 범위('*' 또는 동 이름). 크기가 정해져 있고 조회만 한다.

    - 원본 접수의 현재 담당 동과 연결에서 허용한 scope로 숫자를 거른다. 다른 동으로 이관한 원본은 담당 동이 확인한다.
    - 최근 WINDOW_DAYS 일(window)은 빠짐없이 담는다: 마감한 날, 마감하지 않았는데 업무가 있는 날(OPEN).
      이 기간에서 목록에 없는 날은 업무도 마감도 없는 날이다.
    - 기간 밖은 최근에 다시 마감·수정된 날과 want(상대의 wanted() 결과)로 요청받은 날짜만 담는다(없으면 NONE 으로 답한다).
    - 담지 못한 날짜가 있으면 more=True. 받는 쪽 wanted() 가 다음 차례에 다시 요청한다.
    """
    with reading(con):
        me = local(con)
        eff = scope.strip() if me and isinstance(scope, str) and scope.strip() else None
        today = today_kst()
        start = (dt.date.fromisoformat(today) - dt.timedelta(days=WINDOW_DAYS)).isoformat()
        lineage = one(con, "SELECT lineage FROM peer_close_local WHERE id=1") if me else None
        out = {"kind": KIND, "v": VERSION, "scope": eff if lineage else None,
               "source": {"home": me["scope"] if me else "*", "lineage": lineage["lineage"] if lineage else "0" * 8,
                          "seq": _revision(con), "at": now()},
               "window": {"from": start, "to": today}, "days": [], "more": False}
        if out["scope"] is None:
            return out
        dong = None if eff == "*" else eff
        home = me["scope"]
        local_dong = dong if home == "*" else home
        show_close = home == "*" or dong in (None, home)
        scope_sql, scope_args = ("", []) if dong is None else (" AND r.dong=?", [dong])
        scope_sql += _not_retired(con)
        asked = sorted({d for d in (want if isinstance(want, (list, tuple)) else []) if isinstance(d, str) and _date_ok(d) and d < start},
                       reverse=True)
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_old = [r["d"] for r in rows(con, """SELECT work_date AS d FROM day_close_log WHERE work_date<?1 AND closed_at>=?2
            AND (office_scope IS NULL OR office_scope=?4)
            UNION SELECT a.after_close FROM audit_log a WHERE a.after_close<?1 AND a.at>=?2 AND a.entity<>'unload' AND EXISTS (
                SELECT 1 FROM day_close_log d WHERE d.work_date=a.after_close AND (d.office_scope IS NULL OR d.office_scope=?4))
            ORDER BY 1 DESC LIMIT ?3""", (start, cutoff, MAX_RECENT_OLD + 1, home))] if show_close else []
        out["more"] = len(asked) > MAX_WANT or len(recent_old) > MAX_RECENT_OLD
        extra = sorted({*asked[:MAX_WANT], *recent_old[:MAX_RECENT_OLD]})
        closes = {c["work_date"]: c for c in rows(con, """SELECT work_date, seq, closed_at, status, approval_required, carried_json,
            CASE WHEN json_valid(summary_json) THEN json_extract(summary_json, '$.unchecked') END IS NOT NULL AS unchecked
            FROM day_close_log d WHERE (work_date BETWEEN ?1 AND ?2 OR work_date IN (SELECT value FROM json_each(?3)))
            AND seq=(SELECT MAX(seq) FROM day_close_log x WHERE x.work_date=d.work_date
                AND (x.office_scope IS NULL OR x.office_scope=?4))""", (start, today, json.dumps(extra), home))} if show_close else {}
        worked = {r["d"] for r in rows(con, f"""SELECT DISTINCT r.planned_date AS d FROM request r
            WHERE (r.planned_date BETWEEN ? AND ? OR r.planned_date IN (SELECT value FROM json_each(?))){scope_sql}""",
                                         (start, today, json.dumps(extra), *scope_args))}
        dates = sorted({*closes, *worked, *extra})
        live = _live(con, dates, dong)
        transfers = _transfer_marks(con, home, dates, dong)
        signed = {}
        if home != "*" and show_close:
            for date, seq in receipt_store.signed_rounds_for_dates(con, home, dates):
                signed.setdefault(date, []).append(seq)
        frozen = {(f["work_date"], f["seq"]): f for f in rows(con, """SELECT work_date, seq, source_seq, figures_json, refs_json
            FROM peer_close_frozen WHERE work_date IN (SELECT value FROM json_each(?))""", (json.dumps(dates),))}
        for day in dates:
            visible, close = live.get(day, {}), closes.get(day)
            current = _scoped(visible, local_dong)
            handed = {name: visible[name] for name in transfers.get(day, {})}
            if not close:
                out["days"].append({"work_date": day, "state": "OPEN" if current else "NONE", "seq": 0, "closed_at": None,
                                    "confirmed": False, "frozen": False, "figures": visible, "transfers": transfers.get(day, {}), "reviewed": {}})
                continue
            kept = frozen.get((day, close["seq"]))
            entry = {"work_date": day, "seq": close["seq"], "closed_at": close["closed_at"], "frozen": kept is not None,
                     # 동 자료를 확인하지 못하고 사유로 마감한 회차는 팀장이 확인했어도 상대에게 '확정 완료'로 알리지 않는다
                     "confirmed": not close["unchecked"] and (close["status"] == "APPROVED" or not close["approval_required"])}
            if home != "*":
                entry["receipt_inventory"] = receipt_view.round_inventory(signed.get(day, ()))
            if kept is not None:
                entry["figures"] = _scoped(json.loads(kept["figures_json"]), local_dong)
                changed = _basis(entry["figures"]) != _basis(current) or _edited_since(con, day, kept["source_seq"], local_dong)
                entry["state"] = "STALE" if changed else "CLOSED"
                if entry["state"] == "STALE":
                    entry["live"] = {**current, **handed}
            else:  # 공유를 켜기 전에 마감한 날: 얼린 값이 없어 지금 값을 주고, 마감 뒤 수정 기록이 있으면 다시 마감하게 한다
                figures = {name: {**f, "pay": dict(f["pay"])} for name, f in current.items()}
                for name, n in _scoped(_carried_by_dong(con, json.loads(close["carried_json"] or "[]")), local_dong).items():
                    figures.setdefault(name, _blank())["carried"] = n
                edited = one(con, """SELECT 1 AS x FROM audit_log WHERE after_close=?1 AND entity<>'unload' AND id>COALESCE((SELECT MAX(id) FROM audit_log
                    WHERE entity='day' AND entity_id=?1 AND action='CLOSE'),0) LIMIT 1""", (day,))
                entry.update(figures=figures, state="STALE" if edited else "CLOSED")
            entry["figures"].update(handed)
            entry["transfers"] = transfers.get(day, {})
            refs = json.loads(kept["refs_json"]) if kept and home != "*" else {}
            entry["reviewed"] = refs.get("reviewed", {})
            try:
                entry.update(_review_evidence(refs, entry["reviewed"]))
            except PeerDataError:
                pass  # 훼손된 선택 항목은 보내지 않는다. 동의 회차 서명과 일반 마감 집계는 유지한다.
            out["days"].append(entry)
        return out


# ------------------------------------------------------------------ 받기
def _bad():
    raise PeerDataError("받은 마감 자료의 형식이 올바르지 않습니다. 두 PC의 프로그램 버전을 확인해 주세요.")


def _int(value, top=10**13) -> int:
    if type(value) is not int or not 0 <= value <= top:
        _bad()
    return value


def _count(key: str, value, top=10**13) -> int:
    """집계 칸 하나. 납부 합계(paid)만 0보다 작을 수 있다: 환불을 지급한 뒤 원래 납부 기록을 정정하면
    그 접수는 '환불 초과 확인 필요'가 되고 납부 합계가 음수다. 그날 그 동의 다른 납부가 그보다 적으면 합도 음수다."""
    if key != "paid":
        return _int(value, top)
    if type(value) is not int or not -top <= value <= top:
        _bad()
    return value


def _name(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 40


def _clean_figures(value) -> dict:
    """허용한 숫자 칸만 남긴다(다른 칸은 버린다 → 받은 자료에 글이 섞여 와도 저장되지 않는다)."""
    if not isinstance(value, dict) or len(value) > 400:
        _bad()
    out = {}
    for name, f in value.items():
        if not isinstance(name, str) or len(name) > 40 or not isinstance(f, dict) or not isinstance(f.get("pay", {}), dict):
            _bad()
        out[name] = {**{k: _count(k, f.get(k, 0)) for k in COUNTS}, "pay": {k: _int(f["pay"][k], 10**9) for k in PAY_KEYS if f.get("pay", {}).get(k)}}
    return out


def _review_cell(cell, *, aggregate=False):
    """이관 자료에는 원본 접수 대신 동이 확인한 허용된 집계 칸만 담긴다."""
    if not isinstance(cell, dict) or set(cell) != {*COUNTS, "pay"}:
        _bad()
    pay = cell["pay"]
    if not isinstance(pay, dict) or pay.keys() - set(PAY_KEYS):
        _bad()
    # 여러 원본을 합한 화면 숫자는 한 PC에서 받은 집계의 상한을 넘을 수 있다.
    count_limit, pay_limit = (2**53 - 1, 2**53 - 1) if aggregate else (10**13, 10**9)
    payments = {k: _int(v, pay_limit) for k, v in pay.items()}
    return {**{k: _count(k, cell[k], count_limit) for k in COUNTS}, "pay": {k: n for k, n in payments.items() if n}}


def _review_evidence(data, reviewed):
    if "reviewed_figures" not in data and "reviewed_total" not in data:
        return {}
    per_origin = data.get("reviewed_figures")
    if not isinstance(per_origin, dict) or len(per_origin) > 400 or per_origin.keys() != reviewed.keys():
        _bad()
    evidence = {"reviewed_figures": {origin: _review_cell(cell) for origin, cell in per_origin.items()}}
    if "reviewed_total" in data:
        evidence["reviewed_total"] = _review_cell(data["reviewed_total"], aggregate=True)
    return evidence


def _parse(manifest) -> dict:
    if not isinstance(manifest, dict) or manifest.get("kind") != KIND:
        _bad()
    if manifest.get("v") != VERSION:
        raise PeerVersionError("상대 PC의 프로그램 버전이 달라 마감 자료를 읽을 수 없습니다. 두 PC를 같은 버전으로 맞춰 주세요.")
    scope, source, window, days = (manifest.get(k) for k in ("scope", "source", "window", "days"))
    if not isinstance(source, dict) or not isinstance(window, dict) or not isinstance(days, list) or len(days) > MAX_DAYS:
        _bad()
    home = source.get("home")
    if not _name(home) or not (scope is None or _name(scope)):
        _bad()
    if not (isinstance(source.get("lineage"), str) and _LINEAGE.fullmatch(source["lineage"])
            and isinstance(source.get("at"), str) and _TS.fullmatch(source["at"])):
        _bad()
    if not (_date_ok(window.get("from")) and _date_ok(window.get("to")) and window["from"] <= window["to"]):
        _bad()
    out = {"scope": scope, "home": home, "lineage": source["lineage"], "seq": _int(source.get("seq"), 2**53), "at": source["at"],
           "from": window["from"], "to": window["to"], "more": manifest.get("more") is True, "days": {}}
    try:
        _ts(out["at"])
    except ValueError:
        _bad()
    for d in days:
        if not isinstance(d, dict) or not _date_ok(d.get("work_date")) or d["work_date"] in out["days"] or d.get("state") not in STATES:
            _bad()
        closed = d["state"] in ("CLOSED", "STALE")
        seq, closed_at = _int(d.get("seq"), 10**6), d.get("closed_at")
        if closed != (seq > 0) or closed != (isinstance(closed_at, str) and bool(_TS.fullmatch(closed_at))) or (not closed and closed_at is not None):
            _bad()
        figures = _clean_figures(d.get("figures"))
        live = _clean_figures(d["live"]) if d["state"] == "STALE" and d.get("live") is not None else None
        transfers, reviewed = d.get("transfers"), d.get("reviewed")
        if not isinstance(transfers, dict) or not isinstance(reviewed, dict) or len(reviewed) > 400:
            _bad()
        names = figures.keys() | (live or {}).keys()
        if scope != "*" and names - {scope}:
            _bad()
        if set(transfers) != (names - {home} if home != "*" else set()):
            _bad()
        if reviewed and (home == "*" or not closed or scope not in ("*", home)):
            _bad()
        if any(not isinstance(k, str) or not _LINEAGE.fullmatch(k) for k in reviewed) or any(
                not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{64}", v) for v in (*transfers.values(), *reviewed.values())):
            _bad()
        out["days"][d["work_date"]] = {"state": d["state"], "seq": seq, "closed_at": closed_at, "confirmed": d.get("confirmed") is True,
                                       "frozen": d.get("frozen") is True, "figures": figures, "live": live,
                                       "transfers": transfers, "reviewed": reviewed}
        evidence = _review_evidence(d, reviewed)
        if evidence:
            if not closed or d.get("frozen") is not True or home == "*" or scope not in ("*", home):
                _bad()
            out["days"][d["work_date"]].update(evidence)
        if "receipt_inventory" in d:
            if home == "*" or scope not in ("*", home) or not closed or not receipt_view.valid_inventory(d["receipt_inventory"], seq):
                _bad()
            out["days"][d["work_date"]]["receipt_inventory"] = d["receipt_inventory"]
    if scope is None and out["days"]:
        _bad()
    return out


def _order(src, data) -> str:
    """이미 반영한 목록과 견준 순서: NEW = 새것, SAME = 같은 목록, FILL = 같은 원본 상태의 앞선 목록, OLD = 옛 목록.

    같은 계보 안에서는 원본 확인 지점(seq)이 먼저다. seq 가 앞섰으면 원본 PC 시계가 뒤로 맞춰졌어도 새것이고,
    seq 가 뒤처졌으면 시각이 더 늦어 보여도 옛 응답이다. seq 가 같을 때만 시각으로 가르고, 시각이 더 이른 목록(FILL)은
    아직 받지 못한 날짜만 채운다. 원본이 복원되어 seq 가 뒤로 간 경우는 연동 쪽이 clear_peer 로 지운 뒤 다시 받는다."""
    if not src:
        return "NEW"
    by_time = (data["at"] > src["source_at"]) - (data["at"] < src["source_at"])
    if data["lineage"] != src["lineage"]:
        return "OLD"  # 복원·재승인은 연결 세대 변경 시 clear_peer를 거친다.
    if data["seq"] != src["source_seq"]:
        return "NEW" if data["seq"] > src["source_seq"] else "OLD"
    return ("FILL", "SAME", "NEW")[by_time + 1]


def ingest(con, peer_id: str, manifest: dict, *, complete: bool, scope: str | None = None,
           receipt_through: int | None = None) -> dict:
    """상대의 마감 목록을 한 트랜잭션으로 반영한다. 형식·범위가 맞지 않으면 PeerDataError 로 아무것도 저장하지 않는다.

    scope: 인증된 연결에서 그 상대와 협상한 수신 범위('*' 또는 동 이름). 마감표의 범위는 이 안이어야 한다
        (같거나, '*' 를 협상했는데 상대의 담당이 한 동이라 더 좁은 경우). 이 PC가 상대에게 내주는 범위(peer_partner.scope)와는
        견주지 않는다. 서로 다르게 승인한 두 본청 사이에서도 받을 수 있어야 한다.
    complete=True: 목록 한 장을 온전히 받았다 → window 안에서 목록에 없는 날짜는 지우고 '마지막 확인' 시각을 올린다.
    complete=False: 받기가 아직 끝나지 않았다 → 이전 완전 수신분을 보존하고 확정을 보류한다.
    receipt_through: 요청 전에 본청에 보관돼 있던 확인증의 마지막 행 번호. 요청과 응답 사이 새 서명은 이전 목록과 비교하지 않는다.
    이미 반영한 목록보다 옛 목록(늦게 도착·재전송)은 반영하지 않는다.
    """
    data = _parse(manifest)
    if scope is not None and not _name(scope):
        _bad()
    with tx(con):
        me = local(con)
        if not me:
            raise PeerDataError("이 PC는 마감 자료 공유를 사용하지 않습니다.")
        partner = next((p for p in _partners(con) if p["node_id"] == peer_id), None)
        if not partner:
            raise PeerDataError("승인된 공유 대상이 아닙니다. 설정에서 공유 관계를 확인해 주세요.")
        got = data["scope"]
        if got is not None and any(limit != "*" and got != limit for limit in (me["scope"], scope or "*")):
            raise PeerDataError("받은 마감 자료의 범위가 승인한 공유 범위를 벗어납니다. 설정에서 공유 관계를 다시 확인해 주세요.")
        at = now()
        src = one(con, "SELECT * FROM peer_close_source WHERE peer_id=?", (peer_id,))
        mark = f"v{VERSION}|{data['at']}|{data['seq']}|{data['lineage']}"
        if src and src["complete_mark"] and not src["complete_mark"].startswith(f"v{VERSION}|"):
            clear_peer(con, peer_id)
            src = None
        order = _order(src, data)
        same_range = bool(src) and (src["home"], src["scope"]) == (data["home"], got)
        fill = same_range and complete and (order == "FILL" or (order == "SAME" and src["complete_mark"] == mark))
        if order == "OLD" or (order == "FILL" and not fill):
            con.execute("UPDATE peer_close_source SET attempted_at=? WHERE peer_id=?", (at, peer_id))
            return {"accepted": 0, "ignored": len(data["days"]), "reset": False, "complete": False, "wanted": wanted(con, peer_id)}
        # 원본이 바뀌었으면(계보·담당·범위 다름) 전에 받은 날짜는 더 믿을 수 없다
        reset = bool(src) and not (same_range and src["lineage"] == data["lineage"])
        if reset:
            con.execute("DELETE FROM peer_close_day WHERE peer_id=?", (peer_id,))
        if receipt_through is None:
            from dgpc import close_receipt_sync
            receipt_through = close_receipt_sync.receipt_watermark(con) if complete and me["scope"] == "*" else 0
        if fill or (src and src["receipt_mark"] == mark):
            # 같은 원본 시점의 다른 범위와 더 이른 목록도 이미 받은 기준 목록 이후의 서명과 비교하지 않는다.
            receipt_through = min(receipt_through, src["receipt_through"])
        dong, accepted = None if got == "*" else got, 0
        for day, d in data["days"].items() if complete else ():
            if fill and src["window_from"] and src["window_from"] <= day <= src["window_to"]:
                continue  # 빠짐없이 받았던 기간에는 빈 날짜도 이미 확인됐다.
            figures = _scoped(d["figures"], dong)
            if fill and one(con, "SELECT 1 AS ok FROM peer_close_day WHERE peer_id=? AND work_date=? AND source_seq>=?",
                            (peer_id, day, data["seq"])):
                continue
            details = {k: d[k] for k in ("live", "transfers", "reviewed")}
            details["v"] = VERSION
            digest = _digest(d["state"], d["seq"], d["closed_at"], [figures, details])
            if "receipt_inventory" in d:
                details["receipt_inventory"] = d["receipt_inventory"]
            details.update({k: d[k] for k in ("reviewed_figures", "reviewed_total") if k in d})
            accepted += con.execute("""INSERT OR REPLACE INTO peer_close_day (peer_id, work_date, state, seq, closed_at,
                confirmed, frozen, digest, figures_json, live_json, source_seq, received_at, receipt_through) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                    (peer_id, day, d["state"], d["seq"], d["closed_at"], d["confirmed"], d["frozen"],
                                     digest, json.dumps(figures, ensure_ascii=False),
                                     json.dumps(details, ensure_ascii=False),
                                     data["seq"], at, receipt_through)).rowcount
        if fill:  # 같은 원본 상태의 앞선 목록: 빠진 날짜만 채우고 확인 시각·기간은 그대로 둔다
            con.execute("UPDATE peer_close_source SET attempted_at=? WHERE peer_id=?", (at, peer_id))
            return {"accepted": accepted, "ignored": len(data["days"]) - accepted, "reset": False, "complete": False,
                    "wanted": wanted(con, peer_id)}
        whole = complete and got is not None  # 겹치는 범위가 없다는 답은 '확인함'으로 치지 않는다
        if whole:
            con.execute("""DELETE FROM peer_close_day WHERE peer_id=?1 AND work_date BETWEEN ?2 AND ?3
                AND work_date NOT IN (SELECT value FROM json_each(?4))""", (peer_id, data["from"], data["to"], json.dumps(list(data["days"]))))
        # 중간 페이지에서는 업무 마감 확정을 잠시 보류해도 직전 완전 목록과 당시 서명 범위는 한 쌍으로 보존한다.
        keep = (None, None, None, None, 0, 0, None) if not src or reset else (
            None, src["checked_at"], src["window_from"], src["window_to"], src["more"], src["receipt_through"], src["receipt_mark"])
        con.execute("""INSERT OR REPLACE INTO peer_close_source (peer_id, home, scope, lineage, source_seq, source_at, first_at, attempted_at,
            complete_mark, checked_at, window_from, window_to, more, receipt_through, receipt_mark) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (peer_id, data["home"], got, data["lineage"], data["seq"], data["at"], src["first_at"] if src else at, at,
                     *((mark, at, data["from"], data["to"], int(data["more"]), receipt_through, mark) if whole else keep)))
        con.execute("DELETE FROM peer_close_want WHERE requested_at<?",
                    ((_ts(at) - dt.timedelta(days=WANT_KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        return {"accepted": accepted, "ignored": 0, "reset": reset, "complete": whole, "wanted": wanted(con, peer_id)}


def wanted(con, peer_id: str) -> list[str]:
    """이 상대에게 다음 차례에 따로 요청할, 최근 기간 밖의 날짜(최신순, MAX_WANT 까지). 상대의 outbound(want=…)로 넘긴다."""
    if not local(con):
        return []
    src = one(con, "SELECT window_from, source_seq FROM peer_close_source WHERE peer_id=?", (peer_id,))
    edge = (src or {}).get("window_from") or (dt.date.fromisoformat(today_kst()) - dt.timedelta(days=WINDOW_DAYS)).isoformat()
    found = rows(con, """SELECT w.work_date AS d FROM peer_close_want w
        LEFT JOIN peer_close_day p ON p.peer_id=? AND p.work_date=w.work_date
        WHERE w.work_date<? AND (p.work_date IS NULL OR p.source_seq<?)
        ORDER BY w.requested_at DESC, w.work_date DESC LIMIT ?""",
                 (peer_id, edge, (src or {}).get("source_seq", 0), MAX_WANT))
    return [r["d"] for r in found]


def clear_peer(con, peer_id: str) -> int:
    """그 상대에게서 받은 마감 자료를 모두 지운다(공유 범위 변경·해지·복원 뒤). 다음 수신에서 처음부터 다시 받는다."""
    if not {"peer_close_day", "peer_close_source"} <= _tables(con):
        return 0
    with tx(con):
        n = con.execute("DELETE FROM peer_close_day WHERE peer_id=?", (peer_id,)).rowcount
        con.execute("DELETE FROM peer_close_source WHERE peer_id=?", (peer_id,))
    return n


# ------------------------------------------------------------------ 마감 화면
def _judge(partner, src, day, work_date: str) -> str:
    if partner["state"] in ("WAITING", "REVOKED", "UPDATE_REQUIRED"):
        return partner["state"]
    if partner["state"] == "SYNCING" or (src and not src["complete_mark"]):
        return "SYNCING"
    if not src:
        return "MISSING"
    if not src["complete_mark"].startswith(f"v{VERSION}|"):
        return "OUTDATED"
    if day:
        return "OUTDATED" if day["source_seq"] < src["source_seq"] else day["state"]
    if src["window_from"] <= work_date <= src["window_to"]:
        return "NONE"
    return "MISSING"


def _final_received(src, day) -> bool:
    """그 상대의 가장 새 목록까지 온전히 받았고, 그 목록에서 이 날이 마감되어 있는지(마감 뒤 고친 STALE은 아니다)."""
    return bool(src and day and (src["complete_mark"] or "").startswith(f"v{VERSION}|")
                and day["source_seq"] >= src["source_seq"] and day["state"] == "CLOSED")


def _reference(scope, day, transfers):
    """본청이 확인한 동 집계의 지문. 기간 안의 빈 날짜와 명시적으로 수신한 빈 날짜는 같은 값이다."""
    return {"scope": scope, "digest": day["digest"] if day and (day["state"] != "NONE" or transfers) else None}


def _moved(saved, current) -> bool:
    """마감 때 적은 지문과 지금 지문이 다른지. 확인하지 못하고 마감한 상대는 받은 자료 없이 표시(unchecked)만 적혀 있을 수 있다."""
    saved, current = saved or {}, current or {}
    return any(saved.get(k) != current.get(k) for k in ("scope", "digest"))


def _returned(saved, partner, frozen_at) -> bool:
    """사유를 적고 확인 없이 넘어간 상대가 그 마감 뒤에 다시 연결됐는지. 숫자가 그대로여도 이제 확인할 수 있으므로 다시 마감한다."""
    return bool(saved and saved.get("unchecked") and partner["last_ok"] and partner["last_ok"] >= frozen_at)


def changed_closes(con, since: str, until: str) -> set[str]:
    """이 PC가 마감한 뒤 상대에게서 받은 집계(동 PC는 이관받은 접수)가 달라진 날. 마감 화면의 changed·returned 와 같은 기준이다.
    연결 해제·30일 넘은 상대처럼 지난 마감을 다시 확인할 수 없는 변화와, 마감한 뒤 새로 연결한 상대는 세지 않는다."""
    me = local(con)
    if not me:
        return set()
    sources = {r["peer_id"]: r for r in rows(con, "SELECT * FROM peer_close_source")}
    known = [(p, sources[p["node_id"]]) for p in _partners(con)
             if p["state"] != "REVOKED" and not p["expired"] and p["node_id"] in sources and sources[p["node_id"]]["scope"]]
    days = {(r["peer_id"], r["work_date"]): r for r in rows(con, "SELECT * FROM peer_close_day WHERE work_date BETWEEN ? AND ?", (since, until))}
    out = set()
    for kept in rows(con, """SELECT d.work_date, f.refs_json, f.frozen_at FROM day_close_log d JOIN peer_close_frozen f ON f.work_date=d.work_date AND f.seq=d.seq
            WHERE d.work_date BETWEEN ?1 AND ?2 AND d.seq=(SELECT MAX(x.seq) FROM day_close_log x
                WHERE x.work_date=d.work_date AND (x.office_scope IS NULL OR x.office_scope=?3))""", (since, until, me["scope"])):
        date, refs = kept["work_date"], json.loads(kept["refs_json"] or "{}")
        for p, src in known:
            node = p["node_id"]
            if me["scope"] == "*" and _returned(refs.get(node), p, kept["frozen_at"]):
                out.add(date)
                continue
            day = days.get((node, date))
            if not day and not (src["window_from"] and src["window_from"] <= date <= src["window_to"]):
                continue
            transfers = _day_details(day)["transfers"]
            if me["scope"] != "*":
                changed = transfers.get(me["scope"]) != refs.get("reviewed", {}).get(src["lineage"])
            else:
                changed = node in refs and _moved(refs[node], _reference(src["scope"], day, transfers))
            if changed:
                out.add(date)
    return out


def _note_want(con, work_date: str):
    if one(con, "SELECT 1 AS x FROM peer_close_want WHERE work_date=?", (work_date,)):
        return
    try:
        write(con, lambda wc: wc.execute("INSERT OR IGNORE INTO peer_close_want (work_date, requested_at) VALUES (?,?)", (work_date, now())))
    except RuntimeError:  # 조회 전용 연결에 기록 통로가 없을 때: 다음 조회에서 다시 적는다
        pass


def overview(con, work_date: str, *, duplicates: int = 0) -> dict | None:
    """선택 날짜에 실제로 받은 원본별 집계와 본청 마감의 보류 사유."""
    me = local(con)
    if not me or not _date_ok(work_date):
        return None
    hq = me["scope"] == "*"
    sources = {r["peer_id"]: r for r in rows(con, "SELECT * FROM peer_close_source")}
    days = {r["peer_id"]: r for r in rows(con, "SELECT * FROM peer_close_day WHERE work_date=?", (work_date,))}
    kept = one(con, """SELECT f.* FROM day_close_log d LEFT JOIN peer_close_frozen f
        ON f.work_date=d.work_date AND f.seq=d.seq WHERE d.work_date=? AND (d.office_scope IS NULL OR d.office_scope=?)
        ORDER BY d.seq DESC LIMIT 1""", (work_date, me["scope"]))
    refs = json.loads(kept["refs_json"]) if hq and kept and kept["refs_json"] else None
    dong = None if hq else me["scope"]
    current = _live(con, [work_date], dong).get(work_date, {})
    own = _sum(current)
    own_changed = False
    if kept and kept["figures_json"]:
        frozen = _scoped(json.loads(kept["figures_json"]), dong)
        own["carried"] = _sum(frozen)["carried"]
        own_changed = _basis(frozen) != _basis(current) or _edited_since(con, work_date, kept["source_seq"], dong)
    partners = _partners(con)
    checked_receipts = {}
    receipts = receipt_view.status(con, work_date, me["scope"], partners, sources, days, by_node=checked_receipts)
    lineage = one(con, "SELECT lineage FROM peer_close_local WHERE id=1")["lineage"]
    origins = {lineage: 1}
    for p in partners:
        src = sources.get(p["node_id"])
        if src and src["scope"] and not p["expired"]:
            origins[src["lineage"]] = origins.get(src["lineage"], 0) + 1
    by_dong = {name: _sum({name: f}) for name, f in current.items()}
    if kept and kept["figures_json"]:
        for name, f in frozen.items():
            if f["carried"]:
                by_dong.setdefault(name, _sum({}))["carried"] = f["carried"]
    out, current_refs, received_marks, received_figures = [], {}, {}, {}
    transferred, reviewed = [], set()
    ask, conflict = False, False
    for p in partners:
        node = p["node_id"]
        src = None if p["expired"] or p["state"] == "REVOKED" else sources.get(node)
        if src and src["scope"] is None:
            continue  # 원본과 수신 PC 사이에 허용한 동이 없다.
        if not hq and not src and p["synced"] and p["state"] == "OK":
            continue
        day = days.get(node) if src else None
        scope = src["scope"] if src else None
        group = ("전체 동" if scope == "*" else scope) if scope else "수신 범위 미확인"
        duplicate = bool(src and origins[src["lineage"]] > 1)
        conflict = conflict or duplicate
        away = hq and not duplicate and p["no_answer"] and _final_received(src, day)
        status = "CONFLICT" if duplicate else "CLOSED" if away else _judge(p, src, day, work_date)
        by_name = json.loads(day["figures_json"]) if day else {}
        details = _day_details(day)
        figures = _sum(by_name) if day else None
        live = _sum(details["live"]) if details["live"] is not None else None
        visible_figures = by_name if live is None else details["live"]
        for name, f in visible_figures.items():
            by_dong[name] = _sum({"prior": by_dong.get(name, {}), "source": f})
        if src and details["transfers"]:
            for name, mark in details["transfers"].items():
                transferred.append((name, src["lineage"], mark, p["label"], node))
                if not hq and name == me["scope"] and status in STATES:
                    received_marks[src["lineage"]] = mark
                    received_figures[src["lineage"]] = visible_figures.get(name, _blank())
        if src and status == "CLOSED":
            reviewed.update((src["home"], origin, mark) for origin, mark in details["reviewed"].items())
        covered = bool(src and src["window_from"] and src["window_from"] <= work_date <= src["window_to"])
        if not day and covered:
            figures = _blank()
            figures["pay_attention"] = 0
        if work_date <= today_kst() and not covered and (not day or day["source_seq"] < src["source_seq"]):
            ask = True
        checked = day["received_at"] if day else src["checked_at"] if covered else None
        if scope:
            current_refs[node] = _reference(scope, day, details["transfers"])
        source_reason = CLOSED_AWAY if away else REASON[status]
        # 서명의 확인 대상과 이 집계가 같은 동·연결·날짜인 경우에만 마감을 보류한다.
        # 이미 복원 누락으로 확인한 이전 회차는 최신 집계의 유효성을 바꾸지 않는다.
        receipt = checked_receipts.get(node)
        if hq and src and receipt and receipt["dong"] == src["home"] and status in ("NONE", "CLOSED", "OPEN"):
            signed, latest = receipt["confirmed_round"], receipt["local_round"]
            if latest in receipt["conflict_rounds"] or (signed > latest and signed in receipt["missing_rounds"]):
                status = "RECEIPT_MISMATCH"
                source_reason = "마감 확인증과 집계 불일치 · 동 장부의 최신 회차를 대조한 뒤 다시 동기화하세요."
            elif signed > latest:
                status = "AWAITING_FIGURES"
                source_reason = (f"집계 수신 중 · 본청 집계 {latest}회차, 확인증 {signed}회차. "
                                 "본청 PC에서 해당 동과 동기화한 뒤 수신 상태를 새로고침하세요.")
            if away and status != "CLOSED":  # 서명을 보니 받은 숫자가 최종이 아니다. 꺼져 있어 더 받을 수 없으므로 연결 문제로 다룬다
                away, status, source_reason = False, "WAITING", REASON["WAITING"]
        if status == "NONE" and details["transfers"]:
            status, source_reason = "TRANSFERRED", "담당 동으로 이관한 접수"
        out.append({"node": node, "label": p["label"], "scope": scope, "home": src["home"] if src else None, "group": group,
                    "last_ok": p["last_ok"], "away": away,
                    "status": status, "reason": source_reason,
                    "blocking": hq and status in BLOCKING and (status != "OPEN" or not src or src["home"] != "*" or scope != "*"),
                    "duplicate": duplicate, "seq": day["seq"] if day else None, "closed_at": day["closed_at"] if day else None,
                    "confirmed": bool(day["confirmed"]) if day else None, "frozen": bool(day["frozen"]) if day else None,
                    "checked_at": checked, "received_date": work_date if checked else None,
                    "last_sync_at": src["checked_at"] if src else None,
                    "figures": figures, "live": live, "snapshot_state": day["state"] if day else None})
    if ask:
        _note_want(con, work_date)
    brief = ("label", "group", "status", "reason")
    changed, returned = [], []
    if refs is not None:
        returned = [p["label"] for p in partners if _returned(refs.get(p["node_id"]), p, kept["frozen_at"])]
        changed = [p["label"] for p in partners if not _returned(refs.get(p["node_id"]), p, kept["frozen_at"])
                   and _moved(refs.get(p["node_id"]), current_refs.get(p["node_id"]))]
        if refs.keys() - {p["node_id"] for p in partners}:
            changed.append("참여 PC 연결 해제")
        if own_changed:
            changed.append("이 PC")
    if not hq and kept and kept["refs_json"] and json.loads(kept["refs_json"]).get("reviewed", {}) != received_marks:
        changed.append("이관 접수")
    if not hq and own_changed:
        changed.append("이 PC")
    # by = 지금 연결되지 않아 이 보류를 확인할 수 없게 하는 상대 PC. 비어 있으면 사유를 적어도 넘어갈 수 없다.
    gone = {p["node_id"] for p in partners if p["unreachable"]}
    blockers = [{**{k: s[k] for k in brief}, "by": [s["node"]] if s["status"] == "WAITING" and s["node"] in gone else []}
                for s in out if s["blocking"]]
    pending = [{k: s[k] for k in brief} for s in out if s["status"] in BLOCKING]
    if hq:
        grants, offices = {p["node_id"]: p["grant"] for p in partners}, {}
        for s in out:  # 담당 동 → 그 동 PC의 (연결 ID, 상태). 받은 자료가 없는 PC는 승인한 범위로 안다
            offices.setdefault(s["home"] or grants[s["node"]], []).append((s["node"], s["status"]))
        for name, origin, mark, label, node in transferred:
            if (name, origin, mark) not in reviewed:
                group = name or "동 미지정"
                reason = (f"{group} 마감 전 · {label}의 이관 자료를 {group} PC에서 수신하고 마감을 다시 기록하세요."
                          if name else f"{label}에서 접수의 담당 동을 지정하세요.")
                hold = {"label": label, "group": group, "status": "TRANSFER_PENDING", "reason": reason}
                # 담당 동 PC가 꺼졌거나, 담당 동은 이미 마감했는데 원본 PC가 꺼져 더 받을 수 없는 경우만 연결 문제다
                there = offices.get(name, [])
                by = [n for n, _ in there] if there and all(n in gone for n, _ in there) else []
                if not by and node in gone and (not name or (there and all(state == "CLOSED" for _, state in there))):
                    by = [node]
                blockers.append({**hold, "by": by})
                pending.append(hold)
                for s in out:
                    if s["home"] == name and s["status"] in ("NONE", "CLOSED"):
                        s.update(status=hold["status"], reason=reason, blocking=True)
    missing = {n for b in blockers for n in b["by"]}
    unchecked = [{**{k: s[k] for k in ("node", "label", "group", "last_ok", "checked_at", "seq")}, "received": s["figures"] is not None}
                 for s in out if s["node"] in missing]
    passed = {n for n, r in (refs or {}).items() if r.get("unchecked")}
    for b in blockers:  # 담당자가 그 상대를 확인하지 못한다고 이미 사유를 적은 보류. 팀장은 이것만 넘길 수 있다
        b["accepted"] = bool(b["by"]) and passed.issuperset(b["by"])
    checked = [s["checked_at"] for s in out]
    if not hq:
        current_refs = {"reviewed": received_marks, "reviewed_figures": received_figures}
        if not (duplicates or conflict):
            visible = by_dong.get(me["scope"], _blank())
            current_refs["reviewed_total"] = {k: visible[k] for k in (*COUNTS, "pay")}
    return {"work_date": work_date, "scope": me["scope"], "hq": hq, "sources": out,
            "receipt_status": receipts,
            "pending": pending, "blockers": blockers,
            "unchecked": unchecked, "returned": returned,
            "duplicates": duplicates, "changed": changed, "own": own, "has_transfers": bool(transferred),
            "combined": None if duplicates or conflict else _sum(by_dong), "by_dong": None if duplicates or conflict else by_dong,
            "checked_at": min(checked) if checked and all(checked) else None, "refs": current_refs}


def require_ready(view: dict | None, *, approving=False, reason="", seen=()) -> list[dict]:
    """본청 마감을 확정할 수 있는지 확인한다. 연결되지 않아 확인할 수 없는 상대는 사유(reason)가 있을 때만 넘어가고, 그 상대를 돌려준다.
    seen = 담당자가 화면에서 보고 사유를 적은 상대의 연결 ID. 그 뒤 새로 끊긴 상대는 넘어가지 않는다."""
    if not view:
        return []
    if not view["hq"]:
        if approving and view["changed"]:
            raise UserError("마감 기록 후 자료가 바뀌었습니다. 담당자가 마감을 다시 기록하세요.")
        return []
    held = [b for b in view["blockers"] if not (b["accepted"] if approving else reason and b["by"])]
    reasons = [f"{b['label']} ({b['group']}) · {b['reason']}" for b in held]
    if held and all(b["by"] for b in held):
        reasons.append("연결할 수 없으면 담당자가 사유를 적고 마감을 기록하세요.")
    skipped = [] if approving or not reason else view["unchecked"]
    unseen = [u["label"] for u in skipped if u["node"] not in seen]
    if unseen:
        reasons.append(f"화면에 없던 연결되지 않은 PC가 있습니다 ({', '.join(unseen)}). 수신 상태를 새로고침한 뒤 다시 확인하세요.")
    if view["duplicates"]:
        reasons.append(f"서로 다른 PC에 같은 접수가 {view['duplicates']}건 있습니다. 원본을 확인하고 중복 접수를 정리하세요.")
    if approving and view["changed"]:
        reasons.append(f"마감 기록 후 자료가 바뀌었습니다 ({', '.join(view['changed'])}). 담당자가 마감을 다시 기록하세요.")
    if approving and view["returned"]:
        reasons.append(f"동 자료 미확인으로 마감한 뒤 PC가 다시 연결되었습니다 ({', '.join(view['returned'])}). 담당자가 마감을 다시 기록하세요.")
    if reasons:
        raise UserError("본청 마감 확정 보류. " + " ".join(reasons))
    return skipped


def unchecked_text(unchecked: dict | None, *, reason=True) -> str:
    """마감 회차 요약의 미확인 표시를 한 줄로. 사유는 사람이 적은 글이므로 넣을 곳을 부르는 쪽이 정한다."""
    if not unchecked:
        return ""
    return f"동 자료 미확인: {', '.join(p['label'] for p in unchecked['peers'])}" + (f" · {unchecked['reason']}" if reason else "")


def refs_without(view: dict, skipped: list[dict]) -> dict:
    """마감 회차에 얼릴 상대 자료의 지문. 확인하지 못한 상대는 표시해 두어 다시 연결되면 그날을 다시 마감하게 한다."""
    return {**view["refs"], **{u["node"]: {**view["refs"].get(u["node"], {}), "unchecked": True} for u in skipped}}
