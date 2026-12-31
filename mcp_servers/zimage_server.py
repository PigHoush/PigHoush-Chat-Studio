#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Z-Image MCP Server

把 PigHoush Z-Image Studio 的 HTTP 接口包成 MCP 工具，供任何 MCP 客户端调用。

传输为 stdio：stdin 每行读一条 JSON-RPC，stdout 回一行 JSON。
**stdout 是协议通道，日志一律写 stderr。**

环境变量：
    ZIMAGE_BASE         网关地址，默认 http://127.0.0.1:8813
    ZIMAGE_TIMEOUT      单次生成超时秒数，默认 600（首次生成要加载模型）
    ZIMAGE_HOME         Z-Image 工程根，默认 D:\\PigHoush Studio WebUI\\PigHoush Z-Image Studio
    ZIMAGE_AUTOSTART    1/0，出图前发现网关没起是否自动拉起，默认 1
    ZIMAGE_BOOT_TIMEOUT 等网关就绪的上限秒数，默认 180

出图前会先探活；没在跑就自己把 8813 壳拉起来（隐藏窗口、不开浏览器），
壳再按自身 config 的 auto_start_backend 拉起 8000 推理后端。

依赖：仅标准库。目标端 Python 3.9+。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE = (os.environ.get("ZIMAGE_BASE") or "http://127.0.0.1:8813").rstrip("/")
GEN_TIMEOUT = float(os.environ.get("ZIMAGE_TIMEOUT") or 600)
FAST_TIMEOUT = 15.0

_CHAT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _default_zimage_home() -> str:
    """按可搬迁约定探测 Z-Image 工程：优先包内 runtime/zimage-studio，其次同级 Z-Image Studio。
    都没有时返回包内候选，让调用方报「没装 Z-Image」，而不是指向别的工程的绝对路径。"""
    cands = [
        os.path.join(_CHAT_ROOT, "runtime", "zimage-studio"),
        os.path.join(os.path.dirname(_CHAT_ROOT), "PigHoush Z-Image Studio"),
    ]
    for c in cands:
        if os.path.isdir(c):
            return c
    return cands[0]

HOME = (os.environ.get("ZIMAGE_HOME") or _default_zimage_home()).rstrip("\\/")
AUTOSTART = (os.environ.get("ZIMAGE_AUTOSTART") or "1").strip().lower() \
    not in ("0", "false", "no", "off")
BOOT_TIMEOUT = float(os.environ.get("ZIMAGE_BOOT_TIMEOUT") or 180)
LOCK_STALE = 300.0   # 残留锁超过这么久就当死锁回收

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "pighoush-zimage", "version": "0.2.0"}


def log(*args: Any) -> None:
    print(*args, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- HTTP

def _request(path: str, payload: dict | None = None, timeout: float = FAST_TIMEOUT,
             method: str | None = None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    return urllib.request.urlopen(req, timeout=timeout)


def _get_json(path: str, timeout: float = FAST_TIMEOUT) -> dict:
    with _request(path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------- 自启

_LOCK = Path(__file__).resolve().parent.parent / "_mcp_logs" / "zimage_launch.lock"
_LAUNCH_LOG = Path(__file__).resolve().parent.parent / "_mcp_logs" / "zimage_launch.log"


def _probe(timeout: float = 2.0) -> bool:
    """只探壳（/api/info 不依赖推理后端），壳在不在是唯一判断依据。"""
    try:
        _get_json("/api/info", timeout=timeout)
        return True
    except Exception:
        return False


def _spawn() -> str:
    """拉起 8813 壳：隐藏窗口、不开浏览器、不继承管道。返回失败原因，成功给空串。"""
    py = os.path.join(HOME, "backend", "Z-Image-diffusers", ".glut", "python.exe")
    app_py = os.path.join(HOME, "app.py")
    if not os.path.isfile(app_py):
        return f"找不到 {app_py}，检查 ZIMAGE_HOME 是否指向 Z-Image 工程目录。"
    if not os.path.isfile(py):
        return f"找不到 Z-Image 便携 Python：{py}"

    CREATE_NO_WINDOW = 0x08000000          # 不弹控制台黑窗
    CREATE_NEW_PROCESS_GROUP = 0x00000200  # 别让 Ctrl+C / 父进程组带走它
    flags = (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    try:
        _LAUNCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        fh = open(_LAUNCH_LOG, "ab")
        subprocess.Popen(
            [py, app_py], cwd=HOME,
            stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
            creationflags=flags, close_fds=True,
        )
        fh.close()   # 子进程已持有句柄
    except Exception as e:
        return f"拉起 Z-Image 失败：{type(e).__name__}: {e}"
    return ""


def ensure_service() -> tuple[bool, str]:
    """确保 8813 壳在跑。返回 (是否就绪, 给用户看的说明)。"""
    if _probe():
        return True, ""
    if not AUTOSTART:
        return False, (f"Z-Image 网关 {BASE} 没在运行，且自动启动已关闭"
                       "（ZIMAGE_AUTOSTART=0）。手动双击 Z-Image 的启动 bat 再试。")

    got_lock = False
    noted = ""
    try:
        _LOCK.parent.mkdir(parents=True, exist_ok=True)
        if _LOCK.exists() and (time.time() - _LOCK.stat().st_mtime) > LOCK_STALE:
            _LOCK.unlink(missing_ok=True)      # 上次拉起没收拾干净的残留锁
        try:
            fd = os.open(str(_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            noted = "另一个调用正在启动 Z-Image，等它起来。"
        else:
            os.write(fd, f"{os.getpid()} {time.time():.0f}".encode("ascii"))
            os.close(fd)
            got_lock = True
    except Exception as e:
        log("锁文件异常（继续尝试拉起）:", e)

    started = time.time()
    if got_lock:
        noted = "8813 没在运行，正在自动启动 Z-Image Studio…"
        log("[zimage-mcp]", noted)
        err = _spawn()
        if err:
            _LOCK.unlink(missing_ok=True)
            return False, err

    deadline = time.time() + BOOT_TIMEOUT
    while time.time() < deadline:
        if _probe():
            spent = time.time() - started
            if got_lock:
                _LOCK.unlink(missing_ok=True)
            log(f"[zimage-mcp] 8813 已就绪，用时 {spent:.1f}s")
            if spent < 1.0:
                return True, ""
            return True, f"已自动启动 Z-Image 服务，{spent:.0f} 秒就绪"
        time.sleep(1.0)

    if got_lock:
        _LOCK.unlink(missing_ok=True)
    return False, (f"自动启动 Z-Image 后等了 {BOOT_TIMEOUT:.0f} 秒仍未就绪。"
                   f"看 {_LAUNCH_LOG} 与 {HOME}\\ 下的报错。")


# ---------------------------------------------------------------- 工具

TOOLS: list[dict[str, Any]] = [
    {
        "name": "zimage_generate",
        "description": (
            "用 Z-Image 文生图。返回生成图片的本地绝对路径、尺寸、随机种子与耗时。"
            "适合出概念图、分镜画面、封面底图。服务没在运行时会自动把它拉起来，"
            "后端模型首次调用需加载（几十秒）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "画面描述。用短语和逗号分句，写清主体、场景、光线、镜头、风格。"},
                "width": {"type": "integer", "description": "宽，默认 768", "default": 768},
                "height": {"type": "integer", "description": "高，默认 768", "default": 768},
                "steps": {"type": "integer", "description": "推理步数，Turbo 模型 8-10 步即可，默认 9", "default": 9},
                "batch": {"type": "integer", "description": "一次生成几张，1-4，默认 1", "default": 1},
                "seed": {"type": "integer", "description": "随机种子，-1 表示随机；复现某张图时填它返回的 seed", "default": -1},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "zimage_status",
        "description": "查看 Z-Image 后端状态：是否已加载、显存是否占用、输出目录在哪。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zimage_history",
        "description": "列出最近生成的图片记录（路径、提示词、种子、时间），用于挑图或复现某张。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数，默认 10", "default": 10},
                "only_favorite": {"type": "boolean", "description": "只看收藏过的", "default": False},
            },
        },
    },
    {
        "name": "zimage_unload",
        "description": "卸载 Z-Image 后端并释放显存。出图告一段落后调用，把显卡让给别的任务。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _abs_path(output_dir: str, fname: str) -> str:
    if not output_dir:
        return fname
    sep = "" if output_dir.endswith(("/", "\\")) else os.sep
    return output_dir + sep + fname


def tool_generate(args: dict) -> tuple[str, bool]:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return "prompt 不能为空。", True

    # 出图前先把网关拉起来：这是唯一会自动启动服务的入口
    ready, boot_note = ensure_service()
    if not ready:
        return f"图片生成失败：{boot_note}", True

    payload = {
        "prompt": prompt,
        "width": int(args.get("width") or 768),
        "height": int(args.get("height") or 768),
        "num_inference_steps": int(args.get("steps") or 9),
        "batch_images": max(1, min(4, int(args.get("batch") or 1))),
        "seed": int(args.get("seed") if args.get("seed") is not None else -1),
        "lora": [],
        "lora_weights": "1.0",
    }

    # 先把输出目录取出来，后面拼绝对路径用
    output_dir = ""
    try:
        output_dir = str(_get_json("/api/info").get("output_dir") or "")
    except Exception as e:  # 取不到不影响生成，只是路径会短
        log("取 output_dir 失败:", e)

    started = time.time()
    images: list[dict[str, Any]] = []
    messages: list[str] = []

    try:
        with _request("/api/generate/stream", payload, timeout=GEN_TIMEOUT) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    messages.append(line[:200])
                    continue
                if isinstance(obj, dict) and obj.get("image"):
                    _fn = str(obj.get("fname") or "")
                    images.append({
                        "path": _abs_path(output_dir, _fn),
                        "fname": _fn,
                        # 网关把 output 挂成 /output 静态目录，这个地址浏览器能直接开
                        "url": f"{BASE}/output/{urllib.parse.quote(_fn)}",
                        "seed": obj.get("seed"),
                    })
                elif isinstance(obj, dict) and obj.get("message"):
                    messages.append(str(obj["message"])[:300])
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        return f"Z-Image 接口返回 {e.code}：{body or e.reason}", True
    except Exception as e:
        return (f"请求 Z-Image 失败（{type(e).__name__}: {e}）。"
                f"网关 {BASE} 已探活通过，问题在推理后端，看 Z-Image 自己的日志。"), True

    elapsed = time.time() - started
    if not images:
        detail = "；".join(messages[-3:]) if messages else "没有返回任何图片"
        return f"生成失败：{detail}", True

    lines = [
        f"已生成 {len(images)} 张（{payload['width']}×{payload['height']}，"
        f"{payload['num_inference_steps']} 步，{elapsed:.1f} 秒）"
    ]
    if boot_note:
        if elapsed >= 30:
            lines.append(f"（{boot_note}；首次出图含模型加载，这 {elapsed:.0f} 秒里大部分是加载时间，"
                         f"之后每张只要几秒）")
        else:
            lines.append(f"（{boot_note}）")
    for i, it in enumerate(images, 1):
        seed_part = f"，seed {it['seed']}" if it.get("seed") is not None else ""
        lines.append(f"{i}. {it['path']}{seed_part}")
        # 带上可访问地址：客户端据此在对话里直接把图显示出来，不必再开另一个页面
        if it.get("url"):
            lines.append(f"   图片地址：{it['url']}")
    if messages:
        lines.append("附加信息：" + "；".join(messages[-2:])[:300])
    return "\n".join(lines), False


def tool_status(args: dict) -> tuple[str, bool]:
    try:
        info = _get_json("/api/info")
    except Exception as e:
        return (f"连不上 Z-Image 网关（{type(e).__name__}: {e}）。地址 {BASE}。"
                "服务没开——直接让它出图就行，生成时会自动启动。", True)
    st = info.get("backend_state") or {}
    healthy = bool(st.get("healthy"))
    lines = [
        f"后端状态：{'已加载，可出图' if healthy else '未加载（首次生成会自动加载）'}"
    ]
    if st.get("status"):
        lines.append(f"进程状态：{st['status']}")
    if st.get("msg"):
        lines.append(f"消息：{st['msg']}")
    if info.get("output_dir"):
        lines.append(f"输出目录：{info['output_dir']}")
    return "\n".join(lines), False


def tool_history(args: dict) -> tuple[str, bool]:
    limit = max(1, min(50, int(args.get("limit") or 10)))
    only_fav = bool(args.get("only_favorite"))
    try:
        data = _get_json("/api/history", timeout=30)
    except Exception as e:
        return f"读取历史失败（{type(e).__name__}: {e}）。", True
    items = data.get("items") or []
    if only_fav:
        items = [x for x in items if x.get("favorite")]
    if not items:
        return "没有生成记录。", False
    try:
        output_dir = str(_get_json("/api/info").get("output_dir") or "")
    except Exception:
        output_dir = ""
    out = [f"最近 {min(limit, len(items))} 条："]
    for i, it in enumerate(items[:limit], 1):
        path = _abs_path(output_dir, str(it.get("fname") or ""))
        prompt = str(it.get("prompt") or "")[:60]
        ts = it.get("created_at") or 0
        when = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""
        out.append(f"{i}. {path}｜{when}｜seed {it.get('seed')}｜{prompt}")
    return "\n".join(out), False


def tool_unload(args: dict) -> tuple[str, bool]:
    try:
        with _request("/api/unload", {}, timeout=30) as resp:
            resp.read()
    except Exception as e:
        return f"卸载失败（{type(e).__name__}: {e}）。", True
    return "已请求卸载，显存释放。下次生成会自动重新加载。", False


HANDLERS = {
    "zimage_generate": tool_generate,
    "zimage_status": tool_status,
    "zimage_history": tool_history,
    "zimage_unload": tool_unload,
}


# ---------------------------------------------------------------- 协议

def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method in ("notifications/initialized", "initialized"):
        return None  # 通知不需要回

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if fn is None:
            return {
                "jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601, "message": f"未知工具: {name}"},
            }
        try:
            text, is_err = fn(args if isinstance(args, dict) else {})
        except Exception as e:
            text, is_err = f"工具执行异常：{type(e).__name__}: {e}", True
        return {
            "jsonrpc": "2.0", "id": msg_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": is_err},
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if msg_id is None:
        return None
    return {
        "jsonrpc": "2.0", "id": msg_id,
        "error": {"code": -32601, "message": f"不支持的方法: {method}"},
    }


def main() -> None:
    try:
        sys.stdin.reconfigure(encoding="utf-8")   # type: ignore[attr-defined]
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    log(f"[zimage-mcp] 启动，网关 {BASE}，生成超时 {GEN_TIMEOUT:.0f}s")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as e:
            log("非法 JSON:", e)
            continue
        try:
            reply = handle(msg)
        except Exception as e:
            log("处理异常:", e)
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": str(e)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()