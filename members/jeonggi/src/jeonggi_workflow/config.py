"""로컬 서버 설정과 실행 자료 경로."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from dotenv import dotenv_values

LOOPBACK: Final = "127.0.0.1"
DRIVE_NOTIFICATION_PATH: Final = "/drive/notifications"
DRIVE_FILE_SCOPE: Final = "https://www.googleapis.com/auth/drive.file"


def intake_env_path(path: Path) -> Path:
    message = "접수 설정은 기존 테스트용 .env의 절대 경로를 지정하세요."
    if not path.is_absolute() or path.name != ".env":
        raise ValueError(message)
    try:
        resolved = path.resolve(strict=True)
        if resolved.name == ".env" and resolved.is_file():
            return resolved
    except (OSError, RuntimeError):
        pass
    raise ValueError(message)


def external_drive_env(path: Path) -> Path:
    path = path.expanduser()
    if not path.is_absolute() or path.name != ".env":
        raise ValueError("Drive 인증 파일은 저장소 밖 .env의 절대 경로여야 합니다.")
    path = path.resolve()
    if path.name != ".env" or any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("Drive 인증 .env는 Git 작업 트리 밖에 두세요.")
    return path


def read_notion_env(path: Path) -> dict[str, str | None]:
    if not path.is_absolute() or path.name != ".env":
        raise ValueError("notion_config_location")
    path = path.resolve()
    if path.name != ".env" or any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("notion_config_location")
    if not path.is_file():
        raise ValueError("notion_config_missing")
    try:
        if path.stat().st_size > 16_384:
            raise ValueError("notion_config_invalid")
        return dict(dotenv_values(path, interpolate=False, encoding="utf-8-sig"))
    except (OSError, UnicodeError):
        raise ValueError("notion_config_invalid") from None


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


@dataclass(frozen=True, slots=True)
class DriveSettings:
    folder_id: str
    auth_env: Path

    @classmethod
    def from_dotenv(cls, path: Path) -> "DriveSettings":
        if not path.is_file():
            raise ValueError("Drive 접수 모드에는 개인 프로젝트 폴더의 .env가 필요합니다.")
        try:
            values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise ValueError("Drive 설정 파일을 UTF-8로 읽을 수 없습니다.") from None
        folder_id = values.get("DRIVE_SANDBOX_FOLDER_ID") or ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", folder_id) or folder_id == "root":
            raise ValueError("DRIVE_SANDBOX_FOLDER_ID에 테스트 폴더 ID를 지정하세요.")
        auth_env = external_drive_env(Path(values.get("DRIVE_OAUTH_ENV") or ""))
        if auth_env == path.resolve():
            raise ValueError("DRIVE_OAUTH_ENV에 별도 로컬 .env의 절대 경로를 지정하세요.")
        return cls(folder_id, auth_env)
