"""합성 장부에서 일부 수거 환불, 재수거와 지급 정정의 일관성을 검증한다."""
from pathlib import Path
import unittest
from unittest.mock import patch

import test_pc_collection as fixtures
from dgpc import area, close_receipt_store, core as C, derive, finance, peer_records, reports, service as S, store


class RefundFixture(unittest.TestCase):
    day = '2026-06-10'

    def setUp(self):
        self.pc = fixtures.PCCollectionTests()
        self.pc.setUp()
        self.addCleanup(self.pc.tearDown)
        self.con = self.pc.con
        self.pc.dongs['가상환불동'] = area.save_dong(self.con, {'name':'가상환불동'})
        self.pc.stock(dong='가상환불동')
        self.chair = next(r['id'] for r in S.FEE_ROWS.values()
                          if r['name'] == '의자' and r['spec'] == '고정식 의자')
        self.price = S.FEE_ROWS[self.chair]['price']

    def start(self, qty=2, paid=None, **extra):
        rid = S.create_request(self.con, {
            'name': '가상접수', 'phone': '01000009987', 'address': '가상주소', 'dong': '가상환불동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.chair, 'qty': qty}], **extra,
        })['id']
        self.rid = rid
        S.add_payment(self.con, rid, {'amount': paid if paid is not None else self.price * qty,
                                      'method': '현장 카드', 'paid_on': self.day})
        self.collect()
        self.due = finance.partial_candidates(self.con)[0]['due']

    def cancel_as_admin(self):
        """이미 수거한 접수(여기서는 일부 수거)의 취소는 운영 관리자만 한다(0.14.80)."""
        if not C.one(self.con, "SELECT 1 AS x FROM app_user WHERE username='virtual.refund.admin'"):
            S.create_user(self.con, 'virtual.refund.admin', '가상 관리자', 'ADMIN', 'Virtual-Admin-2026!')
        actor = C.ACTOR.set('virtual.refund.admin')
        try:
            return S.cancel_request(self.con, self.rid, '', 'RESIDENT')
        finally:
            C.ACTOR.reset(actor)

    def collect(self):
        body = self.pc.body({'id': self.rid}, 1, self.day)
        self.pc.P.save(self.con, self.rid, body)

    def request(self):
        self.case = finance.request_refund(self.con, {'request_id': self.rid, 'cause': 'PARTIAL',
                                                     'amount': self.due, 'note': '재방문 없음'})

    def approve(self, approve=True):
        actor = C.ACTOR.set('가상검토자')
        try:
            finance.approve_refund(self.con, self.case, approve, '수거 결과 확인')
        finally:
            C.ACTOR.reset(actor)

    def pay(self):
        return finance.pay_refund(self.con, self.case, {'method': '현금', 'paid_on': self.day})

    def settle(self):
        self.request()
        self.approve()
        self.pay()
        return C.one(self.con, 'SELECT payment_id FROM refund_case WHERE id=?', (self.case,))['payment_id']

    def assert_balance(self, levied, paid, status):
        r = S.get_request(self.con, self.rid)
        p = r['payment']
        self.assertEqual((p['levied'], p['paid'], p['status']), (levied, paid, status))
        self.assertEqual((r['levied'], r['paid_total'], r['pay_status']), (levied, paid, status))
        totals = reports.stats(self.con, self.day, self.day)['totals']
        self.assertEqual((totals['levied'], totals['paid']), (levied, paid))

    def edits(self, day):
        return [(e['entity'], e['action'], e['reason']) for e in S.day_summary(self.con, day)['post_close_edits']]
        exported = list(reports._export_rows(self.con, [r]))[0][1]
        self.assertEqual((exported[16], exported[17], exported[19]), (levied, paid, status))
        snapshot = peer_records._snapshot(self.con, self.rid, '가상환불동')
        self.assertEqual((snapshot['levied'], snapshot['paid_total'], snapshot['pay_status']), (levied, paid, status))


class RefundIntegrityTests(RefundFixture):

    def test_stale_partial_request_uses_latest_collected_amount(self):
        self.start(3)
        self.collect()
        with self.assertRaisesRegex(C.UserError, '차액'):
            self.request()
        self.assertEqual(finance.partial_candidates(self.con)[0]['due'], self.price)

    def test_request_detail_only_offers_the_current_partial_balance(self):
        self.start(3)

        def current_due():
            return S.get_request(self.con, self.rid)['payment'].get('partial_due')

        self.assertEqual(current_due(), 2 * self.price)
        pid = self.settle()
        self.assertEqual(current_due(), 0)
        self.collect()
        self.assertEqual(current_due(), 0)
        S.void_payment(self.con, pid, '환불 정정')
        self.assertEqual(current_due(), self.price)

    def test_done_before_approval_blocks_approval_but_allows_rejection(self):
        self.start()
        self.request()
        self.collect()
        with self.assertRaisesRegex(C.UserError, '차액'):
            self.approve()
        self.approve(False)
        self.assertEqual(finance.list_refunds(self.con)['counts']['REJECTED'], 1)

    def test_changed_partial_before_payment_preserves_case_without_paying(self):
        self.start(3)
        self.request()
        self.approve()
        self.collect()
        with self.assertRaisesRegex(C.UserError, '차액'):
            self.pay()
        row = finance.list_refunds(self.con, 'APPROVED')['rows'][0]
        self.assertIn('차액', row['review_required'])
        self.assertEqual(finance.revenue(self.con, self.day, self.day)['totals']['refund_n'], 0)
        finance.cancel_refund(self.con, self.case, '추가 수거')
        self.assertEqual(finance.partial_candidates(self.con)[0]['due'], self.price)

    def test_all_collected_before_payment_cannot_pay_old_refund(self):
        self.start()
        self.request()
        self.approve()
        self.collect()
        with self.assertRaisesRegex(C.UserError, '차액'):
            self.pay()
        self.assert_balance(2 * self.price, 2 * self.price, 'PAID')

    def test_additional_collection_restores_current_charge_and_shortfall(self):
        self.start(3)
        self.settle()
        self.assert_balance(self.price, self.price, 'PAID')
        self.assertEqual(derive.settled_partial_ids(self.con, [self.rid]), {self.rid})
        self.collect()
        self.assert_balance(2 * self.price, self.price, 'UNDERPAID')
        self.assertNotIn(self.rid, derive.settled_partial_ids(self.con, [self.rid]))
        self.collect()
        self.assert_balance(3 * self.price, self.price, 'UNDERPAID')
        S.add_payment(self.con, self.rid, {'amount': 2 * self.price, 'method': '현장 현금', 'paid_on': self.day})
        self.assert_balance(3 * self.price, 3 * self.price, 'PAID')

    def test_reopened_partial_remains_open_after_additional_payment(self):
        with patch.object(C, 'now', return_value='2026-06-10T02:00:00Z'):
            self.start(3)
            self.settle()
            self.assertEqual(derive.settled_partial_ids(self.con, [self.rid]), {self.rid})
            before = S.day_summary(self.con, self.day)
            self.assertFalse(before['carry'] or before['revisit'] or before['payments'])
            self.collect()
            after = S.day_summary(self.con, self.day)
            self.assertEqual([item['id'] for item in after['carry']], [self.rid])
            self.assertEqual([item['id'] for item in after['revisit']], [self.rid])
            self.assertEqual(after['payments'][0]['status'], 'UNDERPAID')
            S.add_payment(self.con, self.rid, {'amount': self.price, 'method': '현장 현금', 'paid_on': self.day})
        self.assert_balance(2 * self.price, 2 * self.price, 'PAID')
        self.assertFalse(derive.settled_partial_ids(self.con, [self.rid]))

    def test_settled_charge_uses_collected_value_after_reduction_and_partial_prepayment(self):
        self.start(3, paid=self.price, reduction_code='NEAR_POOR',
                   reduction_proof=finance.PROOF_METHODS[0], reduction_checker='가상확인')
        self.assertEqual(self.due, self.price // 2)
        self.settle()
        self.assert_balance(self.price // 2, self.price // 2, 'PAID')
        self.collect()
        self.assert_balance(self.price, self.price // 2, 'UNDERPAID')

    def test_void_and_reissue_has_one_live_payment_in_every_view(self):
        self.start()
        pid = self.settle()
        S.void_payment(self.con, pid, '이체 미실행')
        self.assert_balance(2 * self.price, 2 * self.price, 'PAID')
        self.assertFalse(derive.settled_partial_ids(self.con, [self.rid]))
        history = S.get_request(self.con, self.rid)['refunds'][0]
        self.assertEqual((history['status'], history['payment_id'], history['void_reason']), ('VOID', pid, '이체 미실행'))
        self.assertEqual(finance.partial_candidates(self.con)[0]['due'], self.price)
        self.settle()
        self.assert_balance(self.price, self.price, 'PAID')
        page = finance.list_refunds(self.con, 'PAID')
        self.assertEqual((len(page['rows']), page['counts']['PAID'], page['counts']['VOID']), (1, 1, 1))
        revenue = finance.revenue(self.con, self.day, self.day)['totals']
        self.assertEqual((revenue['refund_n'], revenue['refund']), (1, self.price))

    def test_old_ledger_with_void_payment_excludes_it_from_live_refunds(self):
        self.start()
        pid = self.settle()
        # 구버전의 정정은 payment만 바꾸고 refund_case를 PAID로 남겼다.
        with C.tx(self.con):
            self.con.execute("UPDATE payment SET voided_at=?, void_reason='구버전 정정' WHERE id=?", (C.now(), pid))
        page = finance.list_refunds(self.con, 'PAID')
        self.assertEqual((len(page['rows']), page['counts']['PAID'], page['counts']['VOID']), (0, 0, 1))
        self.assertEqual(S.get_request(self.con, self.rid)['refunds'][0]['status'], 'VOID')
        remote = peer_records._snapshot(self.con, self.rid, '가상환불동')
        self.assertEqual(remote['refunds'], [{'status': 'VOID', 'count': 1, 'amount': self.price}])
        self.assert_balance(2 * self.price, 2 * self.price, 'PAID')
        self.assertFalse(derive.settled_partial_ids(self.con, [self.rid]))

    def test_corrected_nonpartial_payment_keeps_cancellation_history_and_one_new_draft(self):
        self.start()
        self.cancel_as_admin()
        case = finance.list_refunds(self.con, 'DRAFT')['rows'][0]
        self.case = finance.request_refund(self.con, {'case_id': case['id']})
        self.approve()
        self.pay()
        pid = finance.list_refunds(self.con, 'PAID')['rows'][0]['payment_id']
        S.void_payment(self.con, pid, '지급 오류')
        page = finance.list_refunds(self.con)
        self.assertEqual((page['counts']['PAID'], page['counts']['VOID'], page['counts']['DRAFT']), (0, 1, 1))
        self.assertEqual(S.payment_status(self.con, self.rid)['status'], 'REFUND_NEEDED')


class ClosedRevenueDayTests(RefundFixture):
    """세입은 납부일·지급일로 모은다. 예정일이 열려 있어도 마감한 날로 적으면 그날 세입이 바뀐다."""
    late = '2026-06-11'

    def test_payment_dated_on_a_closed_day_needs_a_reason_and_marks_each_closed_day(self):
        self.rid = S.create_request(self.con, {
            'name': '가상접수', 'phone': '01000009987', 'address': '가상주소', 'dong': '가상환불동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.chair, 'qty': 1}]})['id']
        self.collect()
        S.close_day(self.con, self.late)
        entry = {'amount': self.price, 'method': '무통장 입금', 'paid_on': self.late}
        with self.assertRaisesRegex(C.UserError, '납부일 2026-06-11.*마감 후 수정 사유'):
            S.add_payment(self.con, self.rid, entry)
        first = S.add_payment(self.con, self.rid, {**entry, 'reason': '가상 늦은 입금 확인'})['records'][-1]['id']
        self.assertEqual((self.edits(self.day), self.edits(self.late)), ([], [('payment', 'PAY', '가상 늦은 입금 확인')]))
        S.void_payment(self.con, first, '가상 중복 기록')
        self.assertEqual(self.edits(self.late)[1:], [('payment', 'VOID', '가상 중복 기록')])
        # 예정일과 납부일이 서로 다른 마감한 날이면 양쪽에 남는다.
        S.close_day(self.con, self.day)
        again = S.add_payment(self.con, self.rid, {**entry, 'reason': '가상 다시 기록'})['records'][-1]['id']
        S.void_payment(self.con, again, '가상 정정')
        self.assertEqual(self.edits(self.day), [('payment', 'PAY', '가상 다시 기록'), ('payment', 'VOID', '가상 정정')])
        self.assertEqual(self.edits(self.late)[2:], [('payment', 'REVENUE_DATE', '가상 다시 기록'), ('payment', 'REVENUE_DATE', '가상 정정')])

    def test_refund_paid_on_a_closed_day_is_marked_on_that_day(self):
        self.start()
        S.close_day(self.con, self.late)
        self.request()
        self.approve()
        finance.pay_refund(self.con, self.case, {'method': '현금', 'paid_on': self.late})
        self.assertEqual((self.edits(self.day), self.edits(self.late)), ([], [('refund', 'REFUND_PAY', f'{self.due:,}원')]))


class OverpaidRefundTests(RefundFixture):
    """과납 환불은 신청·결재 뒤에 부과 금액이 바뀔 수 있다. 결재와 지급은 그때의 과납 금액을 다시 본다."""

    def overpay(self, qty=1, extra=1):
        """qty개 접수에 extra개 값만큼 더 낸 가상 접수와 자동으로 생긴 환불 건(신청 전)."""
        self.rid = S.create_request(self.con, {
            'name': '가상접수', 'phone': '01000009987', 'address': '가상주소', 'dong': '가상환불동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.chair, 'qty': qty}]})['id']
        S.add_payment(self.con, self.rid, {'amount': self.price * (qty + extra), 'method': '현장 카드', 'paid_on': self.day})
        case = finance.list_refunds(self.con, 'DRAFT')['rows'][0]
        self.assertEqual((case['cause'], case['amount']), ('OVERPAID', self.price * extra))
        return case['id']

    def set_qty(self, qty):
        cur = S.get_request(self.con, self.rid)
        S.update_request(self.con, self.rid, {
            'name': '가상접수', 'phone': '01000009987', 'address': '가상주소', 'dong': '가상환불동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.chair, 'qty': qty}], 'req_ver': cur['req_ver']}, '수량 정정')

    def assert_paid(self, levied, paid, status):
        r = S.get_request(self.con, self.rid)
        self.assertEqual((r['payment']['levied'], r['payment']['paid'], r['payment']['status']), (levied, paid, status))
        self.assertEqual((r['levied'], r['paid_total'], r['pay_status']), (levied, paid, status))

    def refunds_paid(self):
        return finance.revenue(self.con, self.day, self.day)['totals']['refund_n']

    def test_unchanged_overpayment_is_refunded(self):
        self.case = finance.request_refund(self.con, {'case_id': self.overpay()})
        self.approve()
        self.assertFalse(finance.list_refunds(self.con, 'APPROVED')['rows'][0].get('review_required'))
        self.pay()
        self.assert_paid(self.price, self.price, 'PAID')

    def test_charge_raised_after_approval_blocks_payment(self):
        self.case = finance.request_refund(self.con, {'case_id': self.overpay()})
        self.approve()
        self.set_qty(2)
        self.assert_paid(2 * self.price, 2 * self.price, 'PAID')
        with self.assertRaisesRegex(C.UserError, '과납'):
            self.pay()
        self.assertEqual(self.refunds_paid(), 0)
        self.assert_paid(2 * self.price, 2 * self.price, 'PAID')
        row = finance.list_refunds(self.con, 'APPROVED')['rows'][0]
        self.assertIn('과납', row['review_required'])
        finance.cancel_refund(self.con, self.case, '부과 금액 정정')
        self.assertEqual(finance.list_refunds(self.con, 'OPEN')['rows'], [])

    def test_charge_raised_before_approval_blocks_approval_but_allows_rejection(self):
        self.case = finance.request_refund(self.con, {'case_id': self.overpay()})
        self.set_qty(2)
        self.assertIn('과납', finance.list_refunds(self.con, 'REQUESTED')['rows'][0]['review_required'])
        with self.assertRaisesRegex(C.UserError, '과납'):
            self.approve()
        self.approve(False)
        self.assertEqual(finance.list_refunds(self.con)['counts']['REJECTED'], 1)

    def test_smaller_overpayment_blocks_the_old_larger_amount(self):
        self.case = finance.request_refund(self.con, {'case_id': self.overpay(qty=1, extra=2)})
        self.approve()
        self.set_qty(2)                      # 과납이 2개 값에서 1개 값으로 줄어듦
        with self.assertRaisesRegex(C.UserError, f'{self.price:,}원'):
            self.pay()
        self.assertEqual(self.refunds_paid(), 0)
        self.assert_paid(2 * self.price, 3 * self.price, 'OVERPAID_REVIEW')
        # 안내대로 취소하면 지금의 과납 금액으로 다시 신청할 건이 바로 생긴다(밤 점검을 기다리지 않음).
        finance.cancel_refund(self.con, self.case, '부과 금액 정정')
        self.assertEqual([(c['status'], c['cause'], c['amount']) for c in finance.list_refunds(self.con, 'OPEN')['rows']],
                         [('DRAFT', 'OVERPAID', self.price)])

    def test_part_of_a_larger_overpayment_can_still_be_paid(self):
        self.case = finance.request_refund(self.con, {'case_id': self.overpay(qty=2, extra=1), 'amount': self.price})
        self.approve()
        self.set_qty(1)                      # 과납이 1개 값에서 2개 값으로 늘어남: 결재한 금액은 여전히 과납 안
        self.assertFalse(finance.list_refunds(self.con, 'APPROVED')['rows'][0].get('review_required'))
        self.pay()
        self.assert_paid(self.price, 2 * self.price, 'OVERPAID_REVIEW')


class PaidLeftRefundTests(RefundFixture):
    """납부 뒤 취소·기타 환불은 신청 뒤에 수납 기록이 정정되면 돌려줄 돈이 줄 수 있다. 목록 안내·결재·지급이 같은 기준을 쓴다."""

    def paid_twice(self):
        """의자 2개 접수에 1개 값씩 두 번 납부한 가상 접수. 두 번째 납부 기록 번호를 돌려준다."""
        self.rid = S.create_request(self.con, {
            'name': '가상접수', 'phone': '01000009987', 'address': '가상주소', 'dong': '가상환불동',
            'planned_date': self.day, 'items': [{'fee_rate_id': self.chair, 'qty': 2}]})['id']
        for _ in range(2):
            S.add_payment(self.con, self.rid, {'amount': self.price, 'method': '현장 카드', 'paid_on': self.day})
        return C.one(self.con, 'SELECT id FROM payment WHERE request_id=? ORDER BY recorded_at DESC, id LIMIT 1', (self.rid,))['id']

    def cancelled(self):
        pid = self.paid_twice()
        S.cancel_request(self.con, self.rid, '', 'RESIDENT')
        case = finance.list_refunds(self.con, 'DRAFT')['rows'][0]
        self.assertEqual((case['cause'], case['amount']), ('CANCELLED', 2 * self.price))
        self.case = finance.request_refund(self.con, {'case_id': case['id']})
        return pid

    def manual(self, amount):
        pid = self.paid_twice()
        self.case = finance.request_refund(self.con, {'request_id': self.rid, 'cause': 'MANUAL', 'amount': amount, 'note': '가상 사유'})
        return pid

    def notice(self, status):
        return finance.list_refunds(self.con, status)['rows'][0].get('review_required')

    def paid(self):
        return S.payment_status(self.con, self.rid)['paid']

    def test_cancelled_refund_without_changes_is_paid(self):
        self.cancelled()
        self.assertFalse(self.notice('REQUESTED'))
        self.approve()
        self.assertFalse(self.notice('APPROVED'))
        self.pay()
        self.assertEqual((self.paid(), S.payment_status(self.con, self.rid)['status']), (0, 'NONE'))

    def test_payment_voided_after_approval_shows_notice_and_blocks_payment(self):
        pid = self.cancelled()
        self.approve()
        S.void_payment(self.con, pid, '중복 기록')
        self.assertIn(f'{self.price:,}원', self.notice('APPROVED'))
        with self.assertRaisesRegex(C.UserError, '남은 납부 확인 금액'):
            self.pay()
        self.assertEqual(self.paid(), self.price)
        finance.cancel_refund(self.con, self.case, '수납 기록 정정')
        draft = finance.list_refunds(self.con, 'OPEN')['rows']
        self.assertEqual([(c['status'], c['amount']) for c in draft], [('DRAFT', self.price)])

    def test_payment_voided_before_approval_blocks_approval_but_allows_rejection(self):
        pid = self.cancelled()
        S.void_payment(self.con, pid, '중복 기록')
        self.assertIn('남은 납부 확인 금액', self.notice('REQUESTED'))
        with self.assertRaisesRegex(C.UserError, '남은 납부 확인 금액'):
            self.approve()
        self.approve(False)
        page = finance.list_refunds(self.con, 'OPEN')
        self.assertEqual(page['counts']['REJECTED'], 1)
        self.assertEqual([(c['status'], c['amount']) for c in page['rows']], [('DRAFT', self.price)])

    def test_cancelling_a_draft_does_not_bring_it_back_at_once(self):
        # 신청 전 건을 취소한 것은 담당자의 판단이다. 바로 되살리지 않고 전처럼 전체 점검(밤·관리자 단추)에서 다시 본다.
        self.paid_twice()
        S.cancel_request(self.con, self.rid, '', 'RESIDENT')
        draft = finance.list_refunds(self.con, 'DRAFT')['rows'][0]
        finance.cancel_refund(self.con, draft['id'], '가상 사유')
        self.assertEqual(finance.list_refunds(self.con, 'OPEN')['rows'], [])
        self.assertEqual(finance.sync_refunds(self.con)['created'], 1)

    def test_cancelled_draft_comes_back_when_payment_records_change(self):
        # 취소 창의 안내("그 접수의 수납 기록이 바뀌면 그때 다시 생깁니다")가 가리키는 동작.
        pid = self.paid_twice()
        S.cancel_request(self.con, self.rid, '', 'RESIDENT')
        finance.cancel_refund(self.con, finance.list_refunds(self.con, 'DRAFT')['rows'][0]['id'], '가상 사유')
        S.void_payment(self.con, pid, '중복 기록')
        again = finance.list_refunds(self.con, 'OPEN')['rows']
        self.assertEqual([(c['status'], c['cause'], c['amount'], c['auto']) for c in again], [('DRAFT', 'CANCELLED', self.price, 1)])
        # 남은 납부 기록까지 바로잡으면 돌려줄 돈이 없으므로 자동 건이 저절로 닫힌다.
        left = C.one(self.con, 'SELECT id FROM payment WHERE request_id=? AND void_reason IS NULL', (self.rid,))['id']
        S.void_payment(self.con, left, '중복 기록')
        self.assertEqual(finance.list_refunds(self.con, 'OPEN')['rows'], [])

    def test_manual_refund_larger_than_remaining_payment_shows_notice(self):
        pid = self.manual(2 * self.price)
        S.void_payment(self.con, pid, '중복 기록')
        self.assertIn('남은 납부 확인 금액', self.notice('REQUESTED'))
        with self.assertRaisesRegex(C.UserError, '남은 납부 확인 금액'):
            self.approve()

    def test_manual_refund_within_remaining_payment_has_no_notice(self):
        pid = self.manual(self.price)
        S.void_payment(self.con, pid, '중복 기록')
        self.assertFalse(self.notice('REQUESTED'))
        self.approve()
        self.assertFalse(self.notice('APPROVED'))
        self.pay()
        self.assertEqual(self.paid(), 0)

    def test_list_reads_many_open_cases_without_a_query_per_case(self):
        for _ in range(6):
            self.manual(self.price)
        seen = []
        self.con.set_trace_callback(seen.append)
        try:
            rows = finance.list_refunds(self.con, 'REQUESTED')['rows']
        finally:
            self.con.set_trace_callback(None)
        self.assertEqual(len(rows), 6)
        self.assertLess(len(seen), 20, f'환불 건마다 따로 읽음: 질의 {len(seen)}회')


class RefundMigrationTests(RefundFixture):
    def setUp(self):
        migrations = [step for step in store.MIGRATIONS if step[0] <= 22]
        with patch.object(store, 'LATEST', 22), patch.object(store, 'MIGRATIONS', migrations):
            super().setUp()

    def test_v22_same_second_revisit_cannot_be_hidden_by_earlier_partial_refund(self):
        with patch.object(C, 'now', return_value='2026-06-10T02:00:00Z'):
            self.start(3)
            self.settle()
            first = self.rid
            self.collect()
            self.start(2)
            self.settle()
        self.con.close()
        self.pc.con = self.con = store.connect()
        self.assertEqual(derive.settled_partial_ids(self.con, [first, self.rid]), {self.rid})
        self.assertEqual([item['id'] for item in S.carry_candidates(self.con, self.day)], [first])

    def test_v22_atomic_repair_preserves_payments_and_signed_originals_after_reopen(self):
        self.start()
        pid = self.settle()
        first = self.rid
        self.con.execute("UPDATE payment SET voided_at=?, void_reason='이전 이체 정정' WHERE id=?", (C.now(), pid))
        self.con.execute("UPDATE request SET paid_total=?,pay_status='OVERPAID_REVIEW' WHERE id=?", (2 * self.price, first))
        # 구버전에서 잔량까지 수거한 뒤에도 부족분을 놓친 별도 접수.
        self.start()
        self.settle()
        self.collect()
        self.con.execute("UPDATE request SET pay_status='PAID' WHERE id=?", (self.rid,))
        self.con.execute("""INSERT INTO refund_case(id, request_id, cause, amount, status, auto, created_at)
            VALUES ('stale-estimate', ?, 'OVERPAID', ?, 'DRAFT', 1, ?)""", (self.rid, self.price, C.now()))
        close_receipt_store.freeze(self.con, self.day, 1, '가상환불동', {'가상환불동': {'paid': self.price}}, C.now())
        original = self.con.execute('SELECT document FROM close_receipt_statement').fetchone()[0]
        payments = C.rows(self.con, 'SELECT * FROM payment ORDER BY id')
        self.con.close()
        with patch.object(store, '_TEST_FAIL_STEP', 23), self.assertRaisesRegex(RuntimeError, '23'):
            store.connect()
        old = store.connect(readonly=True)
        try:
            self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0], 22)
            self.assertEqual(old.execute('SELECT status FROM refund_case WHERE payment_id=?', (pid,)).fetchone()[0], 'PAID')
            self.assertEqual(old.execute('SELECT pay_status FROM request WHERE id=?', (self.rid,)).fetchone()[0], 'PAID')
        finally:
            old.close()
        self.pc.con = self.con = store.connect()
        self.assertEqual(self.con.execute('PRAGMA user_version').fetchone()[0], store.LATEST)
        self.assertTrue(list((Path(self.pc.directory.name) / 'pre-migration').glob('pc-v22-to-v*.db')))
        self.assertEqual(self.con.execute('SELECT status FROM refund_case WHERE payment_id=?', (pid,)).fetchone()[0], 'VOID')
        self.assertEqual(self.con.execute('SELECT pay_status FROM request WHERE id=?', (first,)).fetchone()[0], 'PAID')
        self.assertEqual(self.con.execute('SELECT pay_status FROM request WHERE id=?', (self.rid,)).fetchone()[0], 'UNDERPAID')
        self.assertEqual(self.con.execute("SELECT status FROM refund_case WHERE id='stale-estimate'").fetchone()[0], 'VOID')
        audit_count = self.con.execute('SELECT COUNT(*) FROM audit_log').fetchone()[0]
        self.con.close()
        self.pc.con = self.con = store.connect()
        self.assertEqual(self.con.execute('SELECT COUNT(*) FROM audit_log').fetchone()[0], audit_count)
        self.assertEqual(C.rows(self.con, 'SELECT * FROM payment ORDER BY id'), payments)
        self.assertEqual(self.con.execute('SELECT document FROM close_receipt_statement').fetchone()[0], original)


if __name__ == '__main__':
    unittest.main()
