"""승인한 동 PC끼리만 통신하는 별도 HTTPS 리스너. PC 업무 웹 서버와 DB에 의존하지 않는다."""
from __future__ import annotations

import datetime as dt
import errno
import hashlib
import ipaddress
import json
import re
import secrets
import select
import socket
import ssl
import tempfile
import threading
import time

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


MAX_BODY_BYTES = 4 * 1024 * 1024
DEADLINE_SECONDS = 20
_MAX_HEADER = 4096
_WORKERS = 4
_REQUEST = b"POST /peer/v1/exchange HTTP/1.1"
_RESPONSE = b"HTTP/1.1 200 OK"
_NETWORKS = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"))
_BAD_CERT = "동 PC의 공개 인증서를 확인하세요."
_BAD_FRAME = "동 PC의 동기화 응답 또는 요청 형식이 올바르지 않습니다."


def _host(host):
    if isinstance(host, str):
        try:
            address = ipaddress.IPv4Address(host)
            if any(address in network for network in _NETWORKS):
                return str(address)
        except ipaddress.AddressValueError:
            pass
    raise ValueError("기관 사설망 또는 루프백의 IPv4 숫자 주소를 입력하세요.")


def validate_endpoint(host, port):
    """승인 카드와 송신에 사용할 숫자 주소, 포트를 검사한다."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("동기화 포트는 1~65535의 정수여야 합니다.")
    return _host(host), port


def _certificate(cert_pem):
    if not isinstance(cert_pem, str) or len(cert_pem) > 16_384:
        raise ValueError(_BAD_CERT)
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
        canonical = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
        # OpenSSL은 PEM 뒤에 붙인 다음 인증서도 신뢰할 수 있으므로 정확히 한 장만 받는다.
        if cert_pem.replace("\r\n", "\n").strip() != canonical.strip():
            raise ValueError
        return cert
    except (ValueError, UnsupportedAlgorithm):
        raise ValueError(_BAD_CERT) from None


def certificate_id(cert_pem):
    """인증서 전체 DER의 SHA-256을 소문자 16진수 64자리로 반환한다."""
    return _certificate(cert_pem).fingerprint(hashes.SHA256()).hex()


def _check_card_certificate(cert):
    try:
        now = dt.datetime.now(dt.timezone.utc)
        if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
            raise ValueError
        if cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise ValueError
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.SERVER_AUTH not in usage or ExtendedKeyUsageOID.CLIENT_AUTH not in usage:
            raise ValueError
        cert.verify_directly_issued_by(cert)
    except (TypeError, ValueError, InvalidSignature, UnsupportedAlgorithm, x509.ExtensionNotFound, x509.DuplicateExtension):
        raise ValueError(_BAD_CERT) from None


def validate_card(card):
    """주소와 공개 인증서만 포함한 동 PC 승인 카드의 내용을 검증한다."""
    if not isinstance(card, dict) or set(card) != {"node_id", "cert_pem", "host", "port"}:
        raise ValueError("동 PC 승인 카드의 항목을 확인하세요.")
    host, port = validate_endpoint(card["host"], card["port"])
    cert = _certificate(card["cert_pem"])
    _check_card_certificate(cert)
    node_id = cert.fingerprint(hashes.SHA256()).hex()
    if card["node_id"] != node_id:
        raise ValueError("동 PC 인증서 지문이 승인 카드와 일치하지 않습니다.")
    return {"node_id": node_id, "cert_pem": cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            "host": host, "port": port}


def create_identity():
    """암호화 DB에 저장할 로컬 PC 인증서를 만든다. 공개 카드에는 개인 키를 넣지 않는다."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DG Peer " + secrets.token_hex(16))])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=None, decipher_only=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]),
                           critical=False)
            .sign(key, hashes.SHA256()))
    return {"node_id": cert.fingerprint(hashes.SHA256()).hex(),
            "cert_pem": cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            "key_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()).decode("ascii")}


def _local_keypair(identity):
    try:
        cert = _certificate(identity["cert_pem"])
        _check_card_certificate(cert)
        if identity["node_id"] != cert.fingerprint(hashes.SHA256()).hex():
            raise ValueError
        key = serialization.load_pem_private_key(identity["key_pem"].encode("ascii"), password=None)
        pub_format = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if cert.public_key().public_bytes(*pub_format) != key.public_key().public_bytes(*pub_format):
            raise ValueError
        return cert.public_bytes(serialization.Encoding.PEM), key
    except (AttributeError, KeyError, TypeError, ValueError, UnsupportedAlgorithm):
        raise ValueError("로컬 동 PC의 인증서와 개인 키를 확인하세요.") from None


def _tls_context(keypair, pins, *, server):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    # 인증서 지문이 PC의 신원이다. IP가 바뀔 수 있어 이름 대신 실제 상대 인증서를 대조한다.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= ssl.OP_NO_TICKET
    if server:
        context.num_tickets = 0
    context.load_verify_locations(cadata="\n".join(pins))
    _load_keypair(context, keypair)
    return context


def _load_keypair(context, keypair):
    # 표준 SSLContext는 파일 경로만 받는다. 임시 파일에는 메모리의 일회용 암호로 잠근 키만 쓴다.
    cert_pem, key = keypair
    password = secrets.token_urlsafe(32).encode("ascii")
    encrypted = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.BestAvailableEncryption(password))
    with tempfile.NamedTemporaryFile(prefix="dg-peer-", delete_on_close=False) as pem:
        pem.write(cert_pem + encrypted)
        pem.flush()
        context.load_cert_chain(pem.name, password=password)


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("동 PC의 동기화 연결 시간이 지났습니다.")
    return seconds


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise ConnectionAbortedError("동 PC 연결을 중지했습니다.")


def _ready(sock, deadline, cancel, *, reading):
    while True:
        _check_cancel(cancel)
        delay = min(.1, _remaining(deadline))
        readable, writable, failed = select.select([sock] if reading else [], [] if reading else [sock], [sock], delay)
        if readable or writable or failed:
            return


class NoAnswer(ConnectionError):
    """상대 PC의 주소·포트에 접속하지 못했다. 접속한 뒤의 인증·송수신 실패는 상대가 켜져 있을 수 있으므로 다른 OSError로 둔다."""


def _connect(raw, address, deadline, cancel):
    if cancel is None:
        raw.settimeout(_remaining(deadline))
        raw.connect(address)
        return
    _check_cancel(cancel)
    raw.setblocking(False)
    result = raw.connect_ex(address)
    if result in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR):
        _ready(raw, deadline, cancel, reading=False)
        result = raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if result:
        raise OSError(result, "동 PC에 연결할 수 없습니다.")


def _tls_io(tls, operation, deadline, cancel, *args):
    if cancel is None:
        tls.settimeout(_remaining(deadline))
        return operation(*args)
    # 비차단 TLS에서 읽기·쓰기 어느 쪽이든 기다릴 수 있다. 전체 기한과 종료 신호를 함께 본다.
    tls.setblocking(False)
    while True:
        _check_cancel(cancel)
        _remaining(deadline)
        try:
            return operation(*args)
        except ssl.SSLWantReadError:
            _ready(tls, deadline, cancel, reading=True)
        except ssl.SSLWantWriteError:
            _ready(tls, deadline, cancel, reading=False)


def _encode(payload):
    if not isinstance(payload, dict):
        raise ValueError("동기화 자료는 JSON 객체여야 합니다.")
    try:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("동기화 자료를 JSON으로 변환할 수 없습니다.") from None
    if len(body) > MAX_BODY_BYTES:
        raise ValueError("한 번에 보낼 수 있는 동기화 자료의 크기를 넘었습니다.")
    return body


def _write(tls, first, body, deadline, host=None, *, cancel=None):
    first_line = first + b"\r\n"
    if host is not None:
        first_line += b"Host: " + host.encode("ascii") + b"\r\n"
    header = (first_line + b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode("ascii")
              + b"\r\nConnection: close\r\n\r\n")
    with memoryview(header + body) as message:
        offset = 0
        while offset < len(message):
            sent = _tls_io(tls, tls.send, deadline, cancel, message[offset:offset + 65536])
            if not sent:
                raise ConnectionError("동 PC가 동기화 연결을 종료했습니다.")
            offset += sent
    _remaining(deadline)


def _read(tls, first, deadline, *, cancel=None):
    def receive(size):
        chunk = _tls_io(tls, tls.recv, deadline, cancel, size)
        if not chunk:
            raise ConnectionError("동 PC가 동기화 연결을 종료했습니다.")
        return chunk

    buffer = bytearray()
    while b"\r\n\r\n" not in buffer:
        if len(buffer) >= _MAX_HEADER:
            raise ConnectionError(_BAD_FRAME)
        buffer.extend(receive(_MAX_HEADER - len(buffer)))
    head, _, body = buffer.partition(b"\r\n\r\n")
    initial, *lines = bytes(head).split(b"\r\n")
    if initial != first:
        raise ConnectionError(_BAD_FRAME)
    headers = {}
    for line in lines:
        name, colon, value = line.partition(b":")
        name = name.lower()
        if not colon or not re.fullmatch(rb"[a-z0-9-]+", name) or name in headers or not value.isascii():
            raise ConnectionError(_BAD_FRAME)
        headers[name] = value.strip()
    size = headers.get(b"content-length", b"")
    if (not re.fullmatch(rb"[0-9]{1,8}", size) or int(size) > MAX_BODY_BYTES
            or headers.get(b"content-type", b"").lower() != b"application/json"
            or b"transfer-encoding" in headers or b"content-encoding" in headers
            or (first == _REQUEST and not headers.get(b"host"))):
        raise ConnectionError(_BAD_FRAME)
    size = int(size)
    if len(body) > size:
        raise ConnectionError(_BAD_FRAME)
    while len(body) < size:
        body.extend(receive(min(65536, size - len(body))))
    try:
        data = json.loads(body.decode("utf-8"), parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ConnectionError(_BAD_FRAME) from None
    if not isinstance(data, dict):
        raise ConnectionError(_BAD_FRAME)
    _check_cancel(cancel)
    _remaining(deadline)
    return data


def _invalid_constant(value):
    raise ValueError


def send(host, port, identity, remote_cert_pem, payload, *, cancel=None, validate_request=None):
    """승인한 PC와 직접 교환한다. 상대 인증 뒤 validate_request()로 송신 권한을 최종 확인한다.

    cancel 이벤트·권한 회수·연결·인증·수신 오류는 OSError로 돌려준다. 그중 접속하지 못한 것만 NoAnswer다.
    """
    _check_cancel(cancel)
    host, port = validate_endpoint(host, port)
    remote_id = certificate_id(remote_cert_pem)
    body = _encode(payload)
    deadline = time.monotonic() + DEADLINE_SECONDS
    context = _tls_context(_local_keypair(identity), [remote_cert_pem], server=False)
    # 숫자 주소로 직접 연결한다. 프록시, DNS, 리디렉션, 시스템 CA를 사용하지 않는다.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
        try:
            _connect(raw, (host, port), deadline, cancel)
        except OSError as exc:
            _check_cancel(cancel)
            raise NoAnswer("동 PC에 연결할 수 없습니다.") from exc
        with context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False) as tls:
            _tls_io(tls, tls.do_handshake, deadline, cancel)
            if hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest() != remote_id:
                raise ssl.SSLError("승인한 동 PC의 인증서 지문이 일치하지 않습니다.")
            if validate_request is not None:
                try:
                    allowed = validate_request()
                except Exception:
                    raise ConnectionAbortedError("상대 PC의 현재 송신 권한을 확인할 수 없습니다.") from None
                if not allowed:
                    raise ConnectionAbortedError("상대 PC의 송신 권한이 변경되어 전송을 중지했습니다.")
            _write(tls, _REQUEST, body, deadline, f"{host}:{port}", cancel=cancel)
            return _read(tls, _RESPONSE, deadline, cancel=cancel)


class _Listener:
    def __init__(self, address, identity, authorized, exchange, validate_response, pairing):
        self._keypair = _local_keypair(identity)
        self._authorized = authorized
        self._exchange = exchange
        self._validate_response = validate_response
        self._pairing = pairing
        self._trust_lock = threading.Lock()
        self._pems = frozenset()
        self._trust = None, frozenset()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active = set()
        self._threads = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._listener.bind(address)
            self.port = self._listener.getsockname()[1]
            self._listener.listen(_WORKERS * 2)
            self._listener.settimeout(.2)
            for _ in range(_WORKERS):
                worker = threading.Thread(target=self._worker, name="dg-peer-tls", daemon=True)
                worker.start()
                self._threads.append(worker)
        except BaseException:
            self.close()
            raise

    def _current_trust(self):
        with self._trust_lock:
            pems = frozenset(self._authorized())
            if pems != self._pems:
                ids = frozenset(certificate_id(pem) for pem in pems)
                context = _tls_context(self._keypair, pems, server=True) if pems else None
                self._trust = context, ids
                self._pems = pems
            return self._trust

    def _approved(self, peer_id):
        _, ids = self._current_trust()
        return peer_id in ids and not self._stop.is_set()

    def _serve(self, raw, address):
        deadline = time.monotonic() + DEADLINE_SECONDS
        _host(address[0])
        tls = None
        pair = None
        try:
            with self._lock:
                if self._stop.is_set():
                    return
                self._active.add(raw)
            # 기존 TLS 바이트는 그대로 둔다. 관리자 수신 대기가 있는 전용 교환만 별도 문맥을 쓴다.
            from dgpc import peer_pair_wire
            if self._pairing is not None and peer_pair_wire.consume_prefix(raw, deadline):
                pair = self._pairing()
                if pair is None:
                    return
                context = peer_pair_wire.server_context(self._keypair)
            else:
                context, ids = self._current_trust()
            if context is None:
                return
            with self._lock:
                if self._stop.is_set():
                    raise ConnectionAbortedError
                tls = context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
                self._active.remove(raw)
                self._active.add(tls)
            if pair is not None:
                peer_pair_wire.accept(tls, address[0], pair)
                return
            tls.settimeout(_remaining(deadline))
            tls.do_handshake()
            peer_id = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
            if peer_id not in ids:
                return
            request = _read(tls, _REQUEST, deadline)
            # 수신 도중 취소된 승인은 반영 전에, 처리 도중 취소된 승인은 응답 전에 다시 확인한다.
            if self._approved(peer_id):
                _remaining(deadline)
                response = self._exchange(peer_id, request)
                body = _encode(response)
                if not self._approved(peer_id):
                    return
                # 해제 통지 때문에 같은 인증서를 유지할 수 있다. 직렬화한 업무 응답의 권한도 송신 직전에 본다.
                if self._validate_response is not None and not self._validate_response(peer_id, request, response):
                    return
                _write(tls, _RESPONSE, body, deadline)
        except Exception:
            if pair is not None:
                pair.fail()
            raise
        finally:
            with self._lock:
                self._active.discard(raw)
                self._active.discard(tls)
                if tls is not None:
                    tls.close()

    def _worker(self):
        while not self._stop.is_set():
            try:
                raw, address = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with raw:
                try:
                    self._serve(raw, address)
                except Exception:
                    # 업무 자료·인증 오류·콜백 예외의 내용을 통신 상대나 로그로 보내지 않는다.
                    pass

    def close(self):
        if self._stop.is_set():
            return
        self._stop.set()
        self._listener.close()
        with self._lock:
            for connection in self._active:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()
        end = time.monotonic() + .75
        for worker in self._threads:
            if worker is not threading.current_thread():
                worker.join(max(0., end - time.monotonic()))


def start_listener(bind, port, identity, authorized, exchange, *, validate_response=None, pairing=None):
    """현재 승인된 PEM 목록과 업무 응답의 최종 허가를 확인하는 고정 크기 수신기를 연다."""
    if type(port) is int and port == 0:
        address = _host(bind), 0
    else:
        address = validate_endpoint(bind, port)
    return _Listener(address, identity, authorized, exchange, validate_response, pairing)
