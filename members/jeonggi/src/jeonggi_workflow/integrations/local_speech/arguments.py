"""서버와 독립 실행기가 공유하는 로컬 모델 설정 인수."""

from argparse import ArgumentParser, Namespace
from pathlib import Path

from ...workflow.speech import SpeechError
from .backend import LocalSpeechConfig


def add_engine_arguments(parser: ArgumentParser, *, required: bool = False) -> None:
    engine = parser.add_argument_group("로컬 전사 모델")
    engine.add_argument("--cohere-python", type=Path, required=required, help="Cohere ASR 모델 환경의 Python 실행 파일")
    engine.add_argument("--cohere-model", type=Path, required=required, help="로컬 Cohere Transcribe 2.0 가중치 폴더")
    engine.add_argument("--diarizen-root", type=Path, required=required, help="DiariZen의 src/model/embedding 폴더")
    engine.add_argument("--diarizen-image", required=required, help="이미 로컬에 설치한 DiariZen 호환 Linux 이미지")
    engine.add_argument("--docker", default="docker", help="Docker CLI 경로 (기본: PATH에서 탐색)")
    engine.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg 경로 (기본: PATH에서 탐색)")
    engine.add_argument("--language", default="auto", help="auto 또는 두 글자 언어 코드 (예: ko)")
    engine.add_argument("--model-timeout", default=900, type=int, help="모델별 최대 실행 시간(초)")


def engine_config(args: Namespace) -> LocalSpeechConfig:
    if not (args.cohere_python and args.cohere_model and args.diarizen_root and args.diarizen_image):
        raise SpeechError("local_model_arguments_missing")
    config = LocalSpeechConfig(
        cohere_python=args.cohere_python.expanduser(), cohere_model=args.cohere_model.expanduser(),
        diarizen_root=args.diarizen_root.expanduser(), diarizen_image=args.diarizen_image,
        ffmpeg=args.ffmpeg, docker=args.docker, language=args.language, model_timeout=args.model_timeout,
    )
    config.validate()
    return config
