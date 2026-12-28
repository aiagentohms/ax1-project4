"""결과·동결 원본을 수정하지 않고 다른 OS의 줄바꿈 차이만 구분합니다."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from members.myeongseok.src.final_eval import MANIFEST
from members.myeongseok.src.workflow import ROOT


def verify_files(files: dict[str, str], root: Path) -> int:
    line_endings_only = 0
    for name, expected in files.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("동결 목록이 저장소 밖을 가리킵니다.")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() == expected:
            continue
        lf = data.replace(b"\r\n", b"\n")
        crlf = lf.replace(b"\n", b"\r\n")
        if expected not in {hashlib.sha256(lf).hexdigest(), hashlib.sha256(crlf).hexdigest()}:
            raise ValueError("동결 이후 내용 변경: " + name)
        line_endings_only += 1
    return line_endings_only


def main() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    count = verify_files(manifest["files"], ROOT)
    print("Frozen content verified; line-ending-only differences:", count)
    print("No source, result, or manifest was modified.")


if __name__ == "__main__":
    main()
