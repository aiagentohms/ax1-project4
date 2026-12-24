"""결과 파일 형식 v0.2 (+ metrics.usage, metrics 재는 법)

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

EVAL_SET_VERSION = "1.1"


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


PRICE_DATE = "2026-12-22"  # 비용 계산에 쓰는 공식 가격표 기준일 (CONVENTION C4 "metrics 재는 법")


class UsageItem(_Base):
    """호출 내역 한 줄 = (단계, 종류, 제공사, 모델, type) 묶음 하나.

    type은 요청마다 위에서부터 먼저 맞는 하나로 정한다.
      error   응답을 받지 못함 (timeout, 5xx, 429, 연결 실패). 첫 시도·재시도 상관없음
      invalid 응답은 받았지만 출력이 스키마 검증에 실패함 (버린 호출)
      ok      첫 시도에서 응답을 받고 검증도 통과함
      retry   재시도로 보낸 요청이 응답을 받고 검증도 통과함
    검증 단계가 없는 호출(STT 등)은 error / ok / retry만 쓴다.
    """

    step: str = Field(description="단계. models[].step과 같은 이름: extract, speaker_mapping, stt, diarization 등")
    kind: Literal["llm", "stt"] = Field(description="llm이면 llm_calls 합계에 들어간다")
    provider: str = Field(description="제공사: openai, anthropic, google, assemblyai, local 등")
    model: str = Field(description="모델명")
    type: Literal["ok", "retry", "invalid", "error"]
    calls: int = Field(ge=1, description="이 줄에 해당하는 요청 수")
    input_tokens: Optional[int] = Field(default=None, ge=0, description="API usage의 입력 토큰 합. error는 0, STT는 null")
    output_tokens: Optional[int] = Field(default=None, ge=0, description="API usage의 출력 토큰 합(reasoning 포함). error는 0, STT는 null")
    cost_usd: float = Field(ge=0, description=f"{PRICE_DATE} 공식 가격표 정가로 계산. 로컬 모델은 0")


class Metrics(_Base):
    total_seconds: Optional[float] = Field(
        default=None, ge=0,
        description="처리 시간. 실행 시작~끝에서 사람 승인 대기만 뺀다. 모델 로딩·전사·외부 등록 포함",
    )
    stt_seconds: Optional[float] = Field(
        default=None, ge=0,
        description="녹음부터일 때: 변환 + 화자 분리 + 이름 붙이기(LLM 포함). total_seconds에 포함됨",
    )
    llm_calls: Optional[int] = Field(default=None, ge=0, description="실제로 보낸 LLM 요청 수 전부. usage가 있으면 kind=llm 줄의 calls 합")
    input_tokens: Optional[int] = Field(default=None, ge=0, description="API usage 입력 토큰 합. usage가 있으면 그 합")
    output_tokens: Optional[int] = Field(default=None, ge=0, description="API usage 출력 토큰 합(reasoning 포함). usage가 있으면 그 합")
    cost_usd: Optional[float] = Field(default=None, ge=0, description=f"{PRICE_DATE} 공식 정가 기준 합계(LLM + STT). 로컬은 0")
    usage: list[UsageItem] = Field(default=[], description="단계·제공사·모델·type별 호출 내역. 비우면 합계 칸만 쓴다")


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
