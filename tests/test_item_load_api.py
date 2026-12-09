"""실제 PC HTTP 경로에서 품목 적재량 조회와 독립적인 보정·복원을 확인한다."""
import http.client
import json
import unittest

from test_pc_session_revocation import SessionHTTPTestCase
from dgpc import service as S


class ItemLoadAPI(SessionHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.item = next(r for r in S.FEE_ROWS.values() if r['name'] == '장롱' and r['unit_label'] == '쪽')

    def catalog(self, all_items=True):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET', '/api/volumes' + ('?all=1' if all_items else ''),
                         headers={'X-DG-CSRF': '1', 'Cookie': self.admin_cookie})
            res = conn.getresponse()
            self.assertEqual(res.status, 200)
            return json.loads(res.read())
        finally:
            conn.close()

    def save(self, expected_status=200, **fields):
        status, result, _ = self.post('volumes', {'fee_rate_id': self.item['id'], **fields}, self.admin_cookie)
        self.assertEqual(status, expected_status, result)
        return result

    def test_full_catalog_and_existing_volume_only_setting(self):
        self.assertEqual(self.catalog(False), [])
        S.save_volume_override(self.con, self.item['id'], 1.125)
        rows = self.catalog()
        self.assertEqual({row['fee_rate_id'] for row in rows}, set(S.FEE_ROWS))
        row = next(r for r in rows if r['fee_rate_id'] == self.item['id'])
        self.assertEqual((row['spec'], row['unit_label'], row['category']),
                         (self.item['spec'], '쪽', self.item['category']))
        self.assertEqual(row['override'], 1.125)
        self.assertIsNone(row['override_kg'])
        self.assertFalse(row['frequent'])
        self.assertGreater(row['kg'], 0)
        self.assertEqual([r['fee_rate_id'] for r in self.catalog(False)], [self.item['id']])

    def test_independent_patch_reset_and_role(self):
        rate = self.item['id']
        self.assertEqual(self.post('volumes', {'fee_rate_id': rate, 'kg': 70}, self.worker_cookie)[0], 403)
        a = self.save(kg=17.125, expected={'kg': None})
        self.assertEqual((a.get('override'), a.get('override_kg')), (None, 17.125))
        self.assertEqual(self.catalog(False)[0]['override_kg'], 17.125)
        self.save(m3=0.85, expected={'m3': None})
        b = self.save(kg=None, expected={'kg': 17.125})
        self.assertEqual((b['override'], b['override_kg']), (0.85, None))
        self.save(kg=8)
        self.save(m3=None)
        self.assertEqual(self.catalog(False)[0]['override_kg'], 8)
        self.save(kg=None)
        self.assertEqual(self.catalog(False), [])

    def test_stale_atomic_updates_and_retry(self):
        self.save(m3=1, kg=2)
        self.save(kg=3, expected={'kg': 2})
        retried = self.save(kg=3, expected={'kg': 2})
        self.assertEqual(retried.get('override_kg'), 3)
        conflict = self.save(409, m3=4, kg=5, expected={'m3': 1, 'kg': 2})
        self.assertEqual((conflict['override'], conflict['override_kg']), (1, 3))
        self.assertEqual((self.catalog(False)[0]['override'], self.catalog(False)[0]['override_kg']), (1, 3))
        self.save(m3=4, expected={'m3': 1})
        self.save(kg=5, expected={'kg': 3})
        self.assertEqual((self.catalog(False)[0]['override'], self.catalog(False)[0]['override_kg']), (4, 5))

    def test_invalid_changes_leave_both_values_intact(self):
        self.save(m3=1, kg=6)
        self.assertEqual(self.post('volumes', ['kg'], self.admin_cookie)[0], 400)
        for changes in ({}, {'m3': 0}, {'m3': '입력 오류'}, {'kg': -1}, {'m3': 2, 'kg': True},
                        {'m3': 2, 'kg': 'NaN'}, {'kg': 'inf'}, {'m3': 21}, {'kg': 30001},
                        {'kg': 0.0001}, {'kg': 8, 'expected': []}, {'fee_rate_id': ['unknown'], 'kg': 2}):
            with self.subTest(changes=changes):
                self.save(400, **changes)
        row = self.catalog(False)[0]
        self.assertEqual((row['override'], row['override_kg']), (1, 6))


if __name__ == '__main__':
    unittest.main()
