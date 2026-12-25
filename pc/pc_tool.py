#!/usr/bin/env python3
"""동구 대형폐기물 - PC 프로그램

  python pc_tool.py init                 암호화 DB와 PC 키 만들기 (처음 한 번)
  python pc_tool.py serve                업무 화면 열기 → 브라우저에서 http://127.0.0.1:8765
  python pc_tool.py status               기기·묶음·가져오기 현황

시험·자동화용 명령
  python pc_tool.py reg-qr               기기 등록 QR 화면(HTML) 만들기
  python pc_tool.py register-device DGD1.xxxx
  python pc_tool.py make-bundle --device <앞8자> --count 20   가상 접수를 만들어 배정하고 목록 QR 화면 생성
  python pc_tool.py confirm-receipt <묶음 앞8자> <코드>
  python pc_tool.py import-result <파일.dgr>
  python pc_tool.py import-photos <파일.dgp>
  python pc_tool.py backup | restore <파일.dgbak> | reset-admin | purge-photos
  python pc_tool.py import-addr <위치정보요약DB 파일·폴더> --region 동구 [--preview]
  python pc_tool.py purge-pii [--preview]        보유기간 지난 접수 개인정보 파기(가명 처리) · 파기 대장 기록
  python pc_tool.py backup-auto                  백업 공개키로 자동 백업 1회 (비밀번호 불필요)
  python pc_tool.py restore-auto <파일.dgabk> --key <개인키.pem>   자동 백업 복원 (업무 화면을 끄고)
  python pc_tool.py serve --lan --cert cert.pem --key key.pem --allow 10.0.0.0/24 [--host 0.0.0.0] [--hostname 서버이름]
                                                 (선택) 여러 접수 PC용 LAN 모드 — 정보화부서 승인 필요, HTTPS 전용

자료는 SQLCipher로 암호화된 pc/state/pc.db 에 있고, PC 개인키도 그 안에 있다.
DB 키는 운영체제 키 저장소(또는 DG_DB_KEY, 또는 시작할 때 입력)에서 가져온다.
이 프로그램은 업무 자료를 외부로 보내지 않는다. 화면 서버는 이 PC(127.0.0.1)에서만 열린다.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import io
import json
import os
import sys
from pathlib import Path

import qrcode
from qrcode.constants import ERROR_CORRECT_L, ERROR_CORRECT_M, ERROR_CORRECT_Q

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dgpc import service as S, store  # noqa: E402
from sample_data import make_daylist  # noqa: E402

OUT = Path(os.environ.get("DG_OUT", Path(__file__).parent / "out"))
KST = dt.timezone(dt.timedelta(hours=9))


def qr_png_data_uri(text: str, ec: str = "M") -> tuple[str, int]:
    level = {"L": ERROR_CORRECT_L, "M": ERROR_CORRECT_M, "Q": ERROR_CORRECT_Q}[ec]
    q = qrcode.QRCode(error_correction=level, box_size=8, border=4)
    q.add_data(text, optimize=0)  # 기존 등록·전송 문자열은 영숫자, 간편 등록 QR은 바이트 방식
    q.make(fit=True)
    buf = io.BytesIO()
    q.make_image().save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(), q.version


def con():
    return store.connect()


def registration_text() -> str:
    return S.registration_text(con())


def display_html(imgs, short, work_date, ver, count, fps, crew="") -> str:
    data = json.dumps(imgs)
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>목록 전송 {short}</title>
<style>
body{{margin:0;font-family:system-ui,sans-serif;background:#fff;color:#111;display:flex;flex-direction:column;align-items:center}}
header{{padding:12px;text-align:center}} img{{width:min(78vmin,640px);image-rendering:pixelated;margin:8px}}
.n{{font-size:42px;font-weight:700}} .ctl button{{font-size:18px;padding:8px 16px;margin:4px}}
</style>
<header><div>{html.escape(crew)} · {html.escape(work_date)}{f" · {ver}차 목록" if str(ver).isdigit() and int(ver) > 1 else ""}{f" · {count}곳" if count != "" else ""}</div>
<div class="n" id="n"></div></header>
<img id="q" alt="전송 QR">
<div class="ctl"><button id="slow">느리게</button><button id="pause">일시정지</button><button id="fast">빠르게</button>
<span id="fps"></span></div>
<p>휴대폰에서 [오늘 목록 받기]를 누르고 이 화면을 비추세요. 다 받을 때까지 계속 반복됩니다.</p>
<script>
const imgs={data}; let i=0, fps={fps}, run=true, t;
const q=document.getElementById('q'), n=document.getElementById('n'), f=document.getElementById('fps');
function show(){{ q.src=imgs[i]; n.textContent=(i+1)+' / '+imgs.length; f.textContent=fps+'장/초'; }}
function tick(){{ if(run){{ i=(i+1)%imgs.length; show(); }} t=setTimeout(tick, 1000/fps); }}
document.getElementById('slow').onclick=()=>fps=Math.max(1,fps-1);
document.getElementById('fast').onclick=()=>fps=Math.min(10,fps+1);
document.getElementById('pause').onclick=e=>{{run=!run; e.target.textContent=run?'일시정지':'계속';}};
show(); t=setTimeout(tick,1000/fps);
</script></html>"""


# ------------------------------------------------------------------ 명령
def cmd_init(_):
    c = store.connect(create=True)
    made = S.ensure_pc_keys(c)
    print(("PC 키와 암호화 DB를 만들었습니다: " if made else "이미 초기화되어 있습니다: ") + str(store.state_dir() / "pc.db"))


def cmd_reg_qr(_):
    uri, ver = qr_png_data_uri(registration_text(), "M")
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "register.html"
    path.write_text(f"""<!doctype html><meta charset="utf-8"><title>기기 등록 QR</title>
<style>body{{font-family:sans-serif;text-align:center;margin:40px}}img{{width:min(80vmin,520px);image-rendering:pixelated}}</style>
<h1>기기 등록 QR</h1><p>휴대폰 앱 → [기기 등록] → 이 QR을 비추세요. (공개키만 들어 있습니다)</p>
<img src="{uri}" alt="등록 QR"><p>QR 버전 {ver}</p>""", encoding="utf-8")
    print("등록 화면:", path)


def cmd_register_device(a):
    import getpass
    import warnings
    from dgpc import device_approval

    c = con()
    actor = S.ACTOR.set("cli")
    try:
        r = S.register_device(c, a.code, a.label or "")
        print("지문:", r["fingerprint"], "← 휴대폰 화면의 숫자와 같은지 확인하세요", flush=True)
        if a.confirm and not r["confirmed"]:
            username = (a.admin or input("운영 관리자 아이디: ")).strip().lower()
            user = S.one(c, "SELECT id FROM app_user WHERE username=?", (username,))
            if not user or not device_approval.status(c, user["id"])["configured"]:
                raise S.UserError("PC 설정 → 기기에서 운영 관리자 계정의 인증 앱을 먼저 연결하세요.")
            # 숨김 입력을 지원하지 않는 터미널에서는 비밀번호·OTP를 평문으로 읽지 않는다.
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("관리자 비밀번호: ")
                otp = getpass.getpass("관리자 Google OTP 6자리: ")
            device_approval.approve_device(c, user["id"], r["device_id"], password, otp)
            r["confirmed"] = True
    except S.UserError as e:
        sys.exit(str(e))
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        sys.exit("승인 입력이 중단되었습니다. 터미널에서 다시 시도하거나 PC 설정 → 기기에서 승인하세요.")
    finally:
        S.ACTOR.reset(actor)
        c.close()
    print("등록 완료:", r["device_id"])
    print("사용 시작(관리자 승인 완료)" if r["confirmed"] else "지문이 같으면 --confirm 을 붙여 다시 실행하거나 PC 화면 설정 → 기기에서 승인하세요.")


def cmd_make_bundle(a):
    """가상 접수를 PC에 실제로 등록·배정한 뒤 그 배정으로 목록 QR을 만든다 (화면 없이 하는 시험용)."""
    c = con()
    devs = [d for d in S.list_devices(c) if d["id"].startswith(a.device)]
    if len(devs) != 1:
        sys.exit(f"'{a.device}'에 해당하는 기기가 {len(devs)}개입니다.")
    dev = devs[0]["id"]
    crew = next((x for x in S.list_crews(c) if x["device_id"] == dev), None)
    cid = crew["id"] if crew else S.save_crew(c, {"name": f"가상 시험팀 {dev[:4]}", "device_id": dev, "capacity_m3": 30, "shift_end": "18:00"})
    work_date = a.date or dt.datetime.now(KST).date().isoformat()
    sample = make_daylist(a.count, work_date, 1, seed=a.seed)
    stops = []
    reduce = {int(x) for x in (a.reduce or "").split(",") if x.strip().isdigit()}
    for s in sample["stops"]:
        red = {"reduction_code": "NEAR_POOR", "reduction_proof": "서류 확인", "reduction_checker": "시험 확인자"} if s["seq"] in reduce else {}
        r = S.create_request(c, {"name": s["name"], "phone": s["phone"], "address": s["address"], "spot_note": s["spot_note"],
                                 "memo": s["memo"], "planned_date": work_date, "lat": s["lat"], "lon": s["lon"], **red,
                                 "items": [{"fee_rate_id": i["fee_rate_id"], "qty": i["qty"]} for i in s["items"]]})
        stops.append({"request_id": r["id"], "eta": s["eta"]})
    batch = S.confirm_plan(c, work_date, {cid: stops})[0]
    try:
        b = S.make_bundle(c, batch["batch_id"], chunk=a.chunk)
    except S.UserError as e:
        sys.exit(str(e))
    short = b["bundle_id"][:8]
    imgs, vers = [], set()
    for f in b["frames"]:
        uri, v = qr_png_data_uri(f, a.ec)
        imgs.append(uri)
        vers.add(v)
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"bundle_{short}.html"
    path.write_text(display_html(imgs, short, work_date, b["assign_ver"], b["count"], a.fps), encoding="utf-8")
    (OUT / f"bundle_{short}.frames.json").write_text(json.dumps(b["frames"]))
    print(f"묶음 {short}: 접수 {b['count']}건, 암호문 {b['bytes']:,}B, QR {len(b['frames'])}장 "
          f"(조각 {a.chunk}B, 오류복원 {a.ec}, QR 버전 {min(vers)}~{max(vers)})")
    print("표시 화면:", path)


def cmd_confirm_receipt(a):
    try:
        bid = S.confirm_receipt(con(), a.bundle, a.code)
    except S.UserError as e:
        sys.exit(str(e))
    print(f"묶음 {bid[:8]} 모바일 수신 확인 완료")


def cmd_import_result(a):
    try:
        r = S.import_result(con(), Path(a.file).read_bytes(), a.channel)
    except S.UserError as e:
        sys.exit(f"결과 파일 검증 실패: {e}" if "검증" in str(e) else str(e))
    if r.get("duplicate_file"):
        print("이미 가져온 파일입니다. 변경 없음.")
        return
    print("가져오기 결과:", json.dumps({k: r[k] for k in ("applied", "skipped_duplicate", "conflict", "unloads", "field_intakes", "review") if k in r}, ensure_ascii=False))
    print("사진 해시 목록:", r["photos_expected"], "건 (사진 파일은 보안 매체로 별도 회수)")
    print("결과 반영 코드: D-" + (r["release_code"] or ""), "← 휴대폰 [결과 보내기] 화면에 입력하면 반영됨으로 표시됩니다")


def cmd_import_photos(a):
    try:
        r = S.import_photos(con(), Path(a.file).read_bytes())
    except S.UserError as e:
        sys.exit(str(e))
    print("사진 회수:", json.dumps({k: r.get(k) for k in ("recovered", "already", "hash_mismatch", "unexpected")}, ensure_ascii=False))
    print("사진 회수 코드:", ("P-" + r["release_code"]) if r["release_code"] else "발급 안 함(해시 불일치 사진이 있어 휴대폰에서 지우면 안 됨)")


def cmd_status(_):
    import dgpc
    c = con()
    print("[프로그램] 버전", dgpc.__version__)
    print("[기기]")
    for r in S.list_devices(c):
        print("  ", r["id"][:8], r["status"] if r.get("confirmed_at") or r["status"] != "ACTIVE" else "지문 확인 대기", r["registered_at"], r["label"] or "")
    print("[목록 묶음]")
    for r in S.rows(c, "SELECT id, device_id, work_date, assign_ver, chunk_count, receipt_confirmed_at FROM transfer_bundle ORDER BY displayed_at"):
        print("  ", r["id"][:8], r["device_id"][:8], r["work_date"], r["assign_ver"], r["chunk_count"], "수신 확인" if r["receipt_confirmed_at"] else "수신 미확인")
    print("[결과 가져오기]")
    for r in S.rows(c, "SELECT id, channel, imported_at, summary_json FROM result_import ORDER BY imported_at"):
        print("  ", r["id"][:8], r["channel"], r["imported_at"], r["summary_json"])


def _backup_pass(confirm: bool) -> str:
    import getpass
    v = os.environ.get("DG_BACKUP_PASS")
    if v:
        return v
    a = getpass.getpass("백업 비밀번호: ")
    if confirm and getpass.getpass("한 번 더: ") != a:
        sys.exit("두 번 입력한 비밀번호가 다릅니다.")
    return a


def cmd_backup(_):
    c = con()
    S.ACTOR.set("cli")
    try:
        r = S.make_backup(c, _backup_pass(True))
    except S.UserError as e:
        sys.exit(str(e))
    print(f"백업 완료: {r['file']}  ({r['bytes']:,}B, sha256 {r['sha256'][:16]}…)")


def cmd_restore(a):
    from dgpc import store
    print("※ PC 업무 화면(serve)을 끈 상태에서 실행하세요. 기존 DB는 지우지 않고 옆에 보관합니다.")
    if not a.yes and input("계속할까요? (yes 입력): ").strip() != "yes":
        sys.exit("취소했습니다.")
    try:
        lines = restore_backup(a.file, _backup_pass(False), a.osrm_pack)
    except ValueError as e:
        sys.exit(str(e))
    print("\n".join(lines))


# 아래 세 함수는 명령줄(pc_tool)과 실행 앱의 관리 명령(desktop_maintenance)이 함께 쓴다.
# 물음·출력은 부르는 쪽이 맡고, 여기서는 일을 하고 안내 줄만 돌려준다. 업무 화면을 끈 상태에서만 부른다.
def restore_backup(file, password: str, osrm_pack=None) -> list[str]:
    """직접 만든 백업(.dgbak) 복원. 실패하면 ValueError."""
    return _restored(file, store.restore_from(file, password, osrm_pack=osrm_pack), auto=False)


def restore_auto_backup(file, key_file, password: str, osrm_pack=None) -> list[str]:
    """자동 백업(.dgabk) 복원. 개인키 파일을 읽지 못하면 OSError, 그 밖의 실패는 ValueError·UserError."""
    from dgpc import backup
    return _restored(file, backup.restore_auto(Path(file), Path(key_file).read_bytes(), password, osrm_pack=osrm_pack), auto=True)


def _restored(file, result: dict, *, auto: bool) -> list[str]:
    name = os.path.basename(str(file))
    skip = result["number_skip"]
    c = store.connect()
    try:
        S.ACTOR.set("cli")
        with S.tx(c):
            S.audit(c, "backup", name, "RESTORE", {"file": name, "requests": result["requests"], **({"auto": True} if auto else {}),
                                                     **{f"{kind}_skip": count for kind, count in skip.items()}})
    finally:
        c.close()
    lines = [f"복원 완료: 접수 {result['requests']}건." + (f" 이전 DB 보관: {result['kept']}" if result["kept"] else "")]
    if state := result["road_state"]:
        lines.append(f"도로망 복원 완료: 기준 팩 {state['base_fingerprint'][:12]} · 적용판 {state['active_id']} · 이전판 {state['previous_id'] or '없음'}")
        if result["kept_roads"]:
            lines.append(f"복원 전 도로 자료 보관: {result['kept_roads']}")
    else:
        lines.append("이 백업에는 적용 도로망이 없습니다. 업무 시작 전에 별도 보관한 도로 통행 정보와 기준 팩을 확인하세요.")
    numbers = "접수번호·부과번호·목록 갱신본 번호" if "receipt" in skip else "목록 갱신본 번호"
    lines.append(f"백업 뒤에 이미 나간 번호와 겹치지 않게 {numbers}를 1,000개 넘게 건너뜁니다. 번호가 중간에 비는 것은 정상입니다. "
                 "이미 보낸 날짜의 목록은 배정을 다시 확정해 새 QR로 보내세요.")
    lines.append("백업 뒤에 받은 결과 파일(.dgr)과 사진 파일(.dgp)을 모두 다시 올리세요(이미 있는 기록은 건너뜀). "
                 "백업 뒤에 발급한 현장 업무 QR의 결과 파일은 받을 수 없으니 접수 상세의 [수거 처리]에 직접 입력하세요.")
    return lines


NO_ADMIN = "해당 관리자 아이디가 없습니다."


def admin_exists(username: str) -> bool:
    c = con()
    try:
        S.migrate_legacy_login(c)
        return bool(S.one(c, "SELECT 1 AS x FROM app_user WHERE username=? AND role='ADMIN'", (username,)))
    finally:
        c.close()


def reset_admin(username: str, password: str) -> str:
    """관리자 임시 비밀번호 재설정(다음 로그인 때 바꾸게 함). 변경 이력에 남는다. 실패하면 UserError."""
    import getpass
    c = con()
    try:
        S.migrate_legacy_login(c)
        u = S.one(c, "SELECT id FROM app_user WHERE username=? AND role='ADMIN'", (username,))
        if not u:
            raise S.UserError(NO_ADMIN)
        S.ACTOR.set("cli")
        S.set_password(c, u["id"], password, must_change=True)
        with S.tx(c):
            c.execute("UPDATE app_user SET active=1 WHERE id=?", (u["id"],))
            S.audit(c, "user", u["id"], "RESET_ADMIN_CLI", {"username": username, "os_user": getpass.getuser()[:40]})
    finally:
        c.close()
    return "재설정했습니다. 다음 로그인 때 새 비밀번호로 바꾸게 됩니다."


def cmd_reset_admin(a):
    """관리자 비밀번호를 잊었을 때: 이 PC의 업무용 Windows 계정(키 저장소에 DB 키가 있는 계정)에서만 열린다. 변경 이력에 남는다."""
    import getpass
    if not admin_exists(a.username):
        sys.exit(NO_ADMIN)  # 없는 아이디면 비밀번호를 묻기 전에 알린다
    pw = os.environ.get("DG_NEW_PASS") or getpass.getpass("새 임시 비밀번호(10자 이상): ")
    try:
        print(reset_admin(a.username, pw))
    except S.UserError as e:
        sys.exit(str(e))


def cmd_purge_photos(_):
    c = con()
    S.ACTOR.set("cli")
    r = S.purge_photos(c)
    print(f"사진 {r['count']}장 정리 ({r['bytes']:,}B)")


def cmd_vacuum(_):
    """(서버를 끈 상태에서) DB를 빈 공간 돌려주기 가능(auto_vacuum=INCREMENTAL)으로 바꾸고 한 번 정리한다. 큰 DB는 몇 분 걸릴 수 있다.
    v0.13부터 새로 만든 DB는 처음부터 INCREMENTAL이고, 파기·사진 정리 뒤 서버가 조금씩 공간을 돌려준다."""
    c = con()
    before = c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0]
    mode = c.execute("PRAGMA auto_vacuum").fetchone()[0]
    if mode != 2:
        c.execute("PRAGMA auto_vacuum = INCREMENTAL")
    c.execute("VACUUM")
    after = c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0]
    print(f"정리했습니다: {before:,}B → {after:,}B (auto_vacuum={c.execute('PRAGMA auto_vacuum').fetchone()[0]}, 2=INCREMENTAL)")


def cmd_import_addr(a):
    """행안부 도로명주소 위치정보요약DB(압축을 푼 .txt, 폴더면 안의 *.txt 모두) → 이 PC의 암호화 DB (외부 전송 없음)"""
    from pathlib import Path
    from dgpc import geo
    c = con()
    S.ACTOR.set("cli")
    cols = geo.parse_columns_arg(a.columns) if a.columns else None
    files = sorted(Path(a.path).glob("*.txt")) if Path(a.path).is_dir() else [Path(a.path)]
    total = 0
    for f in files:
        try:
            info = S.import_addr_points(c, f.read_bytes(), a.region, cols, preview=a.preview)
        except S.UserError as e:
            print(f"{f.name}: {e}")
            continue
        print(f"{f.name}: 열 배치 {info['columns']} · 구분자 '{info['delimiter']}' · {info['count']:,}건"
              + (" · 도로명코드 있음(행안부 검색 결과와 정확히 맞춤)" if info.get("has_codes") else " · 도로명코드 없음"))
        for x in info["sample"][:3]:
            print(f"   예) {x['sigungu']} {x['road']} {x['main']}{'-' + str(x['sub']) if x['sub'] else ''} → {x['lat']:.6f}, {x['lon']:.6f}")
        total += info["count"]
    print(("미리보기 " if a.preview else "가져오기 ") + f"합계 {total:,}건" + ("" if a.preview else f" · DB 전체 {S.addr_stats(c)['count']:,}건"))


def cmd_import_solo(a):
    """휴대폰 단독 방식 백업(.dgb) → PC 원본"""
    import getpass
    pw = os.environ.get("DG_SOLO_PASS") or getpass.getpass("휴대폰 백업 비밀번호: ")
    c = con()
    S.ACTOR.set("cli")
    crew = None
    if a.crew:
        row = S.one(c, "SELECT id FROM crew WHERE name=? OR id=?", (a.crew, a.crew))
        crew = row["id"] if row else sys.exit("없는 수거팀입니다.")
    try:
        r = S.import_solo(c, Path(a.file).read_bytes(), pw, crew, preview=a.preview)
    except S.UserError as e:
        sys.exit(str(e))
    print(("미리보기: " if a.preview else "옮김: ") + json.dumps(r, ensure_ascii=False))


def cmd_seed_dongs(_):
    """시험용 가상 행정동(가상1동~가상3동)을 넣는다. 실제 운영 DB에는 쓰지 말 것."""
    from sample_data import seed_dongs
    c = con()
    ids = seed_dongs(c)
    print(f"가상 행정동 {len(ids)}개를 넣었습니다 (이미 있던 이름은 건너뜀).")


def cmd_serve(a):
    from dgpc import server
    lan = None
    if a.lan:
        try:
            lan = server.lan_config(a.cert, a.key, a.allow, a.hostname)
        except ValueError as e:
            sys.exit(f"LAN 모드를 시작하지 않았습니다: {e}")
    elif a.cert or a.key or a.allow:
        sys.exit("--cert/--key/--allow 는 --lan 과 함께만 씁니다. (기본은 이 PC에서만 열림)")
    server.serve(a.port, lan, a.host)


def cmd_purge_pii(a):
    from dgpc import privacy
    c = con()
    S.ACTOR.set("cli")
    if a.preview:
        p = privacy.purge_preview(c)
        print(f"보유기간 {p['retention_years']}년 · 기준일 {p['cutoff']} 이전 {p['basis']} · 대상 {p['count']}건 (미리보기, 바꾸지 않음)")
        return
    r = privacy.purge_pii(c, trigger="CLI")
    print(f"개인정보 파기(가명 처리) {r['count']}건 · 기준일 {r['cutoff']} (보유기간 {r['retention_years']}년). 파기 대장에 기록했습니다.")
    print("※ 이전 백업 파일에는 그때의 개인정보가 남아 있습니다. 백업 보관 기간에 따라 지우세요.")


def cmd_backup_auto(_):
    from dgpc import backup
    c = con()
    S.ACTOR.set("cli")
    r = backup.make_auto(c, "CLI")
    if not r["ok"]:
        sys.exit(r.get("error") or "자동 백업 실패")
    print(f"자동 백업: {r['file']} ({r['bytes']:,}B, 키 지문 {r['fpr']})" + (f" · 두 번째 위치 {'확인' if r['dest2']['ok'] else '실패'}" if r.get("dest2") else ""))


def cmd_restore_auto(a):
    import getpass
    from dgpc import backup
    print("※ PC 업무 화면(serve)을 끈 상태에서 실행하세요. 기존 DB는 지우지 않고 옆에 보관합니다.")
    if not a.yes and input("계속할까요? (yes 입력): ").strip() != "yes":
        sys.exit("취소했습니다.")
    pw = os.environ.get("DG_BACKUP_PASS") or getpass.getpass("백업 개인키 보호 비밀번호: ")
    try:
        lines = restore_auto_backup(a.file, a.key, pw, a.osrm_pack)
    except (S.UserError, ValueError) as e:
        sys.exit(str(e))
    print("\n".join(lines))


def main(argv=None):
    p = argparse.ArgumentParser(description="동구 대형폐기물 PC 프로그램")
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("init").set_defaults(fn=cmd_init)
    sv = s.add_parser("serve"); sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--lan", action="store_true", help="(선택) 같은 망의 다른 접수 PC에 HTTPS로 열기 — 정보화부서 승인 필요")
    sv.add_argument("--cert"); sv.add_argument("--key"); sv.add_argument("--allow", help="허용 IP 대역, 쉼표로 (예: 10.0.0.0/24,10.0.1.15/32)")
    sv.add_argument("--host", help="LAN 모드에서 묶을 주소 (기본 0.0.0.0)"); sv.add_argument("--hostname", help="Host 헤더로 허용할 서버 이름 (기본: 이 PC 이름)")
    sv.set_defaults(fn=cmd_serve)
    s.add_parser("reg-qr").set_defaults(fn=cmd_reg_qr)
    r = s.add_parser("register-device"); r.add_argument("code"); r.add_argument("--label")
    r.add_argument("--confirm", action="store_true", help="지문을 대조한 뒤 관리자 비밀번호와 인증 앱 번호로 사용 승인")
    r.add_argument("--admin", help="승인할 운영 관리자 아이디 (생략하면 직접 입력)")
    r.set_defaults(fn=cmd_register_device)
    m = s.add_parser("make-bundle")
    m.add_argument("--device", required=True); m.add_argument("--count", type=int, default=20)
    m.add_argument("--date"); m.add_argument("--chunk", type=int, default=700)
    m.add_argument("--ec", choices=["L", "M", "Q"], default="M"); m.add_argument("--fps", type=int, default=3)
    m.add_argument("--seed", type=int, default=7)
    m.add_argument("--reduce", default="", help="감면(차상위 50%%)을 줄 순번들, 예: 2,5 (시험용)")
    m.set_defaults(fn=cmd_make_bundle)
    c = s.add_parser("confirm-receipt"); c.add_argument("bundle"); c.add_argument("code"); c.set_defaults(fn=cmd_confirm_receipt)
    i = s.add_parser("import-result"); i.add_argument("file")
    i.add_argument("--channel", choices=["MAIL", "QR", "USB"], default="MAIL"); i.set_defaults(fn=cmd_import_result)
    ip = s.add_parser("import-photos"); ip.add_argument("file"); ip.set_defaults(fn=cmd_import_photos)
    s.add_parser("status").set_defaults(fn=cmd_status)
    s.add_parser("backup").set_defaults(fn=cmd_backup)
    rs = s.add_parser("restore"); rs.add_argument("file"); rs.add_argument("--yes", action="store_true"); rs.set_defaults(fn=cmd_restore)
    rs.add_argument("--osrm-pack", type=Path, help="도로망이 포함된 백업의 기준 도로 팩 폴더")
    ra = s.add_parser("reset-admin"); ra.add_argument("--username", default="admin"); ra.set_defaults(fn=cmd_reset_admin)
    s.add_parser("purge-photos").set_defaults(fn=cmd_purge_photos)
    s.add_parser("vacuum", help="(서버 끈 상태) DB 빈 공간 정리·조금씩 돌려주기 켜기").set_defaults(fn=cmd_vacuum)
    pp = s.add_parser("purge-pii"); pp.add_argument("--preview", action="store_true"); pp.set_defaults(fn=cmd_purge_pii)
    s.add_parser("backup-auto").set_defaults(fn=cmd_backup_auto)
    rsa = s.add_parser("restore-auto"); rsa.add_argument("file"); rsa.add_argument("--key", required=True); rsa.add_argument("--yes", action="store_true")
    rsa.add_argument("--osrm-pack", type=Path, help="도로망이 포함된 백업의 기준 도로 팩 폴더")
    rsa.set_defaults(fn=cmd_restore_auto)
    ia = s.add_parser("import-addr"); ia.add_argument("path"); ia.add_argument("--region", default="", help="시군구명 거르기 (예: 동구)")
    ia.add_argument("--columns", help="열 번호 직접 지정 (예: road=7,main=9,sub=10,x=16,y=17,sigungu=4)")
    ia.add_argument("--preview", action="store_true"); ia.set_defaults(fn=cmd_import_addr)
    s.add_parser("seed-sample-dongs", help="시험용 가상 행정동 넣기").set_defaults(fn=cmd_seed_dongs)
    so = s.add_parser("import-solo"); so.add_argument("file"); so.add_argument("--crew"); so.add_argument("--preview", action="store_true"); so.set_defaults(fn=cmd_import_solo)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
