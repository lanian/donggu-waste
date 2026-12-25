"""자동 백업: 백업 공개키로 암호화(비밀 없이 무인 실행) · 두 번째 보관 위치 복사 확인 · 세대 보관 · 기간 지난 백업 정리.

방식
- 설정에서 백업 키 쌍(X25519)을 만든다. 개인키는 백업 비밀번호로 암호화한 파일(PEM)로 한 번만 내려받아 오프라인 보관하고,
  PC에는 공개키만 남긴다. 그래서 자동 백업 때 비밀번호가 필요 없고, PC에 비밀번호를 저장하지도 않는다.
- 자동 백업 파일(.dgabk) = 'DGAB1' | 공개키 지문 8B | 임시 공개키 32B | nonce 12B | 길이 2B | 감싼 DB 비밀값 | SQLCipher 백업 바이트.
  매번 새 임의 비밀값으로 SQLCipher 백업을 만들고, 그 비밀값을 ECDH(X25519)+HKDF로 만든 키로 AES-GCM 암호화해 앞에 붙인다.
- 복원: 개인키 파일 + 백업 비밀번호 → 비밀값 → 기존 복원 절차(store.restore_from).
- 보관: 자동 백업은 최근 N일(하루 1개)·최근 M개월(달마다 1개)만 남기고, 수동·자동 모두 정한 일수(기본 90일)가 지나면 지운다.
  예전 백업 파일 안에도 그때의 개인정보가 들어 있으므로, 개인정보 파기와 별개로 이 보관 기간에 따라 지워야 한다.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import secrets
import shutil
import socket
import time
import struct
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from dgpc import core as C, settings as SR, store

MAGIC = b"DGAB1"
CONF_KEYS = ("backup_auto", "backup_time", "backup_dest2", "backup_keep_daily", "backup_keep_monthly", "backup_retention_days")  # 기본값은 settings.py
_NAME_RE = re.compile(r"donggu-(?:backup|auto)-(\d{8})-(\d{6})(?:-\d+)?(?:-[a-f0-9]{24}-[a-f0-9]{16})?\.(dgbak|dgabk)$")
AUTO_RETRY_AFTER = dt.timedelta(hours=1)  # 자동 백업이 실패하면 이만큼 뒤에 다시 시도


def conf(con) -> dict:
    return {k: C.get_setting(con, k) for k in CONF_KEYS}


@SR.contribute("backup")
def _settings_part(con) -> dict:
    return conf(con)


def save_settings(con, data: dict):
    """호출하는 쪽이 트랜잭션을 연다."""
    if "backup_auto" in data:
        C.set_setting(con, "backup_auto", bool(data["backup_auto"]))
    if "backup_time" in data:
        t = (data["backup_time"] or "").strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
            raise C.UserError("자동 백업 시각은 HH:MM 형식입니다.")
        C.set_setting(con, "backup_time", t)
    if "backup_dest2" in data:
        b = (data["backup_dest2"] or "").strip()
        if b and not Path(b).is_absolute():
            raise C.UserError("두 번째 보관 위치는 전체 경로로 적어 주세요 (예: \\\\서버\\백업, E:\\동구백업).")
        old = C.get_setting(con, "backup_dest2") or ""
        if b != old:  # 백업 사본이 어디로 가는지 바뀜 → 경로를 이력에 남긴다
            C.audit(con, "backup", "dest2", "DEST2", {"from": old[:200], "to": b[:200]})
        C.set_setting(con, "backup_dest2", b)
    for k, lo, hi, what in (("backup_keep_daily", 1, 365, "일별 보관 개수"), ("backup_keep_monthly", 0, 120, "월별 보관 개수"), ("backup_retention_days", 7, 3650, "백업 보관 일수")):
        if k in data:
            try:
                n = int(data[k])
            except (TypeError, ValueError):
                raise C.UserError(f"{what}를 숫자로 적어 주세요.")
            if not lo <= n <= hi:
                raise C.UserError(f"{what}는 {lo}~{hi} 사이입니다.")
            C.set_setting(con, k, n)


# ------------------------------------------------------------------ 수동 백업 (비밀번호로 암호화한 .dgbak)
def backup_dir(con) -> Path:
    b = C.get_setting(con, "backup_dir")
    return Path(b) if b else store.state_dir() / "backups"


def make_backup(con, passphrase: str) -> dict:
    dest = backup_dir(con) / f"donggu-backup-{dt.datetime.now(C.KST).strftime('%Y%m%d-%H%M%S')}.dgbak"
    try:
        store.backup_to(con, dest, passphrase)
    except ValueError as e:
        raise C.UserError(str(e))
    h = _sha(dest)  # 큰 백업도 메모리에 다 올리지 않고 조각으로 해시
    with C.tx(con):
        C.audit(con, "backup", dest.name, "BACKUP", {"file": dest.name, "bytes": dest.stat().st_size, "sha256": h[:16]})
        C.set_setting(con, "last_backup_at", C.now())
    return {"file": str(dest), "name": dest.name, "bytes": dest.stat().st_size, "sha256": h}


def list_backups(con) -> list[dict]:
    d = backup_dir(con)
    if not d.exists():
        return []
    files = sorted([*d.glob("*.dgbak"), *d.glob("*.dgabk")], key=lambda f: f.stat().st_mtime, reverse=True)
    return [{"name": f.name, "bytes": f.stat().st_size, "auto": f.suffix == ".dgabk",
             "at": dt.datetime.fromtimestamp(f.stat().st_mtime, C.KST).strftime("%Y-%m-%d %H:%M")} for f in files]


BACKUP_NAME_RE = re.compile(r"^donggu-(?:backup|auto)-\d{8}-\d{6}(?:-\d{1,3})?(?:-[a-f0-9]{24}-[a-f0-9]{16})?\.(?:dgbak|dgabk)$")


def backup_path(con, name: str, ext: str) -> Path:
    """백업 파일 이름 검사(정한 이름 형식만) + 실제 경로가 백업 폴더 바로 안인지 확인."""
    if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name) or not name.endswith(ext):
        raise C.UserError("백업 파일 이름이 올바르지 않습니다.")
    d = backup_dir(con).resolve()
    p = (d / name).resolve()
    if p.parent != d:
        raise C.UserError("백업 파일 이름이 올바르지 않습니다.")
    return p


def verify_backup(con, name: str, passphrase: str) -> dict:
    path = backup_path(con, name, ".dgbak")
    if not passphrase:
        raise C.UserError("백업 비밀번호를 넣어 주세요.")
    try:
        bcon, n = store.open_backup(path, passphrase)
    except ValueError as e:
        raise C.UserError(str(e))
    bcon.close()
    return {"ok": True, "requests": n}


# ------------------------------------------------------------------ 키
def key_info(con) -> dict | None:
    return C.get_setting(con, "backup_pubkey")


def _fpr(pub: bytes) -> str:
    return hashlib.sha256(pub).hexdigest()[:16]


def generate_key(con, password: str) -> tuple[bytes, dict]:
    """새 백업 키 쌍. 개인키는 비밀번호로 암호화한 PEM으로 돌려주고 PC에는 저장하지 않는다."""
    if len(password or "") < 12:
        raise C.UserError("개인키 보호 비밀번호는 12자 이상으로 정해 주세요 (DB 키와 다르게).")
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(password.encode()))
    info = {"pub": pub.hex(), "fpr": _fpr(pub), "created_at": C.now(), "created_by": C.ACTOR.get()}
    with C.tx(con):
        old = key_info(con)
        C.set_setting(con, "backup_pubkey", info)
        C.audit(con, "backup", info["fpr"], "KEYGEN", {"fpr": info["fpr"], **({"replaced": old["fpr"]} if old else {})})
    return pem, info


def load_private(pem: bytes, password: str) -> X25519PrivateKey:
    try:
        k = serialization.load_pem_private_key(pem, (password or "").encode())
    except (ValueError, TypeError):
        raise C.UserError("개인키 파일을 열 수 없습니다. 개인키 보호 비밀번호를 확인하세요.")
    if not isinstance(k, X25519PrivateKey):
        raise C.UserError("백업 개인키 파일이 아닙니다.")
    return k


def _derive(shared: bytes, eph: bytes, recip: bytes) -> bytes:
    return HKDF(hashes.SHA256(), 32, None, b"dg-auto-backup-v1" + eph + recip).derive(shared)


def seal_secret(pub_hex: str, secret: bytes) -> bytes:
    recip = bytes.fromhex(pub_hex)
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _derive(eph.exchange(X25519PublicKey.from_public_bytes(recip)), eph_pub, recip)
    nonce = secrets.token_bytes(12)
    enc = AESGCM(key).encrypt(nonce, secret, MAGIC + eph_pub)
    return MAGIC + bytes.fromhex(_fpr(recip)) + eph_pub + nonce + struct.pack(">H", len(enc)) + enc


def open_header(raw: bytes, priv: X25519PrivateKey) -> tuple[str, int]:
    """파일 머리 → (DB 비밀값, DB 바이트 시작 위치)."""
    if raw[:5] != MAGIC or len(raw) < 61:
        raise C.UserError("자동 백업 파일(.dgabk)이 아닙니다.")
    fpr, eph_pub, nonce = raw[5:13].hex(), raw[13:45], raw[45:57]
    (n,) = struct.unpack(">H", raw[57:59])
    recip = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if _fpr(recip) != fpr:
        raise C.UserError(f"이 백업은 다른 백업 키(지문 {fpr})로 만들었습니다. 그 개인키 파일이 필요합니다.")
    key = _derive(priv.exchange(X25519PublicKey.from_public_bytes(eph_pub)), eph_pub, recip)
    try:
        secret = AESGCM(key).decrypt(nonce, raw[59:59 + n], MAGIC + eph_pub)
    except Exception:
        raise C.UserError("백업 파일이 손상되었거나 변조되었습니다.")
    return secret.decode(), 59 + n


def decrypt_to(raw: bytes, pem: bytes, password: str, dest: Path) -> str:
    """자동 백업 → SQLCipher 백업 파일(dest)과 그 비밀값."""
    secret, off = open_header(raw, load_private(pem, password))
    Path(dest).write_bytes(raw[off:])
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return secret


def _decrypt_file_to(src: Path, pem: bytes, password: str, dest: Path) -> str:
    """도로망을 포함한 큰 자동 백업도 디스크에서 나누어 읽는다."""
    with src.open("rb") as stream:
        secret, offset = open_header(stream.read(4096), load_private(pem, password))
        stream.seek(offset)
        with dest.open("xb") as out:
            shutil.copyfileobj(stream, out)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return secret


# ------------------------------------------------------------------ 백업 만들기
def _sha(p: Path, prefix: bytes = b"") -> str:
    """파일(앞에 prefix를 붙인 것으로 보고)의 sha256. 큰 파일도 조각으로 읽는다."""
    h = hashlib.sha256(prefix)
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def status(con) -> dict:
    st = C.get_setting(con, "backup_status") or {}
    last = C.get_setting(con, "last_backup_at")
    age_h = None
    if last:
        age_h = round((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() / 3600, 1)
    k = key_info(con)
    return {"last_at": last, "age_hours": age_h, "stale": age_h is None or age_h > 26, "auto": st, "key": {"fpr": k["fpr"], "created_at": k["created_at"]} if k else None,
            **conf(con)}


def mark_backup(con, ok: bool = True):
    if ok:
        C.set_setting(con, "last_backup_at", C.now())


def _copy_location(c, key):
    """복구키·PC·장부 경로가 같은 사본만 한곳에서 관리한다. 이전 위치나 기존 혼합 폴더는 건드리지 않는다."""
    root = Path(c["backup_dest2"])
    if not root.is_absolute() or not key:
        raise OSError("확인할 수 없는 백업 위치")
    identity = "\0".join((key["pub"], socket.gethostname(), os.path.normcase(str(store.state_dir().resolve()))))
    owner = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    directory = root / ("donggu-" + owner)
    if directory.is_symlink() or directory.is_junction() or directory.resolve().parent != root.resolve():
        raise OSError("연결된 백업 폴더")
    return directory, owner


def make_auto(con, reason: str = "SCHEDULE", lock=None, *, on_record=None) -> dict:
    """공개키로 자동 백업. 실패해도 예외를 밖으로 내지 않고 상태에 남긴다(마감 확인을 막지 않게).

    lock: 서버의 DB 잠금. 주면 DB를 읽는 동안(설정 읽기·암호화 내보내기·결과 기록)만 잡고, 시간이 오래 걸리는
    파일 작업(봉인·해시·두 번째 위치 복사·보관 정리)은 잠금 밖에서 한다 → 백업 중에도 PC 화면이 거의 멈추지 않음."""
    from contextlib import nullcontext
    from desktop_road_rules import RoadRulesError
    guard = lock if lock is not None else nullcontext()
    with guard:
        c = conf(con)
        k = key_info(con)
        bdir = backup_dir(con)
    res = {"at": C.now(), "reason": reason, "ok": False, "fpr": k["fpr"] if k else None}
    try:
        if not k:
            raise C.UserError("백업 키가 없어 자동 백업을 하지 않았습니다. 설정 → 백업에서 백업 키를 만드세요.")
        d = bdir
        d.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(C.KST).strftime("%Y%m%d-%H%M%S")
        dest = d / f"donggu-auto-{stamp}.dgabk"
        n = 1
        while dest.exists():
            dest = d / f"donggu-auto-{stamp}-{n}.dgabk"; n += 1
        tmp = d / f".tmp-{secrets.token_hex(6)}.db"
        secret = secrets.token_urlsafe(32)
        part = store.part_path(dest)
        try:
            with guard:
                store.backup_to(con, tmp, secret)
            head = seal_secret(k["pub"], secret.encode())
            sha = _sha(tmp, head)  # 써야 할 내용(머리 + DB)의 해시
            # 임시 이름으로 쓰고 디스크에 내린 뒤, 다시 읽어 해시가 맞을 때만 정식 이름으로 바꾼다
            # (디스크가 차서 잘린 파일이 정식 이름으로 남으면 보관 정리가 그날 백업으로 셈해 멀쩡한 백업을 지울 수 있었다)
            with open(part, "wb") as out, open(tmp, "rb") as src:
                out.write(head)
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            if _sha(part) != sha:
                raise C.UserError("자동 백업 파일을 다시 읽어 보니 내용이 다릅니다(디스크 문제). 백업 폴더의 공간·상태를 확인하세요.")
            try:
                os.chmod(part, 0o600)
            except OSError:
                pass
            os.replace(part, dest)
        finally:
            store.discard(tmp)
            store.discard(part)
        res.update(ok=True, file=dest.name, bytes=dest.stat().st_size, sha256=sha, fpr=k["fpr"])
        # 두 번째 보관 위치(네트워크 드라이브·USB): 임시 이름으로 복사 → 해시 대조 → 맞으면 정식 이름(틀리면 지움)
        if c["backup_dest2"]:
            part2 = None
            try:
                d2, owner = _copy_location(c, k)
                d2.mkdir(parents=True, exist_ok=True)
                copy = d2 / f"{dest.stem}-{owner}-{secrets.token_hex(8)}.dgabk"
                part2 = store.part_path(copy)
                shutil.copy2(dest, part2)
                ok2 = _sha(part2) == sha
                if ok2:
                    os.replace(part2, copy)
                res["dest2"] = {"ok": ok2, "path": str(d2), **({"file": copy.name} if ok2 else {"error": "복사본 해시가 다릅니다"})}
            except OSError as e:
                res["dest2"] = {"ok": False, "path": c["backup_dest2"], "error": f"복사 실패({e.__class__.__name__})"}
            finally:
                if part2 is not None:
                    store.discard(part2)
        res["deleted"] = apply_retention(con, c, bdir, copy_key=k if res.get("dest2", {}).get("ok") else None)
    except (C.UserError, RoadRulesError) as e:
        res["error"] = str(e)
    except Exception as e:  # 디스크·권한 문제 등: 내용(경로 외)은 남기지 않는다
        res["error"] = f"자동 백업 실패({e.__class__.__name__})"
    with guard, C.tx(con):
        C.set_setting(con, "backup_status", res)
        if res["ok"]:
            mark_backup(con)
            C.set_setting(con, "auto_backup_day", C.today_kst())
        C.audit(con, "backup", res.get("file") or "-", "AUTO_BACKUP", {"ok": res["ok"], "reason": reason, **({"file": res["file"], "bytes": res["bytes"], "sha256": res["sha256"][:16]} if res["ok"] else {"error": res.get("error", "")[:120]}),
                                                                       **({"dest2_ok": res["dest2"]["ok"]} if res.get("dest2") else {}), **({"deleted": len(res["deleted"])} if res.get("deleted") else {})})
        if on_record is not None:
            on_record(res)
    return res


def due(con, now_kst: dt.datetime | None = None) -> bool:
    c = conf(con)
    if not c["backup_auto"] or not key_info(con):
        return False
    t = now_kst or dt.datetime.now(C.KST)
    if C.get_setting(con, "auto_backup_day") == t.date().isoformat():
        return False
    # 방금 실패했으면(디스크 부족·권한 등) 1시간 뒤에 다시: 스케줄러가 30초마다 전체 내보내기를 되풀이해
    # 화면을 붙잡고 변경 이력에 실패 행을 하루 수천 건 쌓지 않게
    # (같은 백업 키로 실패했을 때만: 키가 없어 실패한 뒤 키를 만들었으면 바로 다시 한다)
    last = C.get_setting(con, "backup_status") or {}
    if last.get("ok") is False and last.get("at") and last.get("fpr") == (key_info(con) or {}).get("fpr"):
        try:
            failed_at = dt.datetime.strptime(last["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            if dt.timedelta(0) <= t.astimezone(dt.timezone.utc) - failed_at < AUTO_RETRY_AFTER:
                return False
        except (TypeError, ValueError):
            pass
    return t.strftime("%H:%M") >= c["backup_time"]


# ------------------------------------------------------------------ 보관 (세대·기간)
def _when(f: Path) -> dt.datetime:
    m = _NAME_RE.search(f.name)
    if m:
        return dt.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=C.KST)
    return dt.datetime.fromtimestamp(f.stat().st_mtime, C.KST)


def plan_retention(files: list[Path], keep_daily: int, keep_monthly: int, max_days: int, now: dt.datetime | None = None) -> list[Path]:
    """지울 파일 목록. 수동(.dgbak)은 기간만, 자동(.dgabk)은 하루 1개 최근 N일 + 달마다 1개 최근 M개월, 둘 다 기간 초과는 지움."""
    now = now or dt.datetime.now(C.KST)
    limit = now - dt.timedelta(days=max_days)
    drop, autos = [], []
    for f in files:
        w = _when(f)
        if w < limit:
            drop.append(f)
        elif f.suffix == ".dgabk":
            autos.append((w, f))
    autos.sort(reverse=True)
    keep, days, months = set(), [], {}
    for w, f in autos:
        dkey = w.date()
        if dkey not in days and len(days) < keep_daily:
            days.append(dkey); keep.add(f)
    for w, f in sorted(autos):  # 달마다 그 달 첫 백업
        months.setdefault(w.strftime("%Y-%m"), f)
    for mkey in sorted(months, reverse=True)[:keep_monthly]:
        keep.add(months[mkey])
    drop += [f for _, f in autos if f not in keep]
    return drop


def apply_retention(con, c: dict | None = None, bdir: Path | None = None, *, copy_key=None) -> list[str]:
    if c is None and copy_key is None:
        copy_key = key_info(con)
    c = c or conf(con)
    out = []
    locations = [(bdir or backup_dir(con), None)]
    if copy_key and c["backup_dest2"]:
        try:
            locations.append(_copy_location(c, copy_key))
        except OSError:
            pass  # USB·공유 폴더가 없거나 연결된 폴더라면 원본만 관리한다.
    for d, owner in locations:
        if not d.exists():
            continue
        # 쓰다가 프로그램·전원이 멈춰 남은 임시 파일(.part, .tmp-*.db): 하루 지난 것만(지금 쓰는 중일 수 있는 것은 두고)
        for f in [*d.glob(".donggu-*.part"), *d.glob("..tmp-*.part"), *d.glob(".tmp-*.db")]:
            if owner and not re.fullmatch(rf"\.donggu-auto-\d{{8}}-\d{{6}}(?:-\d+)?-{owner}-[a-f0-9]{{16}}\.dgabk\.[a-f0-9]{{8}}\.part", f.name):
                continue
            try:
                if time.time() - f.stat().st_mtime > 86400:
                    store.discard(f)
            except OSError:
                pass
        if owner:
            files = [f for f in d.glob(f"donggu-auto-*-{owner}-*.dgabk")
                     if BACKUP_NAME_RE.fullmatch(f.name) and not f.is_symlink()]
        else:
            files = sorted([*d.glob("donggu-backup-*.dgbak"), *d.glob("donggu-auto-*.dgabk")])
        for f in plan_retention(files, int(c["backup_keep_daily"]), int(c["backup_keep_monthly"]), int(c["backup_retention_days"])):
            try:
                if time.time() - f.stat().st_mtime < 600:  # 방금 만든(또는 아직 봉인·복사 중인) 백업은 지우지 않는다
                    continue
                f.unlink()
                out.append(f.name)
            except OSError:
                pass
    return out


def run_retention(con) -> list[str]:
    gone = apply_retention(con)
    if gone:
        with C.tx(con):
            C.audit(con, "backup", "retention", "PURGE", {"count": len(gone), "days": conf(con)["backup_retention_days"]})
    return gone


def verify_auto(con, name: str, pem: bytes, password: str) -> dict:
    src = backup_path(con, name, ".dgabk")
    if not src.exists():
        raise C.UserError("백업 파일이 없습니다.")
    tmp = backup_dir(con) / f".verify-{secrets.token_hex(6)}.db"
    try:
        secret = _decrypt_file_to(src, pem, password, tmp)
        try:
            bcon, n = store.open_backup(tmp, secret)
        except ValueError as e:
            raise C.UserError(str(e))
        bcon.close()
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"ok": True, "requests": n}


def restore_auto(src: Path, pem: bytes, password: str, *, osrm_pack: Path | None = None) -> dict:
    """PC 업무 화면을 끈 상태에서만(pc_tool restore-auto)."""
    d = store.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".restore-{secrets.token_hex(6)}.db"
    try:
        secret = _decrypt_file_to(Path(src), pem, password, tmp)
        return store.restore_from(tmp, secret, osrm_pack=osrm_pack)
    finally:
        if tmp.exists():
            tmp.unlink()
