# -*- coding: utf-8 -*-
"""测试用假 codex app-server：按 JSON-RPC over stdio 应答 initialize / thread/start / turn/start。

用户提示词里含 FAIL → 回合失败；含 HANG → 永不完成；含 DIE → 进程直接退出；
否则回一条 agentMessage，内容为 JSON，回显开发者指令与图片是否可读。
"""
import json
import os
import sys
import threading
import time

threads = {}
lock = threading.Lock()


def send(msg):
    with lock:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def run_turn(thread_id, turn_id, params):
    texts = [i["text"] for i in params["input"] if i["type"] == "text"]
    images = [i["path"] for i in params["input"] if i["type"] == "localImage"]
    prompt = "\n".join(texts)
    if "DIE" in prompt:
        os._exit(3)
    if "HANG" in prompt:
        return
    if "SLOW" in prompt:
        time.sleep(0.5)
    if "FAIL" in prompt:
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {
            "id": turn_id, "items": [], "status": "failed", "error": {"message": "usage limit reached"}}}})
        return
    body = json.dumps({
        "prompt": prompt,
        "dev": threads[thread_id].get("developerInstructions"),
        "model": threads[thread_id].get("model"),
        "effort": params.get("effort"),
        "image_readable": bool(images) and all(os.path.getsize(p) > 0 for p in images),
        "image_count": len(images),
    }, ensure_ascii=False)
    send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "delta": body}})
    send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "completedAtMs": 0,
                                                  "item": {"id": "m1", "type": "agentMessage", "text": body}}})
    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {
        "id": turn_id, "items": [], "status": "completed"}}})


def main():
    n = 0
    for line in sys.stdin:
        msg = json.loads(line)
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:
            continue
        if method == "initialize":
            send({"id": mid, "result": {"userAgent": "fake"}})
        elif method == "thread/start":
            n += 1
            tid = f"thr_{n}"
            threads[tid] = params
            send({"id": mid, "result": {"thread": {"id": tid}}})
        elif method == "turn/start":
            n += 1
            turn_id = f"turn_{n}"
            send({"id": mid, "result": {"turn": {"id": turn_id, "items": [], "status": "inProgress"}}})
            threading.Thread(target=run_turn, args=(params["threadId"], turn_id, params), daemon=True).start()
        elif method == "account/login/start":
            send({"id": mid, "result": {"type": "chatgpt", "authUrl": "https://auth.example/login?x=1", "loginId": "l1"}})
            ok = os.getenv("FAKE_LOGIN_RESULT", "success") == "success"
            threading.Timer(0.3, send, args=({"method": "account/login/completed", "params": {
                "loginId": "l1", "success": ok, "error": None if ok else "用户取消了授权"}},)).start()
        else:
            send({"id": mid, "result": {}})


if __name__ == "__main__":
    main()
