"""같은 번호를 대조한 두 업무 PC의 일회성 연결 요청과 각 PC의 공유 승인을 관리한다."""
import math
import re
import secrets
import threading
import time

from . import peer_numbers, peer_sync, peer_transport
from .core import ACTOR, UserError, one, tx


WINDOW_SECONDS = 300
ACTIVE = {"listening", "connecting", "compare", "confirmed"}
UNAVAILABLE = "상대 PC의 기관망 주소와 포트, 양쪽 PC 버전(0.14.69 이상), 상대의 ‘연결 요청 받기’ 상태를 확인한 뒤 다시 시도하세요. 두 PC의 날짜·시각도 확인하세요."
PEER_LEFT = "상대가 취소했거나 연결이 끊어졌습니다. 상대 PC 화면을 확인하고 새로 요청하세요."  # 취소 통지는 따로 오지 않고 통신만 끊긴다
UNCONFIRMED_SAVE = "상대 PC에는 이미 승인이 저장됐을 수 있습니다. 양쪽의 ‘상대 PC’ 목록을 확인하고 같은 지점과 번호 연결을 다시 진행하세요."


def _config(con):
    return one(con, "SELECT node_id,host,port,label,scope FROM peer_local WHERE id=1 AND enabled=1")


def _grant(con, node):
    return one(con, "SELECT issuer,host,port,scope,grant_epoch FROM peer_partner WHERE node_id=?", (node,))


class Session:
    """통신 스레드가 호출하는 메서드는 승인 저장과 같은 DB 잠금에서 현재 요청을 확인한다."""

    def __init__(self, manager, owner, authorized, config, state):
        self.manager, self.owner, self.authorized = manager, owner, authorized
        self.config = config
        self.identity = {**{k: config[k] for k in ("node_id", "host", "port", "label")},
                         **one(manager.con, "SELECT cert_pem,key_pem FROM peer_local WHERE id=1"),
                         "issuer": peer_numbers.current_issuer(manager.con)}
        self.state = state
        self.id = secrets.token_hex(16)
        self.cancel = threading.Event()
        self.deadline = time.monotonic() + WINDOW_SECONDS
        self.card, self.existing = None, None
        self.code = self.scope = self.actor = self.message = ""
        self.finalizing = False

    def end_locked(self, state, message=""):
        if self.finalizing and state != "done":
            state, message = "error", UNCONFIRMED_SAVE
        self.state, self.message = state, message
        self.code = ""
        self.finalizing = False
        self.identity = {}
        self.authorized = None
        if state != "done":
            self.cancel.set()

    def live_locked(self):
        if self.manager.job is not self or self.state not in ACTIVE:
            return False
        if time.monotonic() >= self.deadline:
            self.end_locked("expired", "연결 시간이 지났습니다. 새로 요청해 주세요.")
        elif not self.authorized() or _config(self.manager.con) != self.config:
            self.end_locked("cancelled", "관리자 로그인 또는 이 PC의 동기화 설정이 바뀌었습니다. 새로 요청해 주세요.")
        elif self.card and _grant(self.manager.con, self.card["node_id"]) != self.existing:
            self.end_locked("cancelled", "상대 PC의 기존 승인이 바뀌었습니다. 새로 요청해 주세요.")
        return self.state in ACTIVE

    def present(self, card, code):
        with self.manager.lock:
            if not self.live_locked() or self.state != "connecting":
                raise ConnectionAbortedError()
            if (card["node_id"] == self.config["node_id"] or card["issuer"] == self.identity["issuer"]
                    or not re.fullmatch(r"[0-9]{6}", code)):
                raise ValueError("서로 다른 업무 PC를 선택하세요.")
            previous = _grant(self.manager.con, card["node_id"])
            if previous and any(previous[k] != card[k] for k in ("issuer", "host", "port")):
                raise ValueError("기존 연결 정보가 다릅니다. 상대 PC 설정을 확인하세요.")
            if one(self.manager.con, "SELECT 1 FROM peer_partner WHERE issuer=? AND node_id<>?", (card["issuer"], card["node_id"])):
                raise ValueError("기존 PC의 발급자와 같습니다.")
            self.card, self.existing, self.code, self.state = dict(card), previous, code, "compare"

    def approved(self):
        with self.manager.lock:
            return self.live_locked() and self.state == "confirmed"

    def begin_finish(self):
        with self.manager.lock:
            if not self.live_locked() or self.state != "confirmed":
                raise ConnectionAbortedError()
            self.finalizing = True
            self.message = "양쪽에서 확인한 연결 승인을 저장하고 있습니다."

    def finish(self):
        with self.manager.lock:
            if not self.live_locked() or self.state != "confirmed":
                raise ConnectionAbortedError()
            peer_sync._scope(self.manager.con, self.scope)
            if not self.existing:
                actor = ACTOR.set(self.actor)
                try:
                    with tx(self.manager.con):
                        peer_sync.approve(self.manager.con, {"card": self.card, "scope": self.scope})
                finally:
                    ACTOR.reset(actor)
            self.end_locked("done")
            self.manager.wake()

    def fail(self):
        with self.manager.lock:
            if self.live_locked():
                self.end_locked("error", PEER_LEFT if self.state in ("compare", "confirmed") else UNAVAILABLE)


class Pairing:
    def __init__(self, con, lock, wake):
        self.con, self.lock, self.wake = con, lock, wake
        self.job = None

    def status_locked(self, owner):
        job = self.job
        if not job or job.owner != owner:
            return {"state": "idle"}
        live = job.live_locked()
        card = job.card or {}
        return {"state": job.state, "id": job.id, "expires_in": max(0, math.ceil(job.deadline - time.monotonic())) if live else 0,
                "code": job.code, "peer_label": card.get("label", ""), "peer_host": card.get("host", ""),
                "existing_scope": (job.existing or {}).get("scope", ""), "message": job.message, "finalizing": job.finalizing}

    def take(self, spec):
        with self.lock:
            job = self.job
            if job and job.live_locked() and job.state == "listening":
                cfg = job.config
                if (cfg["host"], cfg["port"], cfg["node_id"]) == spec:
                    job.state = "connecting"
                    return job
        return None

    @staticmethod
    def _dial(host, port, job):
        try:
            from . import peer_pair_wire
            peer_pair_wire.connect(host, port, job)
        except Exception:
            # 네트워크에서 온 메시지와 인증 자료를 원문 로그에 남기지 않는다.
            job.fail()

    def start_locked(self, data, owner, authorized):
        if self.job and self.job.live_locked():
            if self.job.owner != owner:
                raise UserError("이 PC의 다른 로그인 창에서 연결 중입니다. 그 창에서 마치거나 최대 5분 후 다시 시도하세요.")
            raise UserError("이미 진행 중인 연결 요청이 있습니다. 기존 요청을 마치거나 취소하세요.")
        config = _config(self.con)
        if not config:
            raise UserError("먼저 이 PC의 동기화 사용을 켜고 저장하세요.")
        receive = data["action"] == "listen"
        if not receive:
            try:
                host, port = peer_transport.validate_endpoint(data.get("host"), data.get("port", 8876))
            except ValueError as exc:
                raise UserError(str(exc)) from exc
            if (host, port) == (config["host"], config["port"]):
                raise UserError("상대 PC의 기관망 주소를 입력하세요.")
        self.job = Session(self, owner, authorized, config, "listening" if receive else "connecting")
        if not receive:
            worker = threading.Thread(target=self._dial, args=(host, port, self.job), name="dong-peer-pair", daemon=True)
            try:
                worker.start()
            except RuntimeError as exc:
                self.job.end_locked("error", "연결을 시작하지 못했습니다. 잠시 후 다시 요청하세요.")
                raise UserError(self.job.message) from exc

    def command_locked(self, data, owner, authorized):
        if not isinstance(data, dict):
            raise UserError("연결 요청을 확인하세요.")
        action = data.get("action")
        if action in ("listen", "connect"):
            self.start_locked(data, owner, authorized)
            return self.status_locked(owner)
        job = self.job
        if not job or job.owner != owner or job.id != data.get("id") or not job.live_locked():
            raise UserError("진행 중인 연결 요청이 바뀌었습니다. 현재 상태를 다시 확인하세요.")
        if job.finalizing:
            raise UserError(job.message)
        if action == "cancel":
            job.end_locked("cancelled", "연결 요청을 취소했습니다.")
        elif action == "confirm" and job.state in ("compare", "confirmed"):
            if data.get("matched") is not True:
                raise UserError("전화로 양쪽 화면의 여섯 자리 번호를 대조하세요.")
            if data.get("code") != job.code:
                job.end_locked("cancelled", "양쪽 확인번호가 달라 연결 요청을 취소했습니다.")
                raise UserError(job.message)
            scope = peer_sync._scope(self.con, data.get("scope"))
            if (job.existing and scope != job.existing["scope"]) or (job.scope and scope != job.scope):
                raise UserError("이미 승인한 공유 범위를 확인하세요.")
            job.scope, job.actor, job.state = scope, ACTOR.get(), "confirmed"
        else:
            raise UserError("현재 단계에서 처리할 수 없는 연결 요청입니다.")
        return self.status_locked(owner)

    def close_locked(self):
        if self.job and self.job.state in ACTIVE:
            self.job.end_locked("cancelled", "이 PC의 동기화를 중지했습니다.")

    def recheck_locked(self):
        if self.job:
            self.job.live_locked()
