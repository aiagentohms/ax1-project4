"""승인된 전용 Drive 폴더의 신규 전사본을 공통 접수 큐로 연결합니다."""

from __future__ import annotations

import time
from typing import Any

from dotenv import dotenv_values
from google.oauth2.credentials import Credentials
from starlette.concurrency import run_in_threadpool

from .audio_config import maximum, supported
from .drive_api import DriveAPI, DriveFailure, DriveSettings, file_id
from .slack_intake import IntakeStore
from .workflow import MEMBER

WATCH_SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def watch_api() -> DriveAPI:
    settings = DriveSettings.load()
    token = dotenv_values(MEMBER / ".env", interpolate=False).get(
        "GOOGLE_DRIVE_WATCH_REFRESH_TOKEN"
    )
    if not token:
        raise ValueError("Drive 직접 입력용 별도 Google 로그인이 필요합니다.")
    api = DriveAPI(settings)
    api.credentials = Credentials(
        token=None,
        refresh_token=token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.client_id.get_secret_value(),
        client_secret=settings.client_secret.get_secret_value(),
        scopes=[WATCH_SCOPE],
    )
    return api


class DriveWatch:
    def __init__(self, intakes: IntakeStore, api: Any):
        self.intakes, self.store, self.api = intakes, intakes.store, api
        self.folder = file_id(api.settings.folder_id)
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS drive_inputs(
                    id TEXT PRIMARY KEY, intake TEXT UNIQUE, digest TEXT NOT NULL, folder TEXT NOT NULL,
                    name TEXT NOT NULL, size INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS drive_watch_state(
                    folder TEXT PRIMARY KEY, initialized INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0);
            """)
            db.execute("INSERT OR IGNORE INTO drive_watch_state(folder) VALUES(?)", (self.folder,))

    def poll(self) -> bool:
        with self.store.connect() as db:
            state = db.execute(
                "SELECT * FROM drive_watch_state WHERE folder=?", (self.folder,)
            ).fetchone()
        if state["failures"] >= 4 or state["due"] > time.time():
            return False
        try:
            files, token = [], None
            # https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list
            for _ in range(10):
                params = {
                    "q": "'" + self.folder + "' in parents and trashed=false",
                    "pageSize": 100,
                    "fields": "nextPageToken,files(id,name,size,mimeType,md5Checksum,parents,trashed,appProperties)",
                    "spaces": "drive",
                    **({"pageToken": token} if token else {}),
                }
                result = self.api.request("GET", "files", params=params)
                files.extend(result.get("files", []))
                token = result.get("nextPageToken")
                if not token:
                    break
            if token:
                raise ValueError("현재 직접 입력 폴더는 최대 1000파일까지 지원합니다.")
            for item in files:
                name, digest = item.get("name", ""), item.get("md5Checksum")
                if (
                    not supported(name)
                    or not digest
                    or item.get("trashed")
                    or self.folder not in item.get("parents", [])
                    or not 0 < int(item.get("size", 0)) <= maximum(name)
                    or item.get("appProperties", {}).get("dispatch_intake")
                ):
                    continue
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute(
                        "SELECT 1 FROM drive_inputs WHERE id=?", (item["id"],)
                    ).fetchone():
                        continue
                    duplicate = db.execute(
                        "SELECT 1 FROM drive_archives WHERE drive_id=? OR digest=?",
                        (item["id"], digest),
                    ).fetchone()
                    if (
                        not duplicate
                        and db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_jobs'"
                        ).fetchone()
                    ):
                        duplicate = db.execute(
                            "SELECT 1 FROM audio_jobs WHERE raw_id=? OR raw_digest=?",
                            (item["id"], digest),
                        ).fetchone()
                    # 처음 켰을 때 이미 있는 파일은 기준선으로만 저장합니다.
                    intake = None
                    if state["initialized"] and not duplicate:
                        from uuid import uuid4

                        intake = uuid4().hex
                        settings = self.intakes.settings
                        db.execute(
                            "INSERT INTO slack_intakes(id,team,channel,file_id,uploader,status) VALUES(?,?,?,?,?,'RECEIVED')",
                            (
                                intake,
                                settings.team,
                                settings.channel,
                                "drive:" + file_id(item["id"]),
                                settings.admin,
                            ),
                        )
                    db.execute(
                        "INSERT INTO drive_inputs VALUES(?,?,?,?,?,?)",
                        (item["id"], intake, digest, self.folder, name, int(item["size"])),
                    )
            with self.store.connect() as db:
                db.execute(
                    "UPDATE drive_watch_state SET initialized=1,failures=0,due=? WHERE folder=?",
                    (time.time() + 60, self.folder),
                )
            return True
        except Exception:
            with self.store.connect() as db:
                db.execute(
                    "UPDATE drive_watch_state SET failures=failures+1,due=? WHERE folder=?",
                    (time.time() + 30 * 2 ** state["failures"], self.folder),
                )
            return False

    def metadata(self, intake: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM drive_inputs WHERE intake=?", (intake,)).fetchone()
        if row is None:
            raise ValueError("연결된 Drive 입력이 없습니다.")
        metadata = self.api.metadata(row["id"])
        if (
            not metadata
            or metadata.get("trashed")
            or row["folder"] not in metadata.get("parents", [])
            or metadata.get("md5Checksum") != row["digest"]
        ):
            raise DriveFailure()
        return {**dict(row), **metadata}


async def poll_drive(watcher: DriveWatch) -> bool:
    return await run_in_threadpool(watcher.poll)
