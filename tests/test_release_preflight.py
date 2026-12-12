"""배포판 기준 고정, 남은 용량, 실제로 받은 휴대폰 정적 파일을 임시 저장소와 로컬 HTTP로 검사한다."""
import contextlib
import functools
import hashlib
import http.server
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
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


if __name__ == '__main__':
    unittest.main()
