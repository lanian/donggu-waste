"""가상 현장 접수에 대한 휴대폰 암호 파일과 수동 정리 동작."""
import hashlib
import json
import os
import unittest
import zlib
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

from support.servers import mobile_server


PASSWORD = 'synthetic-file-password'


def intake(n):
    return dict(id=str(UUID(int=n)), kind='intake', name='가상 신청인', phone='01000000000',
                address='시험 주소', dong='시험동', items=[dict(name='가상 품목', qty=2)],
                received_at='2026-12-05T01:23:45.000Z')


def read_file(download):
    blob = Path(download.path()).read_bytes()
    assert blob[:4] == b'DGB1'
    key = hashlib.pbkdf2_hmac('sha256', PASSWORD.encode(), blob[4:20], 600000, 32)
    plain = AESGCM(key).decrypt(blob[20:32], blob[32:], blob[:4])
    return json.loads(zlib.decompress(plain, -15))


class LocalIntakeFileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = mobile_server()
        cls.url = server.__enter__()
        cls.addClassCleanup(server.__exit__, None, None, None)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=os.getenv('CHROME') or pw.chromium.executable_path)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.route('**/file-test.html', lambda route: route.fulfill(
            content_type='text/html', body='<html lang="ko"><body><main id="app"></main></body></html>'))
        self.page.goto(self.url + 'file-test.html')

    def mount(self, entries, **extra):
        group = dict(ticket='private-internal-ticket', local_intake=True, work_date='2026-12-05',
                     entries=entries, draft=None, exported=0, revision=1)
        group.update(extra)
        self.page.evaluate("""async group => {
          const {localIntakeFileActions} = await import('./screens/local-intake-file.js');
          window.disk = group; window.live = true; window.yes = false; window.updates = [];
          window.redraw = () => {
            const observed = structuredClone(disk);
            const update = async (ticket,change,phase='') => {
              if (ticket !== disk.ticket || (phase !== 'settle' && observed.revision !== disk.revision))
                throw new Error('다른 창에서 기록이 바뀌었습니다.');
              if (!phase && disk.delivery) throw new Error('파일 전달 중');
              window.updates.push(phase);
              const target = structuredClone(disk);
              if (change(target) === false) return;
              if (phase === 'settle' && window.failSettle) throw new Error('저장 용량 시험');
              target.revision++; window.disk = target; observed.revision = target.revision;
            };
            document.querySelector('#app').replaceChildren(localIntakeFileActions({
              group:observed, update, active:() => window.live, finish:window.redraw,
              confirm:async (...args) => {window.confirmation = args; return window.yes;}
            }));
          }; redraw();
        }""", group)

    def passwords(self):
        self.page.get_by_label('파일 비밀번호', exact=True).fill(PASSWORD)
        self.page.get_by_label('파일 비밀번호 확인', exact=True).fill(PASSWORD)

    def save(self):
        self.passwords()
        with self.page.expect_download() as result:
            self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True).click()
        self.page.wait_for_function('window.disk.delivery == null')
        return result.value

    def test_file_contains_only_intake_and_retry_keeps_identifiers(self):
        one = intake(1)
        self.mount([dict(one, extra_session_secret='fixture-secret')], draft={'kind':'intake', 'id':'draft-id'},
                   crew='가상팀', return_key='test-only', acknowledged=[])
        save = self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True)
        expect(save).to_have_count(1)
        save.click()
        expect(self.page.get_by_role('alert')).to_contain_text('12자')
        self.passwords()
        self.page.get_by_label('파일 비밀번호 확인', exact=True).fill(PASSWORD + 'x')
        save.click()
        expect(self.page.get_by_role('alert')).to_contain_text('일치')
        result = self.save()
        self.assertRegex(result.suggested_filename, r'^현장접수_2026-12-05_1-1\.dgintake$')
        expected = {'format':'dg.field-intake/1', 'work_date':'2026-12-05', 'entries':[one]}
        self.assertEqual(read_file(result), expected)
        self.assertEqual(self.page.evaluate('[disk.exported, disk.entries.length, disk.acknowledged]'), [1, 1, []])
        self.assertEqual(read_file(self.save()), expected)
        self.assertEqual(self.page.evaluate('disk.exported'), 1)

    def test_manual_cleanup_retains_drafts_and_other_records(self):
        first, protected, pending = [intake(i) for i in range(1, 4)]
        draft = {'kind':'intake', 'id':protected['id'], 'values':{'name':'아직 작성 중'}}
        self.mount([first, protected, pending], draft=draft, exported=2)
        clean = self.page.get_by_role('button', name='PC 반영한 접수 정리', exact=True)
        clean.click()
        self.assertIn('1건', self.page.evaluate('confirmation[1]'))
        self.assertEqual(self.page.evaluate('disk.entries.length'), 3)
        self.page.evaluate('window.yes=true')
        clean.click()
        self.page.wait_for_function('disk.entries.length === 2')
        self.assertEqual(self.page.evaluate('[disk.entries, disk.draft, disk.exported, !!disk.closed]'),
                         [[protected, pending], draft, 1, False])
        self.assertEqual(read_file(self.save())['entries'], [pending])

    def test_batch_and_interrupted_download_can_be_retried(self):
        rows = [intake(i) for i in range(1, 502)]
        self.mount(rows)
        self.page.evaluate('window.failSettle=true')
        self.passwords()
        with self.page.expect_download() as result:
            self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True).click()
        expect(self.page.get_by_role('alert')).to_contain_text('다시')
        self.assertEqual(len(read_file(result.value)['entries']), 500)
        self.assertEqual(self.page.evaluate('[disk.exported, disk.delivery.from, disk.delivery.end]'), [0, 0, 500])
        self.page.evaluate('window.failSettle=false; redraw()')
        self.assertEqual(read_file(self.save())['entries'], rows[:500])
        self.assertEqual(read_file(self.save())['entries'], rows[500:])
        self.assertEqual(self.page.evaluate('disk.exported'), 501)

    def test_old_file_remains_selectable_after_a_second_export(self):
        first, second = intake(1), intake(2)
        self.mount([first])
        self.save()
        self.page.evaluate('row => {disk.entries.push(row); disk.revision++; redraw();}', second)
        self.assertEqual(read_file(self.save())['entries'], [second])
        self.page.get_by_role('combobox', name='파일에 담을 접수', exact=True).select_option(index=0)
        self.assertEqual(read_file(self.save())['entries'], [first])
        self.page.evaluate('window.yes=true')
        self.page.get_by_role('combobox', name='PC에서 반영한 파일', exact=True).select_option(index=0)
        self.page.get_by_role('button', name='PC 반영한 접수 정리', exact=True).click()
        self.page.wait_for_function('disk.entries.length === 1')
        self.assertEqual(self.page.evaluate('[disk.entries, disk.exported]'), [[second], 1])

    def test_leaving_screen_during_encryption_does_not_download_or_freeze(self):
        self.mount([intake(1)])
        self.passwords()
        self.page.evaluate("""() => {
          const original = crypto.subtle.encrypt.bind(crypto.subtle);
          crypto.subtle.encrypt = (...args) => new Promise(resolve => {
            window.unblock = () => original(...args).then(resolve);
          });
          window.downloaded = false;
          HTMLAnchorElement.prototype.click = () => {window.downloaded=true;};
        }""")
        self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True).click()
        self.page.wait_for_function('typeof unblock === "function"')
        self.page.evaluate("""async () => {
          window.live=false; document.querySelector('#app').replaceChildren();
          await unblock(); await new Promise(requestAnimationFrame);
        }""")
        self.assertEqual(self.page.evaluate('[downloaded, disk.exported, !!disk.delivery, disk.entries.length]'),
                         [False, 0, False, 1])

    def test_filename_requires_a_valid_work_date(self):
        self.mount([intake(1)], work_date='합성 신청인 이름')
        expect(self.page.get_by_role('alert')).to_contain_text('날짜')
        expect(self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True)).to_have_count(0)

    def test_utf8_size_splits_a_file_before_500_entries(self):
        rows = [intake(i) for i in range(1, 85)]
        for row in rows:
            row['items'] = [{'name':'가' * 60, 'qty':1} for _ in range(80)]
        self.mount(rows)
        batch = read_file(self.save())['entries']
        self.assertGreater(len(batch), 0)
        self.assertLess(len(batch), len(rows))
        self.assertEqual(batch, rows[:len(batch)])
        self.assertEqual(read_file(self.save())['entries'], rows[len(batch):])

    def test_other_window_edit_prevents_stale_file_and_status_change(self):
        self.mount([intake(1)])
        self.passwords()
        self.page.evaluate("""() => {
          window.downloaded = false;
          HTMLAnchorElement.prototype.click = () => {window.downloaded=true;};
          disk.entries[0].name = '다른 창에서 저장한 가상 이름'; disk.revision++;
        }""")
        self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True).click()
        expect(self.page.get_by_role('alert')).to_contain_text('다른 창')
        self.assertEqual(self.page.evaluate('[downloaded, disk.exported, !!disk.delivery, disk.entries[0].name]'),
                         [False, 0, False, '다른 창에서 저장한 가상 이름'])

    def test_download_error_releases_reservation_without_marking_exported(self):
        self.mount([intake(1)])
        self.passwords()
        self.page.evaluate("""() => {
          window.anchorClick = HTMLAnchorElement.prototype.click;
          HTMLAnchorElement.prototype.click = () => {throw new Error('시험용 다운로드 실패');};
        }""")
        self.page.get_by_role('button', name='현장 접수 파일 저장', exact=True).click()
        expect(self.page.get_by_role('alert')).to_contain_text('다운로드 실패')
        self.assertEqual(self.page.evaluate('[disk.exported, !!disk.delivery, disk.entries.length]'), [0, False, 1])
        self.page.evaluate('HTMLAnchorElement.prototype.click = window.anchorClick; true')
        self.assertEqual(read_file(self.save())['entries'], [intake(1)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
