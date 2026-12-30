"""리턴제로(RTZR) 파일 전사: 녹음을 맡기고 화자 번호가 붙은 글을 받는다. 리턴제로를 아는 파일은 이것 하나다."""
#: 확인한 문서 (2026-12-29)
#:   인증:   https://developers.rtzr.ai/docs/authentications/
#:   전사:   https://developers.rtzr.ai/docs/stt-file/
#:   키워드: https://developers.rtzr.ai/docs/stt-file/keywords/
#:   한도:   https://developers.rtzr.ai/docs/rate_limit/
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Iterable

import httpx

from .registration import Refused, Unclear
from .stt import Line
from .web import Api, HttpRefused

_URL = "https://openapi.vito.ai/v1"

#: 토큰은 6시간 쓸 수 있다. 한 시간 남겨 두고 새로 받는다.
_TOKEN_SECONDS = 5 * 3600

#: 이름은 한글만, 20자까지, 500개까지 받는다.
_KEYWORD = re.compile(r"[가-힣]{2,20}")
_MAX_KEYWORDS = 500

#: 서버의 오류 코드 가운데 사람이 할 일이 있는 것.
_REASONS = {
    "A0001": "리턴제로 사용량을 다 썼습니다",
    "A0002": "한꺼번에 맡긴 녹음이 너무 많습니다. 잠시 뒤 다시 해 주세요",
    "H0002": "리턴제로 로그인이 맞지 않습니다. .env 의 RTZR_CLIENT_ID 와 RTZR_CLIENT_SECRET 을 확인해 주세요",
    "H0004": "맡긴 작업이 리턴제로에 없습니다",
    "H0005": "녹음 파일이 너무 큽니다",
    "H0006": "녹음이 너무 깁니다. 4시간까지 받습니다",
    "H0007": "받아쓴 결과가 지워졌습니다. 3일 동안만 보관됩니다",
    "H0010": "읽을 수 없는 녹음 형식입니다",
}


class Rtzr:
    name = "rtzr"
    model = "sommers"
    suffixes = frozenset({".mp4", ".m4a", ".mp3", ".amr", ".flac", ".wav"})
    max_bytes = 2_000_000_000

    def __init__(self, client_id: str, client_secret: str, client: httpx.Client | None = None, **api):
        if not (client_id and client_secret):
            raise Refused("리턴제로 키가 없습니다. .env 에 RTZR_CLIENT_ID 와 RTZR_CLIENT_SECRET 을 적어 주세요")
        self.login = Api(_URL, client=client, **api)
        self.api = Api(_URL, self._headers, client, **api)
        self.form = {"client_id": client_id, "client_secret": client_secret}
        self.token, self.until = "", 0.0

    def _headers(self) -> dict:
        if time.time() > self.until:
            try:
                self.token = self.login.call("POST", "/authenticate", data=self.form)["access_token"]
            except Unclear as e:
                #: 로그인하다 끊긴 것이면 녹음은 아직 나가지 않았다. 다시 맡겨도 된다.
                raise Refused(f"리턴제로에 로그인하지 못함 ({e})", e.code) from e
            self.until = time.time() + _TOKEN_SECONDS
        return {"Authorization": f"Bearer {self.token}"}

    def submit(self, path: Path, names: Iterable[str] = ()) -> str:
        about = {"model_name": self.model, "language": "ko", "use_diarization": True}
        #: 녹음에 나올 이름을 미리 알려 주면 그 소리를 이름으로 적을 가능성이 커진다. 영어 이름은 이 모델이 받지 않아 뺀다.
        if keywords := [n for n in dict.fromkeys(names) if _KEYWORD.fullmatch(n)][:_MAX_KEYWORDS]:
            about["keywords"] = keywords
        #: write=True: 답을 못 받아도 다시 보내지 않는다. 같은 녹음을 두 번 맡기면 사용량도 두 번 든다.
        #: 파일은 연 채로 넘긴다. httpx 가 조금씩 읽어 보내므로 큰 녹음도 메모리에 통째로 올라가지 않는다.
        with path.open("rb") as file:
            return self._call("POST", "/transcribe", write=True, data={"config": json.dumps(about, ensure_ascii=False)}, files={"file": (f"audio{path.suffix.lower()}", file)})["id"]

    def fetch(self, job: str) -> list[Line] | None:
        answer = self._call("GET", f"/transcribe/{job}")
        if answer.get("status") == "failed":
            code = (answer.get("error") or {}).get("code")
            raise Refused(_REASONS.get(code, f"리턴제로가 받아쓰지 못함 ({code})"), code)
        if answer.get("status") != "completed":
            return None
        #: 시각은 1000분의 1초로 온다.
        return [Line(u["start_at"] / 1000, str(u["spk"]), u["msg"]) for u in answer["results"]["utterances"]]

    def _call(self, method: str, path: str, **request) -> dict:
        try:
            return self.api.call(method, path, **request)
        except Refused as e:
            #: 결과를 묻다가 연결이 끊기거나 너무 자주 물은 것(429)은 거절이 아니다. 맡긴 작업은 살아 있으니 조금 뒤 다시 물으면 된다.
            if method == "GET" and (not isinstance(e, HttpRefused) or e.status == 429):
                raise Unclear(str(e), e.code) from e
            reason = next((text for code, text in _REASONS.items() if code in str(e)), None)
            raise Refused(reason or f"리턴제로가 받지 않음 ({e})", e.code) from e
