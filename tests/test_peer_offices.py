"""독립 실행된 본청·두 동 PC의 정상 업무 API와 기관망 전송을 가상 자료로 시험한다.

DG_PEER_TEST_EXE에 Windows 배포 실행 파일을 지정하면 같은 검사를 설치본으로 실행한다.
"""

from contextlib import contextmanager
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pc"))
from dgpc import __version__


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Office:
    def __init__(self, root, label, scope):
        self.root = root
        self.root.mkdir()
        self.label, self.scope = label, scope
        self.ui_port, self.peer_port = port(), port()
        self.cookie = ""
        self.card = None

    def api(self, path, body=None, *, status=200, cookie=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.ui_port, timeout=40)
        try:
            headers = {
                "X-DG-CSRF": "1",
                "Content-Type": "application/json",
                "Cookie": self.cookie if cookie is None else cookie,
            }
            data = json.dumps(body).encode() if body is not None else None
            connection.request("POST" if data is not None else "GET", "/api/" + path, data, headers)
            res = connection.getresponse()
            result = json.loads(res.read())
            assert res.status == status, (path, res.status, result)
            if res.getheader("Set-Cookie") and path in ("login", "setup"):
                self.cookie = res.getheader("Set-Cookie").split(";")[0]
            return result
        finally:
            connection.close()

    @contextmanager
    def running(self):
        exe = os.environ.get("DG_PEER_TEST_EXE")
        args = (
            [str(Path(exe).resolve(strict=True))] if exe else [sys.executable, str(ROOT / "pc" / "desktop.py")]
        )
        args += ["--desktop-child", "--state", str(self.root / "state"), "--port", str(self.ui_port)]
        env = {
            **os.environ,
            "DG_STATE": str(self.root / "state"),
            "DG_OUT": str(self.root / "out"),
            "DG_NO_SCHEDULER": "1",
            "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
            "PYTHONUTF8": "1",
        }
        env.pop("DG_DB_KEY", None)
        with (
            (self.root / "office.log").open("a", encoding="utf-8") as log,
            subprocess.Popen(
                args,
                cwd=self.root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as child,
        ):
            try:
                child.stdin.write(json.dumps({"key": "synthetic-peer-office-key"}) + "\n")
                child.stdin.flush()
                deadline = time.monotonic() + 55
                while time.monotonic() < deadline:
                    if child.poll() is not None:
                        raise RuntimeError(
                            (self.root / "office.log").read_text(encoding="utf-8", errors="replace")[-1800:]
                        )
                    try:
                        setup = self.api("state")["setup_needed"]
                        break
                    except OSError:
                        time.sleep(0.15)
                else:
                    raise TimeoutError("시험 업무 화면 시작 시간 초과")
                account = {"username": "synthetic_office", "password": "Synthetic-Office-66-Test"}
                if setup:
                    self.api("setup", {**account, "display_name": self.label})
                    for name in ("가상A동", "가상B동"):
                        self.api("dongs", {"name": name})
                    config = self.api(
                        "peer/config",
                        {
                            "enabled": True,
                            "label": self.label,
                            "scope": self.scope,
                            "host": "127.0.0.1",
                            "port": self.peer_port,
                        },
                    )
                    self.card = config["card"]
                    assert self.card and "PRIVATE KEY" not in json.dumps(config)
                else:
                    self.api("login", account)
                    assert self.api("peer/status")["card"] == self.card
                yield self
            finally:
                if child.poll() is None:
                    child.stdin.write('{"command":"stop"}\n')
                    child.stdin.flush()
                    try:
                        child.wait(timeout=45)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                        raise
                child.stdin.close()
                assert child.returncode == 0, child.returncode

    def approve(self, other, scope):
        return self.api("peer/approve", {"card": other.card, "scope": scope, "label": other.label})

    def pull(self, other):
        status = self.api("peer/sync", {"node_id": other.card["node_id"]})
        p = next(row for row in status["peers"] if row["node_id"] == other.card["node_id"])
        return p["state"]

    def intake(self, name, dong):
        return self.api(
            "requests",
            {
                "name": name,
                "phone": "01000000000",
                "address": "가상시 시험로 12",
                "dong": dong,
                "items": [{"name": "가상 시험품", "qty": 1}],
            },
        )

    def shared(self):
        return self.api("peer/records")["records"]


def main():
    with tempfile.TemporaryDirectory(prefix="dong-peer-offices-") as temp:
        a = Office(Path(temp) / "hq", "가상 본청", "*")
        b = Office(Path(temp) / "dong", "가상 A동 PC", "가상A동")
        c = Office(Path(temp) / "second-dong", "가상 B동 PC", "가상B동")
        today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
        first_visit = today + dt.timedelta(days=14 - today.weekday())
        next_visit = first_visit + dt.timedelta(days=7)
        with a.running():
            local = a.intake("가상 본청 신청", "가상A동")
            second_request = a.intake("가상 비공개 신청", "가상B동")
        with b.running():
            remote = b.intake("가상 동 신청", "가상A동")
            assert local["receipt_no"] != remote["receipt_no"] and local["levy_no"] != remote["levy_no"]
            b.approve(a, "*")
            assert b.pull(a) == "WAITING" and b.shared() == []
            with a.running():
                a.approve(b, "가상A동")
                for own, other in ((a, b), (b, a), (a, b), (b, a)):
                    assert own.pull(other) == "OK"
                assert [r["id"] for r in a.shared()] == [remote["id"]]
                assert [r["id"] for r in b.shared()] == [local["id"]]
                detail = b.api("peer/record?" + urlencode({"peer_id": a.card["node_id"], "id": local["id"]}))
                assert detail["items"][0]["name"] == "가상 시험품"
                assert detail["dong"] == "가상A동" and detail["source_label"] == a.label
                b.api("peer/records", status=401, cookie="")
                change = b.api(
                    "peer/action",
                    {
                        "peer_id": a.card["node_id"],
                        "id": local["id"],
                        "action": "SCHEDULE",
                        "data": {
                            "planned_date": first_visit.isoformat(),
                            "code": "RESIDENT",
                            "text": "가상 일정 정정",
                        },
                    },
                )
                assert b.pull(a) == "OK"
                assert a.api("peer/actions")["actions"][0]["status"] == "PENDING"
                decision = a.api("peer/decision", {"action_id": change["id"], "approve": True, "reason": ""})
                assert decision["applied"] is True
                for _ in range(2):
                    assert b.pull(a) == "OK"
                assert b.shared()[0]["planned_date"] == first_visit.isoformat()
                final = b.api("peer/actions")["actions"]
                assert len(final) == 1 and final[0]["status"] == "APPROVED"
                with c.running():
                    a.approve(c, "가상B동")
                    c.approve(a, "*")
                    assert c.pull(a) == "OK"
                    assert [r["id"] for r in c.shared()] == [second_request["id"]]
                    a.api(
                        "requests/bulk",
                        {
                            "action": "dong",
                            "ids": [local["id"]],
                            "dong": "가상B동",
                            "reason": "가상 주소 담당 동 이관",
                        },
                    )
                    assert b.pull(a) == c.pull(a) == "OK"
                    assert b.shared() == []
                    assert {r["id"] for r in c.shared()} == {second_request["id"], local["id"]}
                    request = {
                        "peer_id": a.card["node_id"],
                        "id": local["id"],
                        "action": "SCHEDULE",
                        "data": {
                            "planned_date": next_visit.isoformat(),
                            "code": "RESIDENT",
                            "text": "새 담당 동 확인",
                        },
                    }
                    b.api("peer/action", request, status=400)
                    pending = c.api("peer/action", request)
                    assert c.pull(a) == "OK"
                    assert any(
                        r["id"] == pending["id"] and r["status"] == "PENDING"
                        for r in a.api("peer/actions")["actions"]
                    )
                # 이관해 c가 담당하는 접수의 원본은 b에만 있어, 목록을 본 건수를 함께 보내야 해제한다.
                lost = a.api("peer/remove", {"node_id": b.card["node_id"]}, status=409)["lost"]
                assert a.shared() and [x["receipt_no"] for x in lost["items"]] == [r["receipt_no"] for r in a.shared()]
                a.api("peer/remove", {"node_id": b.card["node_id"], "confirm_lost": lost["count"]})
                assert a.shared() == []
                assert b.pull(a) == "REVOKED" and b.shared() == []
        print(
            f"{__version__} | 본청·두 동 PC 3곳 | 단절 접수·재기동·고유번호·일정 승인·담당 동 이관·중복 0·철회 통과"
        )


if __name__ == "__main__":
    main()
