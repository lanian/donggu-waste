"""임시 번호 연결의 수명, 명시적 승인, 취소와 기존 권한 보존을 가상 장부로 검증한다."""
import unittest
from unittest.mock import Mock

import test_peer_sync
from dgpc import peer_sync, service


class PairingStateTests(unittest.TestCase):
    def setUp(self):
        offices = test_peer_sync.PeerSyncTest()
        self.addCleanup(offices.doCleanups)
        offices.setUp()
        self.db, self.runtime, _ = offices.a
        self.remote = offices.b[2]
        self.assertTrue(hasattr(self.runtime, "pairing"), "번호 연결은 운영 동기화 런타임에서 열어야 합니다.")
        self.pairing = self.runtime.pairing
        self.owner = "synthetic-session"
        self.live = Mock(return_value=True)
        self.spec = (offices.a[2]["host"], offices.a[2]["port"], offices.a[2]["node_id"])

    def command(self, action, **fields):
        with self.runtime.lock:
            return self.pairing.command_locked({"action": action, **fields}, self.owner, self.live)

    def state(self, owner=None):
        with self.runtime.lock:
            return self.pairing.status_locked(owner or self.owner)

    def compare(self):
        started = self.command("listen")
        job = self.pairing.take(self.spec)
        self.assertIsNotNone(job)
        self.assertIsNone(self.pairing.take(self.spec))
        job.present(self.remote, "003456")
        return job, started["id"]

    def test_expiry_cancellation_and_owner_do_not_leak_comparison_or_grant(self):
        self.assertEqual(self.state()["state"], "idle")
        job, first = self.compare()
        self.assertEqual(self.state()["code"], "003456")
        self.assertFalse(self.state("other-session").get("code"))
        with self.runtime.lock, self.assertRaisesRegex(service.UserError, "다른 로그인"):
            self.pairing.command_locked({"action": "listen"}, "other-session", self.live)
        with self.assertRaises(service.UserError):
            self.command("confirm", id=first, code="003456", scope="가상A동", matched=False)
        self.assertFalse(job.approved())
        with self.assertRaises(service.UserError):
            self.command("confirm", id=first, code="345600", scope="가상A동", matched=True)
        self.assertTrue(job.cancel.is_set())
        replacement, second = self.compare()
        with self.assertRaises(service.UserError):
            self.command("cancel", id=first)
        self.assertNotEqual(first, second)
        replacement.deadline = 0
        self.assertEqual(self.state()["state"], "expired")
        self.assertFalse(self.state().get("code"))
        self.assertEqual(peer_sync.status(self.db)["peers"], [])

    def test_failure_tells_a_cancelled_peer_from_an_unreachable_one_and_mentions_clocks(self):
        job, _ = self.compare()
        job.fail()  # 번호를 대조하던 상대가 취소하면 통신이 끊긴다
        self.assertEqual(self.state()["state"], "error")
        self.assertIn("상대가 취소했", self.state()["message"])
        self.assertNotIn("버전", self.state()["message"])
        self.command("listen")
        self.pairing.take(self.spec).fail()
        self.assertIn("두 PC의 날짜·시각도 확인하세요", self.state()["message"])
        with self.assertRaisesRegex(service.UserError, "두 PC의 날짜·시각도 확인하세요"):
            peer_sync.approve(self.db, {"card": {**self.remote, "cert_pem": "synthetic"}, "scope": "*"})

    def test_admin_session_and_grant_rechecked_before_final_write(self):
        job, handle = self.compare()
        self.command("confirm", id=handle, code="003456", scope="가상A동", matched=True)
        self.assertTrue(job.approved())
        self.assertEqual(peer_sync.status(self.db)["peers"], [])
        self.live.return_value = False
        with self.assertRaises((OSError, service.UserError)):
            job.finish()
        self.assertEqual(peer_sync.status(self.db)["peers"], [])
        self.live.return_value = True
        job, handle = self.compare()
        self.command("confirm", id=handle, code="003456", scope="가상A동", matched=True)
        job.finish()
        saved = peer_sync.status(self.db)["peers"][0]
        other, handle = self.compare()
        self.assertEqual(self.state()["existing_scope"], "가상A동")
        with self.assertRaises(service.UserError):
            self.command("confirm", id=handle, code="003456", scope="*", matched=True)
        self.command("confirm", id=handle, code="003456", scope="가상A동", matched=True)
        peer_sync.remove(self.db, self.remote["node_id"])
        with self.assertRaises((OSError, service.UserError)):
            other.finish()
        self.assertEqual(saved["scope"], "가상A동")
        self.assertEqual(peer_sync.status(self.db)["peers"], [])

    def test_disable_or_shutdown_invalidates_the_session(self):
        job, handle = self.compare()
        peer_sync.configure(self.db, {"enabled": False})
        self.assertFalse(job.approved())
        self.assertEqual(self.state()["state"], "cancelled")
        with self.assertRaises(service.UserError):
            self.command("listen")
        self.runtime.close()
        self.assertTrue(job.cancel.is_set())

    def test_final_ack_failure_tells_the_admin_how_to_retry_without_replacing_a_grant(self):
        job, handle = self.compare()
        self.command("confirm", id=handle, code="003456", scope="가상A동", matched=True)
        self.assertTrue(hasattr(job, "begin_finish"), "마지막 응답 유실은 번호 대조 전 취소와 구분해야 합니다.")
        job.begin_finish()
        self.assertTrue(self.state()["finalizing"])
        with self.assertRaises(service.UserError):
            self.command("cancel", id=handle)
        job.fail()
        self.assertEqual(self.state()["state"], "error")
        self.assertIn("승인이 저장됐을 수", self.state()["message"])
        peer_sync.approve(self.db, {"card": self.remote, "scope": "가상A동", "label": "기존 맞춤 이름"})
        grant = self.db.execute("SELECT * FROM peer_partner").fetchall()
        retry, handle = self.compare()
        self.command("confirm", id=handle, code="003456", scope="가상A동", matched=True)
        retry.begin_finish()
        retry.finish()
        self.assertEqual(self.state()["state"], "done")
        self.assertEqual(self.db.execute("SELECT * FROM peer_partner").fetchall(), grant)


if __name__ == "__main__":
    unittest.main()
