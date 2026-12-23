"""로컬 서버 설정과 실행 자료 경로."""

from dataclasses import dataclass
from pathlib import Path
from typing import Final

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
