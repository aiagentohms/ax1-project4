"""로컬 서버 설정과 실행 자료 경로."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from dotenv import dotenv_values

LOOPBACK: Final = "127.0.0.1"


@dataclass(frozen=True, slots=True)
class Settings:
    project_dir: Path
    port: int = 8000

    @property
    def runtime_dir(self) -> Path:
        return self.project_dir / ".runtime"

    @property
    def sqlite_path(self) -> Path:
        return self.runtime_dir / "state.sqlite3"

    @property
    def logs_dir(self) -> Path:
        return self.runtime_dir / "logs"


@dataclass(frozen=True, slots=True)
class SlackSettings:
    bot_token: str = field(repr=False)
    signing_secret: str = field(repr=False)
    team_id: str
    app_id: str
    approver_user_id: str

    @classmethod
    def from_dotenv(cls, path: Path) -> "SlackSettings":
        if not path.is_file():
            raise ValueError("Slack 접수 모드에는 개인 프로젝트 폴더의 .env가 필요합니다.")
        try:
            values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise ValueError("Slack 설정 파일을 UTF-8로 읽을 수 없습니다.") from None

        def required(name: str) -> str:
            value = values.get(name)
            if not value or not value.strip():
                raise ValueError(f".env의 {name}을(를) 설정하세요.")
            return value

        return cls(
            bot_token=required("SLACK_BOT_TOKEN"),
            signing_secret=required("SLACK_SIGNING_SECRET"),
            team_id=required("SLACK_TEAM_ID"),
            app_id=required("SLACK_APP_ID"),
            approver_user_id=required("SLACK_APPROVER_USER_ID"),
        )
