"""별도 GPU 환경과 검증한 출처의 FFmpeg를 명석 data/ 안에 설치한다."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
FFMPEG = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"


def main() -> None:
    # 공식 배포 안내에서 연결한 Windows 빌드와 SHA256을 확인한다.
    # https://ffmpeg.org/download.html#build-windows
    # https://www.gyan.dev/ffmpeg/builds/
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv.exe")
    environment = os.environ.copy()
    environment.update(
        {
            "UV_PROJECT_ENVIRONMENT": str(ROOT / "data/speech-venv"),
            "UV_CACHE_DIR": str(ROOT / "data/uv-speech-cache"),
        }
    )
    subprocess.run(
        [uv, "sync", "--project", str(ROOT / "speech_service"), "--locked"],
        env=environment,
        check=True,
    )
    folder = ROOT / "data/bin"
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "ffmpeg.exe").exists() and (folder / "ffprobe.exe").exists():
        print("기존 로컬 FFmpeg를 유지합니다.")
        return
    archive = folder / "ffmpeg-essentials.zip"
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        checksum = client.get(FFMPEG + ".sha256")
        checksum.raise_for_status()
        expected = checksum.text.split()[0].lower()
        if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
            raise ValueError("FFmpeg 체크섬 형식 오류")
        with client.stream("GET", FFMPEG) as response:
            response.raise_for_status()
            size = 0
            with archive.open("wb") as stream:
                for part in response.iter_bytes(1024 * 1024):
                    size += len(part)
                    if size > 180_000_000:
                        raise ValueError("FFmpeg 다운로드 크기 제한 초과")
                    stream.write(part)
    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise ValueError("FFmpeg 체크섬 불일치: 실행 파일을 설치하지 않았습니다.")
    with zipfile.ZipFile(archive) as bundle:
        for executable in ("ffmpeg.exe", "ffprobe.exe"):
            entries = [name for name in bundle.namelist() if name.endswith("/bin/" + executable)]
            if len(entries) != 1:
                raise ValueError("FFmpeg 압축 파일 구조 오류")
            # 압축 경로를 그대로 풀지 않고 명시한 목적 파일만 쓴다.
            with bundle.open(entries[0]) as source, (folder / executable).open("wb") as target:
                shutil.copyfileobj(source, target)
    (folder / "ffmpeg-source.txt").write_text(
        FFMPEG + "\nsha256=" + actual + "\n", encoding="utf-8"
    )
    print("GPU 실행 환경과 로컬 FFmpeg 설치를 완료했습니다.")


if __name__ == "__main__":
    main()
