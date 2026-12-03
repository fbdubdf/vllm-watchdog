"""감시 판단 시험: 가짜 vLLM(정상·멈춤·바쁨)과 가짜 docker 로 '멈춤일 때만, 두 번 연속일 때만' 다시 시작하는지 본다.
   python3 test_watchdog.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODE = {"m": "ok", "iters": 100}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/metrics":
            if MODE["m"] == "busy":
                MODE["iters"] += 5
            body = (f'vllm:iteration_tokens_total_count{{engine="0"}} {MODE["iters"]}\n'
                    f'vllm:num_requests_running{{engine="0"}} 2.0\nvllm:num_requests_waiting{{engine="0"}} 0.0\n').encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if MODE["m"] in ("stuck", "busy"):
            time.sleep(2.5)       # 시험에서는 PROBE_TIMEOUT=1
            return
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = Path(tempfile.mkdtemp())
    docker_log = tmp / "docker.log"
    fake = tmp / "docker"
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> {docker_log}\n"
                    "case \"$1\" in inspect) [ \"$2\" = \"-f\" ] && echo \"${FAKE_RUNNING:-true}\" || echo '[]';; esac\nexit 0\n")
    fake.chmod(0o755)
    env = {**os.environ, "VW_URL": f"http://127.0.0.1:{srv.server_port}", "VW_DOCKER": str(fake), "VW_PROBE_TIMEOUT": "1",
           "VW_STATE_DIR": str(tmp / "state"), "VW_DIAG_DIR": str(tmp / "diag"), "VW_SWITCH_FILE": str(tmp / "switch.json")}

    def run(**extra):
        r = subprocess.run([sys.executable, str(HERE / "vllm_watchdog.py")], env={**env, **extra}, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout

    def restarts():
        return sum(1 for l in (docker_log.read_text().splitlines() if docker_log.exists() else []) if l.startswith("restart"))

    fails = []
    def check(name, cond):
        print(("ok  " if cond else "FAIL"), name)
        if not cond:
            fails.append(name)

    MODE["m"] = "ok"
    rc, out = run()
    check("정상이면 아무것도 안 함", rc == 0 and restarts() == 0)
    MODE["m"] = "busy"
    run(); run()
    check("바쁨(엔진 진행 중)은 두 번이어도 다시 시작 안 함", restarts() == 0)
    MODE["m"] = "stuck"
    rc, out = run()
    check("멈춤 1번째: 기다림", restarts() == 0 and "fails=1/2" in out)
    MODE["m"] = "stuck"
    # 두 번째에 다시 시작 → 다시 시작 뒤 wait_ready 가 정상 응답을 받도록 잠시 뒤 ok 로
    threading.Timer(0.5, lambda: MODE.update(m="ok")).start()
    rc, out = run()
    check("멈춤 2번째: 다시 시작", restarts() == 1 and "restart:" in out and "ready in" in out)
    check("진단 기록 남김", any((tmp / "diag").glob("vllm-hang-*/metrics-before.txt")))
    MODE["m"] = "stuck"
    run(); rc, out = run()
    check("30분 안에는 또 다시 시작하지 않음", restarts() == 1 and "hold:" in out)
    (tmp / "switch.json").write_text(json.dumps({"running": True}))
    rc, out = run()
    check("모델 바꾸는 중이면 손대지 않음", "skip:" in out and restarts() == 1)
    (tmp / "switch.json").unlink()
    rc, out = run(FAKE_RUNNING="false")
    check("컨테이너가 꺼져 있으면 손대지 않음", "skip:" in out and restarts() == 1)
    srv.shutdown()
    print("모두 통과" if not fails else f"실패 {len(fails)}개")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
