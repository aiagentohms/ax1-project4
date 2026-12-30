"""입력 → 추출 → 검증 → 저장을 연결하는 첫 번째 LangGraph."""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, TypedDict

from dotenv import dotenv_values
from langgraph.graph import END, START, StateGraph
from openai import APIError, OpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.schemas.result import ActionItem, Metrics, ModelUse, Note, ResultFile, RunInfo, UsageItem
from shared.tools.validate import check
from .control import BudgetExceeded

ROOT = Path(__file__).resolve().parents[3]
MEMBER = ROOT / "members" / "myeongseok"
MODEL = "gpt-6-luna"


class Attendee(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    role: str


class Meeting(BaseModel):
    model_config = ConfigDict(extra="forbid")
    meeting_id: Literal["P1", "P2"]
    title: str
    date: date
    meeting_type: str
    attendees: list[Attendee] = Field(min_length=1)


class Extraction(BaseModel):
    """LLM에는 추출 내용만 맡기고 실행 기록은 코드가 채웁니다."""
    model_config = ConfigDict(extra="forbid")
    action_items: list[ActionItem]
    decisions: list[Note]
    open_items: list[Note]


@dataclass
class Reply:
    text: str
    model: str = MODEL
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int = 0
    complete: bool = True
    calls: int = 1
    provider: str = "openai"


class State(TypedDict, total=False):
    meeting_id: str
    trial: int
    output: Path
    demo: bool
    practice: bool
    run_note: str
    started_at: datetime
    clock: float
    meeting: Meeting
    transcript: str
    reply: Reply
    extraction: Extraction
    errors: list[str]
    result: ResultFile
    passed: bool


Extractor = Callable[[Meeting, str], Reply]


def read_practice(meeting_id: str, root: Path = ROOT) -> tuple[Meeting, str]:
    """허용된 연습 입력만 읽습니다."""
    if meeting_id not in {"P1", "P2"}:
        raise ValueError("현재 버전은 연습용 P1·P2만 지원합니다.")
    folder = root / "shared" / "eval-set" / meeting_id
    meeting = Meeting.model_validate_json((folder / "input.json").read_text(encoding="utf-8"))
    if meeting.meeting_id != meeting_id:
        raise ValueError("폴더와 input.json의 회의 ID가 다릅니다.")
    lines: list[str] = []
    in_script = False
    for raw in (folder / "script.md").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line == "## 대본":
            in_script = True
            continue
        if in_script and line.startswith("## "):
            break
        match = re.fullmatch(r"\[U\d+\]\s+(.+?:\s*.+)", line) if in_script else None
        if match:
            lines.append(match[1])
    if not lines:
        raise ValueError("대본에서 발화 줄을 찾지 못했습니다.")
    return meeting, "\n".join(lines)


def load_api_key(path: Path = MEMBER / ".env") -> str:
    # 환경변수나 다른 위치에서 키를 가져오지 않습니다.
    values = dotenv_values(path, interpolate=False) if path.is_file() else {}
    key = values.get("OPENAI_API_KEY")
    if not key or not key.strip() or key.strip() in {"여기에_키_입력", "your-api-key"}:
        raise ValueError("members/myeongseok/.env의 OPENAI_API_KEY를 입력해 주세요. 키는 대화에 보내지 마세요.")
    return key.strip()


def openai_extractor(key: str) -> Extractor:
    def extract(meeting: Meeting, transcript: str) -> Reply:
        prompt = (MEMBER / "src" / "prompt.txt").read_text(encoding="utf-8")
        # 공식 문서: https://developers.openai.com/api/docs/guides/structured-outputs
        # 모델·추론 설정: https://developers.openai.com/api/docs/models/gpt-6-luna
        # 자동 재시도는 끄고 회의당 최대 1회, 90초로 제한합니다.
        with OpenAI(api_key=key, max_retries=0, timeout=90.0) as client:
            response = client.responses.create(
                model=MODEL,
                instructions=prompt,
                input=json.dumps(
                    {"meeting": meeting.model_dump(mode="json"), "transcript": transcript},
                    ensure_ascii=False,
                ),
                text={"format": {
                    "type": "json_schema", "name": "meeting_extraction",
                    "schema": Extraction.model_json_schema(), "strict": True,
                }},
                reasoning={"effort": "medium"},
                max_output_tokens=8000,
                service_tier="default",
                store=False,
            )
        usage = response.usage
        return Reply(
            text=response.output_text,
            model=response.model,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cached_tokens=usage.input_tokens_details.cached_tokens if usage else 0,
            complete=response.status == "completed",
        )
    return extract


def demo_extractor(meeting: Meeting, transcript: str) -> Reply:
    """설명용 고정 응답이며 LLM 추출이 아닙니다."""
    if meeting.meeting_id != "P1":
        raise ValueError("고정 응답 데모는 P1만 지원합니다.")
    return Reply(
        text=(MEMBER / "examples" / "demo_response.json").read_text(encoding="utf-8"),
        model="demo-fixed-response", provider="local", calls=0,
        input_tokens=0, output_tokens=0,
    )


def cost_usd(reply: Reply) -> float | None:
    if reply.provider == "local":
        return 0.0
    if reply.input_tokens is None or reply.output_tokens is None:
        return None
    # 2026-12-22 기준 Standard 정가, 단위는 100만 토큰당 USD.
    # https://developers.openai.com/api/docs/models/gpt-6-luna
    # https://developers.openai.com/api/docs/pricing
    if not 0 <= reply.cached_tokens <= reply.input_tokens:
        raise ValueError("캐시 토큰 수가 입력 토큰 범위를 벗어났습니다.")
    long_rate = reply.input_tokens > 272_000
    rate_in, rate_cache, rate_out = ("0.20", "0.02", "0.75") if long_rate else ("0.10", "0.01", "0.50")
    cost = (
        Decimal(reply.input_tokens - reply.cached_tokens) * Decimal(rate_in)
        + Decimal(reply.cached_tokens) * Decimal(rate_cache)
        + Decimal(reply.output_tokens) * Decimal(rate_out)
    ) / Decimal(1_000_000)
    return float(cost)


def validate_content(extraction: Extraction, meeting: Meeting, transcript: str) -> None:
    names = {person.name for person in meeting.attendees}
    for item in extraction.action_items:
        if item.owner is not None and item.owner not in names:
            raise ValueError("담당자가 참석자 명단에 없습니다.")
        if item.due is not None and item.due < meeting.date:
            raise ValueError("기한이 회의 날짜보다 앞섭니다.")
    source = transcript.splitlines()
    for item in [*extraction.action_items, *extraction.decisions, *extraction.open_items]:
        if not item.evidence.strip() or any(
            not any(part.strip() in line for line in source)
            for part in item.evidence.splitlines() if part.strip()
        ):
            raise ValueError("근거에 전사본에 없는 문장이 있습니다.")


def commit_version() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short=7", "HEAD"], cwd=ROOT,
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def build_graph(extractor: Extractor, reader: Callable[[str], tuple[Meeting, str]] | None = None) -> Any:
    def load_input(state: State) -> dict[str, Any]:
        print("[1/4] 회의정보와 대본 읽기")
        meeting, transcript = (reader or read_practice)(state["meeting_id"])
        return {"meeting": meeting, "transcript": transcript}

    def extract_items(state: State) -> dict[str, Any]:
        print("[2/4] " + ("고정 응답 데모 (API 호출 없음)" if state["demo"] else f"{MODEL} 추출 준비 (최대 1회)"))
        try:
            return {"reply": extractor(state["meeting"], state["transcript"])}
        except BudgetExceeded:
            return {"errors": ["하루 LLM 예산이 부족해 요청 전에 중단했습니다."],
                    "reply": Reply("", input_tokens=0, output_tokens=0, calls=0, complete=False)}
        except APIError as exc:
            # API 오류 본문에는 입력이나 비밀정보가 있을 수 있어 출력하지 않습니다.
            status = getattr(exc, "status_code", None)
            error = f"OpenAI 요청 실패: {type(exc).__name__}" + (f" (HTTP {status})" if status else "")
            return {"errors": [error], "reply": Reply("", input_tokens=0, output_tokens=0, complete=False)}

    def validate_items(state: State) -> dict[str, Any]:
        print("[3/4] JSON 형식·담당자·날짜·근거 검증")
        if state["errors"]:
            return {}
        reply = state["reply"]
        if not reply.complete or not reply.text:
            return {"errors": ["응답 거절·중단 또는 빈 응답입니다. 재호출하지 않습니다."]}
        try:
            extraction = Extraction.model_validate_json(reply.text)
            validate_content(extraction, state["meeting"], state["transcript"])
            if reply.calls and (reply.input_tokens is None or reply.output_tokens is None):
                return {"errors": ["응답 사용량이 없어 토큰·비용을 확정할 수 없습니다."]}
            return {"extraction": extraction}
        except (ValidationError, ValueError):
            return {"errors": ["추출 결과의 스키마 또는 담당자·날짜·근거 검증 실패. 재호출하지 않습니다."]}

    def save_result(state: State) -> dict[str, Any]:
        print("[4/4] 실행 기록과 결과 저장 → 팀 검사기 실행")
        reply = state["reply"]
        errors = state["errors"]
        extraction = state.get("extraction", Extraction(action_items=[], decisions=[], open_items=[]))
        cost = cost_usd(reply)
        usage = []
        if reply.calls and cost is not None:
            usage = [UsageItem(
                step="extract", kind="llm", provider=reply.provider, model=MODEL,
                type="error" if errors and not reply.complete and not reply.text else ("invalid" if errors else "ok"),
                calls=reply.calls, input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens, cost_usd=cost,
            )]
        notes = "고정 응답 데모. 실제 LLM 결과가 아니며 평가에 사용하지 않습니다." if state["demo"] else "로컬 전사본 연습. 승인·외부 등록은 아직 연결하지 않았습니다."
        if not state.get("practice", True):
            notes = "설정을 고정한 최종 전사본 평가. 사람 수정 전 결과이며 외부 업무는 등록하지 않습니다. " + state.get("run_note", "")
        if errors:
            notes += " 실패로 인해 추출 목록을 비워 저장했습니다. 오류 기록을 확인하세요."
        if state.get("practice", True):
            notes += " 코드 식별: myeongseok-practice-v1 (미커밋 변경 포함)."
        result = ResultFile(
            meeting_id=state["meeting_id"], input_mode="transcript",
            **extraction.model_dump(),
            run=RunInfo(
                member="myeongseok", trial=state["trial"], practice=state.get("practice", True),
                workflow_version=commit_version(), started_at=state["started_at"],
                finished_at=datetime.now(timezone.utc),
                models=[ModelUse(step="extract", provider=reply.provider, model=reply.model if state["demo"] else MODEL,
                                 version=reply.model if not state["demo"] else None,
                                 effort="medium" if not state["demo"] else None)],
                metrics=Metrics(total_seconds=perf_counter() - state["clock"],
                                llm_calls=reply.calls, input_tokens=reply.input_tokens,
                                output_tokens=reply.output_tokens, cost_usd=cost, usage=usage),
                final_status="FAILED" if errors else "PLANNED", errors=errors, notes=notes,
            ),
        )
        state["output"].parent.mkdir(parents=True, exist_ok=True)
        # 기존 실행 기록은 덮어쓰지 않습니다.
        with state["output"].open("x", encoding="utf-8") as handle:
            handle.write(result.model_dump_json(indent=2) + "\n")
            handle.flush()
            passed = check(state["output"])
            # 파일 저장·검사까지 걸린 시간으로 실행 기록을 마무리합니다.
            result.run.finished_at = datetime.now(timezone.utc)
            result.run.metrics.total_seconds = perf_counter() - state["clock"]
            handle.seek(0)
            handle.truncate()
            handle.write(result.model_dump_json(indent=2) + "\n")
        return {"result": result, "passed": passed}

    # 공식 문서: https://docs.langchain.com/oss/python/langgraph/graph-api
    graph = StateGraph(State)
    for name, node in [("load_input", load_input), ("extract", extract_items),
                       ("validate", validate_items), ("save", save_result)]:
        graph.add_node(name, node)
    graph.add_edge(START, "load_input")
    graph.add_edge("load_input", "extract")
    graph.add_edge("extract", "validate")
    graph.add_edge("validate", "save")
    graph.add_edge("save", END)
    return graph.compile()


def run(meeting_id: str, trial: int, output: Path, extractor: Extractor, demo: bool = False) -> State:
    if meeting_id not in {"P1", "P2"} or trial not in {1, 2, 3}:
        raise ValueError("P1·P2와 회차 1~3만 허용합니다.")
    if output.exists():
        raise FileExistsError("결과가 이미 있습니다. 다른 회차를 선택하세요.")
    started_at, clock = datetime.now(timezone.utc), perf_counter()
    return build_graph(extractor).invoke({
        "meeting_id": meeting_id, "trial": trial, "output": output, "demo": demo,
        "errors": [], "started_at": started_at, "clock": clock,
    }, config={"recursion_limit": 8})
