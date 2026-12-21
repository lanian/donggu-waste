"""PC 화면 시험에서 로그인한 브라우저 세션으로 PC API를 부른다(가상 자료).

  api(context, url, "requests", {"name": "가상 주민"})   # 본문이 있으면 POST, 없으면 GET
응답 상태가 기대(status, 기본 200)와 다르면 경로·상태·본문을 담아 실패한다.
"""
from __future__ import annotations


def api(context, url, path, body=None, status=200):
    options = {"headers": {"X-DG-CSRF": "1"}, "timeout": 30000}
    response = (context.request.get(url + "api/" + path, **options) if body is None else
                context.request.post(url + "api/" + path, data=body, **options))
    assert response.status == status, (path, response.status, response.text())
    return response.json()
