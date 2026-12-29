"""게시 확인된 업무의 개별 배정 및 수신자 응답."""
from datetime import date
from hashlib import sha256
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
from typing import Any

from ..storage.assignments import AssignmentStore
from ..observation import measured
from . import assignment_views as ui
from .slack_intake import CallbackResult, _error, _object, _value

DENIED = CallbackResult(HTTPStatus.FORBIDDEN)


class Assignments:
    def __init__(self, dm: Any, api: Any, publisher: Any, actor: str) -> None:
        self.store = AssignmentStore(dm.path, actor)
        self.dm, self.api, self.publisher = dm, api, publisher
        self.notion = publisher.client
        self.calendar: Any = None

    def _calendar(self) -> str | None:
        if self.calendar is None:
            root = os.getenv("LOCALAPPDATA")
            if not root:
                return None
            path = Path(root) / "JeonggiCalendarTest" / ".env"
            if not path.is_file():
                return None
            from ..integrations.assignment_calendar import AssignmentCalendar
            try:
                self.calendar = AssignmentCalendar(path)
            except (ValueError, OSError):
                return None
        return self.calendar.identity()

    def pages(self, run: str) -> dict[int, str]:
        return self.store.published(run, self.publisher.client.data_source_id)

    def dashboard(self, run: str) -> list[dict]:
        if not getattr(self.api, "assignment_enabled", True):
            return [ui.section("업무 배정 비활성 · Slack users:read 권한 확인 필요")]
        latest = self.store.latest(run)
        blocks = []
        for index in sorted(self.pages(run))[:20]:
            state = latest.get(index, {}).get("state", "NEW")
            block = ui.section(f"업무 #{index} · {ui.LABEL[state]}")
            if state in ("NEW", "WAIT", "REVIEW"):
                block["accessory"] = ui.button(f"assign_{index}", "배정 검토" if state == "NEW" else "배정 변경", run)
            blocks.append(block)
        return blocks

    def handle(self, payload: dict) -> CallbackResult | None:
        uid = _object(payload.get("user")).get("id")
        if not isinstance(uid, str) or not uid:
            return DENIED
        if payload.get("type") == "view_submission":
            view = payload.get("view")
            if isinstance(view, dict) and view.get("callback_id") in ("job_edit", "job_confirm", "job_reason"):
                return self.submit(uid, view)
            return None
        actions = payload.get("actions")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            return None
        action = actions[0]
        name, value = action.get("action_id"), action.get("value")
        match = re.fullmatch(r"assign_([1-9][0-9]?)", str(name))
        if not match and name not in ("job_review", "job_accept", "job_url"):
            return None
        if action.get("type") != "button":
            return DENIED
        if name == "job_url":
            return CallbackResult()
        if not isinstance(value, str):
            return DENIED
        if match:
            if uid != self.dm.user_id or not getattr(self.api, "assignment_enabled", True):
                return DENIED
            run = self.dm.get_dm(value)
            if not run or run.delivery != "ACTIVE":
                return DENIED
            channel, ts = run.channel, run.message_ts
            data: dict[str, Any] = {"run": value, "item": int(match[1])}
        else:
            job = self.store.recipient(value, uid)
            current = self.dm.get_dm(job["run_id"]) if job else None
            if not job or not current or current.delivery != "ACTIVE":
                return DENIED
            channel, ts = job["channel"], job["ts"]
            data = {"run": job["run_id"], "token": value}
        box = _object(payload.get("container"))
        if (not channel or not ts or box.get("type") != "message" or box.get("is_ephemeral")
                or box.get("channel_id") != channel or box.get("message_ts") != ts
                or _object(payload.get("channel")).get("id") != channel
                or _object(payload.get("message")).get("ts") != ts):
            return DENIED
        if name == "job_accept":
            return CallbackResult() if self.store.reply(value, uid, None) else DENIED
        trigger = payload.get("trigger_id")
        if not isinstance(trigger, str) or not trigger or len(trigger) > 512:
            return DENIED
        ticket = sha256(f"{self.store.actor}:{uid}:{trigger}".encode()).hexdigest()
        if match:
            index = int(match[1])
            page = self.pages(value).get(index)
            prev = self.store.latest(value).get(index, {})
            if not page or prev.get("state", "NEW") not in ("NEW", "WAIT", "REVIEW"):
                return DENIED
            record = self.publisher.preview(value, self.store.actor, items=(index,)).records[1]
            item = json.loads(self.publisher.store.draft(value).result)["action_items"][index-1]
            prior = json.loads(prev["plan"]) if prev else item
            target = self._calendar()
            if prev.get("event_id") and (not target or target != prior["calendar"]):
                return DENIED
            data.update(page=page, key=record.key, title=record.title, owner=prior["owner"], due=prior.get("due"),
                        version=prev.get("version", 0), before=prev.get("state", "NEW"), old_member=prev.get("member"),
                        old_channel=prev.get("channel"), old_ts=prev.get("ts"), event=prev.get("event_id"), calendar=target)
            modal = ui.editor(ticket, data, prev.get("reason"))
        else:
            modal = ui.review(ticket)
        if not self.store.form(ticket, uid, modal["callback_id"], data):
            return CallbackResult()

        def open_view() -> None:
            self.store.bind(ticket, self.api.open_modal(trigger, modal))

        return CallbackResult(after_ack=open_view)

    def submit(self, uid: str, view: dict) -> CallbackResult:
        ticket, vid, step = view.get("private_metadata"), view.get("id"), view["callback_id"]
        if not isinstance(ticket, str) or not isinstance(vid, str):
            return DENIED
        plan = self.store.read(ticket, uid, vid, step)
        run = self.dm.get_dm(plan["run"]) if plan else None
        if not plan or not run or run.delivery != "ACTIVE":
            return DENIED
        values = _object(_object(view.get("state")).get("values"))

        def text(key: str) -> str:
            raw = _value(values, key, "plain_text_input").get("value")
            return raw.strip() if isinstance(raw, str) and raw.isprintable() else ""

        if step == "job_reason":
            category = _object(_value(values, "category", "static_select").get("selected_option")).get("value")
            if category not in ui.CATEGORIES or not 1 <= len(text("reason")) <= 500:
                return _error("reason", "유형과 사유를 입력하세요.")
            ok = self.store.reply(plan["token"], uid, f"{category}: {text('reason')}")
            return CallbackResult() if ok else DENIED
        if uid != self.dm.user_id or self.pages(plan["run"]).get(plan["item"]) != plan["page"]:
            return DENIED
        if step == "job_confirm":
            return CallbackResult() if self.store.approve(ticket, plan) else DENIED
        member = _value(values, "member", "users_select").get("selected_user")
        if not isinstance(member, str) or not re.fullmatch("[UW][A-Z0-9]{7,30}", member):
            return _error("member", "Slack 계정을 선택하세요.")
        if not 1 <= len(text("owner")) <= 100:
            return _error("owner", "담당자 이름을 확인하세요.")
        if plan["version"] and not 1 <= len(text("note")) <= 300:
            return _error("note", "변경 사유를 입력하세요.")
        due = _value(values, "due", "datepicker").get("selected_date")
        options = _value(values, "schedule", "checkboxes").get("selected_options") or []
        if options and (not plan["calendar"] or not isinstance(options, list) or len(options) != 1
                        or _object(options[0]).get("value") != "yes"):
            return DENIED
        if not options and not plan["event"]:
            plan["calendar"] = None
        try:
            if due is not None or plan["calendar"]:
                if not isinstance(due, str) or date.fromisoformat(due).isoformat() != due:
                    raise ValueError
        except ValueError:
            return _error("due", "유효한 기한을 선택하세요.")
        plan.update(member=member, due=due, owner=text("owner"), note=text("note"))
        if not self.store.preview(ticket, plan):
            return DENIED
        return CallbackResult(payload={"response_action": "update", "view": ui.confirmation(ticket, plan)})

    def work(self) -> bool:
        job = self.store.claim()
        if not job:
            return False
        token, plan = job["token"], json.loads(job["plan"])
        undo = []
        event = plan["event"]
        try:
            run = self.dm.get_dm(plan["run"])
            if not run or run.delivery != "ACTIVE" or self.pages(plan["run"]).get(plan["item"]) != plan["page"]:
                raise ValueError
            url = self.notion.assignment_url(plan["page"], plan["key"])
            if job["state"] != "QUEUED":
                state = "ACCEPT" if job["state"] == "ACCEPTING" else "REVIEW"
                blocks = ui.message(plan, url, token)
                blocks[0] = ui.section(ui.LABEL[state])
                blocks[-1]["elements"] = blocks[-1]["elements"][-1:]
                self.api.update_status(job["channel"], job["ts"], ui.LABEL[state], blocks)
                self.store.finish(token, state)
                return True
            channel = self.api.member_dm(plan["member"])
            if plan["calendar"] and plan["calendar"] != self._calendar():
                raise ValueError
            with measured(job['run_id'], 'notion.assignment'):
                undo.append(self.notion.change_assignment(plan["page"], plan["key"], plan["owner"], plan["due"]))
            if plan["calendar"]:
                if event:
                    with measured(job['run_id'], 'calendar.change'):
                        undo.append(self.calendar.change(event, plan["title"], plan["due"], url))
                else:
                    with measured(job['run_id'], 'calendar.create'):
                        event = self.calendar.create(plan["key"], plan["title"], plan["due"], url)
                    undo.append(lambda: self.calendar.remove(event))
            if plan["version"]:
                self.api.update_status(plan["old_channel"], plan["old_ts"], "이전 배정 취소", [ui.section("이전 배정 취소")])
            # 발송 결과가 불명확하면 중복 발송·자동 취소 대신 대조를 요청한다.
            blocks = ui.message(plan, url, token)
            undo.clear()
            with measured(job['run_id'], 'assignment.send'):
                ts = self.api.send_assignment(plan["member"], channel, "새 업무가 배정됐습니다.", blocks)
            self.store.finish(token, "WAIT", channel, ts, event)
        except Exception:
            for restore in reversed(undo):
                try:
                    with measured(job['run_id'], 'assignment.undo'):
                        restore()
                except Exception:
                    continue
            self.store.finish(token, "MANUAL", event=event)
        return True
