"""실제 SW/PIN/IndexedDB: 최초 설치 문서의 명시 업데이트와 저장 보호.

현재 web 파일에서 app/SW 버전만 바꾸는 로컬 fixture다. 과거 Git 객체나 공개
서비스를 사용하지 않으며, 실제 앱 파일 캐시·설치·활성화·재시작을 거친다.
"""
import base64
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import unquote, urlsplit

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from support.servers import PIN
from test_workflow_mobile import seed, stop


WEB = Path(__file__).resolve().parent.parent / 'web'
OLD, NEW = '99.0.1', '99.0.2'  # fixture versions, not public-release proof
PROBE = """window.__updateProbe={documentId:crypto.randomUUID(),initialController:!!navigator.serviceWorker.controller,changes:0};
navigator.serviceWorker.addEventListener('controllerchange',()=>window.__updateProbe.changes++);"""


@contextlib.contextmanager
def update_server():
    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, '.js': 'text/javascript', '.mjs': 'text/javascript'}

        def do_GET(self):
            rel = unquote(urlsplit(self.path).path).lstrip('/') or 'index.html'
            path = (WEB / rel).resolve()
            if not path.is_relative_to(WEB.resolve()) or not path.is_file():
                self.send_error(404)
                return
            if rel == 'sw.js':
                self.server.worker_requests += 1
                if not self.server.script_gate.wait(15) or self.server.script_error:
                    self.send_error(503)
                    return
            # Hold a precache-only icon so the first claim occurs after the PIN input.
            if rel == 'icons/icon-512.png' and (not self.server.install_gate.wait(20) or self.server.icon_error):
                self.send_error(503)
                return
            data = path.read_bytes()
            if rel == 'app.js':
                data = re.sub(rb"APP_VERSION = '[^']+'", f"APP_VERSION = '{self.server.version}'".encode(), data)
            elif rel == 'sw.js':
                data = re.sub(rb"const VERSION = '[^']+'", f"const VERSION = '{self.server.version}'".encode(), data)
            self.send_response(200)
            self.send_header('Content-Type', self.guess_type(str(path)))
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class Server(http.server.ThreadingHTTPServer):
        request_queue_size = 128
        daemon_threads = True

    server = Server(('127.0.0.1', 0), Handler)
    server.version, server.install_gate = OLD, threading.Event()
    server.script_gate = threading.Event()
    server.script_gate.set()
    server.worker_requests, server.script_error, server.icon_error = 0, False, False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f'http://127.0.0.1:{server.server_address[1]}/'
    finally:
        server.script_gate.set()
        server.install_gate.set()
        server.shutdown()
        server.server_close()


def unlock(page, *, settings=False):
    page.get_by_placeholder('PIN', exact=True).fill(PIN)
    page.get_by_role('button', name='잠금 해제', exact=True).click()
    if settings:
        expect(page.get_by_role('region', name='앱 업데이트', exact=True)).to_contain_text(NEW)
    else:
        expect(page.get_by_role('region', name='자주 쓰는 기능', exact=True)).to_be_visible()


def prepare(browser, server, url):
    context = browser.new_context(service_workers='allow', viewport={'width': 390, 'height': 844})
    context.add_init_script(PROBE)
    page = context.new_page()
    page.goto(url)
    entry = page.get_by_placeholder('숫자 6자리 이상')
    entry.fill(PIN)
    doc = page.evaluate('window.__updateProbe.documentId')
    assert page.evaluate('window.__updateProbe.initialController') is False
    assert page.evaluate('!!navigator.serviceWorker.controller') is False
    server.install_gate.set()
    page.wait_for_function('()=>!!navigator.serviceWorker.controller && window.__updateProbe.changes >= 1')
    assert page.evaluate('window.__updateProbe.documentId') == doc
    expect(entry).to_have_value(PIN)  # automatic first claim must preserve an input document
    page.get_by_placeholder('한 번 더', exact=True).fill(PIN)
    page.get_by_role('button', name='PIN 설정', exact=True).click()
    expect(page.get_by_role('button', name='이 휴대폰만으로 사용', exact=True)).to_be_visible()
    today = page.evaluate("import('./core.js').then(C=>C.todayKST())")
    seed(page, {'mode': 'SOLO', 'requests': [stop(1, today, receipt_no='UPDATE-FIXTURE')], 'textSize': 'xl'}, registered=False)
    page.evaluate("""async()=>{const C=await import('./core.js');await C.setPrefs({theme:'dark',hc:true});
      await C.setAutoLockEnabled(false);await C.addEvent(C.st.requests[0],'FIELD_MEMO',{text:'가상 보존 기록'});}""")
    return context, page, doc


def offer(page, server):
    server.version = NEW
    page.evaluate('navigator.serviceWorker.getRegistration().then(r=>r.update())')
    button = page.get_by_role('button', name='업데이트', exact=True)
    expect(button).to_be_visible(timeout=20000)
    return button


def snapshot(page):
    return page.evaluate("""async()=>{const C=await import('./core.js'),S=await import('./store.js');
      return{state:C.st,prefs:await S.getRaw('prefs'),autoLock:await S.getRaw('auto-lock'),
        photos:(await S.keysRaw()).filter(k=>k.startsWith('b:ph:')).sort()};}""")


def still_waiting(page, doc):
    assert page.evaluate('window.__updateProbe.documentId') == doc
    assert page.evaluate("import('./app.js').then(A=>A.APP_VERSION)") == OLD
    assert page.evaluate('navigator.serviceWorker.getRegistration().then(r=>!!r.waiting)')


def add_pending_photo(page):
    image = io.BytesIO()
    Image.new('RGB', (8, 8), '#0b7a55').save(image, 'JPEG')
    page.evaluate("""async data=>{const C=await import('./core.js');C.pendingPhotos.push({stopId:'workflow-1',phase:'BEFORE',lineId:null,
      file:new File([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],'fixture.jpg',{type:'image/jpeg'}),at:new Date().toISOString(),fileTs:null,geo:null});}""", base64.b64encode(image.getvalue()).decode())


def verify_updated(page, before, doc, *, settings=False):
    expect(page.get_by_placeholder('PIN', exact=True)).to_be_visible(timeout=10000)
    assert page.evaluate('window.__updateProbe.documentId') != doc
    assert page.evaluate("import('./app.js').then(A=>A.APP_VERSION)") == NEW
    unlock(page, settings=settings)
    assert snapshot(page) == before, '업데이트 전 저장된 접수·기록·사진·설정을 보존한다'
    assert page.evaluate("import('./core.js').then(C=>C.autoLockStatus().enabled)") is False
    assert page.evaluate('caches.keys()').count('dg-app-' + NEW) == 1


def first_document_case(browser, shots):
    with update_server() as (server, url):
        context, page, doc = prepare(browser, server, url)
        try:
            update = offer(page, server)
            page.evaluate("import('./core.js').then(C=>C.lockNow())")
            update.click()
            expect(page.get_by_role('alert').filter(has_text='잠금을 푼 뒤 업데이트하세요')).to_be_visible()
            still_waiting(page, doc)
            unlock(page)
            add_pending_photo(page)
            update.click()
            expect(page.get_by_role('alert').filter(has_text='사진·기록 저장이 끝난 뒤')).to_be_visible()
            still_waiting(page, doc)
            assert page.evaluate("import('./core.js').then(C=>C.pendingPhotos.length)") == 1
            page.evaluate("import('./core.js').then(C=>C.flushPhotos())")
            assert page.evaluate("import('./core.js').then(C=>C.pendingPhotos.length)") == 0
            # Delay completion of an actual encrypted state write, not a fabricated controller event.
            page.evaluate("""async()=>{const C=await import('./core.js');const put=IDBObjectStore.prototype.put,
              complete=Object.getOwnPropertyDescriptor(IDBTransaction.prototype,'oncomplete');window.__holdUpdateSave=true;
              IDBObjectStore.prototype.put=function(value,key){if(key==='s:state'&&window.__holdUpdateSave)this.transaction.__holdUpdateSave=true;return put.call(this,value,key)};
              Object.defineProperty(IDBTransaction.prototype,'oncomplete',{...complete,set(fn){complete.set.call(this,typeof fn!=='function'?fn:function(event){
                if(this.__holdUpdateSave)window.__releaseUpdateSave=()=>fn.call(this,event);else fn.call(this,event);})}});
              window.__updateSave=C.addEvent(C.st.requests[0],'FIELD_MEMO',{text:'가상 저장 대기 기록'});}""")
            page.wait_for_function("()=>typeof window.__releaseUpdateSave==='function'")
            update.click()
            expect(page.locator('.update')).to_contain_text('저장을 마치는 중')
            still_waiting(page, doc)
            before = snapshot(page)
            assert len(before['photos']) == 1 and len(before['state']['events']) == 3
            page.evaluate('async()=>{window.__holdUpdateSave=false;window.__releaseUpdateSave();await window.__updateSave}')
            verify_updated(page, before, doc)
            page.screenshot(path=str(shots / 'first-document-updated.png'), full_page=True)
            print('PASS: 첫 설치 claim은 입력 보존, 같은 문서 명시 업데이트→실제 재시작/PIN/새버전; 잠금·사진·지연저장 보호와 자료/설정 보존', flush=True)
        finally:
            context.close()


def controlled_document_case(browser, shots):
    with update_server() as (server, url):
        context, page, _ = prepare(browser, server, url)
        try:
            page.reload()
            unlock(page)
            assert page.evaluate('window.__updateProbe.initialController') is True
            doc, before = page.evaluate('window.__updateProbe.documentId'), snapshot(page)
            page.get_by_role('link', name='설정', exact=True).click()
            panel = page.get_by_role('region', name='앱 업데이트', exact=True)
            check = panel.get_by_role('button', name='업데이트 확인', exact=True)
            feedback = panel.get_by_role('status')
            expect(check).to_be_in_viewport(timeout=3500)
            expect(panel).to_contain_text(OLD)
            typed = page.get_by_label('작업자 이름', exact=True)
            typed.fill('가상 입력 중')
            count = server.worker_requests
            server.script_gate.clear()
            check.click()
            busy = panel.get_by_role('button', name='확인 중…', exact=True)
            expect(busy).to_be_disabled()
            busy.dispatch_event('click')
            server.script_gate.set()
            expect(feedback).to_contain_text('최신 버전입니다')
            assert server.worker_requests == count + 1, '같은 확인을 중복으로 전송함'
            expect(typed).to_have_value('가상 입력 중')
            assert page.evaluate('window.__updateProbe.documentId') == doc

            context.set_offline(True)
            check.click()
            expect(feedback).to_contain_text('인터넷에 연결')
            expect(check).to_be_enabled()
            context.set_offline(False)
            server.script_error = True
            check.click()
            expect(feedback).to_contain_text('확인하지 못했습니다')
            expect(check).to_be_enabled()
            server.script_error = False
            server.version = NEW
            server.icon_error = True
            check.click()
            expect(feedback).to_contain_text('새 버전을 받지 못했습니다', timeout=20000)
            expect(panel.get_by_role('button', name='지금 업데이트', exact=True)).to_have_count(0)
            assert page.evaluate("import('./app.js').then(A=>A.APP_VERSION)") == OLD
            server.icon_error = False
            server.install_gate.clear()
            check.click()
            expect(feedback).to_contain_text('새 버전을 받는 중')
            expect(panel.get_by_role('button', name='지금 업데이트', exact=True)).to_have_count(0)
            page.get_by_role('link', name='목록', exact=True).click()
            server.install_gate.set()
            banner = page.get_by_role('button', name='업데이트', exact=True)
            expect(banner).to_be_visible(timeout=20000)
            page.get_by_role('link', name='설정', exact=True).click()
            apply = panel.get_by_role('button', name='지금 업데이트', exact=True)
            expect(apply).to_be_in_viewport()
            expect(banner).to_be_hidden()
            still_waiting(page, doc)
            page.screenshot(path=str(shots / 'settings-update-ready.png'))
            add_pending_photo(page)
            apply.click()
            expect(feedback).to_contain_text('사진·기록 저장이 끝난 뒤')
            still_waiting(page, doc)
            page.evaluate("import('./core.js').then(C=>C.flushPhotos())")
            before = snapshot(page)
            assert len(before['photos']) == 1
            context.set_offline(True)
            apply.click()
            verify_updated(page, before, doc, settings=True)
            page.screenshot(path=str(shots / 'controlled-document-updated.png'), full_page=True)
            print('PASS: 설정에서 실제 새 버전 확인, 최신·통신 실패·재시도·설치 중 상태, 같은 자리에서 오프라인 적용/PIN/자료 보존', flush=True)
        finally:
            context.close()


def first_install_retry(browser):
    with update_server() as (server, url):
        server.install_gate.set()
        server.icon_error = True
        context = browser.new_context(viewport={'width':320, 'height':568})
        try:
            page = context.new_page()
            page.goto(url)
            page.get_by_placeholder('숫자 6자리 이상').fill(PIN)
            page.get_by_placeholder('한 번 더', exact=True).fill(PIN)
            page.get_by_role('button', name='PIN 설정', exact=True).click()
            expect(page.get_by_role('button', name='이 휴대폰만으로 사용', exact=True)).to_be_visible()
            seed(page, {'textSize':'xl'}, registered=False)
            page.get_by_role('link', name='설정', exact=True).click()
            panel = page.get_by_role('region', name='앱 업데이트', exact=True)
            feedback = panel.get_by_role('status')
            expect(feedback).to_contain_text('새 버전을 받지 못했습니다', timeout=20000)
            server.icon_error = False
            server.install_gate.clear()
            check = panel.get_by_role('button', name='업데이트 확인', exact=True)
            check.click()
            expect(feedback).to_contain_text('앱을 처음 준비')
            expect(panel.get_by_role('button', name='지금 업데이트', exact=True)).to_have_count(0)
            server.install_gate.set()
            expect(check).to_be_enabled(timeout=20000)
            check.click()
            expect(feedback).to_contain_text('최신 버전입니다')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            print('PASS: 첫 설치 실패 후 화면에서 재등록, 첫 설치를 업데이트와 구분 · 320px 큰 글씨', flush=True)
        finally:
            context.close()


def main():
    output = Path(os.environ.get('DG_TEST_DIR') or tempfile.mkdtemp(prefix='dg-mobile-update-')) / 'shots'
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROME') or pw.chromium.executable_path, headless=True)
        try:
            first_document_case(browser, output)
            controlled_document_case(browser, output)
            first_install_retry(browser)
        finally:
            browser.close()


if __name__ == '__main__':
    main()
