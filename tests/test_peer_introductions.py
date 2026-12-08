"""세 지점의 정상 업무·관리 API로, 소개와 직접 연결의 경계를 확인한다."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_peer_offices import Office


class PeerIntroductionTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("DG_PEER_COMPAT_EXE"), "기존 운영 버전 실행 파일 지정 시 검사")
    def test_older_office_keeps_direct_sync_and_shows_it_needs_an_update_for_introductions(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="dg-peer-intro-compat-")))
        latest = Office(root / "new", "가상 새 버전", "가상A동")
        old = Office(root / "old", "가상 기존 버전", "가상A동")
        with latest.running():
            with patch.dict(os.environ, {"DG_PEER_TEST_EXE": os.environ["DG_PEER_COMPAT_EXE"]}), old.running():
                old.approve(latest, "가상A동")
                latest.approve(old, "가상A동")
                record = old.intake("가상 기존 접수", "가상A동")
                self.assertEqual(latest.pull(old), "OK")
                self.assertEqual(old.pull(latest), "OK")
                self.assertEqual([r["id"] for r in latest.shared()], [record["id"]])
                info = latest.api("peer/status")["peers"][0]
                self.assertFalse(info["can_introduce"], "기존 버전에는 소개를 보낼 수 없습니다.")
                self.assertEqual(info["intro_supported"], 0)
            with old.running():  # 동일한 0.14.66 장부를 새 버전으로 열어도 카드와 기존 접수가 유지된다.
                self.assertEqual(old.pull(latest), "OK")
                self.assertEqual(latest.pull(old), "OK")
                self.assertTrue(latest.api("peer/status")["peers"][0]["can_introduce"])
                self.assertEqual([r["id"] for r in latest.shared()], [record["id"]])

    def test_b_introduces_a_and_c_then_goes_offline(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="dg-peer-intro-")))
        scope = "가상A동"
        a = Office(root / "A", "가상 지점 A", "가상B동")
        b = Office(root / "B", "가상 지점 B", "*")
        c = Office(root / "C", "가상 지점 C", scope)
        with a.running(), c.running():
            with b.running():
                self.assertIn("introductions", b.api("peer/status"), "설정 화면에 받은 지점 소개가 필요합니다.")
                before = a.intake("가상 승인 전 접수", scope)
                for source, other in ((a, b), (b, a), (b, c), (c, b)):
                    source.approve(other, other.scope)
                for source, other in ((a, b), (b, a), (b, c), (c, b)):
                    self.assertEqual(source.pull(other), "OK")
                first, second, via = a.card["node_id"], c.card["node_id"], b.card["node_id"]
                self.assertEqual([r["id"] for r in b.shared()], [before["id"]])
                self.assertEqual(c.shared(), [])
                pair = {"first": first, "second": second}
                self.assertEqual(len(b.api("peer/introduce", pair)["introduction_pairs"]), 1)
                self.assertEqual(len(b.api("peer/introduce", {"first": second, "second": first})["introduction_pairs"]), 1)
                for source in (a, c, a):
                    self.assertEqual(source.pull(b), "OK")
                left = a.api("peer/status")["introductions"]
                right = c.api("peer/status")["introductions"]
                self.assertEqual(left, [{"via": via, "card": c.card}])
                self.assertEqual(right, [{"via": via, "card": a.card}])
                self.assertEqual(len(a.api("peer/status")["peers"]), 1)
                self.assertEqual(len(c.api("peer/status")["peers"]), 1)
                a.api("peer/intro-dismiss", {"via": via, "node_id": second})
                self.assertEqual(a.pull(b), "OK")
                self.assertEqual(a.api("peer/status")["introductions"], [])
                b.api("peer/introduce", {**pair, "withdraw": True})
                self.assertEqual(c.pull(b), "OK")
                self.assertEqual(c.api("peer/status")["introductions"], [])
                right_approval = {"card": right[0]["card"], "scope": a.scope, "via": via}
                c.api("peer/approve", right_approval, status=400)
                b.api("peer/introduce", pair)
                for source in (a, c):
                    self.assertEqual(source.pull(b), "OK")
                    self.assertEqual(len(source.api("peer/status")["introductions"]), 1)
                left_approval = {"card": left[0]["card"], "scope": scope, "via": via}
                a.api("peer/approve", {**left_approval, "card": {**c.card, "port": 19}}, status=400)
                a.api("peer/approve", left_approval)
                self.assertEqual(a.api("peer/status")["introductions"], [])
                self.assertEqual(a.pull(c), "WAITING")
                self.assertEqual(c.shared(), [])
            # 양쪽에 카드가 도착했다. B가 꺼진 뒤에도 C에서 직접 승인할 수 있다.
            c.api("peer/approve", right_approval)
            allowed = a.intake("가상 A 접수", scope)
            a.intake("가상 A 다른 동 접수", "가상B동")
            backward = c.intake("가상 C 접수", a.scope)
            # 실제 주기 동기화로 새 접수가 양쪽에 도착해야 한다. 조회는 동기화를 시작하지 않는다.
            deadline = time.monotonic() + 110
            while time.monotonic() < deadline:
                received_c = {row["id"] for row in c.shared()}
                received_a = {row["id"] for row in a.shared()}
                if allowed["id"] in received_c and backward["id"] in received_a:
                    break
                time.sleep(0.5)
            else:
                self.fail("B 종료 뒤 A와 C가 새 접수를 자동 동기화하지 못했습니다.")
            for _ in range(2):
                self.assertEqual(c.pull(a), "OK")
                self.assertEqual(a.pull(c), "OK")
            self.assertCountEqual([row["id"] for row in c.shared()], [before["id"], allowed["id"]])
            self.assertEqual([row["id"] for row in a.shared()], [backward["id"]])
            self.assertEqual(c.shared()[0]["source_label"], a.label)


if __name__ == "__main__":
    unittest.main()
