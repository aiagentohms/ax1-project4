"""Google Drive에 폴더와 파일 올리기 (D12).

서비스 계정은 저장 용량이 없어 개인 Drive에 올리지 못한다. drive_login.py로 연결한 사용자 계정을 쓴다.
권한은 `drive.file`이라 이 앱이 만든 파일만 읽고 쓴다.
"""

from functools import cache, partial
from hashlib import md5
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.external_items import ExternalItem, get_item, mark_item, plan_item
from hyeongu.core.http import ExternalError, UnknownResultError, call, read_json

SERVICE = "drive"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
HOST = "www.googleapis.com"
API = f"https://{HOST}/drive/v3/files"
UPLOAD = f"https://{HOST}/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
UPLOAD_TIMEOUT = httpx.Timeout(settings.external_timeout, write=60, read=600)


def is_connected() -> bool:
    return bool(settings.google_drive_token_file)


def ensure_folder(pool: Pool, run_id: UUID, key: str, name: str, parent: str | None) -> str:
    """폴더 ID. 전에 만든 것이 있으면 다시 쓰고, 사람이 지웠으면 새로 만든다."""
    item = plan(pool, run_id, key, name, parent)
    found = find(pool, run_id, item.payload["id"])

    if found and found["trashed"] or not found and item.status == "생성됨":
        new = {"id": new_id(pool, run_id), "이름": name, "폴더": parent}
        item = mark_item(pool, item, "예정", new["id"], new)
        found = None

    if not found:
        body = metadata(item) | {"mimeType": FOLDER}
        create(pool, run_id, item, partial(drive, pool, run_id, "POST", API, json=body))

    if item.status != "생성됨":
        mark_item(pool, item, "생성됨", item.payload["id"])

    return item.payload["id"]


def upload_file(
    pool: Pool, run_id: UUID, key: str, name: str, parent: str, data: bytes, mime_type: str
) -> None:
    """파일을 올리고 다시 읽어 내용이 같은지 확인한다. 이미 올렸으면 그대로 둔다."""
    item = plan(pool, run_id, key, name, parent)

    if item.status == "생성됨":
        return

    if item.payload["폴더"] != parent:  # 올리기 전에 꺼진 사이 폴더가 바뀌었다
        item = mark_item(pool, item, "예정", item.payload["id"], item.payload | {"폴더": parent})

    if not find(pool, run_id, item.payload["id"]):
        create(pool, run_id, item, partial(send, pool, run_id, item, data, mime_type))

    found = find(pool, run_id, item.payload["id"])

    if not found or found.get("md5Checksum") != md5(data).hexdigest():
        raise ExternalError("Drive에 올린 파일이 원본과 다릅니다.")

    mark_item(pool, item, "생성됨", item.payload["id"])


def plan(pool: Pool, run_id: UUID, key: str, name: str, parent: str | None) -> ExternalItem:
    """만들 파일의 ID를 먼저 받아 적어 둔다. 꺼졌다가 다시 해도 같은 ID라 두 개가 생기지 않는다 (T4)."""
    if item := get_item(pool, SERVICE, key):
        return item

    payload = {"id": new_id(pool, run_id), "이름": name, "폴더": parent}

    return plan_item(pool, run_id, SERVICE, key, payload)[0]


def new_id(pool: Pool, run_id: UUID) -> str:
    return drive(pool, run_id, "GET", f"{API}/generateIds?count=1")["ids"][0]


def create(pool: Pool, run_id: UUID, item: ExternalItem, request: partial[Any]) -> None:
    """만드는 요청을 보낸다. 결과를 모르면 다시 보내지 않고 같은 ID로 조회한다 (T6)."""
    try:
        request()
    except UnknownResultError:
        if not find(pool, run_id, item.payload["id"]):
            raise
    except ExternalError as e:
        if e.status != 409:  # 409면 같은 ID로 이미 만들었다
            raise


def send(pool: Pool, run_id: UUID, item: ExternalItem, data: bytes, mime_type: str) -> None:
    """5MB가 넘는 파일도 보낼 수 있게, 올릴 주소를 먼저 받고 그 주소로 내용을 보낸다."""
    link = drive(
        pool,
        run_id,
        "POST",
        f"{UPLOAD}?uploadType=resumable",
        json=metadata(item) | {"mimeType": mime_type},
        read=read_location,
    )

    if httpx.URL(link).host != HOST:  # 다른 곳에 회의 내용을 보내지 않는다
        raise ExternalError("Google이 준 업로드 주소가 아닙니다.")

    headers = {"Content-Type": mime_type}
    call(
        pool, run_id, "PUT", link, headers=headers, content=data, timeout=UPLOAD_TIMEOUT, write=True
    )


def read_location(response: httpx.Response) -> Any:
    return response.headers.get("Location", "") if response.is_success else read_json(response)


def metadata(item: ExternalItem) -> dict[str, Any]:
    body: dict[str, Any] = {"id": item.payload["id"], "name": item.payload["이름"]}

    if parent := item.payload["폴더"]:
        body["parents"] = [parent]

    return body


def find(pool: Pool, run_id: UUID, file_id: str) -> dict[str, Any] | None:
    try:
        return drive(pool, run_id, "GET", f"{API}/{file_id}?fields=id,trashed,md5Checksum")
    except ExternalError as e:
        if e.status == 404:
            return None
        raise


def drive(pool: Pool, run_id: UUID, method: str, url: str, **options: Any) -> Any:
    headers = {"Authorization": f"Bearer {access_token()}"}

    return call(pool, run_id, method, url, headers=headers, write=method != "GET", **options)


def folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def access_token() -> str:
    """연결한 계정의 토큰. 만료되면 새로 받는다."""
    try:
        credentials = load_credentials()
        if not credentials.valid:
            credentials.refresh(partial(Request(), timeout=int(settings.external_timeout)))
    except RefreshError as e:
        raise ExternalError("Drive 연결이 끊겼습니다. drive_login을 다시 실행하세요.") from e
    except (GoogleAuthError, OSError, ValueError) as e:
        raise ExternalError(f"Drive 토큰을 받지 못했습니다: {type(e).__name__}") from e

    return credentials.token


@cache
def load_credentials() -> Credentials:
    if not settings.google_drive_token_file:
        raise ExternalError("GOOGLE_DRIVE_TOKEN_FILE이 필요합니다. .env를 확인하세요.")

    path = Path(settings.google_drive_token_file)

    return Credentials.from_authorized_user_file(str(path), SCOPES)
