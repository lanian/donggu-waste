"""품목 보정값이 차량 한도와 하차 전후 물량에 같은 단위로 적용되는지 검사한다."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pc"))
from dgpc import routing


class ItemLoadRoutingTest(unittest.TestCase):
    depot = {"lat": 35.15, "lon": 126.92}
    crew = {"id": "a", "name": "가상 수거팀", "capacity_m3": 1, "capacity_kg": 1,
            "shift_start": "09:00", "shift_end": "15:00"}

    def jobs(self, rates, *, same_site=False, qty=1):
        return [{"id": f"r{i}", "address": "가상 수거장" if same_site else f"가상길 {i}",
                 "lat": self.depot["lat"] + (0 if same_site else i * .002), "lon": self.depot["lon"],
                 "items": [{"fee_rate_id": rate, "name": "가상 품목", "qty": qty}]}
                for i, rate in enumerate(rates)]

    def plan(self, jobs, crews=None, **kwargs):
        return routing.plan(jobs, crews or [self.crew], self.depot, travel_method="ESTIMATE",
                            time_limit_s=1, service_base=1, service_per_item=0, **kwargs)

    def test_only_matching_fee_rate_uses_measured_unit_weight(self):
        chair = {"name": "의자", "fee_rate_id": "규격-1", "qty": 3}
        other = {**chair, "fee_rate_id": "규격-2"}
        weights = {"규격-1": 1.125}
        self.assertEqual(routing.weight_of(chair, weights), 3.375)
        self.assertEqual(routing.weight_of(other, weights), routing.weight_of(other))
        self.assertEqual(routing.weight_of({**chair, "qty": 0}, weights), 0)

    def test_request_larger_than_a_vehicle_says_what_to_do(self):
        """한 접수가 차량 1대보다 크면 팀을 더하거나 미뤄도 들어가지 않는다. 나눠 접수하거나 큰 차에 배정하라고 알린다."""
        big, small = self.jobs(["큰", "작은"])
        options = {"volume_overrides": {"큰": 3, "작은": .2}, "weight_overrides": {"큰": .1, "작은": .1}}
        heavy = {"volume_overrides": {"큰": .3, "작은": .2}, "weight_overrides": {"큰": 5, "작은": .1}}
        for name, load, must in (("부피", options, False), ("무게", heavy, False), ("오늘 필수", options, True)):
            with self.subTest(name=name):
                out, = self.plan([{**big, "must_today": must}, small], **load)["unassigned"]
                self.assertEqual(out["request_id"], big["id"])
                self.assertIn("보다 큼", out["reason"])
                self.assertIn("새 접수로 나누거나", out["reason"])
                self.assertIn("더 큰 팀", out["reason"])
                self.assertNotIn("팀을 더하거나", out["reason"], "팀을 더해도 들어가지 않는다")
        # 차에는 들어가는데 자리가 모자란 접수에는 이 안내를 붙이지 않는다.
        crowded, = self.plan(self.jobs(["중간", "중간"]), volume_overrides={"중간": .8}, weight_overrides={"중간": .1})["unassigned"]
        self.assertNotIn("새 접수로 나누거나", crowded["reason"])

    def test_request_totals_round_once_after_adding_lines(self):
        items = [{"fee_rate_id": "가", "qty": 2}, {"fee_rate_id": "나", "qty": 1}]
        self.assertEqual(routing.load_totals(items, {"가": .1004, "나": .1004}, {"가": .101, "나": .103}),
                         {"m3": .301, "kg": .305})

    def test_reordered_stops_use_millilitres_until_the_final_display(self):
        jobs = self.jobs(["가"] * 10)
        options = {"volume_overrides": {"가": .1234}, "weight_overrides": {"가": .001}}
        details = [routing.load_totals(job["items"], **options, with_units=True) for job in reversed(jobs)]
        self.assertEqual(details[0], {"m3": .123, "kg": .001, "volume_ml": 123400})
        expected = sum(detail["volume_ml"] for detail in details) / 1_000_000
        self.assertEqual(expected, 1.234)
        result = self.plan(jobs, [{**self.crew, "capacity_m3": expected}], **options)
        self.assertEqual(result["unassigned"], [])
        self.assertEqual(result["routes"][0]["end_load_m3"], expected)
        self.assertEqual(result["summary"]["m3"], expected)

    def test_detail_keeps_millilitres_at_the_display_half_step(self):
        items = self.jobs(["가"])[0]["items"]
        for measured in (.1005, .1004999):
            with self.subTest(measured=measured):
                result = routing.load_totals(items, {"가": measured}, {"가": .001}, with_units=True)
                self.assertEqual(result, {"m3": .101, "kg": .001, "volume_ml": 100500})
        together = routing.load_totals(items + items, {"가": .1000001}, with_units=True)
        self.assertEqual(together["volume_ml"], 200001)

    def test_summary_stop_and_unload_share_the_same_display_rounding(self):
        options = {"volume_overrides": {"가": .1005}, "weight_overrides": {"가": .1}}
        job, = self.jobs(["가"])
        estimate = routing.load_totals(job["items"], **options)
        self.assertEqual(estimate["m3"], .101)
        result = self.plan([job], unload_site=self.depot, final_unload_return=True, **options)
        stop, = result["routes"][0]["stops"]
        for volume in (result["summary"]["m3"], stop["m3"], stop["load_m3"], stop["unload_after"]["volume_m3"]):
            self.assertEqual(volume, estimate["m3"])

    def test_individual_stops_cannot_round_down_excess_grams(self):
        jobs = self.jobs(["가"] * 3)
        result = self.plan(jobs, weight_overrides={"가": .334}, volume_overrides={"가": .1})
        route, = result["routes"]
        self.assertEqual(len(route["stops"]), 2)
        self.assertEqual(len(result["unassigned"]), 1)
        self.assertEqual([s["load_kg"] for s in route["stops"]], [.334, .668])
        self.assertEqual(route["end_load_kg"], .668)
        self.assertEqual(result["summary"]["kg"], 1.002)
        self.assertTrue(any("1.002" in warning for warning in result["summary"]["warnings"]))

    def test_volume_calibration_cannot_round_each_stop_down(self):
        unrestricted = {**self.crew, "capacity_kg": 0}
        route, = self.plan(self.jobs(["가"] * 3), [unrestricted],
                           volume_overrides={"가": .334})["routes"]
        self.assertEqual(len(route["stops"]), 2)
        self.assertEqual([stop["load_m3"] for stop in route["stops"]], [.334, .668])
        self.assertEqual(route["end_load_m3"], .668)

    def test_exact_decimal_limit_keeps_two_jobs_in_one_stop(self):
        jobs = self.jobs(["가", "나"], same_site=True)
        values = {"가": .1, "나": .2}
        cap = {**self.crew, "capacity_m3": .3, "capacity_kg": .3}
        result = self.plan(jobs, [cap], volume_overrides=values, weight_overrides=values)
        route, = result["routes"]
        self.assertEqual(result["unassigned"], [])
        self.assertEqual([s["same_place"] for s in route["stops"]], [2, 2])
        self.assertEqual((route["end_load_m3"], route["end_load_kg"]), (.3, .3))
        self.assertFalse(result["summary"]["warnings"])

    def test_auto_and_fixed_route_unload_before_crossing_gram_limit(self):
        jobs = self.jobs(["가", "가"])
        for fixed in (False, True):
            with self.subTest(fixed=fixed):
                options = {"fixed_plan": {"a": ["r0", "r1"]}, "live_state": {
                    "a": {"point": self.depot, "volume_m3": .1, "weight_kg": .25}}} if fixed else {}
                result = self.plan(jobs, weight_overrides={"가": .501}, volume_overrides={"가": .02},
                                   unload_site=self.depot, unload_min=2, final_unload_return=True, **options)
                route, = result["routes"]
                self.assertEqual(result["unassigned"], [])
                self.assertEqual(route["unloads"], 2)
                first, second = route["stops"]
                self.assertEqual(first["unload_kg"], .751 if fixed else .501)
                self.assertEqual(second["unload_kg"], .501)
                self.assertEqual(second["load_kg"], .501)
                self.assertTrue(second["unload_after"]["final"])
                self.assertEqual(route["end_load_kg"], 0)

    def test_mixed_fleet_has_no_implicit_weight_limit_for_unlimited_team(self):
        crews = [self.crew, {**self.crew, "id": "b", "capacity_kg": 0}]
        jobs = self.jobs(["가"], qty=40)
        result = self.plan(jobs, crews, volume_overrides={"가": .001}, weight_overrides={"가": 30000},
                           crew_required={"r0": "b"})
        self.assertEqual(result["unassigned"], [])
        route = next(r for r in result["routes"] if r["crew_id"] == "b")
        self.assertEqual(route["end_load_kg"], 1200000)
        self.assertFalse(any("최대 적재 중량" in w for w in result["summary"]["warnings"]))

    def test_loaded_truck_reports_final_unload_after_last_pickup_was_removed(self):
        result = self.plan([], fixed_plan={"a": []}, live_state={
            "a": {"point": self.depot, "volume_m3": 0, "weight_kg": .375}},
            unload_site=self.depot, final_unload_return=True)
        route, = result["routes"]
        self.assertEqual(route["stops"], [])
        self.assertEqual(route["final_unload"].get("weight_kg"), .375)
        self.assertEqual(route["final_unload"]["volume_m3"], 0)
        self.assertEqual(route["end_load_kg"], 0)


if __name__ == "__main__":
    unittest.main()
