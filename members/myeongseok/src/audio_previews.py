"""화자 확인용 짧은 샘플을 기존 비공개 Drive 폴더에 보관한다."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from .archive_names import archive_name
from .audio_transfer import digest_file, drive_download, upload_audio
from .drive_api import file_id
from .speech_api import validate_utterances
from .workflow import MEMBER

MAX_SECONDS = 10.0


def initialize(store: Any) -> None:
    with store.connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS audio_previews(
            intake TEXT NOT NULL, speaker INTEGER NOT NULL, start REAL NOT NULL,
            end REAL NOT NULL, excerpt TEXT NOT NULL,
            file_id TEXT, digest TEXT, status TEXT NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
            lease REAL NOT NULL DEFAULT 0, last_error TEXT,
            PRIMARY KEY(intake,speaker))""")
        db.execute("CREATE TABLE IF NOT EXISTS audio_preview_batches(intake TEXT PRIMARY KEY)")


def segments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = validate_utterances(rows)
    selected = []
    for speaker in sorted({r["speaker"] for r in rows}):
        candidates = [r for r in rows if r["speaker"] == speaker and r["end"] > r["start"]]
        if not candidates:
            continue
        # 짧은 추임새보다 충분한 길이의 발언을 택하되 샘플은 최대10초만 만든다.
        best = max(candidates, key=lambda r: min(r["end"] - r["start"], MAX_SECONDS))
        selected.append(
            {
                "speaker": speaker,
                "start": best["start"],
                "end": min(best["end"], best["start"] + MAX_SECONDS),
                "excerpt": best["text"][:300],
            }
        )
    return selected


def listing(jobs: Any, intake: str) -> list[dict[str, Any]]:
    with jobs.store.connect() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT * FROM audio_previews WHERE intake=? ORDER BY speaker", (intake,)
            ).fetchall()
        ]


def cut(source: Path, destination: Path, start: float, end: float) -> None:
    if not 0 <= start < end or end - start > MAX_SECONDS + 0.001:
        raise ValueError("샘플 구간은 0초 이상, 10초 이하여야 합니다.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # 기존 설치 FFmpeg만 사용하고 원본 안의 외부 주소는 열지 않는다.
    subprocess.run(
        [
            str(MEMBER / "data/bin/ffmpeg.exe"),
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-protocol_whitelist",
            "file",
            "-ss",
            str(start),
            "-i",
            str(source),
            "-t",
            str(end - start),
            "-map_metadata",
            "-1",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "64k",
            str(destination),
        ],
        check=True,
        timeout=45,
        capture_output=True,
    )
    if not destination.exists() or not 0 < destination.stat().st_size <= 200_000:
        raise ValueError("음성 샘플을 만들지 못했습니다.")


def prepare_one(jobs: Any, drive: Any, source_drive: Any) -> bool:
    now = time.time()
    with jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("""SELECT j.* FROM audio_jobs j WHERE j.status='MAPPING'
            AND NOT EXISTS(SELECT 1 FROM audio_preview_batches p WHERE p.intake=j.intake)
            ORDER BY j.began LIMIT 1""").fetchone()
        if job:
            db.execute("INSERT INTO audio_preview_batches VALUES(?)", (job["intake"],))
            for part in segments(json.loads(job["result"])):
                db.execute(
                    "INSERT OR IGNORE INTO audio_previews(intake,speaker,start,end,excerpt) VALUES(?,?,?,?,?)",
                    (job["intake"], part["speaker"], part["start"], part["end"], part["excerpt"]),
                )
        db.execute(
            """UPDATE audio_previews SET status='FAILED',last_error='LeaseExpired'
            WHERE status='RUNNING' AND lease<=? AND attempts>=2""",
            (now,),
        )
        sample = db.execute(
            """SELECT p.* FROM audio_previews p JOIN audio_jobs j
            ON j.intake=p.intake WHERE j.status='MAPPING' AND p.attempts<2 AND p.due<=?
            AND (p.status IN ('PENDING','RETRY') OR (p.status='RUNNING' AND p.lease<=?))
            ORDER BY p.intake,p.speaker LIMIT 1""",
            (now, now),
        ).fetchone()
        if not sample:
            return False
        sample = dict(sample)
        db.execute(
            "UPDATE audio_previews SET status='RUNNING',attempts=attempts+1,lease=? WHERE intake=? AND speaker=?",
            (now + 240, sample["intake"], sample["speaker"]),
        )
    intake, speaker = sample["intake"], sample["speaker"]
    original = MEMBER / "data/audio" / (intake + ".audio")
    clip = MEMBER / "data/audio_previews" / f"{intake}_{speaker}.mp3"
    try:
        job = jobs.get(intake)
        remote = source_drive.metadata(job["raw_id"])
        if (
            not remote
            or remote.get("trashed")
            or job["folder"] not in remote.get("parents", [])
            or remote.get("md5Checksum") != job["raw_digest"]
        ):
            raise ValueError("승인한 원본이 변경돼 샘플을 만들지 않습니다.")
        if not original.exists() or digest_file(original) != job["raw_digest"]:
            drive_download(source_drive, job["raw_id"], original, int(remote["size"]))
        if digest_file(original) != job["raw_digest"]:
            raise ValueError("원본 무결성이 맞지 않습니다.")
        cut(original, clip, sample["start"], sample["end"])
        digest = digest_file(clip)
        if sample["digest"] and sample["digest"] != digest:
            raise ValueError("재시도 중 샘플 내용이 변경됐습니다.")
        identity = sample["file_id"] or drive.generate_id()
        with jobs.store.connect() as db:
            db.execute(
                "UPDATE audio_previews SET file_id=?,digest=? WHERE intake=? AND speaker=?",
                (identity, digest, intake, speaker),
            )
        row = jobs.intakes.get(intake)
        prefix = archive_name(row, intake, transcript=True).removesuffix(f"_전사본_{intake}.txt")
        upload_audio(
            drive,
            identity,
            job["folder"],
            f"{prefix}_화자{speaker + 1}_샘플_{intake}.mp3",
            clip,
            intake,
            digest,
        )
        with jobs.store.connect() as db:
            db.execute(
                "UPDATE audio_previews SET status='DONE',lease=0,last_error=NULL WHERE intake=? AND speaker=?",
                (intake, speaker),
            )
    except Exception as exc:
        # 선택 보조 기능의 실패가 본 전사·화자 확인을 FAILED로 바꾸지 않게 분리한다.
        terminal = sample["attempts"] + 1 >= 2 or isinstance(exc, (ValueError, FileNotFoundError))
        with jobs.store.connect() as db:
            db.execute(
                "UPDATE audio_previews SET status=?,lease=0,due=?,last_error=? WHERE intake=? AND speaker=?",
                ("FAILED" if terminal else "RETRY", now + 30, type(exc).__name__, intake, speaker),
            )
    finally:
        try:
            clip.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def url(sample: dict[str, Any]) -> str:
    return "https://drive.google.com/file/d/" + file_id(sample["file_id"]) + "/view"
