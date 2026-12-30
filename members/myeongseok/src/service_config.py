"""외부 등록 설정과 승인 대상의 검증."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values
from pydantic import BaseModel, SecretStr

from .workflow import MEMBER


def notion_id(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError):
        raise ValueError("Notion ID는 페이지·데이터 소스의 UUID여야 합니다.") from None


class ServiceFailure(Exception):
    def __init__(self, retryable: bool = False, uncertain: bool = False, manual: bool = False):
        super().__init__(
            "외부 서비스 요청을 완료하지 못했습니다. 원문과 인증정보는 출력하지 않습니다."
        )
        self.retryable, self.uncertain, self.manual = retryable, uncertain, manual


class ServiceSettings(BaseModel):
    notion_token: SecretStr
    notion_source: str
    google_client_id: SecretStr
    google_client_secret: SecretStr
    calendar_token: SecretStr
    calendar_id: str

    @classmethod
    def load(cls, path: Path = MEMBER / ".env") -> "ServiceSettings":
        values = dotenv_values(path, interpolate=False)
        fields = {
            "notion_token": "NOTION_TOKEN",
            "notion_source": "NOTION_DATA_SOURCE_ID",
            "google_client_id": "GOOGLE_CLIENT_ID",
            "google_client_secret": "GOOGLE_CLIENT_SECRET",
            "calendar_token": "GOOGLE_CALENDAR_REFRESH_TOKEN",
            "calendar_id": "GOOGLE_CALENDAR_ID",
        }
        missing = [name for name in fields.values() if not values.get(name)]
        if missing:
            raise ValueError("등록 설정 누락: " + ", ".join(missing))
        settings = cls(**{field: values[name] for field, name in fields.items()})
        settings.notion_source = notion_id(settings.notion_source)
        if settings.calendar_id == "primary" or len(settings.calendar_id) > 300:
            raise ValueError("개인 기본 캘린더가 아닌 전용 캘린더 ID가 필요합니다.")
        return settings

    def target(self) -> dict[str, str]:
        return {"notion_source": self.notion_source, "calendar_id": self.calendar_id}
