"""가상 업무 PC의 번호 대조 전송과 기존 TLS 경로를 시험한다."""
import importlib
import importlib.util
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import peer_numbers, peer_transport


HOST = "127.0.0.1"


class LocalApproval:
    def __init__(self, name):
        identity = peer_transport.create_identity()
        self.identity = dict(identity, label=name, issuer=peer_numbers.issuer_for_node(identity["node_id"]),
                             host=HOST, port=8876)
        self.deadline = time.monotonic() + 20
        self.cancel = threading.Event()
        self.compared = threading.Event()
        self.consent = threading.Event()
        self.finalizing = threading.Event()
        self.finished = threading.Event()
        self.failed = threading.Event()
        self.card = None
        self.code = None

    def present(self, card, code):
        self.card, self.code = card, code
        self.compared.set()

    def approved(self):
        return self.consent.is_set() and not self.cancel.is_set()

    def begin_finish(self):
        if not self.approved() or time.monotonic() >= self.deadline:
            raise ConnectionAbortedError
        self.finalizing.set()

    def finish(self):
        assert self.approved()
        self.finished.set()

    def fail(self):
        self.failed.set()


class PeerPairWireTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("dgpc.peer_pair_wire"),
                             "PC 번호 대조 연결에 전용 TLS 교환이 필요합니다.")
        self.wire = importlib.import_module("dgpc.peer_pair_wire")
        self.dong = LocalApproval("가상 동 PC")
        self.hq = LocalApproval("가상 본청 PC")
        self.business = []
        self.pins = []
        self.windows = [self.hq]
        self.errors = []
        self.listener = peer_transport.start_listener(HOST, 0, self.hq.identity, self.pins.copy, self.exchange,
                                                     pairing=self.take)
        self.hq.identity["port"] = self.listener.port
        self.addCleanup(self.listener.close)

    def take(self):
        return self.windows.pop() if self.windows else None

    def exchange(self, node, payload):
        self.business.append((node, payload))
        return {"ok": True}

    def start_pair(self):
        def run():
            try:
                self.wire.connect(HOST, self.listener.port, self.dong)
            except (OSError, ValueError) as exc:
                self.errors.append(exc)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(self.dong.cancel.set)
        return worker

    def comparison(self):
        worker = self.start_pair()
        self.assertTrue(self.dong.compared.wait(5), self.errors)
        self.assertTrue(self.hq.compared.wait(5), self.errors)
        return worker

    def test_equal_numbers_only_with_authenticated_cards_and_two_confirmations(self):
        worker = self.comparison()
        self.assertEqual(self.dong.code, self.hq.code)
        self.assertRegex(self.dong.code, r"^[0-9]{6}$")
        for session, remote in ((self.hq, self.dong), (self.dong, self.hq)):
            card = {key: remote.identity[key] for key in ("node_id", "cert_pem", "host", "port", "label", "issuer")}
            self.assertEqual(session.card, card)
            self.assertNotIn("key_pem", session.card)
        self.dong.consent.set()
        self.assertFalse(self.hq.finished.wait(.65))
        self.assertFalse(self.dong.finished.is_set())
        self.hq.consent.set()
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.errors, [])
        self.assertTrue(self.hq.finished.is_set())
        self.assertTrue(self.dong.finished.is_set())
        self.assertEqual(self.business, [])
        self.assertEqual(self.windows, [])

    def test_existing_unicode_space_in_pc_name_is_safe_to_send_without_editing_saved_name(self):
        saved = "시험\u00a0충장동\u3000업무\u200bPC"
        self.dong.identity["label"] = saved
        try:
            card = self.wire.public_card(self.dong.identity)
        except ValueError:
            self.fail("기존 PC 표시 이름의 유니코드 공백도 번호로 연결할 수 있어야 합니다.")
        self.assertEqual(card["label"], "시험 충장동 업무 PC")
        self.assertEqual(self.dong.identity["label"], saved)
        self.assertEqual(self.wire.public_card(self.hq.identity)["label"], self.hq.identity["label"])
        self.assertEqual(self.wire.public_card(dict(self.dong.identity, label="\u200b"))["label"], "업무 PC (표시 이름 확인)")
        for hidden in ("\u202e", "\x07", "\n"):
            with self.assertRaises(ValueError):
                self.wire._check_card(dict(card, label="시험" + hidden + "PC"))
        self.comparison()
        self.assertEqual(self.hq.card["label"], card["label"])
        self.assertEqual(self.dong.code, self.hq.code)

    def test_waiting_for_humans_keeps_existing_mutual_tls_and_unregistered_pc_out_of_records(self):
        self.comparison()
        trusted = peer_transport.create_identity()
        self.pins.append(trusted["cert_pem"])
        args = (HOST, self.listener.port)
        cert = self.hq.identity["cert_pem"]
        self.assertEqual(peer_transport.send(*args, trusted, cert, {"health": True}), {"ok": True})
        with self.assertRaises(OSError):
            peer_transport.send(*args, self.dong.identity, cert, {"health": True})
        self.assertEqual(self.business, [(trusted["node_id"], {"health": True})])

    def test_expiration_and_cancel_discard_incomplete_approvals(self):
        self.dong.deadline = time.monotonic() + 1.5
        worker = self.comparison()
        self.hq.consent.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertTrue(self.hq.failed.wait(2))
        self.assertFalse(self.dong.finished.is_set())
        self.assertFalse(self.hq.finished.is_set())
        self.assertEqual(self.business, [])

    def test_cancel_receiver_stops_comparison_and_its_window_is_consumed(self):
        worker = self.comparison()
        self.dong.consent.set()
        self.hq.cancel.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.hq.failed.wait(1))
        self.assertFalse(self.hq.finished.is_set())
        self.assertFalse(self.dong.finished.is_set())
        with self.assertRaises(OSError):
            self.wire.connect(HOST, self.listener.port, LocalApproval("다른 시험 PC"))

    def test_complete_prefix_required_before_waiting_session_is_taken(self):
        with socket.create_connection((HOST, self.listener.port), timeout=2) as raw:
            raw.sendall(b"DG-other\r\n")
            raw.shutdown(socket.SHUT_WR)
            try:
                self.assertEqual(raw.recv(16), b"")
            except ConnectionResetError:
                pass
        self.assertEqual(self.windows, [self.hq])
        self.assertFalse(self.hq.failed.is_set())

    def test_self_or_wrong_listening_endpoint_is_rejected_before_display(self):
        self.hq.identity["port"] = self.listener.port + 1 if self.listener.port < 65535 else 65534
        worker = self.start_pair()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertFalse(self.dong.compared.is_set())
        self.assertFalse(self.hq.compared.is_set())

    def test_receiver_card_must_identify_the_live_tls_certificate(self):
        # 리스너를 시작한 뒤 설정이 바뀐 상황. 원래 TLS 인증서와 새 연결 자료가 섞이면 중단한다.
        self.hq.identity.update(peer_transport.create_identity())
        worker = self.start_pair()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertTrue(self.hq.failed.wait(2))
        self.assertFalse(self.hq.compared.is_set())
        self.assertFalse(self.dong.compared.is_set())

    def test_invalid_sender_signature_never_becomes_a_candidate(self):
        with patch.object(self.wire, "_sign", return_value="00" * 64):
            worker = self.start_pair()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertTrue(self.hq.failed.wait(2))
        self.assertFalse(self.hq.compared.is_set())
        self.assertFalse(self.dong.compared.is_set())

    def test_only_receiver_that_saved_keeps_completion_if_final_ack_is_lost(self):
        # 양쪽 담당자가 승인한 뒤 마지막 확인 패킷만 전달되지 않은 상황이다.
        send = self.wire._send
        def drop_final_ack(tls, data, deadline, cancel):
            if data == {"saved": True}:
                raise ConnectionAbortedError
            send(tls, data, deadline, cancel)

        with patch.object(self.wire, "_send", side_effect=drop_final_ack):
            worker = self.comparison()
            self.hq.consent.set()
            self.dong.consent.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.errors)
        self.assertTrue(self.hq.finished.is_set())
        self.assertFalse(self.hq.failed.is_set())
        self.assertTrue(self.dong.finalizing.is_set())
        self.assertFalse(self.dong.finished.is_set())

    def test_invalidated_sender_does_not_send_final_confirmation(self):
        with patch.object(self.dong, "begin_finish", side_effect=ConnectionAbortedError) as begin_finish:
            worker = self.comparison()
            self.hq.consent.set()
            self.dong.consent.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        begin_finish.assert_called_once_with()
        self.assertTrue(self.errors)
        self.assertTrue(self.hq.failed.wait(1))
        self.assertFalse(self.hq.finished.is_set())
        self.assertFalse(self.dong.finished.is_set())

    def test_commitment_and_signature_include_both_pc_identities_and_nonces(self):
        a, b = (self.wire.public_card(site.identity) for site in (self.dong, self.hq))
        na, nb = "0a" * 32, "0b" * 32
        committed = self.wire._commit(a, b["node_id"], na)
        self.assertNotEqual(committed, self.wire._commit(a, a["node_id"], na))
        self.assertNotEqual(committed, self.wire._commit(a, b["node_id"], nb))
        self.assertNotEqual(committed, self.wire._commit(dict(a, label="변경"), b["node_id"], na))
        record = self.wire._transcript(a, b, na, nb)
        keypair = peer_transport._local_keypair(self.dong.identity)
        proof = self.wire._sign(keypair[1], "sender", record)
        self.wire._verify(a, "sender", record, proof)
        for other, role, changed in ((b, "sender", record), (a, "receiver", record),
                                     (a, "sender", self.wire._transcript(a, b, nb, na)),
                                     (a, "sender", self.wire._transcript(a, dict(b, port=5), na, nb))):
            with self.assertRaises(ValueError):
                self.wire._verify(other, role, changed, proof)


if __name__ == "__main__":
    unittest.main()
