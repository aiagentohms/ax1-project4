"""앱이 생성한 비공개 Drive 폴더와 변경 피드의 공식 API 어댑터."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from io import BytesIO
import json
from pathlib import Path
import re
from threading import Lock
from typing import Any, BinaryIO, Protocol

import google_auth_httplib2
import httplib2
from dotenv import dotenv_values
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

from ..config import DRIVE_FILE_SCOPE, external_drive_env

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
RUN_PROPERTY = "meetingIntakeRun"
_SANDBOX_PROPERTY = "meetingIntakeSandbox"
_FOLDER_MIME = "application/vnd.google-apps.folder"
_FILE_FIELDS = (
    "id,parents,mimeType,size,trashed,shared,ownedByMe,appProperties,version,sha256Checksum,"
    "capabilities(canAddChildren,canDownload)"
)
_DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024
# https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/watch
_MY_DRIVE_CHANGES = {"restrictToMyDrive": True, "includeItemsFromAllDrives": False, "supportsAllDrives": False}


class DriveRequestError(RuntimeError):
    """토큰, 원문 응답, 요청 주소를 노출하지 않는 Drive 오류."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _missing_watch(error: HttpError, channel_id: str) -> bool:
    # 일반 404나 접근 실패까지 이미 해제된 구독으로 취급하지 않는다.
    if error.status_code != 404 or len(error.content) > 16_384:
        return False
    try:
        payload = json.loads(error.content)
    except ValueError:
        return False
    details = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(details, dict) or details.get("code") != 404:
        return False
    errors = details.get("errors")
    if not isinstance(errors, list):
        return False
    # 실제 channels.stop 응답은 요청한 채널 ID와 Google 프로젝트 번호를 포함할 수 있다.
    prefix = re.escape(f"Channel '{channel_id}' not found for project '")
    channel_missing = re.compile(prefix + r"[0-9]+'\.?")
    for item in errors:
        if isinstance(item, dict) and item.get("reason") == "notFound":
            message = item.get("message")
            if isinstance(message, str) and (message == "Channel not found" or channel_missing.fullmatch(message.strip())):
                return True
    return False


def recording_suffix(mime: str) -> str:
    if mime == "audio/mpeg":
        return ".mp3"
    return ".m4a" if "m4a" in mime or mime == "audio/mp4" else ".wav"


class _BoundedDownload:
    def __init__(self, output: BinaryIO, size: int) -> None:
        self.output = output
        self.size = size
        self.written = 0

    def write(self, chunk: bytes) -> int:
        if self.written + len(chunk) > self.size:
            raise DriveRequestError("Drive 원본이 승인된 크기를 초과했습니다.")
        written = self.output.write(chunk)
        if written != len(chunk):
            raise DriveRequestError("Drive 원본을 임시 파일에 기록하지 못했습니다.")
        self.written += written
        return written


@dataclass(frozen=True, slots=True)
class ChangePage:
    file_ids: tuple[str, ...]
    cursor: str
    more: bool


class DriveAPI(Protocol):
    def require_sandbox_folder(self, folder_id: str) -> None: ...
    def generate_file_id(self) -> str: ...
    def get_file(self, file_id: str) -> dict[str, object] | None: ...
    def upload_original(self, file_id: str, folder_id: str, run_id: str, mime: str, audio: bytes) -> None: ...
    def download_original(self, file_id: str, output: BinaryIO, *, size: int) -> None: ...
    def start_cursor(self) -> str: ...
    def watch(self, cursor: str, channel_id: str, token: str, address: str, expiration_ms: int) -> tuple[str, int]: ...
    def stop_watch(self, channel_id: str, resource_id: str) -> None: ...
    def changes(self, cursor: str) -> ChangePage: ...


@dataclass(frozen=True, slots=True)
class DriveOAuth:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)

    @classmethod
    def from_dotenv(cls, path: Path) -> "DriveOAuth":
        path = external_drive_env(path)
        if not path.is_file():
            raise ValueError("별도 로컬 Drive 인증 .env가 필요합니다.")
        try:
            values = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
        except (OSError, UnicodeError):
            raise ValueError("Drive 인증 .env를 읽지 못했습니다.") from None

        def required(key: str) -> str:
            value = values.get(key)
            if not value or not value.strip():
                raise ValueError(f"Drive 인증 .env에 {key} 값이 없습니다.")
            return value

        return cls(required("DRIVE_CLIENT_ID"), required("DRIVE_CLIENT_SECRET"), required("DRIVE_REFRESH_TOKEN"))


class GoogleDriveAPI:
    def __init__(self, auth: DriveOAuth) -> None:
        self._credentials = Credentials(
            None, token_uri=GOOGLE_TOKEN_URI, client_id=auth.client_id, client_secret=auth.client_secret,
            refresh_token=auth.refresh_token, scopes=[DRIVE_FILE_SCOPE],
        )
        self._refresh_lock = Lock()

    @contextmanager
    def _service(self) -> Iterator[Any]:
        # httplib2.Http는 스레드 사이에 공유하지 않는다. 갱신 잠금은 API 호출 전에 끝낸다.
        try:
            with self._refresh_lock:
                if not self._credentials.valid:
                    with closing(httplib2.Http(timeout=10)) as token_http:
                        self._credentials.refresh(google_auth_httplib2.Request(token_http))
                access = Credentials(self._credentials.token)
            transport = httplib2.Http(timeout=15)
            with closing(transport):
                # https://developers.google.com/workspace/drive/api/guides/manage-uploads#resume-upload
                # Drive SDK가 308을 업로드 진행으로 처리하도록 리다이렉트 대상에서만 제외한다.
                transport.redirect_codes = transport.redirect_codes - {308}
                http = google_auth_httplib2.AuthorizedHttp(access, http=transport, max_refresh_attempts=0)
                service = build("drive", "v3", http=http, cache_discovery=False, static_discovery=True)
                yield service
        except HttpError as error:
            raise DriveRequestError("Drive API 요청을 확인하지 못했습니다.", status=error.status_code) from None
        except DriveRequestError:
            raise
        except Exception:
            raise DriveRequestError("Drive 연결 또는 OAuth 권한을 확인하지 못했습니다.") from None

    def get_file(self, file_id: str) -> dict[str, object] | None:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/files/get
        try:
            with self._service() as api:
                result = api.files().get(fileId=file_id, fields=_FILE_FIELDS).execute(num_retries=0)
        except DriveRequestError as error:
            if error.status == 404:
                return None
            raise
        if not isinstance(result, dict) or result.get("id") != file_id:
            raise DriveRequestError("Drive 파일 ID가 조회한 대상과 일치하지 않습니다.")
        return result

    def require_sandbox_folder(self, folder_id: str) -> None:
        item = self.get_file(folder_id)
        capabilities = item.get("capabilities") if item else None
        properties = item.get("appProperties") if item else None
        if not (item and item.get("mimeType") == _FOLDER_MIME and item.get("ownedByMe") is True
                and item.get("shared") is False and item.get("trashed") is False
                and isinstance(capabilities, dict) and capabilities.get("canAddChildren") is True
                and isinstance(properties, dict) and properties.get(_SANDBOX_PROPERTY) == "v1"):
            raise DriveRequestError("앱이 만든 비공개 Drive 테스트 폴더인지 확인하지 못했습니다.")

    def create_sandbox_folder(self) -> str:
        # https://developers.google.com/workspace/drive/api/guides/folder
        folder_id = self.generate_file_id()
        metadata = {"id": folder_id, "name": "Jeonggi Drive Sandbox", "mimeType": _FOLDER_MIME,
                    "appProperties": {_SANDBOX_PROPERTY: "v1"}}
        try:
            with self._service() as api:
                api.files().create(body=metadata, fields="id").execute(num_retries=0)
        except DriveRequestError:
            # 쓰기 결과가 없으면 같은 ID로 재조회하고 새 폴더를 자동으로 만들지 않는다.
            self.require_sandbox_folder(folder_id)
            return folder_id
        self.require_sandbox_folder(folder_id)
        return folder_id

    def generate_file_id(self) -> str:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/files/generateIds
        with self._service() as api:
            response = api.files().generateIds(count=1, space="drive", type="files").execute(num_retries=0)
        ids = response.get("ids")
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not ids[0]:
            raise DriveRequestError("Drive에서 파일 ID를 발급받지 못했습니다.")
        return ids[0]

    def upload_original(self, file_id: str, folder_id: str, run_id: str, mime: str, audio: bytes) -> None:
        # https://developers.google.com/workspace/drive/api/guides/manage-uploads#pre-generated-ids
        metadata = {"id": file_id, "name": f"recording-{run_id}{recording_suffix(mime)}", "parents": [folder_id],
                    "mimeType": mime, "appProperties": {RUN_PROPERTY: run_id}}
        with BytesIO(audio) as content, self._service() as api:
            media = MediaIoBaseUpload(content, mimetype=mime, chunksize=8 * 1024 * 1024, resumable=True)
            api.files().create(body=metadata, media_body=media, fields="id").execute(num_retries=0)

    def download_original(self, file_id: str, output: BinaryIO, *, size: int) -> None:
        # https://developers.google.com/workspace/drive/api/guides/manage-downloads#download-content
        if type(size) is not int or size <= 0:
            raise DriveRequestError("승인된 원본 크기가 유효하지 않습니다.")
        bounded = _BoundedDownload(output, size)
        with self._service() as api:
            request = api.files().get_media(fileId=file_id, supportsAllDrives=False)
            media = MediaIoBaseDownload(bounded, request, chunksize=_DOWNLOAD_CHUNK_BYTES)
            for _ in range((size + _DOWNLOAD_CHUNK_BYTES - 1) // _DOWNLOAD_CHUNK_BYTES + 1):
                _, done = media.next_chunk(num_retries=0)
                if done:
                    if bounded.written != size:
                        raise DriveRequestError("Drive 다운로드 길이가 승인된 크기와 다릅니다.")
                    return
        raise DriveRequestError("제한한 청크 수 안에 Drive 원본을 받지 못했습니다.")

    def start_cursor(self) -> str:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/getStartPageToken
        with self._service() as api:
            result = api.changes().getStartPageToken(supportsAllDrives=False).execute(num_retries=0)
        cursor = result.get("startPageToken")
        if not isinstance(cursor, str) or not cursor:
            raise DriveRequestError("Drive 변경 목록의 시작점을 받지 못했습니다.")
        return cursor

    def watch(self, cursor: str, channel_id: str, token: str, address: str, expiration_ms: int) -> tuple[str, int]:
        # https://developers.google.com/workspace/drive/api/guides/push
        body = {"id": channel_id, "type": "web_hook", "address": address, "token": token,
                "expiration": str(expiration_ms)}
        with self._service() as api:
            reply = api.changes().watch(pageToken=cursor, body=body, **_MY_DRIVE_CHANGES).execute(num_retries=0)
        resource = reply.get("resourceId")
        try:
            expiry = int(reply["expiration"])
        except (ValueError, TypeError, KeyError):
            raise DriveRequestError("Drive 구독 만료 시각을 확인하지 못했습니다.") from None
        if reply.get("id") != channel_id or not isinstance(resource, str) or not resource:
            raise DriveRequestError("Drive 구독 채널 또는 리소스가 일치하지 않습니다.")
        return resource, expiry

    def stop_watch(self, channel_id: str, resource_id: str) -> None:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/channels/stop
        with self._service() as api:
            try:
                api.channels().stop(body={"id": channel_id, "resourceId": resource_id}).execute(num_retries=0)
            except HttpError as error:
                if not _missing_watch(error, channel_id):
                    raise

    def changes(self, cursor: str) -> ChangePage:
        # https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/list
        with self._service() as api:
            reply = api.changes().list(pageToken=cursor, spaces="drive", pageSize=100,
                                       fields="changes(fileId,removed),nextPageToken,newStartPageToken",
                                       **_MY_DRIVE_CHANGES).execute(num_retries=0)
        next_page = reply.get("nextPageToken")
        next_cursor = next_page or reply.get("newStartPageToken")
        changes = reply.get("changes", [])
        if not isinstance(next_cursor, str) or not next_cursor or not isinstance(changes, list):
            raise DriveRequestError("Drive 변경 목록의 다음 위치를 확인하지 못했습니다.")
        ids = dict.fromkeys(
            item["fileId"] for item in changes if isinstance(item, dict) and item.get("removed") is not True
            and isinstance(item.get("fileId"), str) and item["fileId"]
        )
        return ChangePage(tuple(ids), next_cursor, bool(next_page))
