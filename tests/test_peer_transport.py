"""가상 PC 두 대의 루프백 연결로 전용 TLS 전송을 검증한다."""
import hashlib
import importlib
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))

HOST = "127.0.0.1"


class PeerTransportTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("dgpc.peer_transport"), "전용 TLS 전송 모듈이 필요합니다.")
        self.api = importlib.import_module("dgpc.peer_transport")
        self.local = self.api.create_identity()
        self.remote = self.api.create_identity()
        self.approved = [self.local["cert_pem"]]
        self.received = []

    def listen(self, exchange=None):
        def record(peer_id, payload):
            self.received.append((peer_id, payload))
            return {"accepted": True}

        handle = self.api.start_listener(HOST, 0, self.remote, self.approved.copy, exchange or record)
        self.addCleanup(handle.close)
        return handle

    def send(self, listener, payload=None, cert=None, identity=None):
        return self.api.send(HOST, listener.port, identity or self.local,
                             cert or self.remote["cert_pem"], {"batch": 1} if payload is None else payload)

    @staticmethod
    def load_fixture_cert(context, identity):
        # 전송 모듈과 독립적으로 표준 TLS 클라이언트/서버를 구성한다. 가상 키도 암호화해서 쓴다.
        key = serialization.load_pem_private_key(identity["key_pem"].encode(), password=None)
        password = os.urandom(32).hex().encode()
        encrypted = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.BestAvailableEncryption(password))
        with tempfile.TemporaryDirectory() as temporary:
            pem = Path(temporary) / "fixture.pem"
            pem.write_bytes(identity["cert_pem"].encode() + encrypted)
            context.load_cert_chain(pem, password=password)

    def open_tls(self, listener, with_identity=True, maximum_version=ssl.TLSVersion.MAXIMUM_SUPPORTED):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.maximum_version = maximum_version
        context.load_verify_locations(cadata=self.remote["cert_pem"])
        if with_identity:
            self.load_fixture_cert(context, self.local)
        with socket.create_connection((HOST, listener.port), timeout=2) as raw:
            return context.wrap_socket(raw, server_hostname=HOST)

    def test_public_card_matches_cert_and_excludes_private_key(self):
        cert_pem = self.local["cert_pem"]
        node_id = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()
        self.assertEqual(self.local["node_id"], node_id)
        self.assertNotEqual(node_id, self.remote["node_id"])
        self.assertEqual(self.api.certificate_id(cert_pem), node_id)
        card = {"node_id": node_id, "cert_pem": cert_pem, "host": HOST, "port": 32480}
        self.assertEqual(self.api.validate_card(card), card)
        for bad in ({**card, "key_pem": self.local["key_pem"]}, {**card, "node_id": "f" * 64},
                    {**card, "cert_pem": cert_pem + self.remote["cert_pem"]},
                    {**card, "cert_pem": cert_pem + self.local["key_pem"]}):
            with self.assertRaises(ValueError):
                self.api.validate_card(bad)

    def test_only_explicit_private_ipv4_or_loopback_numeric_endpoints(self):
        for host in ("10.8.1.3", "172.31.254.8", "192.168.5.3", HOST):
            self.assertEqual(self.api.validate_endpoint(host, 65535), (host, 65535))
        for host in ("0.0.0.0", "localhost", "::1", "127.1", "127.0.0.01", "169.254.1.2",
                     "100.64.0.1", "192.0.2.4", "224.0.0.1", "172.32.0.1", "192.168.1.1/24", 0):
            with self.assertRaises(ValueError):
                self.api.validate_endpoint(host, 1)
        for port in (0, -1, 65536, True, 1.5, "443"):
            with self.assertRaises(ValueError):
                self.api.validate_endpoint(HOST, port)

    def test_direct_pinned_request_response_ignores_proxy_and_resolves_no_names(self):
        listener = self.listen()
        payload = {"주소": "가상동 가상로 1", "rows": [1, 2]}
        proxy = {"HTTPS_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}
        with patch.dict(os.environ, proxy), patch("socket.getaddrinfo", side_effect=AssertionError("DNS")):
            self.assertEqual(self.send(listener, payload), {"accepted": True})
        self.assertEqual(self.received, [(self.local["node_id"], payload)])

    def test_both_pins_and_live_approval_are_required(self):
        other = self.api.create_identity()
        listener = self.listen()
        with self.assertRaises(OSError):
            self.send(listener, cert=other["cert_pem"])
        with self.assertRaises(OSError):
            self.send(listener, identity=other)
        self.approved.clear()
        with self.assertRaises(OSError):
            self.send(listener)
        self.assertEqual(self.received, [])
        self.approved.append(other["cert_pem"])
        self.assertEqual(self.send(listener, identity=other), {"accepted": True})
        self.assertEqual(self.received, [(other["node_id"], {"batch": 1})])

    def test_certificate_required_in_tls_handshake(self):
        listener = self.listen()
        with self.open_tls(listener, maximum_version=ssl.TLSVersion.TLSv1_2) as tls:
            self.assertEqual(tls.version(), "TLSv1.2")
        with self.assertRaises((ssl.SSLError, ConnectionResetError)):
            self.open_tls(listener, with_identity=False, maximum_version=ssl.TLSVersion.TLSv1_2)
        self.assertEqual(self.received, [])

    def test_revoked_open_connection_cannot_dispatch_or_receive_data(self):
        listener = self.listen()
        with self.open_tls(listener) as tls:
            self.approved.clear()
            try:
                tls.sendall(self.request(b'{"batch":1}'))
                self.assertEqual(tls.recv(100), b"")
            except OSError:
                pass
        self.assertEqual(self.received, [])

        def revoke_during_exchange(peer_id, payload):
            self.approved.clear()
            return {"private": "가상 시험"}

        self.approved.append(self.local["cert_pem"])
        with self.assertRaises(OSError):
            self.send(self.listen(revoke_during_exchange))

    @staticmethod
    def request(body, *, path="/peer/v1/exchange", media="application/json", length=None):
        size = len(body) if length is None else length
        return (f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: {media}\r\n"
                f"Content-Length: {size}\r\nConnection: close\r\n\r\n").encode("ascii") + body

    def test_fixed_endpoint_and_strict_bounded_json(self):
        listener = self.listen()
        oversized = self.api.MAX_BODY_BYTES + 1
        for msg in (self.request(b"{} ", path="/api/settings"), self.request(b"{}", media="text/plain"),
                    self.request(b"[]"), self.request(b"{}", length=oversized), self.request(b"not-json")):
            with self.open_tls(listener) as tls:
                tls.sendall(msg)
                try:
                    response = tls.recv(100)
                except OSError:
                    response = b""
                self.assertNotIn(b"200 OK", response)
        self.assertEqual(self.received, [])
        for bad in ([1], {"bad": "x" * oversized}, {"bad": float("nan")}):
            with self.assertRaises(ValueError):
                self.send(listener, bad)
        self.assertEqual(self.received, [])

    def test_total_deadline_and_bounded_shutdown(self):
        with patch.object(self.api, "DEADLINE_SECONDS", .55):
            listener = self.listen()
            with self.open_tls(listener) as tls:
                tls.sendall(self.request(b"", length=16))
                started = time.monotonic()
                for _ in range(7):
                    time.sleep(.12)
                    try:
                        tls.sendall(b" ")
                    except OSError:
                        break
                tls.settimeout(.25)
                try:
                    self.assertEqual(tls.recv(100), b"")
                except TimeoutError:
                    self.fail("조금씩 도착하는 본문에도 전체 수신 기한이 적용되어야 합니다.")
                except OSError:
                    pass
                self.assertLess(time.monotonic() - started, 1.6)
            self.assertEqual(self.received, [])
        with socket.create_connection((HOST, listener.port), timeout=1):
            started = time.monotonic()
            listener.close()
            self.assertLess(time.monotonic() - started, 1.5)
        with self.assertRaises(OSError):
            socket.create_connection((HOST, listener.port), timeout=.3)

    def test_listener_loads_only_temporarily_encrypted_keys(self):
        paths = []
        original = ssl.SSLContext.load_cert_chain

        def inspect(context, certfile, keyfile=None, password=None):
            key_path = Path(keyfile or certfile)
            pem = key_path.read_bytes()
            self.assertIn(b"-----BEGIN ENCRYPTED PRIVATE KEY-----", pem)
            self.assertNotIn(self.local["key_pem"].encode(), pem)
            self.assertNotIn(self.remote["key_pem"].encode(), pem)
            paths.append(key_path)
            return original(context, certfile, keyfile, password)

        with patch.object(ssl.SSLContext, "load_cert_chain", inspect):
            self.assertEqual(self.send(self.listen()), {"accepted": True})
        self.assertGreaterEqual(len(paths), 2)
        self.assertFalse(any(path.exists() for path in paths))

    def test_each_partial_tls_write_shares_one_deadline(self):
        # SSL 소켓의 sendall은 부분 쓰기마다 같은 소켓 타임아웃을 다시 적용할 수 있다.
        class PartialTLS:
            now = 1.

            def settimeout(self, seconds):
                pass

            def send(self, chunk):
                self.now += .2
                return min(16, len(chunk))

            def sendall(self, data):
                while data:
                    data = data[self.send(data):]

        tls = PartialTLS()
        with patch.object(self.api.time, "monotonic", lambda: tls.now):
            with self.assertRaises(TimeoutError):
                self.api._write(tls, b"HTTP/1.1 200 OK", b"x" * 500, tls.now + .75)

    def test_cached_trust_rejects_authority_lookup_failure(self):
        available = True

        def authorized():
            if not available:
                raise RuntimeError("가상 DB 조회 실패")
            return self.approved

        listener = self.api.start_listener(HOST, 0, self.remote, authorized,
                                           lambda peer, data: {"accepted": self.received.append(peer)})
        self.addCleanup(listener.close)
        self.send(listener)
        available = False
        with self.assertRaises(OSError):
            self.send(listener)
        self.assertEqual(self.received, [self.local["node_id"]])

    def test_pinned_recipient_needs_current_grant_before_response_release(self):
        grant = "old"
        checked = []

        def exchange(peer_id, request):
            nonlocal grant
            if request["withdrawn"]:
                return {"version": 1, "revoked": True}
            response = {"grant": grant, "data": "합성 자료"}
            if request.get("shrink"):
                grant = "new"
            return response

        def may_release(peer_id, request, response):
            checked.append((peer_id, request, response))
            if request["withdrawn"]:
                return response == {"version": 1, "revoked": True}
            return response["grant"] == grant

        listener = self.api.start_listener(HOST, 0, self.remote, self.approved.copy, exchange,
                                           validate_response=may_release)
        self.addCleanup(listener.close)
        self.assertEqual(self.send(listener, {"withdrawn": False})["data"], "합성 자료")
        with self.assertRaises(OSError):
            self.send(listener, {"withdrawn": False, "shrink": True})
        self.assertEqual(self.send(listener, {"withdrawn": True}), {"version": 1, "revoked": True})
        self.assertEqual(len(checked), 3)
        self.assertTrue(all(peer == self.local["node_id"] for peer, _, _ in checked))

    def test_trusted_response_length_and_redirect_validation(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=self.local["cert_pem"])
        self.load_fixture_cert(context, self.remote)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind((HOST, 0))
            listener.listen()
            listener.settimeout(2)
            port = listener.getsockname()[1]

            def respond(response):
                raw, _ = listener.accept()
                with raw, context.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(2)
                    tls.recv(4096)
                    tls.sendall(response)

            oversized = str(self.api.MAX_BODY_BYTES + 1).encode()
            for line in (b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1:1\r\nContent-Length: 2",
                         b"HTTP/1.1 200 OK\r\nContent-Length: " + oversized):
                worker = threading.Thread(target=respond, args=(line + b"\r\nContent-Type: application/json\r\n\r\n{}",))
                worker.start()
                try:
                    with self.assertRaises(OSError):
                        self.api.send(HOST, port, self.local, self.remote["cert_pem"], {})
                finally:
                    worker.join(3)
                    self.assertFalse(worker.is_alive())

    def test_listener_can_reuse_its_port_after_exchange_and_close(self):
        first = self.listen()
        self.send(first)
        first.close()
        second = self.api.start_listener(HOST, first.port, self.remote, self.approved.copy,
                                         lambda peer, data: {"restarted": True})
        self.addCleanup(second.close)
        self.assertEqual(self.send(second), {"restarted": True})

    def test_shutdown_during_callback_is_bounded(self):
        entered, release = threading.Event(), threading.Event()

        def wait_for_release(peer_id, payload):
            entered.set()
            release.wait(4)
            return {"done": True}

        listener = self.listen(wait_for_release)
        with self.open_tls(listener) as tls:
            tls.sendall(self.request(b"{}"))
            try:
                self.assertTrue(entered.wait(2))
                started = time.monotonic()
                listener.close()
                self.assertLess(time.monotonic() - started, 1.5)
            finally:
                release.set()

    def test_cancel_aborts_outgoing_handshake_and_response_read(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=self.local["cert_pem"])
        self.load_fixture_cert(context, self.remote)
        for phase in ("handshake", "response"):
            with self.subTest(phase=phase), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind((HOST, 0))
                listener.listen()
                listener.settimeout(2)
                port = listener.getsockname()[1]
                entered, release, cancel, done = (threading.Event() for _ in range(4))
                failures = []

                def serve():
                    raw, _ = listener.accept()
                    with raw:
                        if phase == "handshake":
                            entered.set()
                            release.wait(3)
                        else:
                            with context.wrap_socket(raw, server_side=True) as tls:
                                tls.recv(4096)
                                entered.set()
                                release.wait(3)

                def send():
                    try:
                        self.api.send(HOST, port, self.local, self.remote["cert_pem"], {}, cancel=cancel)
                    except Exception as exc:
                        failures.append(exc)
                    finally:
                        done.set()

                server = threading.Thread(target=serve)
                client = threading.Thread(target=send)
                server.start()
                client.start()
                try:
                    self.assertTrue(entered.wait(2))
                    cancel.set()
                    self.assertTrue(done.wait(.8), "상대 PC의 응답을 기다리는 중에도 종료해야 합니다.")
                    self.assertEqual(len(failures), 1)
                    self.assertIsInstance(failures[0], OSError)
                finally:
                    cancel.set()
                    release.set()
                    server.join(3)
                    client.join(3)

    def test_only_a_failed_connection_is_reported_as_no_answer(self):
        """꺼진 PC로 볼 수 있는 것은 주소에 접속하지 못한 때뿐이다. 접속한 뒤의 인증·수신 실패는 구별된다."""
        listener = self.listen()
        cases = {"인증서 다름": lambda: self.send(listener, cert=self.api.create_identity()["cert_pem"]),
                 "승인 안 됨": lambda: self.send(listener, identity=self.api.create_identity()),
                 "응답 끊김": lambda: self.send(self.listen(lambda *_: {}["가상 오류"])),
                 "송신 권한 없음": lambda: self.api.send(HOST, listener.port, self.local, self.remote["cert_pem"], {}, validate_request=lambda: False)}
        for name, attempt in cases.items():
            with self.subTest(name), self.assertRaises(OSError) as caught:
                attempt()
            self.assertNotIsInstance(caught.exception, self.api.NoAnswer)
        listener.close()
        for cancel in (None, threading.Event()):
            with self.subTest(cancel=bool(cancel)), self.assertRaises(self.api.NoAnswer) as caught:
                self.api.send(HOST, listener.port, self.local, self.remote["cert_pem"], {}, cancel=cancel)
            self.assertIsInstance(caught.exception, OSError)
        with patch.object(self.api, "_connect", side_effect=TimeoutError("가상 시간 초과")), self.assertRaises(self.api.NoAnswer):
            self.send(listener)

    def test_already_cancelled_send_never_connects(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch("socket.socket", side_effect=AssertionError("연결을 시도했습니다.")):
            with self.assertRaises(OSError):
                self.api.send(HOST, 1, self.local, self.remote["cert_pem"], {}, cancel=cancelled)

    def test_changed_local_grant_sends_no_application_bytes_to_pinned_server(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=self.local["cert_pem"])
        self.load_fixture_cert(context, self.remote)
        changed = threading.Event()
        counts = []
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind((HOST, 0))
            listener.listen()
            listener.settimeout(2)

            def receive():
                raw, _ = listener.accept()
                with raw, context.wrap_socket(raw, server_side=True) as tls:
                    changed.set()
                    tls.settimeout(2)
                    try:
                        counts.append(len(tls.recv(4096)))
                    except (ConnectionResetError, ssl.SSLEOFError):
                        counts.append(0)

            def still_allowed():
                self.assertTrue(changed.wait(1))
                return False

            worker = threading.Thread(target=receive)
            worker.start()
            try:
                with self.assertRaises(OSError):
                    self.api.send(HOST, listener.getsockname()[1], self.local, self.remote["cert_pem"],
                                  {"actions": ["합성 대기 요청"]}, validate_request=still_allowed)
            finally:
                worker.join(3)
            self.assertEqual(counts, [0])


if __name__ == "__main__":
    unittest.main()
