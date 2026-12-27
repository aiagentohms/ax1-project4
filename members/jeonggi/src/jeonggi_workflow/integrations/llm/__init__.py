"""선택한 실행기 이름을 로컬 LLM 어댑터에 연결한다."""
from collections.abc import Callable, Mapping
from types import MappingProxyType

from ...workflow.extract_contract import ExtractionBackend, ExtractionError, ModelProfile
from .basalt import BasaltBackend
from .ollama import OllamaBackend

BackendFactory = Callable[[ModelProfile], ExtractionBackend]
_ADAPTERS: Mapping[str, BackendFactory] = MappingProxyType({"ollama": OllamaBackend, "basalt": BasaltBackend})


def create_backend(profile: ModelProfile, adapters: Mapping[str, BackendFactory] = _ADAPTERS) -> ExtractionBackend:
    factory = adapters.get(profile.runtime)
    if factory is None:
        raise ExtractionError("extract_runtime_unsupported")
    return factory(profile)
