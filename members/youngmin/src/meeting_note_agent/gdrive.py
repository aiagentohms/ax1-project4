"""Google Drive 보관소: 접수한 파일의 원본을 봇이 만든 폴더에 한 번만 넣는다. 등록(Notion · Calendar · 알림)과는 따로다."""
from __future__ import annotations

import json
import secrets
import threading
from typing import Callable

import httpx

from .gcal import GoogleAuth
from .registration import Unclear
from .web import Api

FOLDER = "회의록 보관"

_FOLDER_TYPE = "application/vnd.google-apps.folder"
_MARK = "meetingNotes"


class DriveArchive:
    def __init__(self, auth: GoogleAuth, client: httpx.Client | None = None, **api):
        #: 올리는 주소만 따로다. 한 요청에 파일 정보(JSON)와 내용을 함께 담고, 둘을 가르는 줄(boundary)을 헤더에 적는다.
        self.boundary = secrets.token_hex(16)
        self.api = Api("https://www.googleapis.com/drive/v3", auth.headers, client, **api)
        self.uploads = Api(
            "https://www.googleapis.com/upload/drive/v3",
            lambda: {**auth.headers(), "Content-Type": f"multipart/related; boundary={self.boundary}"}, client, **api,
        )
        self._lock = threading.Lock()

    def check(self) -> None:
        """Drive API 가 켜져 있고 이 로그인으로 읽히는가."""
        self.api.call("GET", "/files", params={"pageSize": 1, "fields": "files(id)"})

    def save(self, key: str, name: str, content: str) -> str:
        """보관하고 파일 ID 를 돌려준다. 같은 key 로 이미 보관했으면 그것의 ID."""
        #: 처음 접수 둘이 겹치면 폴더가 둘 생길 수 있어 한 번에 하나씩 한다.
        with self._lock:
            return self._once(key, lambda: self._upload(key, name, content))

    def _once(self, mark: str, create: Callable[[], str]) -> str:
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

    def _find(self, mark: str) -> str | None:
        """표시가 같은 것. 휴지통에 있는 것은 없는 것으로 본다."""
        query = f"appProperties has {{ key='{_MARK}' and value='{mark}' }} and trashed = false"
        files = self.api.call("GET", "/files", params={"q": query, "orderBy": "createdTime", "pageSize": 1, "fields": "files(id)"})["files"]
        return files[0]["id"] if files else None

    def _folder(self) -> str:
        body = {"name": FOLDER, "mimeType": _FOLDER_TYPE, "appProperties": {_MARK: "folder"}}
        return self._once("folder", lambda: self.api.call("POST", "/files", write=True, params={"fields": "id"}, json=body)["id"])

    def _upload(self, key: str, name: str, content: str) -> str:
        about = {"name": name, "parents": [self._folder()], "appProperties": {_MARK: key}}
        parts = [("application/json", json.dumps(about)), ("text/plain", content)]
        body = "".join(f"--{self.boundary}\r\nContent-Type: {kind}; charset=UTF-8\r\n\r\n{text}\r\n" for kind, text in parts) + f"--{self.boundary}--"
        return self.uploads.call("POST", "/files", write=True, params={"uploadType": "multipart", "fields": "id"}, content=body.encode())["id"]
