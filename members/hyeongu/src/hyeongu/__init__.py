"""D조 회의 할 일 추출 워크플로우 (정현구 구현)."""
import sys
from pathlib import Path

# 팀 저장소 루트. 팀 공통 스키마(shared/)를 import하려면 경로에 있어야 한다.
ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> None:
    from hyeongu.cli import main as cli_main

    cli_main()
