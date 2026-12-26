"""승인한 업무 PC끼리 변경분을 직접 교환한다. 쓰기 연결과 기존 PC 서버 잠금을 공유한다."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from dgpc import close_receipt_sync, peer_actions, peer_close, peer_introductions, peer_numbers, peer_records, peer_transport, privacy
from dgpc.core import StaleError, UserError, audit, norm_addr, norm_phone, now, one, rows, tx

LOST_SHOWN = 200  # 해제 확인 창에 보일 접수 수. 건수는 모두 센다
# 다시 연결해 보기 전의 message. '응답 없음'은 비우고, 켜져 있던 것을 아는 상대는 그 사실을 남긴다(값: NO_ANSWER, RECHECKING)
_RECHECK = "CASE WHEN peer_partner.message IN ('',?) THEN '' ELSE ? END"


class _VersionMismatch(ValueError):
    """서로 지원하는 교환 형식이 다를 때만 사용한다."""


def setup_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS peer_local(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, node_id TEXT NOT NULL,
        cert_pem TEXT NOT NULL, key_pem TEXT NOT NULL, label TEXT NOT NULL, scope TEXT NOT NULL,
        host TEXT NOT NULL, port INTEGER NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS peer_partner(
        node_id TEXT PRIMARY KEY, cert_pem TEXT NOT NULL, issuer TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
        host TEXT NOT NULL, port INTEGER NOT NULL, scope TEXT NOT NULL, grant_epoch TEXT NOT NULL,
        received_epoch TEXT NOT NULL DEFAULT '', sent_scope TEXT, sent_ack INTEGER NOT NULL DEFAULT 0,
        last_ok TEXT, state TEXT NOT NULL DEFAULT 'WAITING',
        message TEXT NOT NULL DEFAULT '')""")
    # 해제를 모르는 상대에게 자료 삭제만 통보하는 공개 인증서. 업무 자료는 보내지 않는다.
    con.execute("""CREATE TABLE IF NOT EXISTS peer_withdrawal(
        node_id TEXT PRIMARY KEY, cert_pem TEXT NOT NULL, until_at TEXT NOT NULL)""")
    peer_close.setup_schema(con)
    peer_actions.setup_schema(con)


def _local(con):
    return one(con, "SELECT * FROM peer_local WHERE id=1")


def _label(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > 50
        or any(ord(c) < 32 for c in value)
    ):
        raise UserError("업무 PC의 표시 이름을 1~50자로 입력하세요.")
    return value.strip()


def _scope(con, value):
    if value == "*":
        return value
    if not isinstance(value, str) or not one(con, "SELECT id FROM dong WHERE active=1 AND name=?", (value,)):
        raise UserError("자료를 공유할 본청 또는 행정동을 선택하세요.")
    return value


def _network_call(fn, *args):
    try:
        return fn(*args)
    except (ValueError, TypeError) as exc:
        raise UserError("연결 카드의 인증서와 기관망 IPv4 주소·포트를 확인하세요. 두 PC의 날짜·시각도 확인하세요.") from exc


def _issuer(con):
    return peer_numbers.current_issuer(con)


def status(con):
    local = _local(con)
    out = {
        "enabled": False,
        "label": "",
        "scope": "",
        "host": "",
        "port": 8876,
        "card": None,
        "peers": [],
        "introduction_pairs": [],
        "introduction_exclusions": [],
        "auto_introductions": False,
        "auto_introduction_limit": peer_introductions.MAX_CARDS + 1,
        "introductions": [],
        "listener_error": "",
    }
    if not local:
        return out
    out.update({k: local[k] for k in ("label", "scope", "host", "port")})
    out["enabled"] = bool(local["enabled"])
    if out["enabled"]:
        out["auto_introductions"] = bool(local["auto_introductions"])
        out["card"] = {k: local[k] for k in ("node_id", "cert_pem", "host", "port", "label")}
        out["card"]["issuer"] = _issuer(con)
    out["peers"] = rows(
        con,
        """SELECT node_id,label,host,port,scope,last_ok,state,message,
          node_id IN (SELECT node_id FROM peer_intro_ready) AS can_introduce,
          (SELECT supported FROM peer_intro_capability WHERE node_id=p.node_id) AS intro_supported,
          (SELECT count(*) FROM peer_record_head h WHERE h.scope=COALESCE(p.sent_scope,p.scope)
           AND h.seq>p.sent_ack) AS pending_out FROM peer_partner p ORDER BY label,node_id""",
    )
    if out["enabled"]:
        out.update(peer_introductions.settings(con))
    return out


def _forget_received(con, node):
    peer_records.clear_peer(con, node)
    peer_close.clear_peer(con, node)


def _clear(con, node):
    _forget_received(con, node)
    peer_actions.clear_peer(con, node)
    close_receipt_sync.forget(con, node)


def _guard_last_copies(con, nodes, confirmed) -> dict:
    """nodes 의 사본을 지우기 전에, 이 PC에서 사라지는 접수가 있으면 관리자가 목록에서 본 건수(confirmed)를 함께 보내야 넘어간다.
    백업에서 되살린 PC를 다시 연결한 뒤 옛 연결을 해제하면, 백업 뒤의 접수·수납은 이 사본이 마지막일 수 있다. 돌려주는 값은 이력에 남길 건수."""
    partners = {p["node_id"]: p for p in rows(con, "SELECT node_id,label,state,last_ok FROM peer_partner")}
    keeping = [n for n, p in partners.items() if n not in nodes and p["state"] != "REVOKED" and _current_time(p["last_ok"])]
    found = peer_records.last_copies(con, nodes, keeping)
    if not found:
        return {}
    if type(confirmed) is not int or confirmed != len(found):
        waiting = sorted({partners[x["peer_id"]]["label"] for x in found if partners[x["peer_id"]]["state"] not in ("OK", "SYNCING")})
        items = [{**{k: v for k, v in x.items() if k != "peer_id"}, "source": partners[x["peer_id"]]["label"]} for x in found[:LOST_SHOWN]]
        raise StaleError(f"지우면 이 PC에서 더 볼 수 없는 접수가 {len(found)}건 있습니다. 목록과 원본 PC를 확인한 뒤 진행하세요.",
                         lost={"count": len(found), "items": items, "waiting": waiting})
    return {"lost": len(found)}


def _forget_source(con, node):
    """그 상대가 이 PC에 주는 범위가 없거나(응답 scope "") 30일 넘게 받지 못했을 때.
    그 상대에게서 받은 것(사본·마감 목록·확인증 연결)과 그 사본을 보고 이 PC가 보낸 요청만 지운다.
    그 상대가 보낸 요청은 이 PC가 그 상대에게 준 범위로 받은 것이라 검토 대기에 남긴다(_clear 는 준 범위 변경·해제 때)."""
    _forget_received(con, node)
    peer_actions.clear_sent(con, node)
    close_receipt_sync.forget(con, node)


def reset_after_restore(con):
    """복원본에서 이전 PC 명의로 접속·승인하거나 이전 권한의 주민 자료를 다시 열 수 없게 한다."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_local'").fetchone():
        return
    # 이전 버전·중단된 복원에서 상대 목록보다 오래 남은 사본과 미결 요청도 제거한다.
    for table in (
        "peer_record_received",
        "peer_record_cursor",
        "peer_close_day",
        "peer_close_source",
        "peer_close_want",
        "peer_action",
    ):
        con.execute(f"DELETE FROM {table}")
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_close_receipt_link'").fetchone():
        con.execute("DELETE FROM peer_close_receipt_link")
    con.execute("DELETE FROM peer_partner")
    con.execute("DELETE FROM peer_withdrawal")
    con.execute("DELETE FROM peer_local")


def configure(con, data):
    if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
        raise UserError("동기화 사용 여부를 선택하세요.")
    with tx(con):
        local = _local(con)
        if not data["enabled"]:
            if local and local["enabled"]:
                nodes = [p["node_id"] for p in rows(con, "SELECT node_id FROM peer_partner")]
                lost = _guard_last_copies(con, nodes, data.get("confirm_lost"))
                con.execute("DELETE FROM peer_intro_pair")
                con.execute("DELETE FROM peer_intro_inbox")
                con.execute("DELETE FROM peer_intro_capability")
                for node in nodes:
                    _clear(con, node)
                con.execute("UPDATE peer_local SET enabled=0,auto_introductions=0 WHERE id=1")
                con.execute(
                    "UPDATE peer_partner SET grant_epoch=lower(hex(randomblob(16))),received_epoch='',sent_ack=0,sent_scope=NULL,last_ok=NULL,state='WAITING',message=''"
                )
                audit(con, "peer", "local", "DISABLE", lost or None)
            return status(con)
        host, port = _network_call(peer_transport.validate_endpoint, data.get("host"), data.get("port"))
        scope = _scope(con, data.get("scope"))
        label = _label(data.get("label"))
        lost = {}
        if local:
            if scope != local["scope"]:
                nodes = [p["node_id"] for p in rows(con, "SELECT node_id FROM peer_partner")]
                lost = _guard_last_copies(con, nodes, data.get("confirm_lost"))
                for node in nodes:
                    _clear(con, node)
                con.execute(
                    "UPDATE peer_partner SET grant_epoch=lower(hex(randomblob(16))),received_epoch='',sent_ack=0,sent_scope=NULL,last_ok=NULL,state='WAITING',message=''"
                )
            con.execute(
                "UPDATE peer_local SET enabled=1,label=?,scope=?,host=?,port=? WHERE id=1",
                (label, scope, host, port),
            )
        else:
            identity = peer_transport.create_identity()
            peer_numbers.enable(con, identity["node_id"])
            con.execute(
                """INSERT INTO peer_local(id,enabled,node_id,cert_pem,key_pem,label,scope,host,port)
                           VALUES(1,1,?,?,?,?,?,?,?)""",
                (identity["node_id"], identity["cert_pem"], identity["key_pem"], label, scope, host, port),
            )
        audit(con, "peer", "local", "CONFIGURE", lost or None)
    return status(con)


def approve(con, data):
    if not isinstance(data, dict) or not isinstance(data.get("card"), dict):
        raise UserError("상대 PC에서 내보낸 연결 카드를 선택하세요.")
    card = data["card"]
    pub = _network_call(
        peer_transport.validate_card, {k: card.get(k) for k in ("node_id", "cert_pem", "host", "port")}
    )
    scope = _scope(con, data.get("scope"))
    label = _label(data.get("label") or card.get("label"))
    issuer = card.get("issuer")
    if not isinstance(issuer, str) or not re.fullmatch(r"[A-Z2-7]{25}[AEIMQUY4]", issuer):
        raise UserError("상대 PC에서 번호 발급 정보가 포함된 연결 카드를 다시 내보내세요.")
    node = pub["node_id"]
    with tx(con):
        local = _local(con)
        if not local or not local["enabled"]:
            raise UserError("먼저 이 PC의 동기화를 시작하세요.")
        if local["node_id"] == node or issuer == _issuer(con):
            raise UserError("이 PC와 다른 발급 자격의 상대 PC를 선택하세요.")
        if one(con, "SELECT node_id FROM peer_partner WHERE issuer=? AND node_id<>?", (issuer, node)):
            raise UserError(
                "같은 번호 발급 자격을 쓰는 PC가 있습니다. 복원한 PC에서 연결 카드를 다시 발급하세요."
            )
        old = one(con, "SELECT * FROM peer_partner WHERE node_id=?", (node,))
        if "via" in data:
            peer_introductions.require_pending(con, data["via"], card)
            if old:
                raise UserError("이미 직접 연결된 지점입니다. 상태를 새로 고쳐 주세요.")
        if old and old["issuer"] != issuer:
            raise UserError("이전에 확인한 번호 발급 정보와 다릅니다. 상대 PC에서 연결 정보를 다시 확인하세요.")
        if old and (old["host"], old["port"]) != (pub["host"], pub["port"]):
            con.execute("DELETE FROM peer_intro_capability WHERE node_id=?", (node,))
        lost = {}
        if old and scope != old["scope"]:
            lost = _guard_last_copies(con, [node], data.get("confirm_lost"))
            _clear(con, node)
        if not old or scope != old["scope"]:
            epoch = secrets.token_hex(16)
        else:
            epoch = old["grant_epoch"]
        con.execute(
            f"""INSERT INTO peer_partner(node_id,cert_pem,issuer,label,host,port,scope,grant_epoch)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET label=excluded.label,host=excluded.host,
            port=excluded.port,scope=excluded.scope,grant_epoch=excluded.grant_epoch,
            received_epoch=CASE WHEN peer_partner.scope=excluded.scope THEN peer_partner.received_epoch ELSE '' END,
            sent_scope=CASE WHEN peer_partner.scope=excluded.scope THEN peer_partner.sent_scope ELSE NULL END,
            sent_ack=CASE WHEN peer_partner.scope=excluded.scope THEN peer_partner.sent_ack ELSE 0 END,
            state='WAITING',message={_RECHECK}""",
            (node, pub["cert_pem"], issuer, label, pub["host"], pub["port"], scope, epoch, peer_close.NO_ANSWER, peer_close.RECHECKING),
        )
        con.execute("DELETE FROM peer_withdrawal WHERE node_id=?", (node,))
        con.execute("UPDATE peer_intro_inbox SET dismissed=1 WHERE node_id=?", (node,))
        audit(con, "peer", node, "APPROVE", {"scope": scope, **lost})
    return status(con)


def remove(con, node, confirm_lost=None):
    if not isinstance(node, str) or not re.fullmatch(r"[0-9a-f]{64}", node):
        raise UserError("연결을 해제할 PC를 선택하세요.")
    with tx(con):
        old = one(con, "SELECT cert_pem FROM peer_partner WHERE node_id=?", (node,))
        if old:
            lost = _guard_last_copies(con, [node], confirm_lost)
            expiry = (datetime.now(timezone.utc) + timedelta(days=35)).isoformat(timespec="seconds")
            con.execute("INSERT OR REPLACE INTO peer_withdrawal VALUES(?,?,?)", (node, old["cert_pem"], expiry))
            _clear(con, node)
            peer_introductions.forget(con, node)
            con.execute("DELETE FROM peer_partner WHERE node_id=?", (node,))
            audit(con, "peer", node, "REMOVE", lost or None)
    return status(con)


def _effective(granted, requested):
    if granted == "*":
        return requested
    if requested in ("*", granted):
        return granted
    return ""


def _since():
    return (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()


def _current_time(value):
    try:
        return datetime.fromisoformat(value).timestamp() >= _since()
    except (TypeError, ValueError):
        return False


def shared_duplicates(con, phone, address, exclude_id, allowed_dongs):
    """접수할 때 알려 줄, 다른 PC에 같은 연락처나 주소로 남아 있는 미완료 접수(이 PC의 중복 찾기와 같은 기준)."""
    p, a = norm_phone(phone), norm_addr(address)
    return [{k: r[k] for k in ("id", "receipt_no", "name", "phone", "address", "planned_date", "status", "peer_id", "source_label")}
            for r in shared_records(con, allowed_dongs, "", unfinished=True)
            if r["id"] != exclude_id and ((p and r["phone"] == p) or (a and norm_addr(r["address"]) == a))]


def shared_records(con, allowed_dongs, q, requested_dong=None, *, limit=None, offset=0, unfinished=False):
    if not one(con, "SELECT 1 AS yes FROM peer_local WHERE id=1 AND enabled=1"):
        return []
    partners = {
        p["node_id"]: p["label"]
        for p in rows(con, "SELECT node_id,label,last_ok FROM peer_partner")
        if _current_time(p["last_ok"])
    }
    if requested_dong:
        if allowed_dongs is not None and requested_dong not in allowed_dongs:
            raise UserError("담당 동의 접수만 열 수 있습니다.")
        allowed_dongs = [requested_dong]
    items = peer_records.list_received(
        con, q=q, allowed_dongs=allowed_dongs, allowed_peers=partners.keys(), limit=limit, offset=offset, unfinished=unfinished
    )
    return [dict(r, source_label=partners[r["peer_id"]]) for r in items]


def shared_detail(con, node, rid, allowed_dongs):
    partner = one(
        con,
        """SELECT p.label,p.last_ok FROM peer_partner p, peer_local l
                         WHERE l.enabled=1 AND p.node_id=?""",
        (node,),
    )
    if partner and _current_time(partner["last_ok"]):
        try:
            visible = [
                p["node_id"]
                for p in rows(con, "SELECT node_id,last_ok FROM peer_partner")
                if _current_time(p["last_ok"])
            ]
            record = peer_records.get_received(
                con, node, rid, allowed_dongs=allowed_dongs, allowed_peers=visible
            )
        except (KeyError, ValueError):
            record = None
        if record and (allowed_dongs is None or record["dong"] in allowed_dongs):
            return dict(record, source_label=partner["label"])
    raise UserError("현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.")


class Runtime:
    """네트워크 대기 동안 일반 업무의 DB 잠금을 놓는다. 수신 완료 직전에 권한을 다시 본다."""

    def __init__(self, con, lock, *, interval=30):
        from .peer_pairing import Pairing
        self.con, self.lock, self.interval = con, lock, interval
        self._listen_guard = threading.Lock()
        self._sync_guard = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._listener = None
        self._bound = None
        self.listener_error = ""
        self._heard = {}  # 상대가 이 PC에 마지막으로 걸어 온 때(이 프로그램이 켜진 동안만)
        self.pairing = Pairing(con, lock, self.wake)

    def _enabled_here(self, spec):
        local = one(self.con, "SELECT host,port,node_id FROM peer_local WHERE enabled=1")
        return bool(local and (spec is None or (local["host"], local["port"], local["node_id"]) == spec))

    def authorized(self, spec=None):
        with self.lock:
            if self._stop.is_set() or not self._enabled_here(spec):
                return []
            return [
                r[0]
                for r in self.con.execute("""SELECT cert_pem FROM peer_partner UNION ALL
                SELECT cert_pem FROM peer_withdrawal WHERE julianday(until_at)>julianday('now')""")
            ]

    def may_release(self, node, request, response, spec=None):
        """전송을 시작할 때 조회 당시의 권한이 유효한지 다시 확인한다."""
        with self.lock:
            if self._stop.is_set() or not self._enabled_here(spec):
                return False
            p = one(self.con, "SELECT node_id,scope,grant_epoch FROM peer_partner WHERE node_id=?", (node,))
            if response.get("revoked") is True:
                return p is None and bool(
                    one(self.con, "SELECT 1 AS ok FROM peer_withdrawal WHERE node_id=?", (node,))
                )
            if p is None:
                return False
            if response == {"version": 1, "update_required": True}:
                return True
            epoch = hashlib.sha256((p["grant_epoch"] + "|" + request["scope"]).encode()).hexdigest()
            if not secrets.compare_digest(epoch, response.get("epoch", "")):
                return False
            if response.get("introductions") and response["introductions"] != peer_introductions.outbound(self.con, node):
                return False
            if response["closing"] and not peer_close.can_release(self.con, response["closing"]):
                return False
            if "close_proofs" in response and not close_receipt_sync.may_send(
                self.con, _local(self.con), p, response["close_proofs"]
            ):
                return False
            if response["receipts"] and not peer_actions.can_release_replies(
                self.con, node, response["scope"], response["receipts"]
            ):
                return False
            prepared = {r["id"]: r["seq"] for r in response["batch"]["changes"] if r["op"] == "upsert"}
            if not prepared:
                return True
            if privacy.purge_candidates(self.con, ids=prepared):
                return False
            latest = dict(
                self.con.execute(
                    """SELECT rid,seq FROM peer_record_head WHERE scope=?
                AND rid IN (SELECT value FROM json_each(?))""",
                    (response["scope"], json.dumps(list(prepared))),
                )
            )
            return latest == prepared

    def listen(self):
        with self._listen_guard:
            with self.lock:
                local = _local(self.con)
            spec = (
                (local["host"], local["port"], local["node_id"])
                if local and local["enabled"] and not self._stop.is_set()
                else None
            )
            if spec == self._bound:
                return
            if self._listener:
                self._listener.close()
                self._listener = None
                self._bound = None
            self.listener_error = ""
            if spec:
                try:
                    self._listener = peer_transport.start_listener(
                        local["host"],
                        local["port"],
                        local,
                        lambda: self.authorized(spec),
                        lambda node, req: self.exchange(node, req, spec),
                        validate_response=lambda node, req, response: self.may_release(
                            node, req, response, spec
                        ),
                        pairing=lambda: self.pairing.take(spec),
                    )
                except (OSError, ValueError):
                    self.listener_error = (
                        "이 PC에서 받을 주소를 열지 못했습니다. 기관망 IPv4 주소와 사용 중인 포트를 확인하세요."
                    )
                    return
                self._bound = spec

    def exchange(self, node, request, spec=None):
        # 호출자는 TLS에서 인증한 상대다. 조회 직전의 허용 범위가 실제 전송 범위다.
        with self.lock, tx(self.con):
            local = _local(self.con)
            partner = one(self.con, "SELECT * FROM peer_partner WHERE node_id=?", (node,))
            if self._stop.is_set() or not local or not self._enabled_here(spec):
                raise ValueError("사용 중지")
            if not partner:
                if one(self.con, "SELECT node_id FROM peer_withdrawal WHERE node_id=?", (node,)):
                    return {"version": 1, "revoked": True}
                raise ValueError("승인 필요")
            if not isinstance(request, dict) or type(request.get("version")) is not int:
                raise ValueError("통신 형식 확인 필요")
            if request["version"] != 1:
                return {"version": 1, "update_required": True}
            after, requested = request.get("after"), request.get("scope")
            if (
                type(after) is not int
                or not 0 <= after <= 2**63 - 1
                or not isinstance(requested, str)
                or not 1 <= len(requested) <= 100
                or request.get("issuer") != partner["issuer"]
            ):
                raise ValueError("연결 정보 확인 필요")
            scope = _effective(partner["scope"], requested)
            epoch = hashlib.sha256((partner["grant_epoch"] + "|" + requested).encode()).hexdigest()
            restart = request.get("epoch") != epoch
            cursor = 0 if restart else after
            batch = (
                peer_records.export_changes(self.con, node, scope, cursor, limit=10)
                if scope
                else {"after": 0, "upto": 0, "changes": [], "more": False}
            )
            # 복원 직후 예약 파기가 아직 돌지 않았어도 보유기간이 끝난 주민 정보는 전송하지 않는다.
            ids = [c["id"] for c in batch["changes"] if c["op"] == "upsert"]
            if ids:
                expired = {r["id"] for r in privacy.purge_candidates(self.con, ids=ids)}
                batch["changes"] = [
                    {"seq": c["seq"], "id": c["id"], "op": "delete"} if c["id"] in expired else c
                    for c in batch["changes"]
                ]
            confirmed = 0 if restart or not scope else after
            self.con.execute(
                "UPDATE peer_partner SET sent_scope=?,sent_ack=? WHERE node_id=?", (scope, confirmed, node)
            )
            self._heard[node] = time.monotonic()
            # 이 PC에서는 연결하지 못하던 상대가 걸어 왔다. 켜져 있다고 적어 두고 바로 다시 걸어 본다.
            if self.con.execute(
                "UPDATE peer_partner SET message=? WHERE node_id=? AND state='WAITING' AND message IN ('',?,?) AND last_ok IS NOT NULL",
                (peer_close.ONE_WAY, node, peer_close.NO_ANSWER, peer_close.RECHECKING),
            ).rowcount:
                self.wake()
            if request.get("request_return") is True:
                self.wake()
            receipts = (
                peer_actions.handle_incoming(self.con, node, scope, request.get("actions", []))
                if scope and not restart
                else []
            )
            wanted = request.get("want", [])
            if not isinstance(wanted, list) or len(wanted) > 64:
                raise ValueError("마감 요청 날짜를 확인하세요.")
            close = peer_close.outbound(self.con, scope, want=wanted) if scope else {}
            proof_reply = close_receipt_sync.answer(
                self.con, local, partner, request.get("close_proofs"), requested, scope, restart
            )
            return {
                "version": 1,
                "epoch": epoch,
                "scope": scope,
                "issuer": _issuer(self.con),
                "batch": batch,
                "receipts": receipts,
                "closing": close,
                **({"close_proofs": proof_reply} if proof_reply is not None else {}),
                **({"introductions": peer_introductions.outbound(self.con, node)} if request.get("want_introductions") is True else {}),
            }

    def _same_connection(self, local, partner):
        live = _local(self.con)
        current = one(self.con, "SELECT * FROM peer_partner WHERE node_id=?", (partner["node_id"],))
        return (
            not self._stop.is_set()
            and live is not None
            and bool(live["enabled"])
            and current is not None
            and all(current[k] == partner[k] for k in ("grant_epoch", "host", "port", "received_epoch"))
            and all(live[k] == local[k] for k in ("node_id", "scope", "host", "port"))
        )

    def sync_one(self, node, *, reciprocal=False):
        if not isinstance(node, str) or not re.fullmatch(r"[0-9a-f]{64}", node):
            raise UserError("동기화할 상대 PC를 선택하세요.")
        with self._sync_guard:
            received = False  # 이번에 상대의 목록을 끝까지 받았다
            for page in range(12):
                if self._stop.is_set():
                    return
                with self.lock:
                    local = _local(self.con)
                    p = one(self.con, "SELECT * FROM peer_partner WHERE node_id=?", (node,))
                    if not local or not local["enabled"] or not p:
                        raise UserError("동기화가 켜져 있고 승인된 상대 PC인지 확인하세요.")
                    cursor = peer_records.received_cursor(self.con, node)
                    receipt_through = close_receipt_sync.receipt_watermark(self.con) if local["scope"] == "*" else 0
                    # 꺼져 있던 동안 상대가 공유 범위를 바꿨을 수 있다. 첫 요청은 문서 없이 현재 권한부터 확인한다.
                    proof_request, proof_permission = close_receipt_sync.prepare_request(self.con, local, p, probe=page == 0)
                    req = {
                        "version": 1,
                        "scope": local["scope"],
                        "issuer": _issuer(self.con),
                        "epoch": p["received_epoch"],
                        "after": cursor,
                        "actions": peer_actions.outbound(self.con, node),
                        "want": peer_close.wanted(self.con, node),
                        "request_return": reciprocal and page == 0,
                        "want_introductions": page == 0,
                        "close_proofs": proof_request,
                    }

                def may_send():
                    with self.lock:
                        if not self._same_connection(local, p):
                            return False
                        if not close_receipt_sync.may_send(self.con, local, p, req["close_proofs"]):
                            return False
                        if not req["actions"]:
                            return True
                        still_authorized = {a["id"]: a for a in peer_actions.outbound(self.con, node)}
                        return all(still_authorized.get(a["id"]) == a for a in req["actions"])

                started = time.monotonic()
                try:
                    reply = peer_transport.send(
                        p["host"],
                        p["port"],
                        local,
                        p["cert_pem"],
                        req,
                        cancel=self._stop,
                        validate_request=may_send,
                    )
                    with self.lock, tx(self.con):
                        if not self._same_connection(local, p):
                            return
                        if type(reply.get("version")) is not int:
                            raise ValueError("통신 형식")
                        if reply["version"] != 1 or reply.get("update_required") is True:
                            raise _VersionMismatch()
                        if reply.get("revoked") is True:
                            _clear(self.con, node)
                            peer_introductions.forget(self.con, node)
                            self.con.execute(
                                "UPDATE peer_partner SET received_epoch='',last_ok=NULL,state='REVOKED',message='상대 PC에서 연결을 해제했습니다.' WHERE node_id=?",
                                (node,),
                            )
                            return
                        if not close_receipt_sync.reply_is_current(
                            self.con, node, proof_permission, reply.get("close_proofs")
                        ):
                            self.wake()
                            return
                        epoch, scope = reply.get("epoch"), reply.get("scope")
                        if (
                            not isinstance(epoch, str)
                            or not re.fullmatch(r"[0-9a-f]{64}", epoch)
                            or not isinstance(scope, str)
                            or (local["scope"] != "*" and scope not in ("", local["scope"]))
                            or reply.get("issuer") != p["issuer"]
                        ):
                            raise ValueError("범위")
                        if epoch != p["received_epoch"]:
                            _forget_received(self.con, node)
                        batch = reply["batch"]
                        if scope:
                            peer_records.apply_changes(self.con, node, scope, batch)
                            peer_actions.accept_replies(
                                self.con,
                                node,
                                reply["receipts"],
                                complete=not batch["more"],
                                changes=batch["changes"],
                            )
                            peer_close.ingest(
                                self.con, node, reply["closing"], complete=not batch["more"], scope=scope,
                                receipt_through=receipt_through,
                            )
                        elif batch != {"after": 0, "upto": 0, "changes": [], "more": False}:
                            raise ValueError("미승인 자료")
                        else:
                            _forget_source(self.con, node)
                        proof_more = close_receipt_sync.receive(
                            self.con, local, p, req["close_proofs"], reply.get("close_proofs"), scope,
                            reply["closing"]["source"]["home"] if scope else None,
                        )
                        if page == 0:
                            peer_introductions.receive(self.con, node, reply.get("introductions"), local)
                        new_connection = epoch != p["received_epoch"]
                        self.con.execute(
                            "UPDATE peer_partner SET received_epoch=?,last_ok=?,state=?,message='' WHERE node_id=?",
                            (epoch, now(), "SYNCING" if batch["more"] else "OK", node),
                        )
                    received = not batch["more"]
                    if not proof_more and not batch["more"] and not (new_connection and req["actions"] and scope):
                        return
                except (OSError, ValueError, KeyError, TypeError, UserError) as exc:
                    state, message = "WAITING", peer_close.NO_ANSWER
                    if isinstance(exc, (_VersionMismatch, peer_close.PeerVersionError)):
                        state, message = (
                            "UPDATE_REQUIRED",
                            "두 PC의 프로그램을 같은 버전으로 업데이트한 뒤 동기화하세요.",
                        )
                    elif isinstance(exc, OSError):
                        # 접속하지 못한 때만 꺼진 PC일 수 있다. 접속한 뒤의 인증·수신 실패는 켜져 있는 상대다.
                        if not isinstance(exc, peer_transport.NoAnswer):
                            message = peer_close.UNFINISHED
                    else:
                        # 연결·인증·수신 오류는 모두 OSError다. 그 밖은 받은 자료를 반영하지 못한 경우라 주소 안내가 맞지 않는다.
                        message = "연결은 됐지만 상대 PC에서 받은 자료를 반영하지 못했습니다. 두 PC의 프로그램 버전이 같은지 확인하세요."
                    with self.lock:
                        # 방금 목록을 끝까지 받은 뒤 확인증·요청을 주고받다 끊긴 것은 가진 자료를 의심할 이유가 아니다. 다음 주기에 다시 한다.
                        if self._same_connection(local, p) and not (received and message == peer_close.UNFINISHED):
                            seen = one(self.con, "SELECT message,last_ok FROM peer_partner WHERE node_id=?", (node,))
                            if message == peer_close.NO_ANSWER and seen["last_ok"]:
                                # 마지막으로 온전히 받은 뒤 켜져 있던 것을 안 상대는, 다시 받을 때까지 꺼진 PC로 되돌리지 않는다
                                if seen["message"] == peer_close.ONE_WAY or self._heard.get(node, started) > started:
                                    message = peer_close.ONE_WAY
                                elif seen["message"] not in ("", message):
                                    message = peer_close.UNFINISHED
                            self.con.execute(
                                "UPDATE peer_partner SET state=?,message=? WHERE node_id=?",
                                (state, message, node),
                            )
                    raise UserError(message) from exc
            self._wake.set()

    def start(self):
        if self._thread is None:
            # 지난 실행 때 남은 '응답 없음'으로 이미 켜져 있는 상대 PC를 건너뛰고 마감하지 않도록, 이번에 다시 연결해 본 뒤 적는다.
            with self.lock:
                self.con.execute(f"UPDATE peer_partner SET message={_RECHECK} WHERE state='WAITING'",
                                 (peer_close.NO_ANSWER, peer_close.RECHECKING))
            self._thread = threading.Thread(target=self._loop, name="dong-peer-sync", daemon=True)
            self._thread.start()

    def wake(self):
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.listen()
                with self.lock:
                    local = _local(self.con)
                    partners = (
                        rows(self.con, "SELECT node_id,last_ok FROM peer_partner ORDER BY rowid")
                        if local and local["enabled"]
                        else []
                    )
                    for p in partners:
                        if p["last_ok"] and not _current_time(p["last_ok"]):
                            with tx(self.con):
                                _forget_source(self.con, p["node_id"])
                                self.con.execute(
                                    "UPDATE peer_partner SET last_ok=NULL,received_epoch='' WHERE node_id=?",
                                    (p["node_id"],),
                                )
                for p in partners:
                    try:
                        self.sync_one(p["node_id"])
                    except UserError:
                        continue
            except Exception:
                # 화면/업무 기록에 주소·주민 자료·인증 자료를 남기지 않는다. 다음 주기에 재시도한다.
                self.listener_error = "동기화 서비스를 확인할 필요가 있습니다. 연결 설정을 확인하세요."
            self._wake.wait(self.interval)

    def close(self):
        self._stop.set()
        self._wake.set()
        with self.lock:
            self.pairing.close_locked()
        self.listen()
        if self._thread:
            self._thread.join()
