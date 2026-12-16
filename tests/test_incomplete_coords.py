"""좌표 쌍·범위 검증과, 이미 저장된 불완전 좌표 접수만 배차에서 빼기 (임시 SQLCipher, 가상 접수).

실행: python tests/test_incomplete_coords.py
- 새 입력: 위도·경도 가운데 하나만 있거나 범위를 벗어나면 저장하지 않는다.
- 이미 저장된 불완전 좌표: 그 접수만 '위치 확인 필요'로 남기고 정상 접수의 추천은 끝까지 계산한다.
- 두 좌표가 모두 없는 접수는 지금처럼 '위치 지정 필요'로 남는다.
"""
from __future__ import annotations

import unittest

import test_pc_labels as fixture
from dgpc import core as C, routing, service as S

LAT, LON = 35.1512, 126.9212


class CoordinateInputTest(unittest.TestCase):
    setUp = fixture.NumberedLabelsTest.setUp
    tearDown = fixture.NumberedLabelsTest.tearDown

    def body(self, **extra):
        return {"name": "가상 좌표 주민", "phone": "01000008888", "address": "가상시 동구 좌표로 1", "items": [{"name": "가상 의자", "qty": 1}], **extra}

    def stored(self, rid):
        r = S.one(self.con, "SELECT lat, lon, geo_source FROM request WHERE id=?", (rid,))
        return r["lat"], r["lon"], r["geo_source"]

    def test_new_request_rejects_half_or_out_of_range(self):
        before = self.con.execute("SELECT COUNT(*) FROM request").fetchone()[0]
        for bad in ({"lat": LAT}, {"lon": LON}, {"lat": LAT, "lon": ""}, {"lat": None, "lon": LON}, {"lat": 95, "lon": LON}, {"lat": LAT, "lon": 181},
                    {"lat": "가상", "lon": LON}, {"lat": float("nan"), "lon": LON}, {"lat": float("inf"), "lon": LON}, {"lat": True, "lon": LON}):
            with self.subTest(bad=bad), self.assertRaisesRegex(C.UserError, "위도|경도"):
                S.create_request(self.con, self.body(**bad))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM request").fetchone()[0], before)

    def test_new_request_accepts_pair_and_no_location(self):
        both = S.create_request(self.con, self.body(lat=str(LAT), lon=str(LON), geo_source="MANUAL"))["id"]
        self.assertEqual(self.stored(both), (LAT, LON, "MANUAL"))
        none = S.create_request(self.con, self.body(phone="01000008889", address="가상시 동구 좌표로 2"))["id"]
        self.assertEqual(self.stored(none), (None, None, None))
        blank = S.create_request(self.con, self.body(phone="01000008890", address="가상시 동구 좌표로 3", lat="", lon=""))["id"]
        self.assertEqual(self.stored(blank), (None, None, None))

    def test_update_rejects_half_and_clears_source_with_location(self):
        rid = S.create_request(self.con, self.body(lat=LAT, lon=LON, geo_source="MANUAL"))["id"]
        r = S.get_request(self.con, rid)
        base = {"name": r["name"], "phone": r["phone"], "address": r["address"], "items": [{"line_id": i["line_id"], "name": i["name"], "qty": i["qty"]} for i in r["items"]]}
        with self.assertRaisesRegex(C.UserError, "위도|경도"):
            S.update_request(self.con, rid, {**base, "lat": LAT, "lon": None, "req_ver": 1}, "가상 수정")
        self.assertEqual(self.stored(rid), (LAT, LON, "MANUAL"))
        S.update_request(self.con, rid, {**base, "lat": LAT, "lon": LON, "geo_source": "MANUAL", "req_ver": 1}, "가상 수정")
        self.assertEqual(self.stored(rid), (LAT, LON, "MANUAL"))
        # 위치를 지우면 '직접 지정' 표시도 함께 지운다(좌표 없는 접수에 출처만 남지 않게)
        S.update_request(self.con, rid, {**base, "lat": None, "lon": None, "geo_source": None, "req_ver": 2}, "가상 위치 지움")
        self.assertEqual(self.stored(rid), (None, None, None))

    def test_stored_half_location_is_listed_as_missing(self):
        half = S.create_request(self.con, self.body(lat=LAT, lon=LON))["id"]
        full = S.create_request(self.con, self.body(phone="01000008891", address="가상시 동구 좌표로 4", lat=LAT, lon=LON))["id"]
        self.con.execute("UPDATE request SET lon=NULL WHERE id=?", (half,))  # 이전 판에서 저장된 불완전 좌표를 모사
        found = {x["id"] for x in S.search_requests(self.con, {"quick": "NOLOC"})["rows"]}
        self.assertIn(half, found, "불완전 좌표 접수도 '위치 없음' 빠른 조회에 나옴")
        self.assertNotIn(full, found)


class PlanSkipsOnlyIncompleteTest(unittest.TestCase):
    depot = {"lat": 35.15, "lon": 126.92}
    crew = {"id": "A", "name": "가상팀", "capacity_m3": 8, "shift_start": "09:00", "shift_end": "17:00"}

    def visit(self, rid, **kw):
        return {"id": rid, "address": f"가상길 {rid}", "spot_note": "", "items": [{"name": "의자", "qty": 1}], **kw}

    def plan(self, visits, **kw):
        return routing.plan(visits, [self.crew], self.depot, time_limit_s=1, travel_method="ESTIMATE", **kw)

    def test_incomplete_request_does_not_block_others(self):
        visits = [self.visit("ok1", lat=35.151, lon=126.921), self.visit("ok2", lat=35.153, lon=126.925),
                  self.visit("half_lat", lat=35.152, lon=None, must_today=True), self.visit("half_lon", lat=None, lon=126.923),
                  self.visit("range", lat=135.0, lon=126.92), self.visit("none", lat=None, lon=None)]
        result = self.plan(visits)
        planned = [s["request_id"] for s in result["routes"][0]["stops"]]
        self.assertEqual(sorted(planned), ["ok1", "ok2"], "정상 접수는 끝까지 계산")
        reasons = {u["request_id"]: u for u in result["unassigned"]}
        self.assertEqual(set(reasons), {"half_lat", "half_lon", "range", "none"})
        for rid in ("half_lat", "half_lon", "range"):
            self.assertIn("위치 확인 필요", reasons[rid]["reason"])
        self.assertTrue(reasons["half_lat"].get("must_today"))
        self.assertIn("위치 지정 필요", reasons["none"]["reason"])
        self.assertNotIn("위치 확인 필요", reasons["none"]["reason"])

    def test_only_incomplete_requests_returns_empty_routes(self):
        result = self.plan([self.visit("half", lat=35.152, lon=None)])
        self.assertEqual(result["routes"][0]["stops"], [])
        self.assertIn("위치 확인 필요", result["unassigned"][0]["reason"])

    def test_fixed_plan_names_the_incomplete_request(self):
        visits = [self.visit("ok1", lat=35.151, lon=126.921), self.visit("half", lat=35.152, lon=None), self.visit("none", lat=None, lon=None)]
        with self.assertRaisesRegex(C.UserError, "불완전"):
            self.plan(visits, fixed_plan={"A": ["ok1", "half"]})
        with self.assertRaisesRegex(C.UserError, "위치 없는 접수"):
            self.plan(visits, fixed_plan={"A": ["ok1", "none"]})
        result = self.plan(visits, fixed_plan={"A": ["ok1"]})
        self.assertEqual([s["request_id"] for s in result["routes"][0]["stops"]], ["ok1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
