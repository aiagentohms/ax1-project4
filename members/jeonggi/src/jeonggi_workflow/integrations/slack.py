"""Slack 접수 모달과 승인된 파일의 읽기 어댑터."""

from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from typing import Final, Protocol
from urllib.parse import urlsplit

from slack_sdk import WebClient
from slack_sdk.errors import SlackClientError

SHORTCUT_ID: Final = "meeting_intake"
MODAL_ID: Final = "meeting_intake_decision"
DECISION_BLOCK: Final = "intake_decision"
DM_ACCEPT: Final = "accept_review_dm"
DATE_BLOCK: Final = "meeting_date"
FILE_BLOCK: Final = "audio_file"
ACTION_ID: Final = "value"
MAX_AUDIO_BYTES: Final = 100_000_000
AUDIO_TYPES: Final = frozenset({
    "audio/mpeg", "audio/mp4", "audio/m4a", "audio/x-m4a",
    "audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave",
})


class SlackRequestError(RuntimeError):
    """외부 응답·자격증명 원문을 노출하지 않는 Slack 어댑터 오류."""


@dataclass(frozen=True, slots=True)
class SlackFile:
    file_id: str
    user_id: str
    mime_type: str
    size: int
    hosted: bool
    download_url: str | None = field(default=None, repr=False)


class SlackIntakeAPI(Protocol):
    def open_modal(self, trigger_id: str, view: dict[str, object]) -> str: ...
    def file_info(self, file_id: str) -> SlackFile: ...


class SlackAudioSource(Protocol):
    def file_info(self, file_id: str) -> SlackFile: ...
    def download_audio(self, file: SlackFile) -> bytes: ...


class SlackWebAPI:
    def __init__(self, bot_token: str) -> None:
        # 단기 trigger_id와 Slack ACK 기한 안에서만 호출하고 자동 재전송하지 않는다.
        self._client = WebClient(token=bot_token, timeout=1, retry_handlers=[])
        self._bot_token = bot_token

    def open_modal(self, trigger_id: str, view: dict[str, object]) -> str:
        # https://docs.slack.dev/reference/methods/views.open/
        try:
            result = self._client.views_open(trigger_id=trigger_id, view=view).get("view")
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("Slack 모달 열기 결과를 확인하지 못했습니다.") from None
        view_id = result.get("id") if isinstance(result, dict) else None
        if not isinstance(view_id, str) or not view_id:
            raise SlackRequestError("Slack 모달 ID가 없습니다.")
        return view_id

    def file_info(self, file_id: str) -> SlackFile:
        # https://docs.slack.dev/reference/methods/files.info/
        # https://docs.slack.dev/reference/objects/file-object/
        try:
            result = self._client.files_info(file=file_id).get("file")
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("Slack 파일 메타데이터를 확인하지 못했습니다.") from None
        if not isinstance(result, dict) or result.get("id") != file_id:
            raise SlackRequestError("Slack 파일 참조가 일치하지 않습니다.")
        user_id, mime_type, size = result.get("user"), result.get("mimetype"), result.get("size")
        if not isinstance(user_id, str) or not isinstance(mime_type, str) or type(size) is not int:
            raise SlackRequestError("Slack 파일의 필수 메타데이터가 없습니다.")
        url = result.get("url_private_download") or result.get("url_private")
        return SlackFile(
            file_id, user_id, mime_type, size,
            hosted=result.get("mode") == "hosted" and result.get("is_external") is False,
            download_url=url if isinstance(url, str) else None,
        )

    def download_audio(self, file: SlackFile) -> bytes:
        # https://docs.slack.dev/reference/objects/file-object/#authentication
        if not file.hosted or file.mime_type not in AUDIO_TYPES or not 0 < file.size <= MAX_AUDIO_BYTES:
            raise SlackRequestError("Slack 파일이 다운로드 조건을 충족하지 않습니다.")
        try:
            url = urlsplit(file.download_url or "")
            if (url.scheme != "https" or url.netloc != "files.slack.com"
                    or not url.path.startswith("/files-pri/") or url.fragment):
                raise SlackRequestError("Slack의 비공개 파일 주소가 아닙니다.")
            resource = url.path + (f"?{url.query}" if url.query else "")
            # 리디렉션을 따라가지 않아 봇 토큰이 다른 호스트로 전달되지 않는다.
            with closing(HTTPSConnection("files.slack.com", timeout=10)) as connection:
                connection.request("GET", resource, headers={"Authorization": f"Bearer {self._bot_token}"})
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise SlackRequestError("Slack에서 파일을 내려받지 못했습니다.")
                    audio = response.read(file.size + 1)
            if len(audio) != file.size:
                raise SlackRequestError("받은 파일의 길이가 승인한 파일과 일치하지 않습니다.")
        except (OSError, HTTPException, ValueError):
            raise SlackRequestError("Slack에서 파일을 내려받지 못했습니다.") from None
        return audio


def _text(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def intake_modal(
    run_id: str, *, drive_folder_id: str | None = None, transcribe: bool = False, speaker_review: bool = False,
    dm_review: bool = False, private_meeting: bool = False,
) -> dict[str, object]:
    # https://docs.slack.dev/surfaces/modals/
    # https://docs.slack.dev/reference/block-kit/block-elements/file-input-element/
    # https://docs.slack.dev/reference/block-kit/block-elements/radio-button-group-element/
    label = "Drive에 저장 승인" if drive_folder_id else "녹음 접수"
    if drive_folder_id and transcribe:
        label = "Drive 저장 및 로컬 전사 승인"
    if speaker_review:
        label = "Drive 저장 및 로컬 처리 승인"
    accept = {"text": _text(label), "value": "accept"}
    reject = {"text": _text("접수 거절"), "value": "reject"}
    choice: dict[str, object] = {"type": "radio_buttons", "action_id": ACTION_ID, "options": [accept, reject]}
    if not drive_folder_id:
        choice["initial_option"] = accept
    scope = (
        f"합성 녹음만 첨부하세요. 승인해 제출하면 비공개 Drive 테스트 폴더({drive_folder_id})에 "
        "이 녹음 한 파일을 복사하고 변경을 확인합니다. 전사·게시·알림은 하지 않습니다. "
        "거절하면 복사하지 않습니다. 닫기는 접수 거절이 아닙니다."
        if drive_folder_id else
        "합성 녹음만 첨부하세요. 파일 참조와 접수 결정만 로컬에 기록합니다. "
        "다운로드·Drive 저장·전사·알림은 하지 않습니다. 닫기는 접수 거절이 아닙니다."
    )
    if drive_folder_id and transcribe:
        scope = (
            f"합성 녹음만 첨부하세요. 승인하면 이 파일을 비공개 Drive 테스트 폴더({drive_folder_id})에 "
            "복사하고, 확인된 원본을 받아 이 컴퓨터에서 로컬 전사와 화자 분리를 진행합니다. "
            "결과는 로컬에만 보관하며 모델 API 전송·게시·알림은 하지 않습니다. "
            "거절하면 복사하거나 전사하지 않습니다. 닫기는 접수 거절이 아닙니다."
        )
    if speaker_review:
        scope = (
            f"합성 녹음만 첨부하세요. 승인하면 이 파일을 비공개 Drive 테스트 폴더({drive_folder_id})에 "
            "복사하고, 이 컴퓨터에서 전사·화자 분리합니다. 로컬 화면에서 짧은 발화를 듣고 화자·날짜를 "
            "확인하기 전에는 로컬 모델로 초안을 추출하지 않습니다. 클라우드 모델 전송·게시·알림은 없습니다. "
            "거절하면 복사하거나 전사하지 않습니다. 닫기는 접수 거절이 아닙니다."
        )
    if dm_review and speaker_review:
        scope = (
            f"합성 녹음만 첨부하세요. 승인한 한 파일은 비공개 Drive 테스트 폴더({drive_folder_id})에 복사해 "
            "이 PC에서 전사·화자 분리합니다. DM을 선택하면 본인과 앱의 1:1 DM에 상태를 보내고, "
            "요청한 경우 검증된 초안의 Notion 게시 항목을 Slack 팝업에 표시합니다. "
            "음성 샘플 공유와 Notion 등록은 각각 별도 확인을 눌러야 합니다. 원본·전사문은 DM으로 보내지 않습니다. "
            "로컬 처리만 선택하면 DM을 보내지 않습니다. 거절이나 닫기는 처리 승인이 아닙니다."
        )
        if private_meeting:
            scope = ("보관 권한이 있는 녹음만 제출하세요. 승인한 원본을 전용 비공개 Drive에 저장하고 "
                     "이 PC에서 전사·화자 분리합니다. DM 선택 시 본인과 앱의 대화에 진행 상태를 표시합니다. "
                     "대표 음성은 별도 동의 후에만 공유합니다. 화자 확인 후 로컬 초안을 만들며 Notion 등록은 게시 검토에서 따로 승인해야 합니다.")
        choice["options"] = [
            {"text": _text("Drive·로컬 처리 + 내 검토 DM 승인"), "value": DM_ACCEPT},
            {"text": _text("Drive·로컬 처리만 승인"), "value": "accept"}, reject,
        ]
    return {
        "type": "modal",
        "callback_id": MODAL_ID,
        "private_metadata": run_id,
        "title": _text("비공개 회의 접수" if private_meeting else "회의 접수 테스트"),
        "submit": _text("제출"),
        "close": _text("닫기"),
        "blocks": [
            {"type": "section", "text": _text(scope)},
            {"type": "input", "block_id": DECISION_BLOCK, "label": _text("접수 결정"), "element": choice},
            *([] if speaker_review else [{"type": "input", "block_id": DATE_BLOCK, "label": _text("회의 날짜"),
                                          "optional": True, "element": {"type": "datepicker", "action_id": ACTION_ID}}]),
            {"type": "input", "block_id": FILE_BLOCK,
             "label": _text("녹음 한 파일 (최대 100 MB)"), "optional": True,
             "element": {"type": "file_input", "action_id": ACTION_ID,
                         "filetypes": ["wav", "mp3", "m4a"], "max_files": 1}},
        ],
    }
