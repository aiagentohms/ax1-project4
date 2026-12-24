from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from hyeongu import ROOT


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / "members" / "hyeongu" / ".env",
        env_file_encoding="utf-8",
        extra="ignore",  # 여기 없는 변수가 .env에 있어도 무시
    )

    openai_api_key: SecretStr  # 기본값이 없으면 필수. 없으면 시작할 때 오류
    openai_model: str = "gpt-6-luna"
    openai_timeout: float = 180  # 1시간 회의(L2)는 응답이 60초를 넘을 수 있다
    max_attempts: int = 3
    recursion_limit: int = 20
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    database_url: SecretStr | None = None
    external_timeout: float = 10  # Notion, Calendar 요청 하나의 제한 시간(초)
    external_max_attempts: int = 3
    notion_token: SecretStr | None = None
    notion_db_id: str | None = None  # 할 일 표
    notion_meeting_db_id: str | None = None  # 회의 표
    google_service_account_file: str | None = None
    google_calendar_id: str | None = None
    google_drive_token_file: str | None = None  # 없으면 Drive에 저장하지 않는다
    slack_bot_token: SecretStr | None = None
    slack_signing_secret: SecretStr | None = None
    slack_channel_id: str | None = None
    speech_url: str | None = None  # 전사 서버 주소. 없으면 녹음은 받지 않는다
    speech_token: SecretStr | None = None
    speech_timeout: float = 1800  # 녹음 하나를 기다리는 시간(초). 앞에 밀린 작업이 있을 수 있다
    voice_memory: bool = False  # 참여자의 목소리를 기억한다. 모두 동의했을 때만 켠다
    slack_user_id: str | None = None  # 명령으로 시작할 때의 승인자. 입력창에서는 고른다


settings = Settings()  # pyright: ignore[reportCallIssue]  # 값은 .env에서 채워진다
