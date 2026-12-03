#!/usr/bin/env python3
"""vLLM 서버 감시: 짧은 답을 실제로 만들어 보고, 엔진이 멈췄을 때만 컨테이너를 다시 시작한다.

왜: vLLM 이 '살아 있지만 답을 만들지 않는' 상태로 수십 분 멈춘 일이 있었다. /health·/v1/models 는
그동안에도 정상으로 답해 단순한 상태 점검으로는 잡지 못했다.

판단(5분마다 systemd 타이머가 한 번 부름):
  1. 컨테이너가 꺼져 있으면(누가 일부러 멈춤) 아무것도 안 한다.
  2. 모델 바꾸는 중(VW_SWITCH_FILE 의 running=true)이면 아무것도 안 한다.
  3. 4토큰짜리 답을 PROBE_TIMEOUT 초 안에 받으면 정상.
  4. 못 받았는데 그동안 엔진 반복 카운터(vllm:iteration_tokens_total_count)가 늘었다면 '바쁨'(멈춤 아님).
  5. 카운터도 그대로면 '멈춤 의심'. 연속 FAILS_TO_RESTART 번(기본 2번 = 약 10분)이면 진단 기록을 남기고
     `docker restart` 한다. 다시 시작은 COOLDOWN 초에 한 번, 하루 MAX_PER_DAY 번까지.
기록: ~/.local/state/vllm-watchdog/{state.json, watchdog.log}, 진단은 ~/.local/state/vllm-watchdog/diag/vllm-hang-<시각>/
시험: vllm_watchdog.py --dry-run (다시 시작하지 않고 판단만), --once-status (지금 상태만 출력)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = os.environ.get("VW_URL", "http://127.0.0.1:8000").rstrip("/")
MODEL = os.environ.get("VW_MODEL", "default")
CONTAINER = os.environ.get("VW_CONTAINER", "vllm")
DOCKER = os.environ.get("VW_DOCKER", "docker")
PROBE_TIMEOUT = float(os.environ.get("VW_PROBE_TIMEOUT", "45"))
FAILS_TO_RESTART = int(os.environ.get("VW_FAILS", "2"))
COOLDOWN = int(os.environ.get("VW_COOLDOWN", "1800"))
MAX_PER_DAY = int(os.environ.get("VW_MAX_PER_DAY", "3"))
STARTUP_GRACE = float(os.environ.get("VW_STARTUP_GRACE", "1600"))
SWITCH_FILE = Path(os.environ.get("VW_SWITCH_FILE", str(Path.home() / ".local/state/vllm-watchdog/model-switch.json")))
STATE_DIR = Path(os.environ.get("VW_STATE_DIR", str(Path.home() / ".local/state/vllm-watchdog")))
DIAG_DIR = Path(os.environ.get("VW_DIAG_DIR", str(Path.home() / ".local/state/vllm-watchdog/diag")))
STATE = STATE_DIR / "state.json"
LOG = STATE_DIR / "watchdog.log"


def log(msg: str):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line)
    try:   # 로그가 너무 커지지 않게(1MB 넘으면 뒤쪽 절반만)
        if LOG.stat().st_size > 1_000_000:
            data = LOG.read_text("utf-8")[-500_000:]
            LOG.write_text(data, "utf-8")
    except OSError:
        pass


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text("utf-8"))
    except (OSError, ValueError):
        return {"fails": 0, "restarts": []}


def save_state(st: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(STATE)


def container_running() -> bool | None:
    try:
        r = subprocess.run([DOCKER, "inspect", "-f", "{{.State.Running}}", CONTAINER], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() == "true"


def container_uptime() -> float | None:
    """Cold compilation may exceed a normal probe timeout; do not restart a loading engine."""
    try:
        r = subprocess.run([DOCKER, "inspect", "-f", "{{.State.StartedAt}}", CONTAINER], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return None
        started = dt.datetime.fromisoformat(r.stdout.strip().replace("Z", "+00:00"))
        return max(0.0, (dt.datetime.now(dt.timezone.utc) - started).total_seconds())
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None


def startup_pending(before: dict | None, age: float | None) -> bool:
    return before is None and age is not None and age < STARTUP_GRACE


def switching() -> bool:
    try:
        return bool(json.loads(SWITCH_FILE.read_text("utf-8")).get("running"))
    except (OSError, ValueError):
        return False


def metrics() -> dict | None:
    try:
        with urllib.request.urlopen(URL + "/metrics", timeout=10) as r:
            text = r.read().decode("utf-8", "replace")
    except (OSError, urllib.error.URLError):
        return None
    out = {"iterations": 0.0, "running": 0.0, "waiting": 0.0, "generated": 0.0}
    keys = {"vllm:iteration_tokens_total_count": "iterations", "vllm:num_requests_running": "running",
            "vllm:num_requests_waiting": "waiting", "vllm:generation_tokens_total": "generated"}
    for line in text.splitlines():
        m = re.match(r"^([a-z_:]+)(\{[^}]*\})?\s+([0-9.eE+-]+)$", line)
        if m and m.group(1) in keys:
            out[keys[m.group(1)]] += float(m.group(3))
    out["_raw"] = text
    return out


def probe() -> tuple[bool, float, str]:
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "ok?"}], "max_tokens": 4, "temperature": 0,
                       "chat_template_kwargs": {"enable_thinking": False}}).encode()
    req = urllib.request.Request(URL + "/v1/chat/completions", data=body, headers={"Content-Type": "application/json"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            d = json.loads(r.read())
        ok = bool(d.get("choices"))
        return ok, time.monotonic() - t0, "" if ok else "no choices"
    except Exception as e:  # noqa: BLE001
        return False, time.monotonic() - t0, type(e).__name__ + ": " + str(e)[:120]


def save_diag(before: dict | None, after: dict | None) -> Path:
    d = DIAG_DIR / ("vllm-hang-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    for name, m in (("metrics-before.txt", before), ("metrics-after.txt", after)):
        if m:
            (d / name).write_text(m.get("_raw", ""), "utf-8")
    for name, cmd in (("inspect.json", [DOCKER, "inspect", CONTAINER]),
                      ("logs-30m.txt", [DOCKER, "logs", "-t", "--since", "30m", CONTAINER]),
                      ("nvidia-smi.txt", ["nvidia-smi"])):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            (d / name).write_text(r.stdout + r.stderr, "utf-8")
        except (OSError, subprocess.TimeoutExpired):
            pass
    for p in d.iterdir():
        os.chmod(p, 0o600)
    return d


def wait_ready(limit: int = 1500) -> float | None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit:
        ok, _, _ = probe()
        if ok:
            return time.monotonic() - t0
        time.sleep(10)
    return None


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    st = load_state()
    st.setdefault("restarts", [])
    running = container_running()
    if running is not True:
        log(f"skip: container {CONTAINER} running={running} (꺼져 있으면 일부러 멈춘 것으로 보고 손대지 않음)")
        st["fails"] = 0
        save_state(st)
        return 0
    if switching():
        log("skip: 모델 바꾸는 중(model-switch.json running=true)")
        st["fails"] = 0
        save_state(st)
        return 0
    before = metrics()
    age = container_uptime()
    if startup_pending(before, age):
        log(f"loading: engine metrics not ready, container age={age:.0f}s (startup grace {STARTUP_GRACE:.0f}s)")
        st["fails"] = 0
        save_state(st)
        return 0
    ok, secs, err = probe()
    if ok:
        if st.get("fails"):
            log(f"ok again after {st['fails']} fail(s): {secs:.1f}s")
        st["fails"] = 0
        st["last_ok"] = time.time()
        st["last_probe_s"] = round(secs, 2)
        save_state(st)
        if "--once-status" in argv:
            print(json.dumps({k: v for k, v in st.items()}, ensure_ascii=False))
        return 0
    after = metrics()
    progressed = bool(before and after and after["iterations"] > before["iterations"])
    if progressed:
        log(f"busy: probe failed ({err}, {secs:.0f}s) but engine iterated "
            f"{after['iterations'] - before['iterations']:.0f} times (running={after['running']:.0f}, waiting={after['waiting']:.0f})")
        st["fails"] = 0
        save_state(st)
        return 0
    st["fails"] = int(st.get("fails", 0)) + 1
    info = (f"running={after['running']:.0f} waiting={after['waiting']:.0f}" if after else "metrics unreachable")
    log(f"stuck? probe failed ({err}, {secs:.0f}s), no engine progress, {info}; fails={st['fails']}/{FAILS_TO_RESTART}")
    if st["fails"] < FAILS_TO_RESTART:
        save_state(st)
        return 0
    now = time.time()
    st["restarts"] = [t for t in st["restarts"] if now - t < 86400]
    if st["restarts"] and now - max(st["restarts"]) < COOLDOWN:
        log(f"hold: last restart {int(now - max(st['restarts']))}s ago (< {COOLDOWN}s)")
        save_state(st)
        return 1
    if len(st["restarts"]) >= MAX_PER_DAY:
        log(f"hold: already restarted {len(st['restarts'])} times in 24h — 사람이 확인해야 해요")
        save_state(st)
        return 1
    if dry:
        log("dry-run: would restart now")
        save_state(st)
        return 0
    diag = save_diag(before, after)
    log(f"restart: docker restart {CONTAINER} (diag {diag})")
    r = subprocess.run([DOCKER, "restart", "-t", "30", CONTAINER], capture_output=True, text=True, timeout=180)
    st["restarts"].append(now)
    st["fails"] = 0
    save_state(st)
    if r.returncode != 0:
        log(f"restart failed: {r.stderr.strip()[:200]}")
        return 2
    t = wait_ready()
    log(f"after restart: {'ready in %.0fs' % t if t is not None else 'NOT ready after 420s — 사람이 확인해야 해요'}")
    return 0 if t is not None else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
