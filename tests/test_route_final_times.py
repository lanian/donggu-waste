"""도로 시간 행렬로 찾은 방문 순서를 실제 경유 경로의 구간 시간으로 다시 검사한다."""
import unittest
from urllib.parse import urlsplit

from test_osrm_runtime import loopback
import test_pc_session_revocation as fixtures
from dgpc import assign, core, routing, service


DEPOT = {'label': '가상 차고지', 'lat': 35.1462, 'lon': 126.9233}
PICKUP = {'lat': 35.1387, 'lon': 126.91}
SITE = {'label': '가상 반입지', 'lat': 35.1489, 'lon': 126.9175}


def provider(seconds, table_seconds=60):
    def reply(target):
        parts = urlsplit(target)
        coords = [[float(x) for x in pair.split(',')] for pair in parts.path.split('/')[-1].split(';')]
        if parts.path.startswith('/table/'):
            return 200, {}, {'code': 'Ok', 'durations': [[0 if a == b else table_seconds for b in coords] for a in coords]}
        return 200, {}, {'code': 'Ok', 'routes': [{
            'geometry': {'type': 'LineString', 'coordinates': coords}, 'distance': 5605.8,
            'legs': [{'duration': n} for n in seconds],
        }]}
    return reply


class FinalRoadTimesTest(unittest.TestCase):
    def calculate(self, seconds, *, count=1, unload=False, shift_end='17:00', appointment=None, **options):
        jobs = [{'id': str(i), **PICKUP, 'lat': PICKUP['lat'] + i * .001, 'appt_end': appointment,
                 'items': [{'name': '가상 의자', 'fee_rate_id': 'SAMPLE', 'qty': 1}]} for i in range(count)]
        crew = {'id': 'c', 'name': '가상팀', 'capacity_m3': 2, 'shift_start': '09:00', 'shift_end': shift_end}
        with loopback(provider(seconds)) as (url, calls):
            result = routing.plan(jobs, [crew], DEPOT, osrm_url=url, travel_method='OSRM', time_limit_s=1,
                                  volume_overrides={'SAMPLE': 1.5}, service_base=3, service_per_item=0,
                                  unload_site=SITE if unload else None, unload_min=5, final_unload_return=True,
                                  fixed_plan={'c': [r['id'] for r in jobs]}, **options)
            self.assertTrue(result['routes'], result)
            history = assign.route_histories(result, jobs, {}, url, 'CONFIGURED')
            self.assertEqual(len(calls), 2)
            self.assertTrue(all('exclude=toll' in c for c in calls))
        route, = result['routes']
        if result.get('route_blockers'):
            with self.assertRaises(core.StaleError):
                assign.matching_histories({'c': route['stops']}, history)
        else:
            checked = assign.matching_histories({'c': route['stops']}, history)
            self.assertEqual(checked['c']['end_at'], route['end'])
        return route, [issue['message'] for issue in result.get('route_blockers', [])]

    def test_finished_route_corrects_mid_and_final_unloads_and_return(self):
        # 09:00 출발 → 03 수거(+3) → 10 하차(+5) → 17 수거(+3) → 24 하차(+5) → 35 복귀.
        route, errors = self.calculate([121, 240, 120, 239, 360], count=2, unload=True)
        self.assertFalse(errors)
        self.assertEqual([(s['eta'], s['unload_after']['eta']) for s in route['stops']],
                         [('09:03', '09:10'), ('09:17', '09:24')])
        self.assertEqual((route['drive_min'], route['duration_min'], route['end']), (19, 35, '09:35'))

    def test_longer_inbound_breaks_appointment_even_before_return(self):
        _, errors = self.calculate([180, 60], appointment='09:05')
        self.assertTrue(any('약속' in msg for msg in errors), errors)

    def test_unload_must_finish_before_closing(self):
        _, errors = self.calculate([60, 240, 60], unload=True, unload_hours={'start': '09:00', 'end': '09:12'})
        self.assertTrue(any('반입' in msg for msg in errors), errors)

    def test_no_visits_loaded_vehicle_still_checks_return_to_garage(self):
        live = {'c': {'volume_m3': 1, 'weight_kg': 0, 'point': PICKUP}}
        route, errors = self.calculate([180, 240], count=0, unload=True, shift_end='09:10', live_state=live)
        self.assertTrue(any('근무' in msg for msg in errors), errors)
        self.assertEqual((route['final_unload']['eta'], route['end']), ('09:03', '09:12'))

    def test_break_and_opening_are_not_lost_when_travel_changes(self):
        # 행렬에서는 반입 시작을 기다리느라 늦게 출발해도 된다. 실제 구간 시간이 늘면
        # 09:00에 출발해 쉬는 시간을 지키고 09:18까지 작업을 마칠 수 있다.
        route, errors = self.calculate([240, 60, 60], unload=True,
                                       appointment='09:18',
                                       lunch={'start': '09:05', 'end': '09:15', 'minutes': 10},
                                       unload_hours={'start': '09:25', 'end': '11:00'})
        self.assertFalse(errors)
        self.assertEqual(route['stops'][0]['eta'], '09:15')
        self.assertEqual(route['stops'][0]['unload_after']['eta'], '09:25')
        self.assertEqual((route['drive_min'], route['end']), (6, '09:31'))

    def test_invalid_leg_measurements_do_not_partially_change_the_schedule(self):
        for legs in ([240], [240, None], [240, -1], [True, 240]):
            with self.subTest(legs=legs):
                route, errors = self.calculate(legs)
                self.assertEqual((route['stops'][0]['eta'], route['end']), ('09:01', '09:05'))
                self.assertTrue(errors, '잘못된 구간 시간이 포함된 경로를 검증 완료로 확정할 수 없음')


class FinalRoadHTTPTest(fixtures.SessionHTTPTestCase):
    post_timeout = 40

    def test_global_and_scoped_confirmation_refuse_timeline_beyond_shift(self):
        day = core.today_kst()
        rid = service.create_request(self.con, {**self.request_body(), **PICKUP, 'dong': ''})['id']
        items = service.get_request(self.con, rid)['items']
        work = routing.work_min(items)
        end = routing.hhmm(9 * 60 + 10 + work)
        team = service.save_crew(self.con, {'name': '가상 시간팀', 'shift_start': '09:00', 'shift_end': end})
        with loopback(provider([408.7, 285.7], table_seconds=300)) as (url, _):
            service.save_settings(self.con, {'depot': DEPOT, 'osrm_url': url, 'external': {'travel_method': 'OSRM'}})
            for prefix, key in [('', 'depot_basis'), ('dong-work/', 'basis')]:
                with self.subTest(endpoint=prefix):
                    body = {'date': day, 'crew_ids': [team], 'time_limit': 1, 'dong': 'all'}
                    status, result, _ = self.post(prefix + 'route', body, self.admin_cookie)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result['matrix_info']['fallback_pairs'], 0)
                    route, = result['routes']
                    self.assertTrue(result.get('route_blockers'), route)
                    self.assertEqual((route['stops'][0]['eta'], route['end']), ('09:07', routing.hhmm(9 * 60 + 12 + work)))
                    body.update(plan={team: route['stops']}, **{key: result[key]})
                    status, refusal, _ = self.post(prefix + 'assign', body, self.admin_cookie)
                    self.assertEqual(status, 409, refusal)
                    self.assertEqual(refusal.get('code'), 'ROUTE_TIME_BLOCKED')
                    self.assertEqual(self.con.execute('SELECT COUNT(*) FROM assignment_batch').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
