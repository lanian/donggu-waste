"""현장 업무 QR에 확정한 방문 순서와 목적지만 선택해 싣는다."""
import json
import unittest

import test_guest_list as lists
import test_label_usage_api as fixture
from dgpc import assign, core, guest_list, service


class GuestRouteTests(unittest.TestCase):
    def test_capture_end_type_and_old_routes_with_unknown_endpoint(self):
        garage = {'label':'시험 차고지', 'lat':35.15, 'lon':126.91}
        transfer = {'label':'시험 집결지', 'lat':35.14, 'lon':126.93}
        stops = [{'request_id':'fixture'}]
        daylist = {'stops':[{'seq':1}]}
        requests = [{'id':'fixture', 'lat':35.12, 'lon':126.91}]
        for explicit, kind in [(transfer, 'end'), (garage, 'end'), (None, 'depot')]:
            result = {'end_site':explicit,'routes':[{'crew_id':'team','stops':stops,'depot':garage}]}
            capture = assign.route_histories(result, requests, {}, None, 'Disabled')['team']
            self.assertEqual(capture['end_kind'], kind)
            batch = {'route_json': json.dumps([{**stops[0], 'route_history':capture}])}
            self.assertEqual(guest_list._route(daylist, [{'seq':1}], batch)[-1]['kind'], kind)
        for old_end, old_start, kind in [(transfer, garage,'end'), (garage, garage,'depot'), (transfer,None,'end')]:
            batch = {'route_json':json.dumps([{'route_history':{'depot':old_start,'end':old_end}}])}
            self.assertEqual(guest_list._route(daylist, [{'seq':1}], batch)[-1]['kind'], kind)

    def test_confirmed_sites_only_and_remaining_collection_order(self):
        site = {'label': '가상 반입장', 'lat': 35.12, 'lon': 126.91, 'secret': '숨긴값'}
        depot = {'label': '복귀 차고지', 'lat': 35.13, 'lon': 126.94}
        history = {'unload_site': site, 'end': depot, 'path': {'geometry': '숨긴값'}}
        planned = [{'request_id': str(i), 'unload_after': {'label': site['label']}} for i in range(3)]
        planned[0]['route_history'] = history
        planned[-1]['unload_after']['final'] = True
        daylist = {'stops': [
            {'seq': i + 1, 'lat': lat, 'lon': 126.9, 'unload_after': planned[i]['unload_after'], 'memo': '숨긴값'}
            for i, lat in enumerate([35.1, None, 35.2])]}
        nodes = guest_list._route(daylist, [{'seq': 1}, {'seq': 2}, {'seq': 3}], {'route_json': json.dumps(planned)})
        self.assertEqual([n['kind'] for n in nodes], ['stop','mid','stop','mid','stop','final','depot'])
        self.assertEqual(nodes[0], {'kind': 'stop', 'seq': 1, 'point': [35.1, 126.9]})
        self.assertNotIn('point', nodes[2])
        self.assertEqual(nodes[3], {'kind': 'mid', 'label': '가상 반입장', 'point': [35.12,126.91]})
        self.assertEqual(nodes[-1], {'kind': 'depot', 'label': '복귀 차고지', 'point': [35.13,126.94]})
        self.assertNotIn('숨긴값', json.dumps(nodes, ensure_ascii=False))

    def test_detached_final_and_old_manual_without_confirmed_facility_point(self):
        final = {'label':'구형 반입장', 'final':True}
        daylist = {'stops': [], 'final_unload': {**final, 'lat':35.2, 'lon':126.8}}
        history = {'final_unload':final, 'end':{'label':'제2 차고지'}}
        nodes = guest_list._route(daylist, [], {'route_json':json.dumps({'route_history':history})})
        self.assertEqual(nodes, [{'kind':'final','label':'구형 반입장'}, {'kind':'depot','label':'제2 차고지'}])
        self.assertEqual(guest_list._route({'stops':[]}, [], {'route_json':'[]'}), [])

    def test_no_visits_returned_by_cleared_batch_means_no_phantom_return(self):
        b = {'route_json':json.dumps([{'route_history':{'end':{'label':'옛 차고지'}}}])}
        self.assertEqual(guest_list._route({'stops':[]}, [], b), [])


class GuestRouteHttpTests(fixture.UsageHTTPCase):
    def test_selected_screen_and_paper_contract_and_legacy_option(self):
        team = service.save_crew(self.con, {"name": "가상 수거팀"})
        requests = [self.request()[0] for _ in range(2)]
        with core.tx(self.con):
            self.con.execute("UPDATE request SET lat=35.15,lon=126.91 WHERE id=?", (requests[0]['id'],))
        facility = {'label':'시험 반입장','lat':35.11,'lon':126.95}
        garage = {'label':'시험 차고지','lat':35.12,'lon':126.93}
        plan = [{"request_id": s['id'], "unload_after": {"label":facility['label'], "final":i == 1}}
                for i, s in enumerate(requests)]
        batch, = assign.confirm_plan(self.con, core.today_kst(), {team:plan}, histories={team:{'end':garage,'unload_site':facility}})
        body = {'batch_id':batch['batch_id'], 'include_nearby':True}
        for options, expected in [
            ({'include_route':True}, 'dg.guest-work/3'),
            ({'include_route':True,'print_stamp':assign.print_sheet_stamp(self.con, batch['batch_id'])}, 'dg.guest-work/3'),
            ({'include_route':False}, 'dg.guest-work/2'),
            ({'include_nearby':False}, 'dg.guest-work/1'),
        ]:
            status, reply, _ = self.post('guest-work-lists', {**body, **options}, self.worker_cookie)
            self.assertEqual(status, 200, reply)
            doc = lists.GuestListTests.open(self, reply)
            self.assertEqual(doc['schema'], expected)
            if expected.endswith('/3'):
                self.assertEqual([x['kind'] for x in doc['route']], ['stop','mid','stop','final','depot'])
                self.assertNotIn('point', doc['route'][2])
            else:
                self.assertNotIn('route', doc)


if __name__ == "__main__":
    unittest.main()
