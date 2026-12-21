"""팀 공통 스키마 v0.1 (초안)

세 가지 파일의 형식을 정의합니다.
  1. Transcript   입력 전사본      shared/data/<회의ID>/transcript.json   ← 워크플로우가 받는 것
  2. GroundTruth  정답지          shared/data/<회의ID>/ground_truth.json ← 채점할 때만 사용 (워크플로우에 넣지 않음)
  3. RunResult    실행 결과 파일    results/<이름>_<회의ID>_<시각>.json    ← 각자 워크플로우가 남기는 것

워크플로우 내부 구조·도구·모델은 자유입니다. 이 파일의 형식만 맞추면 됩니다.
이 파일은 PR로만 수정합니다. (필요: pip install "pydantic>=2")
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = "0.1"
SPEAKER_PATTERN = r"^SPEAKER_\d+$"
SEGMENT_ID_PATTERN = r"^U\d{2,4}$"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 오타 난 필드를 바로 잡아내기 위해 정의되지 않은 필드는 거부


# ───────────────────────── 공통 값 ─────────────────────────
class RunStatus(str, Enum):
    """실행 최종 상태 (발제문 권장 상태명)."""

    RECEIVED = "RECEIVED"
    VALIDATED = "VALIDATED"
    PLANNED = "PLANNED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    COMPENSATING = "COMPENSATING"
    COMPENSATED = "COMPENSATED"
    MANUAL_REQUIRED = "MANUAL_REQUIRED"


class Outcome(str, Enum):
    """안건별 결과 유형."""

    DECIDED = "DECIDED"        # 결론이 남 → 할 일 배정
    UNDECIDED = "UNDECIDED"    # 결론이 안 남 → 다음 회의 논의 과제
    DROPPED = "DROPPED"        # 보류·중단하기로 함
    OFF_TOPIC = "OFF_TOPIC"    # 안건에서 벗어나 흐지부지


Evidence = list[str]  # 근거 발언 ID 목록. 예: ["U10"]


# ───────────────────────── 1. 입력 전사본 ─────────────────────────
class Participant(_Base):
    name: str
    role: Optional[str] = None


class Segment(_Base):
    id: str = Field(pattern=SEGMENT_ID_PATTERN, description="발언 ID. 예: U01")
    speaker: str = Field(pattern=SPEAKER_PATTERN, description="이름이 아닌 번호. 예: SPEAKER_1")
    start: Optional[float] = Field(default=None, ge=0, description="초 단위. 대본에서 만든 데이터는 null")
    end: Optional[float] = Field(default=None, ge=0)
    text: str = Field(min_length=1)


class Transcript(_Base):
    schema_version: str = SCHEMA_VERSION
    meeting_id: str = Field(pattern=r"^M\d{2}$")
    meeting_date: date = Field(description="상대 날짜('금요일까지')의 계산 기준")
    timezone: str = "Asia/Seoul"
    title: str
    participants: list[Participant] = Field(min_length=1)
    segments: list[Segment] = Field(min_length=1)

    @field_validator("segments")
    @classmethod
    def _unique_ids(cls, v: list[Segment]) -> list[Segment]:
        ids = [s.id for s in v]
        if len(ids) != len(set(ids)):
            raise ValueError("segment id가 중복됨")
        return v


# ───────────────────────── 공통: 안건·할 일 ─────────────────────────
class AgendaItem(_Base):
    topic: str
    outcome: Outcome
    decision: Optional[str] = Field(default=None, description="DECIDED일 때 결정 내용 한 줄")
    evidence: Evidence = Field(min_length=1)


class ActionItem(_Base):
    title: str = Field(min_length=1, max_length=200)
    assignee: Optional[str] = Field(description="참석자 이름. 모르면 null")
    due_date: Optional[date] = Field(description="YYYY-MM-DD. 상대 날짜는 meeting_date 기준으로 변환. 없으면 null")
    evidence: Evidence = Field(min_length=1)


class NextAgenda(_Base):
    topic: str
    evidence: Evidence = Field(min_length=1)


# ───────────────────────── 2. 정답지 ─────────────────────────
class GroundTruthAgenda(AgendaItem):
    id: str = Field(pattern=r"^A\d+$")


class GroundTruthAction(ActionItem):
    id: str = Field(pattern=r"^T\d+$")
    agenda_id: Optional[str] = None


class Distractor(_Base):
    """할 일처럼 보이지만 할 일이 아닌 것 (이미 끝난 일 등). AI가 뽑으면 오답."""

    text: str
    evidence: Evidence = Field(min_length=1)
    reason: str


class GroundTruth(_Base):
    schema_version: str = SCHEMA_VERSION
    meeting_id: str = Field(pattern=r"^M\d{2}$")
    case_type: Literal["DECIDED_CLEAR", "UNDECIDED", "OFF_TOPIC", "PRIVACY", "MIXED"]
    speaker_map: dict[str, str] = Field(description="SPEAKER_n → 이름")
    agenda_items: list[GroundTruthAgenda]
    action_items: list[GroundTruthAction]
    next_agenda: list[NextAgenda] = []
    distractors: list[Distractor] = []
    notes: str = ""


# ───────────────────────── 3. 실행 결과 ─────────────────────────
class ModelUse(_Base):
    step: str = Field(description="어느 단계에서 썼는지. 예: extract, speaker_mapping, stt")
    provider: str = Field(description="예: anthropic, openai, google, local")
    model: str
    params: Optional[str] = Field(default=None, description="파라미터 수. 예: 8B. 모르면 null")
    effort: Optional[str] = Field(default=None, description="reasoning effort 등. 없으면 null")
    temperature: Optional[float] = None


class Prediction(_Base):
    """AI가 낸 답 (사람이 고치기 전). AI 품질 채점에 사용."""

    speaker_map: dict[str, str] = Field(description="SPEAKER_n → 이름. 모르면 '미상'")
    agenda_items: list[AgendaItem]
    action_items: list[ActionItem]
    next_agenda: list[NextAgenda] = []


class Approval(_Base):
    decision: Optional[Literal["approve", "reject"]] = Field(description="승인 전 종료면 null")
    approver: Optional[str] = None
    decided_at: Optional[datetime] = None
    edited: bool = Field(default=False, description="사람이 AI 결과를 고친 뒤 승인했는지")
    final_speaker_map: Optional[dict[str, str]] = None
    final_action_items: Optional[list[ActionItem]] = Field(default=None, description="사람이 고친 뒤 실제로 등록한 목록")


class Effect(_Base):
    tool: Literal["slack", "notion", "calendar", "other"]
    action: Literal["create", "update", "delete", "archive", "notify"]
    external_id: Optional[str] = None
    status: Literal["ok", "failed", "compensated", "compensation_failed", "unknown"]


class Metrics(_Base):
    auto_seconds: Optional[float] = Field(default=None, ge=0, description="승인 대기를 뺀 자동 처리 시간")
    total_seconds: Optional[float] = Field(default=None, ge=0, description="승인 대기를 포함한 전체 시간")
    llm_calls: Optional[int] = Field(default=None, ge=0)
    input_tokens: Optional[int] = Field(default=None, ge=0)
    output_tokens: Optional[int] = Field(default=None, ge=0)
    cost_usd: Optional[float] = Field(default=None, ge=0)


class RunError(_Base):
    step: str
    type: str
    message: str


class RunResult(_Base):
    schema_version: str = SCHEMA_VERSION
    run_id: str
    meeting_id: str = Field(pattern=r"^M\d{2}$")
    member: str = Field(description="members/ 아래 본인 폴더 이름")
    workflow_version: Optional[str] = Field(default=None, description="git commit 해시 앞 7자리")
    started_at: datetime
    finished_at: datetime
    models: list[ModelUse] = Field(min_length=1)
    prediction: Optional[Prediction] = Field(description="입력 검증 실패 등으로 AI 단계 전에 끝났으면 null")
    approval: Optional[Approval] = None
    effects: list[Effect] = []
    final_status: RunStatus
    metrics: Metrics = Metrics()
    errors: list[RunError] = []
    scenario: Optional[Literal["T1", "T2", "T3", "T4", "T5a", "T5b", "T6", "T7", "T8"]] = None
    fault_injection: Optional[str] = Field(default=None, description="일부러 일으킨 실패가 있으면 그 내용")
