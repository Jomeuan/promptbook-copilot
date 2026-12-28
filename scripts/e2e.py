"""手工联调脚本：模拟扩展侧，验证「内核 → 宿主工具 → 回流」全链路。

用法：
    PROMPTBOOK_COPILOT_API_KEY=... .venv/bin/python scripts/e2e.py "你的问题"
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "core", "src")


def main() -> int:
    prompt = sys.argv[1] if len(sys.argv) > 1 else "列出 core/src/promptbook_copilot 目录，并用一句话总结这个项目"
    proc = subprocess.Popen(
        [os.path.join(ROOT, ".venv", "bin", "python"), "-m", "promptbook_copilot"],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": CORE, "PROMPTBOOK_COPILOT_WORKSPACE": ROOT},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdin and proc.stdout and proc.stderr

    state = {"next_id": 0}
    done = threading.Event()
    hello_ready = threading.Event()
    run_id = uuid.uuid4().hex
    lock = threading.Lock()

    def send(frame: dict) -> None:
        with lock:
            proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]

    def request(method: str, params: dict) -> None:
        state["next_id"] += 1
        send({"jsonrpc": "2.0", "id": state["next_id"], "method": method, "params": params})

    def handle_host(method: str, params: dict) -> dict:
        if method == "host.write_file":
            path = os.path.join(ROOT, params["path"])
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(params["content"])
            print(f"  [host] 已写入 {params['path']}", flush=True)
            return {"applied": True, "lines": params["content"].count("\n") + 1}
        if method == "host.run_command" or method == "host.terminal.exec":
            print(f"  [host] $ {params['command']}", flush=True)
            result = subprocess.run(
                params["command"], shell=True, cwd=ROOT, capture_output=True, text=True, timeout=120
            )
            return {
                "exitCode": result.returncode,
                "output": result.stdout + result.stderr,
                "interrupted": False,
            }
        if method == "host.terminal.interrupt":
            return {"interrupted": False, "reason": "e2e 不支持中断"}
        return {}

    def reader() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            text = line.strip()
            if not text:
                continue
            frame = json.loads(text)

            # 内核 → 宿主 的反向请求
            if "method" in frame and "id" in frame:
                result = handle_host(frame["method"], frame.get("params") or {})
                send({"jsonrpc": "2.0", "id": frame["id"], "result": result})
                continue

            # 通知
            if "method" in frame:
                if frame["method"] != "chat.event":
                    continue
                event = frame["params"]
                if event.get("runId") != run_id:
                    continue
                kind = event.get("kind")
                if kind == "delta":
                    print(event.get("text", ""), end="", flush=True)
                elif kind == "tool_call":
                    args = json.dumps(event.get("args"), ensure_ascii=False)
                    print(f"\n\n  🔧 {event['name']} {args}", flush=True)
                elif kind == "tool_result":
                    mark = "✅" if event.get("ok") else "⚠️"
                    preview = (event.get("preview") or "")[:300]
                    print(f"  {mark} {event['name']}: {preview}", flush=True)
                elif kind == "notice":
                    print(f"\n  {event.get('text')}", flush=True)
                elif kind == "error":
                    print(f"\n  ❌ {event.get('message')}", flush=True)
                elif kind == "done":
                    print(
                        f"\n\n  —— {event.get('status')} · {event.get('rounds')} 轮 · {event.get('usage')}",
                        flush=True,
                    )
                    done.set()
                continue

            # 响应
            if "error" in frame:
                print(f"\n  rpc error (id={frame.get('id')}): {frame['error']}", flush=True)
                done.set()
                return
            if frame.get("id") == 1:
                info = frame["result"]
                key_state = "已配置" if info["hasApiKey"] else "缺失"
                print(
                    f"  hello：core {info['coreVersion']} · {info['model']} · key {key_state}",
                    flush=True,
                )
                print(f"  工具：{info['tools']}", flush=True)
                hello_ready.set()

    def drain_stderr() -> None:
        for line in proc.stderr:  # type: ignore[union-attr]
            print(f"  [core] {line.rstrip()}", flush=True)

    threading.Thread(target=reader, daemon=True).start()
    threading.Thread(target=drain_stderr, daemon=True).start()

    request("hello", {"protocol": 1})
    if not hello_ready.wait(25):
        print("hello 超时")
        proc.kill()
        return 1

    print(f"\n  >>> {prompt}\n", flush=True)
    request("chat.start", {"runId": run_id, "prompt": prompt})

    if not done.wait(180):
        print("\n超时未完成")

    proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
