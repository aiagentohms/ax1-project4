"""Drive 원본 → 예산 확보 → 추출 → 검증 → 사람 검토 대기 그래프."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from openai import OpenAI

from .budget import MAXIMUM_REQUEST_USD
from .evidence_sources import (
    EvidenceMismatchError,
    EvidenceReferenceError,
    ReferenceExtraction,
    resolve_evidence,
    source_catalog,
)
from .extraction_store import ExtractionStore
from .observability import Telemetry
from .slack_intake import MeetingDetails
from .workflow import MEMBER, MODEL, Extraction, Reply, cost_usd

# 메타데이터·전사본을 포함한 입력 바이트 제한. 큰 파일은 자동 분할·추가 호출하지 않습니다.
MAX_INPUT_BYTES = 600_000
LiveExtractor = Callable[[dict[str, Any], str], Reply]


@dataclass
class ReferenceReply(Reply):
    evidence_mode: str = "source-ids-v1"


def live_openai_extractor(key: str) -> LiveExtractor:
    def extract(meeting: dict[str, Any], transcript: str) -> Reply:
        sources = source_catalog(transcript)
        # https://developers.openai.com/api/docs/guides/structured-outputs
        # https://developers.openai.com/api/docs/models/gpt-6-luna
        with OpenAI(api_key=key, max_retries=0, timeout=90.0) as client:
            response = client.responses.create(
                model=MODEL,
                instructions=(MEMBER / "src" / "live_prompt.txt").read_text(encoding="utf-8"),
                input=json.dumps(
                    {"meeting": meeting, "transcript_sources": sources}, ensure_ascii=False
                ),
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "live_meeting_extraction",
                        "schema": ReferenceExtraction.model_json_schema(),
                        "strict": True,
                    }
                },
                reasoning={"effort": "medium"},
                max_output_tokens=8000,
                service_tier="default",
                store=False,
            )
        usage = response.usage
        return ReferenceReply(
            text=response.output_text,
            model=response.model,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cached_tokens=usage.input_tokens_details.cached_tokens if usage else 0,
            complete=response.status == "completed",
        )

    return extract


def meeting_context(jobs: ExtractionStore, intake: str) -> dict[str, Any]:
    row = jobs.archives.intakes.get(intake)
    details = MeetingDetails.model_validate_json(row["details"])
    roster = {p["user_id"]: p for p in jobs.archives.intakes.members()}
    identifiers = set(details.attendees + details.candidates + details.decision_makers)
    if not identifiers <= roster.keys():
        raise ValueError("계정 명단을 확인해야 합니다.")
    names = [roster[i]["name"] for i in identifiers]
    if len(names) != len(set(names)):
        raise ValueError("동명이인의 이름을 구분한 뒤 분석해야 합니다.")

    def people(ids: list[str]) -> list[dict[str, str]]:
        return [{"name": roster[i]["name"], "role": roster[i]["role"]} for i in dict.fromkeys(ids)]

    return {
        "meeting_id": intake,
        "title": details.title,
        "date": details.date.isoformat(),
        "attendees": people(details.attendees),
        "candidates": people(details.candidates),
        "decision_makers": [roster[i]["name"] for i in details.decision_makers],
        "unlinked_candidates": details.unlinked_candidates,
    }


def validate_live(reply: Reply, meeting: dict[str, Any], transcript: str) -> Extraction:
    if (
        not reply.complete
        or not reply.text
        or reply.input_tokens is None
        or reply.output_tokens is None
        or reply.input_tokens < 0
        or reply.output_tokens < 0
    ):
        raise ValueError("응답 또는 사용량을 확인할 수 없습니다.")
    result = Extraction.model_validate_json(reply.text)
    names = {p["name"] for p in meeting["attendees"] + meeting["candidates"]}
    for group in (result.action_items, result.decisions, result.open_items):
        if len(group) > 60:
            raise ValueError("검토 가능한 항목 수를 초과했습니다.")
        for item in group:
            label = item.task if hasattr(item, "task") else item.text
            if len(label) > 1000 or len(item.evidence) > 2000:
                raise ValueError("검토 가능한 항목 길이를 초과했습니다.")
            if not item.evidence.strip() or any(
                not any(part.strip() in line for line in transcript.splitlines())
                for part in item.evidence.splitlines()
                if part.strip()
            ):
                raise EvidenceMismatchError("전사본에 없는 근거입니다.")
    for item in result.action_items:
        if item.owner is not None and item.owner not in names:
            raise ValueError("연결된 참석자·수행 후보 명단에 없는 담당자입니다.")
        if item.due is not None and item.due.isoformat() < meeting["date"]:
            raise ValueError("회의보다 이른 기한입니다.")
    return result


class LiveState(TypedDict, total=False):
    intake: str
    meeting: dict[str, Any]
    transcript: str
    reply: dict[str, Any]
    result: dict[str, Any]


class LiveExtraction:
    def __init__(
        self,
        jobs: ExtractionStore,
        drive: Any,
        extractor: LiveExtractor,
        checkpoint: Path,
        telemetry: Telemetry | None = None,
    ):
        self.jobs, self.drive, self.extractor, self.checkpoint = jobs, drive, extractor, checkpoint
        self.telemetry = telemetry or Telemetry()
        checkpoint.parent.mkdir(parents=True, exist_ok=True)

    def load(self, state: LiveState) -> dict[str, Any]:
        archive = self.jobs.archives.get(state["intake"])
        row = self.jobs.archives.intakes.get(state["intake"])
        if archive["status"] != "STORED" or row["status"] != "ARCHIVED":
            raise PermissionError("보관 및 분석 승인이 완료된 파일만 분석합니다.")
        metadata = self.drive.metadata(archive["drive_id"])
        linked = bool(
            metadata and metadata.get("appProperties", {}).get("dispatch_intake") == state["intake"]
        )
        if row["file_id"] == "drive:" + archive["drive_id"]:
            with self.jobs.store.connect() as db:
                original = db.execute(
                    "SELECT 1 FROM drive_inputs WHERE id=? AND intake=? AND digest=? AND folder=?",
                    (archive["drive_id"], state["intake"], archive["digest"], archive["folder_id"]),
                ).fetchone()
            linked = bool(original)
        if (
            not metadata
            or metadata.get("trashed")
            or archive["folder_id"] not in metadata.get("parents", [])
            or not linked
            or metadata.get("md5Checksum") != archive["digest"]
        ):
            raise ValueError("보관한 Drive 원본이 변경됐습니다.")
        data = self.drive.download(archive["drive_id"])
        if hashlib.md5(data, usedforsecurity=False).hexdigest() != archive["digest"]:
            raise ValueError("다운로드한 내용이 보관 원본과 다릅니다.")
        transcript = data.decode("utf-8-sig")
        if not transcript.strip() or "\x00" in transcript:
            raise ValueError("UTF-8 전사본 내용이 필요합니다.")
        meeting = meeting_context(self.jobs, state["intake"])
        payload = json.dumps(
            {"meeting": meeting, "transcript": transcript}, ensure_ascii=False
        ).encode()
        if len(payload) > MAX_INPUT_BYTES:
            raise ValueError("현재 추출 입력은 회의정보를 포함해 600KB까지만 지원합니다.")
        return {"meeting": meeting, "transcript": transcript}

    def call(self, state: LiveState) -> dict[str, Any]:
        job = self.jobs.get(state["intake"])
        if job["reply"]:
            return {"reply": json.loads(job["reply"])}
        generation = job.get("generation", "original")
        request_id = (
            "live-extraction:"
            + state["intake"]
            + (":" + generation if generation != "original" else "")
        )
        reservation = self.jobs.store.reserve(
            self.jobs.archives.intakes.settings.project, request_id, MAXIMUM_REQUEST_USD
        )
        self.jobs.begin_call(state["intake"], reservation)
        with self.telemetry.span("openai.extract", generation=True) as observation:
            reply = self.extractor(state["meeting"], state["transcript"])
            observation.reply(reply)
        self.jobs.save_reply(state["intake"], asdict(reply))
        return {"reply": asdict(reply)}

    def validate(self, state: LiveState) -> dict[str, Any]:
        saved_reply = dict(state["reply"])
        mode = saved_reply.pop("evidence_mode", "verbatim")
        reply = Reply(**saved_reply)
        job = self.jobs.get(state["intake"])
        with self.jobs.store.connect() as db:
            reservation = db.execute(
                "SELECT status FROM reservations WHERE id=?", (job["reservation"],)
            ).fetchone()
        if reservation and reservation["status"] == "RESERVED":
            self.jobs.store.settle(job["reservation"], cost_usd(reply))
        if mode == "source-ids-v1":
            # 원본 응답은 DB·체크포인트에 그대로 보존하고 검증용 인용문만 복원한다.
            if (
                not reply.complete
                or not reply.text
                or reply.input_tokens is None
                or reply.output_tokens is None
                or reply.input_tokens < 0
                or reply.output_tokens < 0
            ):
                raise ValueError("응답 또는 사용량을 확인할 수 없습니다.")
            resolved = resolve_evidence(reply.text, state["transcript"])
            reply = replace(reply, text=json.dumps(resolved, ensure_ascii=False))
        elif mode != "verbatim":
            raise EvidenceReferenceError("지원하지 않는 근거 참조 방식입니다.")
        result = validate_live(reply, state["meeting"], state["transcript"])
        return {
            "result": {
                "meeting": state["meeting"],
                "extraction": result.model_dump(mode="json"),
                "evidence_mode": mode,
                "model": reply.model,
                "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens,
                "cost_usd": cost_usd(reply),
            }
        }

    def finish(self, state: LiveState) -> dict[str, Any]:
        self.jobs.complete(state["intake"], state["result"])
        return {}

    def run(self, intake: str) -> None:
        generation = self.jobs.get(intake).get("generation", "original")
        with self.telemetry.extraction(intake, generation):
            self._run(intake)

    def _run(self, intake: str) -> None:
        # https://docs.langchain.com/oss/python/langgraph/persistence
        # 체크포인트와 운영 DB는 data/에만 저장하며 Git이나 로그로 출력하지 않습니다.
        with SqliteSaver.from_conn_string(str(self.checkpoint)) as saver:
            builder = StateGraph(LiveState)
            for name, function in (
                ("load", self.load),
                ("extract", self.call),
                ("validate", self.validate),
                ("save", self.finish),
            ):

                def observed(state: LiveState, function=function, name=name):
                    with self.telemetry.span("step." + name) as observation:
                        result = function(state)
                        if name == "validate":
                            extraction = result["result"]["extraction"]
                            observation.update(
                                metadata={
                                    "action_items": len(extraction["action_items"]),
                                    "decisions": len(extraction["decisions"]),
                                    "open_items": len(extraction["open_items"]),
                                }
                            )
                        return result

                builder.add_node(name, observed)
            builder.add_edge(START, "load")
            for source, target in (
                ("load", "extract"),
                ("extract", "validate"),
                ("validate", "save"),
                ("save", END),
            ):
                builder.add_edge(source, target)
            graph = builder.compile(checkpointer=saver)
            generation = self.jobs.get(intake).get("generation", "original")
            thread_id = intake if generation == "original" else intake + ":" + generation
            config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 8}
            saved = graph.get_state(config)
            graph.invoke(None if saved.values else {"intake": intake}, config)
