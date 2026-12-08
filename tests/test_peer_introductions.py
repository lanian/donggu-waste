"""세 지점의 정상 업무·관리 API로, 소개와 직접 연결의 경계를 확인한다."""
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_peer_offices import Office


class PeerIntroductionTest(unittest.TestCase):
    def test_optional_auto_intro_for_new_partners_keeps_local_approval(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="dg-auto-intro-")))
        scope = "가상A동"
        a, b, c = [Office(root / name, "시험 " + name, scope) for name in ("A", "B", "C")]
        with a.running(), c.running():
            with b.running():
                def candidates(site):
                    self.assertEqual(site.pull(b), "OK")
                    return site.api("peer/status")["introductions"]

                self.assertIs(b.api("peer/status").get("auto_introductions"), False, "자동 소개는 처음에 꺼져 있어야 합니다.")
                for site in (a, c):
                    site.approve(b, scope)
                b.approve(a, scope)
                self.assertEqual(a.pull(b), "OK")
                self.assertEqual(b.pull(a), "OK")
                b.api("peer/auto-introduce", {"enabled": "true"}, status=400)
                self.assertTrue(b.api("peer/auto-introduce", {"enabled": True})["auto_introductions"])
                # C가 나중에 가입해도 양쪽 후보가 주기 동기화로 도착해야 한다. 상태 조회만 한다.
                b.approve(c, scope)
                via = b.card["node_id"]
                pair = {"first": a.card["node_id"], "second": c.card["node_id"]}
                left, right = {"via": via, "card": c.card}, {"via": via, "card": a.card}
                deadline = time.monotonic() + 110
                while time.monotonic() < deadline:
                    if a.api("peer/status")["introductions"] == [left] and c.api("peer/status")["introductions"] == [right]:
                        break
                    time.sleep(0.5)
                else:
                    self.fail("자동 소개를 켠 B의 두 상대에게 주기 동기화로 연결 후보가 도착하지 않았습니다.")
                self.assertEqual(b.api("peer/status")["introduction_pairs"], [])
                ticket = a.intake("가상 자동 소개 접수", scope)
                self.assertEqual(c.shared(), [])
                a.api("peer/intro-dismiss", {"via": via, "node_id": c.card["node_id"]})
                self.assertEqual(candidates(a), [])
                self.assertFalse(b.api("peer/auto-introduce", {"enabled": False})["auto_introductions"])
                self.assertEqual(candidates(a), [])
                self.assertEqual(candidates(c), [])
                c.api("peer/approve", {**right, "scope": scope}, status=400)
            with b.running():
                self.assertFalse(b.api("peer/status")["auto_introductions"])
                b.api("peer/auto-introduce", {"enabled": True})
                self.assertEqual(candidates(a), [], "같은 자동 후보를 거절한 지점에 다시 표시하지 않습니다.")
                self.assertEqual(candidates(c), [right])
                b.api("peer/introduce", {**pair, "withdraw": True})
                self.assertEqual(candidates(c), [])
                b.api("peer/introduce", pair)  # 명시적으로 다시 소개한 쌍은 자동 소개 중지 후에도 유지한다.
                b.api("peer/auto-introduce", {"enabled": False})
                self.assertEqual(candidates(a), [left])
                self.assertEqual(candidates(c), [right])
                b.api("peer/introduce", {**pair, "withdraw": True})
                self.assertEqual(candidates(a), [])
                self.assertEqual(candidates(c), [])
                b.api("peer/auto-introduce", {"enabled": True})
            with b.running():
                state = b.api("peer/status")
                self.assertTrue(state["auto_introductions"])
                self.assertEqual(state["introduction_pairs"], [])
                self.assertEqual(candidates(a), [left])
                self.assertEqual(candidates(c), [right])
                a.api("peer/approve", {**left, "scope": scope})
                self.assertEqual(a.pull(c), "WAITING")
                self.assertEqual(c.shared(), [])
            c.api("peer/approve", {**right, "scope": scope})
            self.assertEqual(c.pull(a), "OK")
            self.assertEqual([row["id"] for row in c.shared()], [ticket["id"]])

    @unittest.skipUnless(os.environ.get("DG_PEER_V20_EXE"), "0.14.67 실행 파일 지정 시 검사")
    def test_upgrade_preserves_manual_pairs_and_can_introduce_to_v20(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="dg-auto-intro-v20-")))
        scope = "가상A동"
        a, b, c = [Office(root / name, "시험 " + name, scope) for name in ("A", "B", "C")]
        with c.running(), ExitStack() as clients:
            with patch.dict(os.environ, {"DG_PEER_TEST_EXE": os.environ["DG_PEER_V20_EXE"]}):
                clients.enter_context(a.running())
                with b.running():
                    for site in (a, c):
                        b.approve(site, scope)
                        site.approve(b, scope)
                        self.assertEqual(site.pull(b), "OK")
                        self.assertEqual(b.pull(site), "OK")
                    pair = {"first": a.card["node_id"], "second": c.card["node_id"]}
                    previous = b.api("peer/introduce", pair)
                    self.assertNotIn("auto_introductions", previous)
            with b.running():  # B만 갱신한다. A는 기존 실행 파일로 계속 동기화한다.
                current = b.api("peer/status")
                self.assertFalse(current["auto_introductions"])
                self.assertEqual(current["introduction_pairs"], previous["introduction_pairs"])
                self.assertEqual(current["card"], previous["card"])
                b.api("peer/introduce", {**pair, "withdraw": True})
                self.assertEqual(a.pull(b), "OK")
                self.assertEqual(a.api("peer/status")["introductions"], [])
                b.api("peer/auto-introduce", {"enabled": True})
                self.assertEqual(a.pull(b), "OK")
                self.assertEqual(a.api("peer/status")["introductions"], [{"via": b.card["node_id"], "card": c.card}])
                self.assertEqual([row["node_id"] for row in a.api("peer/status")["peers"]], [b.card["node_id"]])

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
