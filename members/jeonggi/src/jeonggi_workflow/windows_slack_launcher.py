"""Windows에서 CMD 없이 Slack 검토용 작업 창을 실행한다."""
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
from threading import Event, Thread, Timer
import tomllib
import webbrowser

from .config import DRIVE_NOTIFICATION_PATH, LOOPBACK, intake_env_path
from .server import main as serve
from .window_lifecycle import WindowError, https_host

_REQUIRED = {"project_dir", "public_origin", "cohere_python", "cohere_model", "diarizen_root", "diarizen_image",
             "llm_profile_file", "llm", "ngrok_exe"}
_EXTRA = {"port", "review_port", "language", "slack_samples", "notion_env", "basalt_exe", "basalt_pack",
          "window_minutes", "intake_env"}


@dataclass(frozen=True, slots=True)
class LaunchConfig:
    arguments: tuple[str, ...]
    ngrok: Path
    origin: str
    port: int
    review_port: int
    minutes: int


def load_config(path: Path) -> LaunchConfig:
    try:
        with path.open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) > 16_384:
            raise ValueError()
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        raise WindowError("실행 설정 TOML을 읽을 수 없습니다. 예제와 경로를 확인하세요.") from None
    if not _REQUIRED <= data.keys() or (data.keys() - _REQUIRED - _EXTRA):
        raise WindowError("실행 설정에 빠진 항목 또는 지원하지 않는 항목이 있습니다. 예제를 확인하세요.")

    def text(key: str, *, default: str | None = None) -> str:
        value = data.get(key, default)
        if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
            raise WindowError(f"실행 설정의 {key} 값을 확인하세요.")
        return value

    def absolute(key: str, *, directory: bool = False) -> Path:
        p = Path(text(key))
        if not p.is_absolute() or not (p.is_dir() if directory else p.is_file()):
            raise WindowError(f"실행 설정의 {key}에 존재하는 절대 경로를 지정하세요.")
        return p.resolve()

    def integer(key: str, default: int, low: int, high: int) -> int:
        value = data.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise WindowError(f"실행 설정의 {key} 값이 범위를 벗어났습니다.")
        return value

    project = absolute("project_dir", directory=True)
    if any((parent / ".git").exists() for parent in (project, *project.parents)):
        raise WindowError("project_dir에는 저장소 밖의 별도 테스트 폴더를 지정하세요.")
    try:
        env = intake_env_path(Path(text("intake_env")) if "intake_env" in data else project / ".env")
    except ValueError as error:
        raise WindowError(str(error)) from None
    port = integer("port", 8000, 1, 65535)
    review = integer("review_port", 8001, 1, 65535)
    if port == review:
        raise WindowError("콜백과 로컬 화자 확인 포트는 서로 달라야 합니다.")
    origin = text("public_origin")
    https_host(origin)
    args = ["--project-dir", str(project), "--intake-env", str(env), "--port", str(port), "--review-port", str(review),
            "--slack-intake", "--drive-intake", "--drive-transcribe", "--speaker-review", "--slack-review",
            "--cohere-python", str(absolute("cohere_python")), "--cohere-model", str(absolute("cohere_model", directory=True)),
            "--diarizen-root", str(absolute("diarizen_root", directory=True)), "--diarizen-image", text("diarizen_image"),
            "--llm-profile-file", str(absolute("llm_profile_file")), "--llm", text("llm"),
            "--language", text("language", default="auto")]
    samples = data.get("slack_samples", False)
    if type(samples) is not bool:
        raise WindowError("slack_samples에는 true 또는 false를 지정하세요.")
    if samples:
        args.append("--slack-review-samples")
    if "notion_env" in data:
        args.extend(("--slack-notion-env", str(absolute("notion_env"))))
    if ("basalt_exe" in data) != ("basalt_pack" in data):
        raise WindowError("Basalt 자동 실행에는 basalt_exe와 basalt_pack을 함께 지정하세요.")
    if "basalt_exe" in data:
        args.extend(("--basalt-exe", str(absolute("basalt_exe")), "--basalt-pack", str(absolute("basalt_pack"))))
    exe = absolute("ngrok_exe")
    if exe.suffix.lower() != ".exe":
        raise WindowError("ngrok_exe에는 설치된 Windows 실행 파일을 지정하세요.")
    return LaunchConfig(tuple(args), exe, origin, port, review, integer("window_minutes", 45, 5, 55))


@contextmanager
def owned_tunnel(config: LaunchConfig, stop: Event) -> Iterator[None]:
    # https://ngrok.com/docs/agent/cli#ngrok-http
    command = [str(config.ngrok), "http", f"{LOOPBACK}:{config.port}", "--url", config.origin, "--inspect=false"]
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        raise WindowError("ngrok 실행 실패. Windows 설치 경로와 실행 권한을 확인하세요.") from None
    closing = Event()
    exited = Event()

    def monitor() -> None:
        while not closing.wait(0.5):
            if process.poll() is not None:
                exited.set()
                stop.set()
                return

    monitor_thread = Thread(target=monitor, name="slack-window-tunnel")
    monitor_thread.start()
    try:
        yield
    finally:
        closing.set()
        monitor_thread.join()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
    if exited.is_set():
        raise WindowError("ngrok이 중단되었습니다. 인증, 지정 주소 또는 다른 터널의 점유 상태를 확인하세요.")


def _serve_window(config: LaunchConfig, stop: Event, messages: Queue[tuple[str, str]]) -> None:
    timer = Timer(config.minutes * 60, stop.set)
    timer.start()
    try:
        serve(list(config.arguments), stop=stop, watch_address=config.origin + DRIVE_NOTIFICATION_PATH,
              display=lambda text: messages.put(("info", text)), tunnel=owned_tunnel(config, stop))
    except (WindowError, ValueError) as error:
        messages.put(("done", str(error)))
    except (sqlite3.Error, OSError, subprocess.SubprocessError):
        messages.put(("done", "시작 또는 종료 실패. 기존 로컬 포트 점유와 테스트 폴더의 접근 권한을 확인하세요."))
    else:
        messages.put(("done", "시험 창을 종료했습니다. 새 접수는 중지됐습니다."))
    finally:
        timer.cancel()


def open_window(*, smoke: bool = False) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    window = tk.Tk()
    window.title("회의 녹음 — 비공개 Slack 검토")
    window.minsize(480, 230)
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    settings_file = base / "JeonggiSlackPrivateReview" / "launch.toml"
    if not settings_file.is_file():
        settings_file = base / "JeonggiSlackReviewTest" / "launch.toml"
    config_path = tk.StringVar(value=str(settings_file))
    status = tk.StringVar(value="접수 시작을 누르고 저장 환경을 확인하세요. 자동 게시하지 않습니다.")
    messages: Queue[tuple[str, str]] = Queue()
    stopped: Event | None = None
    review_port: int | None = None
    closing = False

    panel = ttk.Frame(window, padding=16)
    panel.pack(fill="both", expand=True)
    ttk.Label(panel, text="Slack 회의 접수 · 개인 검토", font=("맑은 고딕", 13, "bold")).pack(anchor="w")
    ttk.Label(panel, text="시작 전 표시되는 저장 환경을 확인하세요.").pack(anchor="w", pady=(5, 10))
    enable_notion = tk.BooleanVar(value=False)
    ttk.Checkbutton(panel, text="Notion 게시 검토 활성화 (Slack에서 별도 승인 필요)",
                    variable=enable_notion).pack(anchor="w")
    row = ttk.Frame(panel)
    row.pack(fill="x")
    ttk.Entry(row, textvariable=config_path).pack(side="left", fill="x", expand=True)

    def pick() -> None:
        selected = filedialog.askopenfilename(parent=window, filetypes=[("TOML 실행 설정", "*.toml")])
        if selected:
            config_path.set(selected)

    browse = ttk.Button(row, text="설정 찾기", command=pick)
    browse.pack(side="left", padx=(6, 0))
    ttk.Label(panel, textvariable=status, wraplength=460).pack(anchor="w", pady=12)
    controls = ttk.Frame(panel)
    controls.pack(fill="x")

    def start() -> None:
        nonlocal stopped, review_port
        if stopped is not None:
            return
        try:
            config = load_config(Path(config_path.get()))
        except WindowError as error:
            status.set(str(error))
            return
        private = Path(config.arguments[1]) == (base / "JeonggiSlackPrivateReview/runtime").resolve()
        scope = "실제 회의용 비공개 Drive · 로컬 처리 · 외부 게시 없음" if private else "합성 녹음 전용 테스트 폴더"
        if private and enable_notion.get() and "--slack-notion-env" not in config.arguments:
            config = replace(config, arguments=(*config.arguments, "--slack-notion-env", str(base / "JeonggiNotionTest/.env")))
        if "--slack-notion-env" in config.arguments:
            scope = ("실제 회의용 비공개 Drive" if private else "합성 녹음 전용") + " · Notion은 Slack 게시 승인 후에만 등록"
        if not messagebox.askokcancel("접수 시작", scope + "\n지정 ngrok HTTPS 콜백과 Drive 구독을 엽니다.", parent=window):
            return
        stopped, review_port = Event(), config.review_port
        status.set("Slack·Drive·로컬 모델 설정 확인 중…")
        start_button.state(["disabled"])
        browse.state(["disabled"])
        stop_button.state(["!disabled"])
        Thread(target=_serve_window, args=(config, stopped, messages), name="slack-window-server").start()

    def stop() -> None:
        if stopped:
            stopped.set()
            status.set("새 접수를 중단하고 진행 중인 작업을 기다립니다…")
            stop_button.state(["disabled"])
            local_button.state(["disabled"])

    def close() -> None:
        nonlocal closing
        if stopped is None:
            window.destroy()
        else:
            closing = True
            stop()

    def tick() -> None:
        nonlocal stopped
        try:
            while True:
                kind, text = messages.get_nowait()
                status.set(text)
                if text.startswith("준비 완료"):
                    local_button.state(["!disabled"])
                if kind == "done":
                    stopped = None
                    start_button.state(["!disabled"])
                    browse.state(["!disabled"])
                    stop_button.state(["disabled"])
                    local_button.state(["disabled"])
                    if closing:
                        window.destroy()
                        return
        except Empty:
            window.after(150, tick)

    start_button = ttk.Button(controls, text="접수 시작", command=start)
    stop_button = ttk.Button(controls, text="종료", command=stop, state="disabled")
    local_button = ttk.Button(controls, text="로컬 화자 검토", state="disabled",
                              command=lambda: review_port and webbrowser.open(f"http://{LOOPBACK}:{review_port}/"))
    for control in (start_button, stop_button, local_button):
        control.pack(side="left", padx=(0, 6))
    window.protocol("WM_DELETE_WINDOW", close)
    if smoke:
        window.update_idletasks()
        assert start_button.instate(["!disabled"]) and stop_button.instate(["disabled"])
        window.destroy()
        return
    window.after(150, tick)
    window.mainloop()
