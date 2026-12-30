<div align="center">

<img src="assets/dispatch-banner.jpg" alt="Dispatch — You talk. We dispatch. 관제탑이 회의의 말을 모아 종이비행기로 담당자에게 할 일을 전하는 그림" width="100%">

<h3>회의에서 나온 말을, 담당자의 할 일로 보냅니다.</h3>

관제탑이 회의를 듣고 할 일을 정리하면, 사람이 이륙을 승인하고, 종이비행기가 담당자에게 전합니다.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-15275E?style=flat-square)
![Slack](https://img.shields.io/badge/Slack-4A154B?style=flat-square)
![Notion](https://img.shields.io/badge/Notion-000000?style=flat-square&logo=notion&logoColor=white)
![Google Calendar](https://img.shields.io/badge/Google_Calendar-4285F4?style=flat-square&logo=googlecalendar&logoColor=white)
![Langfuse](https://img.shields.io/badge/Langfuse-F28C5A?style=flat-square)

</div>

---

## 🗼 관제탑이 하는 일

**Dispatch**는 회의 녹음이나 전사본을 받아 AI가 할 일·결정·미결 사항을 정리하고, 사람이 승인하면 Notion·Google Calendar·Slack으로 담당자에게 전하는 업무 자동화 워크플로우입니다.

| | 기능 | 설명 |
|:---:|---|---|
| 🎧 | **듣고 정리하기** | 회의에서 할 일·결정·미결을 뽑고, 근거가 된 발언을 함께 남깁니다. |
| 🙋 | **사람이 승인하기** | AI 결과를 바로 등록하지 않습니다. 사람이 확인한 것만 내보냅니다. |
| ✈️ | **담당자에게 보내기** | 회의록과 할 일은 Notion, 일정은 Google Calendar, 알림은 Slack으로 보냅니다. |
| ↩️ | **안전하게 되돌리기** | 등록하다 실패하면 이미 만든 것을 되돌리고, 되돌리지 못한 것은 사람에게 알립니다. |

## 🛫 비행 경로

```mermaid
flowchart TD
    A["🎙️ 회의 녹음"] --> B["전사 · 화자 확인"]
    T["📄 회의 전사본"] --> C
    B --> C["🗼 관제탑 AI가 정리<br>할 일 · 결정 · 미결"]
    C --> D["형식 · 근거 검사"]
    D --> E(["🙋 사람이 확인하고 결정"])
    E -->|거절| X["등록하지 않고 종료"]
    E -->|승인| F["Notion · Calendar<br>등록"]
    F -->|성공| G["✈️ Slack으로<br>담당자에게 전달"]
    F -->|실패| R["↩️ 이미 등록한 것<br>되돌리기"]

    classDef sky fill:#DCEBFF,stroke:#4F8DF5,color:#15275E
    classDef tower fill:#15275E,stroke:#5B9CF5,color:#FFFFFF
    classDef human fill:#FFE3D1,stroke:#F28C5A,color:#15275E
    classDef stop fill:#EEF1F6,stroke:#8A94A6,color:#15275E
    class A,T,B,D,F,G sky
    class C tower
    class E human
    class X,R stop
```

네 구현이 함께 따르는 큰 흐름입니다. 세부 순서와 지원 범위는 구현마다 다릅니다.

## 👩‍✈️ 크루

<table>
  <tr>
    <td align="center" width="220"><a href="https://github.com/aiagentohms"><img src="https://github.com/aiagentohms.png?size=200" width="120" alt="오명석"></a><br><b>오명석</b><br>리더<br><a href="https://github.com/aiagentohms">@aiagentohms</a></td>
    <td align="center" width="220"><a href="https://github.com/qwwe132"><img src="https://github.com/qwwe132.png?size=200" width="120" alt="정현구"></a><br><b>정현구</b><br>부리더<br><a href="https://github.com/qwwe132">@qwwe132</a></td>
    <td align="center" width="220"><a href="https://github.com/growthandy"><img src="https://github.com/growthandy.png?size=200" width="120" alt="이영민"></a><br><b>이영민</b><br>발표<br><a href="https://github.com/growthandy">@growthandy</a></td>
    <td align="center" width="220"><a href="https://github.com/Jeong-Hong"><img src="https://github.com/Jeong-Hong.png?size=200" width="120" alt="홍정기"></a><br><b>홍정기</b><br>서기<br><a href="https://github.com/Jeong-Hong">@Jeong-Hong</a></td>
  </tr>
</table>

## ✈️ 네 대의 비행기

네 명이 **각자 처음부터 끝까지** 만들고, 같은 평가셋으로 비교한 뒤 장점을 모아 최종본을 완성합니다.

<table>
  <tr>
    <th width="70"></th>
    <th width="205"><a href="members/myeongseok/README.md">오명석</a></th>
    <th width="205"><a href="members/hyeongu/README.md">정현구</a></th>
    <th width="205"><a href="members/youngmin/README.md">이영민</a></th>
    <th width="205"><a href="members/jeonggi/README.md">홍정기</a></th>
  </tr>
  <tr>
    <th nowrap>입력</th>
    <td>Slack · Drive 폴더</td>
    <td>Slack 명령어</td>
    <td>Slack</td>
    <td>Slack · 로컬 화면</td>
  </tr>
  <tr>
    <th nowrap>전사</th>
    <td>로컬 모델</td>
    <td>로컬 모델</td>
    <td>리턴제로 API</td>
    <td>로컬 모델</td>
  </tr>
  <tr>
    <th nowrap>추출</th>
    <td>gpt-6-luna</td>
    <td>gpt-6-luna</td>
    <td>gpt-6-luna</td>
    <td>로컬 Gemma 4 31B</td>
  </tr>
  <tr>
    <th nowrap>흐름</th>
    <td>LangGraph</td>
    <td>LangGraph</td>
    <td>LangGraph</td>
    <td>직접 구현</td>
  </tr>
  <tr>
    <th nowrap>저장</th>
    <td>SQLite</td>
    <td>PostgreSQL</td>
    <td>SQLite</td>
    <td>SQLite</td>
  </tr>
  <tr>
    <th nowrap>특징</th>
    <td>항목마다 수정·보류·제외한 뒤 최종 승인</td>
    <td>같은 프로젝트의 이전 회의 업무를 이어받음</td>
    <td>등록한 뒤에도 완료 체크·담당자 변경·다시 알리기</td>
    <td>전사와 추출을 모두 내 PC의 모델로 처리</td>
  </tr>
</table>

설치와 실행 방법은 구현마다 다릅니다. 표의 이름을 누르면 각자의 안내로 이동합니다.

## 🧭 같은 항로로 시험 비행

직접 만든 [평가셋 1.1](shared/eval-set/README.md)의 가상 회의로 네 구현을 같은 조건에서 비교합니다.

- **최종용 회의 11개**: 1분짜리 현황 공유부터 1시간 회의까지. 말 바꾸기, 모호한 약속, 비슷한 이름, 소음, 말 겹침을 담았습니다.
- **3번씩 반복**: 같은 회의도 매번 결과가 달라질 수 있어 세 번 돌리고 모두 남깁니다.
- **완전 정답 기준**: 할 일·담당자·기한이 모두 맞아야 정답입니다.
- **공정한 규칙**: 프롬프트는 연습용 회의 3개로만 고치고, 채점은 두 사람이 따로 합니다.

> 채점 결과는 두 사람의 판정이 끝나면 이곳에 싣습니다.

## 📂 저장소 지도

| 찾는 것 | 위치 |
|---|---|
| 네 명의 워크플로우 | [`members/`](members) |
| 평가 결과 파일 | [`results/`](results) |
| 시험 회의와 채점 기준 | [`shared/eval-set/`](shared/eval-set/README.md) |
| 결과 형식과 검사 도구 | [`shared/`](shared) |
| 브랜치·결과 파일·상태 이름 규칙 | [`CONVENTION.md`](CONVENTION.md) |
| 팀원으로 작업을 시작하는 방법 | [`CONTRIBUTING.md`](CONTRIBUTING.md) |
| AI 코딩 도구가 지킬 규칙 | [`AGENTS.md`](AGENTS.md) |

---

<div align="center">

<img src="assets/dispatch-icon.png" alt="종이비행기가 날아가는 D 모양의 Dispatch 로고" width="110">

**흩어진 회의의 말을, 놓치지 않는 할 일로.**

</div>
