"""키나 서버 없이 로컬 음성 한 건의 전사·화자 분리를 실행한다."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import Settings
from .integrations.local_speech.backend import LocalSpeechBackend, LocalSpeechConfig
from .storage.speech_audit import SpeechAudit
from .workflow.speech import SpeechError, run_speech


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="지정한 로컬 녹음의 전사와 익명 화자 분리")
    parser.add_argument("audio", type=Path, help="로컬 녹음 파일 (.wav/.mp3/.m4a/.flac)")
    parser.add_argument("--output", type=Path, required=True, help="아직 존재하지 않는 결과 디렉터리")
    parser.add_argument("--cohere-python", type=Path, required=True, help="Cohere ASR 의존성을 설치한 Python 실행 파일")
    parser.add_argument("--cohere-model", type=Path, required=True, help="로컬 Cohere Transcribe 2.0 가중치 폴더")
    parser.add_argument("--diarizen-root", type=Path, required=True, help="DiariZen의 src/model/embedding이 있는 폴더")
    parser.add_argument("--diarizen-image", required=True, help="이미 로컬에 설치한 DiariZen 호환 Linux 이미지")
    parser.add_argument("--docker", default="docker", help="Docker CLI 경로 (기본: PATH에서 탐색)")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg 경로 (기본: PATH에서 탐색)")
    parser.add_argument("--language", default="auto", help="auto 또는 두 글자 언어 코드 (예: ko)")
    parser.add_argument("--model-timeout", default=900, type=int, help="모델별 최대 실행 시간(초)")
    parser.add_argument("--audit-db", type=Path, help="별도 검증용 .sqlite3 경로 (기본: .runtime/state.sqlite3)")
    parser.add_argument("--scratch-dir", type=Path, help="임시 작업 상위 폴더 (기본: .runtime/speech-work)")
    args = parser.parse_args(argv)
    settings = Settings(project_dir=Path.cwd())
    config = LocalSpeechConfig(
        cohere_python=args.cohere_python.expanduser(), cohere_model=args.cohere_model.expanduser(),
        diarizen_root=args.diarizen_root.expanduser(), diarizen_image=args.diarizen_image,
        ffmpeg=args.ffmpeg, docker=args.docker, language=args.language, model_timeout=args.model_timeout,
    )
    try:
        config.validate()
        audit_path = (args.audit_db or settings.sqlite_path).expanduser().resolve()
        if audit_path.suffix != ".sqlite3":
            raise SpeechError("invalid_speech_audit_path")
        dest = args.output.expanduser().absolute()
        if audit_path.is_relative_to(dest.resolve()):
            raise SpeechError("audit_inside_output")
        audit = SpeechAudit(audit_path)
        run = run_speech(
            args.audio.expanduser().absolute(), dest, LocalSpeechBackend(config),
            scratch_root=(args.scratch_dir or settings.runtime_dir / "speech-work").expanduser(), record=audit.record,
        )
    except SpeechError as error:
        print(f"전사 실패: {error.code}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("전사 중단", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError):
        print("전사 실패: local_speech_io_failed", file=sys.stderr)
        return 1
    segments = run.result.segments
    print(f"run_id={run.run_id} audio_ms={run.result.audio_ms} segments={len(segments)} "
          f"timed={sum(segment.start_ms is not None for segment in segments)} "
          f"speakers={len({segment.speaker for segment in segments if segment.speaker is not None})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
