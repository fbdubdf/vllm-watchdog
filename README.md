# vllm-watchdog

vLLM 컨테이너가 "살아 있지만 답을 만들지 않는" 상태에 빠졌을 때 이를 알아채고, 진단 기록을 남긴 뒤
쿨다운과 하루 횟수 한도 안에서 컨테이너를 다시 시작하는 감시 스크립트입니다.
파이썬 파일 하나(표준 라이브러리만)와 시험 파일 하나로 되어 있습니다.

## 어떻게 판단하나

한 번 실행할 때마다(예: systemd 타이머로 5분마다) 다음 순서로 봅니다.

1. 컨테이너가 꺼져 있으면 일부러 멈춘 것으로 보고 손대지 않습니다.
2. 모델을 바꾸는 중이라는 표시 파일(`VW_SWITCH_FILE`, `{"running": true}`)이 있으면 손대지 않습니다.
3. 짧은 답(4토큰)을 실제로 요청해 `VW_PROBE_TIMEOUT`초 안에 오면 정상입니다.
4. 답이 늦어도 그사이 엔진 반복 카운터(`/metrics`)가 늘었다면 "바쁨"으로 보고 넘어갑니다.
5. 카운터도 그대로면 "멈춤 의심"입니다. 연속 `VW_FAILS`번(기본 2번)이면 진단(메트릭, `docker inspect`,
   최근 30분 로그, `nvidia-smi`)을 남기고 `docker restart`를 합니다. 다시 시작은 `VW_COOLDOWN`초에 한 번,
   24시간에 `VW_MAX_PER_DAY`번까지만 합니다.

막 켜진 컨테이너는 `VW_STARTUP_GRACE`초 동안 메트릭이 없어도 다시 시작하지 않습니다.

## 실행

```bash
python3 test_watchdog.py          # 가짜 vLLM·가짜 docker로 판단 시험 (8가지 경우)
VW_MODEL=<서빙 모델 이름> python3 vllm_watchdog.py --dry-run   # 다시 시작하지 않고 판단만
python3 vllm_watchdog.py          # 실제 감시 한 번
```

주기 실행 예시는 `examples/vllm-watchdog.service`, `examples/vllm-watchdog.timer`에 있습니다
(경로와 모델 이름은 자기 환경에 맞게 바꿉니다).

| 환경 변수 | 기본값 | 뜻 |
|---|---|---|
| `VW_URL` | `http://127.0.0.1:8000` | vLLM OpenAI 호환 서버 주소 |
| `VW_MODEL` | `default` | 요청에 쓸 모델 이름(서빙 이름과 같아야 함) |
| `VW_CONTAINER` | `vllm` | 감시할 docker 컨테이너 이름 |
| `VW_DOCKER` | `docker` | docker 명령 |
| `VW_PROBE_TIMEOUT` | `45` | 짧은 답을 기다리는 초 |
| `VW_FAILS` | `2` | 다시 시작하기 전 연속 실패 수 |
| `VW_COOLDOWN` | `1800` | 다시 시작 사이 최소 간격(초) |
| `VW_MAX_PER_DAY` | `3` | 24시간 안 최대 다시 시작 수 |
| `VW_STARTUP_GRACE` | `1600` | 켜진 뒤 기다려 주는 시간(초) |
| `VW_SWITCH_FILE` | `~/.local/state/vllm-watchdog/model-switch.json` | 모델 교체 중 표시 파일 |
| `VW_STATE_DIR` | `~/.local/state/vllm-watchdog` | 상태·로그 |
| `VW_DIAG_DIR` | `~/.local/state/vllm-watchdog/diag` | 진단 기록 |

## 폴더 구조

```
vllm_watchdog.py   감시 스크립트
test_watchdog.py   판단 시험(가짜 서버·가짜 docker)
examples/          systemd service·timer 예시
```

## 라이선스

MIT (`LICENSE`).

만든 사람: https://cmhong95.com

---

## English summary

A single-file Python (stdlib only) watchdog for a vLLM container. It sends a tiny real completion request;
if that times out *and* the engine's iteration counter in `/metrics` has not moved, it counts a failure.
After `VW_FAILS` consecutive failures it saves diagnostics and runs `docker restart`, limited by a cooldown
and a daily cap. Run `python3 test_watchdog.py` for the offline test (fake vLLM + fake docker).
Configuration is via the `VW_*` environment variables above. License: MIT.
