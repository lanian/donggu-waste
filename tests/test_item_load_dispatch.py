"""실제 본청·동별 배차와 하차 대사에 품목별 부피·중량 보정이 같은 기준으로 적용되는지 검사한다."""
from datetime import date, timedelta
import unittest
import uuid

from test_label_usage_api import UsageHTTPCase
from dgpc import area, service as S


class ItemLoadDispatchTests(UsageHTTPCase):
    post_timeout = 30

    def setUp(self):
        super().setUp()
        self.day = S.today_kst()
        self.crew = S.save_crew(self.con, {'name': '가상 보정팀', 'capacity_m3': 6, 'capacity_kg': 130})
        self.dong = area.save_dong(self.con, {'name': '가상보정동', 'crew_id': self.crew})
        S.create_user(self.con, 'calibration_dong', '가상 동 담당자', 'DONG', 'test-calibration-dong', dong_ids=[self.dong])
        self.dong_cookie = self.login('calibration_dong', 'test-calibration-dong')
        S.save_settings(self.con, {'external': {'travel_method': 'ESTIMATE'}})
        self.fee = next(r['id'] for r in S.FEE_ROWS.values() if (r['name'], r['spec']) == ('장롱', '90cm 이상 1쪽당'))
        self.request_id = S.create_request(self.con, {
            **self.request_body(), 'dong': '가상보정동', 'planned_date': self.day, 'lat': 35.15, 'lon': 126.93,
            'items': [{'fee_rate_id': self.fee, 'qty': 2}],
        })['id']

    def calibrate(self, **changes):
        status, result, _ = self.post('volumes', {'fee_rate_id': self.fee, **changes}, self.admin_cookie)
        self.assertEqual(status, 200, result)

    def route(self, dong=False):
        body = {'date': self.day, 'crew_ids': [self.crew], 'time_limit': 1}
        if dong:
            body['dong'] = self.dong
        route = 'dong-work/route' if dong else 'route'
        status, result, _ = self.post(route, body, self.dong_cookie if dong else self.admin_cookie)
        self.assertEqual(status, 200, result)
        return result

    def confirm(self, result, dong=False):
        body = {'date': self.day, 'plan': {r['crew_id']: r['stops'] for r in result['routes']}}
        if dong:
            return self.post('dong-work/assign', {**body, 'dong': self.dong, 'basis': result['basis']}, self.dong_cookie)
        return self.post('assign', {**body, 'depot_basis': result['depot_basis']}, self.admin_cookie)

    def test_both_route_screens_use_independent_unit_values(self):
        self.calibrate(m3=0.1234)
        for dong in (False, True):
            with self.subTest(dong=dong, condition='부피만 실측'):
                result = self.route(dong)
                self.assert_calculated(result, m3=0.247, kg=110)
                self.assertEqual(result['requests'][self.request_id]['volume_ml'], 246800)
        self.calibrate(kg=64.625)
        for dong in (False, True):
            with self.subTest(dong=dong, condition='중량만 변경'):
                self.assert_calculated(self.route(dong), m3=0.247, kg=129.25)
        self.calibrate(kg=65.125)
        for dong in (False, True):
            with self.subTest(dong=dong, condition='130kg 한도 초과'):
                result = self.route(dong)
                self.assertEqual([u['request_id'] for u in result['unassigned']], [self.request_id])
                self.assertFalse(any(r['stops'] for r in result['routes']))
                self.assertEqual(result['requests'][self.request_id]['kg'], 130.25)
                self.assertEqual(result['requests'][self.request_id]['m3'], 0.247)
                self.assertEqual(result['requests'][self.request_id]['volume_ml'], 246800)

    def assert_calculated(self, result, m3, kg):
        self.assertEqual(result['unassigned'], [])
        stop, = result['routes'][0]['stops']
        self.assertEqual(stop['request_id'], self.request_id)
        for row in (stop, result['requests'][self.request_id], result['summary']):
            self.assertEqual((row['m3'], row['kg']), (m3, kg))
        self.assertEqual((stop['load_m3'], stop['load_kg']), (m3, kg))

    def check_stale_confirmation(self, dong):
        original = self.route(dong)
        status, _, _ = self.confirm(original, dong)
        self.assertEqual(status, 200)
        before = S.rows(self.con, 'SELECT id, assign_ver, status, route_json FROM assignment_batch ORDER BY id')
        self.assertEqual(len(before), 1)
        result = self.route(dong)
        self.calibrate(kg=45.25)
        status, error, _ = self.confirm(result, dong)
        self.assertEqual(status, 409, error)
        self.assertTrue(error['stale'])
        self.assertEqual(S.rows(self.con, 'SELECT id, assign_ver, status, route_json FROM assignment_batch ORDER BY id'), before)
        self.assert_calculated(self.route(dong), m3=2.2, kg=90.5)

    def test_hq_checks_calibration_before_confirming(self):
        self.check_stale_confirmation(dong=False)

    def test_dong_checks_calibration_before_confirming(self):
        self.check_stale_confirmation(dong=True)

    def test_fixed_order_recalculation_reads_the_latest_measurement(self):
        original = self.route()
        body = {'date': self.day, 'crew_ids': [self.crew], 'time_limit': 1,
                'fixed_plan': {self.crew: [self.request_id]}, 'request_ids': [self.request_id],
                'depot_basis': original['depot_basis']}
        self.calibrate(kg=65.125)
        status, too_heavy, _ = self.post('route', body, self.admin_cookie)
        self.assertEqual(status, 200, too_heavy)
        self.assertTrue(too_heavy.get('infeasible'), '현재 차량 한도를 넘는 고정 방문은 확정 가능한 노선이 될 수 없습니다.')
        self.assertEqual(too_heavy['requests'][self.request_id]['kg'], 130.25)
        self.calibrate(kg=45.375)
        status, recalculated, _ = self.post('route', body, self.admin_cookie)
        self.assertEqual(status, 200, recalculated)
        self.assertTrue(recalculated['fixed_order'])
        self.assert_calculated(recalculated, m3=2.2, kg=90.75)
        status, value, _ = self.confirm(recalculated)
        self.assertEqual(status, 200, value)

    def test_check_uses_collected_quantity_and_leaves_recorded_weight_intact(self):
        S.receive_range(self.con, '7101', '7105', dong_id=self.dong, received_on=self.day)
        req = S.get_request(self.con, self.request_id)
        line, = req['collection']['lines']
        status, value, _ = self.post(f'requests/{self.request_id}/collection', {
            'req_ver': req['req_ver'], 'basis': req['collection']['basis'], 'labels_checked': True,
            'collected_on': self.day, 'reason': '가상 부분 수거', 'client_req_id': str(uuid.uuid4()),
            'items': [{'line_id': line['line_id'], 'qty': 1}],
        }, self.admin_cookie)
        self.assertEqual((status, value.get('status')), (200, 'PARTIAL'), value)
        status, value, _ = self.post('unloads', {
            'crew_id': self.crew, 'work_date': self.day, 'at_time': '12:30', 'place': '가상 반입지',
            'volume_m3': 0.9, 'weight_kg': 60.75, 'client_req_id': str(uuid.uuid4()),
        }, self.admin_cookie)
        self.assertEqual(status, 200, value)
        self.calibrate(m3=0.8, kg=59.125)
        status, check = self.get(f'load-check?start={self.day}&end={self.day}', self.admin_cookie)
        self.assertEqual(status, 200, check)
        day, = check['days']
        for row in (day, check):
            self.assertEqual((row['est_m3'], row['est_kg']), (0.8, 59.125))
            self.assertEqual((row['rec_m3'], row['rec_kg']), (0.9, 60.75))
        self.assertEqual(check['kg_pct'], round(100 * 60.75 / 59.125))
        for dong in (False, True):
            with self.subTest(dong=dong):
                self.assert_calculated(self.route(dong), m3=0.8, kg=59.125)

    def test_load_check_compares_only_fully_measured_days_per_unit(self):
        today = date.fromisoformat(self.day)
        fine_volume, no_collection, missing_kg, complete, missing_volume = [
            (today - timedelta(days=back)).isoformat() for back in (4, 3, 2, 1, 0)]
        S.receive_range(self.con, '8201', '8208', dong_id=self.dong, received_on=fine_volume)
        self.calibrate(m3=1, kg=50)

        for day, qty in ((fine_volume, 1), (missing_kg, 2), (complete, 1), (missing_volume, 1)):
            if day == self.day:
                rid = self.request_id
            else:
                rid = S.create_request(self.con, {**self.request_body(), 'dong': '가상보정동', 'planned_date': day,
                                                  'items': [{'fee_rate_id': self.fee, 'qty': qty}]})['id']
            req = S.get_request(self.con, rid)
            line, = req['collection']['lines']
            status, value, _ = self.post(f'requests/{rid}/collection', {
                'req_ver': req['req_ver'], 'basis': req['collection']['basis'], 'labels_checked': True,
                'collected_on': day, 'reason': '가상 계측', 'client_req_id': str(uuid.uuid4()),
                'items': [{'line_id': line['line_id'], 'qty': qty}],
            }, self.admin_cookie)
            self.assertEqual(status, 200, value)

        for day, fields in (
            (fine_volume, {'volume_m3': 0.125}),
            (no_collection, {'volume_m3': 9, 'weight_kg': 987}),
            (missing_kg, {'volume_m3': 1.5, 'weight_kg': 50}), (missing_kg, {'volume_m3': 1.5}),
            (complete, {'volume_m3': 0, 'weight_kg': 0}), (complete, {'volume_m3': 0.5, 'weight_kg': 65}),
            (missing_volume, {'volume_m3': 2, 'weight_kg': 10}), (missing_volume, {'weight_kg': 15}),
        ):
            status, value, _ = self.post('unloads', {
                'crew_id': self.crew, 'work_date': day, 'place': '가상 반입지', **fields,
                'client_req_id': str(uuid.uuid4()),
            }, self.admin_cookie)
            self.assertEqual(status, 200, value)

        def load_check(start, end):
            status, result = self.get(f'load-check?start={start}&end={end}', self.admin_cookie)
            self.assertEqual(status, 200, result)
            return result

        for day, expected in ((missing_kg, (150, None)), (missing_volume, (None, 50)),
                              (no_collection, (None, None)), (complete, (50, 130))):
            with self.subTest(single_day=day):
                day_report = load_check(day, day)
                self.assertEqual((day_report['m3_pct'], day_report['kg_pct']), expected)

        report = load_check(no_collection, missing_volume)
        with self.subTest(period='전체'):
            self.assertEqual((report['m3_pct'], report['kg_pct']), (117, 90))

        # 각 하차에서 적은 값은 보존한다. 0을 실측한 회차도 측정 횟수에 든다.
        days = {row['date']: row for row in report['days']}
        for day, counts, amounts in ((missing_kg, (2, 1), (3, 50)), (complete, (2, 2), (0.5, 65)),
                                     (missing_volume, (1, 2), (2, 25))):
            with self.subTest(day=day):
                row = days[day]
                self.assertEqual(row['unloads'], 2)
                self.assertEqual((row.get('m3_measurements'), row.get('kg_measurements')), counts)
                self.assertEqual((row['rec_m3'], row['rec_kg']), amounts)
        self.assertEqual((report['rec_m3'], report['rec_kg']), (14.5, 1127))

        # 95.7L 추정과 125L 실측은 131%다. 0.4L처럼 작은 양도 실측 비교에 포함한다.
        for m3, expected_pct in ((0.0957, 131), (0.0004, 31250)):
            with self.subTest(unit_m3=m3):
                self.calibrate(m3=m3)
                comparison = load_check(fine_volume, fine_volume)
                day, = comparison['days']
                self.assertEqual((day['m3_measurements'], day['unloads'], day['rec_m3']), (1, 1, 0.125))
                self.assertEqual((comparison['m3_pct'], day['est_m3'], comparison['est_m3']), (expected_pct, m3, m3))


if __name__ == '__main__':
    unittest.main()
