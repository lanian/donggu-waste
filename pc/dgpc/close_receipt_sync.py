"""승인한 본청·동 PC 사이에서 마감 확인증을 교환한다. 기존 접수 교환에 선택적으로 붙인다.

장부 키가 현재 TLS 연결의 양쪽 인증서 지문과 공유 범위에 서명한다. 양방향 모두
해당 동이 허용된 경우에만 발급 원본 또는 그 원본에 대한 본청 보관본을 전송한다.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets

from dgpc import close_receipt_store as proofs
from dgpc.core import one, rows


PAGE = 24
_LIMIT = 2**63 - 1
_REQUEST = "peer-close-request-v1"
_RESPONSE = "peer-close-response-v1"
_KEYS = {"v", "src", "dst", "home", "grant", "ledger", "target", "nonce", "after", "page", "sig"}


def setup_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS peer_close_receipt_link(
        node_id TEXT PRIMARY KEY REFERENCES peer_partner(node_id) ON DELETE CASCADE,
        ledger TEXT NOT NULL, home TEXT NOT NULL, remote_grant TEXT NOT NULL,
        supported INTEGER NOT NULL, received INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0)""")
    # 이전 버전에서 받은 목록은 서명과의 선후 관계를 알 수 없다. 다음 완전 수신 전까지 0으로 둔다.
    for table, column, definition in (
        ("peer_close_source", "receipt_through", "INTEGER NOT NULL DEFAULT 0"),
        ("peer_close_source", "receipt_mark", "TEXT"),
        ("peer_close_day", "receipt_through", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if not any(col[1] == column for col in con.execute(f"PRAGMA table_info({table})")):
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    con.execute("UPDATE peer_close_source SET receipt_mark=complete_mark WHERE receipt_mark IS NULL AND complete_mark IS NOT NULL")


def receipt_watermark(con):
    """새 목록을 요청하기 전에 로컬에 있던 확인증의 마지막 행 번호. 상대에게 전송하지 않는다."""
    return con.execute("SELECT COALESCE(MAX(id),0) FROM close_receipt_copy").fetchone()[0]


def witnessed_rounds_through(con, copy, through):
    """검증한 보관본과 같은 원본·본청·날짜에서, 해당 목록보다 먼저 알았던 회차만 읽는다."""
    statement = copy["statement"]
    return {r[0] for r in con.execute("""SELECT seq FROM close_receipt_copy WHERE issued=1
        AND origin=? AND witness=? AND dong=? AND work_date=? AND id<=?""",
        (statement["origin"], copy["witness"], statement["dong"], statement["work_date"], through))}


def forget(con, node):
    con.execute("DELETE FROM peer_close_receipt_link WHERE node_id=?", (node,))


def _link(con, node):
    return one(con, "SELECT * FROM peer_close_receipt_link WHERE node_id=?", (node,))


def _permission(row):
    return (row["ledger"], row["home"], row["remote_grant"], bool(row["supported"])) if row else None


def reply_is_current(con, node, before, incoming):
    """반대 방향 교환에서 먼저 도착한 새로운 권한을 늦은 응답이 되돌릴 수 없게 한다."""
    current = _permission(_link(con, node))
    if current == before:
        return True
    if isinstance(incoming, dict) and incoming.get("v") == 1:
        return current == (incoming.get("ledger"), incoming.get("home"), incoming.get("grant"), True)
    return current is not None and current[3] is False


def _dong(home, grant, remote_home, remote_grant):
    if (home == "*") == (remote_home == "*"):
        return None
    dong = remote_home if home == "*" else home
    return dong if dong and grant in ("*", dong) and remote_grant in ("*", dong) else None


def bindings(con):
    current = rows(con, """SELECT b.*,l.scope AS local_home,p.scope AS local_grant
        FROM peer_close_receipt_link b JOIN peer_partner p ON b.node_id=p.node_id
        JOIN peer_local l ON l.id=1 AND l.enabled=1 WHERE p.state<>'REVOKED' ORDER BY p.label,p.node_id""")
    return [{"node_id": r["node_id"], "ledger": r["ledger"], "home": r["home"], "supported": bool(r["supported"])}
            for r in current if _dong(r["local_home"], r["local_grant"], r["home"], r["remote_grant"])]


def _legacy(con, peer_id, home, grant):
    con.execute("""INSERT INTO peer_close_receipt_link(node_id,ledger,home,remote_grant,supported)
        VALUES(?,'',?,?,0) ON CONFLICT(node_id) DO UPDATE SET supported=0,
        home=excluded.home,remote_grant=excluded.remote_grant,received=0,sent=0""", (peer_id, home, grant))


def _bind(con, incoming):
    node = incoming["src"]
    link = _link(con, node)
    if link and link["ledger"] and link["ledger"] != incoming["ledger"]:
        raise ValueError("승인된 PC의 마감 장부가 바뀌었습니다. 연결을 다시 승인하세요.")
    if not link or not link["supported"] or (
        link["home"], link["remote_grant"]
    ) != (incoming["home"], incoming["grant"]):
        # 상대가 먼저 새 담당 동을 알려도 이전 동의 목록으로 새 동을 마감 처리하지 않는다.
        cached = one(con, "SELECT home,scope FROM peer_close_source WHERE peer_id=?", (node,))
        if cached and (cached["home"] != incoming["home"] or
                       (cached["scope"] and incoming["grant"] not in ("*", cached["scope"]))):
            from dgpc import peer_close
            peer_close.clear_peer(con, node)
        con.execute("""INSERT INTO peer_close_receipt_link(node_id,ledger,home,remote_grant,supported)
            VALUES(?,?,?,?,1) ON CONFLICT(node_id) DO UPDATE SET ledger=excluded.ledger,home=excluded.home,
            remote_grant=excluded.remote_grant,supported=1,received=0,sent=0""",
            (node, incoming["ledger"], incoming["home"], incoming["grant"]))
        link = _link(con, node)
    return link


def _number(value):
    return type(value) is int and 0 <= value <= _LIMIT


def _hex(value, length):
    return isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value) is not None


def _scope_name(value):
    return isinstance(value, str) and 1 <= len(value) <= 100 and value == value.strip() and value.isprintable()


def _signed_fields(message):
    raw = json.dumps({k: v for k, v in message.items() if k != "sig"}, sort_keys=True,
                     ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return {"sha256": hashlib.sha256(raw).hexdigest()}


def _validate(message, purpose, local, peer, nonce=None):
    if not isinstance(message, dict) or message.keys() != _KEYS:
        raise ValueError("마감 확인증 교환 형식")
    if (type(message["v"]) is not int or message["v"] != 1 or message["src"] != peer["node_id"]
            or message["dst"] != local["node_id"] or not _hex(message["ledger"], 64)
            or not _hex(message["nonce"], 32) or (nonce is not None and nonce != message["nonce"])
            or not _scope_name(message["home"]) or not _scope_name(message["grant"])
            or not _number(message["after"]) or not _hex(message["sig"], 128)
            or not proofs.verify(message["ledger"], purpose, _signed_fields(message), message["sig"])):
        raise ValueError("마감 장부 서명 또는 연결 정보가 일치하지 않습니다.")
    page = message["page"]
    if page is None:
        return
    if (not isinstance(page, dict) or page.keys() != {"after", "items", "more"}
            or not _number(page["after"]) or type(page["more"]) is not bool
            or not isinstance(page["items"], list) or len(page["items"]) > PAGE
            or (page["more"] and len(page["items"]) != PAGE)):
        raise ValueError("마감 확인증 목록 형식")
    last_id = page["after"]
    for pair in page["items"]:
        if (not isinstance(pair, list) or len(pair) != 2 or not _number(pair[0])
                or pair[0] <= last_id or not isinstance(pair[1], dict)):
            raise ValueError("마감 확인증 순서")
        last_id = pair[0]


def _documents(con, local, remote_ledger, dong, after, limit):
    from dgpc import close_receipt_recovery as recovery
    if local["scope"] == "*":
        return recovery.issued_page(con, remote_ledger, dong, after, limit)
    return recovery.district_page(con, remote_ledger, dong, after, limit)


def _page(con, local, ledger, dong, after):
    docs = _documents(con, local, ledger, dong, after, PAGE + 1)
    return {"after": after, "items": [[number, doc] for number, doc in docs[:PAGE]], "more": len(docs) > PAGE}


def _message(con, local, peer, purpose, *, target, nonce, after, page):
    message = {"v": 1, "src": local["node_id"], "dst": peer["node_id"], "home": local["scope"],
               "grant": peer["scope"], "ledger": proofs.identity(con), "target": target,
               "nonce": nonce, "after": after, "page": page}
    message["sig"] = proofs.sign(con, purpose, _signed_fields(message))
    return message


def prepare_request(con, local, peer, *, probe):
    b = _link(con, peer["node_id"])
    target, received, page = "", 0, None
    if b and b["supported"]:
        target = b["ledger"]
        dong = _dong(local["scope"], peer["scope"], b["home"], b["remote_grant"])
        if dong:
            received = b["received"]
            if not probe:
                page = _page(con, local, target, dong, b["sent"])
    packet = _message(con, local, peer, _REQUEST, target=target, nonce=secrets.token_hex(16), after=received, page=page)
    return packet, _permission(b)


def _apply(con, local, remote, link, dong):
    """Ack란 마지막으로 실제 검증·저장한 상대의 행 번호다. 유실됐던 응답은 다시 보낼 수 있다."""
    page = remote["page"]
    received = link["received"]
    if page is None or page["after"] > received:
        return received
    for number, doc in page["items"]:
        if number <= received:
            continue
        if local["scope"] == "*":
            if "statement" in doc:
                from dgpc import close_receipt_recovery
                close_receipt_recovery.restore_issued(con, doc, remote["ledger"], dong)
            else:
                proofs.witness(con, doc, remote["ledger"], dong)
        else:
            proofs.accept(con, doc, remote["ledger"], dong)
        received = number
    return received


def _advance(con, node, received, sent):
    con.execute("UPDATE peer_close_receipt_link SET received=?,sent=? WHERE node_id=?",
                (received, sent, node))


def answer(con, local, peer, incoming, requested_home, agreed_scope, restart):
    if not isinstance(incoming, dict) or type(incoming.get("v")) is not int or incoming["v"] != 1:
        previous = _link(con, peer["node_id"])
        if previous and previous["supported"]:
            _legacy(con, peer["node_id"], requested_home, previous["remote_grant"])
        return None
    _validate(incoming, _REQUEST, local, peer)
    own = proofs.identity(con)
    if (incoming["home"] != requested_home or incoming["target"] not in ("", own)
            or (not incoming["target"] and (incoming["after"] or incoming["page"] is not None))):
        raise ValueError("마감 장부의 수신 PC 또는 업무 범위를 확인하세요.")
    if incoming["ledger"] == own:
        # 원본과 복원본이 함께 연결되면 기존 마감의 원본 중복 검사가 판정하도록 둔다.
        # 같은 장부가 자기 원본의 독립적인 수신 서명을 만들 수는 없다.
        _legacy(con, peer["node_id"], requested_home, "")
        return None
    b = _bind(con, incoming)
    dong = _dong(local["scope"], peer["scope"], incoming["home"], incoming["grant"])
    page, received = None, 0
    if dong and agreed_scope in (dong, "*"):
        # 조회 도중 승인 범위가 바뀌면 기존 발송분은 보류하고 현재 승인 범위를 먼저 교환한다.
        received = b["received"] if restart else _apply(con, local, incoming, b, dong)
        _advance(con, peer["node_id"], received, incoming["after"])
        page = _page(con, local, incoming["ledger"], dong, incoming["after"])
    return _message(con, local, peer, _RESPONSE, target=incoming["ledger"], nonce=incoming["nonce"],
                    after=received, page=page)


def receive(con, local, peer, sent, incoming, agreed_scope, remote_home):
    """현재 응답의 수신과 회신용 서명을 함께 커밋한다. 즉시 다음 쪽이 필요하면 True."""
    if not isinstance(incoming, dict) or type(incoming.get("v")) is not int or incoming["v"] != 1:
        _legacy(con, peer["node_id"], remote_home or "", agreed_scope)
        return False
    _validate(incoming, _RESPONSE, local, peer, sent["nonce"])
    if (incoming["target"] != proofs.identity(con) or incoming["ledger"] == incoming["target"]
            or (remote_home and incoming["home"] != remote_home)
            or (sent["target"] and incoming["ledger"] != sent["target"])):
        raise ValueError("마감 확인증의 응답 장부가 다릅니다.")
    link = _bind(con, incoming)
    dong = _dong(local["scope"], peer["scope"], incoming["home"], incoming["grant"])
    if not dong or agreed_scope not in (dong, "*"):
        if incoming["page"] is not None:
            raise ValueError("현재 승인 범위 밖의 마감 확인증입니다.")
        return False
    page = incoming["page"]
    if page is None or page["after"] != sent["after"]:
        raise ValueError("요청한 마감 확인증 목록과 다릅니다.")
    received = _apply(con, local, incoming, link, dong)
    acknowledged = incoming["after"]
    _advance(con, peer["node_id"], received, acknowledged)
    return bool(page["more"] or page["after"] > received
                or _documents(con, local, incoming["ledger"], dong, acknowledged, 1))


def may_send(con, local, peer, message):
    """TLS 쓰기 바로 직전에 현재 양쪽 범위와 이미 준비한 문서의 수신 장부를 다시 대조한다."""
    if (not local or not peer or message["src"] != local["node_id"] or message["dst"] != peer["node_id"]
            or message["home"] != local["scope"] or message["grant"] != peer["scope"]
            or message["ledger"] != proofs.identity(con)):
        return False
    page = message["page"]
    if not page or not page["items"]:
        return True
    link = _link(con, peer["node_id"])
    if not link or not link["supported"] or link["ledger"] != message["target"]:
        return False
    dong = _dong(local["scope"], peer["scope"], link["home"], link["remote_grant"])
    from dgpc import close_receipt_recovery
    return bool(dong) and all(close_receipt_recovery.may_release(
        doc, headquarters=local["scope"] == "*", own=message["ledger"], remote=link["ledger"], dong=dong
    ) for _, doc in page["items"])
