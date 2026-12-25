"""동별 전체 기간 조회의 날짜/상태/현재 담당 동 경계 회귀."""
import unittest
from urllib.parse import quote
import test_label_usage_api as fixture
from dgpc import area, core as C, service as S


class DateVisibilityAPI(fixture.UsageHTTPCase):
    def setUp(self):
        super().setUp()
        self.records = []
        for day, status in [('2026-01-02', 'DONE'), (C.today_kst(), 'RECEIVED'), (None, 'RECEIVED'), ('2026-01-02', 'CANCELLED')]:
            r, _ = self.request()
            self.con.execute('UPDATE request SET planned_date=?,status=? WHERE id=?', (day, status, r['id']))
            self.records.append(r)
        self.other, _ = self.request(dong='동명동')

    def test_all_period_includes_old_done_cancelled_and_undated_without_other_dong(self):
        dong = area.get_dong(self.con, '충장동')['id']
        S.create_user(self.con, 'date_dong', '가상 날짜 담당자', 'DONG', 'date-dong-test-123', dong_ids=[dong])
        cookie = self.login('date_dong', 'date-dong-test-123')
        status, result = self.get('dong-work/requests?bucket=all&date=' + C.today_kst(), cookie)
        self.assertEqual(status, 200, result)
        self.assertEqual({r['id'] for r in result['rows']}, {r['id'] for r in self.records})
        status, result = self.get('dong-work/requests?bucket=day&date=' + C.today_kst(), cookie)
        self.assertEqual((status, result['total']), (200, 1))
        other = area.get_dong(self.con, '동명동')['id']
        self.assertEqual(self.get('dong-work/requests?bucket=all&dong=' + other, cookie)[0], 403)

    def test_all_period_text_search_finds_old_receipt_with_day_metric_unchanged(self):
        receipt = self.records[0]['receipt_no']
        status, result = self.get('dong-work/requests?bucket=all&q=' + receipt, self.admin_cookie)
        self.assertEqual(status, 200, result)
        self.assertEqual([r['id'] for r in result['rows']], [self.records[0]['id']])
        status, overview = self.get('dong-work?date=' + C.today_kst(), self.admin_cookie)
        self.assertEqual((status, overview['summary']['done']), (200, 0))


    def close_log(self):
        return [(r['count'], r['filter']) for r in C.rows(self.con, "SELECT count, filter FROM access_log WHERE filter LIKE '마감 점검%' ORDER BY id")]

    def test_close_access_log_counts_each_named_receipt_once_and_skips_empty_days(self):
        self.assertEqual(self.get('close?date=2026-03-03', self.admin_cookie)[0], 200)
        self.assertEqual(self.close_log(), [], '이름이 나가지 않은 조회는 남기지 않는다')
        status, unpaid = self.get('close?date=2026-01-02', self.admin_cookie)
        self.assertEqual(status, 200, unpaid)
        self.assertEqual([len(unpaid[k]) for k in ('payments', 'no_result', 'revisit', 'cancelled_collected')], [1, 0, 0, 0])
        self.assertEqual(self.close_log(), [(1, '마감 점검 2026-01-02')], '미납 목록으로 나간 이름')
        self.con.execute("UPDATE request SET status='NOT_COLLECTED' WHERE id=?", (self.records[1]['id'],))
        status, today = self.get('close?date=' + C.today_kst(), self.admin_cookie)
        self.assertEqual(status, 200, today)
        for key in ('revisit', 'no_evidence', 'carry', 'payments'):
            self.assertIn(self.records[1]['id'], [r['id'] for r in today[key]], key)
        self.assertEqual(self.close_log()[1:], [(1, '마감 점검 ' + C.today_kst())], '여러 목록에 나온 접수는 한 번만 센다')

    def test_missing_or_malformed_date_is_explained(self):
        for path in ('batches', 'close', 'unloads'):
            for query in ('', '?date=', '?date=2026-1-2', '?date=2026-02-30', '?date=오늘'):
                with self.subTest(path + query):
                    status, body = self.get(path + quote(query, safe='?='), self.admin_cookie)
                    self.assertEqual((status, body.get('error')), (400, '날짜를 골라 주세요.'))
            self.assertEqual(self.get(path + '?date=2026-01-02', self.admin_cookie)[0], 200)
        self.assertEqual(self.get('calendar', self.admin_cookie)[0], 200, '예약 달력은 날짜 없이도 연다')
        self.assertEqual(self.get('calendar?date=2026-02-30', self.admin_cookie)[0], 400)


if __name__ == '__main__':
    unittest.main()
