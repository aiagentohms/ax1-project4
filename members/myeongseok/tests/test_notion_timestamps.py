"""초 단위 한국시간·기존 시각의 정밀도 표시·안전한 속성 추가를 검증한다."""

import json
from datetime import datetime, timezone

import pytest

from members.myeongseok.src.notion_api import (
    CREATED_FIELD,
    STAMP_FIELD,
    NotionAPI,
    kst_stamp,
    schema,
)

SOURCE = "00000000-0000-0000-0000-000000000001"
PAGE = "00000000-0000-0000-0000-000000000002"


def test_kst_stamp_keeps_seconds_and_handles_next_day():
    value = datetime(2026, 12, 28, 16, 23, 45, tzinfo=timezone.utc)
    assert kst_stamp(value) == "2026년 12월 29일 01시 23분 45초 (KST)"
    assert "초 미확인" in kst_stamp(value, seconds_known=False)
    with pytest.raises(ValueError):
        kst_stamp(datetime(2026, 12, 28))


def test_new_page_records_stamp_and_retry_does_not_overwrite_it(monkeypatch):
    api = NotionAPI("fake", SOURCE)
    saved, writes = {}, []

    def request(method, path, **kwargs):
        if path.endswith("/query"):
            return {"results": [saved] if saved else [], "has_more": False}
        body = kwargs["json"]
        writes.append(body)
        saved.update({"id": PAGE, **body})
        return saved

    monkeypatch.setattr(api, "request", request)
    item = {
        "key": "key",
        "text": "가상 업무",
        "kind_label": "할 일",
        "owner": "U1",
        "owner_name": "가상",
        "due": None,
        "evidence": "가상 근거",
        "intake": "meeting",
    }
    api.ensure(item, True)
    text = saved["properties"][STAMP_FIELD]["rich_text"][0]["text"]["content"]
    assert "초 (KST)" in text
    assert CREATED_FIELD not in saved["properties"]  # Notion이 자동으로 채우는 읽기 전용 값이다.
    api.ensure(item, False)
    assert len(writes) == 1
    assert saved["properties"][STAMP_FIELD]["rich_text"][0]["text"]["content"] == text


def test_migration_only_adds_fields_and_backfills_blank_stamps(monkeypatch):
    api = NotionAPI("fake", SOURCE)
    properties = {
        name: {"type": next(iter(spec))}
        for name, spec in schema().items()
        if name not in {STAMP_FIELD, CREATED_FIELD}
    }
    row = {
        "id": PAGE,
        "parent": {"data_source_id": SOURCE},
        "created_time": "2026-12-28T01:02:00.000Z",
        "properties": {"항목명": {"title": [{"text": {"content": "그대로 유지"}}]}},
    }
    writes = []

    def request(method, path, **kwargs):
        if method == "GET":
            return {"properties": properties}
        if path.endswith("/query"):
            return {"results": [row], "has_more": False}
        body = kwargs["json"]
        writes.append(body)
        if path.startswith("data_sources/"):
            for name, spec in body["properties"].items():
                properties[name] = {"type": next(iter(spec))}
        else:
            assert set(body["properties"]) == {STAMP_FIELD}
            row["properties"].update(body["properties"])
        return {}

    monkeypatch.setattr(api, "request", request)
    first = api.migrate_timestamps()
    assert first["added_fields"] == 2 and first["updated_pages"] == 1
    assert row["properties"]["항목명"]["title"][0]["text"]["content"] == "그대로 유지"
    assert (
        "10시 02분 (KST · 초 미확인)"
        in row["properties"][STAMP_FIELD]["rich_text"][0]["text"]["content"]
    )
    assert api.migrate_timestamps() == {"added_fields": 0, "updated_pages": 0, "preserved_pages": 1}
    assert len(writes) == 2


def test_conflicting_existing_timestamp_type_prevents_all_changes(monkeypatch):
    api = NotionAPI("fake", SOURCE)

    def request(method, path, **kwargs):
        assert method == "GET"
        return {"properties": {STAMP_FIELD: {"type": "number"}}}

    monkeypatch.setattr(api, "request", request)
    with pytest.raises(ValueError):
        api.migrate_timestamps()
