"""동 마감 원본과 본청의 수신 서명. 통신 상대·공유 범위 승인은 peer_sync가 담당한다."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from dgpc.core import _date_ok, tx


_PUB = re.compile(r"[0-9a-f]{64}")
_SIG = re.compile(r"[0-9a-f]{128}")
_PURPOSE = re.compile(r"[a-zA-Z0-9._/-]{1,64}")
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_FIELDS = {"origin", "dong", "work_date", "seq", "closed_at", "digest", "sig"}
_MAX_SEQ = 2**53 - 1

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS close_receipt_identity (
        id INTEGER PRIMARY KEY CHECK(id=1), public_key TEXT NOT NULL, seed BLOB NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS close_receipt_statement (
        id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT NOT NULL, dong TEXT NOT NULL,
        work_date TEXT NOT NULL, seq INTEGER NOT NULL, document TEXT NOT NULL,
        UNIQUE(origin,dong,work_date,seq))""",
    "CREATE INDEX IF NOT EXISTS close_receipt_send ON close_receipt_statement(origin,dong,id)",
    """CREATE TABLE IF NOT EXISTS close_receipt_copy (
        id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT NOT NULL, witness TEXT NOT NULL, dong TEXT NOT NULL,
        work_date TEXT NOT NULL, seq INTEGER NOT NULL, signature TEXT NOT NULL UNIQUE,
        issued INTEGER NOT NULL CHECK(issued IN (0,1)), document TEXT NOT NULL)""",
    # 본청은 같은 회차에 단 한 가지 원본만 확인한다. 동은 복원된 본청에서 다른 유효한
    # 확인증이 돌아와도 이전 확인증과 함께 보존하여 양쪽의 차이를 확인할 수 있다.
    """CREATE UNIQUE INDEX IF NOT EXISTS close_receipt_issued ON close_receipt_copy
        (origin,witness,dong,work_date,seq) WHERE issued=1""",
    "CREATE INDEX IF NOT EXISTS close_receipt_return ON close_receipt_copy(origin,witness,dong,id) WHERE issued=1",
    "CREATE INDEX IF NOT EXISTS close_receipt_day ON close_receipt_copy(origin,dong,work_date,seq,witness)",
    "CREATE INDEX IF NOT EXISTS close_receipt_local_round ON close_receipt_statement(origin,work_date,seq)",
    "CREATE INDEX IF NOT EXISTS close_receipt_copy_round ON close_receipt_copy(origin,work_date,seq)",
    """CREATE TABLE IF NOT EXISTS close_receipt_conflict (
        origin TEXT NOT NULL, dong TEXT NOT NULL, work_date TEXT NOT NULL, seq INTEGER NOT NULL,
        other_statement TEXT NOT NULL, PRIMARY KEY(origin,dong,work_date,seq))""",
)


def setup_schema(con):
    """암호화 장부 안에 전용 키를 한 번 만든다. 복원 때 초기화하는 통신 자격과 별개다."""
    with tx(con):
        for sql in _SCHEMA:
            con.execute(sql)
        if not con.execute("SELECT 1 FROM close_receipt_identity WHERE id=1").fetchone():
            # 이전 프로그램으로 만든 백업도 같은 장부 서명을 검증한다. 접수 증명에
            # 쓰는 기존 비밀은 변경하지 않고 별도 용도의 서명 시드만 파생한다.
            has_seed = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_record_seed'").fetchone()
            if has_seed:
                row = con.execute("SELECT secret FROM peer_record_seed WHERE id=1").fetchone()
                if not row or not isinstance(row[0], bytes) or len(row[0]) != 32:
                    raise ValueError("장부의 마감 서명 자격을 확인하세요.")
                seed = hmac.digest(row[0], b"dg/close-receipt/ed25519-seed/v1", "sha256")
                key = Ed25519PrivateKey.from_private_bytes(seed)
            else:
                key = Ed25519PrivateKey.generate()
            con.execute("INSERT INTO close_receipt_identity(id,public_key,seed) VALUES(1,?,?)",
                        (key.public_key().public_bytes_raw().hex(), key.private_bytes_raw()))


def identity(con) -> str:
    return con.execute("SELECT public_key FROM close_receipt_identity WHERE id=1").fetchone()[0]


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _signed_bytes(purpose, fields):
    if not isinstance(purpose, str) or not _PURPOSE.fullmatch(purpose) or not isinstance(fields, dict):
        raise ValueError("확인증 서명 항목이 올바르지 않습니다.")
    payload = _json(["donggu-close-receipt", 1, purpose, fields]).encode("utf-8")
    if len(payload) > 32 * 1024:
        raise ValueError("확인증 서명 항목의 크기를 초과했습니다.")
    return payload


def sign(con, purpose: str, fields: dict) -> str:
    message = _signed_bytes(purpose, fields)
    pub, seed = con.execute("SELECT public_key,seed FROM close_receipt_identity WHERE id=1").fetchone()
    key = Ed25519PrivateKey.from_private_bytes(seed)
    if key.public_key().public_bytes_raw().hex() != pub:
        raise ValueError("장부 서명키의 공개키가 일치하지 않습니다.")
    return key.sign(message).hex()


def verify(pub: str, purpose: str, fields: dict, sig: str) -> bool:
    if not isinstance(pub, str) or not _PUB.fullmatch(pub) or not isinstance(sig, str) or not _SIG.fullmatch(sig):
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub))
        key.verify(bytes.fromhex(sig), _signed_bytes(purpose, fields))
    except (InvalidSignature, ValueError, TypeError, RecursionError):
        return False
    return True


def _valid_dong(dong):
    return isinstance(dong, str) and 0 < len(dong) <= 40 and dong == dong.strip() and dong != "*" and dong.isprintable()


def _check_round(dong, work_date, seq, closed_at):
    if not (_valid_dong(dong) and _date_ok(work_date) and type(seq) is int and 1 <= seq <= _MAX_SEQ
            and isinstance(closed_at, str) and _UTC.fullmatch(closed_at)):
        raise ValueError("확인증의 행정동·업무일·회차·마감 시각을 확인하세요.")
    dt.datetime.fromisoformat(closed_at)


def summary_digest(dong: str, figures: dict, reviewed=None) -> str:
    """해당 동의 숫자 집계와 검토한 이관 지문을 하나의 검증값으로 만든다."""
    from dgpc.peer_close import PeerDataError, _LINEAGE, _clean_figures
    if not _valid_dong(dong) or not isinstance(figures, dict):
        raise ValueError("확인증에 넣을 행정동 집계를 확인하세요.")
    try:
        summary = _clean_figures({dong: figures.get(dong, {})})[dong]
    except PeerDataError:
        raise ValueError("확인증에 넣을 숫자 집계를 확인하세요.") from None
    if reviewed is None:
        reviewed = {}
    if not isinstance(reviewed, dict) or len(reviewed) > 400 or any(
        not isinstance(origin, str) or not _LINEAGE.fullmatch(origin) or not isinstance(mark, str) or not _PUB.fullmatch(mark)
        for origin, mark in reviewed.items()
    ):
        raise ValueError("마감 때 검토한 이관 지문을 확인하세요.")
    return hashlib.sha256(_json({"figures": summary, "reviewed": reviewed}).encode("utf-8")).hexdigest()


def _verified_statement(statement, origin, dong):
    if not isinstance(statement, dict) or statement.keys() != _FIELDS:
        raise ValueError("마감 원본의 서명 항목을 확인하세요.")
    if statement["origin"] != origin or statement["dong"] != dong:
        raise ValueError("마감 원본의 장부 또는 공유 행정동이 다릅니다.")
    _check_round(dong, statement["work_date"], statement["seq"], statement["closed_at"])
    if not isinstance(statement["digest"], str) or not _PUB.fullmatch(statement["digest"]):
        raise ValueError("마감 요약 검증값을 확인하세요.")
    fields = {k: v for k, v in statement.items() if k != "sig"}
    if not verify(origin, "statement", fields, statement["sig"]):
        raise ValueError("마감 원본의 서명이 일치하지 않습니다.")
    return statement


def _verified_receipt(receipt, origin, witness_key, dong):
    if not isinstance(receipt, dict) or receipt.keys() != {"statement", "witness", "sig"}:
        raise ValueError("본청 확인증의 서명 항목을 확인하세요.")
    if receipt["witness"] != witness_key or origin == witness_key:
        raise ValueError("본청 확인증을 서명한 장부를 확인하세요.")
    statement = _verified_statement(receipt["statement"], origin, dong)
    if not verify(witness_key, "receipt", {"statement": statement, "witness": witness_key}, receipt["sig"]):
        raise ValueError("본청 확인증의 서명이 일치하지 않습니다.")
    return receipt


def freeze(con, work_date: str, seq: int, dong: str, figures: dict, closed_at: str, *, reviewed=None, signed_digest=None) -> dict:
    _check_round(dong, work_date, seq, closed_at)
    digest = summary_digest(dong, figures, reviewed) if signed_digest is None else signed_digest
    if not isinstance(digest, str) or not _PUB.fullmatch(digest):
        raise ValueError("마감 요약 검증값을 확인하세요.")
    with tx(con):
        origin = identity(con)
        fields = {"origin": origin, "dong": dong, "work_date": work_date, "seq": seq, "closed_at": closed_at, "digest": digest}
        statement = {**fields, "sig": sign(con, "statement", fields)}
        rid = (origin, dong, work_date, seq)
        old = con.execute("SELECT document FROM close_receipt_statement WHERE origin=? AND dong=? AND work_date=? AND seq=?", rid).fetchone()
        if old and json.loads(old[0]) == statement:
            return statement
        if old or con.execute("SELECT 1 FROM close_receipt_copy WHERE origin=? AND dong=? AND work_date=? AND seq=?", rid).fetchone():
            raise ValueError("이 회차에 보관한 확인증이 있습니다. 새 회차로 마감하세요.")
        con.execute("INSERT INTO close_receipt_statement(origin,dong,work_date,seq,document) VALUES(?,?,?,?,?)",
                    (*rid, _json(statement)))
    return statement


def _save_copy(con, receipt, issued):
    s = receipt["statement"]
    con.execute("""INSERT INTO close_receipt_copy(origin,witness,dong,work_date,seq,signature,issued,document)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(signature) DO NOTHING""",
        (s["origin"], receipt["witness"], s["dong"], s["work_date"], s["seq"], receipt["sig"], issued, _json(receipt)))


def witness(con, statement: dict, expected_origin: str, expected_scope: str) -> dict:
    """승인된 동의 원본을 확인한다. 상충하는 원본도 서명이 맞아야 충돌 증거로 남길 수 있다."""
    s = _verified_statement(statement, expected_origin, expected_scope)
    with tx(con):
        public = identity(con)
        if expected_origin == public:
            raise ValueError("이 장부의 원본을 본청에서 스스로 확인할 수 없습니다.")
        old = con.execute("""SELECT document FROM close_receipt_copy WHERE issued=1
            AND origin=? AND witness=? AND dong=? AND work_date=? AND seq=?""",
            (expected_origin, public, expected_scope, s["work_date"], s["seq"])).fetchone()
        if old:
            original = _verified_receipt(json.loads(old[0]), expected_origin, public, expected_scope)
            if original["statement"] != s:
                con.execute("""INSERT OR IGNORE INTO close_receipt_conflict(origin,dong,work_date,seq,other_statement)
                    VALUES(?,?,?,?,?)""", (expected_origin, expected_scope, s["work_date"], s["seq"], _json(s)))
            return original
        fields = {"statement": s, "witness": public}
        receipt = {**fields, "sig": sign(con, "receipt", fields)}
        _save_copy(con, receipt, 1)
    return receipt


def accept(con, receipt: dict, expected_witness: str, expected_scope: str):
    """과거 회차가 빠진 복원본에서도 서명된 상대 보관본만 저장한다. 업무 회차와 원본은 그대로 둔다."""
    verified = _verified_receipt(receipt, identity(con), expected_witness, expected_scope)
    _save_copy(con, verified, 0)


def _check_page(after, limit):
    if type(after) is not int or not 0 <= after <= 2**63-1 or type(limit) is not int or not 1 <= limit <= 128:
        raise ValueError("확인증 조회 범위를 확인하세요.")


def local_page(con, dong, after, limit):
    _check_page(after, limit)
    origin = identity(con)
    records = con.execute("""SELECT id,document FROM close_receipt_statement
        WHERE origin=? AND dong=? AND id>? ORDER BY id LIMIT ?""", (origin, dong, after, limit))
    return [(i, _verified_statement(json.loads(doc), origin, dong)) for i, doc in records]


def witness_page(con, origin, dong, after, limit):
    _check_page(after, limit)
    public = identity(con)
    records = con.execute("""SELECT id,document FROM close_receipt_copy WHERE issued=1
        AND origin=? AND witness=? AND dong=? AND id>? ORDER BY id LIMIT ?""", (origin, public, dong, after, limit))
    return [(i, _verified_receipt(json.loads(doc), origin, public, dong)) for i, doc in records]


def statements_for_day(con, origin, dong, work_date):
    records = con.execute("""SELECT document FROM close_receipt_statement
        WHERE origin=? AND dong=? AND work_date=? ORDER BY seq""", (origin, dong, work_date))
    return [_verified_statement(json.loads(doc), origin, dong) for doc, in records]


def signed_rounds_for_dates(con, dong, dates):
    """보낼 마감 목록의 선택 날짜 중 이 장부가 실제 서명한 회차를 한 번에 읽는다."""
    if not _valid_dong(dong) or len(dates) > 128 or not all(_date_ok(day) for day in dates):
        raise ValueError("확인증을 조회할 행정동과 날짜 목록을 확인하세요.")
    return {(day, seq) for day, seq in con.execute("""SELECT work_date,seq FROM close_receipt_statement
        WHERE origin=? AND dong=? AND work_date IN (SELECT value FROM json_each(?))""",
        (identity(con), dong, _json(sorted(set(dates)))))}


def receipts_for_day(con, origin, witness, dong, work_date):
    records = con.execute("""SELECT document FROM close_receipt_copy
        WHERE origin=? AND witness=? AND dong=? AND work_date=? ORDER BY seq,id""", (origin, witness, dong, work_date))
    return [_verified_receipt(json.loads(doc), origin, witness, dong) for doc, in records]


def archived_copies_for_day(con, dong, work_date, *, exclude_witnesses=()):
    """이 동 장부에 이미 돌아온 수신 서명. 연결을 해제해도 서명의 유효성을 확인할 수 있다."""
    own = identity(con)
    records = con.execute("""SELECT witness,document FROM close_receipt_copy
        WHERE origin=? AND dong=? AND work_date=? AND issued=0 ORDER BY seq,id""", (own, dong, work_date))
    return [_verified_receipt(json.loads(doc), own, witness, dong) for witness, doc in records
            if witness not in exclude_witnesses]


def witness_conflicts_for_day(con, origin, dong, work_date):
    records = con.execute("""SELECT other_statement FROM close_receipt_conflict
        WHERE origin=? AND dong=? AND work_date=? ORDER BY seq""", (origin, dong, work_date))
    return [_verified_statement(json.loads(doc), origin, dong)["seq"] for doc, in records]


def next_floor(con, work_date, dong=None):
    """같은 장부의 회차 번호를 재사용하지 않는다. 다른 장부의 회차는 번호 배정에 쓰지 않는다."""
    rid = (identity(con), work_date)
    scope_filter = ""
    if dong is not None:
        rid += (dong,)
        scope_filter = " AND dong=?"
    return con.execute(f"""SELECT MAX(n) FROM (
        SELECT COALESCE(MAX(seq),0) AS n FROM close_receipt_statement WHERE origin=? AND work_date=?{scope_filter}
        UNION ALL SELECT COALESCE(MAX(seq),0) FROM close_receipt_copy WHERE origin=? AND work_date=?{scope_filter})""",
        (*rid, *rid)).fetchone()[0]
