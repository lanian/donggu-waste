"""PC 간 동기화 화면 회귀: 실제 PC 화면 파일(라우터 포함) + Chromium + 가상 API.

설정 탭 [PC 간 동기화](관리자)와 '다른 PC 접수' 조회 화면(접수 목록·동별 관리에서 진입)을 본다.
운영 DB·실제 서버·다른 PC 없이 돈다. 가상 API는 pc/dgpc/peer_sync.py 의 응답 모양을 따른다. 자료는 모두 가상이다.
"""
from contextlib import contextmanager
import copy
import http.server
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from support.browser import launch_browser
from support.checks import ok, passed

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / 'pc' / 'ui'
TODAY = '2026-12-07'
DONGS = [{'id': 'd1', 'name': '가상1동', 'active': True}, {'id': 'd2', 'name': '가상2동', 'active': True}]
ROLE_LABEL = {'ADMIN': '운영 관리자', 'INTAKE': '접수 담당', 'LEAD': '팀장', 'FIELD': '수거팀', 'DONG': '지정 동 담당'}
NODE_SELF, NODE_A = 'a1' * 32, 'b2' * 32
CERT = '-----BEGIN CERTIFICATE-----\nRklYVFVSRS1DRVJU\n-----END CERTIFICATE-----\n'  # 가상 값(화면은 인증서를 풀지 않음)
PEER_CARD = {'node_id': NODE_A, 'cert_pem': CERT, 'host': '10.20.30.51', 'port': 8876, 'label': '가상1동 PC',
             'issuer': 'ABCDEFGHIJKLMNOPQRSTUVWX23', 'note': '원문 보존 확인용'}


def record(n, dong, peer=NODE_A, source='가상1동 PC', **extra):
    return {'peer_id': peer, 'source_label': source, 'id': f'r{n}', 'receipt_no': f'DG-20261207-{n:04d}', 'levy_no': f'L-{n:04d}', 'dong': dong,
            'crew_name': '가상 수거팀', 'name': f'가상 주민{n}', 'phone': f'0101234{n:04d}', 'address': f'가상로 {n}', 'status': 'RECEIVED',
            'planned_date': TODAY, 'updated_at': '2026-12-07T01:00:00+00:00', 'revision': n, 'fee_final': 3000 * n, 'paid_total': 0,
            'pay_status': 'UNPAID', **extra}


class FakeApi:
    """한 PC의 가상 서버 상태. 시험이 역할·자료를 바꾸고, 응답을 잡아 두거나(hold) 한 번 실패시킨다(fail)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.role, self.username = 'ADMIN', 'peer_admin'
        self.calls, self.holds, self.fails = [], {}, {}
        self.addresses = []
        self.pair = {'state': 'idle'}
        self.status = {'enabled': False, 'label': '', 'scope': '', 'host': '', 'port': 8876, 'card': None, 'peers': [],
                       'listener_error': '', 'auto_introductions': False, 'auto_introduction_limit': 65,
                       'introduction_exclusions': [], 'introduction_pairs': []}
        self.records = [record(1, '가상1동'), record(2, '가상2동', source='가상2동 PC', peer='c3' * 32, status='DONE', fee_final=None, paid_total=5000, origin_conflict=True)]
        self.sync_state = ('OK', '')
        self.lost = None  # 지우면 이 PC에서 사라지는 접수(있으면 해제·범위 변경·중지를 409로 막는다)
        self.retirement = {'eligible': False, 'keep_peer': 'c3' * 32, 'retired': False, 'reason': '이 PC의 접수가 아직 취소되지 않았습니다.'}

    def hold(self, endpoint):
        self.holds[endpoint] = threading.Event()

    def release(self, endpoint):
        self.holds.pop(endpoint).set()

    def posts(self, endpoint):
        return [c for c in self.calls if c['endpoint'] == endpoint and c['method'] == 'POST']

    def gets(self, endpoint):
        return [c for c in self.calls if c['endpoint'] == endpoint and c['method'] == 'GET']

    def me(self):
        return {'id': self.username, 'username': self.username, 'display_name': '가상 담당자', 'role': self.role, 'role_label': ROLE_LABEL[self.role],
                'crew_id': None, 'must_change': False, 'prefs': {'theme': 'auto', 'font': 15}, 'dong_ids': ['d1'] if self.role == 'DONG' else []}

    def allowed_dongs(self):
        return ['가상1동'] if self.role == 'DONG' else None

    def answer(self, method, endpoint, qs, body):
        """(상태 코드, 응답) — 실제 서버처럼 권한 밖은 403, 입력·범위 오류는 400."""
        if endpoint == 'state':
            return 200, {'logged_in': True, 'setup_needed': False}
        if endpoint == 'bootstrap':
            dongs = [d for d in DONGS if self.role != 'DONG' or d['id'] == 'd1']
            return 200, {'settings': {'contact_info': '가상 안내 000-0000', 'capacity': {}, 'external': {'keys': {'juso_search_key': {'set': False}}}, 'depot': {'lat': 35.14, 'lon': 126.92, 'label': '가상 차고지'}}, 'crews': [], 'devices': [], 'today': TODAY, 'me': self.me(),
                         'fee': {'version_id': 'fixture', 'overrides': {}}, 'dongs': dongs, 'channels': ['전화'], 'cancel_codes': {'OTHER': '기타'}, 'postpone_codes': {'OTHER': '기타'},
                         'contact_kinds': {}, 'session_idle_s': 1800, 'roles': ROLE_LABEL, 'audit_entities': {}, 'addr_count': 0, 'version': 'fixture', 'quick_filters': [],
                         'reduction_round_units': [10], 'api': 13, 'peer_sync': self.status['enabled']}
        if endpoint == 'stats':
            zero = dict.fromkeys(('received', 'requests', 'levied', 'calculated', 'reduction', 'reduction_count', 'paid', 'amount_pending', 'unpaid', 'unload_m3', 'unload_kg', 'field_added_lines'), 0)
            return 200, {'basis_label': '수거 예정일', 'totals': {**zero, 'by_status': {}}, 'revenue': {'methods': []},
                         **{k: [] for k in ('days', 'months', 'dongs', 'categories', 'reductions', 'items', 'channels', 'crews')}}
        if endpoint == 'requests':
            return 200, {'rows': [], 'total': 0, 'page': 1, 'pages': 1, 'size': 50, 'counts': {}}
        if endpoint == 'dong-work':
            dongs = [d for d in DONGS if self.role != 'DONG' or d['id'] == 'd1']
            zero = {'scheduled': 0, 'done': 0, 'unassigned': 0, 'revisit': 0, 'overdue': 0, 'no_date': 0}
            return 200, {'date': TODAY, 'selected_dong': 'all', 'dongs': dongs, 'crews': [], 'summary': zero, 'rows': [{**d, **zero} for d in dongs], 'day_off_reason': None}
        if endpoint == 'dong-work/requests':
            return 200, {'rows': [], 'total': 0, 'page': 1, 'pages': 1}
        if endpoint == 'dong-work/assignments':
            return 200, []
        if endpoint == 'dong-work/followups':
            return 200, {'dongs': [], 'assignees': [], 'rows': [], 'today': TODAY, 'page': 1, 'pages': 1, 'total': 0}
        if endpoint == 'pending':
            return 200, {}
        if endpoint == 'duplicates':
            return 200, [{'id': 'own1', 'receipt_no': 'DG-20261207-0001', 'name': '가상 주민', 'phone': '01000000001', 'address': '가상로 1', 'planned_date': TODAY, 'status': 'RECEIVED'},
                         {'id': 'r2', 'receipt_no': 'R1-20261207-0002', 'name': '가상 주민', 'phone': '01000000001', 'address': '가상로 1', 'planned_date': None, 'status': 'ASSIGNED',
                          'peer_id': 'c3' * 32, 'source_label': '가상2동 PC'}]
        if not endpoint.startswith('peer/'):
            return 200, {}
        if endpoint in ('peer/records', 'peer/record'):
            if self.role not in ('ADMIN', 'INTAKE', 'LEAD', 'DONG'):
                return 403, {'error': '권한이 없습니다.'}
            allowed = self.allowed_dongs()
            if endpoint == 'peer/record':
                found = next((r for r in self.records if r['peer_id'] == qs.get('peer_id') and r['id'] == qs.get('id')), None)
                if not found or (allowed is not None and found['dong'] not in allowed):
                    return 400, {'error': '현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.'}
                if self.role == 'ADMIN' and found.get('origin_conflict'):
                    found = {**found, 'retirement': self.retirement}
                return 200, {**found, 'items': [{'name': '가상 의자', 'spec': '일반', 'unit_label': '개', 'qty_confirmed': 2, 'qty_collected': 1, 'price': 3000},
                                                {'name': '가상 책상', 'spec': '대형', 'unit_label': '개', 'qty_confirmed': 1, 'qty_collected': 0, 'price': None}]}
            dong, q = qs.get('dong') or '', (qs.get('q') or '').lower()
            if dong and allowed is not None and dong not in allowed:
                return 400, {'error': '담당 동의 접수만 열 수 있습니다.'}
            rows = [r for r in self.records if (allowed is None or r['dong'] in allowed) and (not dong or r['dong'] == dong)
                    and (not q or q in r['name'].lower() or q in r['receipt_no'].lower())]
            offset = int(qs.get('offset', 0))
            return 200, {'records': rows[offset:offset + 200], 'offset': offset,
                         'next_offset': offset + 200 if len(rows) > offset + 200 else None}
        if self.role != 'ADMIN':
            return 403, {'error': '권한이 없습니다.'}
        if endpoint == 'peer/local-addresses':
            return 200, {'addresses': self.addresses.copy()}
        if endpoint == 'peer/pair':
            if method == 'POST':
                action = body.get('action')
                if action in ('listen', 'connect'):
                    self.pair = {'state': 'listening' if action == 'listen' else 'connecting',
                                 'id': 'fixture-' + action, 'expires_in': 300}
                elif action == 'cancel' and body.get('id') == self.pair.get('id'):
                    self.pair = {'state': 'cancelled', 'id': body['id']}
                elif (action == 'confirm' and self.pair['state'] == 'compare' and body.get('id') == self.pair['id']
                      and body.get('code') == self.pair['code'] and body.get('matched') is True):
                    self.pair = {**self.pair, 'state': 'confirmed'}
                else:
                    return 400, {'error': '현재 요청을 다시 확인하세요.'}
            return 200, self.pair.copy()
        if endpoint == 'peer/retire':
            self.retirement = {**self.retirement, 'eligible': False, 'retired': True, 'reason': body.get('reason')}
            return 200, {'retired': True}
        st = self.status
        if self.lost and endpoint in ('peer/config', 'peer/approve', 'peer/remove') and body.get('confirm_lost') != self.lost['count']:
            return 409, {'error': '지우면 이 PC에서 더 볼 수 없는 접수가 있습니다.', 'stale': True, 'lost': self.lost}
        if endpoint == 'peer/config':
            if not body.get('enabled'):
                st.update(enabled=False, card=None)
                for p in st['peers']:
                    p.update(state='WAITING', last_ok=None, message='')
            else:
                if body.get('scope') != '*' and body.get('scope') not in [d['name'] for d in DONGS]:
                    return 400, {'error': '자료를 공유할 본청 또는 행정동을 선택하세요.'}
                if type(body.get('port')) is not int:
                    return 400, {'error': '연결 카드의 인증서와 기관망 IPv4 주소·포트를 확인하세요. 두 PC의 날짜·시각도 확인하세요.'}
                st.update(enabled=True, **{k: body[k] for k in ('label', 'scope', 'host', 'port')})
                st['card'] = {'node_id': NODE_SELF, 'cert_pem': CERT, 'host': body['host'], 'port': body['port'], 'label': body['label'], 'issuer': 'SELFSELFSELFSELFSELFSELF22'}
        elif endpoint == 'peer/auto-introduce':
            st['auto_introductions'] = body['enabled']
        elif endpoint == 'peer/introduce':
            pair = {k: body[k] for k in ('first', 'second')}
            st['introduction_pairs'] = [] if body.get('withdraw') else [pair]
            st['introduction_exclusions'] = [pair] if body.get('withdraw') and st['auto_introductions'] else []
        elif endpoint == 'peer/intro-dismiss':
            st['introductions'] = [i for i in st['introductions'] if (i['via'], i['card']['node_id']) != (body['via'], body['node_id'])]
        elif endpoint == 'peer/approve':
            card = body.get('card') or {}
            if not st['enabled']:
                return 400, {'error': '먼저 이 PC의 동기화를 시작하세요.'}
            if not re.fullmatch(r'[A-Z2-7]{26}', str(card.get('issuer'))):
                return 400, {'error': '상대 PC에서 번호 발급 정보가 포함된 연결 카드를 다시 내보내세요.'}
            st['peers'] = [p for p in st['peers'] if p['node_id'] != card['node_id']] + [
                {'node_id': card['node_id'], 'label': body.get('label') or card.get('label'), 'host': card['host'], 'port': card['port'], 'scope': body['scope'],
                 'last_ok': None, 'state': 'WAITING', 'message': '', 'pending_out': 3}]
            if body.get('via'):
                st['introductions'] = [i for i in st['introductions'] if i['card']['node_id'] != card['node_id']]
        elif endpoint == 'peer/remove':
            st['peers'] = [p for p in st['peers'] if p['node_id'] != body.get('node_id')]
        elif endpoint == 'peer/sync':
            state, message = self.sync_state
            for p in st['peers']:
                if p['node_id'] == body.get('node_id'):
                    p.update(state=state, message=message, last_ok='2026-12-07T02:30:00+00:00' if state == 'OK' else p['last_ok'], pending_out=0 if state == 'OK' else p['pending_out'])
        elif endpoint != 'peer/status':
            return 404, {'error': '없음'}
        return 200, copy.deepcopy(st)


@contextmanager
def fixture_server(fake):
    """실제 PC 서버와 같은 주소 배치(/pc.js·/screens/*·/web/*)로 화면 파일을 주고 /api/* 는 가상 응답."""
    types = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.mjs': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.woff2': 'font/woff2'}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def reply(self, status, data, content_type):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self, method):
            url = urlsplit(self.path)
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b''
            if url.path.startswith('/api/'):
                endpoint = url.path[5:]
                qs = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
                body = json.loads(raw) if raw else {}
                assert self.headers.get('X-DG-CSRF') == '1', endpoint
                with fake.lock:
                    fake.calls.append({'endpoint': endpoint, 'method': method, 'qs': qs, 'body': body})
                    failure = fake.fails.pop(endpoint, None)
                    status, out = failure or fake.answer(method, endpoint, qs, body)
                    gate = fake.holds.get((method, endpoint)) or fake.holds.get(endpoint)
                if gate:
                    gate.wait(20)
                return self.reply(status, json.dumps(out, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
            path = '/index.html' if url.path == '/' else url.path
            file = (ROOT / 'web' / path[5:]) if path.startswith('/web/') else (UI / path[1:])
            if method != 'GET' or '..' in path or not file.is_file() or file.suffix not in types:
                return self.reply(404, b'{}', 'application/json')
            return self.reply(200, file.read_bytes(), types[file.suffix])

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

    server = type('BurstServer', (http.server.ThreadingHTTPServer,), {'request_queue_size': 128, 'daemon_threads': True})(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}'
    finally:
        for gate in list(fake.holds.values()):
            gate.set()
        server.shutdown()
        server.server_close()
        thread.join()


def open_page(browser, url, fake, role, hash_):
    fake.role, fake.username = role, 'peer_' + role.lower()
    context = browser.new_context(viewport={'width': 1440, 'height': 1000}, service_workers='block', accept_downloads=True)
    context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=url)
    page = context.new_page()
    page.set_default_timeout(8000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(url + '/' + hash_)
    return context, page, errors


def toast(page, text):
    return page.locator('.toasts .toast', has_text=text)


def contract_checks():
    """화면이 가정한 서버 계약을 원본 글로 대조한다(서버 모듈을 import하지 않아 서버 작업 중에도 돈다)."""
    server = (ROOT / 'pc/dgpc/server.py').read_text(encoding='utf-8')
    screen = (UI / 'screens/peer_sync.js').read_text(encoding='utf-8')
    if '"peer/records"' not in server:
        print('  -- 서버에 peer 경로가 아직 없어 계약 대조를 건너뜀')
        return
    for method, path, roles in (('GET', 'peer/status', 'ADMIN'), ('POST', 'peer/config', 'ADMIN'), ('POST', 'peer/approve', 'ADMIN'), ('POST', 'peer/remove', 'ADMIN'),
                                ('POST', 'peer/sync', 'ADMIN'), ('GET', 'peer/records', 'DW.READ_ROLES'), ('GET', 'peer/record', 'DW.READ_ROLES')):
        ok(re.search(rf'@endpoint\("{method}", "{path}", {re.escape(roles)}\b', server), f'서버 경로 {method} {path} 권한 {roles}')
    read = re.search(r'^READ_ROLES = frozenset\(\{([^}]*)\}\)', (ROOT / 'pc/dgpc/dong_work.py').read_text(encoding='utf-8'), re.M)
    mine = re.search(r"const PEER_READ = new Set\(\[([^\]]*)\]\)", screen)
    ok(read and mine and set(re.findall(r'[A-Z]+', read.group(1))) == set(re.findall(r'[A-Z]+', mine.group(1))), '조회 역할이 서버 READ_ROLES와 같음(수거팀 제외)')
    service = (ROOT / 'pc/dgpc/peer_sync.py').read_text(encoding='utf-8')
    states = set(re.findall(r"state='([A-Z]+)'", service)) | set(re.findall(r'"(SYNCING|OK)"', service))
    shown = set(re.findall(r"(\w+): \['", re.search(r'const PEER_STATE = \{(.*?)\};', screen, re.S).group(1)))
    ok(states and states <= shown, f'서버 상태 값 {sorted(states)}을 화면이 모두 표시')
    transport = (ROOT / 'pc/dgpc/peer_transport.py').read_text(encoding='utf-8')
    ok('"127.0.0.0/8"' in transport and 'p[0] === 127' in screen and 'not 1 <= port <= 65535' in transport and 'n >= 1 && n <= 65535' in screen, '주소·포트 허용 범위가 서버와 같음')


def pure_checks(page):
    result = page.evaluate("""async (text) => {
      const P = await import('/screens/peer_sync.js');
      const bad = (value) => { try { P.parseCard(value); return ''; } catch (e) { return e.message; } };
      const card = JSON.parse(text);
      return {
        yes: ['10.0.0.1', '172.16.0.9', '172.31.255.254', '192.168.1.20', '127.0.0.2'].map(P.isPrivateIPv4),
        no: ['8.8.8.8', '172.32.0.1', '0.0.0.0', '192.169.1.1', '010.1.1.1', '10.1.1', '10.1.1.256', 'pc.example', '', null, '10.1.1.1 '].map(P.isPrivateIPv4),
        ports: [P.parsePort('8876'), P.parsePort(1), P.parsePort('0'), P.parsePort('65536'), P.parsePort('88.5'), P.parsePort('')],
        kept: JSON.stringify(P.parseCard(text)) === JSON.stringify(card),
        errors: [bad(''), bad('{'), bad('[]'), bad(JSON.stringify({...card, node_id: ''})), bad(JSON.stringify({...card, cert_pem: 'x'})), bad(JSON.stringify({...card, host: '8.8.8.8'})),
          bad(JSON.stringify({...card, port: '8876'})), bad(JSON.stringify({...card, issuer: undefined})), bad('x'.repeat(70000))],
        roles: ['ADMIN', 'INTAKE', 'LEAD', 'DONG', 'FIELD', null].map((r) => P.canReadPeer(r)),
      };
    }""", json.dumps(PEER_CARD, ensure_ascii=False))
    ok(all(result['yes'][:4]) and result['yes'][4], '사설 IPv4와 시험용 루프백 주소 허용')
    ok(not any(result['no'][:9]) and result['no'][10] is True, '공인 주소·0.0.0.0·앞자리 0·이름·빈 값 거부 (앞뒤 공백은 다듬어 허용)')
    ok(result['ports'] == [8876, 1, None, None, None, None], '포트 1~65535 정수만')
    ok(result['kept'], '연결카드 원문(issuer·그 밖의 칸)을 그대로 보존')
    ok(all(result['errors']), '빈 값·깨진 JSON·식별값/인증서/주소/포트/발급 정보 오류·너무 큰 카드 거부')
    ok(result['roles'] == [True, True, True, True, False, False], '조회 가능 역할: 관리자·접수·팀장·지정 동 (수거팀 제외)')


def admin_settings(browser, url, fake, shots):
    context, page, errors = open_page(browser, url, fake, 'ADMIN', '#/settings/peer')
    try:
        root = page.locator('[data-peer-sync]')
        save = root.get_by_role('button', name='저장', exact=True)
        expect(page.get_by_role('navigation', name='설정 묶음').get_by_role('link', name='PC 간 동기화', exact=True)).to_have_attribute('aria-current', 'page')
        expect(save).to_be_enabled()
        ok(page.title().startswith('설정'), '설정 탭 [PC 간 동기화] 열림')
        pure_checks(page)
        expect(root.get_by_text('아직 연결카드가 없습니다.', exact=False)).to_be_visible()
        expect(root.get_by_text('승인한 상대 PC가 없습니다.', exact=False)).to_be_visible()
        label, scope, host = page.get_by_label('이 PC의 표시 이름', exact=True), page.get_by_label('담당 범위', exact=True), page.get_by_label('기관망 주소 (IPv4)', exact=True)
        port, enabled = page.get_by_label('포트', exact=True), page.get_by_label('PC 간 동기화 사용', exact=True)
        expect(scope).to_have_accessible_description(re.compile('이 PC가 받을'))
        expect(page.get_by_label('공유 범위', exact=True)).to_have_accessible_description(re.compile('상대 PC의 담당 범위.*겹치는 동'))
        ok(port.input_value() == '8876' and scope.input_value() == '' and not enabled.is_checked(), '기본 포트 8876 · 담당 범위는 미리 고르지 않음 · 사용 꺼짐')

        # 입력 검사: 서버로 보내지 않는다
        save.click()
        expect(root.get_by_text('[PC 간 동기화 사용]을 선택해야 설정이 저장됩니다.', exact=True)).to_be_visible()
        enabled.check(); label.fill('가상 본청 PC'); save.click()
        expect(root.get_by_text('담당 범위를 직접 고르세요.', exact=True)).to_be_visible()
        expect(scope).to_have_attribute('aria-invalid', 'true'); expect(scope).to_be_focused()
        scope.select_option('*'); host.fill('8.8.8.8'); save.click()
        expect(host).to_have_attribute('aria-invalid', 'true')
        host.fill('10.20.30.40'); port.fill('70000'); save.click()
        expect(root.get_by_text('포트는 1~65535 사이의 숫자로 입력하세요.', exact=True)).to_be_visible()
        ok(not fake.posts('peer/config'), '사용 미선택·범위 미선택·공인 주소·잘못된 포트는 저장 요청 없음')

        # 본청(전체 동)은 확인란을 직접 선택해야 저장
        port.fill('8876'); save.click()
        dialog = page.get_by_role('dialog', name='PC 간 동기화 설정 변경', exact=True)
        expect(dialog).to_contain_text('10.20.30.40:8876에서 승인한 PC의 연결을 받기 시작합니다.')
        dialog.get_by_role('button', name='변경 저장', exact=True).click()
        expect(dialog.get_by_text('확인란을 선택해야 진행할 수 있습니다.', exact=True)).to_be_visible()
        ok(not fake.posts('peer/config'), '본청 지정은 확인란 없이는 저장하지 않음')
        dialog.get_by_label('이 PC를 본청(전체 동 담당)으로 지정하는 것을 확인했습니다.', exact=True).check()
        dialog.get_by_role('button', name='변경 저장', exact=True).click()
        expect(toast(page, 'PC 간 동기화 설정을 저장했습니다')).to_be_visible()
        ok(fake.posts('peer/config')[-1]['body'] == {'enabled': True, 'label': '가상 본청 PC', 'scope': '*', 'host': '10.20.30.40', 'port': 8876}, '설정 저장 본문(포트는 숫자)')
        expect(root.get_by_text('사용 중', exact=True)).to_be_visible()
        expect(root.locator(f'[data-node-id="{NODE_SELF}"]')).to_be_visible()

        # 연결카드 복사·내보내기: 서버가 준 카드 원문(issuer 포함)
        root.get_by_role('button', name='연결카드 복사', exact=True).click()
        expect(toast(page, '연결카드를 복사했습니다')).to_be_visible()
        ok(json.loads(page.evaluate('navigator.clipboard.readText()')) == fake.status['card'], '복사한 연결카드 = 서버 카드 원문(issuer 포함)')
        with page.expect_download() as download:
            root.get_by_role('button', name='파일로 내보내기', exact=True).click()
        saved = Path(download.value.path())
        ok(download.value.suggested_filename == 'PC연결카드-가상_본청_PC.json' and json.loads(saved.read_text(encoding='utf-8')) == fake.status['card'], '연결카드 파일 내보내기')
        ok('key' not in json.dumps(fake.status['card']).lower().replace('issuer', ''), '연결카드에 개인키 없음(가상 서버 기준)')

        # 중복 요청: 응답을 기다리는 동안 다시 눌러도 한 번만 보낸다
        before = len(fake.posts('peer/config'))
        label.fill('가상 본청 PC 2'); fake.hold('peer/config'); save.click()
        expect(save).to_be_disabled()
        page.evaluate("document.querySelector('[data-peer-sync] button.primary').click()")
        page.wait_for_timeout(150)
        fake.release('peer/config')
        expect(toast(page, 'PC 간 동기화 설정을 저장했습니다')).to_be_visible()
        ok(len(fake.posts('peer/config')) == before + 1, '저장 두 번 눌러도 요청 한 번')

        # 상대 승인: 형식 오류·자기 카드·범위 미선택은 보내지 않는다
        paste, approve = page.get_by_label('상대 연결카드', exact=True), root.get_by_role('button', name='승인하고 연결', exact=True)
        preview = root.locator('#peer-card-preview')
        approve.click()
        expect(root.get_by_text('상대 PC의 연결카드를 붙여 넣거나 파일을 고르세요.', exact=True)).to_be_visible()
        paste.fill('{"node_id": 1'); expect(preview).to_contain_text('연결카드 형식(JSON)이 아닙니다.')
        approve.click(); expect(root.get_by_text('연결카드를 확인하세요.', exact=True)).to_be_visible()
        paste.fill(json.dumps(fake.status['card'])); expect(preview).to_contain_text('이 PC의 연결카드입니다.')
        page.get_by_label('상대 PC 연결카드 파일', exact=True).set_input_files({'name': '가상1동.json', 'mimeType': 'application/json', 'buffer': json.dumps(PEER_CARD, ensure_ascii=False).encode()})
        expect(preview).to_contain_text('가상1동 PC · 10.20.30.51:8876')
        expect(page.get_by_label('상대 PC 표시 이름', exact=True)).to_have_value('가상1동 PC')
        share = page.get_by_label('공유 범위', exact=True)
        ok(share.input_value() == '', '공유 범위는 미리 고르지 않음(전체 동 포함)')
        note = '상대가 본청이면 [전체 동]을 공유하세요. 한 동만 공유하면 담당 동을 벗어난 접수'
        ok(note in share.locator('xpath=..').inner_text(), '본청에 한 동만 공유하면 보이지 않는 접수를 공유 범위 옆에서 알림')
        approve.click(); expect(root.get_by_text('이 상대와 공유할 범위를 직접 고르세요.', exact=True)).to_be_visible()
        ok(not fake.posts('peer/approve'), '카드 오류·자기 카드·범위 미선택은 승인 요청 없음')
        share.select_option('가상1동'); approve.click()
        dialog = page.get_by_role('dialog', name='상대 PC 승인', exact=True)
        expect(dialog.locator(f'[data-node-id="{NODE_A}"]')).to_be_visible()
        expect(dialog).to_contain_text('식별값이 같은지 확인')
        dialog.get_by_role('button', name='취소', exact=True).click()
        ok(not fake.posts('peer/approve'), '승인 확인을 취소하면 요청 없음')
        approve.click(); dialog.get_by_role('button', name='승인하고 연결', exact=True).click()
        row = root.locator(f'tr[data-peer-id="{NODE_A}"]')
        expect(row).to_contain_text('대기'); expect(row).to_contain_text('아직 없음'); expect(row).to_contain_text('가상1동'); expect(row).to_contain_text('3건')
        sent = fake.posts('peer/approve')[-1]['body']
        ok(sent == {'card': PEER_CARD, 'scope': '가상1동', 'label': '가상1동 PC'}, '승인 본문: 카드 원문 그대로 + 공유 범위 + 표시 이름')
        ok(paste.input_value() == '' and share.input_value() == '', '승인 뒤 입력 칸 비움')

        # 공유 범위를 전체 동으로: 권한 변경 확인 + 확인란
        paste.fill(json.dumps(PEER_CARD, ensure_ascii=False)); expect(preview).to_contain_text('이미 연결된 PC입니다 (현재 공유 범위: 가상1동)')
        share.select_option('*'); approve.click()
        dialog = page.get_by_role('dialog', name='상대 PC 공유 범위 변경', exact=True)
        expect(dialog).to_contain_text('가상1동 → 전체 동 (본청)'); expect(dialog).to_contain_text('받아 둔 접수 사본을 지우고')
        dialog.get_by_role('button', name='변경 승인', exact=True).click()
        expect(dialog.get_by_text('확인란을 선택해야 진행할 수 있습니다.', exact=True)).to_be_visible()
        dialog.get_by_label('이 PC에서 전체 동 공유를 허용합니다. 상대 PC는 담당 범위에 속하는 접수만 받습니다.', exact=True).check()
        dialog.get_by_role('button', name='변경 승인', exact=True).click()
        expect(row).to_contain_text('전체 동 (본청)')
        ok(len(fake.posts('peer/approve')) == 2 and fake.posts('peer/approve')[-1]['body']['scope'] == '*', '전체 동 공유는 확인란을 선택해야 승인')

        # 지금 동기화: 응답 전 다시 눌러도 한 번, 끝나면 상태·마지막 성공 시각·초점
        sync = row.get_by_role('button', name='가상1동 PC 지금 동기화', exact=True)
        fake.hold('peer/sync'); sync.click()
        expect(row.get_by_role('button', name='가상1동 PC 연결 해제', exact=True)).to_be_disabled()
        page.evaluate("document.querySelector('tr[data-peer-id] [data-act=sync]').click()")
        root.get_by_role('button', name='상태 새로 고침', exact=True).click()   # 진행 중 표를 다시 그려도 단추는 꺼진 채
        expect(toast(page, '상태를 새로 읽었습니다')).to_be_visible()
        expect(sync).to_be_disabled()
        fake.release('peer/sync')
        expect(row).to_contain_text('정상'); expect(row).to_contain_text('12. 07. 11:30'); expect(row).to_contain_text('없음')
        expect(sync).to_be_enabled(); expect(sync).to_be_focused()
        ok(len(fake.posts('peer/sync')) == 1 and fake.posts('peer/sync')[0]['body'] == {'node_id': NODE_A}, '지금 동기화 요청 한 번 · 정상·마지막 성공 시각 표시 · 초점 복원')
        fake.sync_state = ('WAITING', '상대 PC에 연결하지 못했습니다.')
        sync.click(); expect(row).to_contain_text('상대 PC에 연결하지 못했습니다.'); expect(row).to_contain_text('대기')
        ok(True, '연결 실패는 대기 상태와 서버 사유로 표시')
        fake.sync_state = ('UPDATE_REQUIRED', '상대 PC와 교환 버전이 다릅니다.')
        sync.click()
        expect(row).to_contain_text('업데이트 필요')
        ok('상대 PC와 교환 버전이 다릅니다.' in row.inner_text(), '상대 프로그램의 버전 불일치 상태와 사유 표시')

        # 저장하지 않은 입력은 상태를 다시 읽어도 남는다 / 수신 오류 알림
        label.fill('작성 중인 이름'); fake.status['listener_error'] = '포트 8876을 열지 못했습니다.'
        root.get_by_role('button', name='상태 새로 고침', exact=True).click()
        expect(root.get_by_role('alert').filter(has_text='포트 8876을 열지 못했습니다.')).to_be_visible()
        ok(label.input_value() == '작성 중인 이름', '상태 새로 고침이 저장 전 입력을 덮지 않음 · 수신 오류 알림')
        fake.status['listener_error'] = ''
        ok(not re.search(r'(null|undefined)', root.inner_text()), '설정 탭에 빈 값 글자(null·undefined) 없음')
        page.screenshot(path=str(shots / 'peer-settings.png'), full_page=True)

        # 탭 이동: 떠난 뒤 도착한 저장 응답은 새 화면에 알림·오류를 내지 않는다
        before = len(fake.posts('peer/config'))
        page.locator('.toasts .toast').evaluate_all('(nodes) => nodes.forEach((n) => n.remove())')
        fake.hold('peer/config'); save.click()
        expect(save).to_be_disabled()
        page.get_by_role('navigation', name='설정 묶음').get_by_role('link', name='기본', exact=True).click()
        expect(page.get_by_role('link', name='시작 설정 마법사 열기', exact=True)).to_be_visible()
        fake.release('peer/config'); page.wait_for_timeout(400)
        ok(len(fake.posts('peer/config')) == before + 1 and toast(page, 'PC 간 동기화').count() == 0 and page.get_by_role('dialog').count() == 0, '탭 이동 뒤 늦은 응답은 새 탭에 알림을 띄우지 않음')
        page.get_by_role('navigation', name='설정 묶음').get_by_role('link', name='PC 간 동기화', exact=True).click()
        expect(page.get_by_label('이 PC의 표시 이름', exact=True)).to_have_value('작성 중인 이름')   # 떠나기 전 저장은 서버에 반영됨
        root, row = page.locator('[data-peer-sync]'), page.locator(f'tr[data-peer-id="{NODE_A}"]')

        # 연결 해제: 확인(취소 가능) 뒤 한 번
        remove = row.get_by_role('button', name='가상1동 PC 연결 해제', exact=True)
        remove.click()
        dialog = page.get_by_role('dialog', name='연결 해제', exact=True)
        expect(dialog).to_contain_text('접수 사본과 업무 요청을 지웁니다')
        dialog.get_by_role('button', name='취소', exact=True).click()
        expect(row).to_be_visible(); expect(remove).to_be_enabled()
        ok(not fake.posts('peer/remove'), '연결 해제 확인을 취소하면 요청 없음')
        # 그 PC의 사본이 마지막이면 접수 목록을 보고 확인란을 선택해야 해제한다
        fake.lost = {'count': 2, 'waiting': ['가상1동 PC'], 'items': [
            {'receipt_no': 'DG-20261207-0051', 'planned_date': TODAY, 'status': 'DONE', 'paid_total': 7000, 'only': True, 'source': '가상1동 PC'},
            {'receipt_no': 'DG-20261207-0023', 'planned_date': None, 'status': 'PARTIAL', 'paid_total': 0, 'only': False, 'source': '가상1동 PC'}]}
        remove.click(); dialog.get_by_role('button', name='연결 해제', exact=True).click()
        last = page.get_by_role('dialog', name='가상1동 PC 연결 해제', exact=True)
        for text in ('더 볼 수 없는 접수 2건', '원본 PC에 다시 적기 전에는 진행하지 마세요', 'DG-20261207-0051', '7,000원', '수거 완료', '더 오래된 내용', '지금 연결되지 않는 PC · 가상1동 PC'):
            expect(last).to_contain_text(text)
        expect(last.get_by_role('link', name='다른 PC 접수', exact=True)).to_have_attribute('href', '#/peer')
        page.screenshot(path=str(shots / 'peer-remove-last-copies.png'))
        go_on = last.get_by_role('button', name='사본을 지우고 연결 해제', exact=True)
        go_on.click(); expect(last.get_by_text('확인란을 선택해야 진행할 수 있습니다.', exact=True)).to_be_visible()
        last.get_by_role('button', name='취소', exact=True).click()
        expect(row).to_be_visible(); expect(remove).to_be_enabled()
        ok([c['body'] for c in fake.posts('peer/remove')] == [{'node_id': NODE_A}], '마지막 사본 목록에서 취소하면 해제하지 않음')
        remove.click(); dialog.get_by_role('button', name='연결 해제', exact=True).click()
        last.get_by_label('위 접수 2건이 원본 PC에 있는 것을 확인했습니다.', exact=True).check(); go_on.click()
        expect(row).to_have_count(0); expect(toast(page, '가상1동 PC 연결을 해제했습니다')).to_be_visible()
        ok([c['body'] for c in fake.posts('peer/remove')] == [{'node_id': NODE_A}, {'node_id': NODE_A}, {'node_id': NODE_A, 'confirm_lost': 2}], '목록에서 본 건수를 함께 보내 해제')
        fake.lost = {**fake.lost, 'count': 1, 'items': fake.lost['items'][:1]}

        # 사용 중지: 사본 삭제를 알리고 확인
        page.get_by_label('PC 간 동기화 사용', exact=True).uncheck()
        root.get_by_role('button', name='저장', exact=True).click()
        dialog = page.get_by_role('dialog', name='PC 간 동기화 설정 변경', exact=True)
        expect(dialog).to_contain_text('받아 둔 다른 PC 접수 사본과 업무 요청을 지웁니다')
        dialog.get_by_role('button', name='변경 저장', exact=True).click()
        last = page.get_by_role('dialog', name='PC 간 동기화 중지', exact=True)
        last.get_by_label('위 접수 1건이 원본 PC에 있는 것을 확인했습니다.', exact=True).check()
        last.get_by_role('button', name='사본을 지우고 중지', exact=True).click()
        fake.lost = None
        expect(root.get_by_text('아직 연결카드가 없습니다.', exact=False)).to_be_visible()
        ok(fake.posts('peer/config')[-1]['body']['enabled'] is False and not fake.status['enabled'], '사용 중지 저장')
        root.get_by_role('button', name='승인하고 연결', exact=True).click()
        expect(root.get_by_text('먼저 위에서 이 PC의 동기화를 사용으로 저장하세요.', exact=True)).to_be_visible()

        # 상태를 못 읽으면 안내와 다시 시도, 서버가 거절(403)하면 서버 안내 그대로
        fake.fails['peer/status'] = (500, {'error': '가상 서버 오류'})
        page.goto(url + '/#/settings/basic'); page.goto(url + '/#/settings/peer')
        root = page.locator('[data-peer-sync]')
        expect(root.get_by_role('alert').filter(has_text='PC 간 동기화 상태를 불러오지 못했습니다: 가상 서버 오류')).to_be_visible()
        expect(root.get_by_role('button', name='저장', exact=True)).to_be_disabled()
        root.get_by_role('button', name='다시 시도', exact=True).click()
        expect(root.get_by_role('button', name='저장', exact=True)).to_be_enabled()
        fake.fails['peer/status'] = (403, {'error': '이 업무 PC에서 로그인한 운영 관리자만 연결 설정을 바꿀 수 있습니다.'})
        page.goto(url + '/#/settings/basic'); page.goto(url + '/#/settings/peer')
        expect(page.locator('[data-peer-sync]').get_by_role('alert')).to_have_text('이 업무 PC에서 로그인한 운영 관리자만 연결 설정을 바꿀 수 있습니다.')
        ok(not errors, f'설정 탭 화면 오류 없음 {errors}')
    finally:
        context.close()


def records_screen(browser, url, fake, shots):
    context, page, errors = open_page(browser, url, fake, 'ADMIN', '#/requests')
    try:
        page.get_by_role('button', name='다른 PC 접수', exact=True).click()
        expect(page.get_by_role('heading', name='다른 PC 접수', exact=True, level=1)).to_be_visible()
        ok(page.url.endswith('#/peer'), '접수 목록 → [다른 PC 접수]')
        expect(page.locator('nav.side a[data-k="requests"]')).to_have_attribute('aria-current', 'page')
        expect(page.get_by_role('navigation', name='현재 위치')).to_contain_text('다른 PC 접수')
        expect(page.get_by_role('note')).to_contain_text('수정·취소·수납은 원본 PC에서 처리합니다.')
        table = page.locator('main table.grid')
        expect(table.locator('tbody tr')).to_have_count(2)
        first = table.locator('tbody tr', has_text='DG-20261207-0001')
        expect(first).to_contain_text('가상1동 PC'); expect(first).to_contain_text('3,000원'); expect(first).to_contain_text('010-1234-0001')
        second = table.locator('tbody tr', has_text='DG-20261207-0002')
        expect(second).to_contain_text('금액 확인 대기'); expect(second).to_contain_text('원본 중복 확인 필요')
        ok(first.get_by_text('원본 중복 확인 필요').count() == 0, '목록: 원본이 겹친 접수에만 [원본 중복 확인 필요]')
        ok(page.locator('main .gridbar .cnt').inner_text() == '총 2건' and not re.search(r'(null|undefined)', page.locator('main').inner_text()), '목록: 원본 PC·접수번호·금액·건수 표시 · 빈 값 글자 없음')
        page.screenshot(path=str(shots / 'peer-records.png'), full_page=True)

        # 조회 조건: 검색어·행정동(이름)을 서버로
        q, dong = page.get_by_label('검색어', exact=True), page.get_by_label('행정동', exact=True)
        q.fill('주민2'); q.press('Enter')
        expect(table.locator('tbody tr')).to_have_count(1)
        ok(fake.gets('peer/records')[-1]['qs'] == {'q': '주민2', 'dong': '', 'offset': '0'}, '검색어 조회는 첫 페이지부터')
        dong.select_option('가상1동')
        expect(page.get_by_text('조건에 맞는 다른 PC 접수가 없습니다.', exact=False)).to_be_visible()
        ok(fake.gets('peer/records')[-1]['qs'] == {'q': '주민2', 'dong': '가상1동', 'offset': '0'}, '행정동은 이름으로 조회')
        page.get_by_role('button', name='조건 지우기', exact=True).click()
        expect(table.locator('tbody tr')).to_have_count(2)

        # 상세: 조회 전용 — 원본 PC 안내, 품목, 수정 수단 없음
        first.get_by_role('link', name='DG-20261207-0001', exact=True).click()
        expect(page.get_by_role('heading', name='다른 PC 접수 상세', exact=True, level=1)).to_be_visible()
        expect(page.get_by_role('note')).to_have_text('이 접수의 원본은 가상1동 PC에 있습니다. 수정·취소·수납은 원본 PC에서 처리합니다.')
        main = page.locator('main')
        for text in ('가상 주민1', '010-1234-0001', '가상로 1', 'L-0001', '가상 수거팀', '미납', '가상 의자', '2개', '1개', '금액 확인 대기'):
            expect(main.get_by_text(text, exact=True).first).to_be_visible()
        ok(fake.gets('peer/record')[-1]['qs'] == {'peer_id': NODE_A, 'id': 'r1'}, '상세 조회 인자 peer_id·id')
        expect(main.get_by_role('button', name='변경 요청 작성')).to_be_visible()
        ok(main.locator('input, textarea, select').count() == 0 and main.get_by_role('button').all_inner_texts() == ['다른 PC 접수 목록으로', '변경 요청 작성'], '상세는 사본을 직접 편집하지 않고 원본 PC에 변경 요청')
        ok(main.locator('[data-origin-conflict]').count() == 0 and not re.search(r'(null|undefined)', main.inner_text()), '상세: 겹치지 않은 접수에는 원본 중복 안내 없음 · 빈 값 글자 없음')
        page.screenshot(path=str(shots / 'peer-record.png'), full_page=True)
        page.goto(url + '/#/peer/' + 'c3' * 32 + ',r2')
        expect(main.locator('[data-origin-conflict]')).to_contain_text('원본 중복 확인 필요')
        expect(main.locator('[data-origin-conflict]')).to_contain_text('변경 요청을 보낼 수 없습니다')
        ok(main.get_by_role('button').all_inner_texts() == ['다른 PC 접수 목록으로'], '상세: 원본이 겹친 접수는 안내만 있고 변경 요청 수단 없음')
        # 원본 중복 정리(운영 관리자): 정리 불가 → 가능(사유 필수·확인) → 정리됨
        retire = main.locator('[data-peer-retire]')
        expect(retire).to_have_attribute('data-peer-retire', 'blocked'); expect(retire).to_contain_text('이 PC의 접수가 아직 취소되지 않았습니다.')
        fake.retirement = {**fake.retirement, 'eligible': True, 'reason': ''}
        page.reload()
        expect(retire).to_have_attribute('data-peer-retire', 'eligible')
        retire.get_by_role('button', name='이 PC 사본 정리', exact=True).click()
        expect(retire.get_by_text('정리 사유를 입력하세요.', exact=True)).to_be_visible()
        page.get_by_label('정리 사유 (필수)', exact=True).fill('가상 중복 확인')
        retire.get_by_role('button', name='이 PC 사본 정리', exact=True).click()
        expect(retire.get_by_text('보존할 원본 PC를 선택하세요.', exact=True)).to_be_visible()
        retire.get_by_label('보존할 원본 PC', exact=True).select_option('c3' * 32)
        retire.get_by_role('button', name='이 PC 사본 정리', exact=True).click()
        dialog = page.get_by_role('dialog', name='이 PC의 중복 사본 정리', exact=True)
        dialog.get_by_role('button', name='취소', exact=True).click()
        ok(not fake.posts('peer/retire'), '중복 정리: 사유 없거나 확인을 취소하면 요청 없음')
        retire.get_by_role('button', name='이 PC 사본 정리', exact=True).click()
        dialog.get_by_role('button', name='이 PC 사본 정리', exact=True).click()
        expect(retire).to_have_attribute('data-peer-retire', 'done'); expect(retire).to_contain_text('가상 중복 확인')
        ok([c['body'] for c in fake.posts('peer/retire')] == [{'id': 'r2', 'keep_peer': 'c3' * 32, 'reason': '가상 중복 확인'}], '중복 정리: POST peer/retire {id, keep_peer, reason} 한 번 뒤 상세 새로 고침')
        page.get_by_role('button', name='다른 PC 접수 목록으로', exact=True).click()
        expect(page.get_by_role('heading', name='다른 PC 접수', exact=True, level=1)).to_be_visible()
        expect(page.get_by_label('검색어', exact=True)).to_have_value('')

        # 볼 수 없는 접수: 서버 안내 그대로, 다시 시도 없음
        page.goto(url + '/#/peer/' + NODE_A + ',none')
        expect(page.get_by_role('alert')).to_have_text('현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.')
        page.goto(url + '/#/peer/broken')
        expect(page.get_by_role('alert')).to_have_text('주소가 올바르지 않습니다. 목록에서 다시 열어 주세요.')

        # 실패·다시 시도, 떠난 뒤 도착한 응답
        fake.fails['peer/records'] = (500, {'error': '가상 서버 오류'})
        page.goto(url + '/#/peer')
        expect(page.get_by_role('alert')).to_contain_text('불러오지 못했습니다: 가상 서버 오류')
        page.get_by_role('button', name='다시 시도', exact=True).click()
        expect(page.locator('main table.grid tbody tr')).to_have_count(2)
        fake.hold('peer/records'); page.get_by_role('button', name='조회', exact=True).click()
        page.get_by_role('button', name='접수 목록으로', exact=True).click()
        expect(page.get_by_role('heading', name='접수', exact=True, level=1)).to_be_visible()
        fake.release('peer/records'); page.wait_for_timeout(300)
        ok(page.get_by_role('heading', name='접수', exact=True, level=1).is_visible() and page.locator('.toasts .toast.bad').count() == 0, '화면을 옮긴 뒤 늦은 목록 응답은 새 화면을 건드리지 않음')

        # 205건 중 200건 / 5건. 서버의 다음 위치와 상세 복귀, 조건 변경은 첫 페이지.
        keep = fake.records
        fake.records = [record(n, '가상1동') for n in range(1, 206)]
        page.goto(url + '/#/peer')
        expect(table.locator('tbody tr')).to_have_count(200)
        page.get_by_role('button', name='다음 200건').click()
        expect(table.locator('tbody tr')).to_have_count(5)
        ok(fake.gets('peer/records')[-1]['qs']['offset'] == '200' and '201–205' in page.locator('main .gridbar .cnt').inner_text(), '두 번째 페이지 범위와 실제 끝 번호')
        table.get_by_role('link', name='DG-20261207-0201').click()
        expect(page.get_by_text('가상 주민201', exact=True)).to_be_visible()
        page.get_by_role('button', name='다른 PC 접수 목록으로').click()
        expect(table.locator('tbody tr')).to_have_count(5)
        page.get_by_role('button', name='이전 200건').click()
        expect(table.locator('tbody tr')).to_have_count(200)
        page.get_by_role('button', name='다음 200건').click()
        expect(table.locator('tbody tr')).to_have_count(5)
        q.fill('0204'); q.press('Enter')
        expect(table.locator('tbody tr')).to_have_count(1)
        ok(fake.gets('peer/records')[-1]['qs'] == {'q': '0204', 'dong': '', 'offset': '0'}, '상세 복귀·이전 페이지·조건 변경 후 첫 페이지')
        q.fill('')
        fake.records = []
        page.get_by_role('button', name='조회', exact=True).click()
        expect(page.get_by_text('다른 PC에서 받은 접수가 없습니다.', exact=False)).to_be_visible()
        expect(page.get_by_role('link', name='설정 → PC 간 동기화', exact=True)).to_have_attribute('href', '#/settings/peer')
        fake.records = keep
        ok(not errors, f'관리자 조회 화면 오류 없음 {errors}')
    finally:
        context.close()


def role_checks(browser, url, fake):
    # 지정 동: 동별 관리에서 들어가고, 담당 동만
    admin_reads = len(fake.gets('peer/status'))
    context, page, errors = open_page(browser, url, fake, 'DONG', '')
    try:
        expect(page.get_by_role('heading', name='동별 관리', exact=True, level=1)).to_be_visible()
        page.get_by_role('button', name='다른 PC 접수', exact=True).click()
        expect(page.get_by_role('heading', name='다른 PC 접수', exact=True, level=1)).to_be_visible()
        ok(page.url.endswith('#/peer'), '지정 동: 동별 관리 → [다른 PC 접수] (기본 화면으로 되돌리지 않음)')
        expect(page.locator('nav.side a[data-k="dongs"]')).to_have_attribute('aria-current', 'page')
        expect(page.get_by_role('note')).to_contain_text('지정된 담당 동의 접수만 보입니다.')
        ok(page.get_by_label('행정동', exact=True).locator('option').all_inner_texts() == ['담당 동 전체', '가상1동'], '지정 동: 행정동 조건은 담당 동만')
        rows = page.locator('main table.grid tbody tr')
        expect(rows).to_have_count(1); expect(rows).to_contain_text('가상1동')
        ok(page.get_by_role('link', name='설정 → PC 간 동기화').count() == 0 and len(fake.gets('peer/status')) == admin_reads, '지정 동: 설정 연결·상태 조회 없음')
        page.goto(url + '/#/peer/' + 'c3' * 32 + ',r2')
        expect(page.get_by_role('alert')).to_have_text('현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.')
        ok(page.locator('main').get_by_text('가상 주민2').count() == 0 and page.locator('[data-peer-retire]').count() == 0, '지정 동: 담당 밖 접수·중복 정리 안내는 표시하지 않음')
        page.goto(url + '/#/peer')
        fake.records, keep = [], fake.records
        page.get_by_role('button', name='조회', exact=True).click()
        expect(page.get_by_text('연결 상태는 관리자에게 확인하세요.', exact=False)).to_be_visible()
        fake.records = keep
        page.get_by_role('button', name='동별 관리로', exact=True).click()
        expect(page.get_by_role('heading', name='동별 관리', exact=True, level=1)).to_be_visible()
        page.goto(url + '/#/settings/peer')
        expect(page.get_by_role('heading', name='동별 관리', exact=True, level=1)).to_be_visible()
        ok(len(fake.gets('peer/status')) == admin_reads and not errors, f'지정 동: 설정 탭은 열리지 않음 · 화면 오류 없음 {errors}')
    finally:
        context.close()
    # 수거팀: 진입 단추 없음, 주소를 직접 넣어도 조회하지 않음
    before = len(fake.gets('peer/records'))
    context, page, errors = open_page(browser, url, fake, 'FIELD', '#/requests')
    try:
        expect(page.get_by_role('heading', name='접수', exact=True, level=1)).to_be_visible()
        ok(page.get_by_role('button', name='다른 PC 접수').count() == 0, '수거팀: 접수 목록에 [다른 PC 접수] 없음')
        page.goto(url + '/#/peer')
        expect(page.get_by_text('이 계정은 다른 PC 접수를 조회할 수 없습니다.', exact=True)).to_be_visible()
        page.wait_for_timeout(200)
        ok(len(fake.gets('peer/records')) == before and not errors, f'수거팀: 조회 요청을 보내지 않음 {errors}')
    finally:
        context.close()
    # 접수 담당·팀장: 볼 수 있고, 관리자 설정 연결은 없음
    for role in ('INTAKE', 'LEAD'):
        context, page, errors = open_page(browser, url, fake, role, '#/requests')
        try:
            page.get_by_role('button', name='다른 PC 접수', exact=True).click()
            expect(page.locator('main table.grid tbody tr')).to_have_count(2)
            ok(page.locator('main a[href="#/settings/peer"]').count() == 0 and not errors, f'{ROLE_LABEL[role]}: 다른 PC 접수 조회 {errors}')
            todo = page.evaluate("""async (items) => (await import('/screens/home.js')).pendingTodos({ items }).map((x) => [x.key, x.text, x.href])""",
                                 [{'key': 'reclose_days', 'count': 2, 'oldest': '2026-10-03'}, {'key': 'peer_requests', 'count': 1, 'oldest': TODAY}])
            asked = [['peer_requests', f'다른 PC에서 받은 업무 요청 1건 · 가장 오래된 {int(TODAY[5:7])}/{int(TODAY[8:])}', '#/peer/inbox']] if role == 'INTAKE' else []
            ok(todo == [['reclose_days', '마감 뒤 바뀌어 다시 마감할 날 2일 · 가장 오래된 10/3', '#/close?date=2026-10-03']] + asked,
               f'{ROLE_LABEL[role]}: 처리할 일에 다시 마감할 날, 처리할 수 있는 역할에만 받은 요청 {todo}')
            if role == 'INTAKE':
                page.goto(url + '/#/request/new')
                page.get_by_label('연락처', exact=True).fill('01000000001')
                page.get_by_label('연락처', exact=True).press('Tab')
                expect(page.get_by_text('비슷한 미완료 접수 1건', exact=False)).to_be_visible()
                other = page.locator('.notice', has_text='다른 PC(가상2동 PC)에 같은 연락처나 주소의 접수가 1건 있습니다')
                expect(other).to_be_visible()
                ok(other.get_by_role('link', name='R1-20261207-0002').get_attribute('href') == '#/peer/' + 'c3' * 32 + ',r2' and not errors,
                   f'새 접수: 다른 PC에 있는 같은 주민의 접수를 PC 이름과 함께 알림 {errors}')
        finally:
            context.close()


def own_receipts_note(browser):
    """동기화를 쓰는 PC의 일지·월보·통계는 이 PC가 받은 접수만 센다는 안내. 쓰지 않는 PC에는 없다."""
    for enabled in (True, False):
        fake = FakeApi()
        fake.status['enabled'] = enabled
        with fixture_server(fake) as url:
            context, page, errors = open_page(browser, url, fake, 'LEAD', '#/reports')
            try:
                for route, title in (('reports', '업무 보고서'), ('stats', '통계·보고서')):
                    page.goto(url + '/#/' + route)
                    expect(page.get_by_role('heading', name=title, exact=True, level=1)).to_be_visible()
                    note = page.get_by_text('이 PC가 받은 접수만 집계합니다. 다른 PC 실적은 일일 마감 화면에서 확인하세요.', exact=True)
                    expect(note).to_have_count(1 if enabled else 0)
                ok(route == 'stats' and not [e for e in errors if 'stats' in str(e)], f'일지·월보·통계: 동기화 {"사용" if enabled else "안 씀"} PC에 이 PC 접수만 센다는 안내 {"있음" if enabled else "없음"}')
            finally:
                context.close()


def local_setup(browser):
    fake = FakeApi()
    wired = {'host': '10.20.30.40', 'interface': '가상 유선'}
    wifi = {'host': '192.168.1.44', 'interface': '가상 무선'}
    fake.addresses = [wired]
    with fixture_server(fake) as url:
        context, page, errors = open_page(browser, url, fake, 'ADMIN', '#/settings/peer')
        try:
            scope = page.get_by_label('담당 범위', exact=True)
            host = page.get_by_label('기관망 주소 (IPv4)', exact=True)
            name = page.get_by_label('이 PC의 표시 이름', exact=True)
            port = page.get_by_label('포트', exact=True)
            options = page.get_by_label('사용할 기관망', exact=True)
            details = page.locator('details').filter(has=page.get_by_text('연결 정보 변경', exact=True))
            expect(host).to_have_value(wired['host'])
            expect(page.get_by_role('region', name='확인번호로 PC 연결')).to_have_count(0)
            assert not fake.gets('peer/pair')
            expect(scope).to_have_value('')
            expect(name).to_have_value('')
            expect(options).to_be_hidden()
            scope.select_option('*')
            expect(name).to_have_value('본청 PC')
            scope.select_option('가상1동')
            expect(name).to_have_value('가상1동 PC')
            expect(port).to_have_value('8876')
            assert not fake.posts('peer/config')
            page.get_by_label('PC 간 동기화 사용', exact=True).check()
            page.get_by_role('button', name='저장', exact=True).click()
            dialog = page.get_by_role('dialog', name='PC 간 동기화 설정 변경')
            dialog.get_by_role('button', name='변경 저장', exact=True).click()
            expect(page.get_by_text('사용 중', exact=True)).to_be_visible()
            assert fake.posts('peer/config')[-1]['body'] == {'enabled': True, 'host': wired['host'],
                        'port': 8876, 'scope': '가상1동', 'label': '가상1동 PC'}
            ok(True, '한 기관망이면 담당 동만 고른 뒤 사용으로 저장 · 본청/동 표시 이름 자동')

            fake.status.update(enabled=False, host='10.6.3.8', port=18450, label='원래 접수 창구', scope='가상2동')
            fake.addresses = [wifi]
            page.reload()
            expect(name).to_have_value('원래 접수 창구')
            expect(host).to_have_value('10.6.3.8')
            expect(port).to_have_value('18450')
            scope.select_option('가상1동')
            expect(name).to_have_value('원래 접수 창구')
            ok(True, '이미 저장한 이름·포트·주소 보존')

            fake.status.update(host='', port=8876, label='', scope='', card=None)
            fake.addresses = [wired, wifi]
            page.reload()
            expect(options).to_be_visible()
            expect(options).to_have_value('')
            expect(host).to_have_value('')
            scope.select_option('가상2동')
            options.select_option(wifi['host'])
            expect(host).to_have_value(wifi['host'])
            expect(name).to_have_value('가상2동 PC')
            ok(True, '두 기관망은 자동 선택하지 않고 직접 고른 주소 적용')

            fake.addresses = [wired]
            fake.hold('peer/local-addresses')
            before = len(fake.gets('peer/local-addresses'))
            page.reload()
            expect(scope.locator('option', has_text='가상1동')).to_have_count(1)
            deadline = time.monotonic() + 4
            while len(fake.gets('peer/local-addresses')) == before and time.monotonic() < deadline:
                page.wait_for_timeout(30)
            assert len(fake.gets('peer/local-addresses')) > before
            details.locator('summary').click()
            name.fill('직접 지은 이름')
            host.fill('10.88.1.20')
            scope.select_option('가상1동')
            with page.expect_response(lambda resp: '/api/peer/local-addresses' in resp.url):
                fake.release('peer/local-addresses')
            page.get_by_role('button', name='상태 새로 고침').click()
            expect(page.get_by_text('상태를 새로 읽었습니다', exact=True)).to_be_visible()
            expect(name).to_have_value('직접 지은 이름')
            expect(host).to_have_value('10.88.1.20')
            ok(True, '늦은 자동 조회와 상태 갱신이 직접 입력을 보존')
            assert not errors, errors
        finally:
            context.close()


def introduction_settings(browser):
    fake = FakeApi()
    second = 'c3' * 32
    candidate = {**PEER_CARD, 'node_id': 'd4' * 32, 'label': '가상 새 지점'}
    peers = [{'node_id': node, 'label': label, 'host': '127.0.0.1', 'port': 12000 + index,
              'scope': '가상1동', 'state': 'OK', 'can_introduce': True, 'last_ok': TODAY, 'pending_out': 0}
             for index, (node, label) in enumerate(((NODE_A, '가상 동쪽'), (second, '가상 서쪽')))]
    peers.append({**peers[0], 'node_id': 'e5' * 32, 'label': '가상 구버전', 'can_introduce': False, 'intro_supported': 0})
    fake.status.update(enabled=True, card={**PEER_CARD, 'node_id': NODE_SELF}, label='가상 본청', scope='*',
                       host='127.0.0.1', peers=peers, introduction_pairs=[], introductions=[{'via': NODE_A, 'card': candidate}])
    with fixture_server(fake) as url:
        context, page, errors = open_page(browser, url, fake, 'ADMIN', '#/settings/peer')
        try:
            first = page.get_by_label('첫 번째 지점', exact=True)
            other = page.get_by_label('두 번째 지점', exact=True)
            send = page.get_by_role('button', name='두 지점 소개', exact=True)
            expect(first).to_be_visible()
            expect(send).to_be_disabled()
            turn_on = page.get_by_role('button', name='자동 소개 켜기', exact=True)
            turn_on.click()
            auto_dialog = page.get_by_role('dialog', name='지점 자동 소개')
            expect(auto_dialog).to_contain_text('공개 연결카드')
            auto_dialog.get_by_role('button', name='취소', exact=True).click()
            assert not fake.posts('peer/auto-introduce')
            turn_on.click()
            auto_dialog.get_by_role('button', name='자동 소개 켜기', exact=True).click()
            off = page.get_by_role('button', name='자동 소개 끄기', exact=True)
            expect(off).to_be_visible()
            assert fake.posts('peer/auto-introduce')[-1]['body'] == {'enabled': True}
            first.select_option(NODE_A)
            other.select_option(second)
            exclude = page.get_by_role('button', name='두 지점 자동 소개 제외', exact=True)
            exclude.click()
            expect(exclude).to_be_disabled()
            expect(page.get_by_text('자동 소개에서 제외한 지점 쌍', exact=False)).to_contain_text('가상 동쪽')
            assert not fake.posts('peer/approve')
            send.click()
            undo_manual = page.get_by_role('button', name='가상 동쪽 · 가상 서쪽 소개 철회')
            expect(undo_manual).to_be_visible()
            off.click()
            auto_dialog.get_by_role('button', name='자동 소개 끄기', exact=True).click()
            expect(turn_on).to_be_visible()
            expect(undo_manual).to_be_visible()
            undo_manual.click()
            expect(undo_manual).to_have_count(0)
            other.select_option('')
            ok(True, '자동 소개는 관리자가 확인한 뒤 켜고 끌 수 있음')
            ok(True, '두 지점만 자동 소개에서 제외하거나 다시 소개하며, 직접 등록한 소개는 자동 소개를 꺼도 유지')
            expect(page.get_by_text('지점 소개를 사용하려면 업데이트 후 동기화하세요 · 가상 구버전')).to_be_visible()
            expect(first.locator('option', has_text='가상 구버전')).to_have_count(0)
            first.select_option(NODE_A)
            expect(send).to_be_disabled()
            other.select_option(second)
            send.click()
            undo = page.get_by_role('button', name='가상 동쪽 · 가상 서쪽 소개 철회')
            expect(undo).to_be_visible()
            assert fake.posts('peer/introduce')[-1]['body'] == {'first': NODE_A, 'second': second}
            undo.click()
            expect(undo).to_have_count(0)
            paste = page.get_by_label('상대 연결카드', exact=True)
            label = page.get_by_label('상대 PC 표시 이름', exact=True)
            scope = page.get_by_label('공유 범위', exact=True)
            manual_card = json.dumps(PEER_CARD, ensure_ascii=False)
            paste.fill(manual_card)
            label.fill('입력 중인 상대 이름')
            scope.select_option('가상1동')
            review = page.get_by_role('button', name='가상 새 지점 연결 검토')
            review.click()
            expect(scope).to_be_focused()
            expect(scope).to_have_value('')
            page.get_by_role('button', name='검토 닫기').click()
            expect(paste).to_have_value(manual_card)
            expect(label).to_have_value('입력 중인 상대 이름')
            expect(scope).to_have_value('가상1동')
            review.click()
            assert not fake.posts('peer/approve')
            scope.select_option('가상1동')
            page.get_by_role('button', name='승인하고 연결', exact=True).click()
            dialog = page.get_by_role('dialog')
            expect(dialog).to_contain_text('가상 동쪽')
            dialog.get_by_role('button', name='승인하고 연결', exact=True).click()
            expect(review).to_have_count(0)
            expect(paste).to_have_value(manual_card)
            expect(label).to_have_value('입력 중인 상대 이름')
            expect(scope).to_have_value('가상1동')
            assert fake.posts('peer/approve')[-1]['body']['via'] == NODE_A
            assert fake.posts('peer/approve')[-1]['body']['scope'] == '가상1동'
            assert not errors, errors
            ok(True, '두 지점 소개·철회 · 받은 소개와 공유 범위를 확인하고 직접 승인')
        finally:
            context.close()


def number_pairing(browser):
    hq, branch = FakeApi(), FakeApi()
    for fake, name, address, local_scope in ((hq, '가상 본청', '10.20.30.40', '*'),
                                             (branch, '가상 동', '10.20.30.51', '가상1동')):
        fake.status.update(enabled=True, label=name, scope=local_scope, host=address, port=8876,
                           card={**PEER_CARD, 'host': address, 'label': name, 'node_id': NODE_SELF})
    with fixture_server(hq) as hq_url, fixture_server(branch) as branch_url:
        ctx_hq, home, home_errors = open_page(browser, hq_url, hq, 'ADMIN', '#/settings/peer')
        ctx_branch, desk, desk_errors = open_page(browser, branch_url, branch, 'ADMIN', '#/settings/peer')
        try:
            def control(page):
                return page.get_by_role('region', name='확인번호로 PC 연결', exact=True)

            receiver, sender = control(home), control(desk)
            expect(receiver).to_be_visible(timeout=2500)
            listen = receiver.get_by_role('button', name='연결 요청 받기', exact=True)
            target = sender.get_by_label('상대 PC 기관망 주소', exact=True)
            send = sender.get_by_role('button', name='연결 요청 보내기', exact=True)
            expect(receiver).to_contain_text('10.20.30.40:8876')
            expect(listen).to_be_enabled()
            expect(send).to_be_visible()
            target.fill('8.8.8.8')
            send.click()
            expect(target).to_have_attribute('aria-invalid', 'true')
            assert not branch.posts('peer/pair')
            target.fill('10.20.30.40:70000')
            send.click()
            expect(target).to_be_focused()
            assert not branch.posts('peer/pair')
            listen.click()
            expect(receiver.get_by_role('button', name='연결 요청 취소', exact=True)).to_be_visible()
            assert hq.posts('peer/pair')[-1]['body'] == {'action': 'listen'}
            target.fill('10.20.30.40:18876')
            send.click()
            expect(sender.get_by_role('button', name='연결 요청 취소', exact=True)).to_be_visible()
            assert branch.posts('peer/pair')[-1]['body'] == {'action': 'connect', 'host': '10.20.30.40', 'port': 18876}

            for fake, other in ((hq, branch), (branch, hq)):
                fake.pair = {**fake.pair, 'state': 'compare', 'code': '013579',
                             'peer_label': other.status['label'], 'peer_host': other.status['host']}
            for region, fake, other in ((receiver, hq, branch), (sender, branch, hq)):
                expect(region.get_by_text('013 579', exact=True)).to_be_visible()
                expect(region).to_contain_text(other.status['label'])
                expect(region.get_by_label('상대에게 공유할 행정동', exact=True)).to_have_value('')
                expect(region).to_contain_text('상대가 본청이면 [전체 동]을 공유하세요.')
                expect(region.get_by_role('button', name='번호 확인 후 승인', exact=True)).to_be_disabled()
                assert len(fake.posts('peer/pair')) == 1 and not fake.posts('peer/approve')
            ok(True, '본청 받기와 동 보내기 · 직접 입력한 사설 주소·포트 · 양쪽 여섯 자리 표시')

            sharing = receiver.get_by_label('상대에게 공유할 행정동', exact=True)
            match = receiver.get_by_label('전화로 확인한 두 번호가 같습니다.', exact=True)
            approve = receiver.get_by_role('button', name='번호 확인 후 승인', exact=True)
            sharing.select_option('*')
            match.check()
            expect(approve).to_be_disabled()
            receiver.get_by_label('이 PC에서 전체 동 공유를 허용합니다.', exact=True).check()
            expect(approve).to_be_enabled()
            match.uncheck()
            sharing.select_option('가상1동')
            expect(approve).to_be_disabled()
            match.check()
            sharing.focus()
            with home.expect_response(lambda r: r.url.endswith('/api/peer/pair') and r.request.method == 'GET'):
                pass
            expect(sharing).to_be_focused()
            expect(sharing).to_have_value('가상1동')
            expect(match).to_be_checked()
            approve.click()
            expect(receiver).to_contain_text('상대 승인')
            assert hq.posts('peer/pair')[-1]['body'] == {
                'action': 'confirm', 'id': 'fixture-listen', 'code': '013579', 'scope': '가상1동', 'matched': True}
            other_scope = sender.get_by_label('상대에게 공유할 행정동', exact=True)
            other_scope.select_option('가상2동')
            sender.get_by_label('전화로 확인한 두 번호가 같습니다.', exact=True).check()
            sender.get_by_role('button', name='번호 확인 후 승인', exact=True).click()
            expect(sender).to_contain_text('상대 승인')
            assert branch.posts('peer/pair')[-1]['body']['scope'] == '가상2동'
            assert not hq.posts('peer/approve') and not branch.posts('peer/approve')
            hq.pair.update(finalizing=True, message='양쪽 승인을 저장하고 있습니다.')
            expect(receiver.get_by_text('양쪽 승인을 저장하고 있습니다.', exact=True)).to_be_visible()
            expect(receiver.get_by_role('button', name='연결 요청 취소', exact=True)).to_be_disabled(timeout=2400)
            home.get_by_text('연결 정보 변경', exact=True).click()
            unsaved = home.get_by_label('이 PC의 표시 이름', exact=True)
            unsaved.fill('수정 중인 본청 이름')
            hq.status['peers'] = [{'node_id': NODE_A, 'label': '가상 동', 'host': '10.20.30.51', 'port': 8876,
                                   'scope': '가상1동', 'state': 'OK', 'last_ok': TODAY, 'pending_out': 0}]
            hq.pair = {'state': 'done', 'id': 'fixture-listen'}
            expect(home.get_by_role('button', name='가상 동 지금 동기화', exact=True)).to_be_visible()
            expect(unsaved).to_have_value('수정 중인 본청 이름')
            ok(True, '상태 조회 중 번호·공유 입력 유지 · 양쪽 공유 범위 독립 · 완료 후 상대 목록과 작성 중 설정 유지')

            branch.pair = {'state': 'expired', 'id': 'fixture-connect'}
            expect(sender).to_contain_text('만료')
            expect(send).to_be_enabled()
            target.fill('10.20.30.40')
            send.click()
            cancel = sender.get_by_role('button', name='연결 요청 취소', exact=True)
            expect(cancel).to_be_visible()
            assert branch.posts('peer/pair')[-1]['body']['port'] == 8876
            branch.pair.update(state='compare', code='222111', peer_label='가상 본청', peer_host='10.20.30.40',
                               existing_scope='가상1동')
            expect(other_scope).to_have_value('가상1동')
            expect(other_scope).to_be_disabled()
            expect(sender.get_by_label('전화로 확인한 두 번호가 같습니다.', exact=True)).not_to_be_checked()
            branch.hold(('GET', 'peer/pair'))
            try:
                with desk.expect_request(lambda r: r.url.endswith('/api/peer/pair') and r.method == 'GET'):
                    pass
                cancel.click()
                expect(send).to_be_enabled()
            finally:
                with desk.expect_response(lambda r: r.url.endswith('/api/peer/pair') and r.request.method == 'GET'):
                    branch.release(('GET', 'peer/pair'))
            expect(sender.get_by_text('222 111', exact=True)).to_be_hidden()
            expect(send).to_be_enabled()
            assert branch.posts('peer/pair')[-1]['body'] == {'action': 'cancel', 'id': 'fixture-connect'}
            ok(True, '번호 불일치 취소 · 만료 후 기본 포트 재시도 · 기존 공유 범위 보존')

            branch.fails['peer/pair'] = (400, {'error': '가상 본청의 받기 상태를 확인하세요.'})
            send.click()
            expect(sender.get_by_text('가상 본청의 받기 상태를 확인하세요.', exact=False)).to_be_visible()
            expect(target).to_have_value('10.20.30.40')
            expect(send).to_be_enabled()
            branch.hold('peer/pair')
            try:
                with desk.expect_request(lambda r: r.url.endswith('/api/peer/pair') and r.method == 'POST'):
                    send.click()
                desk.goto(branch_url + '/#/requests')
                expect(desk.get_by_role('heading', level=1, name='접수', exact=True)).to_be_visible()
            finally:
                branch.release('peer/pair')
            desk.wait_for_timeout(1700)
            assert not sender.count() and not home_errors and not desk_errors, (home_errors, desk_errors)
            ok(True, '실패 안내 후 주소 유지 · 화면 이동 후 늦은 응답 무시')
        finally:
            ctx_branch.close()
            ctx_hq.close()


def main():
    contract_checks()
    output = Path(os.environ.get('DG_TEST_DIR') or tempfile.mkdtemp(prefix='dg-peer-ui-'))
    shots = output / 'shots'
    shots.mkdir(parents=True, exist_ok=True)
    fake = FakeApi()
    with fixture_server(fake) as url, sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            local_setup(browser)
            number_pairing(browser)
            admin_settings(browser, url, fake, shots)
            introduction_settings(browser)
            own_receipts_note(browser)
            # 조회 화면용 상태: 동기화 사용 중
            fake.status.update(enabled=True, label='가상 본청 PC', scope='*', host='10.20.30.40')
            records_screen(browser, url, fake, shots)
            role_checks(browser, url, fake)
        finally:
            browser.close()
    print(f'\nPC 간 동기화 화면: 통과 {passed()}개 (캡처 {shots})')


if __name__ == '__main__':
    main()
