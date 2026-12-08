"""서로 독립된 가상 본청·동 PC로 번호 연결과 이후 업무 자료의 공유 범위를 검증한다."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_peer_offices import Office


class PeerPairingOfficesTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory(prefix="dg-pair-number-offices-"))
        self.hq = Office(Path(scratch) / "hq", "가상 본청 PC", "*")
        self.dong = Office(Path(scratch) / "dong", "가상 동 PC", "가상A동")

    def wait_for_pair(self, site, *states):
        deadline = time.monotonic() + 20
        while True:
            result = site.api("peer/pair")
            if result["state"] in states:
                return result
            if result["state"] in {"error", "expired", "cancelled"} or time.monotonic() >= deadline:
                self.fail(f"{site.label}에서 {states} 대기 중 {result['state']} ({result.get('message', '')})")
            time.sleep(0.12)

    def exchange_numbers(self):
        self.assertEqual(self.hq.api("peer/pair", {"action": "listen"})["state"], "listening")
        self.dong.api("peer/pair", {"action": "connect", "host": "127.0.0.1", "port": self.hq.peer_port})
        receiver = self.wait_for_pair(self.hq, "compare")
        sender = self.wait_for_pair(self.dong, "compare")
        self.assertRegex(receiver["code"], r"^[0-9]{6}$")
        self.assertEqual(receiver["code"], sender["code"])
        self.assertEqual(receiver["peer_label"], self.dong.label)
        self.assertEqual(sender["peer_label"], self.hq.label)
        for session in (receiver, sender):
            self.assertTrue(session["id"])
            self.assertGreater(session["expires_in"], 0)
        return receiver, sender

    @staticmethod
    def confirm(site, session, scope, *, status=200):
        return site.api("peer/pair", {"action": "confirm", "id": session["id"], "code": session["code"],
                                      "scope": scope, "matched": True}, status=status)

    def assert_no_sharing(self):
        for site in (self.hq, self.dong):
            self.assertEqual(site.api("peer/status")["peers"], [])
            self.assertEqual(site.shared(), [])

    def assert_grants(self):
        for site, other, scope in ((self.hq, self.dong, "가상A동"), (self.dong, self.hq, "가상B동")):
            peers = site.api("peer/status")["peers"]
            self.assertEqual([(p["node_id"], p["host"], p["port"], p["scope"]) for p in peers],
                             [(other.card["node_id"], "127.0.0.1", other.peer_port, scope)])

    def test_number_exchange_both_approvals_scoped_transfer_and_restart(self):
        with self.hq.running(), self.dong.running():
            self.assertEqual(self.hq.api("peer/pair")["state"], "idle", "번호 연결 관리 경로가 필요합니다.")
            self.hq.api("peer/pair", status=401, cookie="")
            hq_allowed = self.hq.intake("가상 본청 A", "가상A동")
            self.hq.intake("가상 본청 B", "가상B동")
            dong_allowed = self.dong.intake("가상 동 B", "가상B동")
            self.dong.intake("가상 동 A", "가상A동")
            receiver, sender = self.exchange_numbers()
            self.assert_no_sharing()
            self.assertEqual(self.confirm(self.dong, sender, "가상B동")["state"], "confirmed")
            self.assertEqual(self.hq.api("peer/pair")["state"], "compare")
            self.assert_no_sharing()
            self.confirm(self.hq, receiver, "가상A동")
            for site in (self.hq, self.dong):
                self.wait_for_pair(site, "done")
            self.assert_grants()
            # 양쪽 승인만으로 주기 동기화가 시작되는지 조회 경로로 확인한다.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                at_dong = [r["id"] for r in self.dong.shared()]
                at_hq = [r["id"] for r in self.hq.shared()]
                self.assertTrue(set(at_dong) <= {hq_allowed["id"]})
                self.assertTrue(set(at_hq) <= {dong_allowed["id"]})
                if at_dong == [hq_allowed["id"]] and at_hq == [dong_allowed["id"]]:
                    break
                time.sleep(0.4)
            else:
                self.fail("양쪽이 승인한 뒤 공유할 동의 접수가 자동으로 도착하지 않았습니다.")

        with self.hq.running(), self.dong.running():
            self.assert_grants()
            self.assertEqual(self.dong.api("peer/pair")["state"], "idle")
            following = self.hq.intake("가상 재실행 뒤 접수", "가상A동")
            self.assertEqual(self.dong.pull(self.hq), "OK")
            self.assertCountEqual([r["id"] for r in self.dong.shared()], [hq_allowed["id"], following["id"]])
            receiver, sender = self.exchange_numbers()
            self.assertEqual(receiver["existing_scope"], "가상A동")
            self.assertEqual(sender["existing_scope"], "가상B동")
            self.hq.api("peer/pair", {"action": "cancel", "id": receiver["id"]})
            self.wait_for_pair(self.dong, "cancelled", "error")
            self.assert_grants()

    def test_mismatch_cancel_and_stale_confirmation_do_not_authorize(self):
        with self.hq.running(), self.dong.running():
            receiver, sender = self.exchange_numbers()
            other_code = f"{(int(receiver['code']) + 1) % 1_000_000:06d}"
            self.confirm(self.hq, {**receiver, "code": other_code}, "가상A동", status=400)
            self.assert_no_sharing()
            if self.hq.api("peer/pair")["state"] == "compare":
                self.hq.api("peer/pair", {"action": "cancel", "id": receiver["id"]})
            self.wait_for_pair(self.dong, "cancelled", "error")

            next_receiver, next_sender = self.exchange_numbers()
            self.assertNotEqual(receiver["id"], next_receiver["id"])
            self.assertNotEqual(sender["id"], next_sender["id"])
            self.confirm(self.hq, {**next_receiver, "id": receiver["id"]}, "가상A동", status=400)
            self.assertEqual(self.hq.api("peer/pair")["id"], next_receiver["id"])
            self.confirm(self.hq, next_receiver, "가상A동")
            self.assert_no_sharing()
            self.dong.api("peer/pair", {"action": "cancel", "id": next_sender["id"]})
            self.wait_for_pair(self.hq, "cancelled", "error")
            self.assert_no_sharing()

            final_receiver, final_sender = self.exchange_numbers()
            self.confirm(self.hq, final_receiver, "가상A동")
            self.confirm(self.dong, final_sender, "가상B동")
            for site in (self.hq, self.dong):
                self.wait_for_pair(site, "done")
            self.assert_grants()

    @unittest.skipUnless(os.environ.get("DG_PEER_PAIR_COMPAT_EXE"), "이전 0.14.68 실행 파일 지정 시 검사")
    def test_older_pc_supports_card_connections_after_number_request(self):
        with self.dong.running():
            with patch.dict(os.environ, {"DG_PEER_TEST_EXE": os.environ["DG_PEER_PAIR_COMPAT_EXE"]}), self.hq.running():
                self.dong.api("peer/pair", {"action": "connect", "host": "127.0.0.1", "port": self.hq.peer_port})
                ended = self.wait_for_pair(self.dong, "error")
                self.assertTrue(ended["message"])
                self.assert_no_sharing()
                self.hq.approve(self.dong, "가상A동")
                self.dong.approve(self.hq, "가상B동")
                self.assert_grants()
                allowed = self.hq.intake("가상 이전 버전 A", "가상A동")
                self.assertEqual(self.dong.pull(self.hq), "OK")
                self.assertEqual([r["id"] for r in self.dong.shared()], [allowed["id"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
