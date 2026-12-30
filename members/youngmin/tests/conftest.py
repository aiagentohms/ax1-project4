from __future__ import annotations

import pytest

from meeting_note_agent import config


@pytest.fixture(autouse=True)
def never_the_real_data(tmp_path, monkeypatch):
    """모든 시험은 임시 폴더의 저장소와 잠금을 쓴다. 항상 켜 둔 실제 봇이 있어도 서로 건드리지 않는다."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "runs.db")
    monkeypatch.setattr(config, "DRY_DB_PATH", tmp_path / "data" / "dry.db")
