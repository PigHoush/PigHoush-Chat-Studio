#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""OmniVoice TTS MCP Server

把 PigHoush Voice Studio 的 OmniVoice 子后端（默认 8810）的 HTTP 接口包成 MCP 工具，
供 Chat Studio 之类的 MCP 客户端调用：一句文本 → 一段可播放的 wav。

传输为 stdio：stdin 每行读一条 JSON-RPC，stdout 回一行 JSON。
**stdout 是协议通道，日志一律写 stderr。**

环境变量：
    VOICE_BASE          OmniVoice 地址，默认 http://127.0.0.1:8810
    VOICE_TIMEOUT       单次生成超时秒数，默认 300（首次生成要加载模型）
    VOICE_HOME          OmniVoice 子工程目录，默认
                        D:\\PigHoush Studio WebUI\\PigHoush Voice Studio\\omni
    VOICE_AUTOSTART     1/0，合成前发现服务没起是否自动拉起，默认 1
    VOICE_BOOT_TIMEOUT  等就绪的上限秒数，默认 180

合成前会先探活；没在跑就自己把 8810 拉起来（隐藏窗口、不开浏览器）。
只拉 omni 这一个引擎，不动 8816 壳与 vox / asr / cover。

接口契约（照 omni/app.py 的代码路径核实，不是猜的）：
    POST /api/generate   body=GenReq(text/mode/language/ref_audio/ref_text/instruct/
                                    num_step/guidance_scale/speed/denoise/preprocess/
                                    postprocess/format)  -> {"task_id": "...", "status": "pending"}
    GET  /api/queue      -> {"items": [{id, status: pending|running|done|error, stage,
                                       error, url, fname, format, ...}]}
    产物地址 /output/<fname> 由 StaticFiles 挂载，浏览器可直接播放 。

依赖：仅标准库。目标端 Python 3.9+。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE = (os.environ.get("VOICE_BASE") or "http://127.0.0.1:8810").rstrip("/")
GEN_TIMEOUT = float(os.environ.get("VOICE_TIMEOUT") or 300)
FAST_TIMEOUT = 15.0
POLL_INTERVAL = 1.0

_CHAT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _default_voice_home() -> str:
    """按可搬迁约定探测 omni 引擎目录：优先包内 runtime/omni，其次同级 Voice Studio。
    两边都没有时返回包内候选，让调用方给出「没装语音引擎」的明确提示，而不是指向别的工程的绝对路径。"""
    cands = [
        os.path.join(_CHAT_ROOT, "runtime", "omni"),
        os.path.join(os.path.dirname(_CHAT_ROOT), "PigHoush Voice Studio", "omni"),
    ]
    for c in cands:
        if os.path.isdir(c):
            return c
    return cands[0]

HOME = (os.environ.get("VOICE_HOME") or _default_voice_home()).rstrip("\\/")
AUTOSTART = (os.environ.get("VOICE_AUTOSTART") or "1").strip().lower() \
    not in ("0", "false", "no", "off")
BOOT_TIMEOUT = float(os.environ.get("VOICE_BOOT_TIMEOUT") or 180)
LOCK_STALE = 300.0

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "pighoush-voice", "version": "0.2.0"}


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


def _post_json(path: str, payload: dict, timeout: float = FAST_TIMEOUT) -> dict:
    with _request(path, payload, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------- 自启

_LOCK = Path(__file__).resolve().parent.parent / "_mcp_logs" / "voice_launch.lock"
_LAUNCH_LOG = Path(__file__).resolve().parent.parent / "_mcp_logs" / "voice_launch.log"


def _probe(timeout: float = 2.0) -> bool:
    try:
        _get_json("/api/info", timeout=timeout)
        return True
    except Exception:
        return False


def _spawn() -> str:
    """只拉起 omni 引擎（8810）：隐藏窗口、不开浏览器。返回失败原因，成功给空串。"""
    py = os.path.join(HOME, "MWAI", "python.exe")
    app_py = os.path.join(HOME, "app.py")
    if not os.path.isfile(app_py):
        return f"找不到 {app_py}，检查 VOICE_HOME 是否指向 omni 目录。"
    if not os.path.isfile(py):
        return f"找不到 OmniVoice 的 Python：{py}"

    CREATE_NO_WINDOW = 0x08000000
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    flags = (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    try:
        _LAUNCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        fh = open(_LAUNCH_LOG, "ab")
        subprocess.Popen(
            [py, app_py], cwd=HOME,
            stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
            creationflags=flags, close_fds=True,
        )
        fh.close()
    except Exception as e:
        return f"拉起 OmniVoice 失败：{type(e).__name__}: {e}"
    return ""


def ensure_service() -> tuple[bool, str]:
    """确保 8810 在跑。返回 (是否就绪, 给用户看的说明)。"""
    if _probe():
        return True, ""
    if not AUTOSTART:
        return False, (f"OmniVoice 网关 {BASE} 没在运行，且自动启动已关闭"
                       "（VOICE_AUTOSTART=0）。手动启动 Voice Studio 再试。")

    got_lock = False
    try:
        _LOCK.parent.mkdir(parents=True, exist_ok=True)
        if _LOCK.exists() and (time.time() - _LOCK.stat().st_mtime) > LOCK_STALE:
            _LOCK.unlink(missing_ok=True)
        try:
            fd = os.open(str(_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pass
        else:
            os.write(fd, f"{os.getpid()} {time.time():.0f}".encode("ascii"))
            os.close(fd)
            got_lock = True
    except Exception as e:
        log("锁文件异常（继续尝试拉起）:", e)

    started = time.time()
    if got_lock:
        log("[voice-mcp] 8810 没在运行，正在自动启动 OmniVoice…")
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
            log(f"[voice-mcp] 8810 已就绪，用时 {spent:.1f}s")
            if spent < 1.0:
                return True, ""
            return True, f"已自动启动 OmniVoice，{spent:.0f} 秒就绪"
        time.sleep(1.0)

    if got_lock:
        _LOCK.unlink(missing_ok=True)
    return False, (f"自动启动 OmniVoice 后等了 {BOOT_TIMEOUT:.0f} 秒仍未就绪。"
                   f"看 {_LAUNCH_LOG} 与 {HOME} 下的报错。")


# ---------------------------------------------------------------- 工具

TOOLS: list[dict[str, Any]] = [
    {
        "name": "voice_speak",
        "description": (
            "把一段文本合成语音（OmniVoice 本地 TTS），返回可播放的音频地址。"
            "适合朗读台词、口播稿、旁白；服务没在运行时会自动把它拉起来，"
            "首次调用要加载模型，可能等几十秒。"
            "想指定音色时先调 voice_voices 拿参考音频文件名，再填 voice。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要合成的文本，中文直接写"},
                "voice": {"type": "string", "description": "参考音频文件名（见 voice_voices 返回的 files）；留空用模型默认音色"},
                "language": {"type": "string", "description": "语种，Auto / Chinese / English 等，默认 Auto"},
                "speed": {"type": "number", "description": "语速，1.0 为正常，默认 1.0"},
                "instruct": {"type": "string", "description": "音色或情绪指令，可选，例如「低沉男声、语速偏慢」"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "voice_voices",
        "description": "列出 OmniVoice 可用的参考音色（上传的参考音频文件名、时长）与已保存的预设。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "voice_status",
        "description": "查看 OmniVoice 后端状态：模型是否已加载、显存占用、队列里有没有在跑的任务。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _audio_url(path: str) -> str:
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return BASE + (path if path.startswith("/") else "/" + path)


def _wait_task(task_id: str) -> dict:
    """轮询 /api/queue 直到该任务 done / error / 超时。"""
    deadline = time.time() + GEN_TIMEOUT
    last_stage = ""
    while time.time() < deadline:
        try:
            data = _get_json("/api/queue", timeout=15)
        except Exception as e:  # 单次轮询失败不致命，继续等
            log("queue 轮询失败:", e)
            time.sleep(POLL_INTERVAL)
            continue
        for t in data.get("items") or []:
            if t.get("id") != task_id:
                continue
            status = t.get("status")
            stage = str(t.get("stage") or "")
            if stage and stage != last_stage:
                last_stage = stage
                log(f"任务 {task_id} 阶段：{stage}")
            if status == "done":
                return t
            if status == "error":
                raise RuntimeError(str(t.get("error") or "生成失败"))
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"等待超过 {GEN_TIMEOUT:.0f} 秒仍没完成")


def tool_speak(args: dict) -> tuple[str, bool]:
    text = str(args.get("text") or "").strip()
    if not text:
        return "text 不能为空。", True

    # 合成前先把 8810 拉起来：这是唯一会自动启动服务的入口
    ready, boot_note = ensure_service()
    if not ready:
        return f"语音合成失败：{boot_note}", True

    payload: dict[str, Any] = {
        "text": text,
        "mode": "clone",
        "language": str(args.get("language") or "Auto"),
        "format": "wav",
    }
    voice = str(args.get("voice") or "").strip()
    if voice:
        payload["ref_audio"] = voice
    speed = args.get("speed")
    if speed is not None:
        try:
            payload["speed"] = float(speed)
        except (TypeError, ValueError):
            pass
    instruct = str(args.get("instruct") or "").strip()
    if instruct:
        payload["instruct"] = instruct

    started = time.time()
    try:
        task = _post_json("/api/generate", payload, timeout=30)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        return f"OmniVoice 接口返回 {e.code}：{body or e.reason}", True
    except Exception as e:
        return f"请求 OmniVoice 失败（{type(e).__name__}: {e}）。网关 {BASE} 已探活通过，问题在引擎内部。", True

    task_id = str(task.get("task_id") or "")
    if not task_id:
        return f"OmniVoice 没有返回 task_id：{task}", True

    try:
        done = _wait_task(task_id)
    except RuntimeError as e:
        return f"生成失败：{e}", True
    except TimeoutError as e:
        return f"生成超时：{e}", True

    elapsed = time.time() - started
    url = _audio_url(str(done.get("url") or ""))
    fname = str(done.get("fname") or "")
    if not url:
        return "任务已完成，但没有返回音频地址。", True

    lines = [
        f"已合成语音（{len(text)} 字，{elapsed:.1f} 秒）",
        f"文件名：{fname}",
        # 这一行是给客户端渲染播放器用的：前端按 http 地址直接出 audio 控件
        f"音频地址：{url}",
    ]
    if boot_note:
        if elapsed >= 30:
            lines.append(f"（{boot_note}；首次合成含模型加载，这 {elapsed:.0f} 秒里大部分是加载时间，"
                         f"之后每句只要几秒）")
        else:
            lines.append(f"（{boot_note}）")
    return "\n".join(lines), False


def tool_voices(args: dict) -> tuple[str, bool]:
    lines: list[str] = []
    try:
        info = _get_json("/api/references/info", timeout=30)
    except Exception as e:
        log("references/info 失败，退回 /api/references:", e)
        try:
            info = _get_json("/api/references", timeout=30)
        except Exception as e2:
            return (f"连不上 OmniVoice（{type(e2).__name__}: {e2}）。地址 {BASE}。"
                    "服务没开——合成时会自动启动。", True)

    refs = info.get("items") if isinstance(info, dict) else None
    if refs is None and isinstance(info, dict):
        refs = [{"name": f} for f in (info.get("files") or [])]
    if refs:
        lines.append("参考音色：")
        for i, r in enumerate(refs[:20], 1):
            name = r.get("name") or r.get("fname") or ""
            dur = r.get("duration")
            part = f"{i}. {name}"
            if dur:
                part += f"（{dur} 秒）"
            lines.append(part)
    else:
        lines.append("还没有参考音色（未上传参考音频，只能用模型默认音色）。")

    try:
        presets = _get_json("/api/presets", timeout=30).get("items") or []
    except Exception:
        presets = []
    if presets:
        lines.append("预设：")
        for i, p in enumerate(presets[:20], 1):
            lines.append(f"{i}. {p.get('name') or ''}｜mode {p.get('mode') or ''}")
    return "\n".join(lines), False


def tool_status(args: dict) -> tuple[str, bool]:
    try:
        info = _get_json("/api/info", timeout=30)
    except Exception as e:
        return (f"连不上 OmniVoice（{type(e).__name__}: {e}）。地址 {BASE}。"
                "服务没开——直接让它配音就行，合成时会自动启动。", True)

    lines = [f"后端：{BASE}"]
    loaded = info.get("model_loaded")
    if loaded is None:
        loaded = info.get("loaded")
    if loaded is not None:
        lines.append(f"模型：{'已加载' if loaded else '未加载（首次生成会自动加载）'}")
    if info.get("gpu"):
        lines.append(f"显卡：{info['gpu']}")
    try:
        q = _get_json("/api/queue", timeout=15).get("items") or []
        busy = [t for t in q if t.get("status") in ("pending", "running")]
        lines.append(f"队列：{len(busy)} 个任务在跑" if busy else "队列：空闲")
        for t in busy[:3]:
            lines.append(f"  · {t.get('id')}｜{t.get('stage') or t.get('status')}")
    except Exception:
        pass
    return "\n".join(lines), False


HANDLERS = {
    "voice_speak": tool_speak,
    "voice_voices": tool_voices,
    "voice_status": tool_status,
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
        return None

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
    log(f"[voice-mcp] 启动，OmniVoice {BASE}，生成超时 {GEN_TIMEOUT:.0f}s")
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
