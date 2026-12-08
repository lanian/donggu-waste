"""승인된 두 업무 지점에만 공개 연결카드를 소개한다. 소개와 접수 열람 승인은 별도로 저장한다."""
from __future__ import annotations

import hashlib
import json
import re

from dgpc import peer_transport
from dgpc.core import UserError, audit, one, rows, tx

MAX_CARDS = 64
WIRE_FIELDS = {"node_id", "cert_pem", "host", "port", "label", "issuer", "offer"}


def setup_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS peer_intro_pair(
        first TEXT NOT NULL REFERENCES peer_partner(node_id) ON DELETE CASCADE,
        second TEXT NOT NULL REFERENCES peer_partner(node_id) ON DELETE CASCADE,
        offer TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
        PRIMARY KEY(first,second), CHECK(first < second))""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_intro_inbox(
        via TEXT NOT NULL REFERENCES peer_partner(node_id) ON DELETE CASCADE,
        node_id TEXT NOT NULL, offer TEXT NOT NULL, card TEXT NOT NULL, dismissed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(via,node_id))""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_intro_capability(
        node_id TEXT PRIMARY KEY REFERENCES peer_partner(node_id) ON DELETE CASCADE, supported INTEGER NOT NULL)""")
    con.execute("""CREATE VIEW IF NOT EXISTS peer_intro_ready AS
        SELECT p.node_id,p.cert_pem,p.host,p.port,p.label,p.issuer FROM peer_partner p
        JOIN peer_intro_capability c ON c.node_id=p.node_id AND c.supported=1
        WHERE p.state IN ('OK','SYNCING','WAITING') AND julianday(p.last_ok)>=julianday('now','-30 days')""")


def settings(con):
    pairs = rows(con, "SELECT first,second FROM peer_intro_pair WHERE blocked=0 ORDER BY first,second")
    exclusions = rows(con, "SELECT first,second FROM peer_intro_pair WHERE blocked=1 ORDER BY first,second")
    pending = rows(con, """SELECT i.via,i.card FROM peer_intro_inbox i JOIN peer_intro_ready p ON p.node_id=i.via
                           WHERE i.dismissed=0 ORDER BY p.label,i.node_id""")
    return {"introduction_pairs": pairs, "introduction_exclusions": exclusions,
            "introductions": [{"via": i["via"], "card": json.loads(i["card"])} for i in pending]}


def set_automatic(con, data):
    if not isinstance(data, dict) or data.keys() != {"enabled"} or type(data["enabled"]) is not bool:
        raise UserError("자동 소개를 켤지 선택하세요.")
    enabled = int(data["enabled"])
    with tx(con):
        if not one(con, "SELECT 1 FROM peer_local WHERE enabled=1"):
            raise UserError("먼저 이 PC의 동기화를 시작하세요.")
        if con.execute("UPDATE peer_local SET auto_introductions=? WHERE enabled=1 AND auto_introductions<>?",
                       (enabled, enabled)).rowcount:
            audit(con, "peer", "local", "AUTO_INTRO_ON" if enabled else "AUTO_INTRO_OFF")


def _node(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise UserError("소개할 지점을 확인하세요.")
    return value


def introduce(con, data):
    if not isinstance(data, dict) or type(data.get("withdraw", False)) is not bool:
        raise UserError("소개할 두 지점을 선택하세요.")
    first, second = sorted((_node(data.get("first")), _node(data.get("second"))))
    if first == second:
        raise UserError("서로 다른 지점 두 곳을 선택하세요.")
    with tx(con):
        local = one(con, "SELECT auto_introductions FROM peer_local WHERE enabled=1")
        if not local:
            raise UserError("먼저 이 PC의 동기화를 시작하세요.")
        pair = one(con, "SELECT blocked FROM peer_intro_pair WHERE first=? AND second=?", (first, second))
        ready = con.execute("SELECT COUNT(*) FROM peer_intro_ready WHERE node_id IN (?,?)", (first, second)).fetchone()[0] == 2
        if data.get("withdraw"):
            if local["auto_introductions"] and (pair or ready):
                changed = con.execute("""INSERT INTO peer_intro_pair(first,second,blocked) VALUES(?,?,1)
                    ON CONFLICT(first,second) DO UPDATE SET blocked=1 WHERE blocked=0""", (first, second)).rowcount
            else:
                changed = con.execute("DELETE FROM peer_intro_pair WHERE first=? AND second=? AND blocked=0", (first, second)).rowcount
        else:
            if not ready:
                raise UserError("직접 동기화가 확인된 지점 두 곳을 선택하세요.")
            if pair and not pair["blocked"]:
                return
            for node in (first, second):
                count = con.execute("SELECT COUNT(*) FROM peer_intro_pair WHERE blocked=0 AND (first=? OR second=?)",
                                    (node, node)).fetchone()[0]
                if count >= MAX_CARDS:
                    raise UserError("기존 소개를 철회한 뒤 새 지점을 소개하세요.")
            changed = con.execute("""INSERT INTO peer_intro_pair(first,second) VALUES(?,?)
                ON CONFLICT(first,second) DO UPDATE SET blocked=0,offer=excluded.offer WHERE blocked=1""", (first, second)).rowcount
        if changed:
            audit(con, "peer", first, "WITHDRAW_INTRO" if data.get("withdraw") else "INTRODUCE", {"other": second})


def outbound(con, recipient):
    local = one(con, "SELECT node_id,auto_introductions FROM peer_local WHERE enabled=1")
    if not local or not one(con, "SELECT 1 FROM peer_intro_ready WHERE node_id=?", (recipient,)):
        return []
    if local["auto_introductions"]:
        candidates = rows(con, "SELECT * FROM peer_intro_ready WHERE node_id<>? ORDER BY node_id LIMIT ?",
                          (recipient, MAX_CARDS + 1))
        if len(candidates) <= MAX_CARDS:
            choices = {row["other"]: row for row in rows(con, """SELECT CASE WHEN first=? THEN second ELSE first END AS other,
                offer,blocked FROM peer_intro_pair WHERE first=? OR second=?""", (recipient, recipient, recipient))}
            cards = []
            for card in candidates:
                choice = choices.get(card["node_id"])
                if choice and choice["blocked"]:
                    continue
                if choice:
                    offer = choice["offer"]
                else:
                    # 거절한 같은 제안은 재시작·재연결 후에도 알아볼 수 있게 한다.
                    first, second = sorted((recipient, card["node_id"]))
                    pair_id = f"auto-intro-v1|{local['node_id']}|{first}|{second}"
                    offer = hashlib.sha256(pair_id.encode("ascii")).hexdigest()[:32]
                cards.append({**card, "offer": offer})
            return cards
    # 모든 상대에게 전체 후보를 실을 수 없을 때는 명시적으로 등록한 소개를 계속 보낸다.
    return rows(con, """SELECT p.*,i.offer FROM peer_intro_pair i
        JOIN peer_intro_ready p ON p.node_id=CASE WHEN i.first=? THEN i.second ELSE i.first END
        WHERE i.blocked=0 AND (i.first=? OR i.second=?) ORDER BY p.node_id""", (recipient, recipient, recipient))


def receive(con, via, cards, local):
    """상호 인증한 상대가 보낸 소개 목록으로 이 상대의 받은 편지함만 갱신한다."""
    supported = isinstance(cards, list) and len(cards) <= MAX_CARDS
    con.execute("""INSERT INTO peer_intro_capability(node_id,supported) VALUES(?,?)
        ON CONFLICT(node_id) DO UPDATE SET supported=excluded.supported WHERE supported<>excluded.supported""",
                (via, int(supported)))
    if not supported:
        cards = []
    partners = {row[0] for row in con.execute("SELECT node_id FROM peer_partner")}
    accepted = {}
    for card in cards:
        if not isinstance(card, dict) or card.keys() != WIRE_FIELDS or not isinstance(card["node_id"], str):
            continue
        offer = card["offer"]
        if card["node_id"] in (local["node_id"], via) or not isinstance(offer, str) or not re.fullmatch(r"[0-9a-f]{32}", offer):
            continue
        label, issuer = card["label"], card["issuer"]
        if (not isinstance(label, str) or not 1 <= len(label.strip()) <= 50 or any(ord(c) < 32 for c in label)
                or not isinstance(issuer, str) or not re.fullmatch(r"[A-Z2-7]{25}[AEIMQUY4]", issuer)):
            continue
        try:
            pub = peer_transport.validate_card({key: card[key] for key in ("node_id", "cert_pem", "host", "port")})
        except (ValueError, TypeError):
            continue
        accepted[pub["node_id"]] = (offer, json.dumps({**pub, "label": label.strip(), "issuer": issuer}, ensure_ascii=False))
    current = (via, json.dumps(list(accepted)))
    con.execute("DELETE FROM peer_intro_inbox WHERE via=? AND dismissed=0 AND node_id NOT IN (SELECT value FROM json_each(?))", current)
    con.execute("""UPDATE peer_intro_inbox SET card='' WHERE via=? AND dismissed=1 AND card<>''
        AND node_id NOT IN (SELECT value FROM json_each(?))""", current)
    # 같은 제안의 거절을 재시도로 되돌리지 않는다. 철회 후 새로 등록한 소개는 오프라인이던 지점도 다시 검토한다.
    con.executemany("""INSERT INTO peer_intro_inbox(via,node_id,offer,card,dismissed) VALUES(?,?,?,?,?)
        ON CONFLICT(via,node_id) DO UPDATE SET offer=excluded.offer,card=excluded.card,
        dismissed=CASE WHEN offer<>excluded.offer THEN excluded.dismissed ELSE MAX(dismissed,excluded.dismissed) END
        WHERE offer<>excluded.offer OR card<>excluded.card OR dismissed<excluded.dismissed""",
                    [(via, node, offer, card, int(node in partners)) for node, (offer, card) in accepted.items()])


def require_pending(con, via, card):
    candidate = one(con, """SELECT i.card FROM peer_intro_inbox i JOIN peer_intro_ready p ON p.node_id=i.via
        WHERE i.via=? AND i.node_id=? AND i.dismissed=0""", (_node(via), card["node_id"]))
    if not candidate or json.loads(candidate["card"]) != card:
        raise UserError("소개가 철회되었거나 연결카드가 바뀌었습니다. 상태를 새로 고친 뒤 다시 확인하세요.")


def dismiss(con, data):
    if not isinstance(data, dict):
        raise UserError("거절할 지점 소개를 확인하세요.")
    via, node = _node(data.get("via")), _node(data.get("node_id"))
    with tx(con):
        if con.execute("UPDATE peer_intro_inbox SET dismissed=1 WHERE via=? AND node_id=? AND dismissed=0",
                       (via, node)).rowcount:
            audit(con, "peer", node, "DISMISS_INTRO", {"via": via})


def forget(con, node):
    con.execute("DELETE FROM peer_intro_pair WHERE first=? OR second=?", (node, node))
    con.execute("DELETE FROM peer_intro_inbox WHERE via=?", (node,))
    con.execute("UPDATE peer_intro_inbox SET dismissed=1 WHERE node_id=?", (node,))
    con.execute("DELETE FROM peer_intro_capability WHERE node_id=?", (node,))
