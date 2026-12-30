"""비공개 로컬 작업 폴더를 쓰는 단일 회의 처리 화면을 연다."""
from argparse import ArgumentParser
from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import webbrowser

from .config import LOOPBACK
from .integrations.llm import create_backend
from .integrations.llm.basalt_process import BasaltLauncher
from .integrations.local_speech.arguments import add_engine_arguments, engine_config
from .integrations.local_speech.backend import LocalSpeechBackend
from .speaker_review_http import create_review_server
from .workflow.extract_contract import ExtractionError, load_profile
from .workflow.local_meeting import LocalMeeting
from .workflow.speech import SpeechError


def private_workspace(path: Path) -> Path:
    path = path.expanduser()
    if not path.is_absolute():
        raise ValueError("--workspace는 별도 로컬 작업 폴더의 절대 경로여야 합니다.")
    root = path.resolve()
    if root == Path(root.anchor) or root.drive.startswith("\\\\"):
        raise ValueError("드라이브 전체나 네트워크 공유를 작업 폴더로 사용할 수 없습니다.")
    if any((parent / ".git").exists() or (parent / ".git").is_symlink() for parent in (root, *root.parents)):
        raise ValueError("작업 폴더는 저장소 밖에 지정해야 합니다.")
    root.mkdir(parents=True, exist_ok=True)
    return root


@contextmanager
def _exclusive_workspace(root: Path) -> Iterator[None]:
    # 같은 작업 폴더에서 두 번째 워커를 실행하지 않는다. 비정상 종료 상태를 자동 재처리하지 않는다.
    lock = root / ".local-meeting-running"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise ValueError("이 폴더는 실행 중이거나 이전 실행이 비정상 종료되었습니다.") from error
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> None:
    parser = ArgumentParser(description="로컬 녹음 → 화자 확인 → 액션 아이템 초안 (외부 연동 없음)")
    parser.add_argument("--workspace", type=Path, required=True, help="저장소 밖 비공개 로컬 작업 폴더")
    parser.add_argument("--port", type=int, default=8002, help="루프백 전용 포트 (0은 자동 할당)")
    parser.add_argument("--open-browser", action="store_true", help="준비되면 기본 브라우저에서 화면 열기")
    parser.add_argument("--llm-profile-file", type=Path, required=True)
    parser.add_argument("--llm", required=True, help="명시적으로 선택한 관리형 Basalt 프로필 별칭")
    parser.add_argument("--basalt-exe", type=Path, required=True)
    parser.add_argument("--basalt-pack", type=Path, required=True)
    add_engine_arguments(parser, required=True)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port는 0~65535 사이여야 합니다.")
    try:
        profile = load_profile(args.llm_profile_file, args.llm)
        config = engine_config(args)
        workspace = private_workspace(args.workspace)
        launcher = BasaltLauncher(profile, args.basalt_exe, args.basalt_pack, workspace / "basalt-work")
        if launcher.port == args.port:
            parser.error("모델 포트와 로컬 회의 화면 포트는 달라야 합니다.")
        with _exclusive_workspace(workspace):
            meeting = LocalMeeting(workspace, LocalSpeechBackend(config, review_samples=True), profile,
                                   create_backend(profile), model_session=launcher.running)
            with create_review_server(args.port, meeting.review, intake=meeting) as server, meeting.running():
                url = f"http://{LOOPBACK}:{server.server_port}/"
                print(f"로컬 회의 처리: {url} (외부 터널에 연결하지 마세요)", flush=True)
                if args.open_browser:
                    webbrowser.open(url)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
    except (SpeechError, ExtractionError) as error:
        parser.error(f"로컬 작업 설정을 확인해 주세요: {error.code}")
    except ValueError as error:
        parser.error(str(error))
    except OSError:
        parser.error("로컬 작업 폴더 또는 루프백 포트를 열지 못했습니다.")


if __name__ == "__main__":
    main()