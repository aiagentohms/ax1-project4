"""운영 추출은 원문 구간 번호를 선택하고 인용문은 코드가 원문에서 복사한다."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from shared.schemas.result import ActionItem, Note

SourceID = Annotated[str, StringConstraints(strict=True, pattern=r"^S[0-9]{5}$")]


class EvidenceReferenceError(ValueError):
    """존재하지 않거나 잘못된 원문 구간 참조."""


class EvidenceMismatchError(ValueError):
    """직접 인용 방식의 근거가 원문에 없음."""


class ReferenceAction(ActionItem):
    evidence: list[SourceID] = Field(
        min_length=1,
        max_length=4,
        description="근거 원문 구간의 id 목록. 문장을 작성하지 말고 제공된 id만 선택",
    )


class ReferenceNote(Note):
    evidence: list[SourceID] = Field(
        min_length=1,
        max_length=4,
        description="근거 원문 구간의 id 목록. 문장을 작성하지 말고 제공된 id만 선택",
    )


class ReferenceExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_items: list[ReferenceAction]
    decisions: list[ReferenceNote]
    open_items: list[ReferenceNote]


def source_catalog(transcript: str) -> list[dict[str, str]]:
    """한 구간은 원문 한 줄의 연속 부분이다. 띄어쓰기·문구를 보정하지 않는다."""
    sources = []
    for line in transcript.splitlines():
        offset = 0
        while offset < len(line):
            end = min(offset + 400, len(line))
            if end < len(line):
                window = line[offset:end]
                boundaries = list(re.finditer(r"[.!?。！？]\s+", window))
                split = boundaries[-1].end() if boundaries else window.rfind(" ")
                if split >= 40:
                    end = offset + split
            text = line[offset:end].strip()
            offset = end
            if not text:
                continue
            if len(sources) >= 10000:
                raise ValueError("근거 원문 구간 수 제한을 초과했습니다.")
            sources.append({"id": f"S{len(sources) + 1:05d}", "text": text})
    if not sources:
        raise ValueError("근거로 사용할 전사본 원문이 없습니다.")
    return sources


def resolve_evidence(raw: str, transcript: str) -> dict[str, Any]:
    try:
        result = ReferenceExtraction.model_validate_json(raw).model_dump(mode="json")
    except ValidationError:
        raise EvidenceReferenceError("추출 응답의 근거 구간 형식이 올바르지 않습니다.") from None
    sources = {item["id"]: item["text"] for item in source_catalog(transcript)}
    for group in (result["action_items"], result["decisions"], result["open_items"]):
        for item in group:
            references = item["evidence"]
            if len(references) != len(set(references)) or any(
                ref not in sources for ref in references
            ):
                raise EvidenceReferenceError("근거 원문 구간 번호를 확인할 수 없습니다.")
            # 선택한 근거는 원문 순서로 표시하고 최종 원문 일치 검사도 별도로 유지한다.
            item["evidence"] = "\n".join(sources[ref] for ref in sorted(references))
    return result
