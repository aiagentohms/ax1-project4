"""구글에 한 번 로그인해 갱신 토큰을 .env 에 넣는다. 토큰은 화면에 찍지 않는다.

사용법 (저장소 루트에서. 먼저 .env 에 GOOGLE_CLIENT_ID 와 GOOGLE_CLIENT_SECRET 을 넣는다)
  uv run --project members/youngmin python -m meeting_note_agent.google_login
"""
#: ──────────────────────────────────────────────────────────────────────
#: 4단계 둘째 묶음 읽는 순서 7/7 — google_login.py
#: 브라우저로 구글의 동의 화면을 열고, 동의하면 구글이 이 컴퓨터(127.0.0.1)로 되돌려 보내는 코드를 받아 토큰과 바꾼다.
#: 봇과 따로 도는 한 번짜리 도구다. 테스트 상태의 구글 앱은 7일마다 다시 해야 한다.
#:
#: 확인한 문서 (2026-12-28)
#:   설치해서 쓰는 앱의 로그인 (PKCE, state, 127.0.0.1) : https://developers.google.com/identity/protocols/oauth2/native-app
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import base64
import hashlib
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from dotenv import set_key

from . import config
from .gcal import SCOPES
from .registration import Refused, Unclear
from .web import Api


class _Handler(BaseHTTPRequestHandler):
    """구글이 되돌려 보낸 주소 하나를 받는다."""

    def do_GET(self) -> None:
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        #: 브라우저가 아이콘을 찾으러 따로 들어오기도 한다. state 가 없는 요청은 우리가 기다리는 것이 아니다.
        if "state" in query:
            self.server.answer = query
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("이 창을 닫고 터미널로 돌아가세요.".encode())

    def log_message(self, *args) -> None:
        """기본 동작은 주소를 화면에 찍는다. 주소에 코드가 들어 있어 찍지 않는다."""


def login_url(client_id: str, redirect: str, state: str, verifier: str) -> str:
    """동의 화면의 주소."""
    #: PKCE: 비밀 글자(verifier)의 해시를 먼저 보내고, 코드를 토큰과 바꿀 때 원래 글자를 낸다. 코드만 훔쳐서는 쓸 수 없다.
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": " ".join(SCOPES),
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "consent",
    })


def read_answer(answer: dict, state: str) -> str:
    """되돌아온 값에서 코드를 꺼낸다."""
    #: state 가 다르면 우리가 연 로그인의 답이 아니다.
    if answer.get("state") != state:
        raise SystemExit("로그인 응답이 이 요청의 것이 아닙니다. 다시 실행해 주세요.")
    if "code" not in answer:
        raise SystemExit(f"로그인하지 않았습니다: {answer.get('error', '알 수 없음')}")
    return answer["code"]


def main() -> None:
    if not (config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET):
        raise SystemExit("members/youngmin/.env 에 GOOGLE_CLIENT_ID 와 GOOGLE_CLIENT_SECRET 을 먼저 넣으세요 (docs/ACCOUNTS.md)")
    #: 포트 0 은 비어 있는 아무 포트나 달라는 뜻이다. 이 컴퓨터 안에서만 들어올 수 있다.
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    server.answer = {}
    redirect, state, verifier = f"http://127.0.0.1:{server.server_port}", secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    url = login_url(config.GOOGLE_CLIENT_ID, redirect, state, verifier)
    print(f"브라우저에서 구글에 로그인하고 권한 두 개를 모두 허용해 주세요. 열리지 않으면 이 주소를 여세요 (그만두기: Ctrl+C):\n{url}")
    webbrowser.open(url)
    while not server.answer:
        server.handle_request()

    code = read_answer(server.answer, state)
    form = {
        "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET, "code": code,
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect,
    }
    try:
        #: 코드는 한 번만 쓸 수 있다. 답을 못 받았을 때 다시 보내지 않도록 write 로 보낸다.
        token = Api("https://oauth2.googleapis.com").call("POST", "/token", write=True, data=form)
    except (Refused, Unclear) as e:
        raise SystemExit(f"토큰을 받지 못했습니다: {e}")
    if missing := [s for s in SCOPES if s not in token.get("scope", "").split()]:
        raise SystemExit("허용하지 않은 권한이 있습니다. 다시 실행해 모두 허용해 주세요:\n  " + "\n  ".join(missing))
    set_key(config.MEMBER_DIR / ".env", "GOOGLE_REFRESH_TOKEN", token["refresh_token"])
    print("members/youngmin/.env 의 GOOGLE_REFRESH_TOKEN 을 채웠습니다.")


if __name__ == "__main__":
    main()
