"""제목 보관명이 확장자·식별자를 유지하고 경로 문자를 제거하는지 확인한다."""

import json

from members.myeongseok.src.archive_names import archive_name, meeting_folder_name


def test_names_share_approved_title_and_preserve_original_extension():
    row = {"details": json.dumps({"title": "기획 회의"}), "filename": "upload.WAV"}
    assert archive_name(row, "id1") == "기획 회의_원본_id1.wav"
    assert archive_name(row, "id1", transcript=True) == "기획 회의_전사본_id1.txt"
    assert archive_name(row, "id1") != archive_name(row, "id2")


def test_names_remove_path_control_characters_and_bound_title():
    row = {"details": json.dumps({"title": "A/B\\C:\n회의?*"}), "filename": "a.m4a"}
    name = archive_name(row, "id")
    assert name == "A_B_C_회의___원본_id.m4a"
    row["details"] = json.dumps({"title": "가" * 150})
    assert archive_name(row, "id").startswith("가" * 100 + "_원본_")


def test_legacy_intakes_without_details_fall_back_to_original_stem():
    assert archive_name({"filename": "test.m4a"}, "id") == "test_원본_id.m4a"


def test_folder_uses_approved_meeting_date_and_title():
    row = {"details": json.dumps({"title": "주간 회의", "date": "2026-12-28"})}
    assert meeting_folder_name(row, "id") == "2026-12-28_주간 회의_id"
