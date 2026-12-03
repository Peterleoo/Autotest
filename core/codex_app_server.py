# -*- coding: utf-8 -*-
"""本机 Codex（ChatGPT 登录）模型通道。

参考 PM-product 的 pm-codex-app-server：常驻 `codex app-server` 子进程，经 stdio JSON-RPC 通信，
共用本机 `codex login` 的 ChatGPT 登录态，无需 API Key。

- 每次决策开一个 ephemeral 线程（不写入 Codex 会话历史），系统提示词走 developerInstructions。
- 截图以临时 PNG 文件经 localImage 传入，用完即删。
- 启动时关闭 shell 工具与 MCP 服务，避免加载用户 ~/.codex/config.toml 中的 MCP。
- 通知按 threadId 分发，支持多会话并发；子进程退出后下次调用自动重启。
"""
import base64
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.token_usage import TokenUsage

logger = logging.getLogger("CodexAppServer")

CONTROL_TIMEOUT = 30.0
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_CLOSED = object()


class CodexError(RuntimeError):
    """Codex 通道调用失败（未安装/未登录/回合失败/超时/进程退出）"""


def find_executable() -> str:
    """CODEX_BIN 优先，其次 Codex 桌面版自带 CLI（取最新），最后 PATH 中的 codex"""
    override = os.getenv("CODEX_BIN")
    if override:
        return override
    local = os.getenv("LOCALAPPDATA")
    if local:
        candidates = list((Path(local) / "OpenAI" / "Codex" / "bin").glob("*/codex.exe"))
        if candidates:
            return str(max(candidates, key=lambda p: p.stat().st_mtime))
    return shutil.which("codex") or "codex"


# 本通道只做"看图出决策"，关闭插件/工具类能力：实测可把带图单轮从 37s 降到 8s
DISABLED_FEATURES = (
    "plugins", "apps", "computer_use", "browser_use", "in_app_browser",
    "code_mode_host", "image_generation", "multi_agent", "hooks", "goals",
)


def _user_mcp_server_names(codex_home: Path) -> List[str]:
    """config.toml 里的 MCP 服务名；-c mcp_servers={} 会与用户配置合并而不生效，只能逐个禁用"""
    try:
        config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = config.get("mcp_servers")
    return list(servers) if isinstance(servers, dict) else []


def default_command(codex_home: Optional[Path] = None) -> List[str]:
    command = [
        find_executable(),
        "-c", 'model_provider="openai"',
        "-c", "features.shell_tool=false",
        "-c", "include_permissions_instructions=false",
        "-c", "include_environment_context=false",
    ]
    for feature in DISABLED_FEATURES:
        command += ["--disable", feature]
    for name in _user_mcp_server_names(codex_home or _codex_home()):
        # Codex 的 -c 不接受带引号的键段（会被当成新服务导致启动失败），只处理 TOML 裸键名
        if _BARE_KEY.fullmatch(name):
            command += ["-c", f"mcp_servers.{name}.enabled=false"]
        else:
            logger.warning("Codex MCP 服务名 %r 无法经 -c 禁用，将随 Codex 一起加载", name)
    return [*command, "app-server"]


_login_cache: Dict[str, Any] = {"at": 0.0, "value": (False, "")}
LOGIN_CACHE_SECONDS = 60.0


def login_status() -> "tuple[bool, str]":
    """检查本机 Codex 是否已用 ChatGPT 登录（结果缓存 60s，避免设置页频繁拉起进程）"""
    now = time.monotonic()
    if _login_cache["at"] and now - _login_cache["at"] < LOGIN_CACHE_SECONDS:
        return _login_cache["value"]
    try:
        out = subprocess.run([find_executable(), "login", "status"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=15)
        text = (out.stdout or "") + (out.stderr or "")
        if "logged in using chatgpt" in text.lower():
            value = (True, "本机 Codex 已用 ChatGPT 登录")
        else:
            value = (False, "本机 Codex 未用 ChatGPT 登录，请在终端执行 codex login")
    except (OSError, subprocess.TimeoutExpired):
        value = (False, "未找到本机 Codex CLI，请安装 Codex 或设置 CODEX_BIN")
    _login_cache.update(at=now, value=value)
    return value


def invalidate_login_cache() -> None:
    _login_cache.update(at=0.0)


def _codex_home() -> Path:
    return Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")


def list_models(cache_path: Optional[Path] = None) -> List[str]:
    """读取 Codex 模型缓存，只保留可见且支持图片输入的模型；首项固定为 default（跟随 Codex 默认）"""
    path = cache_path or _codex_home() / "models_cache.json"
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["default"]
    slugs = [
        m["slug"] for m in catalog.get("models", [])
        if isinstance(m.get("slug"), str)
        and m.get("visibility") == "list"
        and "image" in (m.get("input_modalities") or [])
    ]
    return ["default", *slugs]


class CodexAppServer:
    def __init__(
        self,
        command: Optional[List[str]] = None,
        on_notification: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> None:
        self._command = command
        self._on_notification = on_notification
        self._proc: Optional[subprocess.Popen] = None
        self._start_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 0
        self._pending: Dict[int, "queue.Queue[Any]"] = {}
        self._threads: Dict[str, "queue.Queue[Any]"] = {}
        self.last_usage: TokenUsage = TokenUsage()

    # ---------- 进程与 JSON-RPC ----------

    def _ensure_started(self) -> None:
        with self._start_lock:
            if self._proc and self._proc.poll() is None:
                return
            command = self._command or default_command()
            try:
                proc = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8", bufsize=1, cwd=tempfile.gettempdir(),
                )
            except OSError as e:
                raise CodexError(f"未找到本机 Codex CLI（{command[0]}），请安装 Codex 或设置 CODEX_BIN") from e
            self._proc = proc
            threading.Thread(target=self._read_loop, args=(proc,), daemon=True, name="codex-app-server").start()
            self._request("initialize", {"clientInfo": {"name": "autotest", "version": "1"}})
            self._send({"method": "initialized", "params": {}})
            logger.info("Codex app-server 已启动: %s", command[0])

    def _send(self, msg: Dict[str, Any]) -> None:
        proc = self._proc
        if not proc or proc.poll() is not None:
            raise CodexError("Codex app-server 未运行")
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                proc.stdin.flush()
        except OSError as e:
            raise CodexError(f"写入 Codex app-server 失败: {e}") from e

    def _request(self, method: str, params: Dict[str, Any], timeout: float = CONTROL_TIMEOUT) -> Dict[str, Any]:
        box: "queue.Queue[Any]" = queue.Queue()
        with self._state_lock:
            self._next_id += 1
            rid = self._next_id
            self._pending[rid] = box
        try:
            self._send({"method": method, "id": rid, "params": params})
            try:
                msg = box.get(timeout=timeout)
            except queue.Empty:
                raise CodexError(f"Codex 请求 {method} 超时 ({timeout:.0f}s)")
        finally:
            with self._state_lock:
                self._pending.pop(rid, None)
        if msg is _CLOSED:
            raise CodexError("Codex app-server 已退出")
        if "error" in msg:
            raise CodexError(f"Codex 请求 {method} 失败: {msg['error'].get('message', msg['error'])}")
        return msg.get("result") or {}

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        """不等待响应的请求（如退订线程），失败不影响主流程"""
        with self._state_lock:
            self._next_id += 1
            rid = self._next_id
        try:
            self._send({"method": method, "id": rid, "params": params})
        except CodexError:
            pass

    def _read_loop(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            method, mid = msg.get("method"), msg.get("id")
            if method is None:
                with self._state_lock:
                    box = self._pending.get(mid)
                if box:
                    box.put(msg)
            elif mid is not None:
                # 服务端发起的审批/工具请求：本通道不授予任何权限
                self._safe_reply({"id": mid, "error": {"code": -32601, "message": "not supported by autotest"}})
            else:
                params = msg.get("params") or {}
                with self._state_lock:
                    box = self._threads.get(params.get("threadId"))
                if box:
                    box.put(msg)
                elif self._on_notification:
                    self._on_notification(method, params)
        # 先等进程彻底退出，保证等待方收到通知时 poll() 已非 None，下次调用能正确重启
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        with self._state_lock:
            waiters = list(self._pending.values()) + list(self._threads.values())
        for box in waiters:
            box.put(_CLOSED)

    def _safe_reply(self, msg: Dict[str, Any]) -> None:
        try:
            self._send(msg)
        except CodexError:
            pass

    @property
    def alive(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # ---------- 对外：一次决策 ----------

    def decide(
        self,
        system_prompt: str,
        user_prompt: str,
        image_base64: Optional[str] = None,
        model: str = "default",
        effort: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> str:
        """发起一个独立回合并返回模型最终文本"""
        self._ensure_started()
        image_path = self._write_image(image_base64) if image_base64 else None
        thread_id = None
        box: "queue.Queue[Any]" = queue.Queue()
        try:
            thread_params: Dict[str, Any] = {
                "ephemeral": True, "cwd": tempfile.gettempdir(), "sandbox": "read-only",
                "approvalPolicy": "never", "developerInstructions": system_prompt,
            }
            if model and model != "default":
                thread_params["model"] = model
            thread_id = self._request("thread/start", thread_params)["thread"]["id"]
            with self._state_lock:
                self._threads[thread_id] = box

            inputs: List[Dict[str, Any]] = []
            if image_path:
                inputs.append({"type": "localImage", "path": image_path})
            inputs.append({"type": "text", "text": user_prompt, "text_elements": []})
            turn_params: Dict[str, Any] = {"threadId": thread_id, "input": inputs}
            if effort:
                turn_params["effort"] = effort
            turn_id = self._request("turn/start", turn_params)["turn"]["id"]
            text, turn_usage = self._await_turn(box, thread_id, turn_id, timeout or 60.0, model=model)
            self.last_usage = turn_usage
            return text
        finally:
            if thread_id:
                with self._state_lock:
                    self._threads.pop(thread_id, None)
                self._notify("thread/unsubscribe", {"threadId": thread_id})
            if image_path:
                Path(image_path).unlink(missing_ok=True)

    @staticmethod
    def _extract_usage(payload: Optional[Dict[str, Any]], model: str = "") -> TokenUsage:
        if not isinstance(payload, dict):
            return TokenUsage()
        last = (payload.get("tokenUsage") or {}).get("last") if "tokenUsage" in payload else payload
        if not isinstance(last, dict):
            return TokenUsage()
        prompt = int(last.get("inputTokens") or last.get("prompt_tokens") or last.get("input_tokens") or 0)
        completion = int(last.get("outputTokens") or last.get("completion_tokens") or last.get("output_tokens") or 0)
        total = int(last.get("totalTokens") or last.get("total_tokens") or 0) or (prompt + completion)
        if total <= 0:
            return TokenUsage()
        return TokenUsage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total, model=model or "codex")

    def _await_turn(
        self, box: "queue.Queue[Any]", thread_id: str, turn_id: str, timeout: float, model: str = ""
    ) -> tuple[str, TokenUsage]:
        deadline = time.monotonic() + timeout
        final_text, deltas = None, []
        latest_usage = TokenUsage()
        while True:
            remaining = deadline - time.monotonic()
            try:
                msg = box.get(timeout=max(remaining, 0.01))
            except queue.Empty:
                self._notify("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                raise CodexError(f"Codex 调用超时 ({timeout:.0f}s)")
            if msg is _CLOSED:
                raise CodexError("Codex app-server 已退出")
            method, params = msg.get("method"), msg.get("params") or {}
            if method == "item/agentMessage/delta":
                deltas.append(params.get("delta", ""))
            elif method == "item/completed" and (params.get("item") or {}).get("type") == "agentMessage":
                final_text = params["item"].get("text", "")
            elif method == "thread/tokenUsage/updated":
                extracted = self._extract_usage(params, model=model)
                if not extracted.is_empty:
                    latest_usage = extracted
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") != "completed":
                    reason = (turn.get("error") or {}).get("message") or turn.get("status")
                    raise CodexError(f"Codex 回合未完成: {reason}")
                if latest_usage.is_empty:
                    extracted = self._extract_usage(turn.get("usage") or params.get("usage"), model=model)
                    if not extracted.is_empty:
                        latest_usage = extracted
                return (final_text if final_text is not None else "".join(deltas)), latest_usage

    @staticmethod
    def _write_image(image_base64: str) -> str:
        path = Path(tempfile.gettempdir()) / f"autotest-codex-{uuid.uuid4().hex}.png"
        path.write_bytes(base64.b64decode(image_base64))
        return str(path)


class CodexLogin:
    """在 Web 设置页发起 ChatGPT 登录：另起一个 app-server 调 account/login/start，拿到授权链接交给浏览器打开，
    再监听 account/login/completed / account/updated 判定结果。登录写入本机 ~/.codex，与 Codex 桌面版共用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server: Optional[CodexAppServer] = None
        self._status: Dict[str, Any] = {"state": "idle"}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def start(self) -> Dict[str, Any]:
        with self._lock:
            if self._status.get("state") == "waiting" and self._server and self._server.alive:
                return dict(self._status)
            if self._server:
                self._server.close()
            server = CodexAppServer(command=default_command(), on_notification=self._on_event)
            self._server = server
            self._status = {"state": "starting"}
        server._ensure_started()
        result = server._request("account/login/start", {"type": "chatgpt"})
        with self._lock:
            if self._status.get("state") == "starting":
                self._status = {"state": "waiting", "auth_url": result["authUrl"]}
            return dict(self._status)

    def _on_event(self, method: str, params: Dict[str, Any]) -> None:
        if method == "account/login/completed":
            done = {"state": "connected"} if params.get("success") else                 {"state": "failed", "message": params.get("error") or "授权未完成"}
        elif method == "account/updated" and params.get("authMode") == "chatgpt":
            done = {"state": "connected"}
        else:
            return
        with self._lock:
            if self._status.get("state") == "connected":
                return
            self._status = done
            server, self._server = self._server, None
        if done["state"] == "connected":
            invalidate_login_cache()
        if server:
            # 在读线程里回调，关闭进程交给新线程，避免读线程等待自身
            threading.Thread(target=server.close, daemon=True).start()


login_flow = CodexLogin()

_server: Optional[CodexAppServer] = None
_server_lock = threading.Lock()


def get_server() -> CodexAppServer:
    """进程内共享一个常驻 app-server（首次调用时才启动子进程）"""
    global _server
    with _server_lock:
        if _server is None:
            _server = CodexAppServer()
        return _server
