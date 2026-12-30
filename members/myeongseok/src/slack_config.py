"""Slack 연결 설정은 지정한 .env에서만 읽습니다."""

from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, SecretStr

from .workflow import MEMBER


class SlackSettings(BaseModel):
    bot_token: SecretStr
    signing_secret: SecretStr
    team: str
    channel: str
    admin: str
    project: str = "dispatch"

    @classmethod
    def load(cls, path: Path = MEMBER / ".env") -> "SlackSettings":
        values = dotenv_values(path, interpolate=False)
        names = {
            "bot_token": "SLACK_BOT_TOKEN",
            "signing_secret": "SLACK_SIGNING_SECRET",
            "team": "SLACK_TEAM_ID",
            "channel": "SLACK_INTAKE_CHANNEL_ID",
            "admin": "SLACK_ADMIN_USER_ID",
        }
        missing = [name for name in names.values() if not values.get(name)]
        if missing:
            raise ValueError("Slack 설정 누락: " + ", ".join(missing))
        return cls(
            **{field: values[name] for field, name in names.items()},
            project=values.get("SLACK_PROJECT_ID") or "dispatch",
        )
