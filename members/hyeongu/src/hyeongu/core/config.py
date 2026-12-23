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
    openai_timeout: float = 60
    max_attempts: int = 3
    recursion_limit: int = 20
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"


settings = Settings()  # pyright: ignore[reportCallIssue]  # 값은 .env에서 채워진다
