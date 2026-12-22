"""결과 파일 형식 v0.2

결과 파일 = 평가셋 출력 형식(shared/eval-set/README.md 2장) + 실행 기록(run)

  {
    "meeting_id": "M1",               ┐
    "input_mode": "transcript",       │ 평가셋 README 2장 그대로 (채점 대상)
    "action_items": [...],            │
    "decisions": [...],               │
    "open_items": [...],              ┘
    "run": {...}                      ← 팀 공통 실행 기록 (비교·발표용, 채점에는 안 씀)
  }

평가셋 규칙이 이 파일보다 우선합니다. 평가셋 버전이 오르면 이 파일도 맞춰 고칩니다.
(필요: pip install "pydantic>=2")
"""
from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

EVAL_SET_VERSION = "1.0"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 오타 난 필드를 바로 잡아내기 위해 정의되지 않은 필드는 거부


# ───────────── 평가셋 출력 형식 (README 2장) ─────────────
class ActionItem(_Base):
    task: str = Field(min_length=1)
    owner: Optional[str] = Field(description="참석자 이름. 모르면 null (추측 금지)")
    due: Optional[date] = Field(description="YYYY-MM-DD. 하루로 정해지지 않으면 null")
    status: Literal["확정", "확인 필요"]
    evidence: str = Field(min_length=1, description="근거가 된 발화 원문")


class Note(_Base):
    text: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


# ───────────── 팀 공통 실행 기록 ─────────────
class RunStatus(str, Enum):
    """워크플로우 최종 상태 (발제문 권장 상태명)."""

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


class ModelUse(_Base):
    step: str = Field(description="어느 단계: stt, diarization, extract, speaker_mapping 등")
    provider: str = Field(description="anthropic, openai, google, assemblyai, local 등")
    model: str
    version: Optional[str] = Field(default=None, description="모델 버전·스냅샷. 모르면 null")
    params: Optional[str] = Field(default=None, description="파라미터 수(로컬 모델). 예: 8B")
    effort: Optional[str] = Field(default=None, description="reasoning effort 등")


class Metrics(_Base):
    total_seconds: Optional[float] = Field(default=None, ge=0, description="처리 시간 (사람 승인 대기 제외)")
    stt_seconds: Optional[float] = Field(default=None, ge=0, description="전사·화자 분리에 걸린 시간 (녹음부터일 때)")
    llm_calls: Optional[int] = Field(default=None, ge=0)
    input_tokens: Optional[int] = Field(default=None, ge=0)
    output_tokens: Optional[int] = Field(default=None, ge=0)
    cost_usd: Optional[float] = Field(default=None, ge=0)


class Effect(_Base):
    tool: Literal["slack", "notion", "calendar", "other"]
    action: Literal["create", "update", "delete", "archive", "notify"]
    external_id: Optional[str] = None
    status: Literal["ok", "failed", "compensated", "compensation_failed", "unknown"]


class Approval(_Base):
    decision: Optional[Literal["approve", "reject"]] = None
    approver: Optional[str] = None
    decided_at: Optional[datetime] = None
    edited: bool = Field(default=False, description="사람이 고친 뒤 승인했는지 (채점은 고치기 전 결과로)")


class RunInfo(_Base):
    member: str = Field(description="members/ 아래 본인 폴더 이름")
    trial: int = Field(ge=1, le=3, description="최종용은 방식마다 3번 (1~3)")
    practice: bool = Field(default=False, description="연습용(P1~P3) 실행이면 true")
    eval_set_version: str = EVAL_SET_VERSION
    workflow_version: Optional[str] = Field(default=None, description="git commit 해시 앞 7자리")
    started_at: datetime
    finished_at: datetime
    models: list[ModelUse] = Field(min_length=1)
    metrics: Metrics = Metrics()
    audio_split: Optional[str] = Field(default=None, description="녹음을 나눠 넣었으면 어떻게 나눴는지 (README 1장)")
    # 아래는 워크플로우 전체(승인·외부 등록)까지 돌렸을 때만 채움. 채점과는 무관
    final_status: Optional[RunStatus] = None
    approval: Optional[Approval] = None
    effects: list[Effect] = []
    errors: list[str] = []
    notes: str = ""


class ResultFile(_Base):
    meeting_id: str
    input_mode: Literal["audio", "transcript"]
    action_items: list[ActionItem]
    decisions: list[Note]
    open_items: list[Note]
    run: RunInfo
