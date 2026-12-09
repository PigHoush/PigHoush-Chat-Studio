# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— MCP（Model Context Protocol）客户端。

零新增依赖：
- stdio 模式：subprocess + JSON-RPC 2.0（一行一条消息，UTF-8）
- http  模式：httpx（项目已有），兼容 application/json 与 text/event-stream

对外只暴露 McpManager 与 register_manager()；由 app.py 在启动时创建一个实例，
把各 server 的工具注册进 tools._MCP_TOOLS，之后与内置工具走同一个 execute_tool 入口。

行为约定（都是刻意设计的，别改成"更灵活"）：
1. config.json 的 mcp.enabled 为 false、或 servers 为空时，本模块不启动任何进程，
   现有行为一字不变。
2. 任何 server 连不上、启动失败、调用超时，只影响它自己：状态记在 status() 里，
   主服务和其它 server 照常工作。
3. stdio 子进程的 stdout 是协议通道，绝不能混入日志；stderr 全部写 _mcp_logs/<id>.log。
4. 工具统一以 `<tool_prefix>__<原名>` 注册，避免多个 server 的同名工具互相覆盖。
5. 写类工具（按名字推断）默认要用户二次确认，未确认时只返回预览、不执行。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

try:
    import httpx
except Exception:  # pragma: no cover - httpx 缺失时只影响 http 模式
    httpx = None  # type: ignore

import tools

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "pighoush-chat-studio", "version": "0.5.2"}
CONNECT_TIMEOUT = 15.0
CALL_TIMEOUT = 90.0

# 名字里出现这些词，判定为"会改东西"的工具，需要用户确认后才执行
_WRITE_HINTS = (
    "write", "delete", "remove", "move", "rename", "create", "edit", "patch",
    "exec", "run", "shell", "upload", "put", "mkdir", "rmdir", "kill",
    "apply", "commit", "install", "uninstall", "truncate", "append", "save",
    "unload", "release", "stop", "abort",
)


class McpError(RuntimeError):
    """MCP 连接或调用失败。"""


# ---------------------------------------------------------------- stdio 传输

class _StdioTransport:
    """stdio：把 server 作为子进程拉起，用 stdin/stdout 收发一行一条的 JSON-RPC。"""

    def __init__(self, cfg: dict, log_dir: Path):
        self.sid = cfg["id"]
        self.command = str(cfg.get("command") or "").strip()
        self.args = [str(a) for a in (cfg.get("args") or [])]
        self.env_extra = cfg.get("env") or {}
        self.cwd = cfg.get("cwd") or None
        self.log_path = Path(log_dir) / f"{self.sid}.log"
        self._proc: Optional[subprocess.Popen] = None
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._lock = threading.Lock()
        self._log_fp = None
        self._next_id = 0

    def _argv(self) -> list[str]:
        resolved = shutil.which(self.command) or self.command
        # Windows 上 npx / uvx 这类是 .cmd 包装，必须经 cmd.exe 才能执行
        if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", resolved, *self.args]
        return [resolved, *self.args]

    def start(self) -> None:
        if not self.command:
            raise McpError("stdio server 缺少 command")
        env = os.environ.copy()
        for k, v in self.env_extra.items():
            env[str(k)] = str(v)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fp = open(self.log_path, "a", encoding="utf-8", errors="replace")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                self._argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._log_fp,
                cwd=self.cwd,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=flags,
            )
        except FileNotFoundError as exc:
            raise McpError(f"找不到命令 {self.command}（{exc}）") from exc
        except Exception as exc:
            raise McpError(f"启动 {self.command} 失败：{exc}") from exc
        threading.Thread(
            target=self._reader, name=f"mcp-{self.sid}-read", daemon=True
        ).start()

    def _reader(self) -> None:
        """把 stdout 的每一行塞进队列；读端结束（进程退出）时放 None 作为哨兵。"""
        try:
            assert self._proc and self._proc.stdout
            for line in self._proc.stdout:
                self._q.put(line)
        except Exception:
            pass
        finally:
            self._q.put(None)

    def _write(self, obj: dict) -> None:
        if not self._proc or self._proc.poll() is not None or not self._proc.stdin:
            raise McpError("server 进程已退出")
        self._proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        with self._lock:
            self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method: str, params: Optional[dict] = None,
                timeout: float = CONNECT_TIMEOUT) -> dict:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            deadline = time.time() + timeout
            while True:
                remain = deadline - time.time()
                if remain <= 0:
                    raise McpError(f"{method} 响应超时（{timeout:.0f}s）")
                try:
                    line = self._q.get(timeout=min(remain, 1.0))
                except queue.Empty:
                    continue
                if line is None:
                    raise McpError("server 进程已关闭输出")
                text = line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except Exception:
                    # 非 JSON 输出（某些 server 会往 stdout 打日志），丢弃
                    continue
                if msg.get("id") != rid:
                    continue  # notification 或历史响应
                if "error" in msg:
                    err = msg.get("error") or {}
                    raise McpError(str(err.get("message") or err))
                return msg.get("result") or {}

    def close(self) -> None:
        try:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except Exception:
                    self._proc.kill()
        except Exception:
            pass
        finally:
            if self._log_fp:
                try:
                    self._log_fp.close()
                except Exception:
                    pass
                self._log_fp = None


# ---------------------------------------------------------------- http 传输

class _HttpTransport:
    """http：POST JSON-RPC，兼容普通 JSON 响应与 SSE 流。"""

    def __init__(self, cfg: dict):
        if httpx is None:
            raise McpError("http 模式需要 httpx，当前环境不可用")
        self.sid = cfg["id"]
        self.url = str(cfg.get("url") or "").strip()
        if not self.url:
            raise McpError("http server 缺少 url")
        self.headers = {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()}
        self.headers.setdefault("Accept", "application/json, text/event-stream")
        self.headers.setdefault("Content-Type", "application/json")
        self._client = httpx.Client(timeout=None, follow_redirects=True)
        self._next_id = 0
        self._session_id = ""

    def start(self) -> None:
        return None

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}}, CONNECT_TIMEOUT)

    def request(self, method: str, params: Optional[dict] = None,
                timeout: float = CONNECT_TIMEOUT) -> dict:
        self._next_id += 1
        payload = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
        return self._post(payload, timeout)

    def _post(self, payload: dict, timeout: float) -> dict:
        headers = dict(self.headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        try:
            resp = self._client.post(self.url, json=payload, headers=headers, timeout=timeout)
        except Exception as exc:
            raise McpError(f"请求 {self.url} 失败：{exc}") from exc
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if resp.status_code >= 400:
            raise McpError(f"HTTP {resp.status_code}：{resp.text[:200]}")
        rid = payload.get("id")
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            for raw in resp.text.splitlines():
                line = raw.strip()
                if not line.startswith("data:"):
                    continue
                try:
                    msg = json.loads(line[5:].strip())
                except Exception:
                    continue
                if rid is not None and msg.get("id") != rid:
                    continue
                if "error" in msg:
                    raise McpError(str((msg.get("error") or {}).get("message")))
                return msg.get("result") or {}
            raise McpError("SSE 流中未找到匹配的响应")
        try:
            msg = resp.json()
        except Exception as exc:
            raise McpError("响应不是合法 JSON") from exc
        if rid is None:
            return {}
        if isinstance(msg, dict) and "error" in msg:
            raise McpError(str((msg.get("error") or {}).get("message")))
        return (msg or {}).get("result") or {}


# ---------------------------------------------------------------- 单个 server

def _parse_release_chat(value: Any) -> Optional[set[str]]:
    """归一 release_chat 配置。

    None     = 该 server 的全部工具执行前都让位（一般不要这么配）
    set()    = 不让位
    {名字}   = 只有这几把工具执行前让位（推荐，例如只让 zimage_generate）
    """
    if value is True:
        return None
    if isinstance(value, str) and value.strip():
        return {value.strip()}
    if isinstance(value, (list, tuple, set)):
        return {str(v).strip() for v in value if str(v).strip()}
    return set()


class McpServer:
    """一个 MCP server 的连接与调用。"""

    def __init__(self, cfg: dict, log_dir: Path):
        self.cfg = cfg
        self.id = str(cfg.get("id") or "").strip()
        self.name = str(cfg.get("name") or self.id)
        self.prefix = str(cfg.get("tool_prefix") or self.id).strip()
        self.transport_kind = str(cfg.get("transport") or "stdio").lower()
        self.confirm_mode = str(cfg.get("confirm_mode") or "auto").lower()
        # 出图、渲染这类要吃满显存的 server：执行其工具前可让对话模型先退出显存
        self.release_chat = _parse_release_chat(cfg.get("release_chat"))
        # 出图、渲染这类工具可能跑几分钟，允许按 server 单独放宽调用超时
        try:
            self.timeout = float(cfg.get("timeout") or CALL_TIMEOUT)
        except (TypeError, ValueError):
            self.timeout = CALL_TIMEOUT
        self.tools: list[dict] = []
        self.error = ""
        self.ready = False
        self.server_info: dict = {}
        self.transport: Any = (
            _HttpTransport(cfg) if self.transport_kind == "http" else _StdioTransport(cfg, log_dir)
        )

    def connect(self) -> dict:
        self.transport.start()
        res = self.transport.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "clientInfo": CLIENT_INFO,
            },
            timeout=CONNECT_TIMEOUT,
        )
        self.server_info = res.get("serverInfo") or {}
        try:
            self.transport.notify("notifications/initialized")
        except Exception:
            # 部分 server 不认这个通知，忽略即可
            pass
        self.ready = True
        return res

    def list_tools(self) -> list[dict]:
        res = self.transport.request("tools/list", {}, timeout=CONNECT_TIMEOUT)
        self.tools = res.get("tools") or []
        return self.tools

    def call_tool(self, name: str, arguments: dict, timeout: Optional[float] = None) -> dict:
        return self.transport.request(
            "tools/call", {"name": name, "arguments": arguments or {}},
            timeout=timeout if timeout is not None else self.timeout,
        )

    def close(self) -> None:
        try:
            self.transport.close()
        except Exception:
            pass
        self.ready = False


def _needs_confirm(tool_name: str, mode: str) -> bool:
    """按配置与工具名推断是否需要二次确认。"""
    if mode == "always":
        return True
    if mode == "never":
        return False
    low = (tool_name or "").lower()
    return any(h in low for h in _WRITE_HINTS)


def _result_to_text(result: dict) -> str:
    """把 MCP 的 content 数组拼成模型能读的纯文本。"""
    if not isinstance(result, dict):
        return str(result)
    parts: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, str):
            parts.append(item)
            continue
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text") or ""))
        elif kind == "image":
            parts.append(f"[图片 {item.get('mimeType') or ''}]".strip())
        elif kind == "resource":
            res = item.get("resource") or {}
            parts.append(str(res.get("text") or res.get("uri") or "[资源]"))
        else:
            parts.append(f"[{kind}]")
    text = "\n".join(p for p in parts if p).strip()
    if result.get("isError"):
        return "工具返回错误：" + (text or "未知错误")
    return text or "（工具没有返回内容）"


def _make_handler(server: McpServer, raw_name: str, full_name: str, need_confirm: bool):
    """生成符合 tools.execute_tool 签名的处理函数。"""

    def _handler(args: dict, workspace_id: Optional[str] = None,
                 confirmed: bool = False) -> dict:
        if need_confirm and not confirmed:
            return {
                "answer": f"外部 MCP 工具 {full_name} 待确认，尚未执行。",
                "needs_confirm": True,
                "path": None,
                "preview": json.dumps(args or {}, ensure_ascii=False)[:200],
                "exists": None,
            }
        try:
            res = server.call_tool(raw_name, args or {})
        except Exception as exc:  # noqa: BLE001
            return {"answer": f"MCP 工具调用失败：{exc}", "error": str(exc)}
        return {
            "answer": _result_to_text(res),
            "server": server.id,
            "tool": raw_name,
            "is_error": bool(res.get("isError")) if isinstance(res, dict) else False,
        }

    return _handler


# ---------------------------------------------------------------- 管理器

class McpManager:
    """负责把 config 里声明的 server 全部接上，并把工具注册进 tools。"""

    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self.servers: dict[str, McpServer] = {}
        self.started = False
        self.loading = False
        self.loaded_at = 0.0
        self.last_error = ""
        self._lock = threading.Lock()
        # 声明了 release_chat 的 server 下所有工具全名，执行前需让出显存
        self._release_tools: set[str] = set()

    # ---- 启动
    def start_async(self, base_dir: Path) -> None:
        """后台启动，绝不阻塞主服务；配置未启用时什么都不做。"""
        if not self.cfg.get("enabled"):
            return
        if self.loading or self.started:
            return
        threading.Thread(
            target=self._boot, args=(base_dir,), name="mcp-boot", daemon=True
        ).start()

    def _boot(self, base_dir: Path) -> None:
        self.loading = True
        log_dir = Path(base_dir) / "_mcp_logs"
        try:
            for cfg in (self.cfg.get("servers") or []):
                sid = str(cfg.get("id") or "").strip()
                if not sid or not cfg.get("enabled", True):
                    continue
                server = McpServer(cfg, log_dir)
                try:
                    server.connect()
                    tlist = server.list_tools()
                    self._register(server, tlist)
                    self.servers[sid] = server
                except Exception as exc:  # noqa: BLE001
                    server.error = f"{type(exc).__name__}: {exc}"
                    self.servers[sid] = server
                    try:
                        server.close()
                    except Exception:
                        pass
        finally:
            self.loading = False
            self.started = True
            self.loaded_at = time.time()

    # ---- 注册工具
    def _register(self, server: McpServer, tlist: list[dict]) -> None:
        for item in tlist:
            raw = str(item.get("name") or "").strip()
            if not raw:
                continue
            full = f"{server.prefix}__{raw}" if server.prefix else raw
            if server.release_chat is None or raw in (server.release_chat or ()):
                self._release_tools.add(full)
            schema = item.get("inputSchema") or {"type": "object", "properties": {}}
            need_confirm = _needs_confirm(raw, server.confirm_mode)
            definition = {
                "name": full,
                "description": (item.get("description") or f"{server.name} 提供的工具 {raw}").strip(),
                "parameters": schema,
                "needs_confirm": need_confirm,
                "mcp": {"server": server.id, "tool": raw},
            }
            tools.register_mcp_tool(full, definition, _make_handler(server, raw, full, need_confirm))

    # ---- 显存让位
    def should_release_chat(self, tool_name: str) -> bool:
        """该工具执行前是否需要把对话模型请出显存。

        由 server 配置的 release_chat 决定：出图、渲染这类独占显存的工具打开，
        普通查询类工具保持关闭，避免每调一次都要重载 6GB 权重。
        """
        return tool_name in self._release_tools

    # ---- 状态
    def status(self) -> dict[str, Any]:
        servers = []
        total = 0
        for s in self.servers.values():
            total += len(s.tools)
            servers.append({
                "id": s.id,
                "name": s.name,
                "transport": s.transport_kind,
                "ready": s.ready,
                "error": s.error,
                "tool_count": len(s.tools),
                "tools": [t.get("name") for t in s.tools][:100],
                "server_info": s.server_info,
            })
        return {
            "enabled": bool(self.cfg.get("enabled")),
            "loading": self.loading,
            "started": self.started,
            "loaded_at": self.loaded_at,
            "last_error": self.last_error,
            "server_count": len(servers),
            "tool_total": total,
            "servers": servers,
        }

    # ---- 重载
    def reload(self, base_dir: Path) -> dict[str, Any]:
        with self._lock:
            for s in self.servers.values():
                try:
                    s.close()
                except Exception:
                    pass
            self.servers.clear()
            tools.clear_mcp_tools()
            self._release_tools.clear()
            self.started = False
            self.loading = False
        self.start_async(base_dir)
        return {"ok": True, "started": bool(self.cfg.get("enabled"))}


_MANAGER: Optional[McpManager] = None


def get_manager() -> Optional[McpManager]:
    return _MANAGER


def should_release_chat(tool_name: str) -> bool:
    """模块级便捷入口：该工具执行前是否要让出显存。

    未启用 MCP 或还没连上时恒为 False，调用方无需判空。
    """
    mgr = get_manager()
    return bool(mgr and mgr.should_release_chat(tool_name))


def register_manager(cfg: dict, base_dir: Path) -> McpManager:
    """app.py 启动时调用一次。"""
    global _MANAGER
    _MANAGER = McpManager(cfg or {})
    _MANAGER.start_async(base_dir)
    return _MANAGER