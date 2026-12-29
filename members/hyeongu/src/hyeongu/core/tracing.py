from langfuse import Langfuse, get_client
from langfuse.langchain import CallbackHandler

from hyeongu.core.config import settings


def tracing_callbacks() -> list:
    base_url = settings.langfuse_base_url
    secret_key = settings.langfuse_secret_key
    public_key = settings.langfuse_public_key

    if not base_url or not secret_key or not public_key:
        return []

    Langfuse(
        base_url=base_url,
        public_key=public_key,
        secret_key=secret_key.get_secret_value(),
    )

    import langfuse.openai  # noqa: F401  # import하면 LLM 호출이 기록된다

    return [CallbackHandler()]


def flush_tracing() -> None:
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return

    get_client().flush()
