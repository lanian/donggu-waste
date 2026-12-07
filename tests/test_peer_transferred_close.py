"""동간 이관 뒤의 배정과 마감을 본청·두 동의 독립 데스크톱에서 확인한다.

DG_PEER_TEST_EXE를 지정하면 동일한 시험을 해당 Windows 배포 실행 파일로 수행한다.
"""

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest

from test_peer_offices import Office, ROOT


class TransferredCloseTest(unittest.TestCase):
    def test_old_office_close_preserves_visit_and_headquarters_counts_it_once(self):
        with tempfile.TemporaryDirectory(prefix="dong-transferred-close-") as temp, ExitStack() as stack:
            root = Path(temp)
            hq = Office(root / "hq", "가상 본청", "*")
            origin = Office(root / "origin", "가상 A동 PC", "가상A동")
            destination = Office(root / "destination", "가상 B동 PC", "가상B동")
            for office in (hq, origin, destination):
                stack.enter_context(office.running())
            for left, right in ((hq, origin), (hq, destination), (origin, destination)):
                left.approve(right, right.scope)
                right.approve(left, left.scope)

            day = origin.api("bootstrap")["today"]
            closing = f"close?date={day}"
            route = f"assign/current?date={day}"
            catalog = json.loads((ROOT / "data/fee_table.json").read_text(encoding="utf-8"))
            fridge = next(row for row in catalog["rows"] if row["name"] == "냉장고 (업소용 제외)"
                          and row["spec"] == "800ℓ 이상" and row["status"] == "CONFIRMED")
            crew = origin.api("crews", {"name": "가상 이관 방문팀", "capacity_m3": 12})["id"]
            home = next(dong for dong in origin.api("bootstrap")["dongs"] if dong["name"] == origin.scope)
            origin.api("dongs", {**home, "crew_id": crew})
            request = origin.api("requests", {
                "name": "가상 이관 신청인", "phone": "01000000000", "address": "가상시 시험로 12",
                "dong": origin.scope, "planned_date": day, "lat": 35.146, "lon": 126.922,
                "items": [{"fee_rate_id": fridge["id"], "qty": 1}],
            })
            rid = request["id"]
            calculated = origin.api("route", {"date": day, "crew_ids": [crew], "request_ids": [rid], "time_limit": 1})
            plan = {r["crew_id"]: r["stops"] for r in calculated["routes"]}
            self.assertEqual([stop["request_id"] for stop in plan[crew]], [rid], calculated.get("unassigned"))
            batch, = origin.api("assign", {"date": day, "plan": plan, "depot_basis": calculated["depot_basis"]})
            moved = origin.api("requests/bulk", {
                "action": "dong", "ids": [rid], "dong": destination.scope, "reason": "가상 주소의 담당 동 이관",
            })
            self.assertEqual(moved["changed"], 1)
            original = origin.api(f"requests/{rid}")
            fee = original["payment"]["levied"]
            self.assertGreater(fee, 0)
            self.assertEqual(fee, fridge["price"])
            self.assertEqual((original["dong"], original["planned_date"]), (destination.scope, day))
            assigned = origin.api(route)
            self.assertEqual([(b["batch_id"], b["crew_id"], [s["request_id"] for s in b["stops"]])
                              for b in assigned], [(batch["batch_id"], crew, [rid])])

            def sync():
                # 새 담당 동이 원본을 받은 다음, 본청이 양쪽의 마감 자료를 확인한다.
                for receiver, sender in ((destination, origin), (origin, destination), (hq, origin), (hq, destination)):
                    self.assertEqual(receiver.pull(sender), "OK", (receiver.label, sender.label))

            def check_total(phase):
                view = hq.api(closing)["peer"]
                with self.subTest(phase=phase, check="본청 접수·부과액"):
                    self.assertEqual(view["duplicates"], 0)
                    self.assertIsNotNone(view["combined"])
                    self.assertEqual((view["combined"]["total"], view["combined"]["levied"]), (1, fee))
                return view

            sync()
            for office in (destination, hq):
                received = office.shared()
                self.assertEqual([(r["id"], r["dong"], r["receipt_no"]) for r in received],
                                 [(rid, destination.scope, request["receipt_no"])])
            before = check_total("두 동 마감 전")
            with self.subTest(phase="두 동 마감 전", check="본청 마감 보류"):
                self.assertTrue(before["blockers"], before["sources"])

            recorded = origin.api("close", {"date": day})
            with self.subTest(phase="종전 담당 동 마감", check="이관 접수 이월 제외"):
                self.assertNotIn(rid, [r["id"] for r in recorded["carried"]])
            current = origin.api(f"requests/{rid}")
            with self.subTest(phase="종전 담당 동 마감", check="예정일·동 보존"):
                self.assertEqual((current["planned_date"], current["dong"]), (day, destination.scope))
            with self.subTest(phase="종전 담당 동 마감", check="활성 배정 보존"):
                self.assertEqual(origin.api(route), assigned)
            sync()
            pending = check_total("새 담당 동 마감 전")
            with self.subTest(phase="새 담당 동 마감 전", check="본청 마감 보류"):
                self.assertTrue(pending["blockers"], pending["sources"])
                self.assertIn("보류", hq.api("close", {"date": day}, status=400)["error"])

            destination.api("close", {"date": day})
            for attempt in range(2):
                sync()
                final = check_total(f"새 담당 동 마감 후 {attempt + 1}회 동기화")
                self.assertEqual(final["blockers"], [], final["sources"])
            self.assertEqual(hq.api("close", {"date": day})["seq"], 1)
            check_total("본청 마감 기록 후")


if __name__ == "__main__":
    unittest.main(verbosity=2)
