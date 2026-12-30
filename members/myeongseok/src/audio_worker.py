"""승인된 음성의 로컬 전사와 확인된 전사본 게시. 추출은 기존 검증 경로를 재사용한다."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from .archive_names import archive_name
from .audio_transfer import digest_file, drive_download
from .speech_api import validate_utterances
from .workflow import MEMBER


def render_transcript(
    rows: list[dict[str, Any]], mapping: dict[str, str], members: list[dict[str, Any]]
) -> bytes:
    names = {member["user_id"]: member["name"] for member in members}
    lines = []
    for row in validate_utterances(rows):
        speaker = str(row["speaker"])
        selected = mapping[speaker]
        if selected != "unknown" and selected not in names:
            raise ValueError("확인한 화자의 프로젝트 명단이 변경됐습니다.")
        name = names[selected] if selected != "unknown" else f"화자 {int(speaker) + 1}(이름 미확인)"
        lines.append(f"[{row['start']:.2f}–{row['end']:.2f}초] {name}: {row['text']}")
    data = "\n".join(lines).encode("utf-8")
    if len(data) > 600_000:
        raise ValueError("추출 가능한 전사본 크기를 초과했습니다.")
    return data


def audio_step(jobs: Any, speech: Any, drive: Any, source_drive: Any) -> bool:
    job = jobs.claim()
    if job is None:
        return False
    intake = job["intake"]
    path = MEMBER / "data" / "audio" / (intake + ".audio")
    try:
        if job["status"] == "PUBLISH":
            rows = validate_utterances(json.loads(job["result"]))
            data = render_transcript(rows, json.loads(job["mapping"]), jobs.intakes.members())
            digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
            if not job["transcript_id"]:
                identity = drive.generate_id()
                jobs.update(intake, transcript_id=identity, transcript_digest=digest)
            else:
                identity = job["transcript_id"]
                if job["transcript_digest"] != digest:
                    raise ValueError("게시 중 전사본 내용이 변경됐습니다.")
            drive.upload(
                identity,
                job["folder"],
                archive_name(jobs.intakes.get(intake), intake, transcript=True),
                data,
                intake,
                digest,
            )
            jobs.publish_complete(intake)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # 원격 게시·DB 완료 뒤 캐시 정리만 실패해도 완료 결과를 되돌리지 않는다.
                jobs.update(intake, last_error="LocalAudioCleanupFailed")
            return True
        state = speech.request("GET", job["job_id"])
        if state["status"] == "missing":
            if job["uploads"] >= 2:
                raise ValueError("전사 서버 재시작 또는 작업 유실: 자동 제출 한도 도달")
            remote = source_drive.metadata(job["raw_id"])
            if (
                not remote
                or remote.get("trashed")
                or job["folder"] not in remote.get("parents", [])
                or remote.get("md5Checksum") != job["raw_digest"]
            ):
                raise ValueError("승인한 음성 원본이 변경됐습니다.")
            if not path.exists() or digest_file(path) != job["raw_digest"]:
                digest = drive_download(source_drive, job["raw_id"], path, int(remote["size"]))
                if digest != job["raw_digest"]:
                    raise ValueError("음성 다운로드 무결성 실패")
            # 요청 전에 횟수를 기록해 응답 유실 때도 무제한 재제출하지 않는다.
            jobs.update(intake, uploads=job["uploads"] + 1)
            state = speech.request("PUT", job["job_id"], path)
        if state["status"] == "done":
            rows = validate_utterances(state.get("utterances"))
            jobs.update(
                intake, status="MAPPING", result=json.dumps(rows, ensure_ascii=False), lease=0
            )
            # 영속 응답을 저장한 뒤 GPU 서버의 메모리 결과를 정리한다.
            try:
                speech.request("DELETE", job["job_id"])
            except Exception:
                pass
        elif state["status"] in {"waiting", "running", "receiving"}:
            jobs.update(
                intake, status="WAITING", polls=job["polls"] + 1, due=time.time() + 5, lease=0
            )
        else:
            raise ValueError("음성 전사 실패: 수동 확인이 필요합니다.")
    except Exception as exc:
        jobs.fail(job, exc)
    return True


async def notify_audio(jobs: Any, slack: Any) -> bool:
    with jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute(
            """SELECT * FROM audio_jobs j WHERE status IN ('MAPPING','FAILED')
            AND notified=0 AND notice_attempts<4 AND notice_due<=?
            AND (j.status='FAILED' OR NOT EXISTS(SELECT 1 FROM audio_previews p WHERE p.intake=j.intake
                AND p.status IN ('PENDING','RUNNING','RETRY'))) LIMIT 1""",
            (time.time(),),
        ).fetchone()
        if job is None:
            return False
        job = dict(job)
        db.execute(
            "UPDATE audio_jobs SET notice_attempts=notice_attempts+1,notice_due=? WHERE intake=?",
            (time.time() + 300, job["intake"]),
        )
    row = await run_in_threadpool(jobs.intakes.get, job["intake"])
    text = (
        "음성 전사가 끝났습니다. 발언 예시와 음성 샘플로 화자 이름을 확인해 주세요. 음성 듣기는 Drive 접근 계정으로 열립니다. 아직 업무를 추출·등록하지 않았습니다."
        if job["status"] == "MAPPING"
        else "음성 처리를 중단했습니다. 서버 연결·음성 길이·작업 장부를 확인해 주세요. 자동으로 계속 재시도하지 않습니다."
    )
    blocks = [{"type": "section", "text": {"type": "plain_text", "text": text}}]
    if job["status"] == "MAPPING":
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "audio_speakers",
                        "text": {"type": "plain_text", "text": "화자 확인·추출 시작"},
                        "value": job["intake"],
                    }
                ],
            }
        )
    try:
        await slack.call(
            "chat.postMessage",
            channel=row["channel"],
            thread_ts=row["message_ts"],
            text=text,
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
        await run_in_threadpool(jobs.update, job["intake"], notified=1)
    except Exception:
        pass
    return True
