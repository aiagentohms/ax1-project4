"""추출 워크플로와 로컬 모델 어댑터가 공유하는 계약."""
from pathlib import Path
import tomllib
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, model_validator


class ExtractionError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ModelProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    alias: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    runtime: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    model_id: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./:\-]{0,199}$")
    base_url: str = Field(min_length=1, max_length=256)
    timeout_seconds: float = Field(default=120, gt=0, le=900, allow_inf_nan=False, strict=True)
    context_tokens: int = Field(default=16384, ge=512, le=131072, strict=True)
    output_tokens: int = Field(default=2048, ge=128, le=16384, strict=True)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0, allow_inf_nan=False, strict=True)
    think: StrictBool | StrictStr | None = None

    @model_validator(mode="after")
    def check_budget(self) -> "ModelProfile":
        if self.output_tokens >= self.context_tokens:
            raise ValueError("출력 한도는 전체 문맥 한도보다 작아야 합니다.")
        return self


def load_profile(path: Path, alias: str) -> ModelProfile:
    try:
        with path.open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ExtractionError("extract_invalid_profile_file")
        profiles = tomllib.loads(raw.decode("utf-8-sig")).get("profiles")
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ExtractionError("extract_invalid_profile_file") from error
    if not isinstance(profiles, dict) or alias not in profiles:
        raise ExtractionError("extract_profile_missing")
    config = profiles[alias]
    if not isinstance(config, dict) or "alias" in config or not config.get("model_id"):
        raise ExtractionError("extract_profile_model_required")
    try:
        return ModelProfile.model_validate({**config, "alias": alias})
    except ValidationError as error:
        raise ExtractionError("extract_invalid_profile") from error


class Message(TypedDict):
    role: Literal["system", "user"]
    content: str


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    provider: str
    model: str
    version: str | None = None
    parameter_size: str | None = None
    quantization: str | None = None


@dataclass(frozen=True, slots=True)
class Completion:
    content: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    load_ms: int | None = None
    # 제공사가 확인한 값만 넣는다. 요청값이나 지원 목록은 실제 적용 근거가 아니다.
    effective_effort: str | None = None


class ExtractionBackend(Protocol):
    def resolve(self) -> ModelIdentity: ...

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion: ...
