"""릴리스 원본과 디스크 여유를 확인하고 배포한 휴대폰 파일을 커밋과 대조한다.

배포 직전에는 커밋이 main에 들어 있는지, 공개 앱보다 버전이 낮아지지 않는지(되돌리기는 명시할 때만),
정식 PC 빌드 전에는 그 커밋에 CI 성공 기록이 있는지도 확인한다."""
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
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
import zipfile

if __package__:
    from .check_version import SEMVER, SW_VERSION, precache_files
else:
    from check_version import SEMVER, SW_VERSION, precache_files

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 ** 2
TEXT_TYPES = {'.js', '.mjs', '.html', '.css', '.svg', '.webmanifest', '.txt', '.json'}
GITHUB_API = 'https://api.github.com'
VERSION_PARTS = re.compile(r'(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?')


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


def _require_site_url(url: str) -> None:
    parsed = urlsplit(url)
    local = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != 'https' and not local)):
        raise ValueError('공개 앱 폴더의 HTTPS 주소가 필요합니다.')


def verify_site(url: str, source: dict, attempts: int = 1) -> int:
    _require_site_url(url)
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


def version_key(version: str) -> tuple:
    """배포 버전의 비교 열쇠. 0.14.9 < 0.14.10(숫자 비교), 같은 번호면 시험판(1.2.3-rc.1)이 정식보다 낮다.

    시험판끼리는 글자 순으로 비교하고 +빌드 표시는 무시한다."""
    match = VERSION_PARTS.fullmatch(version)
    if not match:
        raise ValueError(f'버전 형식(x.y.z)이 아닙니다: {version!r}')
    major, minor, patch, pre = match.groups()
    return int(major), int(minor), int(patch), pre is None, pre or ''


def public_version(url: str, attempts: int = 3) -> str | None:
    """공개 앱이 지금 내주는 서비스 워커 버전. 한 번도 배포하지 않아 sw.js가 없으면(404) None."""
    _require_site_url(url)
    if not 1 <= attempts <= 10:
        raise ValueError('확인 횟수는 1~10회로 지정하세요.')
    error: Exception | None = None
    for attempt in range(attempts):
        # 쿼리를 바꿔 CDN에 남은 예전 사본 대신 지금 공개된 파일을 받는다.
        request = Request(f"{url.rstrip('/')}/sw.js?gate={time.time_ns()}", headers={'Cache-Control': 'no-cache'})
        try:
            with urlopen(request, timeout=12) as response:
                text = response.read().decode('utf-8')
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return None
            error = exc
        except (OSError, UnicodeError) as exc:
            error = exc
        else:
            match = re.search(SW_VERSION, text, re.M)
            if not match or not SEMVER.fullmatch(match[1]):
                raise ValueError('공개 앱 sw.js에서 버전 선언을 찾지 못했습니다. 공개 주소가 맞는지 확인하세요.')
            return match[1]
        if attempt + 1 < attempts:
            time.sleep(min(30, 3 * 2 ** attempt))
    raise ValueError(f'공개 앱 버전을 확인하지 못했습니다({type(error).__name__}). 공개 주소와 연결을 확인한 뒤 다시 실행하세요.')


def require_on_main(root: Path, commit: str, main_ref: str = 'origin/main') -> None:
    """배포 커밋이 기준 브랜치(main)에 들어 있어야 한다. 병합하지 않은 브랜치에 단 태그는 배포하지 않는다."""
    try:
        base = _git(root, 'rev-parse', '--verify', '--end-of-options', main_ref + '^{commit}')
    except ValueError:
        raise ValueError(f'기준 브랜치 {main_ref}를 찾지 못했습니다. git fetch origin 후 다시 실행하세요.') from None
    try:
        result = subprocess.run(['git', '-C', str(root), 'merge-base', '--is-ancestor', commit, base],
                                capture_output=True)
    except OSError as exc:
        raise ValueError('빌드 원본의 Git 상태를 확인하지 못했습니다.') from exc
    if result.returncode == 1:
        raise ValueError(f'배포할 커밋이 {main_ref}에 없습니다. main에 병합한 커밋만 배포합니다.')
    if result.returncode:
        raise ValueError(f'배포할 커밋과 {main_ref}를 비교하지 못했습니다.')


def deploy_gate(root: Path, source: dict, url: str, *, main_ref: str = 'origin/main',
                allow_rollback: bool = False, attempts: int = 3) -> str:
    """Pages에 올리기 직전 확인. main에 든 커밋이고 공개 앱보다 버전이 낮아지지 않아야 한다.

    옛 태그를 다시 실행하거나 옛 실행을 재시도해 휴대폰 앱이 경고 없이 내려가는 일을 막는다.
    낮은 버전은 allow_rollback(수동 실행의 되돌리기 입력)일 때만 올린다. 같은 버전은 다시 올려도 된다."""
    require_on_main(root, source['commit'], main_ref)
    current = source['mobile_version']
    public = public_version(url, attempts)
    if public is None:
        return f'공개 앱 없음, 첫 배포 {current}'
    if version_key(current) >= version_key(public):
        return f'공개 앱 {public} → {current}'
    if not allow_rollback:
        raise ValueError(f'공개 앱 {public}보다 낮은 {current}입니다. 이전 버전으로 되돌리려면 그 v 태그에서 '
                         '수동 실행하고 "이전 버전으로 되돌리기"를 켜세요.')
    return f'되돌리기 승인, 공개 앱 {public} → {current}'


def github_repo(root: Path) -> str:
    """origin의 GitHub 저장소 이름(소유자/저장소). 주소에 든 인증 정보는 출력하지 않는다."""
    try:
        remote = _git(root, 'remote', 'get-url', 'origin')
    except ValueError:
        remote = ''
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)'
                         r'([\w.-]+/[\w.-]+?)(?:\.git)?/?', remote)
    if not match:
        raise ValueError('origin이 GitHub 저장소 주소가 아니어서 CI 결과를 확인할 수 없습니다.')
    return match[1]


def require_ci_passed(root: Path, commit: str, *, api: str = GITHUB_API, workflow: str = 'ci.yml',
                      attempts: int = 3) -> int:
    """정식 PC 빌드 커밋에 CI 성공 기록이 있어야 한다. GitHub에는 저장소 이름과 커밋 해시만 묻는다.

    성공한 실행 번호를 돌려준다. main·태그·브랜치 수동 실행 어느 것이든 그 커밋으로 시험 전체가 통과했으면 된다."""
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('CI 확인에는 전체 커밋 해시(40자)가 필요합니다.')
    url = (f"{api.rstrip('/')}/repos/{github_repo(root)}/actions/workflows/{workflow}/runs?"
           + urlencode({'head_sha': commit, 'status': 'success', 'per_page': 1}))
    headers = {'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token and urlsplit(api).hostname == 'api.github.com':   # 공개 저장소라 없어도 되고, 있으면 조회 한도만 늘린다
        headers['Authorization'] = f'Bearer {token}'
    error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urlopen(Request(url, headers=headers), timeout=15) as response:
                runs = json.load(response).get('workflow_runs') or []
        except (OSError, ValueError, AttributeError) as exc:
            error = exc
        else:
            run = next((r for r in runs if isinstance(r, dict) and r.get('head_sha') == commit), None)
            if run is None or not isinstance(run.get('id'), int):
                raise ValueError('이 커밋의 CI 통과 기록이 없습니다. main에 올리거나 브랜치 CI를 실행해 통과한 커밋만 정식 빌드합니다.')
            return run['id']
        if attempt + 1 < attempts:
            time.sleep(min(30, 3 * 2 ** attempt))
    raise ValueError(f'GitHub에서 CI 결과를 확인하지 못했습니다({type(error).__name__}). 인터넷 연결을 확인한 뒤 다시 실행하세요.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True, help='배포하기로 정한 전체 Git 커밋 해시')
    parser.add_argument('--version', help='PC·휴대폰의 목표 버전')
    parser.add_argument('--url', help='배포 후 대조할 공개 앱 폴더 URL')
    parser.add_argument('--attempts', type=int, default=1)
    parser.add_argument('--archive', type=Path, help='파일과 해시를 검사할 PC 배포 ZIP')
    parser.add_argument('--export', type=Path, help='공간과 내용 확인 후 복사할 새 ZIP 파일 경로')
    parser.add_argument('--main-ref', help='커밋이 들어 있어야 하는 기준 브랜치 (예: origin/main)')
    parser.add_argument('--ci-passed', action='store_true', help='GitHub에서 이 커밋의 CI 성공 기록을 확인')
    parser.add_argument('--gate', metavar='URL',
                        help='배포 직전: 이 공개 앱의 서비스 워커 버전보다 낮으면 거부 (--main-ref 필요)')
    parser.add_argument('--allow-rollback', action='store_true',
                        help='--gate에서 공개 앱보다 낮은 버전도 허용 (이전 버전으로 되돌리기)')
    args = parser.parse_args()
    if args.export and not args.archive:
        parser.error('--export는 --archive와 함께 사용합니다.')
    if args.gate and not args.main_ref:
        parser.error('--gate는 --main-ref와 함께 사용합니다.')
    if args.allow_rollback and not args.gate:
        parser.error('--allow-rollback은 --gate와 함께 사용합니다.')
    try:
        info = source_info(ROOT, args.commit, args.version)
        count = len(info['mobile_files'])
        summary = f"PC 및 휴대폰 {info['app_version']} · {info['commit']} · 변경 0개"
        if args.gate:
            gate = deploy_gate(ROOT, info, args.gate, main_ref=args.main_ref, allow_rollback=args.allow_rollback)
            summary += f' · {args.main_ref} 포함 · {gate}'
            if gate.startswith('되돌리기'):
                print(f'::warning::휴대폰 앱을 이전 버전으로 되돌립니다. {gate}')
        elif args.main_ref:
            require_on_main(ROOT, info['commit'], args.main_ref)
            summary += f' · {args.main_ref} 포함'
        if args.ci_passed:
            summary += f" · CI 통과 기록 {require_ci_passed(ROOT, info['commit'])}"
        if args.archive:
            digest = verify_archive(args.archive, info, export=args.export)
            print(f'PC ZIP SHA256 {digest}')
        if args.url is not None:
            verify_site(args.url, info, args.attempts)
            summary += f' · 공개 앱 {count}개 파일 일치'
        if (args.url is not None or args.gate) and (dest := os.environ.get('GITHUB_STEP_SUMMARY')):
            with open(dest, 'a', encoding='utf-8') as stream:
                print(summary, file=stream)
        print(summary)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == '__main__':
    main()
