# 중계 운영 안내 (교수님용, P3)

## 구성 요약

```
Discord ─ Chris(OpenClaw main) ─ relayctl ─ Unix 소켓 ─ relayd (tmux 창 권장) 
                                                          │ cmux local-tmux start
                                                          ▼
                                       relay-DEV-#### tmux 세션 ─ 고정 런처 ─ Claude Code
                                                          │ 훅(작업별 settings.json)
                                                          ▼
                                       작업별 이벤트 파일 → relayd가 읽어 상태 갱신
                                                          │ 질문·결과·확인 필요
                                                          ▼
                                       openclaw agent --deliver → 원 채널의 Chris 대화 → Chris가 게시(또는 NO_REPLY)
```

- relayd 안에는 두 개의 반복 작업이 있다. 2초마다 훅 기록을 읽어 상태를 바꾸는 감시, 3초마다 아직 안 보낸 이벤트를 Chris에게 하나씩 보내는 전달. Chris 한 턴은 10–60초 걸린다.
- 감시는 상태를 바꾼 뒤 자리가 났으면 대기열의 가장 오래된 작업을 시작하고(승인 24시간, PRD, 폴더를 다시 확인), 1분마다 7일 넘게 쓰이지 않은 끝난 세션을 한 번 알린다(닫지는 않음).
- 중계가 Claude에 입력할 때는 머리말 `[중계 입력 IN-n …]`을 먼저 친 뒤 내용을 붙여 넣고 Enter를 보낸다. 머리말이 먼저라 Discord 글이 `/` 명령이나 `!` 셸 모드로 해석되지 않는다.

- 의존성: python3 3.10 이상(현재 Homebrew 3.14로 시험), cmux, tmux, Claude Code, OpenClaw CLI. 외부 패키지는 없다.
- 코드: 이 폴더의 `cmux_relay/`. 실행 파일: `bin/relayd`, `bin/relayctl`.
- 상태 폴더: `~/.local/state/cmux-claude-relay/` (사용자 전용 0700). `CMUX_RELAY_STATE_DIR`로 바꿀 수 있다.

| 파일 | 내용 |
|---|---|
| `config.json` | `professor_discord_id` 등 설정. 기본값은 `cmux_relay/config.py`의 `DEFAULTS` |
| `token` | 중계 호출 토큰 (0600) |
| `relay.sock` | 요청 소켓 (0600) |
| `ledger.sqlite3` | 작업 장부, 요청 멱등 기록, 이벤트 |
| `audit.jsonl` | 감사 기록 (요청, 응답, 시작 의도, 상태 변경, 거부). 20MB가 넘으면 `audit-<시각>.jsonl`로 이름을 바꾸고 새로 쓴다. 옛 파일은 지우지 않는다(보존 기간 D9 미정) |
| `tasks/DEV-####/` | `launch.json`, `prompt.txt`, `settings.json`(훅), `events.jsonl`(훅 기록), `launcher.state`(Claude PID·종료 코드), 비대화형이면 `result.json`(Claude 최종 JSON 출력) |
| `outbox/` | Chris에게 보내는 이벤트 파일. 보낸 뒤 바로 지운다 |

## 처음 한 번

```
cd "<RELAY_DIR>"
./bin/relayd init --professor-id <교수님 Discord 계정 ID>
```

2026-11-30에 실행했다. 상태 폴더, 토큰, 교수님 ID(`config.json`)가 만들어져 있다. 다시 실행해도 토큰은 바뀌지 않는다.

## 시작·확인·종료

- **시작:** `./bin/relayd serve`. cmux 탭, tmux 창, SSH 셸 어디서든 된다. 실행한 창이 닫히거나 SSH 접속이 끊기면 중계도 꺼지므로 tmux 창에서 실행하기를 권한다(예: 기존 tmux 세션에서 새 창을 열고 실행).
- cmux 호출에는 UTF-8 언어 설정이 필요하다(없으면 `could not verify the tmux session identity`). 중계가 직접 넣으므로 따로 설정할 필요는 없다. cmux 실행 파일이 PATH에 없으면(SSH 로그인 셸) `/Applications/cmux.app/Contents/Resources/bin/cmux`를 쓴다.
- **확인:** 아무 터미널에서 `./bin/relayctl ping`, `./bin/relayctl list`, `./bin/relayctl status DEV-0001`. 이 세 가지는 로컬 조회라 Discord 승인이 필요 없다.
- **로컬 조작:** `./bin/relayctl takeover DEV-0001`(직접 조작, 중계 입력 멈춤), `release DEV-0001`(자동 조작 복귀), `stop DEV-0001`(현재 턴만 중지, 비대화형이면 실행 전체 중지), `cleanup DEV-0001 [--confirm]`(세션 닫기). 로컬 조작은 채널에 올라가지 않는다.
- **바인딩 확인:** `./bin/relayctl verify DEV-0001`. 세션이 있는지, 지금 pane이 기록과 같은지(`same_pane`), 그 Claude 세션 ID로 도는 Claude 프로세스 목록(`claude_processes`, 정상은 1개), 지금 접속한 클라이언트(`attached_clients`: cmux 탭, SSH의 tmux 등)를 보여 준다. 아무것도 바꾸지 않는다.
- 코드를 고친 뒤에는 relayd를 다시 켜야 반영된다(`cmux-relay` 창에서 Ctrl-C 후 `./bin/relayd serve`).
- **종료:** 그 탭에서 Ctrl-C, 또는 `kill <pid>`. 작업 세션(Claude)은 중계를 꺼도 계속 돈다. 다시 켜면 장부와 실제 세션을 대조하고, 시작 확인이 안 된 작업은 `확인 필요`로 바꾼다. 꺼진 동안 쌓인 훅 기록은 다시 켤 때 읽어 결과·질문을 만들고, 보내다 끊긴 이벤트는 다시 보낸다(이미 해결된 질문은 보내지 않음).
- **Mac 재부팅 뒤(T13):** 재부팅하면 작업 세션(tmux)과 Claude가 모두 사라진다. 중계는 시작할 때 부팅 시각을 비교해 재부팅을 알아채고, 진행 중이던 작업을 `확인 필요`("Mac 재부팅으로 작업 세션이 사라짐")로 바꿔 원 채널에 알린다. **자동으로 다시 실행하지 않는다.** 대기열 작업은 승인 대기로 돌리고 다시 승인을 받는다. 중계 자체는 자동 시작하지 않으므로 재부팅 뒤 `cmux-relay` tmux 세션을 만들고 `./bin/relayd serve`를 실행해야 한다.

## 작업 세션 보기

- cmux: `cmux local-tmux attach relay-DEV-0001`
- 원시 tmux(cmux 밖에서도 됨, SSH 실접속은 아직 미확인): `tmux -S ~/.cmux/local-tmux/server.sock attach -t relay-DEV-0001`
- 세션 닫기: Discord에서 "DEV-0001 세션 정리해", 또는 `./bin/relayctl cleanup DEV-0001`. 작업이 끝나도 세션은 자동으로 닫히지 않는다.
- 세션에 직접 입력하면 중계가 알아채고 그 작업을 직접 조작으로 바꾼다(Chris가 더는 입력하지 않음). 입력창에 쓰다 만 글이 있을 때 중계가 입력하려 하면 입력하지 않고 같은 전환을 한다. 다시 맡기려면 "DEV-0001 다시 맡아"나 `relayctl release`.
- Claude Code가 끝나면 런처가 종료 코드를 기록하고 창에 그대로 남는다. 셸로 돌아가지 않으므로 그 창에 입력해도 실행되지 않는다.
- 비대화형 작업 창에는 시작 줄과, 끝난 뒤 Claude의 최종 답이 찍힌다. 진행 중에는 화면에 거의 아무것도 나오지 않는다(`claude -p`). 끝난 뒤 이어서 대화하려면 Discord에서 "DEV-0003 대화형으로 이어 열기"(새 작업 번호, 같은 Claude 대화를 `claude --resume`으로 엶).

## SSH 재접속 확인 (T6, PRD §14 V4)

교수님이 밖에서 SSH로 같은 작업 세션에 들어가도 Claude가 새로 뜨지 않고 같은 세션에 붙는지 확인하는 절차다.

1. Mac mini에서 작업 하나를 시작해 둔다(Discord나 기존 작업).
2. Mac mini 터미널에서 `./bin/relayctl verify DEV-000N` → `same_pane: true`, `claude_processes` 1개, `attached_clients` 기록.
3. 다른 기기에서 SSH로 Mac mini에 접속해 `tmux -S ~/.cmux/local-tmux/server.sock attach -t relay-DEV-000N`. 같은 Claude 화면이 보여야 한다.
4. 그 상태에서 다시 `relayctl verify DEV-000N` → `attached_clients`에 SSH 쪽 tty가 늘고, `claude_processes`는 여전히 1개, `same_pane: true`.
5. SSH 쪽에서 `Ctrl-b d`로 떼고(창을 닫지 말고) 다시 붙어 4를 반복한다. SSH 창을 그냥 닫아도 세션은 남아야 한다.
6. SSH 화면에 직접 입력하면 그 작업은 직접 조작으로 바뀐다(정상). 시험 뒤 "다시 맡아"로 돌린다.

## 작업 세션에 걸리는 제한

- Claude Code는 교수님의 기존 설정과 권한 모드를 그대로 쓴다. 중계는 권한을 넓히는 옵션을 붙이지 않는다.
- 예외 하나(D14, 2026-12-01 교수님 결정): 비대화형(`claude -p`)에는 `--permission-mode auto`를 붙인다. `-p`는 교수님 설정에서도 default 모드로 떠서 파일 쓰기·시험을 묻지 않고 거부하기 때문이다(실측). 대화형 세션과 같은 권한으로 맞출 뿐이다. 설정은 상태 폴더 `config.json`의 `"noninteractive_permission_mode": "auto"`이고, 지우면 비대화형은 읽기 전용으로 돌아간다(relayd 재시작 필요). 중계는 `auto`와 `acceptEdits` 말고는 받지 않는다.
- 좁히는 옵션만 붙인다: `--disallowedTools "Bash(tmux *)" "Bash(cmux *)" "AskUserQuestion"`. 앞의 둘은 작업 세션이 같은 tmux 서버의 다른 세션에 입력하지 못하게 하려는 것(같은 사용자 권한이라 완전한 차단은 아니다, PRD §14 V2). `AskUserQuestion`을 막아 질문이 대화상자가 아니라 글로 오게 한다(V8).
- 작업 세션은 cmux 소켓 권한 환경 변수를 물려받지 않는다(시험으로 확인).
- 교수님의 전역 CLAUDE.md와 전역 훅도 작업 세션에 적용된다. 예를 들어 작업 로그 지시 때문에 작업 폴더에 `worklog/`가 생긴다.

## 시험

```
python3 -I -m unittest discover -s tests -p 'test_*.py'                        # 단위·소켓 시험 (어디서나)
RELAY_INTEGRATION=1 python3 -I -m unittest discover -s tests -p 'test_*.py'     # + 실제 local-tmux 시험 (Mac mini 어디서나)
python3 -I tests/demo_e2e.py [--keep]                                           # 실제 Claude Code로 P1 시연 (Mac mini 어디서나)
python3 -I tests/demo_p2.py [--keep]                                            # 실제 Claude Code로 P2 시연: 질문→답→결과→후속 지시→중지→직접 입력→복귀→정리
python3 -I tests/demo_p3.py [--keep]                                            # 실제 Claude Code로 P3 시연: 동시 2개+대기열→비대화형 결과→한쪽만 지시→중계 재시작→바인딩 확인→이어 열기
```

- 통합 시험과 시연은 임시 상태 폴더를 쓰고 `relaytest-DEV-####` 세션을 만들었다가 닫는다. 실제 상태 폴더와 `relay-` 세션은 건드리지 않는다.
- 시연은 Claude Code 한 턴(파일 하나 만들기)을 실제로 쓴다. `--keep`을 주면 세션을 남겨 직접 들어가 볼 수 있다.

## Chris 연결

- **스킬 설치 (2026-11-30, 교수님 허락):** `openclaw-skill/cmux-dev-relay/SKILL.md`를 `~/.openclaw/workspace/skills/cmux-dev-relay/`에 복사했다. Chris(`main`)의 작업 폴더라 다른 비서에게는 보이지 않는다(`openclaw skills list --agent <다른 비서>`로 확인). 스킬은 새 대화부터 적용된다. 고치면 이 폴더의 원본을 고친 뒤 다시 복사한다.
- **시험 장소:** Chris 채널(<CHANNEL_ID>)에서 바로 한다(교수님 결정). 처음 만든 시험 스레드는 쓰지 않기로 해 안의 메시지와 채널의 생성 알림을 지웠다. 빈 스레드 자체는 CLI로 지울 수 없어 7일 뒤 자동 보관된다. 스레드에서 시작한 작업도 중계가 그 스레드 메시지를 읽을 수 있음을 확인했다(TF 스레드에서 시작하는 경우).
- **중계 실행 위치:** 기본 tmux 서버의 `cmux-relay` 세션(`tmux attach -t cmux-relay`). 끄기는 그 창에서 Ctrl-C.
- **시험용 PRD:** `sandbox/relay-hello/PRD.md`(작업 폴더도 같은 곳).
- **다른 비서 호출 거르기(D12):** Discord에서 온 요청은 호출 프로세스의 실제 작업 위치가 `~/.openclaw/workspace` 안이어야 받는다. 거부는 `audit.jsonl`에 `auth_rejected`(reason `envelope`)로 남는다. 끄려면 `config.json`에 `"require_chris_workspace": false`.
- **이벤트 전달(V7·V11, 2026-11-30 Chris 채널 실측):** 중계가 `openclaw agent --agent main --session-key agent:main:discord:channel:<채널> --message-file <파일> --deliver --reply-channel discord --reply-account main --reply-to channel:<채널> --json`으로 Chris 턴을 돌린다. Chris 답이 그 채널에 게시되고(약 20초), `NO_REPLY`면 아무것도 올라가지 않는다(약 9초). 이벤트 턴은 그 채널 대화 기록에 남는다. Chris 턴이 두 번 실패하면 중계가 "Chris가 처리하지 못함, 확인 필요"만 직접 보낸다.
- **스킬 갱신:** P2용 SKILL.md를 같은 위치에 다시 복사한다. Chris 채널의 기존 대화는 다음 턴부터 바뀐 스킬을 쓴다.
