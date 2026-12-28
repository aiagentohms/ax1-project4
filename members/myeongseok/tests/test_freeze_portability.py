"""체크아웃의 줄바꿈 차이와 실제 내용 수정을 구분합니다."""

import hashlib

import pytest

from members.myeongseok.tools.verify_freeze import verify_files


def test_checkout_line_endings_are_recognized_without_rewriting(tmp_path):
    original = b"first\r\nsecond\r\n"
    current = b"first\nsecond\n"
    path = tmp_path / "source.py"
    path.write_bytes(current)
    assert verify_files({"source.py": hashlib.sha256(original).hexdigest()}, tmp_path) == 1
    assert path.read_bytes() == current


def test_content_change_is_rejected_even_when_line_endings_change(tmp_path):
    (tmp_path / "source.py").write_bytes(b"changed\n")
    with pytest.raises(ValueError):
        verify_files({"source.py": hashlib.sha256(b"original\r\n").hexdigest()}, tmp_path)


def test_manifest_cannot_read_outside_workspace(tmp_path):
    with pytest.raises(ValueError):
        verify_files({"../outside": "hash"}, tmp_path)
