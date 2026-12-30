"""Google Drive 보관소: 회의마다 폴더를 하나 만들어 원본 · 전사본 · 회의록을 한 번씩만 넣는다. 등록(Notion · Calendar · 알림)과는 따로다."""
from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path
from typing import Callable

import httpx

from .gcal import GoogleAuth
from .papers import file_name, folder_name
from .registration import Refused, Unclear
from .transcript import Meeting
from .web import Api, HttpRefused

FOLDER = "회의록 보관"

_FOLDER_TYPE = "application/vnd.google-apps.folder"
_MARK = "meetingNotes"

#: 녹음은 8MB 씩 나눠 보낸다. 마지막 토막 말고는 256KB 의 배수여야 한다.
#: 나눠 올리기: https://developers.google.com/workspace/drive/api/guides/manage-uploads#resumable
_CHUNK = 8 << 20
_STUMBLES = 5


class DriveArchive:
    def __init__(self, auth: GoogleAuth, client: httpx.Client | None = None, **api):
        #: 올리는 주소만 따로다. 한 요청에 파일 정보(JSON)와 내용을 함께 담고, 둘을 가르는 줄(boundary)을 헤더에 적는다.
        self.boundary = secrets.token_hex(16)
        self.api = Api("https://www.googleapis.com/drive/v3", auth.headers, client, **api)
        self.uploads = Api(
            "https://www.googleapis.com/upload/drive/v3",
            lambda: {**auth.headers(), "Content-Type": f"multipart/related; boundary={self.boundary}"}, client, **api,
        )
        #: 나눠 올릴 때는 구글이 정해 준 주소로 보내므로 앞부분이 없다.
        self.pieces = Api("", auth.headers, client, **api)
        self._lock = threading.Lock()

    def check(self) -> None:
        """Drive API 가 켜져 있고 이 로그인으로 읽히는가."""
        self.api.call("GET", "/files", params={"pageSize": 1, "fields": "files(id)"})

    def save(self, key: str, kind: str, meeting: Meeting, content: str | Path, suffix: str = ".md") -> str:
        """그 회의의 폴더에 넣고 파일 ID 를 돌려준다. 이미 넣었으면 그것의 ID. kind 는 original · transcript · minutes, content 는 글이나 녹음 파일의 자리."""
        #: 원본의 표시는 회의 키 그대로다. 회의마다 폴더를 두기 전에 보관한 원본도 이것으로 찾는다.
        mark = key if kind == "original" else f"{key}_{kind}"

        def create() -> dict:
            folder = self._meeting_folder(key, meeting)
            about = {"name": file_name(folder["name"], kind, suffix), "parents": [folder["id"]], "appProperties": {_MARK: mark}}
            return self._send_file(about, content) if isinstance(content, Path) else self._send_text(about, content)

        return self._once(mark, create)["id"]

    def _once(self, mark: str, create: Callable[[], dict]) -> dict:
        """표시로 찾아보고 없을 때만 만든다. 답을 못 받으면 다시 찾아보고 한 번만 더 만든다."""
        for last in (False, True):
            if found := self._find(mark):
                return found
            try:
                return create()
            except Unclear:
                if last:
                    raise
                self.api.sleep(2)

    def _find(self, mark: str) -> dict | None:
        """표시가 같은 것. 휴지통에 있는 것은 없는 것으로 본다."""
        return self._first(f"appProperties has {{ key='{_MARK}' and value='{mark}' }} and trashed = false")

    def _first(self, query: str) -> dict | None:
        files = self.api.call("GET", "/files", params={"q": query, "orderBy": "createdTime", "pageSize": 1, "fields": "files(id,name)"})["files"]
        return files[0] if files else None

    def _meeting_folder(self, key: str, meeting: Meeting) -> dict:
        """이 회의의 폴더. 없으면 `회의록 보관` 안에 만든다."""
        #: 폴더 둘이 동시에 생기면 이름이 겹치므로 한 번에 하나씩 한다. 파일은 잠그지 않는다. 큰 녹음 하나가 다른 회의를 세우면 안 된다.
        with self._lock:
            return self._once(f"{key}_folder", lambda: self._new_folder(key, meeting))

    def _new_folder(self, key: str, meeting: Meeting) -> dict:
        root = self._once("folder", lambda: self._make_folder(FOLDER, "folder"))["id"]
        #: Drive 는 같은 이름의 폴더를 여럿 허용한다. 비어 있는 이름을 찾을 때까지 (2), (3) 을 붙여 본다.
        base, n = folder_name(meeting), 1
        name = base
        while self._first(f"'{root}' in parents and name = '{_quoted(name)}' and mimeType = '{_FOLDER_TYPE}' and trashed = false"):
            n += 1
            name = f"{base} ({n})"
        return self._make_folder(name, f"{key}_folder", root)

    def _make_folder(self, name: str, mark: str, parent: str | None = None) -> dict:
        body = {"name": name, "mimeType": _FOLDER_TYPE, "appProperties": {_MARK: mark}, **({"parents": [parent]} if parent else {})}
        return self.api.call("POST", "/files", write=True, params={"fields": "id,name"}, json=body)

    def _send_text(self, about: dict, content: str) -> dict:
        """글을 한 요청으로 올린다. 구글은 이 방식을 5MB 까지 받는다."""
        parts = [("application/json", json.dumps(about)), ("text/plain", content)]
        body = "".join(f"--{self.boundary}\r\nContent-Type: {kind}; charset=UTF-8\r\n\r\n{text}\r\n" for kind, text in parts) + f"--{self.boundary}--"
        return self.uploads.call("POST", "/files", write=True, params={"uploadType": "multipart", "fields": "id"}, content=body.encode())

    def _send_file(self, about: dict, path: Path) -> dict:
        """녹음을 나눠 올린다. 도중에 끊기면 구글이 받은 데까지를 물어 그다음부터 보낸다."""
        if not path.exists():
            raise Refused("녹음 파일이 이 컴퓨터에 없습니다")
        size = path.stat().st_size
        with path.open("rb") as f:
            started = self.pieces.call("POST", "https://www.googleapis.com/upload/drive/v3/files", write=True, raw=True, params={"uploadType": "resumable"}, json=about)
            url, sent, stumbles = started.headers["Location"], 0, 0
            while True:
                f.seek(sent)
                chunk = f.read(_CHUNK)
                r = self._piece(url, f"bytes {sent}-{sent + len(chunk) - 1}/{size}", chunk)
                if r is None:
                    #: 답을 못 받은 토막은 갔는지 모른다. 다시 보내기 전에 어디까지 받았는지 묻는다.
                    self.api.sleep(2 << stumbles)
                    r = self._piece(url, f"*/{size}", b"")
                before = sent
                if r is not None:
                    if r.status_code != 308:
                        return r.json()
                    #: Range: bytes=0-42 는 43바이트를 받았다는 뜻이다. 없으면 하나도 받지 않은 것이다.
                    sent = int(r.headers["Range"].rsplit("-", 1)[1]) + 1 if "Range" in r.headers else 0
                stumbles = 0 if sent > before else stumbles + 1
                if stumbles > _STUMBLES:
                    raise Unclear("녹음을 올리다 연결이 자꾸 끊김")

    def _piece(self, url: str, span: str, chunk: bytes):
        """토막 하나를 보낸다. 답을 못 받았으면 None."""
        try:
            return self.pieces.call("PUT", url, write=True, raw=True, headers={"Content-Range": span}, content=chunk)
        except HttpRefused as e:
            #: 올리던 자리가 없어졌다(4xx). 처음부터 다시 올리면 된다. "모름" 으로 알리면 _once 가 찾아보고 한 번 더 올린다.
            raise Unclear(f"올리던 자리가 없어짐 ({e})", e.status) from e
        except (Refused, Unclear):
            return None


def _quoted(text: str) -> str:
    """찾는 말 안에 넣을 이름. 따옴표와 역빗금 앞에 역빗금을 붙인다."""
    #: https://developers.google.com/workspace/drive/api/guides/search-files
    return text.replace("\\", "\\\\").replace("'", "\\'")
