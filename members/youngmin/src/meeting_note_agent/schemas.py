"""schemas.py:LLM 이 내야 하는 출력의 모양. 이 모양에 맞지 않는 출력은 버리고 다시 물음"""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_lines(lines: list[int], info: ValidationInfo) -> list[int]:
    """근거 줄 번호가 1개 이상이고 전사본 안의 번호인지 본다."""
    if not lines:
        raise ValueError("근거 줄 번호가 비어 있음")
    n_lines = (info.context or {}).get("n_lines")
    if n_lines is not None:
        bad = [n for n in lines if not 1 <= n <= n_lines]
        if bad:
            raise ValueError(f"전사본에 없는 줄 번호 {bad} (전사본은 1~{n_lines}줄)")
    return lines


class ExtractedAction(_Strict):
    task: str
    owner: str | None
    due: str | None  # YYYY-MM-DD
    due_phrase: str | None  # 기한을 말한 원문 표현. 예: "2월 5일 금요일까지"
    status: Literal["확정", "확인 필요"]
    evidence_lines: list[int]

    @field_validator("task")
    @classmethod
    def _task_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("task 가 비어 있음")
        return v.strip()

    @field_validator("owner", "due", "due_phrase")
    @classmethod
    def _blank_to_none(cls, v: str | None) -> str | None:
        if v is None or v.strip() in ("", "null", "없음"):
            return None
        return v.strip()

    @field_validator("due")
    @classmethod
    def _due_is_a_date(cls, v: str | None) -> str | None:
        # fromisoformat 은 20270225, 2027-W08-4 도 읽는다. 팀 결과 형식은 YYYY-MM-DD 만 받는다.
        if v is not None and date.fromisoformat(v).isoformat() != v:
            raise ValueError("due 는 YYYY-MM-DD 로 적어야 함")
        return v

    @model_validator(mode="after")
    def _due_needs_its_phrase(self) -> "ExtractedAction":
        if self.due is not None and self.due_phrase is None:
            raise ValueError("due 가 있으면 due_phrase(원문 표현)도 있어야 함")
        return self

    _lines = field_validator("evidence_lines")(_check_lines)


class ExtractedNote(_Strict):
    """결정 또는 미결 한 줄."""

    text: str
    evidence_lines: list[int]

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text 가 비어 있음")
        return v.strip()

    _lines = field_validator("evidence_lines")(_check_lines)


class Extraction(_Strict):
    action_items: list[ExtractedAction]
    decisions: list[ExtractedNote]
    open_items: list[ExtractedNote]


def extraction_json_schema() -> dict:
    """OpenAI 에 보낼 JSON 스키마."""
    return Extraction.model_json_schema()
