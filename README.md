# cmux-claude-relay

Discord에서 OpenClaw 비서에게 "이 PRD로 만들어 줘"라고 말하면, Mac의 cmux 전용 tmux 세션에서 Claude Code가 개발을 하고, 질문과 최종 결과만 다시 Discord로 돌아오게 하는 **로컬 중계 프로그램**입니다.

> **English summary.** A local relay (Python, standard library only) that lets a project owner start and steer Claude Code development sessions from Discord through an OpenClaw agent. Each task runs in its own cmux `local-tmux` session after an explicit, re-verified approval message. The relay watches Claude Code through hooks, forwards only questions and final results back to the originating Discord channel, judges results from evidence it collects itself (test runs, exit codes, changed files), and supports follow-up instructions, hand-over to manual control, stop, cleanup, non-interactive runs, a start queue and crash/reboot recovery. The user interface and documentation are in Korean.

- 운영 환경: macOS 한 대(예: 집이나 연구실의 Mac mini)
- 언어: 코드 주석은 영어, 사용자 문구와 문서는 한국어
- 외부 패키지: 없음 (파이썬 표준 라이브러리만)

---

## 목차

1. [무엇을 하나](#1-무엇을-하나)
2. [주요 기능](#2-주요-기능)
3. [구성](#3-구성)
4. [요구 사항](#4-요구-사항)
5. [설치](#5-설치)
6. [사용법: Discord에서](#6-사용법-discord에서)
7. [사용법: Mac에서 직접](#7-사용법-mac에서-직접)
8. [작업 세션 안에서 일어나는 일](#8-작업-세션-안에서-일어나는-일)
9. [결과 판정 규칙](#9-결과-판정-규칙)
10. [안전 장치와 한계](#10-안전-장치와-한계)
11. [상태 폴더](#11-상태-폴더)
12. [요청·이벤트 계약 요약](#12-요청이벤트-계약-요약)
13. [시험](#13-시험)
14. [문제 해결](#14-문제-해결)
15. [문서 안내](#15-문서-안내)
16. [현재 상태와 알려진 한계](#16-현재-상태와-알려진-한계)
17. [라이선스](#17-라이선스)

---

## 1. 무엇을 하나

문서에 나오는 역할은 셋입니다.

| 역할 | 문서에서 부르는 이름 | 하는 일 |
|---|---|---|
| 프로젝트 주인 | 교수님 | Discord에서 개발을 지시하고, 시작을 승인하고, 질문에 답한다. 중계 설정의 `professor_discord_id`가 이 사람이다. |
| OpenClaw 비서 | Chris (OpenClaw 에이전트 `main`) | 교수님 말을 요청 JSON으로 바꿔 `relayctl`로 중계에 보내고, 중계가 보낸 질문·결과를 Discord에 정리해 올린다. |
| 중계 | relayd | 작업마다 tmux 세션을 만들고 Claude Code를 띄우고, 입력을 넣고, 훅으로 상태를 지켜보고, 결과를 판정한다. |

흐름은 이렇습니다.

1. 교수님이 Discord에서 "`~/Projects/foo/docs/PRD.md`로 만들어 줘"라고 말한다.
2. Chris가 PRD를 읽고 시작 폴더를 하나 추천해 중계에 **제안**(`propose`)을 보낸다. 중계는 작업 번호(`DEV-0001`)를 매기고 PRD 해시와 폴더를 검사한다. **아직 세션은 만들지 않는다.**
3. Chris가 승인 대기 글을 올리고, 교수님이 "DEV-0001 승인"이라고 답한다.
4. Chris가 그 메시지 ID로 **시작**(`start`)을 보낸다. 중계는 OpenClaw 게이트웨이로 그 메시지를 **직접 다시 읽어** 작성자·채널·수정 여부·문구·유효 시간을 확인한 뒤에만 세션 `relay-DEV-0001`을 만든다.
5. Claude Code가 PRD를 구현한다. 묻고 싶은 것이 생기면 `## 질문`으로 멈추고, 끝나면 `## 최종 보고`를 쓴다.
6. 중계는 훅으로 이를 알아채고, 원래 Discord 채널의 Chris 대화에 이벤트를 넣는다. Chris가 질문이나 최종 결과를 정리해 게시한다. 실행 명령, diff, 터미널 출력은 올리지 않는다.
7. 교수님은 Discord에서 답하거나 후속 지시를 하고, 원하면 언제든 cmux나 SSH로 세션에 직접 들어가 조작할 수 있다.

## 2. 주요 기능

- **승인 뒤에만 실행:** 시작과 세션 정리는 교수님이 실제로 쓴 Discord 메시지를 중계가 게이트웨이로 다시 읽어 확인한다(작성자, 원 채널, 수정 안 됨, 24시간 안, 작업 번호, 경로 하나, 승인 표현과 거부 표현). 승인은 (작업 번호, 실제 경로, PRD 해시, 모드)에 묶여 있어 승인 뒤 PRD나 폴더가 바뀌면 시작하지 않는다.
- **작업마다 전용 세션:** cmux `local-tmux` 세션 `relay-DEV-####` 하나에 Claude Code 하나. cmux 탭이나 일반 tmux(SSH 포함)로 언제든 들어가 볼 수 있다.
- **질문 전달과 답변:** Claude 질문은 `DEV-0001-Q1` 같은 번호가 붙어 Discord에 올라오고, 답은 중계가 세션 입력창에 넣는다. PRD에 답이 명시된 단순한 질문만 Chris가 PRD를 근거로 직접 답할 수 있다(연속 3회 상한).
- **증거로 판정하는 최종 결과:** 중계가 직접 모은 시험 실행 기록, 종료 코드, 바뀐 파일 수로 성공·부분 완료·실패의 상한을 정하고, Claude 자신의 보고보다 높게 올리지 않는다. 둘이 다르면 차이를 함께 알린다.
- **후속 지시:** 끝난 작업에 Discord에서 새 지시를 하면 같은 세션, 같은 Claude 대화에 이어서 넣는다.
- **직접 조작:** "직접 할게"라고 하거나, 교수님이 세션에 직접 입력하면 중계가 알아서 입력을 멈춘다. "다시 맡아"라고 하면 현재 단계(질문 중, 작업 중, 완료 등)를 파악해 알려 준다.
- **중지·정리:** 중지는 어느 채널에서든 받는다(현재 턴만 멈추고 세션은 남김). 세션은 자동으로 닫지 않고, 정리 요청이 있어야 닫는다.
- **비대화형 모드:** 중간 질문 없이 끝까지 진행하고 결과만 받는 `claude -p` 실행. 끝난 뒤 같은 Claude 대화를 대화형으로 이어 열 수 있다.
- **동시 작업과 대기열:** 동시 작업 상한(기본 3)을 넘은 승인 작업은 대기열에 들어가고, 자리가 나면 승인·PRD·폴더를 다시 확인한 뒤 자동 시작한다. 같은 저장소의 작업이 겹치면 막고 별도 작업 사본(git worktree)을 권한다.
- **복구:** 중계를 다시 켜면 기록과 실제 세션을 대조해 이어 간다. 꺼진 동안의 훅 기록도 읽고, 끊긴 이벤트 전달은 다시 시도하되 이미 해결된 질문은 보내지 않는다. Mac 재부팅을 알아채고 사라진 작업을 "확인 필요"로 알리며, 아무것도 자동으로 다시 실행하지 않는다.
- **감사 기록:** 모든 요청·응답·상태 변경·거부를 JSON Lines로 남긴다(20MB마다 새 파일).

## 3. 구성

```mermaid
flowchart LR
  P[교수님<br/>Discord] <--> C[OpenClaw 비서 Chris<br/>agent main]
  C -- "relayctl request<br/>(요청 JSON)" --> R[relayd<br/>Unix 소켓]
  R -- "cmux local-tmux start" --> S[relay-DEV-0001<br/>tmux 세션]
  S --> L[고정 런처] --> CC[Claude Code]
  CC -- "훅(작업별 settings.json)" --> E[(events.jsonl)]
  E --> R
  R -- "openclaw agent --deliver<br/>(질문·결과 이벤트)" --> C
  R -- "openclaw message read<br/>(승인 메시지 재확인)" --> G[OpenClaw 게이트웨이]
  P -. "cmux / SSH로 직접 접속" .-> S
```

| 구성 요소 | 위치 | 하는 일 |
|---|---|---|
| `relayd` | `bin/relayd` → `cmux_relay/server.py` | 중계 서버. 사용자 전용 Unix 소켓으로 요청을 받고, 2초마다 훅 기록을 읽어 상태를 바꾸고(대기열 시작 포함), 3초마다 이벤트를 Chris에게 보낸다. |
| `relayctl` | `bin/relayctl` → `cmux_relay/cli.py` | Chris가 부르는 유일한 명령. 교수님의 로컬 조회·조작 명령이기도 하다. |
| 요청 처리 | `cmux_relay/handlers.py` | 제안·시작·지시·답변·전환·중지·정리 등 모든 요청과 상태 모델, 대기열, 복구. |
| 런처 | `cmux_relay/launcher.py` | tmux 세션 안에서 Claude Code를 셸 없이 띄우고, 종료 코드를 기록한 뒤 창에 남는다. |
| 훅 | `cmux_relay/hook.py` | Claude Code 훅 입력을 작업별 `events.jsonl`에 한 줄로 남긴다. 절대 Claude를 막지 않는다. |
| 화면 읽기 | `cmux_relay/screen.py` | 입력 전 tmux 화면을 읽어 Claude가 작업 중인지, 입력창에 쓰다 만 글이나 대화상자가 있는지 본다. |
| 증거 판정 | `cmux_relay/evidence.py` | 시험·빌드 명령을 셸 문법대로 찾아(heredoc 본문, 따옴표 안 글 제외) 결과 판정 상한을 정한다. |
| 이벤트 전달 | `cmux_relay/notify.py` | `openclaw agent --deliver`로 원 채널의 Chris 대화에 이벤트 턴을 넣는다. |
| 장부 | `cmux_relay/ledger.py` | SQLite 작업 장부, 요청 멱등 기록, 이벤트, 감사 기록. |
| Chris 스킬 | `openclaw-skill/cmux-dev-relay/SKILL.md` | OpenClaw 에이전트에 넣는 스킬(템플릿). |
| Chris 안내서 | `docs/chris-guide.md` | Chris가 매번 읽고 따르는 요청별 절차, 오류 대응, 이벤트 게시 형식. |

## 4. 요구 사항

| 항목 | 시험한 버전 | 비고 |
|---|---|---|
| macOS | 27.0 | Mac 한 대에서 중계, cmux, OpenClaw 게이트웨이가 같은 사용자로 돈다. |
| Python | 3.14 (3.10 이상) | 표준 라이브러리만 쓴다. |
| cmux | 0.65.2 | `cmux local-tmux` 기능을 쓴다. 실행 파일이 PATH에 없으면 `/Applications/cmux.app/Contents/Resources/bin/cmux`를 찾는다. |
| tmux | 3.8 | cmux가 관리하는 별도 tmux 서버(`~/.cmux/local-tmux/server.sock`)를 쓴다. |
| Claude Code | 2.1.332 | 로그인된 `claude`. 훅, `--settings`, `--session-id`, `-p`, `--resume`을 쓴다. |
| OpenClaw | 2026.11.7 | Discord 채널이 연결된 에이전트(기본 `main`)와 게이트웨이. `openclaw message read`, `openclaw agent --deliver`를 쓴다. |

전제:
- Claude Code가 그 Mac에서 이미 쓰이고 있고, 쓰려는 작업 폴더에서 정상 동작한다(권한 설정은 교수님의 기존 설정을 따른다, [§10](#10-안전-장치와-한계)).
- OpenClaw 비서가 Discord 채널에서 교수님 메시지에 반응하고, exec 도구로 로컬 명령을 실행할 수 있다.

## 5. 설치

### 5.1 내려받기

```bash
git clone https://github.com/pilwonhur/cmux-claude-relay.git
cd cmux-claude-relay
```

이하 이 폴더를 `<RELAY_DIR>`라고 부릅니다. 문서 곳곳의 `<RELAY_DIR>`, `<OPENCLAW_WORKSPACE>`, `<CHANNEL_ID>` 같은 꺾쇠 표기는 여러분 환경의 값으로 바꿔 읽으면 됩니다.

### 5.2 초기화

교수님(프로젝트 주인)의 Discord 사용자 ID가 필요합니다. Discord 설정 → 고급 → 개발자 모드를 켠 뒤 자기 프로필을 우클릭해 "사용자 ID 복사"로 얻습니다.

```bash
./bin/relayd init --professor-id <교수님 Discord 사용자 ID>
```

상태 폴더 `~/.local/state/cmux-claude-relay/`(0700)가 생기고, 그 안에 호출 토큰 `token`(0600)과 설정 `config.json`이 만들어집니다. 다시 실행해도 토큰은 바뀌지 않습니다. 상태 폴더 위치는 환경 변수 `CMUX_RELAY_STATE_DIR`로 바꿀 수 있습니다.

### 5.3 설정 (`config.json`)

`config.json`에는 기본값과 다른 것만 적습니다. 기본값은 `cmux_relay/config.py`의 `DEFAULTS`에 있습니다. 바꾼 뒤에는 relayd를 다시 켜야 합니다.

| 키 | 기본값 | 뜻 |
|---|---|---|
| `professor_discord_id` | (필수) | 승인·지시·답변을 인정할 Discord 사용자 ID |
| `openclaw_agent` / `openclaw_account` | `"main"` / `"main"` | 이벤트를 넣을 OpenClaw 에이전트와 Discord 계정 |
| `max_active_tasks` | `3` | 동시 작업 상한. 넘으면 대기열 |
| `approval_ttl_hours` | `24` | 제안 뒤 승인이 유효한 시간 |
| `session_prefix` | `"relay-"` | 작업 세션 이름 앞부분 (`relay-DEV-0001`) |
| `stall_minutes` | `30` | 진행 기록이 이만큼 없으면 "확인 필요" 알림 |
| `max_auto_answers` | `3` | Chris가 PRD 근거로 연속 자동 답변할 수 있는 횟수 |
| `stale_session_days` | `7` | 끝난 세션이 이만큼 쓰이지 않으면 한 번 알림(닫지 않음). `0`이면 끔 |
| `noninteractive_permission_mode` | `null` | 비대화형(`claude -p`)에 넘길 권한 모드. `null`, `"auto"`, `"acceptEdits"`만 허용. [§10](#10-안전-장치와-한계) 참고 |
| `disallowed_tools` | `["Bash(tmux *)", "Bash(cmux *)", "AskUserQuestion"]` | 작업 세션의 Claude에 금지할 도구(좁히기만 함) |
| `require_gateway_ancestor` | `true` | Discord에서 온 요청은 호출 프로세스 조상에 OpenClaw 게이트웨이가 있어야 받음 |
| `gateway_cmd_pattern` | `"openclaw/dist/index.js gateway"` | 게이트웨이 프로세스를 알아보는 명령줄 조각 |
| `require_chris_workspace` / `chris_workspace` | `true` / `~/.openclaw/workspace` | Discord에서 온 요청은 이 폴더 안에서 실행된 호출만 받음(다른 비서 호출 거르기) |
| `verify_r2_source` | `true` | 지시·답변도 교수님 원문 메시지를 다시 읽어 작성자를 확인 |
| `deliver_events` | `true` | 질문·결과 이벤트를 Chris에게 보낼지 |
| `audit_max_bytes` | `20971520` | 감사 기록 파일을 넘기는 크기 |
| `cmux_bin`, `tmux_bin`, `claude_bin`, `openclaw_bin`, `python_bin` | 자동 | 실행 파일 위치를 직접 지정할 때 |

### 5.4 중계 실행

중계는 계속 떠 있어야 합니다. 창을 닫거나 SSH가 끊겨도 살아 있도록 tmux 창에서 실행하기를 권합니다.

```bash
tmux new -s cmux-relay            # 기본 tmux 서버에 중계용 세션
cd <RELAY_DIR>
./bin/relayd serve                # "relayd 0.3.0-p3 listening on …" 이 나오면 정상
```

다른 터미널에서 확인합니다.

```bash
./bin/relayctl ping               # {"ok": true, "result": {"relay": "cmux-claude-relay", "version": …}}
```

끄기는 그 창에서 `Ctrl-C`입니다. 중계를 꺼도 작업 세션의 Claude는 계속 돌고, 다시 켜면 기록과 실제 세션을 대조해 이어 갑니다. Mac을 재부팅한 뒤에는 중계를 다시 실행해야 합니다(자동 시작하지 않습니다).

### 5.5 OpenClaw 비서 연결

1. **스킬 설치.** 비서의 작업 폴더(기본 `~/.openclaw/workspace`)에 스킬을 넣습니다. 설치 스크립트가 템플릿의 경로를 이 저장소 위치로 채워 줍니다.

   ```bash
   ./openclaw-skill/install.sh                       # 기본 ~/.openclaw/workspace
   ./openclaw-skill/install.sh /path/to/workspace    # 다른 작업 폴더
   ```

   결과: `<OPENCLAW_WORKSPACE>/skills/cmux-dev-relay/SKILL.md`. 스킬은 비서의 새 대화(다음 턴)부터 적용됩니다. 작업 폴더를 기본값과 다르게 썼다면 `config.json`의 `chris_workspace`도 같은 값으로 바꿉니다.

2. **안내서.** 스킬은 비서에게 `<RELAY_DIR>/docs/chris-guide.md`를 매번 실제로 읽고 따르라고 지시합니다. 안내서의 `<RELAY_DIR>`, `<OPENCLAW_WORKSPACE>`가 무엇인지는 설치된 스킬에 적혀 있습니다.

3. **확인.** Discord에서 비서에게 "개발 중계 작업 목록 보여줘"라고 해 보세요. 비서가 `relayctl`로 `list` 요청을 보내 결과를 보여 주면 연결된 것입니다.

> 비서 이름 "Chris"와 에이전트 ID `main`은 이 프로젝트를 만든 환경의 이름입니다. 다른 에이전트를 쓰려면 `config.json`의 `openclaw_agent`, `openclaw_account`, `chris_workspace`를 바꾸세요. 안내서의 "Chris"는 그 에이전트를 가리킵니다.

## 6. 사용법: Discord에서

교수님이 비서에게 자연어로 말하면, 비서가 안내서대로 알맞은 요청을 보냅니다. 아래 표의 문구는 예시이고 꼭 그대로 쓸 필요는 없습니다. 다만 **시작 승인과 세션 정리는 중계가 메시지 원문을 직접 검사**하므로, 작업 번호와 분명한 승인 표현을 함께 쓰는 편이 안전합니다.

| 하고 싶은 일 | 교수님이 하는 말 (예) | 요청 | 등급 |
|---|---|---|---|
| 개발 시작 제안 | "`~/Projects/foo/docs/PRD.md`로 만들어 줘" | `propose` | R1 |
| 시작 승인 | "DEV-0001 승인" | `start` | R3 |
| 다른 폴더로 승인 | "DEV-0001 경로 /Users/me/Projects/foo-v2" | `start` | R3 |
| 제안·대기열 취소 | "DEV-0001 취소" | `cancel` | R1 |
| 상태 보기 | "DEV-0001 어떻게 돼 가?", "지금 상태" | `status` | R0 |
| 목록 | "개발 작업 목록" | `list` | R0 |
| 질문에 답 | "Q1 ②", "1번으로 해" | `answer` | R2 |
| 후속 지시 | "DEV-0001 README도 고쳐 줘" | `instruct` | R2 |
| 직접 조작 | "DEV-0001 직접 할게" | `takeover` | 안전 |
| 다시 맡기기 | "DEV-0001 다시 맡아" | `release` | R2 |
| 멈추기 | "DEV-0001 멈춰" | `stop` | 안전 |
| 세션 닫기 | "DEV-0001 세션 정리해" | `cleanup` | R3 |
| 비대화형 시작 | "이 PRD로 비대화형으로 만들어 줘" | `propose`(`mode: noninteractive`) | R1 |
| 대화형으로 이어 열기 | "DEV-0003 대화형으로 이어 열어" | `propose`(`continue_from`) | R1 |

등급: R0 조회, R1 제안(세션을 만들지 않음), R2 진행 중 작업에 입력(교수님 원문 메시지 확인), R3 실행·정리(승인 메시지 원문 검사), 안전(멈추는 방향, 즉시 처리).

### 6.1 시작하기

```
교수님: ~/Projects/lab-scheduler/docs/PRD.md 로 일정 API 고쳐 줘
Chris : [DEV-0001 승인 대기] 프로젝트: lab-scheduler
        PRD: …/docs/PRD.md (sha256 3f9a1c2e)
        모드: 대화형
        추천 시작 폴더: /Users/me/Projects/lab-scheduler
        이유: PRD가 이 저장소의 기존 API를 수정 대상으로 지정함. git 저장소, 브랜치 main, 커밋되지 않은 변경 없음.
        같은 저장소의 진행 작업: 없음
        tmux 세션(시작하면): relay-DEV-0001
        → "DEV-0001 승인" 또는 "DEV-0001 경로 <절대 경로>"로 답해 주세요.
교수님: DEV-0001 승인
Chris : [DEV-0001 시작] /Users/me/Projects/lab-scheduler 에서 대화형으로 시작했습니다.
        tmux 세션: relay-DEV-0001
        접속: cmux에서 `cmux local-tmux attach relay-DEV-0001` / tmux로 `tmux -S ~/.cmux/local-tmux/server.sock attach -t relay-DEV-0001`
```

- 제안 단계에서는 세션을 만들지 않습니다. 경로 검사(존재, 쓰기 권한, 홈·시스템 폴더 같은 넓은 경로 거부, git 상태)와 같은 저장소의 진행 작업을 알려 줍니다.
- 승인 문장에 경로가 둘 이상이거나("A 말고 B") "하지 마", "아직" 같은 표현이 섞이면 승인으로 보지 않습니다.
- 승인 뒤 PRD나 폴더가 바뀌었거나 24시간이 지났으면 시작하지 않고 바뀐 점을 알립니다.
- 다른 비서나 다른 사람이 쓴 "승인"은 승인이 아닙니다.

### 6.2 질문과 답변

Claude가 PRD로 정할 수 없는 것을 만나면 멈추고 묻습니다.

```
Chris : [DEV-0001-Q2 답변 필요] 분류: 선택 필요 (데이터 구조, PRD에 정해지지 않음)
        Claude 질문: 기존 users 테이블에 컬럼을 추가할까요, 새 테이블을 만들까요?
        ① 컬럼 추가: 마이그레이션 1건, 기존 데이터 유지
        ② 새 테이블: 조인 추가, 기존 코드 수정 적음
        tmux 세션: relay-DEV-0001
        → "Q2 ①"처럼 답해 주세요. 직접 하시려면 "DEV-0001 직접 할게".
교수님: Q2 ①
```

- 열린 질문이 하나뿐이면 번호 없이 답해도 됩니다.
- 이미 해결됐거나(교수님이 세션에서 직접 답한 경우 등) 무효가 된 질문에 늦게 온 답은 보내지 않습니다.
- PRD에 답이 해석 없이 명시돼 있고, 승인·선택이 필요 없고, 애매하지 않은 질문만 비서가 직접 답할 수 있습니다. 그런 경우 결과 보고에 "Chris가 PRD 근거로 처리한 질문 N건"이 붙습니다.
- Claude Code의 **권한 요청은 Discord에서 승인하지 않습니다.** "권한 요청 대기" 알림만 오고, 승인은 세션에 들어가서 직접 합니다.

### 6.3 최종 결과

```
Chris : [DEV-0001 부분 완료]
        변경: 일정 API에 시간대 변환 추가, 파일 6개
        최종 테스트: 통과 41 / 실패 1 (schedule.spec.ts 시간대 변환)
        생략한 검사: E2E 테스트 (PRD상 선택 항목)
        남은 결정: 시간대 기준 (KST 고정 / 사용자 설정)
        Claude 보고와의 차이: Claude는 "성공"이라고 했으나 중계가 확인한 마지막 시험 실행은 실패
        tmux 세션: relay-DEV-0001
```

판정 방법은 [§9](#9-결과-판정-규칙)에 있습니다. 한 회차(첫 지시 또는 후속 지시 하나)에 결과는 한 번만 올라옵니다.

### 6.4 후속 지시

끝난 작업(또는 다음 지시를 기다리는 작업)에 지시를 하면 같은 Claude 대화에 이어서 들어가고, 새 회차의 결과가 다시 올라옵니다.

- Claude가 아직 작업 중이면 받지 않습니다("작업 중입니다. 지금 바꾸려면 중지 후 다시 지시해 주세요").
- 열린 질문이 있으면 그 지시는 질문 답변으로 보내야 합니다.
- 입력창에 교수님이 쓰다 만 글이 있거나 대화상자가 떠 있으면 입력하지 않고 직접 조작으로 전환합니다.

### 6.5 직접 조작과 복귀

- "DEV-0001 직접 할게" → 중계는 그 세션에 입력하지 않습니다. 열린 질문은 무효가 됩니다.
- 교수님이 세션(cmux 탭이나 SSH)에 **직접 입력하면 중계가 알아서** 직접 조작으로 바꿉니다. 채널에 따로 올리지 않습니다.
- "DEV-0001 다시 맡아" → 중계가 화면과 기록을 다시 읽어 현재 단계를 알려 줍니다: 질문 중이면 질문으로, 일을 마쳤으면 최종 결과로, 작업 중이면 "끝나면 알려 드림"으로.
- 직접 조작 중에 거부된 지시는 복귀 뒤 자동으로 다시 보내지 않습니다. 필요하면 새로 말합니다.
- 직접 조작 전환·복귀, 지시, 답변, 정리는 **작업을 시작한 채널에서만** 받습니다. 다른 채널에서 말하면 원 채널 링크를 알려 줍니다.

### 6.6 중지

"DEV-0001 멈춰"는 **어느 채널에서든** 받습니다. Claude의 현재 턴만 멈추고(Esc), 세션과 대화는 남습니다. 다른 채널에서 요청하면 결과는 원 채널에 올라옵니다. 비대화형 작업은 실행 전체가 멈추고 실패로 끝납니다.

### 6.7 세션 정리

"DEV-0001 세션 정리해" → 중계가 그 메시지를 다시 읽어 확인한 뒤 tmux 세션을 닫습니다. 끝난 작업도 **자동으로 닫지 않습니다.** 열린 질문, 진행 중인 작업, 커밋되지 않은 변경이 있으면 항목을 보여 주고 새 메시지로 다시 확인받습니다("그래도 정리해"). 끝난 세션이 7일 넘게 쓰이지 않으면 한 번 알려 줍니다.

### 6.8 비대화형과 이어 열기

- "비대화형으로"라고 하면 Claude가 중간 질문 없이 가정을 세워 끝까지 진행하고 최종 결과만 보냅니다(`claude -p`). 진행 중에는 지시·답변·직접 조작을 받지 않고, 중지만 받습니다.
- 정해야 할 것이 나오면 Claude는 질문으로 끝내고, 결과는 "부분 완료 + 질문 요지"로 옵니다.
- 끝난 비대화형 작업은 "DEV-0003 대화형으로 이어 열어"로 같은 Claude 대화를 대화형 세션으로 엽니다(새 작업 번호, 새 승인, `claude --resume`). 열리면 앞 실행을 기억한 채 다음 지시를 기다립니다.
- 비대화형의 권한은 `noninteractive_permission_mode`에 달려 있습니다([§10](#10-안전-장치와-한계)).

### 6.9 대기열

동시 작업 상한을 넘은 승인 작업은 거부하지 않고 대기열에 넣습니다.

```
Chris : [DEV-0004 대기열] 동시 작업 상한(3)에 걸려 대기열 1번째입니다. 진행 중: DEV-0001, DEV-0002, DEV-0003
        차례가 되면 자동으로 시작하고 알려 드립니다. 취소하려면 "DEV-0004 취소".
```

자리가 나면 순서대로 승인 유효 시간, PRD 해시, 폴더를 다시 확인하고 시작합니다. 그사이 무언가 바뀌었거나 Mac이 재부팅됐으면 시작하지 않고 다시 승인을 받습니다.

## 7. 사용법: Mac에서 직접

`relayctl`의 로컬 명령은 Discord 승인 없이 되고 채널에 올라가지 않습니다(같은 사용자의 터미널에서만).

```bash
./bin/relayctl ping                       # 중계가 떠 있는지, 버전
./bin/relayctl list                       # 모든 작업: 번호, 상태, 모드, 세션 이름
./bin/relayctl status DEV-0001            # 상태, 입력 소유권, 대기 이유, 열린 질문, 마지막 결과 등
./bin/relayctl takeover DEV-0001          # 직접 조작으로 전환 (중계 입력 멈춤)
./bin/relayctl release DEV-0001           # 자동 조작 복귀
./bin/relayctl stop DEV-0001              # 현재 턴 중지 (비대화형이면 실행 중지)
./bin/relayctl cleanup DEV-0001           # 세션 닫기 (경고가 있으면 멈춤)
./bin/relayctl cleanup DEV-0001 --confirm # 경고를 확인하고 닫기
./bin/relayctl verify DEV-0001            # 바인딩 확인: 같은 pane, Claude 프로세스 수, 접속한 클라이언트
```

작업 세션 보기:

```bash
cmux local-tmux attach relay-DEV-0001                              # cmux 안에서
tmux -S ~/.cmux/local-tmux/server.sock attach -t relay-DEV-0001    # 일반 tmux (cmux 창, SSH 셸)
```

- 작업 세션은 cmux가 관리하는 **별도 tmux 서버**에 있어서 평소의 `tmux ls`, `tmux attach -t relay-DEV-0001`로는 보이지 않습니다. 위처럼 `-S` 소켓을 지정해야 합니다.
- tmux에서 빠져나올 때는 `Ctrl-b d`(분리)를 쓰세요. 세션은 남습니다.
- 세션에 직접 입력하면 그 작업은 직접 조작으로 바뀝니다. 끝나면 "다시 맡아"나 `relayctl release`.
- Claude Code가 끝나면 런처가 종료 코드를 기록하고 창에 남습니다(셸로 떨어지지 않음).

## 8. 작업 세션 안에서 일어나는 일

- 중계는 `cmux local-tmux start`에 **고정 런처 경로와 작업 번호만** 넘깁니다. 폴더 이름이나 지시 문구가 셸 명령줄에 들어가지 않습니다.
- 런처는 작업별 `launch.json`을 읽어 Claude Code를 셸 없이 실행합니다. 대화형은 `claude "<초기 지시>" --session-id <uuid> --settings <작업별 훅 설정> --disallowedTools …`, 비대화형은 `claude -p … --output-format json`(초기 지시는 표준 입력), 이어 열기는 `claude --resume <uuid>`입니다.
- 초기 지시(`cmux_relay/templates/initial_prompt.md`)는 Claude에게 다음을 요구합니다.
  - PRD(경로와 해시 앞 8자리가 적혀 있음)를 먼저 끝까지 읽고 그대로 구현한다. 작업 폴더 밖은 수정하지 않는다. push·배포·병합하지 않는다.
  - 요구사항 변경, 데이터 덮어쓰기·삭제, 외부 전송, 범위 확장, 비용이 드는 일은 하기 전에 멈추고 묻는다.
  - 정할 수 없는 것은 응답 끝에 `## 질문` 제목 아래 번호 선택지로 묻고 멈춘다(질문 대화상자 도구는 막혀 있음).
  - 끝나면 응답 맨 끝에 `## 최종 보고`(결과: 성공 | 부분 완료 | 실패, 변경 요약, 실행한 검사, 생략한 검사, 남은 결정)를 쓴다.
  - 시험과 검사는 실제로 실행하고, 실행하지 않은 것을 실행했다고 쓰지 않는다.
  - 비대화형이면 가정을 세워 진행하고 가정은 "남은 결정"에 적는다. 승인 PRD 원문이 지시에 함께 들어간다.
- 후속 지시와 답변은 `[중계 입력 IN-n · DEV-0001 후속 지시 · 출처: 교수님 Discord 메시지]` 머리말을 먼저 친 뒤 본문을 괄호 붙여넣기(bracketed paste)로 넣고 Enter를 보냅니다. 머리말이 먼저라 Discord 글이 `/` 명령이나 `!` 셸 모드로 해석되지 않습니다.
- 중계는 Claude가 받은 프롬프트(`UserPromptSubmit` 훅)를 자기가 보낸 입력과 비교합니다. 중계가 보내지 않은 프롬프트가 들어오면 교수님이 직접 입력한 것으로 보고 직접 조작으로 바꿉니다.
- 교수님의 전역 Claude Code 설정(CLAUDE.md, 전역 훅, 권한 규칙)은 작업 세션에도 그대로 적용됩니다.

## 9. 결과 판정 규칙

중계는 Claude의 말이 아니라 자기가 모은 증거로 판정 상한을 정하고, Claude 보고와 비교해 **낮은 쪽**을 결과로 합니다. 비서는 이보다 높게 보고하지 않습니다.

| 증거 | 판정 상한 |
|---|---|
| 시험·빌드 명령 계열마다 **마지막 실행**이 모두 통과 | 성공 |
| 어느 계열이든 마지막 실행이 실패 | 실패 |
| 시험·빌드 실행 기록이 없음 | 부분 완료 |
| 종료 코드는 0인데 출력에 실패가 있음(파이프나 `; echo`로 가려짐) | 부분 완료 |
| Claude 최종 보고에 결과 표기가 없거나 애매함 | 부분 완료 |
| (비대화형) 작업 기록(`worklog/`) 말고 권한 거부된 도구가 있음 | 부분 완료 |
| (비대화형) Claude가 질문으로 끝냄 | 부분 완료 |
| Claude Code 비정상 종료 | 실패 |

- 시험·빌드 명령: `pytest`, `python -m unittest`, `npm test`/`npm run build`, `cargo test`, `go test`, `make test`, `mvn test`, `gradle test`, `tsc`, `mypy`, `ruff check` 등. 여러 줄 명령도 셸처럼 나눠 보고, heredoc 본문, 따옴표 안의 글, 주석은 명령으로 세지 않습니다. 줄 사이의 `cd`도 따라갑니다.
- 작업 폴더 밖에서 돌린 시험(예: Claude가 임시 복사본을 일부러 망가뜨려 시험이 실패를 잡는지 확인한 실행)은 판정에 넣지 않습니다.
- 바뀐 파일 수: git 저장소면 시작 시점 커밋 대비, 아니면 작업 시작 뒤 수정 시각 기준입니다.
- 읽기·분석만 하는 작업은 시험 기록이 없으므로 상한이 부분 완료입니다.

## 10. 안전 장치와 한계

**하는 것**
- 실행 방향 요청(시작, 정리)은 교수님 메시지 원문을 게이트웨이로 다시 읽어 확인합니다. 지시·답변·복귀도 기본으로 원문 작성자를 확인합니다. 멈추는 방향 요청(중지, 직접 조작)은 즉시 받습니다.
- 같은 요청 ID(교수님 메시지 ID에서 만듦)가 다시 오면 저장된 결과를 돌려주고 세션이나 입력을 새로 만들지 않습니다.
- 작업은 시작한 채널에 묶입니다. 다른 채널에서 온 요청은 중지 말고는 받지 않습니다.
- 요청 통로는 사용자 전용 Unix 소켓(0600)과 토큰입니다. 네트워크 포트를 열지 않습니다.
- Discord에서 온 요청은 호출 프로세스의 조상에 OpenClaw 게이트웨이가 있고, 비서 작업 폴더에서 실행된 것만 받습니다. 작업 세션 안의 프로세스가 보낸 요청은 토큰이 있어도 거부합니다.
- 작업 세션의 Claude에는 `tmux`, `cmux` 명령과 질문 대화상자를 금지합니다(같은 tmux 서버의 다른 세션을 조작하지 못하게).
- 입력 전에 화면을 읽어, 교수님이 쓰다 만 글이나 열린 대화상자가 있으면 입력하지 않습니다. `cmux send/paste --force`를 쓰지 않습니다.
- 채널에는 최종 결과, 질문, 권한 대기·확인 필요 알림, 요청 응답만 올립니다. 실행 명령, diff, 터미널 출력, 파일 목록은 올리지 않습니다.

**권한 규칙**
- 중계는 Claude Code의 권한을 넓히지 않습니다. 대화형 세션은 교수님의 기존 설정과 권한 모드 그대로 돕니다. `--dangerously-skip-permissions`나 `--allowedTools` 추가는 하지 않고, `--disallowedTools`로 좁히기만 합니다.
- 중계와 비서는 Claude Code의 권한 요청에 답하지 않습니다.
- **예외: 비대화형.** `claude -p`는 대화형과 같은 설정에서도 `default` 권한 모드로 떠서, 파일 쓰기와 대부분의 셸 명령을 묻지 않고 거부합니다(실측). 그대로 두면 비대화형은 읽기·검토·분석만 할 수 있습니다. 대화형과 같은 권한으로 맞추려면 `config.json`에 `"noninteractive_permission_mode": "auto"`를 넣습니다(대화형 세션이 auto 모드로 도는 환경일 때). 이 값은 비대화형 실행에만 붙고, `auto`와 `acceptEdits` 말고는 받지 않습니다(`bypassPermissions` 등은 거부). auto 모드가 허용하지 않는 일은 묻지 않고 거부되며 결과에 거부 건수로 나옵니다.

**하지 않는 것 / 한계**
- 같은 사용자 권한으로 도는 악성 코드는 막지 못합니다. 그런 코드는 중계 없이도 `claude`를 직접 실행할 수 있으므로, 중계는 같은 사용자 경계를 넘는 보안을 약속하지 않습니다. 프로세스 조상·작업 폴더 확인은 잘못 들어온 호출을 막는 장치입니다.
- 작업 세션 안의 저장소 코드가 tmux 소켓을 직접 열면 다른 세션에 입력할 수 있습니다(같은 사용자). `tmux`/`cmux` 명령 금지는 Claude의 도구 사용만 막습니다.
- "작업 폴더 밖 수정 금지", "push 금지"는 초기 지시이지 권한 제한이 아닙니다. 실제 허용 범위는 Claude Code 권한 설정이 정합니다.
- Discord의 권한 요청 원격 승인은 일부러 넣지 않았습니다.

## 11. 상태 폴더

`~/.local/state/cmux-claude-relay/` (0700, `CMUX_RELAY_STATE_DIR`로 변경 가능)

| 파일 | 내용 |
|---|---|
| `config.json` | 설정 (0600) |
| `token` | 중계 호출 토큰 (0600) |
| `relay.sock` | 요청 소켓 (0600, relayd 실행 중에만) |
| `ledger.sqlite3` | 작업 장부, 요청 멱등 기록, 이벤트, 부팅 시각 |
| `audit.jsonl` | 감사 기록. 20MB를 넘으면 `audit-<시각>.jsonl`로 넘기고 새로 씀(옛 파일은 지우지 않음) |
| `tasks/DEV-####/` | `launch.json`, `prompt.txt`, `settings.json`(훅), `events.jsonl`(훅 기록), `launcher.state`(Claude PID·종료 코드), 비대화형이면 `result.json` |
| `outbox/` | 비서에게 보내는 이벤트 파일(보낸 뒤 바로 지움) |

훅 기록에는 Claude가 실행한 셸 명령(heredoc 본문 제외, 4000자까지)과 출력 끝부분이 남습니다. 모두 이 폴더 안에만 있고 Discord로 나가지 않습니다.

## 12. 요청·이벤트 계약 요약

비서는 요청 JSON을 파일로 쓰고 `relayctl request --file <파일>`로 보냅니다. 교수님 문구는 셸 명령줄이 아니라 JSON 파일 안에만 들어갑니다.

```json
{
  "request_id": "discord:<요청을 일으킨 교수님 메시지 ID>",
  "type": "start",
  "task_id": "DEV-0001",
  "origin": {
    "kind": "discord",
    "channel_id": "<지금 대화 중인 채널 ID>",
    "message_id": "<교수님 메시지 ID>",
    "author_id": "<작성자 ID>",
    "chris_session_key": "agent:main:discord:channel:<채널 ID>"
  },
  "body": {"approval": {"channel_id": "<채널 ID>", "message_id": "<승인 메시지 ID>"}}
}
```

응답은 `{"ok": true|false, "request_id", "result", "replayed", "error": {"code", "message"}}`입니다.

요청 종류: `ping`, `status`, `list`, `verify`(로컬 전용) / `propose`, `cancel` / `start` / `instruct`, `answer`, `release` / `takeover`, `stop` / `cleanup`.

중계 → 비서 이벤트(원 채널의 비서 대화에 `[중계 이벤트 EV-n]`으로 들어감): `question`, `permission_wait`, `result`, `needs_check`, `stopped`, `queue_started`, `queue_failed`, `stale_session`. 비서는 각 이벤트를 안내서 §7대로 게시하거나, 게시할 것이 없으면 `NO_REPLY`로 끝냅니다. 비서 턴이 두 번 실패하면 중계가 최소 알림("확인 필요")만 직접 보냅니다.

주요 오류 코드: `NOT_APPROVED`, `APPROVAL_STALE`, `PATH_INVALID`, `PRD_INVALID`, `WRONG_CHANNEL`, `AMBIGUOUS_TASK`, `REPO_CONFLICT`, `OWNERSHIP_HUMAN`, `QUESTION_STALE`, `INPUT_REFUSED`, `TARGET_MISMATCH`, `CONFIRM_REQUIRED`, `NONINTERACTIVE`, `RELAY_RECOVERING`, `RELAY_UNAVAILABLE`, `UNAUTHORIZED`. 각 코드의 뜻과 비서의 대응은 [`docs/chris-guide.md`](docs/chris-guide.md) §5에 있습니다.

## 13. 시험

```bash
python3 -I -m unittest discover -s tests -p 'test_*.py'                     # 단위·소켓 시험 (어디서나)
RELAY_INTEGRATION=1 python3 -I -m unittest discover -s tests -p 'test_*.py' # + 실제 cmux local-tmux 시험 (Mac)
python3 -I tests/demo_e2e.py [--keep]   # 실제 Claude Code: 제안 → 승인 → 시작 → 결과
python3 -I tests/demo_p2.py  [--keep]   # 실제 Claude Code: 질문 → 답 → 결과 → 후속 지시 → 중지 → 직접 입력 → 복귀 → 정리
python3 -I tests/demo_p3.py  [--keep]   # 실제 Claude Code: 동시 2개+대기열 → 비대화형 → 한쪽만 지시 → 중계 재시작 → 바인딩 확인 → 이어 열기
```

- 시험과 시연은 임시 상태 폴더를 쓰고 `relaytest-DEV-####` 세션을 만들었다가 닫습니다. 실제 상태 폴더와 `relay-` 세션은 건드리지 않습니다.
- 시연은 Claude Code를 실제로 씁니다(각 1–3분, 사용량 소모). Discord와 비서는 가짜로 대신합니다.
- `--keep`으로 남긴 시연 세션이 있으면 통합 시험이 같은 이름과 부딪칩니다. 먼저 닫으세요.

## 14. 문제 해결

| 증상 | 원인과 조치 |
|---|---|
| 비서가 "중계 미실행"이라고 함 (`RELAY_UNAVAILABLE`) | relayd가 꺼져 있음. `./bin/relayd serve` |
| `UNAUTHORIZED` "Chris 작업 폴더에서 온 호출이 아닙니다" | 비서가 다른 위치에서 `relayctl`을 실행함. 작업 위치를 바꾸지 않고 다시. 다른 작업 폴더를 쓰면 `chris_workspace` 설정 |
| `could not verify the tmux session identity` | cmux 호출에 UTF-8 언어 설정이 없음. 중계는 직접 넣으므로, 수동으로 cmux를 부를 때만 `LANG=en_US.UTF-8` |
| `tmux attach -t relay-DEV-0001`로 세션이 안 보임 | 별도 tmux 서버. `tmux -S ~/.cmux/local-tmux/server.sock attach -t relay-DEV-0001` |
| `NOT_APPROVED` | 승인 문장에 작업 번호·승인 표현이 없거나, 경로가 둘 이상이거나, 거부 표현이 섞임. "DEV-0001 승인"처럼 다시 |
| `APPROVAL_STALE` | 제안 뒤 PRD·폴더가 바뀌었거나 24시간 지남. 새로 제안 |
| `INPUT_REFUSED` | 입력창에 쓰다 만 글이나 대화상자가 있음. 세션을 정리한 뒤 "다시 맡아" |
| 결과가 계속 "부분 완료, 시험 기록 없음" | Claude가 시험을 돌리지 않았거나, 시험 명령이 알려진 형태가 아님. 시험 명령을 PRD에 명시 |
| 비대화형에서 파일 쓰기·시험이 거부됨 | `claude -p`의 기본 권한 모드. [§10](#10-안전-장치와-한계)의 `noninteractive_permission_mode` |
| 재부팅 뒤 작업이 "확인 필요" | 정상. 세션은 재부팅으로 사라졌고 자동 재실행하지 않음. 필요하면 새로 시작 |

## 15. 문서 안내

| 문서 | 내용 |
|---|---|
| [`PRD.md`](PRD.md) | 설계 문서(한국어): 요구사항, 신뢰 경계, 요청 계약, 상태 모델, 장애 대응, 기술 검증(V1–V13) 결과, 결정 기록, 단계별 시험 기록 |
| [`docs/chris-guide.md`](docs/chris-guide.md) | 비서용 안내서: 호출 방법, 요청별 절차, 오류 대응, 이벤트 게시 형식 |
| [`docs/operations.md`](docs/operations.md) | 운영 안내: 구성, 시작·종료, 세션 보기, 제한, 재부팅, SSH 재접속 확인 절차 |
| [`openclaw-skill/cmux-dev-relay/SKILL.md`](openclaw-skill/cmux-dev-relay/SKILL.md) | OpenClaw 스킬 템플릿 (`install.sh`로 설치) |
| [`sandbox/`](sandbox) | 시험용 예시 PRD 두 개 |

`PRD.md`와 `docs/operations.md`에는 이 프로젝트를 처음 만든 환경의 운영 기록(시험 일시, 결정 경위)이 남아 있습니다. 경로와 ID는 꺾쇠 표기로 바꿨습니다.

## 16. 현재 상태와 알려진 한계

- 단계: P0(기술 검증) → P1(승인·시작·조회) → P2(질문·결과·지시·직접 조작·중지·정리) → P3(비대화형·대기열·이어 열기·복구·재부팅) 구현과 시험 완료. 버전 `0.3.0-p3`.
- 실제 SSH 접속으로 같은 세션에 다시 붙는 시험(T6)은 아직 하지 않았습니다. `relayctl verify`로 확인하는 절차는 `docs/operations.md`에 있습니다.
- 실제 Mac 재부팅은 모의 시험만 했습니다.
- cmux 사이드바 상태 표시는 없습니다(cmux 소켓 권한이 있는 프로세스만 가능).
- 한 사람(교수님)과 한 비서를 전제로 합니다. Discord 외 채널은 지원하지 않습니다.
- macOS 전용입니다(`sysctl kern.boottime`, `lsof`, cmux).
- 사용자 문구는 한국어로 고정돼 있습니다.

## 17. 라이선스

[MIT](LICENSE)
