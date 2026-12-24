"""실험: 다른 회의에서 같은 사람의 목소리를 알아보는지 잰다. 제품 코드가 아니다.

    split <녹음 폴더> <작업 폴더>   화자를 나누고, 이름을 적는 names.html을 만든다 (GPU)
    score <작업 폴더>              names.json을 읽어 모델마다 점수를 낸다
    clean <작업 폴더>              이 스크립트가 만든 파일을 지운다

목소리 특징은 메모리에서만 쓰고 파일로 남기지 않는다. score는 이름과 회의 내용을 출력하지 않는다.
"""

import base64
import hashlib
import io
import json
import subprocess
import sys
import wave
from itertools import permutations
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine  # noqa: E402
import torch  # noqa: E402
from voices import LEAST, alone_parts, average, cut, load_embedder, total  # noqa: E402
from voices import pick_chunks as chunks  # noqa: E402

RATE = engine.RATE
MADE = ["turns.json", "names.html", "names.json"]
CACHE = Path.home() / ".cache" / "voice-test"
REPO = ("https://github.com/PalabraAI/redimnet2.git", "c5bbe0b76e37df698c403f8844e41304ceab6307")
REDIMNET = (
    "https://github.com/PalabraAI/redimnet2/releases/download/v1.0.0/b6-vb2+vox2_v0-lm.pt",
    "e0a7d340a92f798720d1208949aa6a6bd0cddcb0ba7d4cec33596a17a484e6a2",
)

Voice = tuple[int, str]  # 녹음 번호, 사람


# 화자 나누기


def split(source: Path, work: Path) -> None:
    files = sorted(p for p in source.iterdir() if p.suffix.lower() in {".wav", ".m4a", ".mp3"})
    if len(files) < 2:
        raise SystemExit("녹음이 2개 이상 필요합니다.")

    work.mkdir(parents=True, exist_ok=True)
    find_turns = load_diarizer()
    meetings = []
    for number, file in enumerate(files, 1):
        audio = np.asarray(engine.read_audio(file))
        turns = [
            {"start": float(t["Start"]), "end": float(t["End"]), "speaker": int(t["Speaker"])}
            for t in find_turns(audio)
        ]
        torch.cuda.empty_cache()
        meetings.append({"file": str(file.resolve()), "turns": turns})
        alone = {s: total(alone_parts(turns, s)) for s in speakers(turns)}
        print(f"녹음 {number}: {len(audio) / RATE / 60:.0f}분, 화자 {len(alone)}명,",
              "혼자 말한 시간(초)", [round(v) for v in alone.values()])  # fmt: skip

    (work / "turns.json").write_text(json.dumps(meetings, ensure_ascii=False), encoding="utf-8")
    (work / "names.html").write_text(names_page(meetings), encoding="utf-8")
    print("이름 적는 화면:", (work / "names.html").resolve())


def load_diarizer() -> Any:
    """전사 서버와 같은 화자 분리 모델만 올린다."""
    path = engine.folder(engine.DIARIZATION)
    diarizer = engine.Engine.__new__(engine.Engine)  # 전사 모델은 올리지 않는다
    diarizer.diar_reader = engine.AutoProcessor.from_pretrained(path)
    diarizer.diar = engine.AutoModelForAudioFrameClassification.from_pretrained(
        path, device_map="cuda"
    )

    return torch.inference_mode()(diarizer.find_turns)


def speakers(turns: list[dict]) -> list[int]:
    return sorted({t["speaker"] for t in turns})


def names_page(meetings: list[dict]) -> str:
    rows = []
    for number, meeting in enumerate(meetings, 1):
        audio = np.asarray(engine.read_audio(Path(meeting["file"])))
        rows.append(f"<h2>녹음 {number}</h2>")
        for speaker in speakers(meeting["turns"]):
            parts = chunks(meeting["turns"], speaker)
            clips = [parts[i] for i in sorted({0, len(parts) // 2, len(parts) - 1})] if parts else []
            sounds = "".join(
                f'<audio controls src="data:audio/wav;base64,{encode(cut(audio, part))}"></audio>'
                for part in clips
            )
            rows.append(
                f'<div><b>화자 {speaker + 1}</b> <input data-key="{number}:{speaker}" list="people">'
                f"{sounds or ' 들려줄 만큼 길게 말한 곳이 없습니다. 비워 두세요.'}</div>"
            )

    return PAGE.replace("ROWS", "\n".join(rows))


def encode(clip: np.ndarray) -> str:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes((np.clip(clip, -1, 1) * 32767).astype(np.int16).tobytes())

    return base64.b64encode(buffer.getvalue()).decode()


PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8"><title>화자 이름 적기</title>
<style>body{font:16px/1.6 'Malgun Gothic',sans-serif;max-width:760px;margin:24px auto;padding:0 16px}
div{border-top:1px solid #ddd;padding:12px 0}audio{display:block;width:100%;height:36px;margin:6px 0}
input,button{font:inherit;padding:6px 10px}</style>
<h1>화자 이름 적기</h1>
<p>들어 보고 누구인지 적어 주세요. <b>같은 사람은 모든 녹음에서 똑같이</b> 적습니다.
한 화자에서 여러 사람 목소리가 들리면 <b>섞임</b>, 누구인지 모르면 비워 둡니다.</p>
<datalist id="people"></datalist>
ROWS
<p><button id="save">names.json 저장</button> <span id="note"></span></p>
<script>
const inputs=[...document.querySelectorAll('input')], people=document.getElementById('people');
const fill=()=>{people.replaceChildren(...[...new Set(['섞임',...inputs.map(i=>i.value.trim())])]
  .filter(Boolean).map(v=>Object.assign(document.createElement('option'),{value:v})))};
inputs.forEach(i=>i.addEventListener('change',fill)); fill();
document.getElementById('save').onclick=()=>{
  const names=Object.fromEntries(inputs.map(i=>[i.dataset.key,i.value.trim()]));
  const link=document.createElement('a');
  link.href=URL.createObjectURL(new Blob([JSON.stringify(names)],{type:'application/json'}));
  link.download='names.json'; link.click();
  document.getElementById('note').textContent='내려받은 names.json을 작업 폴더로 옮기세요.';
};
</script></html>"""


# 목소리 특징


def download(source: tuple[str, str], name: str) -> Path:
    """정해 둔 파일과 같을 때만 쓴다."""
    path = CACHE / name
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        torch.hub.download_url_to_file(source[0], str(path), hash_prefix=source[1], progress=False)
    if hashlib.sha256(path.read_bytes()).hexdigest() != source[1]:
        raise SystemExit(f"{path}의 내용이 예상과 다릅니다. 지우고 다시 받아 주세요.")

    return path


def load_redimnet() -> Any:
    code = CACHE / "redimnet2"
    if not code.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", REPO[0], str(code)], check=True, timeout=120)
    subprocess.run(["git", "-C", str(code), "checkout", "-q", REPO[1]], check=True, timeout=30)
    sys.path.insert(0, str(code))
    from redimnet2.redimnet2 import ReDimNet2Wrap  # type: ignore[import-not-found]

    device = "cuda" if torch.cuda.is_available() else "cpu"
    saved = torch.load(download(REDIMNET, "redimnet2-b6.pt"), map_location="cpu", weights_only=True)
    model = ReDimNet2Wrap(**saved["model_config"])
    model.load_state_dict(saved["state_dict"])
    model.eval().to(device)

    def embed(clip: np.ndarray) -> np.ndarray:
        with torch.inference_mode():
            return model(torch.from_numpy(clip)[None].to(device))[0].float().cpu().numpy()

    return embed


MODELS = {"ReDimNet2 B6": load_redimnet, "WeSpeaker ResNet34": load_embedder}


# 채점


def score(work: Path) -> None:
    meetings = json.loads((work / "turns.json").read_text(encoding="utf-8"))
    names = json.loads((work / "names.json").read_text(encoding="utf-8-sig"))
    clips: dict[Voice, list[np.ndarray]] = {}
    left_out = {"섞임": 0, "이름 없음": 0, "말이 짧음": 0}

    for number, meeting in enumerate(meetings, 1):
        audio = np.asarray(engine.read_audio(Path(meeting["file"])))
        for speaker in speakers(meeting["turns"]):
            name = names.get(f"{number}:{speaker}", "").strip()
            parts = chunks(meeting["turns"], speaker)
            if not name or name == "섞임":
                left_out[name or "이름 없음"] += 1
            elif total(parts) < LEAST:
                left_out["말이 짧음"] += 1
            else:
                clips.setdefault((number, name), []).extend(cut(audio, p) for p in parts)

    people = {name for _, name in clips}
    print(f"녹음 {len(meetings)}개, 사람 {len(people)}명, 비교할 목소리 {len(clips)}개, 뺀 화자 {left_out}")
    for title, load in MODELS.items():
        embed = load()
        voices = {
            voice: average([embed(c) for c in found])
            for voice, found in clips.items()
        }
        report(title, voices)


def report(title: str, voices: dict[Voice, np.ndarray]) -> None:
    pairs = [
        (a, b, float(voices[a] @ voices[b])) for a in voices for b in voices if a[0] < b[0]
    ]
    same = [s for a, b, s in pairs if a[1] == b[1]]
    different = [s for a, b, s in pairs if a[1] != b[1]]
    print(f"\n[{title}]")
    if not same or not different:
        print("  여러 녹음에 나온 사람이 없어 잴 수 없습니다.")
        return

    print(f"  다른 녹음의 같은 사람 {len(same)}쌍: 가장 낮음 {min(same):.2f}, 평균 {np.mean(same):.2f}")
    print(f"  다른 녹음의 다른 사람 {len(different)}쌍: 가장 높음 {max(different):.2f}, 평균 {np.mean(different):.2f}")

    result = {"맞힘": 0, "틀린 이름": 0, "모름": 0}
    stranger = {"모름": 0, "틀린 이름": 0}
    skipped = 0
    for known, heard in permutations(sorted({number for number, _ in voices}), 2):
        limit = threshold(pairs, heard)
        if limit is None:
            skipped += 1
            continue
        memory = {name: v for (number, name), v in voices.items() if number == known}
        for (number, name), voice in voices.items():
            if number != heard:
                continue
            if name in memory:
                answer = recognize(voice, memory, limit)
                result["모름" if answer is None else "맞힘" if answer == name else "틀린 이름"] += 1
            others = {n: v for n, v in memory.items() if n != name}
            if others:
                answer = recognize(voice, others, limit)
                stranger["모름" if answer is None else "틀린 이름"] += 1

    tried = sum(result.values())
    if not tried:
        print("  녹음이 모자라 기준값을 정할 수 없습니다. 3개 이상 필요합니다.")
        return
    wrong = result["틀린 이름"] + stranger["틀린 이름"]
    hit = result["맞힘"] / tried
    print(f"  기억한 사람 {tried}번: {result}")
    print(f"  기억하지 않은 사람 {sum(stranger.values())}번: {stranger}")
    if skipped:
        print(f"  기준값을 정하지 못해 뺀 녹음 조합 {skipped}개")
    print(f"  맞힌 비율 {hit:.0%}, 틀린 이름 {wrong}번 →", "통과" if not wrong and hit >= 0.8 else "통과 못 함")


def threshold(pairs: list[tuple[Voice, Voice, float]], heard: int) -> float | None:
    """시험하는 녹음을 뺀 나머지로 기준값을 정한다. 같은 사람과 다른 사람 점수의 가운데다."""
    rest = [(a[1] == b[1], s) for a, b, s in pairs if heard not in (a[0], b[0])]
    same = [s for is_same, s in rest if is_same]
    different = [s for is_same, s in rest if not is_same]

    return (min(same) + max(different)) / 2 if same and different else None


def recognize(voice: np.ndarray, memory: dict[str, np.ndarray], limit: float) -> str | None:
    name = max(memory, key=lambda n: float(voice @ memory[n]))

    return name if float(voice @ memory[name]) >= limit else None


def clean(work: Path) -> None:
    for name in MADE:
        (work / name).unlink(missing_ok=True)
    print("지웠습니다:", ", ".join(MADE))


if __name__ == "__main__":
    commands = {"split": (split, 2), "score": (score, 1), "clean": (clean, 1)}
    run, count = commands.get(sys.argv[1] if len(sys.argv) > 1 else "", (None, 0))
    if run is None or len(sys.argv) != count + 2:
        raise SystemExit(__doc__)
    run(*map(Path, sys.argv[2:]))
