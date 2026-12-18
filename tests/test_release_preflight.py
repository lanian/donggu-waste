"""배포판 기준 고정, 남은 용량, 실제로 받은 휴대폰 정적 파일을 임시 저장소와 로컬 HTTP로 검사한다.

배포 직전 확인(main 포함, 공개 앱보다 낮은 버전 거부, CI 통과 기록)도 가상 저장소와 로컬 HTTP만 쓴다."""
import contextlib
import functools
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import release_check as release

VERSION = '1.2.3'


@contextlib.contextmanager
def static_files(directory):
    class Silent(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    handler = functools.partial(Silent, directory=directory)
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/app/'
        finally:
            server.shutdown()
            thread.join(5)


@contextlib.contextmanager
def actions_api(passed):
    """GitHub Actions 실행 기록 조회 흉내. passed에 든 커밋만 CI 성공 기록이 있다."""
    seen = []

    class Api(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            seen.append((url.path, query, self.headers.get('Authorization')))
            if url.path != '/repos/fixture/app/actions/workflows/ci.yml/runs':
                self.send_error(404)
                return
            sha = query.get('head_sha', [''])[0]
            runs = [{'id': 7, 'head_sha': sha}] if sha in passed and query.get('status') == ['success'] else []
            body = json.dumps({'total_count': len(runs), 'workflow_runs': runs}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Api) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', seen
        finally:
            server.shutdown()
            thread.join(5)


class ReleaseCheck(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
             '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false', *args],
            cwd=self.root, stderr=subprocess.PIPE).decode().strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'fixture'
        self.dist = self.root / 'dist/desktop'
        self.root.mkdir()
        self.git('init', '-q')
        for name, content in {
            '.gitignore': 'dist/desktop/\n*.test\n',
            'pc/dgpc/__init__.py': f'__version__ = "{VERSION}"',
            'web/app.js': f"export const APP_VERSION = '{VERSION}';\n",
            'web/sw.js': f"const VERSION = '{VERSION}';\nconst FILES = ['./', './app.js', './index.html', './screens/work.js'];",
            'web/screens/work.js': 'const work = 1;\n',
            'web/index.html': '<html>시험</html>',
            'web/icons/test.png': 'a\r\nb',
        }.items():
            target = self.root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(content.encode())
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.head = self.git('rev-parse', 'HEAD')

    def check(self, **kwargs):
        return release.preflight(self.root, self.dist, self.head, VERSION, **kwargs)

    def test_clean_manifest_uses_no_machine_specific_path(self):
        result = self.check()
        self.assertEqual(result['app_version'], VERSION)
        self.assertEqual(result['mobile_version'], VERSION)
        self.assertEqual(result['commit'], self.head)
        self.assertEqual(len(result['mobile_files']), 5)
        self.assertNotIn(str(self.base), json.dumps(result))
        self.assertNotIn('shortcut', result)

    def test_wrong_pins_and_disagreeing_sw(self):
        for head, version in [('a' * 40, VERSION), (self.head[:8], VERSION), (self.head, '1.2.2')]:
            with self.assertRaises(ValueError):
                release.preflight(self.root, self.dist, head, version)
        sw = self.root / 'web/sw.js'
        sw.write_text(sw.read_text().replace(VERSION, '1.2.2'))
        self.git('commit', '-qam', 'stale worker')
        with self.assertRaisesRegex(ValueError, '버전'):
            release.preflight(self.root, self.dist, self.git('rev-parse', 'HEAD'))

    def test_dirty_untracked_and_ignored_assets_block_release(self):
        for name in ['web/app.js', 'new.py', 'web/forgotten.test']:
            path = self.root / name
            old = path.read_bytes() if path.exists() else None
            path.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, '변경|미추적'):
                self.check()
            if old is None:
                path.unlink()
            else:
                path.write_bytes(old)
        self.assertFalse(self.dist.exists())

    def test_no_room_or_existing_release_is_not_overwritten(self):
        with patch.object(release.shutil, 'disk_usage') as disk:
            disk.return_value.free = 1
            with self.assertRaisesRegex(ValueError, '공간'):
                self.check(extra_bytes=100 * 1024 ** 2)
            self.assertFalse(self.dist.exists())
        self.dist.mkdir(parents=True)
        old = self.dist / 'Donggu-PC-windows-x64.zip'
        old.write_bytes(b'preserve this')
        with self.assertRaisesRegex(ValueError, '기존'):
            self.check()
        self.assertEqual(old.read_bytes(), b'preserve this')

    def make_archive(self, manifest, *, tampered=False):
        data = b'packaged test program'
        manifest = {**manifest, 'release_verified': True,
                    'files': {'Donggu-PC.exe': {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}}
        path = self.base / 'fixture.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('Donggu-PC/manifest.json', json.dumps(manifest))
            archive.writestr('Donggu-PC/Donggu-PC.exe', data.upper() if tampered else data)
        return path

    def test_copy_verified_release_checks_destination_and_never_overwrites(self):
        manifest = self.check()
        archive = self.make_archive(manifest)
        output = self.base / 'export' / 'v1.zip'
        with patch.object(release.shutil, 'disk_usage') as disk:
            disk.return_value.free = archive.stat().st_size
            with self.assertRaisesRegex(ValueError, '저장 공간'):
                release.verify_archive(archive, manifest, export=output)
            self.assertFalse(output.exists())
        digest = release.verify_archive(archive, manifest, export=output)
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), digest)
        self.assertEqual(output.read_bytes(), archive.read_bytes())
        with self.assertRaisesRegex(ValueError, '기존'):
            release.verify_archive(archive, manifest, export=output)
        self.assertEqual(output.read_bytes(), archive.read_bytes())

    def test_archive_source_mismatch_or_corrupt_contents_block_copy(self):
        manifest = self.check()
        output = self.base / 'v1.zip'
        for other in ({'commit': 'd' * 40}, {'mobile_files': {}}, {'app_version': '1.2.2'}, {}):
            archive = self.make_archive({**manifest, **other}, tampered=not other)
            with self.assertRaisesRegex(ValueError, '불일치'):
                release.verify_archive(archive, manifest, export=output)
            self.assertFalse(output.exists())

    def test_public_check_rejects_old_worker_even_if_app_version_matches(self):
        manifest = self.check()
        web = self.base / 'app'
        shutil.copytree(self.root / 'web', web)
        with static_files(self.base) as url:
            (web / 'screens/work.js').write_bytes(b'const work = 1;\r\n')
            self.assertEqual(release.verify_site(url, manifest), 5)
            (web / 'sw.js').write_bytes(b"const VERSION = '1.2.2';")
            with self.assertRaisesRegex(ValueError, r'sw\.js'):
                release.verify_site(url, manifest)
            shutil.copy2(self.root / 'web/sw.js', web)
            (web / 'screens/work.js').write_bytes(b'const work = 2;\n')
            (web / 'icons/test.png').write_bytes(b'a\nb')
            with self.assertRaisesRegex(ValueError, r'icons/test.png.*screens/work.js'):
                release.verify_site(url, manifest)
            (web / 'app.js').unlink()
            with self.assertRaisesRegex(ValueError, r'app\.js'):
                release.verify_site(url, manifest)
        with self.assertRaisesRegex(ValueError, 'HTTPS'):
            release.verify_site('http://outside.invalid/', manifest)

    def test_version_order_is_numeric_and_release_beats_prerelease(self):
        key = release.version_key
        self.assertLess(key('0.14.9'), key('0.14.10'))   # 글자 순이면 거꾸로 된다
        self.assertLess(key('0.14.99'), key('0.15.0'))
        self.assertLess(key('1.2.3-rc.1'), key('1.2.3'))
        self.assertEqual(key('1.2.3'), key('1.2.3+build.5'))
        for wrong in ('v1.2.3', '1.2', ''):
            with self.assertRaises(ValueError):
                key(wrong)

    def publish(self, content):
        """로컬 HTTP의 app/ 폴더를 공개 앱으로 보고 서비스 워커만 둔다."""
        web = self.base / 'app'
        web.mkdir(exist_ok=True)
        (web / 'sw.js').write_text(content, encoding='utf-8')

    def test_only_commits_in_main_are_released(self):
        with self.assertRaisesRegex(ValueError, 'fetch'):
            release.require_on_main(self.root, self.head)   # 기준 브랜치를 아직 받지 않았다
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        release.require_on_main(self.root, self.head)
        self.git('checkout', '-qb', 'side')
        (self.root / 'web/screens/work.js').write_text('const work = 2;\n')
        self.git('commit', '-qam', 'not merged')
        side = release.source_info(self.root, self.git('rev-parse', 'HEAD'))
        with self.assertRaisesRegex(ValueError, 'main에 없'):
            release.require_on_main(self.root, side['commit'])
        with static_files(self.base) as url:
            with self.assertRaisesRegex(ValueError, 'main에 없'):
                release.deploy_gate(self.root, side, url)

    def test_deploy_gate_refuses_older_than_public_unless_rollback(self):
        manifest = self.check()
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        with static_files(self.base) as url:
            self.assertIn('첫 배포', release.deploy_gate(self.root, manifest, url))   # 공개 앱 없음(404)
            for public in ('1.2.2', VERSION, '1.2.3-rc.1', '0.99.99'):
                self.publish(f"const VERSION = '{public}';\n")
                self.assertIn(public, release.deploy_gate(self.root, manifest, url))
            self.publish("const VERSION = '1.2.10';\n")
            with self.assertRaisesRegex(ValueError, r'1\.2\.10.*낮은'):
                release.deploy_gate(self.root, manifest, url)
            self.assertIn('되돌리기', release.deploy_gate(self.root, manifest, url, allow_rollback=True))
            self.publish('// 버전 선언 없음\n')
            with self.assertRaisesRegex(ValueError, '버전'):
                release.deploy_gate(self.root, manifest, url, allow_rollback=True)
        with self.assertRaisesRegex(ValueError, '확인하지 못'):
            release.deploy_gate(self.root, manifest, url, attempts=1)   # 꺼진 서버: 확인 못 하면 배포 안 함
        with self.assertRaisesRegex(ValueError, 'HTTPS'):
            release.deploy_gate(self.root, manifest, 'http://outside.invalid/')

    def test_release_build_needs_a_passing_ci_record(self):
        with self.assertRaisesRegex(ValueError, 'GitHub'):
            release.require_ci_passed(self.root, self.head, api='http://127.0.0.1:9')   # origin 없음
        self.git('remote', 'add', 'origin', 'https://github.com/fixture/app.git')
        (self.root / 'web/screens/work.js').write_text('const work = 3;\n')
        self.git('commit', '-qam', 'untested')
        untested = self.git('rev-parse', 'HEAD')
        with actions_api({self.head}) as (api, seen), patch.dict(os.environ, {'GH_TOKEN': 'fixture-token'}):
            self.assertEqual(release.require_ci_passed(self.root, self.head, api=api), 7)
            with self.assertRaisesRegex(ValueError, 'CI 통과 기록'):
                release.require_ci_passed(self.root, untested, api=api)
            self.git('remote', 'set-url', 'origin', 'git@github.com:fixture/app.git')
            self.assertEqual(release.require_ci_passed(self.root, self.head, api=api), 7)
            with self.assertRaisesRegex(ValueError, '전체 커밋'):
                release.require_ci_passed(self.root, self.head[:12], api=api)
        self.assertEqual({path for path, _, _ in seen}, {'/repos/fixture/app/actions/workflows/ci.yml/runs'})
        self.assertEqual({token for _, _, token in seen}, {None})   # 토큰은 api.github.com에만 보낸다
        with self.assertRaisesRegex(ValueError, '확인하지 못'):
            release.require_ci_passed(self.root, self.head, api=api, attempts=1)
        self.git('remote', 'set-url', 'origin', 'https://example.invalid/fixture/app.git')
        with self.assertRaisesRegex(ValueError, 'GitHub'):
            release.require_ci_passed(self.root, self.head, api=api)

    def test_release_build_stops_before_pyinstaller_without_main_and_ci(self):
        import build_desktop as builder

        class Reached(Exception):
            pass

        checked = []
        argv = ['build_desktop.py', '--release-commit', self.head, '--dist-dir', 'dist/desktop/t']
        fixture = patch.multiple(builder, ROOT=self.root, DIST=self.dist, BUILD=self.root / 'build/desktop')
        # PyInstaller 호출(subprocess.run)까지 가면 시험용 저장소에 빌드 폴더가 생긴다. 그 전에 멈춰야 한다.
        with fixture, patch.object(builder.release_check, 'require_on_main', side_effect=lambda root, commit: checked.append(commit)), \
                patch.object(builder.release_check, 'shortcut_target', side_effect=Reached):
            with patch.object(sys, 'argv', argv), \
                    patch.object(builder.release_check, 'require_ci_passed', side_effect=ValueError('CI 통과 기록이 없습니다')):
                with self.assertRaisesRegex(ValueError, 'CI 통과 기록'):
                    builder.main()
            self.assertEqual(checked, [self.head])
            with patch.object(sys, 'argv', argv + ['--ci-build']), \
                    patch.object(builder.release_check, 'require_ci_passed') as ci, \
                    contextlib.redirect_stderr(io.StringIO()):
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'false'}), self.assertRaises(SystemExit):
                    builder.main()   # 사람이 확인을 건너뛰는 데 쓰지 못한다
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}), self.assertRaises(Reached):
                    builder.main()   # CI 안의 시험 빌드는 자기 실행 결과를 기다리지 않는다
            ci.assert_not_called()
            self.assertEqual(checked, [self.head])
        self.assertFalse(self.dist.exists())
        self.assertFalse((self.root / 'build').exists())


if __name__ == '__main__':
    unittest.main()
