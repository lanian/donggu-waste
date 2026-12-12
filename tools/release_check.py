"""릴리스 원본과 디스크 여유를 확인하고 배포한 휴대폰 파일을 커밋과 대조한다."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
import zipfile

if __package__:
    from .check_version import SEMVER, SW_VERSION, precache_files
else:
    from check_version import SEMVER, SW_VERSION, precache_files

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 ** 2
TEXT_TYPES = {'.js', '.mjs', '.html', '.css', '.svg', '.webmanifest', '.txt', '.json'}


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ['git', '-C', str(root), *args], stderr=subprocess.PIPE).decode('utf-8').rstrip('\n')
    except (OSError, subprocess.CalledProcessError, UnicodeError) as exc:
        raise ValueError('빌드 원본의 Git 상태를 확인하지 못했습니다.') from exc


def _version(path: Path, pattern: str) -> str:
    match = re.search(pattern, path.read_text(encoding='utf-8'), re.M)
    if not match or not SEMVER.fullmatch(match[1]):
        raise ValueError(f'{path.name} 버전 선언이 없습니다.')
    return match[1]


def _digest(name: str, content: bytes) -> str:
    # Windows 체크아웃과 Pages의 줄바꿈만 정규화한다. 그림·폰트는 원본 바이트를 비교한다.
    if Path(name).suffix.lower() in TEXT_TYPES:
        content = content.replace(b'\r\n', b'\n')
    return hashlib.sha256(content).hexdigest()


def source_info(root: Path, expected_commit: str, expected_version: str | None = None) -> dict:
    head = _git(root, 'rev-parse', 'HEAD')
    if not expected_commit or head != expected_commit:
        raise ValueError(f'기준 커밋이 다릅니다. 현재 {head}, 지정 {expected_commit}')
    changes = _git(root, 'status', '--porcelain', '--untracked-files=normal')
    if changes:
        raise ValueError(f'작업 중인 변경 {len(changes.splitlines())}개가 있습니다. 깨끗한 작업 폴더를 사용하세요.')
    web = root / 'web'
    version = _version(root / 'pc/dgpc/__init__.py', r'^__version__\s*=\s*"([^"]+)"')
    mobile = _version(web / 'app.js', r"""^export\s+const\s+APP_VERSION\s*=\s*['"]([^'"]+)['"]""")
    worker = _version(web / 'sw.js', SW_VERSION)
    if version != mobile or mobile != worker or (expected_version is not None and version != expected_version):
        raise ValueError(f'버전 불일치. PC {version}, 휴대폰 {mobile}, 서비스 워커 {worker}, 지정 {expected_version}')
    tracked = set(_git(root, 'ls-files', '-z', '--', 'web/', 'pc/ui/').rstrip('\0').split('\0'))
    files = {}
    for folder in (web, root / 'pc/ui'):
        for path in sorted(folder.rglob('*')):
            if path.is_symlink() or path.is_junction():
                raise ValueError('배포 자산에 외부 연결 폴더나 파일을 사용할 수 없습니다.')
            if path.is_file():
                if path.relative_to(root).as_posix() not in tracked:
                    raise ValueError('미추적 정적 자산이 있습니다. 커밋한 원본에서만 빌드하세요.')
                if folder == web:
                    name = path.relative_to(web).as_posix()
                    files[name] = _digest(name, path.read_bytes())
    required = {p.removeprefix('./') for p in precache_files(web / 'sw.js') if p != './'}
    if not required or not (required | {'index.html', 'app.js', 'sw.js'}) <= files.keys():
        raise ValueError('휴대폰 오프라인 설치 파일이 누락되었습니다.')
    return dict(commit=head, app_version=version, mobile_version=mobile, mobile_files=files)


def require_space(path: Path, required: int) -> None:
    volume = path.resolve()
    while not volume.exists() and volume.parent != volume:
        volume = volume.parent
    free = shutil.disk_usage(volume).free
    if free < required:
        raise ValueError(f'저장 공간 부족. {volume.anchor} 여유 {free // MIB} MiB, 필요 {(required + MIB - 1) // MIB} MiB')


def preflight(root: Path, distribution: Path, expected_commit: str, expected_version: str | None = None,
              *, extra_bytes: int = 0) -> dict:
    source = source_info(root, expected_commit, expected_version)
    if any((distribution / name).exists() for name in ('Donggu-PC', 'Donggu-PC-windows-x64.zip')):
        raise ValueError('기존 배포판을 덮어쓸 수 없습니다. 새 --dist-dir를 사용하세요.')
    # 실행 앱·압축본을 각각 256 MiB + 도로 자료 크기로 잡고 임시 작업용 512 MiB를 남긴다.
    require_space(distribution, 512 * MIB + 2 * (256 * MIB + extra_bytes))
    return source


def shortcut_target() -> str:
    """현재 바로가기 대상을 로컬 화면에만 표시한다. 인수·계정·업무 자료는 수집하지 않는다."""
    if os.name != 'nt' or os.environ.get('CI'):
        return '확인 생략'
    command = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$p=Join-Path ([Environment]::GetFolderPath('Desktop')) '동구 PC 업무.lnk';"
        "if (Test-Path -LiteralPath $p -PathType Leaf) {"
        "(New-Object -ComObject WScript.Shell).CreateShortcut($p).TargetPath}")
    try:
        return subprocess.check_output(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
            encoding='utf-8', timeout=8, stderr=subprocess.DEVNULL).strip() or '없음'
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return '확인 불가'


def _sha256(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_archive(archive: Path, source: dict, *, export: Path | None = None) -> str:
    """배포 폴더로 옮기기 전후 ZIP과 기준을 맞춘다. 압축을 풀거나 기존 파일을 교체하지 않는다."""
    digest = _sha256(archive)
    with zipfile.ZipFile(archive) as package:
        root = 'Donggu-PC/'
        manifest = json.loads(package.read(root + 'manifest.json'))
        if manifest.get('release_verified') is not True or any(manifest.get(k) != v for k, v in source.items()):
            raise ValueError('ZIP의 배포 기준 불일치. 커밋과 PC·휴대폰 버전을 확인하세요.')
        files = manifest['files']
        expected = {root + name for name in [*files, 'manifest.json']}
        if ('Donggu-PC.exe' not in files or len(package.namelist()) != len(expected)
                or set(package.namelist()) != expected):
            raise ValueError('배포 파일 목록 불일치')
        total = 0
        for name, item in files.items():
            if '\\' in name or ':' in name or any(part in ('', '.', '..') for part in name.split('/')):
                raise ValueError('올바르지 않은 배포 파일 경로입니다.')
            file = package.getinfo(root + name)
            with package.open(file) as stream:
                if file.file_size != item['bytes'] or hashlib.file_digest(stream, 'sha256').hexdigest() != item['sha256']:
                    raise ValueError(f'배포 파일 크기·해시 불일치. {name}')
            total += file.file_size
    if export is not None:
        if export.exists() or export.is_symlink():
            raise ValueError('기존 파일은 덮어쓰지 않습니다. 새 ZIP 이름을 지정하세요.')
        if export.suffix.lower() != '.zip':
            raise ValueError('복사 대상 이름은 .zip으로 끝나야 합니다.')
        require_space(export.parent, total + archive.stat().st_size + 256 * MIB)
        export.parent.mkdir(parents=True, exist_ok=True)
        with archive.open('rb') as src, export.open('xb') as dest:
            shutil.copyfileobj(src, dest, 1024 ** 2)
        if _sha256(export) != digest:
            raise ValueError('복사 후 ZIP 해시 불일치. 해당 파일을 사용하지 마세요.')
    return digest


def verify_site(url: str, source: dict, attempts: int = 1) -> int:
    parsed = urlsplit(url)
    local = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != 'https' and not local)):
        raise ValueError('공개 앱 폴더의 HTTPS 주소가 필요합니다.')
    if not 1 <= attempts <= 10:
        raise ValueError('확인 횟수는 1~10회로 지정하세요.')
    files = source['mobile_files']

    def matches(name):
        request = Request(url.rstrip('/') + '/' + quote(name), headers={'Cache-Control': 'no-cache'})
        try:
            with urlopen(request, timeout=12) as response:
                return response.status == 200 and _digest(name, response.read()) == files[name]
        except OSError:
            return False

    for attempt in range(attempts):
        with ThreadPoolExecutor(max_workers=6) as pool:
            errors = sorted(name for name, ok in zip(files, pool.map(matches, files)) if not ok)
        if not errors:
            return len(files)
        if attempt + 1 < attempts:
            time.sleep(min(30, 3 * 2 ** attempt))
    raise ValueError('공개 앱 불일치 또는 조회 실패. ' + ', '.join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True, help='배포하기로 정한 전체 Git 커밋 해시')
    parser.add_argument('--version', help='PC·휴대폰의 목표 버전')
    parser.add_argument('--url', help='배포 후 대조할 공개 앱 폴더 URL')
    parser.add_argument('--attempts', type=int, default=1)
    parser.add_argument('--archive', type=Path, help='파일과 해시를 검사할 PC 배포 ZIP')
    parser.add_argument('--export', type=Path, help='공간과 내용 확인 후 복사할 새 ZIP 파일 경로')
    args = parser.parse_args()
    if args.export and not args.archive:
        parser.error('--export는 --archive와 함께 사용합니다.')
    try:
        info = source_info(ROOT, args.commit, args.version)
        count = len(info['mobile_files'])
        summary = f"PC 및 휴대폰 {info['app_version']} · {info['commit']} · 변경 0개"
        if args.archive:
            digest = verify_archive(args.archive, info, export=args.export)
            print(f'PC ZIP SHA256 {digest}')
        if args.url is not None:
            verify_site(args.url, info, args.attempts)
            summary += f' · 공개 앱 {count}개 파일 일치'
            if dest := os.environ.get('GITHUB_STEP_SUMMARY'):
                with open(dest, 'a', encoding='utf-8') as stream:
                    print(summary, file=stream)
        print(summary)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == '__main__':
    main()
