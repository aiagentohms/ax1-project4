"""확인된 초안 작업 동안만 선택한 로컬 Basalt 프로세스를 관리한다."""
from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit

from ...workflow.extract_contract import ExtractionError, ModelProfile
from .basalt import BasaltBackend

_START_SECONDS = 90
_ENV_KEYS = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
    "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMDATA", "COMSPEC",
    "LD_LIBRARY_PATH", "CUDA_PATH", "CUDA_HOME",
}


class BasaltLauncher:
    def __init__(self, profile: ModelProfile, executable: Path, pack: Path, work_dir: Path) -> None:
        if profile.runtime != "basalt":
            raise ExtractionError("basalt_managed_profile_required")
        self._probe = BasaltBackend(profile.model_copy(update={"timeout_seconds": 2.0}))
        url = urlsplit(profile.base_url)
        if url.hostname != "127.0.0.1" or url.port is None:
            raise ExtractionError("basalt_managed_ipv4_required")
        try:
            executable, pack = executable.expanduser().resolve(strict=True), pack.expanduser().resolve(strict=True)
            valid = executable.is_file() and pack.suffix.lower() == ".basalt" and pack.is_file() and pack.stat().st_size > 0
        except (OSError, RuntimeError) as error:
            raise ExtractionError("basalt_local_files_required") from error
        if not valid:
            raise ExtractionError("basalt_local_files_required")
        self.port = url.port
        self._work_dir = work_dir
        # https://github.com/jesdga95/basalt/blob/v0.11.0/docs/api.md
        # 이전 31B 검증과 같은 단일 GPU·FP8 컨텍스트를 사용한다. 다른 주소·모델로 넘어가지 않는다.
        self._command = [str(executable), "serve", str(pack), "--alias", profile.model_id, "--host", "127.0.0.1",
                         "--port", str(self.port), "--gpu", "0", "--max-context", str(profile.context_tokens),
                         "--kv", "fp8", "--max-running", "1", "--totals-file", "none", "--no-grammar",
                         "--answer-room", "0", "--thinking-loop-tokens", "0", "--thinking-max-codeblocks", "0"]

    def _wait_loaded(self, process: subprocess.Popen[bytes]) -> None:
        deadline = monotonic() + _START_SECONDS
        while monotonic() < deadline:
            if process.poll() is not None:
                raise ExtractionError("basalt_start_exited")
            try:
                self._probe.resolve()
            except ExtractionError as error:
                if error.code not in {"basalt_unreachable", "basalt_starting", "basalt_model_unavailable"}:
                    raise
                sleep(0.25)
            else:
                if process.poll() is not None:
                    raise ExtractionError("basalt_start_exited")
                return
        raise ExtractionError("basalt_start_timeout")

    @staticmethod
    def _stop(process: subprocess.Popen[bytes]) -> None:
        # Basalt v0.11은 자체 엔진 하위 프로세스를 부모 수명에 묶는다.
        # https://github.com/jesdga95/basalt/blob/v0.11.0/serve/engine/lifeline.py
        if process.poll() is not None:
            return
        try:
            process.terminate()
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ExtractionError("basalt_stop_failed") from error

    @contextmanager
    def running(self) -> Iterator[None]:
        # 기존 리스너를 재사용하거나 종료하지 않는다. 이 어댑터를 호출한 워커만 모델을 사용한다.
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                raise ExtractionError("basalt_port_in_use")
        env = {key: value for key, value in os.environ.items() if key.upper() in _ENV_KEYS}
        try:
            self._work_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="basalt-", dir=self._work_dir) as work:
                process = subprocess.Popen(self._command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    self._wait_loaded(process)
                    yield
                finally:
                    self._stop(process)
        except OSError as error:
            raise ExtractionError("basalt_process_io_failed") from error
