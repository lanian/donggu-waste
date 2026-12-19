"""등록하지 않은 수거폰의 현장 기록 보호. 로컬 서버와 가상 자료만 사용한다."""
from contextlib import ExitStack
import base64
import os
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from test_guest_list_workflow import install_camera
from test_guest_record_history import collection_fixture, put
from support.servers import mobile_server
from test_workflow_mobile import open_mobile, route, seed
from dgpc import area, assign, core, guest_work, service, store

BACKUP_PASSWORD = "fake-guest-backup-72"


class GuestAuditMobileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.url = stack.enter_context(mobile_server())
        pw = stack.enter_context(sync_playwright())
        cls.browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or pw.chromium.executable_path)
        stack.callback(cls.browser.close)

    def setUp(self):
        ctx, self.page = open_mobile(self.browser, self.url)
        self.addCleanup(ctx.close)
        self.page.set_default_timeout(6000)
        self.dates = seed(self.page, registered=False)

    def button(self, text):
        return self.page.get_by_role("button", name=text, exact=True)

    def input(self, text):
        return self.page.get_by_label(text, exact=True)

    def journal(self):
        return self.page.evaluate("async () => (await import('./store.js')).getSecure('guestWorkJournal')")

    def dispatch_fixture(self):
        tmp = tempfile.TemporaryDirectory(prefix="dg-reissue-")
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, DG_STATE=tmp.name, DG_DB_KEY="fixture-guest-reissue-only")
        env.start()
        self.addCleanup(env.stop)
        con = store.connect(create=True)
        self.addCleanup(con.close)
        service.ensure_pc_keys(con)
        area.save_dong(con, {"name": "가상관할동"})
        team = service.save_crew(con, {"name": "가상 배차팀"})
        fee = next(r["id"] for r in service.FEE_ROWS.values() if r["status"] == "CONFIRMED")
        ids = [service.create_request(con, {"name": "가상 신청인", "phone": "01000000000",
                 "address": "같은 가상 주소", "dong": "가상관할동", "items": [{"fee_rate_id": fee, "qty": 1}]})["id"]
               for _ in range(2)]
        batch, = assign.confirm_plan(con, core.today_kst(), {team: [{"request_id": rid} for rid in ids]})
        install_camera(self.page, size=(120, 120))
        route(self.page, "#/guest-list")
        return con, ids, lambda: guest_work.issue(con, {"batch_id": batch["batch_id"]})

    def scan(self, pack):
        self.page.evaluate("""frames => {
            window.fixtureFrames = frames;
            window.jsQR = () => fixtureFrames.length ? {data: fixtureFrames.shift()} : null;
        }""", [pack["key_qr"], *pack["frames"]])
        self.button("배차 QR 읽기").click()

    def test_reissue_keeps_only_matching_visits_and_preserves_original_ticket(self):
        con, ids, issue = self.dispatch_fixture()
        original = issue()
        self.scan(original)
        self.button("1번 수거 결과 기록").click()
        self.button("모두 수거").click()
        self.page.get_by_role("checkbox", name="실물 배출표 확인 · 이번 수거 1장").check()
        self.button("수거 결과 저장").click()
        self.button("2번 수거 결과 기록").click()
        self.input("변동·미수거 사유").fill("2번의 작성 중 초안")
        self.button("배차로 돌아가기").click()
        before = self.journal()
        self.scan(original)
        expect(self.page.locator(".dispatch-counts")).to_contain_text("기록 1곳 · 미기록 1곳")
        self.scan(issue())
        expect(self.page.locator(".dispatch-counts")).to_contain_text("기록 1곳 · 미기록 1곳")
        expect(self.button("1번 수거 결과 기록")).to_have_count(0)
        expect(self.page.locator(".dispatch-visit").first).not_to_contain_text("다음 수거지")
        expect(self.page.locator(".dispatch-visit").last).to_contain_text("다음 수거지")
        self.assertEqual(self.journal(), before)
        self.button("2번 수거 결과 이어쓰기").click()
        expect(self.input("변동·미수거 사유")).to_have_value("2번의 작성 중 초안")
        self.button("수거 결과 저장").click()
        expect(self.page.locator(".dispatch-counts")).to_contain_text("기록 2곳 · 미기록 0곳")
        group, = self.journal()
        self.assertEqual(group["ticket"], before[0]["ticket"])
        self.assertEqual(len(group["entries"]), 2)
        # 주소와 차수가 같아도 접수 버전이 바뀐 한 방문만 기존 결과와 분리한다.
        with core.tx(con):
            con.execute("UPDATE request SET req_ver=req_ver+1 WHERE id=?", (ids[0],))
        self.scan(issue())
        self.button("새 배차로 열기").click()
        expect(self.button("1번 수거 결과 기록")).to_be_visible()
        expect(self.button("2번 수거 결과 수정")).to_be_visible()
        self.assertEqual(self.journal(), [group])

    def test_reissue_keeps_exported_work_frozen_and_photos_on_original_ticket(self):
        _, _, issue = self.dispatch_fixture()
        self.scan(issue())
        expect(self.button("1번 수거 결과 기록")).to_be_visible()
        listing = self.page.evaluate("import('./store.js').then(s => s.getSecure('guestList'))")
        work, _ = collection_fixture(listing["work_date"])
        for key in ("crew", "issue_no", "ticket", "return_key"):
            work[key] = listing[key]
        work["entries"][0].update(confirmed=[1], photos=[{"phase": "BEFORE", "jpeg": "YWJj"}])
        work["exported"] = 1
        put(self.page, [work], listing)
        route(self.page, "#/guest-list")
        self.scan(issue())
        first = self.page.locator(".dispatch-visit").first
        expect(first).to_contain_text("사진 1장")
        expect(first).to_contain_text("결과 파일에 담았습니다.")
        expect(self.button("1번 수거 결과 기록")).to_have_count(0)
        expect(self.button("1번 수거 결과 수정")).to_have_count(0)
        self.assertEqual(self.journal(), [work])

    def guest_backup(self):
        self.start_intake_revision()
        groups = self.journal()
        work, listing = collection_fixture(self.dates["today"])
        photo = self.page.evaluate("""() => {
            const canvas = document.createElement('canvas');
            canvas.width = canvas.height = 3;
            return canvas.toDataURL('image/jpeg').split(',')[1];
        }""")
        work["entries"][0]["photos"] = [{"phase": "BEFORE", "jpeg": photo}]
        work["exported"] = 1
        groups.append(work)
        put(self.page, groups, listing)
        route(self.page, "#/backup")
        self.page.get_by_placeholder("백업 비밀번호 (12자 이상)").fill(BACKUP_PASSWORD)
        self.page.get_by_placeholder("한 번 더", exact=True).fill(BACKUP_PASSWORD)
        with self.page.expect_download() as result:
            self.button("암호화 백업 파일 만들기").click()
        raw = result.value.path().read_bytes()
        self.assertTrue(raw.startswith(b"DGB1"))
        self.assertNotIn("가상로".encode(), raw)
        self.assertNotIn(work["ticket"].encode(), raw)
        return groups, listing, raw

    def restore(self, raw):
        route(self.page, "#/backup")
        self.page.locator("input[type=file]").set_input_files(
            {"name": "fixture.dgb", "mimeType": "application/octet-stream", "buffer": raw})
        self.page.get_by_placeholder("백업 비밀번호", exact=True).fill(BACKUP_PASSWORD)
        self.button("백업에서 복원").click()
        self.button("복원하기").click()

    def test_solo_draft_stays_on_device_when_restoring_saved_work(self):
        seed(self.page, {"mode": "SOLO", "intakeDraft": {"address": "저장 전 단독 초안"}}, registered=False)
        route(self.page, "#/backup")
        expect(self.page.get_by_text("일반 접수 초안은 이 휴대폰에만", exact=False)).to_be_visible()
        self.page.get_by_placeholder("백업 비밀번호 (12자 이상)").fill(BACKUP_PASSWORD)
        self.page.get_by_placeholder("한 번 더", exact=True).fill(BACKUP_PASSWORD)
        with self.page.expect_download() as result:
            self.button("암호화 백업 파일 만들기").click()
        raw = result.value.path().read_bytes()
        draft = self.page.evaluate("""async ([bytes, pw]) =>
          (await (await import('./backup.js')).openBackup(Uint8Array.from(bytes),pw)).state.intakeDraft || null""",
          [list(raw), BACKUP_PASSWORD])
        self.assertIsNone(draft)
        seed(self.page, {"mode": "SOLO", "intakeDraft": {"address": "새로 작성 중"}}, registered=False)
        self.restore(raw)
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertEqual(self.page.evaluate("import('./store.js').then(async s=>(await s.getSecure('state')).intakeDraft)"),
                         {"address": "새로 작성 중"})

    def test_encrypted_backup_recovers_dispatch_photos_unregistered_work_and_drafts(self):
        groups, listing, raw = self.guest_backup()
        expect(self.page.get_by_text("현장 기록 2건 · 초안 1건 · 현장 사진 1장", exact=False).first).to_be_visible()
        ctx, self.page = open_mobile(self.browser, self.url)
        self.addCleanup(ctx.close)
        seed(self.page, registered=False)
        self.restore(raw)
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertEqual(self.journal(), groups)
        self.assertEqual(self.page.evaluate("import('./store.js').then(s => s.getSecure('guestList'))"), listing)
        self.assertTrue(self.page.evaluate("""async () => {
            const s = await import('./store.js');
            return !await s.getRaw('device') && !await s.getRaw('pc');
        }"""))
        self.restore(raw)
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertEqual(self.journal(), groups)
        self.button("현장 기록 이어보기").click()
        expect(self.input("배출 주소")).to_have_value("가상로 99")

    def test_failed_restore_rolls_back_every_store_and_in_memory_state(self):
        _, _, raw = self.guest_backup()
        ctx, self.page = open_mobile(self.browser, self.url)
        self.addCleanup(ctx.close)
        seed(self.page, {"worker": "보존할 이름"}, registered=False)
        self.page.evaluate("""() => {
            const put = IDBObjectStore.prototype.put;
            IDBObjectStore.prototype.put = function (v, key) {
                if (key === 's:guestWorkJournal') throw new DOMException('fixture', 'QuotaExceededError');
                return put.apply(this, arguments);
            };
        }""")
        self.restore(raw)
        expect(self.page.get_by_text("저장 공간", exact=False)).to_be_visible()
        values = self.page.evaluate("""async () => {
          const s = await import('./store.js'), c = await import('./core.js');
          return [c.st.worker, (await s.getSecure('state')).worker, await s.getSecure('guestList'),
                  await s.getSecure('guestWorkJournal')];
        }""")
        self.assertEqual(values, ["보존할 이름", "보존할 이름", None, None])

    def test_separate_work_on_same_date_is_merged_without_changing_exported_prefix(self):
        groups, _, raw = self.guest_backup()
        current = self.journal()[0]
        current["entries"][0].update(id="00000000-0000-4000-8000-000000000009", address="휴대폰의 새 주소")
        current.update(exported=1, draft=None, intakeFileEnds=[1])
        put(self.page, [current], None)
        self.restore(raw)
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertEqual(len(self.journal()), 2)
        combined, work = self.journal()
        self.assertEqual(work, groups[1])
        self.assertEqual(combined["entries"], current["entries"] + groups[0]["entries"])
        self.assertEqual(combined["draft"], groups[0]["draft"])
        self.assertEqual((combined["exported"], combined["intakeFileEnds"]), (1, [1]))
        self.restore(raw)
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertEqual(self.journal(), [combined, work])

    def test_restore_preserves_local_conflict_and_expired_lists_stay_expired(self):
        groups, listing, raw = self.guest_backup()
        changed = self.journal()
        changed[0]["draft"]["values"]["address"] = "휴대폰에만 있는 수정"
        put(self.page, changed, listing)
        self.restore(raw)
        expect(self.page.get_by_text("서로 다른 현장 기록", exact=False)).to_be_visible()
        self.assertEqual(self.journal(), changed)
        old = self.page.evaluate("""async ([b64, password, yesterday]) => {
          const b = await import('./backup.js'), obj = await b.openBackup(b.unb64(b64), password);
          obj.guest.list.work_date = yesterday;
          obj.guest.journal[1].work_date = yesterday;
          return b.b64(await b.makeBackup(obj,password));
        }""", [base64.b64encode(raw).decode(), BACKUP_PASSWORD, self.dates["yesterday"]])
        put(self.page, [], None)
        self.restore(base64.b64decode(old))
        expect(self.page).to_have_url(self.url + "#/home")
        self.assertIsNone(self.page.evaluate("import('./store.js').then(s => s.getSecure('guestList'))"))
        groups[1]["work_date"] = self.dates["yesterday"]
        self.assertEqual(self.journal(), groups)

    def fill_intake(self, number):
        for label, value in (("신청인", f"가상{number}"), ("배출 주소", f"가상로 {number}"), ("연락처", "01000000001"),
                             ("행정동", self.page.evaluate("import('./juso.js').then(m=>m.DONGGU_DONGS[0])")), ("품목명", "가상 의자")):
            self.input(label).fill(value)

    def start_intake_revision(self):
        self.button("현장 접수 추가").click()
        self.fill_intake(1)
        self.button("현장 접수 저장").click()
        self.button("현장 접수 수정").click()
        self.input("배출 주소").fill("가상로 99")
        self.button("현장 기록으로 돌아가기").click()
        expect(self.button("현장 접수 추가")).to_be_visible()

    def test_keep_revision_when_starting_another_intake(self):
        self.start_intake_revision()
        self.button("현장 접수 추가").click()
        expect(self.input("배출 주소")).to_have_value("")
        self.fill_intake(2)
        self.button("현장 기록으로 돌아가기").click()
        self.button("현장 접수 이어쓰기").click()
        expect(self.input("배출 주소")).to_have_value("가상로 2")
        self.button("현장 접수 저장").click()
        self.button("현장 접수 수정 이어쓰기").click()
        expect(self.input("배출 주소")).to_have_value("가상로 99")
        self.button("현장 접수 저장").click()
        expect(self.button("현장 접수 수정")).to_have_count(2)
        group, = self.journal()
        self.assertEqual([row["address"] for row in group["entries"]], ["가상로 99", "가상로 2"])
        self.assertFalse(group.get("draft") or group.get("intakeDraft") or group.get("intakeEdit"))

    def test_edit_does_not_freeze_original_in_export(self):
        self.start_intake_revision()
        route(self.page, "#/export")
        expect(self.button("현장 접수 파일 저장")).to_be_disabled()
        expect(self.page.get_by_text("수정 중인 기록", exact=False)).to_be_visible()
        group, = self.journal()
        self.assertEqual(group["exported"], 0)
        # 종전 버전에서 이미 파일에 담긴 수정 초안은 열람만 하되 새 접수는 막지 않는다.
        group["exported"] = 1
        put(self.page, [group])
        route(self.page, "#/home")
        self.button("현장 접수 추가").click()
        expect(self.input("배출 주소")).to_have_value("")
        self.fill_intake(3)
        self.button("현장 접수 저장").click()
        expect(self.button("현장 접수 수정 초안 확인")).to_be_visible()
        group, = self.journal()
        self.assertEqual(group["draft"]["values"]["address"], "가상로 99")
        self.assertEqual(len(group["entries"]), 2)

    def test_guest_collection_edit_blocks_export_but_new_intake_does_not(self):
        work, listing = collection_fixture(self.dates["today"])
        work["draft"] = {"kind": "intake", "id": "separate", "values": {"name": "가상 새 접수"}}
        put(self.page, [work], listing)
        route(self.page, "#/export")
        expect(self.button("결과 파일 저장")).to_be_enabled()
        work["intakeDraft"] = work["draft"]
        work["draft"] = {**work["entries"][0], "values": {"qty": [2]}}
        put(self.page, [work], listing)
        route(self.page, "#/export")
        expect(self.button("결과 파일 저장")).to_be_disabled()
        expect(self.page.get_by_text("수정 중인 기록", exact=False)).to_be_visible()

    def test_guest_intake_helps_resolve_ambiguous_dong(self):
        self.button("현장 접수 추가").click()
        dong = self.input("행정동")
        # 실제 앱의 행정동 목록에서 분동한 예를 고른다.
        second = self.page.evaluate("import('./juso.js').then(m=>m.DONGGU_DONGS.find(d=>d.endsWith('2동')))")
        legal = second[:-2] + "동"
        dong.fill(legal)
        expect(self.page.get_by_text("행정동 확인 필요", exact=False)).to_be_visible()
        self.button(second).click()
        expect(dong).to_have_value(second)
        expect(self.page.get_by_text("행정동 확인 필요", exact=False)).to_have_count(0)
        dong.fill(legal)
        self.button("PC에서 확인").click()
        expect(dong).to_have_value("")
        self.button("현장 기록으로 돌아가기").click()
        self.button("현장 접수 이어쓰기").click()
        expect(self.input("행정동")).to_have_value("")


if __name__ == "__main__":
    unittest.main()
