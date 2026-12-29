"""최소 OAuth 권한으로 전사본을 보관하는 Google Drive 클라이언트."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from pydantic import BaseModel, SecretStr

from .workflow import MEMBER

SCOPE = "https://www.googleapis.com/auth/drive.file"
MAX_BYTES = 5_000_000
FOLDER_MIME = "application/vnd.google-apps.folder"


class DriveFailure(Exception):
    def __init__(self, retryable: bool = False):
        super().__init__("Drive 요청 실패: 인증·권한·연결 상태를 확인해 주세요.")
        self.retryable = retryable


class DriveSettings(BaseModel):
    client_id: SecretStr
    client_secret: SecretStr
    refresh_token: SecretStr = SecretStr("")
    folder_id: str = ""

    @classmethod
    def load(cls, path: Path = MEMBER / ".env", require_ready: bool = True) -> "DriveSettings":
        values = dotenv_values(path, interpolate=False)
        names = {
            "client_id": "GOOGLE_CLIENT_ID",
            "client_secret": "GOOGLE_CLIENT_SECRET",
            "refresh_token": "GOOGLE_REFRESH_TOKEN",
            "folder_id": "GOOGLE_DRIVE_FOLDER_ID",
        }
        required = (
            names
            if require_ready
            else {k: v for k, v in names.items() if k in {"client_id", "client_secret"}}
        )
        missing = [v for v in required.values() if not values.get(v)]
        if missing:
            raise ValueError("Drive 설정 누락: " + ", ".join(missing))
        result = cls(**{k: values.get(v) or "" for k, v in names.items()})
        if result.folder_id:
            file_id(result.folder_id)
        return result


def file_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ValueError("Drive ID 형식이 맞지 않습니다.")
    return value


class BoundedRequest(Request):
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["timeout"] = 20
        return super().__call__(*args, **kwargs)


class DriveAPI:
    def __init__(self, settings: DriveSettings):
        # https://developers.google.com/workspace/drive/api/quickstart/python
        self.settings = settings
        self.credentials = Credentials(
            token=None,
            refresh_token=settings.refresh_token.get_secret_value(),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=settings.client_id.get_secret_value(),
            client_secret=settings.client_secret.get_secret_value(),
            scopes=[SCOPE],
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        upload: bool = False,
        missing_ok: bool = False,
        conflict_ok: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        try:
            if not self.credentials.valid:
                self.credentials.refresh(BoundedRequest())
            root = "https://www.googleapis.com/" + ("upload/" if upload else "") + "drive/v3/"
            headers = kwargs.pop("headers", {})
            headers["Authorization"] = "Bearer " + self.credentials.token
            with httpx.Client(timeout=30, follow_redirects=False) as client:
                response = client.request(method, root + path, headers=headers, **kwargs)
            if missing_ok and response.status_code == 404:
                return None
            if conflict_ok and response.status_code == 409:
                return None
            if response.status_code not in {200, 201}:
                raise DriveFailure(response.status_code == 429 or response.status_code >= 500)
            result = response.json()
            if not isinstance(result, dict):
                raise DriveFailure()
            return result
        except GoogleAuthError:
            raise DriveFailure() from None
        except httpx.HTTPError:
            raise DriveFailure(True) from None
        except (ValueError, TypeError):
            raise DriveFailure() from None

    def generate_id(self) -> str:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/files/generateIds
        result = self.request(
            "GET", "files/generateIds", params={"count": 1, "space": "drive", "type": "files"}
        )
        return file_id(result["ids"][0])

    def metadata(self, identity: str) -> dict[str, Any] | None:
        return self.request(
            "GET",
            "files/" + file_id(identity),
            missing_ok=True,
            params={"fields": "id,name,size,mimeType,parents,trashed,md5Checksum,appProperties"},
        )

    def check_folder(self, identity: str) -> None:
        metadata = self.metadata(identity)
        if not metadata or metadata.get("trashed") or metadata.get("mimeType") != FOLDER_MIME:
            raise DriveFailure()

    def download(self, identity: str) -> bytes:
        # https://developers.google.com/workspace/drive/api/guides/manage-downloads
        try:
            if not self.credentials.valid:
                self.credentials.refresh(BoundedRequest())
            with httpx.Client(timeout=30, follow_redirects=False) as client:
                with client.stream(
                    "GET",
                    "https://www.googleapis.com/drive/v3/files/" + file_id(identity),
                    params={"alt": "media"},
                    headers={"Authorization": "Bearer " + self.credentials.token},
                ) as response:
                    if response.status_code != 200:
                        raise DriveFailure(
                            response.status_code == 429 or response.status_code >= 500
                        )
                    data = bytearray()
                    for part in response.iter_bytes():
                        data.extend(part)
                        if len(data) > MAX_BYTES:
                            raise ValueError("전사본 크기 제한을 초과했습니다.")
                    return bytes(data)
        except GoogleAuthError:
            raise DriveFailure() from None
        except httpx.HTTPError:
            raise DriveFailure(True) from None

    def create_folder(
        self, identity: str, *, name: str = "Dispatch 회의 전사본", parent: str | None = None
    ) -> None:
        # https://developers.google.com/workspace/drive/api/guides/folder
        if self.metadata(identity) is None:
            self.request(
                "POST",
                "files",
                json={
                    "id": file_id(identity),
                    "name": name,
                    "mimeType": FOLDER_MIME,
                    **({"parents": [file_id(parent)]} if parent else {}),
                },
                conflict_ok=True,
            )
        self.check_folder(identity)
        if parent and parent not in (self.metadata(identity) or {}).get("parents", []):
            raise DriveFailure()

    def upload(
        self, identity: str, folder: str, name: str, data: bytes, intake: str, digest: str
    ) -> None:
        # https://developers.google.com/workspace/drive/api/guides/manage-uploads
        # https://developers.google.com/workspace/drive/api/guides/create-file#generate-ids
        if not data or len(data) > MAX_BYTES:
            raise ValueError("전사본은 0바이트 초과 5MB 이하만 지원합니다.")
        metadata = self.metadata(identity)
        if metadata is None:
            boundary = "dispatch_" + uuid4().hex
            info = {
                "id": file_id(identity),
                "name": name,
                "parents": [file_id(folder)],
                "mimeType": "text/markdown" if name.lower().endswith(".md") else "text/plain",
                "appProperties": {"dispatch_intake": intake, "content_md5": digest},
            }
            body = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
                + json.dumps(info, ensure_ascii=False).encode()
                + f"\r\n--{boundary}\r\nContent-Type: {info['mimeType']}\r\n\r\n".encode()
                + data
                + f"\r\n--{boundary}--\r\n".encode()
            )
            self.request(
                "POST",
                "files",
                upload=True,
                conflict_ok=True,
                params={"uploadType": "multipart", "fields": "id"},
                headers={"Content-Type": "multipart/related; boundary=" + boundary},
                content=body,
            )
            metadata = self.metadata(identity)
        if (
            not metadata
            or metadata.get("trashed")
            or folder not in metadata.get("parents", [])
            or metadata.get("md5Checksum") != digest
            or metadata.get("appProperties", {}).get("dispatch_intake") != intake
        ):
            raise DriveFailure()
