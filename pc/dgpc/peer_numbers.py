"""동기화에 참여한 PC의 오프라인 접수·부과번호. 발행처는 접수 원본과 함께 보존한다.
백업에서 복원한 PC가 백업 뒤에 이미 나간 접수·부과번호와 목록 갱신본 번호를 건너뛰는 일도 맡는다."""
import base64
import datetime as dt
import hashlib
import json
import re
import secrets


_ISSUER_KEY = "peer_number_issuer_v1"
_PRINTED_TOKEN = r"[A-Z2-7]{13}-[A-Z2-7]{12}[AEIMQUY4]"
_PC_RECEIPT = re.compile(rf"DG-[0-9]{{8}}-P{_PRINTED_TOKEN}-[0-9]{{4,19}}")
_LEVY = re.compile(rf"(?:[0-9]{{4}}-[0-9A-Za-z]{{1,4}}-(?:P{_PRINTED_TOKEN}-)?[0-9]{{5,19}}|(?:[0-9]{{4}}-00-)?M{_PRINTED_TOKEN})")


def _token(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii").rstrip("=")


def issuer_for_node(node_id: str) -> str:
    """인증서 지문 전체에서 인쇄용 128비트 발행처를 얻는다."""
    if not isinstance(node_id, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", node_id):
        raise ValueError("PC 인증서 지문을 확인하세요.")
    return _token(hashlib.sha256(b"dg.peer.issuer/1\0" + bytes.fromhex(node_id)).digest()[:16])


def current_issuer(con) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (_ISSUER_KEY,)).fetchone()
    if row is None:
        return None
    if not isinstance(row[0], str) or not re.fullmatch(r"[A-Z2-7]{25}[AEIMQUY4]", row[0]):
        raise ValueError("PC 발행번호 식별자가 손상되었습니다. 백업을 확인하세요.")
    return row[0]


def enable(con, node_id: str) -> str:
    """최초 참여 때 한 번 발급한다. 역할 변경·재연결 뒤에도 기존 발행처를 쓴다."""
    candidate = issuer_for_node(node_id)
    con.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING", (_ISSUER_KEY, candidate))
    return current_issuer(con)


def participated(con) -> bool:
    """구버전 백업도 열 수 있게 표의 존재부터 확인한다. 중지한 PC도 참여 이력이 있다."""
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('meta','peer_local')")}
    if "meta" in tables and con.execute("SELECT 1 FROM meta WHERE key=?", (_ISSUER_KEY,)).fetchone():
        return True
    return "peer_local" in tables and con.execute("SELECT 1 FROM peer_local LIMIT 1").fetchone() is not None


def rotate_after_restore(con):
    """원본 PC가 백업 이후에 인쇄한 번호를 다시 쓰지 않도록 복원본에 새 발행처를 남긴다."""
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_ISSUER_KEY, _token(secrets.token_bytes(16))))


# ------------------------------------------------------------------ 백업 복원 뒤 번호 건너뛰기
# 복원한 DB는 백업 뒤에 나간 번호를 모른다. 복원할 때 meta에 백업의 마지막 기록 시각과 복원 시각을 적어 두고, 번호 계열(날짜별
# 접수번호, 연도·동별 부과번호, 팀·수거일별 목록 갱신본)마다 복원 뒤 처음 낼 때 한 번 건너뛴다. 그다음부터는 다시 하나씩 늘어난다.
# 건너뛰는 수 = 1,000 + 백업의 마지막 기록부터 복원까지 흐른 분(그 계열이 시작한 뒤만). 1,000은 한꺼번에 등록한 접수까지, 분은
# 그동안의 평소 접수(1분에 하나)까지 덮는다. 시간에 따라 커지므로 같은 백업을 나중에 다른 PC에 또 복원해도 앞 복원본이 낸
# 번호보다 뒤에서 시작한다. 바꾸기 전 DB를 읽을 수 있으면 거기 남은 번호(tops)도 정확히 피한다.
_RESTORED_KEY = "restored_number_skip_v1"  # {"restores": [[마지막 기록, 복원 시각]…], "tops": 바꾸기 전 DB의 번호, "done": 이미 건너뛴 계열}
_RESTORE_GAP = 1000
_LIST_AHEAD_DAYS = 14  # 목록은 수거일 14일 전부터 만든다고 본다. 더 먼 수거일의 목록은 건너뛰지 않는다.
_KST = dt.timezone(dt.timedelta(hours=9))


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _columns(con, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _starts(day: str, days_before: int = 0) -> dt.datetime | None:
    """번호 계열이 시작하는 시각(그날 0시, 한국 시간). 날짜로 읽을 수 없으면 None(백업 뒤 전체를 센다)."""
    try:
        return dt.datetime.combine(dt.date.fromisoformat(day) - dt.timedelta(days=days_before), dt.time(), _KST)
    except (ValueError, OverflowError):
        return None


def _restored_state(con) -> dict | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (_RESTORED_KEY,)).fetchone() if _columns(con, "meta") else None
    return json.loads(row[0]) if row else None


def issued_numbers(con) -> dict[str, int]:
    """이 DB가 아는 번호 계열마다 가장 큰 번호. 표·열이 없는 옛 DB도 읽는다."""
    tops = dict((_restored_state(con) or {}).get("tops", {}))
    found, columns = {}, _columns(con, "request")
    for column, prefix, pattern in (
            ("receipt_no", "substr(receipt_no,1,12)", "DG-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-*"),
            ("levy_no", "substr(levy_no,1,5+instr(substr(levy_no,6),'-'))", "[0-9][0-9][0-9][0-9]-?*-*")):
        if column in columns:
            for value, in con.execute(f"SELECT DISTINCT {prefix} FROM request WHERE {column} GLOB ?", (pattern,)).fetchall():
                found[value] = _highest(con, column, value)
    if "assign_ver" in _columns(con, "assignment_batch"):
        for crew, day, top in con.execute("SELECT crew_id,work_date,max(assign_ver) FROM assignment_batch GROUP BY crew_id,work_date"):
            found[_list_series(crew, day)] = top
    for series, top in found.items():
        tops[series] = max(top, tops.get(series, 0))
    return tops


def _last_activity(con) -> dt.datetime | None:
    """백업에 남은 마지막 기록 시각(백업한 시각보다 늦지 않음)."""
    stamps = []
    for table, column in (("audit_log", "at"), ("request", "updated_at")):
        if column in _columns(con, table):
            value = con.execute(f"SELECT max({column}) FROM {table} WHERE {column} GLOB '[0-9][0-9][0-9][0-9]-*'").fetchone()[0]
            try:
                stamp = dt.datetime.fromisoformat(value)
            except (TypeError, ValueError):
                continue
            stamps.append(stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc))
    return max(stamps, default=None)


def _gap(restore, start: dt.datetime | None) -> int:
    """start에 시작한 계열이 그 복원 때문에 건너뛸 수. 복원한 뒤에 시작하는 날짜·연도의 번호는 아직 아무도 쓰지 않았다."""
    since, at = (dt.datetime.fromisoformat(value) for value in restore)
    if start is not None:
        if start > at:
            return 0
        since = max(since, start)
    return _RESTORE_GAP + max(0, int((at - since).total_seconds() // 60))


def mark_restored(con, issued: dict[str, int]) -> dict[str, int]:
    """복원본에 이번 복원을 적는다. issued는 복원으로 바뀔 DB의 번호(issued_numbers, 없으면 빈 값).
    오늘 접수·올해 부과·오늘 목록에서 건너뛸 수를 돌려준다(발행처를 쓰는 PC는 목록만)."""
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    at = _utc_now()
    own = issued_numbers(con)
    state = _restored_state(con) or {"restores": [], "tops": {}, "done": {}}
    restore = [(_last_activity(con) or at).isoformat(), at.isoformat()]
    state["restores"].append(restore)
    state["tops"].update({series: top for series, top in issued.items() if top > own.get(series, 0)})
    con.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_RESTORED_KEY, json.dumps(state)))
    today = at.astimezone(_KST).date().isoformat()
    skipped = {"list": _gap(restore, _starts(today, _LIST_AHEAD_DAYS))}
    if current_issuer(con) is None:
        skipped.update(receipt=_gap(restore, _starts(today)), levy=_gap(restore, _starts(today[:4] + "-01-01")))
    return skipped


def _after_restore(con, series: str, highest: int, start: dt.datetime | None) -> int:
    """이 계열의 마지막 번호로 볼 값. 복원한 적이 없으면 highest 그대로. 번호를 저장하는 트랜잭션 안에서 부른다."""
    state = _restored_state(con)
    if state is None:
        return highest
    applied, floor = state["done"].get(series, (0, 0))
    top = max(highest, floor, state["tops"].get(series, 0))
    gap = sum(_gap(restore, start) for restore in state["restores"][applied:])
    if gap:
        top += gap
        state["done"][series] = (len(state["restores"]), top)
        con.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(state), _RESTORED_KEY))
    return top


def _list_series(crew_id: str, work_date: str) -> str:
    return f"list:{crew_id}:{work_date}"


def next_list_version(con, crew_id: str, work_date: str) -> int:
    """팀의 그날 목록 갱신본 번호(지난 최대 + 1). 휴대폰은 이미 받은 것보다 작은 번호의 목록을 받지 않는다."""
    highest = con.execute("SELECT MAX(assign_ver) FROM assignment_batch WHERE crew_id=? AND work_date=?", (crew_id, work_date)).fetchone()[0] or 0
    return _after_restore(con, _list_series(crew_id, work_date), highest, _starts(work_date, _LIST_AHEAD_DAYS)) + 1


def _printed(token: str) -> str:
    return token[:13] + "-" + token[13:]


def _highest(con, column: str, prefix: str) -> int:
    # prefix는 '-'로 끝난다. 고유 색인의 범위에서 같은 발행처의 순수 숫자만 비교한다.
    # 길이·문자 순서로 비교하므로 긴 휴대폰 번호도 SQLite 정수 범위에서 잘리지 않는다.
    start = len(prefix) + 1
    highest = con.execute(f"""SELECT ltrim(substr({column},?), '0') AS serial FROM request
            WHERE {column}>=? AND {column}<? AND substr({column},?) NOT GLOB '*[^0-9]*'
            ORDER BY length(serial) DESC, serial DESC LIMIT 1""", (start, prefix, prefix[:-1] + ".", start)).fetchone()
    return int(highest[0] or 0) if highest else 0


def next_receipt_no(con, day: str) -> str:
    issuer = current_issuer(con)
    prefix = f"DG-{day}-"
    if issuer:
        prefix += "P" + _printed(issuer) + "-"
    last = _highest(con, "receipt_no", prefix)
    if not issuer:  # 발행처를 쓰는 PC는 복원할 때 새 발행처를 받아 이미 겹치지 않는다
        last = _after_restore(con, prefix, last, _starts(day))
    return f"{prefix}{last + 1:04d}"


def _mobile_token(request_id: str) -> str:
    # 단독 휴대폰에서 가져온 ID는 구버전의 문자 ID도 허용한다.
    return _printed(_token(hashlib.sha256(b"dg.peer.solo/1\0" + request_id.encode("utf-8")).digest()[:16]))


def bounded_source(original: str, request_id: str) -> str:
    """새 양식으로 이미 발행한 번호와 종전 휴대폰의 40자 상한을 함께 지원한다."""
    suffix = "-M" + _mobile_token(request_id)
    base = original.removesuffix(suffix)
    if _PC_RECEIPT.fullmatch(base) or len(base) <= 40:
        return original
    return original[:40]


def mobile_receipt(original: str, request_id: str) -> str:
    """기존 휴대폰 번호를 검색·대조할 수 있게 앞에 두고 기기의 접수 ID로 구분한다."""
    suffix = "-M" + _mobile_token(request_id)
    return bounded_source(original, request_id).removesuffix(suffix) + suffix


def mobile_levy_no(source: str, received_at: str | None, request_id: str) -> str:
    """휴대폰 원본에 없는 행정동 부과 코드는 00으로 둔다. 같은 원본은 어느 PC에서나 같은 번호다."""
    try:
        stamp = dt.datetime.fromisoformat(received_at)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        year = stamp.astimezone(dt.timezone(dt.timedelta(hours=9))).strftime("%Y")
    except (TypeError, ValueError, OverflowError):
        date = re.match(r"DG-([0-9]{8})-", source)
        try:
            year = dt.date.fromisoformat(date[1]).strftime("%Y") if date else None
        except ValueError:
            year = None
    prefix = f"{year}-00-" if year else ""
    return prefix + "M" + _mobile_token(request_id)


def next_levy_no(con, year: str, dong_code: str | None, *, existing: bool = False) -> str:
    """existing: 부과번호가 없던 옛 접수에 붙이는 번호. 원래 PC가 붙인 것과 같아야 하므로 복원했어도 건너뛰지 않는다."""
    code = (dong_code or "00").strip() or "00"
    prefix = f"{year}-{code}-"
    issuer = current_issuer(con)
    if issuer:
        prefix += "P" + _printed(issuer) + "-"
    last = _highest(con, "levy_no", prefix)
    if not issuer and not existing:
        last = _after_restore(con, prefix, last, _starts(f"{year}-01-01"))
    return f"{prefix}{last + 1:05d}"


def valid_levy_no(value: str) -> bool:
    """대사 예외 기록에 남길 수 있는 구형·PC·휴대폰 부과번호만 확인한다."""
    return bool(_LEVY.fullmatch(value))
