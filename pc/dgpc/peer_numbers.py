"""동기화에 참여한 PC의 오프라인 접수·부과번호. 발행처는 접수 원본과 함께 보존한다."""
import base64
import datetime as dt
import hashlib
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


def _printed(token: str) -> str:
    return token[:13] + "-" + token[13:]


def _next_serial(con, column: str, prefix: str, width: int) -> str:
    # prefix는 '-'로 끝난다. 고유 색인의 범위에서 같은 발행처의 순수 숫자만 비교한다.
    # 길이·문자 순서로 비교하므로 긴 휴대폰 번호도 SQLite 정수 범위에서 잘리지 않는다.
    start = len(prefix) + 1
    highest = con.execute(f"""SELECT ltrim(substr({column},?), '0') AS serial FROM request
            WHERE {column}>=? AND {column}<? AND substr({column},?) NOT GLOB '*[^0-9]*'
            ORDER BY length(serial) DESC, serial DESC LIMIT 1""", (start, prefix, prefix[:-1] + ".", start)).fetchone()
    n = int(highest[0] or 0) + 1 if highest else 1
    return f"{prefix}{n:0{width}d}"


def next_receipt_no(con, day: str) -> str:
    issuer = current_issuer(con)
    prefix = f"DG-{day}-"
    if issuer:
        prefix += "P" + _printed(issuer) + "-"
    return _next_serial(con, "receipt_no", prefix, 4)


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


def next_levy_no(con, year: str, dong_code: str | None) -> str:
    code = (dong_code or "00").strip() or "00"
    prefix = f"{year}-{code}-"
    issuer = current_issuer(con)
    if issuer:
        prefix += "P" + _printed(issuer) + "-"
    return _next_serial(con, "levy_no", prefix, 5)


def valid_levy_no(value: str) -> bool:
    """대사 예외 기록에 남길 수 있는 구형·PC·휴대폰 부과번호만 확인한다."""
    return bool(_LEVY.fullmatch(value))
