"""바깥 서비스에 요청 하나를 보내고, 실패를 "거절"(Refused)과 "모름"(Unclear)으로 가른다. Notion 과 Google 이 함께 쓴다."""
from __future__ import annotations

import time
from typing import Callable

import httpx

from .registration import Refused, Unclear
_RETRIES = 2

_TIMEOUT_SECONDS = 60


class HttpRefused(Refused):
    """서버가 받지 않았다. status 로 404(없음)나 409(이미 있음)를 가려 볼 수 있다."""

    def __init__(self, status: int, message: str):
        super().__init__(f"{status} {message}"[:300], status)
        self.status = status


class Api:
    """주소의 앞부분과 인증 헤더를 아는, 서비스 하나의 창구."""

    def __init__(self, base_url: str, headers: Callable[[], dict] = dict, client: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):        
        self.base_url, self.headers, self.sleep = base_url, headers, sleep
        self.http = client or httpx.Client(timeout=_TIMEOUT_SECONDS)

    def call(self, method: str, path: str, *, write: bool = False, raw: bool = False, headers: dict | None = None, **request):
        """보내고 답(JSON)을 돌려준다. 다시 보내면 두 번 쓰이는 요청에는 write=True 를 준다. raw 는 본문 대신 답 전체를 준다."""
        for left in range(_RETRIES, -1, -1):
            wait = _RETRIES - left + 1
            try:
                r = self.http.request(method, self.base_url + path, headers={**self.headers(), **(headers or {})}, **request)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
                if not left:
                    raise Refused(f"연결하지 못함 ({type(e).__name__})") from e
            except httpx.HTTPError as e:
                if write or not left:
                    raise Unclear(f"답을 받지 못함 ({type(e).__name__})") from e
            else:
                if r.status_code in (429, 529) or (r.status_code == 403 and "ateLimitExceeded" in r.text):
                    if not left:
                        raise HttpRefused(r.status_code, f"요청이 너무 많음 {_message(r)}".strip())
                    wait = _retry_after(r, wait)
                elif r.status_code >= 500:
                    if write or not left:
                        raise Unclear(f"서버 오류 {r.status_code}", r.status_code)
                #: 308 은 큰 파일을 나눠 올릴 때 "여기까지 받았으니 더 보내라" 는 답이다. 그 답을 볼 줄 아는 쪽(raw)에만 넘긴다.
                elif not (r.is_success or raw and r.status_code == 308):
                    raise HttpRefused(r.status_code, _message(r))
                elif raw:
                    return r
                elif method == "DELETE":
                    #: 지웠다는 답에는 본문이 없다. 아래에서 JSON 으로 읽으면 "모름" 이 된다.
                    return {}
                else:
                    try:
                        return r.json()
                    except ValueError as e:
                        raise Unclear("답을 읽을 수 없음") from e
            self.sleep(wait)


def _retry_after(r: httpx.Response, default: int) -> int:
    value = r.headers.get("Retry-After", "")
    return min(int(value), 60) if value.isdigit() else default


def _message(r: httpx.Response) -> str:
    """서버가 적어 준 까닭. 서비스마다 자리가 다르다."""
    try:
        body = r.json()
    except ValueError:
        return ""
    #: Notion: {"message": …} · Google API: {"error": {"message": …}} · Google 토큰: {"error": "invalid_grant", …}
    #: 리턴제로: {"code": "A0002", "msg": …}
    if "msg" in body:
        return f"{body.get('code', '')} {body['msg']}".strip()
    error = body.get("message") or body.get("error") or ""
    return error.get("message", "") if isinstance(error, dict) else str(error)
