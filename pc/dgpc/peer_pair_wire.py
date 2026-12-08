"""상대 PC와 한 번의 TLS 연결에서 공개 신원을 확인하고 번호를 각각 계산한다."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import socket
import ssl
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from dgpc import peer_transport as transport


_PREFIX = b"DG-PC-PAIR/1\r\n"
_CARD_FIELDS = ("node_id", "cert_pem", "host", "port", "label", "issuer")
_FRAME_LIMIT = 16384
_FRAME_SECONDS = 8
_POLL_SECONDS = .25
_BAD = "상대 PC의 번호 연결 정보를 확인할 수 없습니다."


def consume_prefix(raw, deadline):
    """일반 TLS의 첫 바이트는 소비하지 않고 번호 연결의 전체 시작 문구만 읽는다."""
    deadline = min(deadline, time.monotonic() + 3)
    raw.settimeout(transport._remaining(deadline))
    if raw.recv(1, socket.MSG_PEEK) != _PREFIX[:1]:
        return False
    offset = 0
    while offset < len(_PREFIX):
        raw.settimeout(transport._remaining(deadline))
        part = raw.recv(len(_PREFIX) - offset)
        if not part or not _PREFIX.startswith(part, offset):
            raise ConnectionError(_BAD)
        offset += len(part)
    return True


def server_context(keypair):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.num_tickets = 0
    transport._load_keypair(context, keypair)
    return context


def _check_card(card):
    if not isinstance(card, dict) or set(card) != set(_CARD_FIELDS):
        raise ValueError(_BAD)
    pub = transport.validate_card({key: card[key] for key in ("node_id", "cert_pem", "host", "port")})
    label, issuer = card["label"], card["issuer"]
    if (not isinstance(label, str) or not 1 <= len(label.strip()) <= 50 or not label.isprintable()
            or not isinstance(issuer, str) or not re.fullmatch(r"[A-Z2-7]{25}[AEIMQUY4]", issuer)):
        raise ValueError(_BAD)
    return dict(pub, label=label.strip(), issuer=issuer)


def public_card(identity):
    card = {key: identity[key] for key in _CARD_FIELDS}
    label = card["label"]
    if isinstance(label, str) and not label.isprintable() and 1 <= len(label.strip()) <= 50:
        # 기존 PC 이름에서 보이지 않는 공백·서식은 공개 표시할 때만 평문 공백으로 바꾼다.
        visible = "".join(char if char.isprintable() else " " for char in label)
        card["label"] = visible.strip() or "업무 PC (표시 이름 확인)"
    return _check_card(card)


def _canonical(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _commit(client, server_id, nonce):
    return hashlib.sha256(_canonical(["DG-PC-PAIR/1", "commit", client, server_id, nonce])).hexdigest()


def _transcript(client, server, client_nonce, server_nonce):
    return _canonical(["DG-PC-PAIR/1", "sender-receiver", client, server, client_nonce, server_nonce])


def _proof_bytes(role, transcript):
    return b"DG-PC-PAIR/1 proof " + role.encode("ascii") + b"\0" + transcript


def _sign(key, role, transcript):
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError(_BAD)
    return key.sign(_proof_bytes(role, transcript), ec.ECDSA(hashes.SHA256())).hex()


def _verify(card, role, transcript, proof):
    if not isinstance(proof, str) or not re.fullmatch(r"[0-9a-f]{16,144}", proof) or len(proof) % 2:
        raise ValueError(_BAD)
    public = transport._certificate(card["cert_pem"]).public_key()
    if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(public.curve, ec.SECP256R1):
        raise ValueError(_BAD)
    try:
        public.verify(bytes.fromhex(proof), _proof_bytes(role, transcript), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise ValueError(_BAD) from None


def _short_number(transcript):
    digest = hashlib.sha256(b"DG-PC-PAIR/1 compare\0" + transcript).digest()
    return f"{int.from_bytes(digest, 'big') % 1_000_000:06d}"


def _nonce(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(_BAD)
    return value


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError(_BAD)
    return result


def _receive(tls, fields, deadline, cancel):
    deadline = min(deadline, time.monotonic() + _FRAME_SECONDS)

    def exact(size):
        data = bytearray()
        while len(data) < size:
            part = transport._tls_io(tls, tls.recv, deadline, cancel, size - len(data))
            if not part:
                raise ConnectionError(_BAD)
            data.extend(part)
        return data

    size = int.from_bytes(exact(2), "big")
    if not 0 < size <= _FRAME_LIMIT:
        raise ValueError(_BAD)
    try:
        data = json.loads(exact(size).decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=transport._invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError(_BAD) from None
    if not isinstance(data, dict) or data.keys() != fields:
        raise ValueError(_BAD)
    return data


def _send(tls, data, deadline, cancel):
    payload = _canonical(data)
    if len(payload) > _FRAME_LIMIT:
        raise ValueError(_BAD)
    deadline = min(deadline, time.monotonic() + _FRAME_SECONDS)
    packet = memoryview(len(payload).to_bytes(2, "big") + payload)
    while packet:
        count = transport._tls_io(tls, tls.send, deadline, cancel, packet)
        if not count:
            raise ConnectionError(_BAD)
        packet = packet[count:]


def _wait(session):
    if session.cancel.wait(min(_POLL_SECONDS, transport._remaining(session.deadline))):
        raise ConnectionAbortedError(_BAD)


def _other(card, local, source_host):
    peer = _check_card(card)
    if peer["node_id"] == local["node_id"] or peer["issuer"] == local["issuer"] or peer["host"] != source_host:
        raise ValueError(_BAD)
    return peer


def connect(host, port, session):
    """관리자가 입력한 한 주소로 접속한다. 현재 PC의 기관망 IP를 출발 주소로 사용한다."""
    host, port = transport.validate_endpoint(host, port)
    cancel = session.cancel
    transport._check_cancel(cancel)
    local = public_card(session.identity)
    if (host, port) == (local["host"], local["port"]):
        raise ValueError(_BAD)
    deadline = min(session.deadline, time.monotonic() + _FRAME_SECONDS)
    _, key = transport._local_keypair(session.identity)
    # 아직 승인하기 전인 연결에만 쓰는 문맥이다. TLS 인증서를 공개 카드와 대조한 뒤 번호를 표시한다.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
        raw.bind((local["host"], 0))
        transport._connect(raw, (host, port), deadline, cancel)
        raw.settimeout(transport._remaining(deadline))
        raw.sendall(_PREFIX)
        with context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False) as tls:
            transport._tls_io(tls, tls.do_handshake, deadline, cancel)
            server_id = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
            nonce = secrets.token_hex(32)
            _send(tls, {"commit": _commit(local, server_id, nonce)}, deadline, cancel)
            challenge = _receive(tls, {"server", "nonce"}, deadline, cancel)
            remote = _other(challenge["server"], local, host)
            if remote["port"] != port or remote["node_id"] != server_id:
                raise ValueError(_BAD)
            record = _transcript(local, remote, nonce, _nonce(challenge["nonce"]))
            _send(tls, {"client": local, "nonce": nonce, "proof": _sign(key, "sender", record)}, deadline, cancel)
            proof = _receive(tls, {"proof"}, deadline, cancel)
            _verify(remote, "receiver", record, proof["proof"])
            session.present(remote, _short_number(record))
            _confirm_client(tls, session)


def _confirm_client(tls, session):
    deadline, cancel = session.deadline, session.cancel
    while True:
        approved = session.approved()
        _send(tls, {"consent": approved}, deadline, cancel)
        ready = _receive(tls, {"ready"}, deadline, cancel)["ready"]
        if type(ready) is not bool or (ready and not approved):
            raise ValueError(_BAD)
        if ready:
            break
        _wait(session)
    session.begin_finish()
    _send(tls, {"finish": True}, deadline, cancel)
    if _receive(tls, {"saved"}, deadline, cancel)["saved"] is not True:
        raise ValueError(_BAD)
    session.finish()


def accept(tls, source_host, session):
    """열린 수신 대기 한 건을 처리한다. 예외로 끝나면 리스너가 그 요청을 종료한다."""
    deadline = min(session.deadline, time.monotonic() + _FRAME_SECONDS)
    cancel = session.cancel
    local = public_card(session.identity)
    if (local["host"], local["port"]) != tls.getsockname()[:2]:
        raise ValueError(_BAD)
    _, key = transport._local_keypair(session.identity)
    transport._tls_io(tls, tls.do_handshake, deadline, cancel)
    commit = _nonce(_receive(tls, {"commit"}, deadline, cancel)["commit"])
    nonce = secrets.token_hex(32)
    _send(tls, {"server": local, "nonce": nonce}, deadline, cancel)
    revealed = _receive(tls, {"client", "nonce", "proof"}, deadline, cancel)
    remote = _other(revealed["client"], local, source_host)
    client_nonce = _nonce(revealed["nonce"])
    if not secrets.compare_digest(commit, _commit(remote, local["node_id"], client_nonce)):
        raise ValueError(_BAD)
    record = _transcript(remote, local, client_nonce, nonce)
    _verify(remote, "sender", record, revealed["proof"])
    session.present(remote, _short_number(record))
    _send(tls, {"proof": _sign(key, "receiver", record)}, deadline, cancel)
    _confirm_receiver(tls, session)


def _confirm_receiver(tls, session):
    deadline, cancel = session.deadline, session.cancel
    while True:
        consent = _receive(tls, {"consent"}, deadline, cancel)["consent"]
        if type(consent) is not bool:
            raise ValueError(_BAD)
        ready = consent and session.approved()
        _send(tls, {"ready": ready}, deadline, cancel)
        if ready:
            break
        _wait(session)
    if _receive(tls, {"finish"}, deadline, cancel)["finish"] is not True or not session.approved():
        raise ConnectionAbortedError(_BAD)
    session.finish()
    # 승인은 저장됐다. 마지막 응답이 끊어지면 송신 PC에서 같은 상대와 다시 확인할 수 있다.
    try:
        _send(tls, {"saved": True}, deadline, None)
    except OSError:
        pass
