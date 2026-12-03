"""배차 QR로 받은 수거 결과 폼의 품목별 조작을 실제 휴대폰 화면으로 확인한다.

기존 품목과 현장 추가 품목마다 전량·미수거·수량 줄이기·늘리기를 누르고, 초안 복귀와
저장한 기록, 암호화 결과 파일(.dgwork)까지 같은 값이 가는지 본다. 가상 자료만 쓴다.

    python tests/guest_pickup_checks.py                   # 이 작업 폴더의 web/
    python tests/guest_pickup_checks.py --web <폴더>/web    # 다른 판(기준판에서 실패 확인)
"""
import argparse
import base64
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.sync_api import expect, sync_playwright

import test_review_ui
from test_review_ui import mobile_server, unlock
from test_workflow_mobile import open_mobile, route, seed

ICONS = Path(__file__).resolve().parent.parent / 'web' / 'icons'
ROW_CONTROLS = ('전량 수거', '미수거', '수거 수량 줄이기', '수거 수량 늘리기')
REASONS = ('미배출', '수량 변경', '적재 공간 부족')
CHAIR, DESK, ADDED = '가상 의자', '가상 책상 · 시험용', '가상 추가 탁자'
ADDED_QTY = '추가 품목 수거 수량'
VIEWPORTS = ((320, 568), (390, 740))


def work_list(day, key, ticket, issue, **extra):
    items = lambda: [dict(name='가상 의자', spec='', qty=3, unit='개'), dict(name='가상 책상', spec='시험용', qty=2, unit='개')]
    return dict(schema='dg.guest-work/1', work_date=day, crew='가상 품목팀', crew_id='pickup-items', assign_ver=1,
                issue_no=issue, ticket=ticket, return_key=base64.urlsafe_b64encode(key).decode().rstrip('='),
                stops=[dict(seq=seq, dong='시험동', address=f'시험길 {seq}', items=items()) for seq in (1, 2)], **extra)


def control(row, name):
    return row.get_by_role('button', name=name, exact=True)


def amount(form, name):
    return form.get_by_label(name + ' 수거 수량', exact=True)


def item_row(form, name):
    return form.locator('fieldset.pickup-item').filter(has=amount(form.page, name))


def label_check(form, count):
    return form.get_by_role('checkbox', name=f'실물 배출표 확인 · 이번 수거 {count}장', exact=True)


def focused(locator):
    return locator.evaluate('el => el === document.activeElement')


def watch(page):
    """폼 제출과 사진 선택 창 열기를 센다. 행·사유·바로가기 조작은 둘 다 일으키지 않아야 한다."""
    page.evaluate("""() => {
        window.__pickup = {submits: 0, pickers: 0};
        document.addEventListener('submit', () => { window.__pickup.submits++; }, true);
        for (const method of ['click', 'showPicker']) {
            const original = HTMLInputElement.prototype[method];
            if (!original) continue;
            HTMLInputElement.prototype[method] = function (...args) {
                if (this.type === 'file') window.__pickup.pickers++;
                return original.apply(this, args);
            };
        }
    }""")


def counted(page):
    return page.evaluate('() => { const seen = {...window.__pickup}; window.__pickup.submits = 0; return seen; }')


def save(page, form):
    """저장 단추만 폼을 제출한다."""
    assert counted(page)['submits'] == 0, '저장 전의 조작은 폼을 제출하지 않는다'
    form.get_by_role('button', name='수거 결과 저장').click()
    assert counted(page)['submits'] == 1


def stored(page, ticket):
    groups = page.evaluate("async () => (await import('./store.js')).getSecure('guestWorkJournal')") or []
    return next((group for group in groups if group['ticket'] == ticket), None)


def contract_gaps(form):
    """새 조작 가운데 화면에 없는 것을 모두 모은다. 이미 그린 폼을 바로 읽어 기다림이 없다."""
    gaps = []
    rows = form.locator('fieldset.pickup-item')
    if rows.count() != 2:
        gaps.append(f'기존 품목 행 2개(현재 {rows.count()}개)')
    for index in range(rows.count()):
        row = rows.nth(index)
        gaps += [f'기존 품목 {index + 1}행 [{name}]' for name in ROW_CONTROLS if control(row, name).count() != 1]
        if '남음' not in row.inner_text():
            gaps.append(f'기존 품목 {index + 1}행 남은 수량 표시')
    add = form.get_by_role('button', name='현장 품목 추가', exact=True)
    above = add.count() and add.first.evaluate("""button => {
        const first = button.closest('form').querySelector('fieldset.pickup-item');
        return !!first && !!(button.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING);
    }""")
    if not above:
        gaps.append('품목 목록 위쪽의 [현장 품목 추가]')
    gaps += [f'[{name}]' for name in ('전·후 사진 보기', *REASONS)
             if form.get_by_role('button', name=name, exact=True).count() != 1]
    return gaps


def added_gaps(form):
    rows = form.locator('fieldset.pickup-added-item')
    if rows.count() != 1:
        return [f'[현장 품목 추가] 한 번에 추가 품목 행(fieldset.pickup-added-item) 1개(현재 {rows.count()}개)']
    gaps = [f'추가 품목 행 [{name}]' for name in ROW_CONTROLS if control(rows, name).count() != 1]
    return gaps + ([] if '남음' in rows.inner_text() else ['추가 품목 행 남은 수량 표시'])


def press(row, name, exact=True):
    """행 단추를 누른다. 초점은 누른 단추(끝 값으로 가는 단추는 같은 행)에 남는다."""
    button = control(row, name)
    button.click()
    if exact:
        expect(button).to_be_focused()
    else:
        expect(row.locator(':focus')).to_have_count(1)


def press_at_limit(row, name, field, value):
    """끝 값에서 한 번 더 눌러도(단추를 막았다면 누르지 않아도) 범위를 벗어나지 않는다."""
    button = control(row, name)
    if button.is_enabled():
        button.click()
    expect(field).to_have_value(value)


def suggest(form, name):
    reason = form.get_by_label('변동·미수거 사유', exact=True)
    button = form.get_by_role('button', name=name, exact=True)
    button.click()
    expect(form.locator(':focus')).to_have_count(1)
    assert focused(button) or focused(reason), f'[{name}]을 누른 뒤 초점이 사유 입력을 벗어남'
    return reason.input_value()


def check_reasons(form):
    reason = form.get_by_label('변동·미수거 사유', exact=True)
    typed = '가상 의자 다리 흔들림'
    reason.fill(typed)
    value = suggest(form, '미배출')
    assert typed in value and value.count('미배출') == 1, value
    assert suggest(form, '미배출') == value, '같은 추천 문구를 두 번 넣지 않는다'
    value = suggest(form, '수량 변경')
    assert typed in value and value.count('미배출') == 1 and value.count('수량 변경') == 1, value
    filled = '가' * 196
    reason.fill(filled)
    assert suggest(form, '적재 공간 부족') == filled, '200자를 넘기는 추천 문구는 덧붙이지 않는다'
    reason.fill(value)
    value = suggest(form, '적재 공간 부족')
    assert typed in value and all(value.count(name) == 1 for name in REASONS) and len(value) <= 200, value
    return value


def check_fit(page, form, rows, *, viewports=VIEWPORTS, min_touch=24):
    previous = page.viewport_size
    for width, height in viewports:
        page.set_viewport_size({'width': width, 'height': height})
        assert page.evaluate('() => document.documentElement.scrollWidth <= innerWidth'), f'{width}px 가로 넘침'
        outside = form.evaluate("""form => [...form.querySelectorAll('button, input, textarea, select')].filter(el => {
            const box = el.getBoundingClientRect();
            return (box.width || box.height) && (box.left < -0.5 || box.right > innerWidth + 0.5);
        }).map(el => el.getAttribute('aria-label') || el.textContent.trim())""")
        assert not outside, f'{width}px 화면 밖 조작: {outside}'
        for row in rows:
            for name in ROW_CONTROLS:
                box = control(row, name).bounding_box()
                assert box and min(box['width'], box['height']) >= min_touch, f'{width}px [{name}] 누를 자리 {box}'
        expect(form.get_by_role('button', name='수거 결과 저장')).to_be_in_viewport(ratio=1)
    page.set_viewport_size(previous)


def check_four_digit_fit(field):
    available, needed, scroll_width = field.evaluate("""field => {
        const css = getComputedStyle(field), canvas = document.createElement('canvas').getContext('2d');
        canvas.font = [css.fontStyle, css.fontWeight, css.fontSize, css.fontFamily].join(' ');
        const spacing = parseFloat(css.letterSpacing) || 0;
        const inset = [css.paddingLeft, css.paddingRight, css.borderLeftWidth, css.borderRightWidth]
            .reduce((sum, value) => sum + parseFloat(value), 0);
        return [field.getBoundingClientRect().width - inset,
                canvas.measureText(field.value).width + Math.max(0, spacing) * field.value.length,
                field.scrollWidth - field.clientWidth];
    }""")
    assert available + 0.5 >= needed and scroll_width <= 1, f'320px 아주 크게 [{field.input_value()}] 표시 너비 {available:.1f}px / 필요 {needed:.1f}px, 스크롤 {scroll_width}px'


def check_size_steps(size, row):
    previous = None
    for key in ('s', '', 'l', 'xl'):
        size.select_option(value=key)
        metrics = row.evaluate("""row => {
            const controls = row.querySelector('.pickup-quantity-controls');
            return [parseFloat(getComputedStyle(controls.querySelector('input')).fontSize),
                    controls.querySelector('button').getBoundingClientRect().width,
                    parseFloat(getComputedStyle(row.querySelector('.pickup-pair')).columnGap)];
        }""")
        assert metrics[1] >= 48, f'수량 조절 버튼 폭 {metrics[1]}px'
        if previous:
            assert all(new > old for new, old in zip(metrics, previous)), f'크기 단계 {key!r}: {previous} → {metrics}'
        previous = metrics


def check_tab_order(page, form, name):
    """한 품목의 수량 입력과 단추는 Tab만으로, 다른 행으로 새지 않고 한 번씩 닿는다."""
    row = item_row(form, name)
    targets = {'현장 확인 수량': form.get_by_label(name + ' 현장 확인 수량', exact=True), '수거 수량': amount(form, name),
               **{label: control(row, label) for label in ROW_CONTROLS}}
    row.locator('input:not([type=file]), button:not(:disabled)').first.focus()
    visited = []
    for _ in range(len(targets) + 4):
        if not row.evaluate('row => row.contains(document.activeElement)'):
            break
        visited += [label for label, target in targets.items() if focused(target)]
        page.keyboard.press('Tab')
    assert sorted(visited) == sorted(targets), f'{name} 행 Tab 순서: {visited}'


def check_pickup_items(browser, url, tmp):
    ctx, page = open_mobile(browser, url)
    try:
        dates = seed(page, {'textSize': 'l'}, registered=False)
        key = AESGCM.generate_key(bit_length=256)
        work = work_list(dates['today'], key, 'pickup-items-ticket', 81)
        page.evaluate("async list => (await import('./store.js')).putSecure('guestList', list)", work)
        watch(page)
        route(page, '#/guest-list')
        page.get_by_role('button', name='1번 수거 결과 기록').click()
        form = page.locator('.guest-work-form')
        expect(form.get_by_role('heading', name='1번 수거 결과')).to_be_focused()
        size = form.locator('header').get_by_role('combobox', name='화면 크기', exact=True)
        chair, desk, added = item_row(form, CHAIR), item_row(form, DESK), form.locator('fieldset.pickup-added-item')
        total = form.get_by_role('status', name='현장 수거 수량')

        # 계약한 조작이 모두 있는지 먼저 본다. 기준판(0.14.58)은 여기서 빠진 조작을 한꺼번에 보고한다.
        gaps = contract_gaps(form)
        form.get_by_role('button', name='현장 품목 추가', exact=True).first.click()
        gaps += added_gaps(form)
        assert not gaps, '품목별 수거 조작 누락: ' + ', '.join(gaps)

        # 위쪽 [현장 품목 추가]는 한 번에 행을 만들고 품목명으로 초점을 옮긴다.
        expect(added.get_by_label('품목명', exact=True)).to_be_focused()
        expect(size).to_be_visible(timeout=1500)
        assert size.evaluate('select => Array.from(select.options, option => option.value)') == ['s', '', 'l', 'xl']
        expect(size).to_have_value('l')
        check_size_steps(size, chair)
        size.select_option('')
        expect(size).to_have_value('')
        expect(added.get_by_label('품목명', exact=True)).to_have_value('')
        added.get_by_label('품목명', exact=True).fill(ADDED)
        added.get_by_label('품목 수량', exact=True).fill('2')
        extra = added.get_by_label(ADDED_QTY)
        press(added, '미수거', exact=False)
        expect(extra).to_have_value('0')
        expect(chair).to_contain_text('남음 3개')
        expect(desk).to_contain_text('남음 2개')
        expect(total).to_contain_text('0 / 7')

        # 직접 입력으로 일부만 처리한 행은 다른 행의 단추를 눌러도 그대로다.
        amount(form, DESK).fill('1')
        expect(desk).to_contain_text('남음 1개')
        label_check(form, 1).check()
        press(chair, '수거 수량 늘리기')
        expect(amount(form, CHAIR)).to_have_value('1')
        expect(chair).to_contain_text('남음 2개')
        expect(label_check(form, 2)).not_to_be_checked()
        press(chair, '전량 수거', exact=False)
        expect(amount(form, CHAIR)).to_have_value('3')
        expect(chair).to_contain_text('남음 0개')
        press_at_limit(chair, '수거 수량 늘리기', amount(form, CHAIR), '3')
        press(chair, '수거 수량 줄이기')
        expect(amount(form, CHAIR)).to_have_value('2')
        page.keyboard.press('Enter')
        expect(amount(form, CHAIR)).to_have_value('1')
        expect(control(chair, '수거 수량 줄이기')).to_be_focused()
        press(chair, '미수거', exact=False)
        expect(amount(form, CHAIR)).to_have_value('0')
        expect(chair).to_contain_text('남음 3개')
        press_at_limit(chair, '수거 수량 줄이기', amount(form, CHAIR), '0')
        for field, value in ((amount(form, DESK), '1'), (form.get_by_label(DESK + ' 현장 확인 수량', exact=True), '2'), (extra, '0')):
            expect(field).to_have_value(value)
        expect(desk).to_contain_text('남음 1개')
        expect(total).to_contain_text('1 / 7')

        # 전량·늘리기의 상한은 배차 수량이 아니라 현장 확인 수량이다.
        press(desk, '미수거', exact=False)
        form.get_by_label(DESK + ' 현장 확인 수량', exact=True).fill('1')
        press(desk, '전량 수거', exact=False)
        expect(amount(form, DESK)).to_have_value('1')
        press_at_limit(desk, '수거 수량 늘리기', amount(form, DESK), '1')
        form.get_by_label(DESK + ' 현장 확인 수량', exact=True).fill('2')
        expect(desk).to_contain_text('남음 1개')
        expect(amount(form, CHAIR)).to_have_value('0')

        # 현장 확인 수량이 수거 수량보다 작아지면 그 품목에서 드러나고, 비운 칸은 그대로 두었다가 단추로 바로잡는다.
        press(desk, '전량 수거', exact=False)
        form.get_by_label(DESK + ' 현장 확인 수량', exact=True).fill('1')
        expect(amount(form, DESK)).to_have_value('2')
        expect(amount(form, DESK)).to_have_attribute('aria-invalid', 'true')
        press(desk, '전량 수거', exact=False)
        expect(amount(form, DESK)).to_have_value('1')
        expect(amount(form, DESK)).not_to_have_attribute('aria-invalid', 'true')
        form.get_by_label(DESK + ' 현장 확인 수량', exact=True).fill('2')
        expect(desk).to_contain_text('남음 1개')
        amount(form, CHAIR).fill('')
        expect(total).to_contain_text('—')
        expect(form.get_by_role('checkbox', name='실물 배출표 확인 · 수거 수량 확인 필요', exact=True)).to_be_disabled()
        expect(amount(form, CHAIR)).to_have_value('')
        press(chair, '미수거', exact=False)
        expect(amount(form, CHAIR)).to_have_value('0')
        expect(total).to_contain_text('1 / 7')

        # 추가 품목도 같은 단추로 0부터 품목 수량까지 조절하고, 바뀌면 배출표 확인을 다시 받는다.
        press(added, '전량 수거', exact=False)
        expect(extra).to_have_value('2')
        press_at_limit(added, '수거 수량 늘리기', extra, '2')
        label_check(form, 3).check()
        press(added, '수거 수량 줄이기')
        expect(extra).to_have_value('1')
        expect(label_check(form, 2)).not_to_be_checked()
        expect(added).to_contain_text(re.compile(r'남음 1(?!\d)'))
        press(added, '수거 수량 줄이기', exact=False)
        expect(extra).to_have_value('0')
        press_at_limit(added, '수거 수량 줄이기', extra, '0')
        press(added, '수거 수량 늘리기')
        expect(extra).to_have_value('1')
        expect(amount(form, DESK)).to_have_value('1')

        press(chair, '전량 수거', exact=False)
        press(chair, '수거 수량 줄이기')
        check_tab_order(page, form, CHAIR)
        press(chair, '수거 수량 늘리기', exact=False)
        expect(total).to_contain_text('5 / 7')

        reason = check_reasons(form)

        # [전·후 사진 보기]는 촬영 창을 열지 않고 사진 영역의 첫 단추로 간다.
        shortcut = form.get_by_role('button', name='전·후 사진 보기', exact=True)
        shortcut.click()
        expect(form.get_by_role('button', name='수거 전 사진 첨부', exact=True)).to_be_focused()
        for phase, icon in (('전', 'icon-192.png'), ('후', 'icon-512.png')):
            form.get_by_label(f'수거 {phase} 사진 첨부', exact=True).set_input_files(str(ICONS / icon))
            expect(form.get_by_role('img', name=f'수거 {phase} 사진', exact=True)).to_be_visible()
            expect(form.get_by_role('button', name='수거 결과 저장')).to_be_enabled()
        shortcut.click()
        expect(form.get_by_role('button', name='수거 전 사진 교체', exact=True)).to_be_focused()

        check_fit(page, form, (chair, desk, added))
        confirmed = form.get_by_label(CHAIR + ' 현장 확인 수량', exact=True)
        added_qty = added.get_by_label('품목 수량', exact=True)
        quantities = ((confirmed, '9999', '3'), (amount(form, CHAIR), '8888', '3'),
                      (added_qty, '9999', '2'), (extra, '8888', '1'))
        for field, large, _ in quantities:
            field.fill(large)
        checked_count = 8888 + 1 + 8888
        label_check(form, checked_count).check()
        page.evaluate("async () => (await import('./core.js')).settleWrites()")
        draft = stored(page, work['ticket'])['draft']

        # 입력을 마치기 전에 화면 크기를 바꿔도 같은 초안과 사진을 계속 사용한다.
        size.select_option('xl')
        expect(size).to_have_value('xl')
        expect(page.locator('html')).to_have_class(re.compile(r'\bfs-xl\b'))
        expect(added.get_by_label('품목명', exact=True)).to_have_value(ADDED)
        expect(form.get_by_label('변동·미수거 사유', exact=True)).to_have_value(reason)
        expect(form.get_by_role('img', name=re.compile('^수거 [전후] 사진$'))).to_have_count(2)
        expect(label_check(form, checked_count)).to_be_checked()
        page.evaluate("async () => (await import('./core.js')).settleWrites()")
        assert stored(page, work['ticket'])['draft'] == draft
        assert page.evaluate("async () => (await (await import('./store.js')).getSecure('state')).textSize") == 'xl'

        width, height = VIEWPORTS[0]
        page.set_viewport_size({'width': width, 'height': height})
        check_fit(page, form, (chair, desk, added), viewports=VIEWPORTS[:1], min_touch=44)
        select_box = size.bounding_box()
        assert select_box and min(select_box['width'], select_box['height']) >= 44, select_box
        for field, large, _ in quantities:
            expect(field).to_have_value(large)
            check_four_digit_fit(field)
        page.set_viewport_size({'width': 390, 'height': 844})
        assert counted(page) == {'submits': 0, 'pickers': 0}, '행·사유·화면 크기·바로가기는 제출도 촬영도 하지 않는다'
        assert not stored(page, work['ticket'])['entries'], '저장 단추를 누르기 전에는 기록이 없다'

        # 앱을 다시 연 뒤 설정과 선택이 일치하고, 암호화 저장된 초안을 다시 편집할 수 있다.
        form.get_by_role('button', name='배차로 돌아가기').click()
        itinerary = page.get_by_role('list', name='방문 순서')
        expect(itinerary.get_by_text('작성 중', exact=True)).to_be_visible()
        page.reload()
        unlock(page)
        watch(page)
        route(page, '#/settings')
        sizes = page.get_by_role('group', name='글자 크기', exact=True)
        expect(sizes.get_by_role('button', name='아주 크게', exact=True)).to_have_attribute('aria-pressed', 'true')
        route(page, '#/guest-list')
        itinerary.get_by_role('button', name='1번 수거 결과 이어쓰기').click()
        expect(size).to_have_value('xl')
        expect(label_check(form, checked_count)).to_be_checked()
        assert stored(page, work['ticket'])['draft'] == draft
        for field, large, original in quantities:
            expect(field).to_have_value(large)
            field.fill(original)
        size.select_option('')
        label_check(form, 5).check()
        for field, value in ((amount(form, CHAIR), '3'), (amount(form, DESK), '1'), (extra, '1'),
                             (form.get_by_label(DESK + ' 현장 확인 수량', exact=True), '2'),
                             (added.get_by_label('품목명', exact=True), ADDED),
                             (form.get_by_label('변동·미수거 사유', exact=True), reason)):
            expect(field).to_have_value(value)
        expect(desk).to_contain_text('남음 1개')
        expect(form.get_by_role('img', name=re.compile('^수거 [전후] 사진$'))).to_have_count(2)
        expect(label_check(form, 5)).to_be_checked()
        assert not added_gaps(form), added_gaps(form)
        save(page, form)
        expect(itinerary.get_by_text('부분 수거 · 사진 2장', exact=True)).to_be_visible()
        first = stored(page, work['ticket'])['entries']
        assert len(first) == 1 and first[0]['id'] == draft['id']
        saved = first[0]
        photos = saved.pop('photos')
        assert sorted(photo['phase'] for photo in photos) == ['AFTER', 'BEFORE'] and all(photo['jpeg'] for photo in photos)
        assert {key: value for key, value in saved.items() if key != 'id'} == dict(
            kind='collection', seq=1, qty=[3, 1], confirmed=[3, 2], reason=reason, labels_checked=True,
            additions=[dict(name=ADDED, qty=2, collected=1)]), saved

        # 저장한 기록을 고쳐도 기록 번호·사유·사진은 그대로고, 수량이 바뀌면 배출표 확인만 다시 받는다.
        itinerary.get_by_role('button', name='1번 수거 결과 수정').click()
        expect(label_check(form, 5)).to_be_checked()
        press(desk, '수거 수량 늘리기', exact=False)
        expect(amount(form, DESK)).to_have_value('2')
        expect(desk).to_contain_text('남음 0개')
        expect(label_check(form, 6)).not_to_be_checked()
        press(added, '수거 수량 늘리기', exact=False)
        expect(extra).to_have_value('2')
        expect(amount(form, CHAIR)).to_have_value('3')
        expect(form.get_by_label('변동·미수거 사유', exact=True)).to_have_value(reason)
        save(page, form)
        expect(itinerary.get_by_text('수거 완료 · 배출표 확인 대기 · 사진 2장', exact=True)).to_be_visible()
        edited = stored(page, work['ticket'])['entries']
        assert edited == [{**saved, 'qty': [3, 2], 'labels_checked': False, 'photos': photos,
                           'additions': [dict(name=ADDED, qty=2, collected=2)]}], edited

        # 일괄 처리 뒤 한 품목만 미수거로 돌리고, 추천 문구만으로 사유를 채운다.
        itinerary.get_by_role('button', name='2번 수거 결과 기록').click()
        form.get_by_role('button', name='모두 수거', exact=True).click()
        press(desk, '미수거', exact=False)
        expect(amount(form, CHAIR)).to_have_value('3')
        expect(amount(form, DESK)).to_have_value('0')
        assert suggest(form, '미배출').strip() == '미배출'
        label_check(form, 3).check()
        save(page, form)
        expect(itinerary.get_by_text('부분 수거', exact=True)).to_be_visible()
        entries = stored(page, work['ticket'])['entries']
        assert entries[0] == edited[0] and {key: value for key, value in entries[1].items() if key != 'id'} == dict(
            kind='collection', seq=2, qty=[3, 0], confirmed=[3, 2], reason='미배출', labels_checked=True, additions=[]), entries

        # 실제 결과 파일을 풀면 휴대폰에 저장한 기록과 같다.
        with page.expect_download() as download:
            page.get_by_role('button', name='결과 파일 저장', exact=True).click()
        assert download.value.suggested_filename.endswith('.dgwork')
        dest = tmp / 'pickup-items.dgwork'
        download.value.save_as(dest)
        pack = json.loads(dest.read_text('utf-8'))
        decode = lambda text: base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
        plain = AESGCM(key).decrypt(decode(pack['iv']), decode(pack['ciphertext']), work['ticket'].encode())
        assert json.loads(plain)['entries'] == entries and len({entry['id'] for entry in entries}) == 2

        # 전일 수거 결과 입력에서도 같은 조작으로 실제 수거일의 기록을 남긴다.
        previous = work_list(dates['yesterday'], key, 'pickup-items-previous', 82, entry_until=dates['today'])
        page.evaluate("async list => (await import('./store.js')).putSecure('guestList', list)", previous)
        route(page, '#/guest-list')
        page.get_by_role('button', name='1번 수거 결과 기록').click()
        expect(form.get_by_text('실제 수거일 ' + dates['yesterday'], exact=True)).to_be_visible()
        press(chair, '전량 수거', exact=False)
        press(desk, '전량 수거', exact=False)
        expect(total).to_contain_text('5 / 5')
        label_check(form, 5).check()
        save(page, form)
        expect(itinerary.get_by_text('수거 완료', exact=True)).to_be_visible()
        late = stored(page, previous['ticket'])
        assert late['work_date'] == dates['yesterday'] and late['entry_until'] == dates['today']
        assert [(entry['qty'], entry['confirmed'], entry['labels_checked'], entry['reason']) for entry in late['entries']] == [
            ([3, 2], [3, 2], True, '')], late['entries']
        assert counted(page)['pickers'] == 0, '사진 선택 창은 첨부·교체 단추로만 연다'
        print('배차 QR 수거 결과의 품목별 조작, 화면 크기 4단계, 추가 품목·사유·사진·배출표 확인과 초안·결과 파일 보존 통과')
    finally:
        ctx.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='배차 QR 수거 결과 폼의 품목별 조작 확인')
    parser.add_argument('--web', type=Path, help='확인할 web 폴더 (기본: 이 작업 폴더)')
    args = parser.parse_args(argv)
    if args.web:
        test_review_ui.ROOT = args.web.resolve().parent
    with mobile_server() as url, sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME') or pw.chromium.executable_path)
        try:
            check_pickup_items(browser, url, Path(tmp))
        finally:
            browser.close()


if __name__ == '__main__':
    sys.exit(main())
