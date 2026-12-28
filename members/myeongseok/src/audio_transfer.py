"""음성 파일은 디스크로 스트리밍하고 Drive에는 제한된 크기의 조각으로 보낸다."""

from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .audio_config import MAX_AUDIO_BYTES
from .drive_api import BoundedRequest, DriveFailure, file_id


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest()


def drive_headers(drive: Any) -> dict[str, str]:
    if not drive.credentials.valid:
        drive.credentials.refresh(BoundedRequest())
    return {"Authorization": "Bearer " + drive.credentials.token}


def download_audio(url: str, headers: dict[str, str], path: Path, expected_size: int) -> str:
    if not 0 < expected_size <= MAX_AUDIO_BYTES:
        raise ValueError("음성 파일은 500MB 이하만 지원합니다.")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".part")
    try:
        with httpx.Client(timeout=60, follow_redirects=False) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise DriveFailure(response.status_code == 429 or response.status_code >= 500)
                size = 0
                with temporary.open("wb") as stream:
                    for chunk in response.iter_bytes(1024 * 1024):
                        size += len(chunk)
                        if size > expected_size or size > MAX_AUDIO_BYTES:
                            raise ValueError("음성 크기 제한 초과 또는 원본 변경")
                        stream.write(chunk)
                if size != expected_size:
                    raise ValueError("음성 다운로드가 완전하지 않습니다.")
        temporary.replace(path)
        return digest_file(path)
    finally:
        temporary.unlink(missing_ok=True)


def slack_download(slack: Any, info: dict[str, Any], path: Path) -> str:
    # https://docs.slack.dev/reference/objects/file-object/#authentication
    url = info.get("url_private_download") or info.get("url_private") or ""
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or target.hostname != "files.slack.com"
        or target.username
        or target.password
        or target.port not in {None, 443}
    ):
        raise ValueError("Slack 파일 주소가 아닙니다.")
    return download_audio(url, {"Authorization": "Bearer " + slack.token}, path, int(info["size"]))


def drive_download(drive: Any, identity: str, path: Path, size: int) -> str:
    # https://developers.google.com/workspace/drive/api/guides/manage-downloads
    return download_audio(
        "https://www.googleapis.com/drive/v3/files/" + file_id(identity) + "?alt=media",
        drive_headers(drive),
        path,
        size,
    )


def upload_audio(
    drive: Any,
    identity: str,
    folder: str,
    name: str,
    path: Path,
    intake: str,
    digest: str,
    *,
    input_demo: bool = False,
) -> None:
    # https://developers.google.com/workspace/drive/api/guides/manage-uploads#resumable
    # 재시도는 호출 장부가 최대 4회로 제한한다. 완료 응답 유실 시 같은 파일 ID를 재조회한다.
    size = path.stat().st_size
    if not 0 < size <= MAX_AUDIO_BYTES or digest_file(path) != digest:
        raise ValueError("음성 크기 또는 전송 무결성이 맞지 않습니다.")
    remote = drive.metadata(identity)
    marker = "dispatch_input_demo" if input_demo else "dispatch_intake"
    if remote is None:
        headers = drive_headers(drive)
        info = {
            "id": file_id(identity),
            "name": name,
            "parents": [file_id(folder)],
            "mimeType": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "appProperties": {marker: intake, "content_md5": digest},
        }
        with httpx.Client(timeout=60, follow_redirects=False) as client:
            response = client.post(
                "https://www.googleapis.com/upload/drive/v3/files",
                params={"uploadType": "resumable", "fields": "id"},
                json=info,
                headers={
                    **headers,
                    "X-Upload-Content-Length": str(size),
                    "X-Upload-Content-Type": info["mimeType"],
                },
            )
            if response.status_code not in {200, 201}:
                raise DriveFailure(response.status_code == 429 or response.status_code >= 500)
            location = response.headers.get("Location", "")
            target = urlsplit(location)
            if (
                target.scheme != "https"
                or target.hostname != "www.googleapis.com"
                or target.username
                or target.password
                or target.port not in {None, 443}
                or not target.path.startswith("/upload/drive/v3/files")
            ):
                raise DriveFailure()
            with path.open("rb") as stream:
                for offset in range(0, size, 8 * 1024 * 1024):
                    chunk = stream.read(8 * 1024 * 1024)
                    response = client.put(
                        location,
                        content=chunk,
                        headers={
                            **headers,
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}",
                        },
                    )
                    expected = {200, 201} if offset + len(chunk) == size else {308}
                    if response.status_code not in expected:
                        raise DriveFailure(
                            response.status_code == 429 or response.status_code >= 500
                        )
            remote = drive.metadata(identity)
    if (
        not remote
        or remote.get("trashed")
        or folder not in remote.get("parents", [])
        or remote.get("md5Checksum") != digest
        or remote.get("appProperties", {}).get(marker) != intake
    ):
        raise DriveFailure()
