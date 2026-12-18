"""Windows GUI 배포판 생성: python tools/build_desktop.py

사전 설치: python -m pip install --require-hashes -r tools/requirements-desktop.txt
실행 의존성은 pc/requirements.txt를 사용한다. 빌드 결과만 build/desktop, dist/desktop에 쓴다.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

if __package__:
    from . import release_check
else:
    import release_check

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build" / "desktop"
DIST = ROOT / "dist" / "desktop"
DATA_JSON = ("fee_table.json", "labels.json", "item_handling.json", "dong_centers.json")
PUBLIC_ICONS = ("icon.svg", "icon-180.png", "icon-192.png", "icon-512.png")
PRIVATE_DIRS = {"state", "out", "logs", "backups", "pre-migration", "tests", "shots", ".git", ".venv", "__pycache__"}
PRIVATE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".dgr", ".dgp", ".dgb", ".dgbak", ".dgabk", ".dgintake",
                    ".pem", ".key", ".pfx", ".p12", ".y4m", ".log"}


def allowed_web_files() -> set[str]:
    """서버 코드를 실행하지 않고 현재 정적 파일 허용 목록만 읽는다."""
    tree = ast.parse((ROOT / "pc/dgpc/server.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "WEB_ALLOWED" for t in node.targets):
            names = ast.literal_eval(node.value)
            if isinstance(names, set) and all(isinstance(name, str) for name in names):
                return names
    raise ValueError("서버의 WEB_ALLOWED 정적 자산 목록을 확인하지 못했습니다.")


def asset_files() -> list[Path]:
    """업무 자료가 있는 저장소 전체가 아니라 실행에 필요한 공개 자산만 선택한다."""
    files = [path for path in (ROOT / "pc/ui").rglob("*") if path.is_file()
             and (path.suffix in {".js", ".css", ".html", ".woff2"} or path.name == "LICENSE-PretendardGOV.txt")]
    files += [ROOT / "web" / name for name in sorted(allowed_web_files())]
    files += [ROOT / "web/icons" / name for name in PUBLIC_ICONS]
    files += [ROOT / "data" / name for name in DATA_JSON]
    files += [ROOT / "data" / name for name in ("print_streets.json.gz", "print_streets.SOURCES.md")]
    files += [ROOT / "data/report_templates" / name for name in ("monthly.xlsx", "ledger.odt")]
    for path in files:
        if not path.resolve().is_relative_to(ROOT) or not path.is_file():
            raise ValueError("배포 자산이 없거나 저장소 바깥을 가리킵니다: " + str(path))
    # 공유 지도 라이브러리의 배포 고지도 함께 보관한다.
    files += [ROOT / "web/vendor/maplibre/LICENSE.txt"]
    return sorted(set(files))


def asset_datas() -> list[tuple[str, str]]:
    return [(str(path), path.relative_to(ROOT).parent.as_posix()) for path in asset_files()]


def runtime_distributions() -> list[str]:
    from packaging.requirements import Requirement
    names = []
    for line in (ROOT / "pc/requirements.txt").read_text(encoding="utf-8").splitlines():
        if re.match(r"^[A-Za-z0-9_.-]+==", line):
            requirement = Requirement(line.rstrip(" \\"))
            if not requirement.marker or requirement.marker.evaluate():
                names.append(requirement.name)
    return sorted(set(names))


def assert_public_files(directory: Path) -> list[Path]:
    files = sorted(path for path in directory.rglob("*") if path.is_file())
    for path in files:
        relative = path.relative_to(directory)
        lower = path.name.lower()
        if (any(part.lower() in PRIVATE_DIRS for part in relative.parts)
                or path.suffix.lower() in PRIVATE_SUFFIXES or ".db-" in lower
                or lower.startswith((".env", "pc.db.")) or lower == "derive_vectors.json"):
            raise ValueError("배포 폴더에 업무 자료·키·시험 파일이 포함되어 ZIP을 만들지 않습니다: " + relative.as_posix())
    return files


def zip_distribution(directory: Path, destination: Path) -> None:
    files = assert_public_files(directory)  # 파일을 검사한 뒤에만 ZIP을 연다.
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in files:
            archive.write(path, (Path(directory.name) / path.relative_to(directory)).as_posix())


def osrm_pack_files(source: Path) -> list[Path]:
    assert_public_files(source)
    sys.path.insert(0, str(ROOT / 'pc'))
    try:
        from dgpc.osrm import pack_files
        return pack_files(source)
    finally:
        sys.path.pop(0)


def copy_osrm_pack(source: Path, app: Path) -> None:
    files = osrm_pack_files(source)
    for relative in files:
        destination = app / 'osrm-pack' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, destination)


def osrm_edit_kit_files(source: Path, pack: Path) -> list[Path]:
    assert_public_files(source)
    sys.path.insert(0, str(ROOT / 'pc'))
    try:
        from desktop_road_build import graph_fingerprint, kit_files
        return kit_files(source, graph_fingerprint(pack))
    finally:
        sys.path.pop(0)


def sha256_file(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_release_info(directory: Path, verified_source: dict | None = None) -> None:
    distributions = {}
    licenses = ["동구 대형폐기물 PC — 포함된 외부 구성 요소", ""]
    for name in runtime_distributions():
        distribution = metadata.distribution(name)
        distributions[name] = distribution.version
        license_name = distribution.metadata.get("License-Expression") or distribution.metadata.get("License") or "포함된 dist-info 고지 참조"
        licenses.append(f"{name} {distribution.version}\n{license_name}\n")
    if (directory / 'osrm-pack').is_dir():
        licenses.append('OSRM 및 OpenStreetMap 도로 자료\nosrm-pack/SOURCES.md · osrm-pack/licenses 참조\n')
    if (directory / 'osrm-edit-kit').is_dir():
        licenses.append('도로 통행 편집용 도구와 원본 도로 자료\nosrm-edit-kit/SOURCES.md · osrm-edit-kit/licenses 참조\n')
    (directory / "THIRD-PARTY.txt").write_text("\n".join(licenses), encoding="utf-8")
    (directory / "사용안내.txt").write_text(
        "Donggu-PC.exe를 실행하세요. Python이나 터미널 명령은 필요하지 않습니다.\n"
        "_internal과 동봉된 osrm-pack 폴더를 포함해 압축 해제 폴더 전체를 함께 보관하세요.\n"
        "업무 자료 위치는 실행 앱에 표시됩니다. 기존 자료는 자료 폴더 선택으로 연결하세요.\n"
        "새 버전을 받을 때 프로그램 폴더만 교체하고 업무 자료 폴더는 삭제하지 마세요.\n\n"
        "0.14.72는 기존 장부를 열면 구조를 23으로 갱신합니다. 이전 프로그램은 갱신된 장부를 열 수 없습니다.\n"
        "먼저 암호화 백업과 복구 수단을 확인하세요. 이전판으로 돌아갈 때는 변경 전 백업을 별도 자료 폴더에 복구하세요.\n\n"
        "본청과 동에서 각각 업무 PC를 실행할 때는 PC마다 별도의 업무 자료 폴더를 사용하세요.\n"
        "기관망에서 자료를 주고받으려면 양쪽 PC의 운영 관리자가 설정 → PC 간 동기화에서 연결카드와 공유할 동을 확인하세요. "
        "두 PC가 함께 켜지면 그동안 접수한 내용이 교환됩니다.\n",
        encoding="utf-8-sig")
    (directory / "PC 접속 점검.cmd").write_bytes(
        b'@echo off\r\nstart "" "%~dp0Donggu-PC.exe" --check-connection\r\n')
    (directory / "접속점검안내.txt").write_text(
        "같은 기관·와이파이의 다른 PC에서 접속을 확인하는 방법\n\n"
        "1. 서버 PC 실행 앱에서 서버 종료 후 접속 설정을 여세요.\n"
        "2. 기관망 HTTPS, 기관에서 신뢰하는 인증서·개인키, 인증서의 접속 이름, 허용 IP 대역을 설정하세요.\n"
        "3. 저장 후 재실행하고 접속 주소를 복사하세요. 기존 바로가기의 명시적 포트도 확인하세요.\n"
        "4. 프로그램 폴더 전체를 다른 PC로 복사하고 ‘PC 접속 점검.cmd’를 실행해 주소를 입력하세요.\n"
        "5. 이 점검은 실행한 PC에서 대상 서버 응답을 확인합니다. 서버 PC의 성공만으로 다른 PC 접속은 확인되지 않습니다.\n"
        "인증서 오류는 신뢰·이름·유효기간을 확인하세요. 검증 생략이나 HTTP 전환은 지원하지 않습니다.\n"
        "연결 실패는 서버 상태·주소·허용 IP·기관 방화벽·망 분리를 담당자와 확인하세요. 프로그램이 방화벽을 자동 변경하지 않습니다.\n"
        "실행창의 ‘운영 진단’에서 저장공간을 확인하고 안전한 보고서를 저장할 수 있습니다. 로그 원문·키·업무 자료는 보고서에 포함하지 않습니다.\n"
        "명령행 보고서: Donggu-PC.exe --check-connection https://서버이름:8766/ --check-output 점검.json\n"
        "점검 전용 모드는 업무 자료나 비밀번호를 열지 않으며 서버를 실행하지 않습니다.\n",
        encoding="utf-8-sig")
    manifest = {"python": sys.version.split()[0], "pyinstaller": metadata.version("pyinstaller"),
                "runtime_distributions": distributions, "files": {}, "release_verified": verified_source is not None}
    if verified_source is not None:
        manifest.update(verified_source)
    for path in assert_public_files(directory):
        manifest["files"][path.relative_to(directory).as_posix()] = {
            "bytes": path.stat().st_size, "sha256": sha256_file(path)}
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_dist_dir(directory: Path | None = None) -> Path:
    """상대 경로는 저장소 기준이며 실제 출력은 dist/desktop 내부로 제한한다."""
    selected = Path(directory) if directory is not None else DIST
    if not selected.is_absolute():
        selected = ROOT / selected
    selected = selected.resolve()
    boundary = ROOT.resolve() / "dist" / "desktop"
    if not selected.is_relative_to(boundary):
        raise ValueError("배포 출력 경로는 저장소의 dist/desktop 안이어야 합니다.")
    return selected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, help="dist/desktop 내부의 배포 출력 폴더 (상대 경로는 저장소 기준)")
    parser.add_argument("--osrm-pack", type=Path, help="동봉할 Windows OSRM 및 광주권 MLD 자료 팩 폴더")
    parser.add_argument("--osrm-edit-kit", type=Path, help="동봉 도로 팩과 같은 원본 및 Windows 도로 편집 도구 폴더")
    parser.add_argument("--release-commit", help="정식 배포 기준의 전체 커밋 해시. 미지정 시 시험 빌드")
    parser.add_argument("--release-version", help="목표 버전. --release-commit과 함께 지정")
    parser.add_argument("--ci-build", action="store_true",
                        help="GitHub Actions 시험 중 빌드 전용: 아직 없는 main 포함·CI 통과 기록 확인을 건너뜀")
    args = parser.parse_args()
    if args.release_version is not None and not args.release_commit:
        parser.error("--release-version과 함께 --release-commit을 지정하세요.")
    if args.ci_build and os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("--ci-build는 GitHub Actions 안에서만 씁니다. 정식 빌드는 main에 들어가 CI를 통과한 커밋으로 하세요.")
    distribution = resolve_dist_dir(args.dist_dir)
    app = distribution / "Donggu-PC"
    if not app.resolve().is_relative_to(distribution):
        raise ValueError("기존 앱 폴더가 선택한 배포 출력 바깥을 가리킵니다.")
    pack = args.osrm_pack
    extra_bytes = 0
    if pack is not None:
        pack = (ROOT / pack).resolve()
        if pack.is_relative_to(app) or app.is_relative_to(pack):
            raise ValueError('OSRM 팩 입력은 빌드가 다시 만드는 프로그램 폴더와 분리해 주세요.')
        extra_bytes += sum((pack / path).stat().st_size for path in osrm_pack_files(pack))
    edit_kit = args.osrm_edit_kit
    edit_files = []
    if edit_kit is not None:
        if pack is None:
            parser.error('--osrm-edit-kit과 함께 --osrm-pack을 지정해 주세요.')
        edit_kit = (ROOT / edit_kit).resolve()
        if edit_kit.is_relative_to(app) or app.is_relative_to(edit_kit):
            raise ValueError('도로 편집 입력은 빌드가 다시 만드는 프로그램 폴더와 분리해 주세요.')
        edit_files = osrm_edit_kit_files(edit_kit, pack)
        extra_bytes += sum((edit_kit / path).stat().st_size for path in edit_files)
    verified = None
    if args.release_commit is not None:
        verified = release_check.preflight(ROOT, distribution, args.release_commit, args.release_version,
                                           extra_bytes=extra_bytes)
        print(f"배포 기준 {verified['app_version']} · {verified['commit']} · 변경 0개")
        if args.ci_build:
            print("CI 시험 빌드: main 포함·CI 통과 기록 확인 생략")
        else:
            # 시험을 거치지 않았거나 병합 안 된 커밋이 업무 PC 배포판이 되지 않게 한다. 빌드 전에 확인한다.
            release_check.require_on_main(ROOT, verified["commit"])
            run = release_check.require_ci_passed(ROOT, verified["commit"])
            print(f"origin/main 포함 · CI 통과 기록 {run}")
        print("현재 바로가기 대상 (변경 없음) " + release_check.shortcut_target())
        print("배포 출력 " + str(distribution), flush=True)
    else:
        print("시험 빌드입니다. 배포하려면 --release-commit과 --release-version으로 기준을 확인하세요.")
    if app.exists():
        assert_public_files(app)  # --noconfirm이 기존 폴더를 정리하기 전에 업무 자료를 보호한다.
    if sys.platform != "win32":
        raise SystemExit("Windows 배포판은 Windows에서 빌드하세요.")
    try:
        version = metadata.version("pyinstaller")
    except metadata.PackageNotFoundError:
        raise SystemExit("먼저 고정 빌드 도구를 설치하세요: python -m pip install --require-hashes -r tools/requirements-desktop.txt")
    if version != "6.22.3":
        raise SystemExit("고정된 PyInstaller 6.22.3이 필요합니다. tools/requirements-desktop.txt를 사용하세요.")
    if not (ROOT / "pc/desktop.py").is_file():
        raise SystemExit("pc/desktop.py 실행 앱 진입점이 없습니다.")
    for target in (BUILD, distribution):
        if not target.resolve().is_relative_to(ROOT):
            raise SystemExit("빌드 결과 경로가 저장소 바깥입니다.")
        target.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    with Image.open(ROOT / "web/icons/icon-512.png") as icon:
        icon.save(BUILD / "Donggu-PC.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(distribution),
                    "--workpath", str(BUILD / "work"), str(ROOT / "tools/desktop.spec")], cwd=ROOT, check=True)
    if pack is not None:
        copy_osrm_pack(pack, app)
    if edit_kit is not None:
        for relative in edit_files:
            destination = app / 'osrm-edit-kit' / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(edit_kit / relative, destination)
        osrm_edit_kit_files(app / 'osrm-edit-kit', app / 'osrm-pack')
    if verified is not None:
        if release_check.source_info(ROOT, args.release_commit, args.release_version) != verified:
            raise ValueError("빌드 도중 배포 기준이 달라졌습니다.")
        write_release_info(app, verified)
        size = sum(path.stat().st_size for path in app.rglob('*') if path.is_file())
        release_check.require_space(distribution, size + 256 * release_check.MIB)
    else:
        write_release_info(app)
    archive = distribution / "Donggu-PC-windows-x64.zip"
    zip_distribution(app, archive)
    print("실행 앱: " + str(app / "Donggu-PC.exe"))
    print("배포 ZIP: " + str(archive))
    print("ZIP SHA256: " + sha256_file(archive))


if __name__ == "__main__":
    main()
