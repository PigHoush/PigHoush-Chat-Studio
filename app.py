# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— FastAPI 入口。

纯文字连续对话 + 本地 VL 看图理解；不依赖常驻 ComfyUI 画图实例。
"""
import asyncio
import base64
import io
import ipaddress
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlparse

import psutil
import httpx
import subprocess
from fastapi import FastAPI, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from engine import (
    BASE_DIR,
    Engine,
    IMAGE_TOKEN_EST,
    build_messages,
    clean_think,
    encode_image_data_uri,
    fit_text_for_budget,
    _trim_history_by_rounds,
    trim_history_to_budget,
)
import rag_store
import tools
import file_tools
import memory_store
import asr_store
import draft_store
import mcp_client
import skills_store
import session_log
import runs

CONV_DIR = BASE_DIR / "conversations"
WS_PATH = BASE_DIR / "workspaces.json"
WEB_DIR = BASE_DIR / "web"
CONFIG_PATH = BASE_DIR / "config.json"
CONV_DIR.mkdir(parents=True, exist_ok=True)


def _open_app_window(url: str) -> None:
    helper = Path(__file__).resolve().parent / "tools" / "app_window.py"
    if helper.is_file():
        try:
            subprocess.Popen(
                [sys.executable, str(helper), "--url", url, "--wait", "60"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


# 版本号唯一来源：/api/health 回显它，更新日志的版本段要与之对齐
APP_VERSION = "0.7.9"

# 接入方式三选一：
#   local            —— 进程内 llama.cpp 直接吃 GGUF
#   local_http       —— 本机/局域网的 OpenAI 兼容服务（llama-server / LM Studio / Strata / Ollama）
#   openai_compatible—— 云端 API
LOCAL_PROVIDER = "local"
LOCAL_HTTP_PROVIDER = "local_http"
CLOUD_PROVIDER = "openai_compatible"
_HTTP_PROVIDERS = (CLOUD_PROVIDER, LOCAL_HTTP_PROVIDER)

engine = Engine()
_lock = threading.Lock()

# 联网工具：离线或本地优先时从工具清单剔除，只保留本地工具
_WEB_TOOLS = {"web_search"}
_online_cache: Optional[bool] = None


def _probe_online(force: bool = False) -> bool:
    """探测联网搜索源是否可达；结果缓存，离线/超时返回 False。"""
    global _online_cache
    if _online_cache is not None and not force:
        return _online_cache
    online = False
    try:
        req = urllib.request.Request(
            "https://cn.bing.com",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            online = getattr(resp, "status", 200) < 500
    except Exception:
        online = False
    _online_cache = online
    return online


# ---------- 联网 / 本地模式 ----------
def _network_mode() -> str:
    """当前网络模式：online=允许联网（搜索 / 抓取 / 云端模型），local=应用级离线。"""
    return (config.get("network_mode") or "online").lower()


def _is_local_mode() -> bool:
    return _network_mode() == "local"


def _reachable_online() -> bool:
    """本地离线模式下不主动发起联网探测，直接视为不可达。"""
    return False if _is_local_mode() else _probe_online()


# ---------- 配置 ----------
def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写：先写同目录临时文件并落盘，再整体替换。

    直接覆盖原文件时，若进程在写入中途被杀或断电，目标文件会变成半截 JSON，
    下次读取解析失败、数据等于丢失。改为写入 .tmp 再用 os.replace 原子替换，
    替换动作在同一文件系统内是原子的，要么是旧内容、要么是新内容。
    """
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_config(cfg: dict[str, Any]) -> None:
    _atomic_write_text(CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))


config = load_config()
# 停用名单跟着 config.json 的 skills.disabled 走：被停用的技能不进清单、不预加载、不许 load
_skill_cfg0 = config.get("skills")
skills_store.set_disabled(_skill_cfg0.get("disabled") if isinstance(_skill_cfg0, dict) else None)


# ---------- 模型档案 ----------
def _model_profiles() -> list[dict[str, Any]]:
    return config.get("models") or []


def _find_model(model_id: str) -> Optional[dict[str, Any]]:
    for m in _model_profiles():
        if m.get("id") == model_id:
            return m
    return None


def _active_model_cfg() -> dict[str, Any]:
    m = _find_model(config.get("active_model", ""))
    if m:
        return m
    profiles = _model_profiles()
    if profiles:
        return profiles[0]
    return config["model"]


def _fit_tags(m: dict[str, Any]) -> list[str]:
    """按档案类型 / 视觉 / 标签推导适用场景，供前端模型推荐展示。"""
    fit: list[str] = []
    if m.get("vision"):
        fit.append("看图")
    fam = (m.get("family") or "").lower()
    if fam.startswith("deepseek"):
        fit.append("推理")
    if fam == "devstral":
        fit.append("代码/工程")
    tags = m.get("tags") or []
    if any(t in ("写作", "台词", "脚本") for t in tags):
        fit.append("写作")
    if any(t in ("轻量", "日常对话") for t in tags):
        fit.append("日常")
    return fit or ["通用"]


def _public_profile(m: dict[str, Any]) -> dict[str, Any]:
    provider = (m.get("provider") or "local").lower()
    key = m.get("api_key") or ""
    # 云端档案：只回显接口地址与密钥指纹，密钥原文永不出后端
    return {
        "id": m.get("id"),
        "name": m.get("name", m.get("id")),
        "family": m.get("family", ""),
        "vision": bool(m.get("vision")),
        "tags": m.get("tags", []),
        "note": m.get("note", ""),
        "provider": provider,
        "cloud_model": m.get("cloud_model", ""),
        "base_url": (m.get("base_url") or "") if provider in _HTTP_PROVIDERS else "",
        "has_key": bool(key),
        "key_hint": ("…" + key[-4:]) if len(key) >= 8 else ("已设置" if key else ""),
        "model": m.get("model", ""),
        "mmproj": m.get("mmproj", "无"),
        "n_ctx": int(m.get("n_ctx", 8192)),
        "fit": _fit_tags(m),
    }


# ---------- 工作区 ----------
def _load_workspaces() -> list[dict[str, Any]]:
    if WS_PATH.exists():
        try:
            data = json.loads(WS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception as exc:
            # 解析失败时把坏文件改名留档，避免被随后的 _save_workspaces 覆盖掉，
            # 也让"工作区凭空消失"这件事在控制台留下可查的证据。
            stamp = time.strftime("%Y%m%d_%H%M%S")
            broken = WS_PATH.with_name(WS_PATH.name + f".corrupt-{stamp}")
            try:
                os.replace(WS_PATH, broken)
                print(f"[warn] workspaces.json 解析失败，已备份为 {broken.name}: {exc}")
            except Exception:
                pass
    return []


def _save_workspaces(wss: list[dict[str, Any]]) -> None:
    _atomic_write_text(WS_PATH, json.dumps(wss, ensure_ascii=False, indent=2))


def _default_workspace() -> dict[str, Any]:
    wss = _load_workspaces()
    if not wss:
        ws = {
            "id": uuid.uuid4().hex[:12],
            "name": "默认",
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        wss.append(ws)
        _save_workspaces(wss)
        return ws
    return wss[0]


def _find_workspace(ws_id: str) -> Optional[dict[str, Any]]:
    for w in _load_workspaces():
        if w.get("id") == ws_id:
            return w
    return None


# ---------- 会话持久化 ----------
def _conv_path(conv_id: str) -> Path:
    safe = "".join(c for c in conv_id if c.isalnum() or c in "-_")
    return CONV_DIR / f"{safe}.json"


def list_conversations(workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
    default_id = _default_workspace()["id"]
    wid = workspace_id or default_id
    items: list[dict[str, Any]] = []
    for p in CONV_DIR.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("workspace_id", default_id) != wid:
                continue
            msgs = data.get("messages", [])
            preview = ""
            for m in reversed(msgs):
                if m.get("content"):
                    preview = m["content"][:40]
                    break
            items.append({
                "id": data.get("id", p.stem),
                "title": data.get("title", "新对话"),
                "created_at": data.get("created_at", 0),
                "updated_at": data.get("updated_at", 0),
                "count": len(msgs),
                "preview": preview,
                "pinned": bool(data.get("pinned")),
                "archived": bool(data.get("archived")),
            })
        except Exception:
            continue
    # 置顶的浮在最上面，其余按更新时间倒序；归档的也返回，由前端折到列表底部
    items.sort(key=lambda x: (bool(x.get("pinned")),
                              float(x.get("updated_at") or 0)), reverse=True)
    return items


def get_conversation(conv_id: str) -> Optional[dict[str, Any]]:
    p = _conv_path(conv_id)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def save_conversation(data: dict[str, Any]) -> None:
    p = _conv_path(data["id"])
    _atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))


def new_conversation(title: str = "新对话", workspace_id: Optional[str] = None) -> dict[str, Any]:
    now = time.time()
    ws_id = workspace_id or _default_workspace()["id"]
    data = {
        "id": uuid.uuid4().hex[:12],
        "title": title,
        "workspace_id": ws_id,
        "created_at": now,
        "updated_at": now,
        "messages": [],
    }
    save_conversation(data)
    return data


# ---------- 监控 ----------
def read_stats() -> dict[str, Any]:
    cpu = psutil.cpu_percent(interval=0.3)
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    try:
        proc_ram = psutil.Process().memory_info().rss // 1024 // 1024
    except Exception:
        proc_ram = 0
    gpu_util = gpu_temp = gpu_power = vram_used = vram_total = 0
    gpu_name = ""
    try:
        smi = r"C:\Windows\System32\nvidia-smi.exe"
        r = subprocess.run(
            [smi, "--query-gpu=name,utilization.gpu,temperature.gpu,power.draw,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, encoding="gbk",
        )
        if r.returncode == 0 and r.stdout.strip():
            p = [x.strip() for x in r.stdout.strip().split(",")]
            if len(p) >= 6:
                gpu_name = p[0]
                gpu_util = int(p[1])
                gpu_temp = int(float(p[2]))
                gpu_power = float(p[3])
                vram_used, vram_total = int(p[4]), int(p[5])
    except Exception:
        pass
    return {
        "cpu": cpu,
        "mem_used": mem.used // 1024 // 1024,
        "mem_total": mem.total // 1024 // 1024,
        "swap_used": swap.used // 1024 // 1024,
        "swap_total": swap.total // 1024 // 1024,
        "proc_ram": proc_ram,
        "gpu_name": gpu_name,
        "gpu_util": gpu_util,
        "gpu_temp": gpu_temp,
        "gpu_power": gpu_power,
        "vram_used": vram_used,
        "vram_total": vram_total,
    }


# ---------- 应用 ----------
app = FastAPI(title="PigHoush Chat Studio")

# 出图/渲染这类重资源工具执行期间持有；持锁意味着对话模型已被让出显存，
# 此时新的对话请求直接回提示，避免两边同时加载把显存吃穿。
_HEAVY_BUSY = threading.Lock()
app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")


@app.on_event("startup")
def _startup() -> None:
    # 启动后台预加载模型，不阻塞服务起来。
    # PIG_NO_PRELOAD=1 时跳过预加载：显卡正被别的工程占着、只想用云端模型时按需手动切即可。
    def _load() -> None:
        if (os.environ.get("PIG_NO_PRELOAD") or "").strip().lower() in ("1", "true", "yes", "on"):
            print("[startup] PIG_NO_PRELOAD=1，本次启动不预加载模型")
            return
        try:
            engine.load(_active_model_cfg())
        except Exception as exc:  # noqa: BLE001
            engine.last_error = str(exc)

    threading.Thread(target=_load, daemon=True).start()

    # MCP：按 config.json 的 mcp 段连接外部工具 server。
    # 默认 mcp.enabled=false 时 register_manager 内部直接返回，不启动任何进程。
    try:
        mcp_client.register_manager(config.get("mcp") or {}, BASE_DIR)
    except Exception as exc:  # noqa: BLE001
        print(f"[mcp] 启动失败：{exc}")

    if config.get("open_browser", True):
        def _open() -> None:
            time.sleep(1.5)
            _open_app_window(f"http://{config['host']}:{config['port']}/")
        threading.Thread(target=_open, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    # 前端是单文件、没有 ?v= 拆缓存，改完 HTML 得让浏览器立刻拿到新版
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "version": APP_VERSION,
        "engine": engine.status(),
        "online": _reachable_online(),
        "network_mode": _network_mode(),
        "config": {"port": config["port"]},
    }


@app.get("/api/network")
def get_network() -> dict[str, Any]:
    return {"mode": _network_mode(), "online": _reachable_online(), "local_only": _is_local_mode()}


@app.post("/api/network")
async def set_network(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    mode = (body.get("mode") or "online").lower()
    if mode not in ("online", "local"):
        return JSONResponse({"ok": False, "error": "模式必须为 online 或 local"}, status_code=400)
    config["network_mode"] = mode
    save_config(config)
    return {"ok": True, "mode": mode, "online": _reachable_online(), "local_only": mode == "local"}


@app.get("/api/stats")
def stats() -> dict[str, Any]:
    return read_stats()


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    return {
        "defaults": config["defaults"],
        "presets": config.get("prompt_presets", []),
        "active": config.get("active_model"),
        "models": [_public_profile(m) for m in _model_profiles()],
    }


@app.get("/api/models")
def list_models() -> dict[str, Any]:
    return {
        "active": config.get("active_model"),
        "items": [_public_profile(m) for m in _model_profiles()],
    }


@app.post("/api/model/switch")
async def switch_model(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    target = _find_model(body.get("id", ""))
    if not target:
        return JSONResponse({"ok": False, "error": "模型档案不存在"}, status_code=404)
    if _is_local_mode() and (target.get("provider") or "local").lower() == "openai_compatible":
        return JSONResponse({"ok": False, "error": "本地离线模式下不可切换到云端模型"}, status_code=400)
    if (
        _is_local_mode()
        and (target.get("provider") or "local").lower() == LOCAL_HTTP_PROVIDER
        and not _is_lan_base(target.get("base_url") or "")
    ):
        return JSONResponse(
            {"ok": False, "error": "本地离线模式下，本地 API 只允许本机/局域网地址（如 http://127.0.0.1:8080/v1）"},
            status_code=400,
        )
    try:
        engine.load(target)
        config["active_model"] = target["id"]
        config["model"] = {
            "provider": target.get("provider", "local"),
            "family": target.get("family", ""),
            "model": target.get("model"),
            "mmproj": target.get("mmproj"),
            "n_ctx": target.get("n_ctx", 8192),
            "n_gpu_layers": target.get("n_gpu_layers", -1),
            "enable_thinking": target.get("enable_thinking", False),
            "preserve_thinking": target.get("preserve_thinking", False),
            "base_url": target.get("base_url"),
            "api_key": target.get("api_key"),
            "cloud_model": target.get("cloud_model"),
        }
        save_config(config)
        return {"ok": True, "engine": engine.status(), "model": _public_profile(target)}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


_CLOUD_PROVIDER = CLOUD_PROVIDER  # 兼容旧引用


def _model_from_body(body: dict[str, Any], existing: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    m = dict(existing) if existing else {}
    provider = (body.get("provider") or m.get("provider") or "local").lower()
    if provider not in (LOCAL_PROVIDER, _CLOUD_PROVIDER, LOCAL_HTTP_PROVIDER):
        provider = LOCAL_PROVIDER
    m["provider"] = provider
    m["name"] = (body.get("name") or m.get("name") or "").strip()
    m["family"] = (body.get("family") or m.get("family") or "").strip()
    raw_tags = body.get("tags")
    if isinstance(raw_tags, list):
        m["tags"] = [str(t).strip() for t in raw_tags if str(t).strip()]
    elif raw_tags is not None:
        m["tags"] = [t.strip() for t in str(raw_tags).replace("，", ",").split(",") if t.strip()]
    else:
        m["tags"] = list(m.get("tags") or [])
    note = body.get("note")
    m["note"] = str(note if note is not None else m.get("note", "") or "").strip()
    m["vision"] = bool(body.get("vision", m.get("vision", False)))
    m["n_gpu_layers"] = int(body.get("n_gpu_layers", m.get("n_gpu_layers", -1)))
    m["enable_thinking"] = bool(body.get("enable_thinking", m.get("enable_thinking", False)))
    m["preserve_thinking"] = bool(body.get("preserve_thinking", m.get("preserve_thinking", False)))

    if provider in _HTTP_PROVIDERS:
        # 云端 API 与本地 HTTP 后端同一套字段：接口地址 + 密钥（可空）+ 模型名，不加载本地权重
        base = body.get("base_url")
        base = (base if base is not None else m.get("base_url", "")) or ""
        base = str(base).strip().rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        m["base_url"] = base
        cm = (body.get("cloud_model") or body.get("model") or m.get("cloud_model") or "").strip()
        m["cloud_model"] = cm
        m["model"] = cm  # 兼容旧字段：状态栏、日志、切换回写统一读 model
        m["mmproj"] = "无"
        m["n_ctx"] = max(1024, int(body.get("n_ctx") or m.get("n_ctx") or 32768))
        # api_key 三态：未传或传空串 = 保留原值；clear_key=true = 清空；有值 = 覆盖
        if body.get("clear_key"):
            m["api_key"] = ""
        else:
            raw_key = body.get("api_key")
            if isinstance(raw_key, str) and raw_key.strip():
                m["api_key"] = raw_key.strip()
        if not m["family"]:
            m["family"] = "openai"
    else:
        m["model"] = (body.get("model") or m.get("model") or "").strip()
        m["mmproj"] = (body.get("mmproj") or m.get("mmproj") or "无").strip()
        m["n_ctx"] = max(256, int(body.get("n_ctx") or m.get("n_ctx") or 8192))
        m.pop("base_url", None)
        m.pop("cloud_model", None)
    return m


def _validate_model(m: dict[str, Any]) -> Optional[str]:
    """档案必填校验；返回中文错误文案，None 表示通过。"""
    if not m.get("name"):
        return "显示名称不能为空"
    if (m.get("provider") or "local").lower() in _HTTP_PROVIDERS:
        if not m.get("base_url"):
            return "接口地址不能为空，例如 http://127.0.0.1:8080/v1"
        if not m.get("cloud_model"):
            return "模型名不能为空（本地后端填服务商列出的模型标识）"
    elif not m.get("model"):
        return "模型文件不能为空"
    return None


@app.post("/api/models")
async def add_model(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    m = _model_from_body(body)
    err = _validate_model(m)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    m["id"] = uuid.uuid4().hex[:8]
    config.setdefault("models", []).append(m)
    save_config(config)
    return {"ok": True, "model": _public_profile(m)}


@app.put("/api/models/{mid}")
async def update_model(mid: str, req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    target = _find_model(mid)
    if not target:
        return JSONResponse({"ok": False, "error": "模型档案不存在"}, status_code=404)
    m = _model_from_body(body, target)
    err = _validate_model(m)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    m["id"] = mid
    target.clear()
    target.update(m)
    save_config(config)
    return {"ok": True, "model": _public_profile(target)}


@app.delete("/api/models/{mid}")
def delete_model(mid: str) -> dict[str, Any]:
    profiles = config.get("models", [])
    target = _find_model(mid)
    if not target:
        return JSONResponse({"ok": False, "error": "模型档案不存在"}, status_code=404)
    config["models"] = [m for m in profiles if m.get("id") != mid]
    if config.get("active_model") == mid:
        config["active_model"] = config["models"][0]["id"] if config["models"] else ""
    save_config(config)
    return {"ok": True, "active": config.get("active_model")}


def _is_lan_base(base: str) -> bool:
    """接口地址是否指向本机 / 局域网：这类请求不出网，离线模式也允许。"""
    raw = (base or "").strip()
    if not raw:
        return False
    try:
        host = (urlparse(raw if "//" in raw else "//" + raw).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith((".local", ".lan", ".internal", ".localdomain")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host  # 无点主机名，如 mypc、desktop-01
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _cloud_candidates(base: str) -> list[str]:
    """把用户填的接口基址展开成候选：原样 + 补 /v1（多数国产服务要 /v1）。"""
    b = (base or "").strip().rstrip("/")
    if not b:
        return []
    if b.endswith("/chat/completions"):
        b = b[: -len("/chat/completions")].rstrip("/")
    out = [b]
    if not b.endswith("/v1"):
        out.append(b + "/v1")
    return out


def _http_err_text(code: int, body_text: str) -> str:
    """把接口的 HTTP 错误翻成人能看懂的一句中文。"""
    detail = ""
    try:
        obj = json.loads(body_text or "{}")
        err = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(err, dict):
            detail = str(err.get("message") or err.get("type") or "")
        elif err:
            detail = str(err)
        if not detail and isinstance(obj, dict):
            detail = str(obj.get("message") or obj.get("detail") or "")
    except Exception:
        detail = (body_text or "").strip()
    detail = " ".join(detail.split())[:300]
    if code in (401, 403):
        tip = "API Key 无效或无权限"
    elif code == 404:
        tip = "路径不存在，检查基址是否要带 /v1"
    elif code == 429:
        tip = "触发限流或额度不足"
    elif code == 400:
        tip = "请求被拒绝（模型名可能不对）"
    elif code >= 500:
        tip = "服务端错误"
    else:
        tip = "接口返回异常"
    return f"{tip}（HTTP {code}）：{detail}" if detail else f"{tip}（HTTP {code}）"


@app.post("/api/models/probe")
async def probe_model(req: Request) -> dict[str, Any]:
    """探测 OpenAI 兼容接口：验基址与密钥，尽量拉回模型列表。"""
    try:
        body = await req.json()
    except Exception:
        body = {}
    base = (body.get("base_url") or "").strip()
    api_key = (body.get("api_key") or "").strip()
    saved_id = (body.get("id") or "").strip()
    # 编辑已有档案时，前端不重复回传密钥与地址，这里从档案里补齐
    if saved_id and (not base or not api_key):
        saved = _find_model(saved_id) or {}
        if not base:
            base = saved.get("base_url") or ""
        if not api_key:
            api_key = saved.get("api_key") or ""
    if not base:
        return JSONResponse({"ok": False, "error": "请先填写接口地址"}, status_code=200)
    if _is_local_mode() and not _is_lan_base(base):
        return JSONResponse({"ok": False, "error": "当前是本地离线模式，只允许探测本机/局域网接口；要连外网接口先切回在线模式"}, status_code=200)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    errors: list[str] = []
    for cand in _cloud_candidates(base):
        t0 = time.time()
        try:
            with httpx.Client(timeout=httpx.Timeout(12.0, connect=8.0)) as client:
                r = client.get(cand + "/models", headers=headers)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cand}：连接失败（{type(exc).__name__}）")
            continue
        if r.status_code == 200:
            ids: list[str] = []
            try:
                data = r.json().get("data") or []
                ids = [str(x.get("id")) for x in data if isinstance(x, dict) and x.get("id")]
            except Exception:
                ids = []
            if ids:
                return {
                    "ok": True,
                    "base_url": cand,
                    "latency_ms": int((time.time() - t0) * 1000),
                    "count": len(ids),
                    "models": ids[:200],
                }
            errors.append(f"{cand}：/models 返回空列表")
            continue
        err = _http_err_text(r.status_code, r.text)
        errors.append(f"{cand}：{err}")
        if r.status_code in (401, 403):
            return JSONResponse({"ok": False, "error": err}, status_code=200)

    # /models 拉不到 → 用一句最小对话确认服务本身是否可用
    model_name = (body.get("cloud_model") or "").strip()
    if model_name:
        for cand in _cloud_candidates(base):
            t0 = time.time()
            try:
                with httpx.Client(timeout=httpx.Timeout(40.0, connect=8.0)) as client:
                    r = client.post(
                        cand + "/chat/completions",
                        headers=headers,
                        json={
                            "model": model_name,
                            "messages": [{"role": "user", "content": "hi"}],
                            "max_tokens": 1,
                            "stream": False,
                        },
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{cand}：连接失败（{type(exc).__name__}）")
                continue
            if r.status_code == 200:
                return {
                    "ok": True,
                    "base_url": cand,
                    "latency_ms": int((time.time() - t0) * 1000),
                    "count": 0,
                    "models": [],
                    "note": "对话接口可用，但该服务没提供模型列表，请手工填写模型名",
                }
            err = _http_err_text(r.status_code, r.text)
            errors.append(f"{cand}：{err}")
            if r.status_code in (401, 403):
                break
    uniq = list(dict.fromkeys(errors))
    return JSONResponse({"ok": False, "error": "；".join(uniq[:4]) or "无法连接该接口"}, status_code=200)


# ---------- 工作区路由 ----------
@app.get("/api/workspaces")
def workspaces() -> dict[str, Any]:
    wss = _load_workspaces() or [_default_workspace()]
    default_id = wss[0]["id"]
    out: list[dict[str, Any]] = []
    for ws in wss:
        conv_ids: list[dict[str, Any]] = []
        for p in CONV_DIR.glob("*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if d.get("workspace_id", default_id) == ws["id"]:
                    conv_ids.append(d)
            except Exception:
                continue
        last = max((c.get("updated_at", 0) for c in conv_ids), default=ws.get("updated_at", 0))
        out.append({
            "id": ws["id"],
            "name": ws.get("name", "默认"),
            "count": len(conv_ids),
            "updated_at": last,
        })
    return {"items": out}


@app.post("/api/workspaces")
async def create_workspace(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip() or "未命名工作区"
    ws = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    wss = _load_workspaces()
    wss.append(ws)
    _save_workspaces(wss)
    return {"ok": True, "workspace": {"id": ws["id"], "name": ws["name"]}}


@app.post("/api/workspaces/{ws_id}/rename")
async def rename_workspace(ws_id: str, req: Request) -> dict[str, Any]:
    wss = _load_workspaces()
    ws = _find_workspace(ws_id)
    if not ws:
        return JSONResponse({"ok": False, "error": "工作区不存在"}, status_code=404)
    try:
        body = await req.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "名称为空"}, status_code=400)
    ws["name"] = name
    ws["updated_at"] = time.time()
    _save_workspaces(wss)
    return {"ok": True}


@app.delete("/api/workspaces/{ws_id}")
def delete_workspace(ws_id: str) -> dict[str, Any]:
    wss = _load_workspaces()
    ws = _find_workspace(ws_id)
    if not ws:
        return JSONResponse({"ok": False, "error": "工作区不存在"}, status_code=404)
    if wss and ws_id == wss[0]["id"]:
        return JSONResponse({"ok": False, "error": "默认工作区不可删除"}, status_code=400)
    for p in list(CONV_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("workspace_id") == ws_id:
                p.unlink()
        except Exception:
            continue
    wss = [w for w in wss if w["id"] != ws_id]
    _save_workspaces(wss)
    return {"ok": True}


# ---------- 知识库 RAG ----------
@app.get("/api/rag/documents")
def rag_documents(workspace_id: Optional[str] = None) -> dict[str, Any]:
    wid = workspace_id or _default_workspace()["id"]
    return {"items": rag_store.list_documents(wid)}


@app.post("/api/rag/upload")
async def rag_upload(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    wid = body.get("workspace_id") or _default_workspace()["id"]
    filename = (body.get("filename") or "").strip()
    b64 = body.get("content_base64") or ""
    tags = body.get("tags") or []
    if not filename or not b64:
        return JSONResponse({"ok": False, "error": "缺少文件内容"}, status_code=400)
    try:
        data = base64.b64decode(b64)
        info = rag_store.add_document(wid, filename, data, tags=tags)
        return {"ok": True, "document": info}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/rag/batch-upload")
async def rag_batch_upload(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    wid = body.get("workspace_id") or _default_workspace()["id"]
    files = body.get("files") or []
    results: list[dict[str, Any]] = []
    ok_count = 0
    for item in files:
        filename = (item.get("filename") or "").strip()
        b64 = item.get("content_base64") or ""
        if not filename or not b64:
            results.append({"filename": filename, "ok": False, "error": "缺少文件内容"})
            continue
        try:
            data = base64.b64decode(b64)
            info = rag_store.add_document(wid, filename, data, tags=item.get("tags") or [])
            ok_count += 1
            results.append({"filename": filename, "ok": True, "chunk_count": info.get("chunk_count")})
        except Exception as exc:
            results.append({"filename": filename, "ok": False, "error": str(exc)})
    return {"ok": True, "ok_count": ok_count, "fail_count": len(results) - ok_count, "results": results}


@app.post("/api/rag/import-package")
async def rag_import_package(
    file: UploadFile = File(...),
    workspace_id: Optional[str] = None,
) -> dict[str, Any]:
    wid = workspace_id or _default_workspace()["id"]
    data = await file.read()
    try:
        info = rag_store.import_package(wid, data)
        return {"ok": True, **info}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/export-draft")
async def export_draft(req: Request) -> Response:
    try:
        body = await req.json()
    except Exception:
        body = {}
    title = (body.get("title") or "").strip() or "成稿"
    text = (body.get("text") or "").strip()
    kind = body.get("kind") or "docx"
    if not text:
        return JSONResponse({"ok": False, "error": "成稿内容为空"}, status_code=400)
    if kind not in draft_store.FORMATS:
        return JSONResponse({"ok": False, "error": "未知导出格式"}, status_code=400)
    try:
        info = draft_store.export_draft(title, text, kind)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    fallback = f"draft.{info['ext']}"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(info['filename'])}"
        )
    }
    return Response(content=info["body"], media_type=info["media"], headers=headers)


@app.delete("/api/rag/documents/{doc_id}")
def rag_delete(doc_id: str, workspace_id: Optional[str] = None) -> dict[str, Any]:
    wid = workspace_id or _default_workspace()["id"]
    ok = rag_store.delete_document(wid, doc_id)
    return {"ok": ok}


@app.put("/api/rag/documents/{doc_id}/tags")
async def rag_update_tags(doc_id: str, req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    wid = body.get("workspace_id") or _default_workspace()["id"]
    tags = body.get("tags") or []
    ok = rag_store.update_tags(wid, doc_id, tags)
    return {"ok": ok, "tags": tags}


@app.post("/api/rag/documents/{doc_id}/reindex")
async def rag_reindex(doc_id: str, req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    wid = body.get("workspace_id") or _default_workspace()["id"]
    b64 = body.get("content_base64") or ""
    filename = (body.get("filename") or "").strip() or None
    tags = body.get("tags")
    try:
        if b64:
            data = base64.b64decode(b64)
        else:
            docs = rag_store.list_documents(wid)
            target = next((d for d in docs if d.get("doc_id") == doc_id), None)
            if not target:
                return JSONResponse({"ok": False, "error": "文档不存在"}, status_code=404)
            name = target.get("name")
            p = file_tools.safe_path(name)
            if not p.exists():
                return JSONResponse({"ok": False, "error": "未找到本地文件副本，请重新上传文件"}, status_code=400)
            data = p.read_bytes()
            filename = filename or name
        info = rag_store.reindex_document(wid, doc_id, data, filename=filename, tags=tags)
        return {"ok": True, "document": info}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/api/memories")
def list_memories() -> dict[str, Any]:
    return {"ok": True, "items": memory_store.list_memories()}


@app.post("/api/memories")
async def add_memory(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    content = (body.get("content") or "").strip()
    category = (body.get("category") or "fact").strip()
    source = (body.get("source") or "manual").strip()
    if source not in ("manual", "auto"):
        source = "manual"
    try:
        info = memory_store.add_memory(content, category=category, source=source)
        return {"ok": True, "memory": info}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.delete("/api/memories/{mem_id}")
def delete_memory(mem_id: str) -> dict[str, Any]:
    ok = memory_store.delete_memory(mem_id)
    return {"ok": ok}


@app.get("/api/asr/status")
def asr_status() -> dict[str, Any]:
    asr_cfg = config.get("asr") or {}
    return {"ok": True, **asr_store.status(asr_cfg.get("model_path", ""))}


@app.post("/api/asr/transcribe")
async def asr_transcribe(file: UploadFile = File(...)) -> dict[str, Any]:
    asr_cfg = config.get("asr") or {}
    audio = await file.read()
    try:
        result = asr_store.transcribe(
            audio,
            model_path=asr_cfg.get("model_path", ""),
            language=asr_cfg.get("language", "auto"),
        )
        return {"ok": True, **result}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/api/rag/config")
def rag_get_config() -> dict[str, Any]:
    rag = config.get("rag") or {}
    return {
        "ok": True,
        "chunk_size": int(rag.get("chunk_size", 480)),
        "chunk_overlap": int(rag.get("chunk_overlap", 64)),
        "top_k": int(rag.get("top_k", 5)),
        "score_threshold": float(rag.get("score_threshold", 0.0)),
    }


@app.post("/api/rag/config")
async def rag_save_config(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    size = int(body.get("chunk_size", 480))
    overlap = int(body.get("chunk_overlap", 64))
    top_k = int(body.get("top_k", 5))
    threshold = float(body.get("score_threshold", 0.0))
    size = min(4096, max(64, size))
    overlap = max(0, min(overlap, size - 1))
    top_k = min(20, max(1, top_k))
    threshold = min(1.0, max(0.0, threshold))
    config["rag"] = {
        "chunk_size": size,
        "chunk_overlap": overlap,
        "top_k": top_k,
        "score_threshold": threshold,
    }
    save_config(config)
    return {
        "ok": True,
        "chunk_size": size,
        "chunk_overlap": overlap,
        "top_k": top_k,
        "score_threshold": threshold,
    }


@app.post("/api/rag/search")
async def rag_search(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    wid = body.get("workspace_id") or _default_workspace()["id"]
    query = (body.get("query") or "").strip()
    top_k = int(body.get("top_k") or 5)
    try:
        threshold = float(body.get("score_threshold") or 0.0)
    except Exception:
        threshold = 0.0
    return {"items": rag_store.search(wid, query, top_k, threshold)}


# ---------- 离线工具：翻译 / 摘要 / 模板 / 打包迁移 ----------
@app.post("/api/translate")
async def translate_text(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    text = (body.get("text") or "").strip()
    target = (body.get("target") or "zh").strip().lower()
    if target not in ("zh", "en"):
        target = "zh"
    if not text:
        return JSONResponse({"ok": False, "error": "缺少待翻译文本"}, status_code=400)
    if not engine.is_loaded():
        engine.load(_active_model_cfg())
    lang = "中文" if target == "zh" else "英文"
    sys_prompt = (
        f"你是专业翻译。把用户给定内容翻译成{lang}，只输出译文本身，"
        "不要解释、不要复述原文；人名、品牌、专业术语采用通行译法。"
    )
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": text},
    ]
    settings = {**config["defaults"]}
    translation = clean_think(engine.chat(messages, settings))
    return {"ok": True, "translation": translation, "target": target}


@app.post("/api/summarize")
async def summarize_text(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "缺少待总结文本"}, status_code=400)
    presets = config.get("prompt_presets", [])
    sys_prompt = next((p.get("prompt", "") for p in presets if p.get("id") == "summarizer"), "")
    if not sys_prompt:
        sys_prompt = "提炼长文要点：先给一句话结论，再分条列出；区分事实与推断，不补充资料外内容。"
    if not engine.is_loaded():
        engine.load(_active_model_cfg())
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": text},
    ]
    settings = {**config["defaults"]}
    summary = clean_think(engine.chat(messages, settings))
    return {"ok": True, "summary": summary}


@app.get("/api/templates")
def list_templates() -> dict[str, Any]:
    return {"templates": config.get("templates", [])}


# ---------- 角色预设自助管理 ----------
@app.get("/api/presets")
def list_presets() -> dict[str, Any]:
    return {"ok": True, "items": config.get("prompt_presets", [])}


@app.post("/api/presets")
async def add_preset(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if not name or not prompt:
        return JSONResponse({"ok": False, "error": "预设名称与内容不能为空"}, status_code=400)
    presets = config.setdefault("prompt_presets", [])
    pid = uuid.uuid4().hex[:8]
    presets.append({"id": pid, "name": name, "prompt": prompt})
    save_config(config)
    return {"ok": True, "preset": {"id": pid, "name": name, "prompt": prompt}}


@app.put("/api/presets/{pid}")
async def update_preset(pid: str, req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if not name or not prompt:
        return JSONResponse({"ok": False, "error": "预设名称与内容不能为空"}, status_code=400)
    presets = config.get("prompt_presets", [])
    target = next((p for p in presets if p.get("id") == pid), None)
    if not target:
        return JSONResponse({"ok": False, "error": "预设不存在"}, status_code=404)
    target["name"] = name
    target["prompt"] = prompt
    save_config(config)
    return {"ok": True, "preset": target}


@app.delete("/api/presets/{pid}")
def delete_preset(pid: str) -> dict[str, Any]:
    presets = config.get("prompt_presets", [])
    before = len(presets)
    config["prompt_presets"] = [p for p in presets if p.get("id") != pid]
    save_config(config)
    return {"ok": len(config["prompt_presets"]) < before}


_SECRET_FIELDS = {"api_key", "apikey", "secret", "password", "access_token", "auth_token"}


def _mask_secrets(node: Any) -> Any:
    """递归把配置里的密钥字段换成占位符。

    导出包是要拿出去传的（换机、给别人看），而 config.json 里存着云端模型的
    api_key；原来原样打进去，一封 zip 就把 Key 送出去了。
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if str(k).lower() in _SECRET_FIELDS and isinstance(v, str) and v.strip():
                out[k] = "***MASKED***"
            else:
                out[k] = _mask_secrets(v)
        return out
    if isinstance(node, list):
        return [_mask_secrets(x) for x in node]
    return node


@app.get("/api/export-package")
def export_package(include_secrets: bool = False) -> Response:
    """导出整包。默认脱敏：config.json 里的 api_key 会被替换成 ***MASKED***。

    真要做含密钥的完整备份，显式加 ?include_secrets=1，并且自己收好。
    """
    buf = io.BytesIO()
    masked = 0
    roots = ["conversations", "rag", "files", "memory"]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel_root in roots:
            root = BASE_DIR / rel_root
            if not root.exists():
                continue
            for f in root.rglob("*"):
                if f.is_file() and "__pycache__" not in f.parts:
                    zf.write(f, f.relative_to(BASE_DIR).as_posix())
        for extra in ("config.json", "workspaces.json"):
            ep = BASE_DIR / extra
            if not ep.exists():
                continue
            if extra == "config.json" and not include_secrets:
                try:
                    data = json.loads(ep.read_text(encoding="utf-8"))
                    clean = _mask_secrets(data)
                    masked = sum(
                        1 for a, b in zip(
                            json.dumps(data, ensure_ascii=False, sort_keys=True).split('"'),
                            json.dumps(clean, ensure_ascii=False, sort_keys=True).split('"'),
                        ) if a != b
                    )
                    zf.writestr(extra, json.dumps(clean, ensure_ascii=False, indent=2))
                    continue
                except Exception:  # noqa: BLE001
                    # 解析失败宁可整份不带，也不把原文（可能含密钥）塞出去
                    zf.writestr(extra + ".SKIPPED.txt",
                                "config.json 解析失败，已跳过（避免把可能含密钥的原文导出）。")
                    continue
            zf.write(ep, extra)
    buf.seek(0)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"pighoush-chat-package_{stamp}.zip"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"pighoush-chat-package.zip\"; filename*=UTF-8''{quote(filename)}"
        ),
        "X-Secrets-Masked": "1" if (masked and not include_secrets) else "0",
    }
    return Response(content=buf.getvalue(), media_type="application/zip", headers=headers)


# ---------- 可读写文件（files/ 目录） ----------
@app.get("/api/files")
def list_files() -> dict[str, Any]:
    return file_tools.list_dir("")


@app.get("/api/files/{name}/read")
def read_file_content(name: str) -> dict[str, Any]:
    try:
        result = file_tools.read_file(name)
        return {"ok": True, "name": name, "content": result.get("content", "")}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/files/upload")
async def upload_file(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    filename = (body.get("filename") or "").strip()
    b64 = body.get("content_base64") or ""
    to_rag = bool(body.get("to_rag", False))
    wid = body.get("workspace_id") or _default_workspace()["id"]
    if not filename or not b64:
        return JSONResponse({"ok": False, "error": "缺少文件内容"}, status_code=400)
    try:
        data = base64.b64decode(b64)
        info = file_tools.save_upload(filename, data)
        rag_info = None
        rag_warning = None
        if to_rag:
            try:
                rag_info = rag_store.add_document(wid, filename, data, tags=body.get("tags") or [])
            except Exception as rag_exc:  # 入库失败不阻断文件保存
                rag_warning = str(rag_exc)
        return {"ok": True, "file": info, "rag": rag_info, "rag_warning": rag_warning}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.delete("/api/files/{name}")
def delete_file(name: str) -> dict[str, Any]:
    try:
        result = file_tools.delete_file(name)
        return {"ok": result["deleted"], "result": result}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


# ---------- Agent 工具 ----------
_TOOLCALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)


def _infer_tool_name(obj: dict[str, Any]) -> tuple[Optional[str], dict[str, Any]]:
    """裸 JSON 缺 name 时，按参数键反推工具名与参数。"""
    if not isinstance(obj, dict):
        return None, {}
    if obj.get("name"):
        return obj["name"], obj.get("arguments") or {}
    keys = set(obj.keys())
    if {"path", "content"} <= keys:
        return "write_file", obj
    if "path" in keys:
        return "read_file", obj
    if "query" in keys:
        return "web_search", obj
    return None, obj


# 伪工具名：模型把 <tool_call> 里的 JSON 写坏时用它占位，走一轮"格式纠正"而不是静默丢弃
_BAD_CALL = "__bad_tool_call__"


_IMG_URL_RE = re.compile(
    r"https?://[^\s\"'<>|]+?\.(?:png|jpe?g|webp|gif|bmp)(?:\?[^\s\"'<>|]*)?", re.I
)
# 音频 / 视频产物：TTS、配音、渲染工具返回的可播地址走这两条
_AUDIO_URL_RE = re.compile(
    r"https?://[^\s\"'<>|]+?\.(?:wav|mp3|m4a|aac|ogg|oga|flac)(?:\?[^\s\"'<>|]*)?", re.I
)
_VIDEO_URL_RE = re.compile(
    r"https?://[^\s\"'<>|]+?\.(?:mp4|webm|mov|m4v|mkv)(?:\?[^\s\"'<>|]*)?", re.I
)


def _scan_urls(value: Any, pattern: "re.Pattern[str]", limit: int = 8) -> list[str]:
    """在工具返回值里全文扫描指定扩展名的 URL。

    工具普遍返回一段文本（"已生成 1 张…路径…"），所以这里是全文扫描而不是整串匹配。
    只认 http(s)：页面本身是 http 打开的，浏览器不允许它去读 file:// 本地路径，
    MCP server 想让产物显示出来，就得在返回里带一个能访问的地址。
    """
    found: list[str] = []

    def walk(v: Any) -> None:
        if len(found) >= limit:
            return
        if isinstance(v, str):
            for m in pattern.findall(v):
                if m not in found:
                    found.append(m)
                if len(found) >= limit:
                    break
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk(value)
    return found[:limit]


def _extract_image_urls(result: Any, limit: int = 8) -> list[str]:
    """从工具返回值里挑出能直接在对话里显示的图片 URL。"""
    return _scan_urls(result, _IMG_URL_RE, limit)


def _extract_audio_urls(result: Any, limit: int = 4) -> list[str]:
    """从工具返回值里挑出能直接播放的音频 URL（wav / mp3 / m4a …）。"""
    return _scan_urls(result, _AUDIO_URL_RE, limit)


def _extract_video_urls(result: Any, limit: int = 4) -> list[str]:
    """从工具返回值里挑出能直接播放的视频 URL（mp4 / webm / mov …）。"""
    return _scan_urls(result, _VIDEO_URL_RE, limit)


# ---- 记忆自动抽取：只在用户本轮有"长期化"措辞时才多跑一次推理，抽到候选先弹卡确认 ----
# 不每轮都抽：省一次推理，也避免把一次性任务记成长期设定。
_MEM_SIGNAL_RE = re.compile(
    r"记住|记一下|记下来|以后都|以后要|以后别|从现在起|我习惯|我的习惯|我通常|一律|不要再|"
    r"每次都要|我叫|我的名字|我是|我喜欢|我不喜欢|我们约定|统一用|固定用"
)
_MEM_CATEGORIES = ("project", "character", "preference", "fact")


def _should_extract_memory(text: str) -> bool:
    """这轮值不值得多跑一次推理去抽记忆：只看用户自己的措辞。"""
    t = (text or "").strip()
    if not t or len(t) > 400:
        return False
    return bool(_MEM_SIGNAL_RE.search(t))


def _extract_memory_candidate(text: str, answer: str, settings: dict,
                              _debug: Optional[dict] = None) -> Optional[dict[str, str]]:
    """让当前模型从这一轮里挑出一条值得长期记住的信息；抽不到就返回 None。

    复用已加载的对话模型，不额外加载，也不占新显存；解析失败一律静默返回 None，
    记忆是锦上添花，任何异常都不该影响主回答。
    """
    sys_msg = (
        "你在做长期记忆抽取。只输出一行 JSON，不要解释、不要代码块、不要前后缀：\n"
        '{"content": "一句话，用第三人称陈述用户本人的事实或偏好", '
        '"category": "project|character|preference|fact"}\n'
        "只抽取用户本人讲的、以后还会反复用到的稳定信息：身份、习惯、长期偏好、项目设定、"
        "双方约定好的口径。一次性的任务、临时的数字、助手自己的话都不要。\n"
        "没有值得记的就只输出 NONE。"
    )
    # 用户原文可能是一大段素材（上万字），记忆抽取只需要其中的"人说的话"，
    # 全贴会把这趟小请求也顶到上下文上限；截到 1500 字足够判断。
    _ut = (text or "").strip()
    if len(_ut) > 1500:
        _ut = _ut[:1200] + "\n…（中间省略 %d 字）…\n" % (len(_ut) - 1500) + _ut[-300:]
    user_msg = "用户说：%s\n\n助手答：%s" % (_ut, (answer or "").strip()[:600])
    s = dict(settings or {})
    # 96 token 对中文 content + category 的 JSON 太紧，超长就把右花括号截掉、解析失败；
    # 抽一条记忆本就是一句话，256 足够且不影响其它请求。
    s["max_tokens"] = min(int(s.get("max_tokens") or 256), 256)
    s["temperature"] = 0.2
    raw = engine.chat([{"role": "system", "content": sys_msg},
                       {"role": "user", "content": user_msg}], s)
    if _debug is not None:
        _debug["raw"] = raw
        _debug["settings"] = dict(s)
    txt = clean_think(raw or "").strip()
    if not txt:
        # 未闭合的 <think> 会被整段剔掉；这时再用原始输出碰一次 JSON，别直接判空。
        txt = (raw or "").strip()
    if _debug is not None:
        _debug["after_clean"] = txt
    if not txt or txt.upper().startswith("NONE") or "NONE" in txt[:16].upper():
        return None
    m = re.search(r"\{[^{}]*\}", txt, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    content = str(data.get("content") or "").strip()
    if len(content) < 4:
        return None
    cat = str(data.get("category") or "fact").strip().lower()
    if cat not in _MEM_CATEGORIES:
        cat = "fact"
    # 已经有高度相近的条目就不再提：向量打分 ≥0.92 视为同一条
    try:
        near = memory_store.search(content, top_k=1)
        if near and float(near[0].get("score") or 0) >= 0.92:
            return None
    except Exception:
        pass
    return {"content": content[:200], "category": cat}



# 工具返回里的图片地址由界面直接展示，模型不必再复述一遍链接
_TOOL_IMAGE_NOTE = (
    "工具返回的图片地址会在界面上自动显示给用户。"
    "回答里不要再贴图片链接、本地绝对路径，也不要写 markdown 图片语法，"
    "也不要写「点击链接查看」这类引导语；用一两句话说明图的内容和关键参数（尺寸、种子）即可。"
    "一次请求只需要调用一次出图工具，成功返回后就基于结果作答，不要重复生成。"
)


# ---------------------------------------------------------------- 出图尺寸
# 执行前要先问一句"多大"的工具，按工具名后半段匹配（zi__zimage_generate → zimage_generate）
_SIZE_TOOLS = ("zimage_generate",)
_SIZE_WAIT_TIMEOUT = 45

# Z-Image 的 /api/size-options 取不到时的兜底，内容与那边保持一致
_SIZE_OPTS_FALLBACK: dict[str, Any] = {
    "ratios": [
        {"id": "1:1", "label": "1:1 方形"},
        {"id": "4:3", "label": "4:3 横版"},
        {"id": "3:4", "label": "3:4 竖版"},
        {"id": "16:9", "label": "16:9 宽屏"},
        {"id": "9:16", "label": "9:16 竖屏"},
        {"id": "3:2", "label": "3:2 横版"},
        {"id": "2:3", "label": "2:3 竖版"},
    ],
    "min": 512,
    "max": 2048,
    "step": 16,
    "default": {"width": 768, "height": 768},
    "tiers": [
        {
            "tier": 1024,
            "label": "1024 档 · 约 100 万像素",
            "sizes": [
                {"ratio": "1:1", "width": 1024, "height": 1024},
                {"ratio": "4:3", "width": 1152, "height": 864},
                {"ratio": "3:4", "width": 864, "height": 1152},
                {"ratio": "16:9", "width": 1280, "height": 720},
                {"ratio": "9:16", "width": 720, "height": 1280},
                {"ratio": "3:2", "width": 1248, "height": 832},
                {"ratio": "2:3", "width": 832, "height": 1248},
            ],
        },
        {
            "tier": 1280,
            "label": "1280 档 · 约 160 万像素",
            "sizes": [
                {"ratio": "1:1", "width": 1280, "height": 1280},
                {"ratio": "4:3", "width": 1472, "height": 1104},
                {"ratio": "3:4", "width": 1104, "height": 1472},
                {"ratio": "16:9", "width": 1536, "height": 864},
                {"ratio": "9:16", "width": 864, "height": 1536},
                {"ratio": "3:2", "width": 1536, "height": 1024},
                {"ratio": "2:3", "width": 1024, "height": 1536},
            ],
        },
        {
            "tier": 1536,
            "label": "1536 档 · 约 240 万像素",
            "sizes": [
                {"ratio": "1:1", "width": 1536, "height": 1536},
                {"ratio": "4:3", "width": 1728, "height": 1296},
                {"ratio": "3:4", "width": 1296, "height": 1728},
                {"ratio": "16:9", "width": 2048, "height": 1152},
                {"ratio": "9:16", "width": 1152, "height": 2048},
                {"ratio": "3:2", "width": 1872, "height": 1248},
                {"ratio": "2:3", "width": 1248, "height": 1872},
            ],
        },
    ],
}


class _SizeWait:
    """一次"等用户选尺寸"的挂起点。"""

    __slots__ = ("event", "choice")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.choice: Optional[dict[str, int]] = None


_SIZE_WAIT: dict[str, "_SizeWait"] = {}
_SIZE_LOCK = threading.Lock()
_SIZE_OPTS_CACHE: dict[str, Any] = {"data": None, "ts": 0.0}


def _tool_needs_size(name: str) -> bool:
    return name.rsplit("__", 1)[-1] in _SIZE_TOOLS


def _safe_int(value: Any, fallback: int) -> int:
    """模型可能把宽高写成 "16:9"、"1024px" 这类东西，转不动就退回默认值。

    这里不能直接 int()：一抛 ValueError，整条 SSE 就断了。
    """
    try:
        num = int(float(str(value).strip().lower().replace("px", "")))
    except (TypeError, ValueError):
        return fallback
    return num if num > 0 else fallback


def _clamp_size(value: Any, lo: int, hi: int, step: int) -> int:
    """对齐到 step 并夹进 [lo, hi]。

    模型自己算的尺寸经常越界：实测它会给 768×1344，而 Z-Image 的上限是 1280，
    而且它的 width/height 本身不做范围校验，越界值会直接传下去。
    """
    num = int(round(_safe_int(value, lo) / max(1, step)) * max(1, step))
    return max(lo, min(hi, num))


def _size_options() -> dict[str, Any]:
    """优先问 Z-Image 要权威定义（5 分钟内复用），拿不到就用内置兜底。

    尺寸只认一个来源：Z-Image 的 /api/size-options。这里不另造一套，
    否则两边的比例、档位、步长迟早对不上。
    """
    now = time.time()
    cached = _SIZE_OPTS_CACHE.get("data")
    if cached and now - float(_SIZE_OPTS_CACHE.get("ts") or 0) < 300:
        return cached
    base = (os.environ.get("ZIMAGE_BASE") or "http://127.0.0.1:8813").rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/api/size-options", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and data.get("ratios"):
            _SIZE_OPTS_CACHE["data"] = data
            _SIZE_OPTS_CACHE["ts"] = now
            return data
    except Exception:
        pass
    return _SIZE_OPTS_FALLBACK


@app.get("/api/size/options")
def api_size_options():
    return JSONResponse(_size_options())


@app.post("/api/agent/size")
async def api_agent_size(request: Request):
    """前端选完尺寸回传，唤醒挂起的工具调用。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}
    bid = str(body.get("id") or "")
    try:
        w = int(body.get("width") or 0)
        h = int(body.get("height") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "尺寸不合法"}, status_code=400)
    if w <= 0 or h <= 0:
        return JSONResponse({"ok": False, "error": "尺寸不合法"}, status_code=400)
    # 前端已经按同一套规则算过，这里再夹一次，防手改请求或规则漂移
    _opts = _size_options()
    _min = _safe_int(_opts.get("min"), 512)
    _max = _safe_int(_opts.get("max"), 1280)
    _step = _safe_int(_opts.get("step"), 64)
    w = _clamp_size(w, _min, _max, _step)
    h = _clamp_size(h, _min, _max, _step)
    with _SIZE_LOCK:
        item = _SIZE_WAIT.get(bid)
    if not item:
        return JSONResponse({"ok": False, "error": "这次等待已失效"}, status_code=404)
    item.choice = {"width": w, "height": h}
    item.event.set()
    return JSONResponse({"ok": True, "width": w, "height": h})


def _parse_tool_args(raw: Any) -> tuple[dict[str, Any], str]:
    """把 tool_call 的 arguments 解析成 dict，返回 (args, error)。

    error 非空表示参数不可用，调用方必须放弃本轮执行。
    以前解析失败会静默按空参数执行，遇到 write_file 这类工具等于拿默认值真去动文件，
    所以这里改成严格模式，只容忍弱模型已知的几种写法。
    """
    if isinstance(raw, dict):
        return raw, ""
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return {}, ""
    try:
        obj = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        return {}, f"解析失败：{exc}"
    if isinstance(obj, dict):
        return obj, ""
    if isinstance(obj, str):
        # 被双重编码的 JSON 字符串，再解一层
        try:
            obj2 = json.loads(obj)
            if isinstance(obj2, dict):
                return obj2, ""
        except Exception:
            pass
    return {}, "顶层不是 JSON 对象"


class _ThinkSplitter:
    """把思考过程从正文流里拆出来。

    本地 GGUF 走 llama.cpp 的 Jinja 模板时，思考段的形态不统一：Qwen3 常直接
    吐「思考正文 + 闭标签 + 回答」，也有带 ` thinking…` 完整标签的。
    这里按「开标签 / 闭标签都认」处理：
      · 见到开标签：之前的算正文，之后进思考态；
      · 思考态里见到闭标签：之前的算思考，之后回正文；
      · 没开标签就直接遇到闭标签：说明前面全段都是思考，一并归到思考里。
    标签可能被切在两个增量之间，所以每次只放出「确定不是标签前缀」的部分。
    """

    # 标签用拼接构造：源码里不出现真实标签字面量（上一版写成字面量时被吞成了空串）
    OPEN = "<" + "think" + ">"
    CLOSE = "<" + "/think" + ">"

    def __init__(self, lead: bool = False) -> None:
        self.buf = ""
        # lead=True：模型开了思考模式（Qwen3 那类模板会把思考头塞进 prompt），
        # 输出从思考正文直接开始、末尾只给一个闭标签，这里就先当思考态起步。
        self.in_think = bool(lead)
        self.lead = bool(lead)

    @staticmethod
    def _tail_prefix(s: str, tag: str) -> int:
        """s 末尾与 tag 前缀重合的最长长度（用于把半个标签留在缓冲里）。"""
        if not tag:
            return 0
        for k in range(min(len(s), len(tag) - 1), 0, -1):
            if tag.startswith(s[-k:]):
                return k
        return 0

    def feed(self, piece: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self.buf += piece or ""
        while self.buf:
            if not self.in_think:
                i = self.buf.find(self.OPEN)
                j = self.buf.find(self.CLOSE) if self.CLOSE else -1
                if j >= 0 and (i < 0 or j < i):
                    # 没有开标签却先闭标签：闭标签之前的内容整段当思考
                    if j > 0:
                        out.append(("think", self.buf[:j]))
                    self.buf = self.buf[j + len(self.CLOSE):]
                    self.in_think = False
                    continue
                if i < 0:
                    keep = self._tail_prefix(self.buf, self.OPEN)
                    keep = max(keep, self._tail_prefix(self.buf, self.CLOSE))
                    if len(self.buf) > keep:
                        out.append(("delta", self.buf[:len(self.buf) - keep]))
                        self.buf = self.buf[len(self.buf) - keep:] if keep else ""
                    break
                if i > 0:
                    out.append(("delta", self.buf[:i]))
                self.buf = self.buf[i + len(self.OPEN):]
                self.in_think = True
            else:
                # lead 模式从思考态起步，但模型有时仍会把开标签原样吐出来，先剥掉
                if self.buf.startswith(self.OPEN):
                    self.buf = self.buf[len(self.OPEN):]
                    continue
                if self.buf and self.OPEN.startswith(self.buf):
                    break  # 可能是开标签的前半截，等下一块
                j = self.buf.find(self.CLOSE) if self.CLOSE else -1
                if j < 0:
                    keep = self._tail_prefix(self.buf, self.CLOSE)
                    if len(self.buf) > keep:
                        out.append(("think", self.buf[:len(self.buf) - keep]))
                        self.buf = self.buf[len(self.buf) - keep:] if keep else ""
                    break
                if j > 0:
                    out.append(("think", self.buf[:j]))
                self.buf = self.buf[j + len(self.CLOSE):]
                self.in_think = False
        return [(t, x) for (t, x) in out if x]

    def flush(self) -> list[tuple[str, str]]:
        rest, self.buf = self.buf, ""
        tag = "think" if self.in_think else "delta"
        self.in_think = False
        return [(tag, rest)] if rest else []


class _TextDeltaFilter:
    """流式正文过滤器：把写进正文的 `<tool_call>…</tool_call>` 块挡在显示层之外。

    背景：本地模型不产原生 tool_calls，而是把调用写进正文，执行侧靠
    _extract_text_tool_calls 从**完整 content** 里解析。但 delta 是边生成边下发的，
    不过滤就会把整段 JSON 逐字打到气泡里，直到 done 用干净正文覆盖——
    实测第一轮 1.15s~2.00s 全是这段裸 JSON。

    只作用于下发路径，不碰 round_cols / content，解析与执行完全不受影响。
    """

    OPEN = "<tool_call>"
    CLOSE = "</tool_call>"

    __slots__ = ("_buf", "_suppress")

    def __init__(self) -> None:
        self._buf = ""
        self._suppress = False

    @staticmethod
    def _tail_prefix(text: str, marker: str) -> int:
        """text 末尾有多少字符正好是 marker 的前缀（标记会被 token 切开，必须跨块判断）。"""
        limit = min(len(text), len(marker) - 1)
        for k in range(limit, 0, -1):
            if text.endswith(marker[:k]):
                return k
        return 0

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        out: list[str] = []
        while self._buf:
            if self._suppress:
                idx = self._buf.find(self.CLOSE)
                if idx < 0:
                    keep = self._tail_prefix(self._buf, self.CLOSE)
                    self._buf = self._buf[-keep:] if keep else ""
                    break
                self._buf = self._buf[idx + len(self.CLOSE):]
                self._suppress = False
                continue
            idx = self._buf.find(self.OPEN)
            if idx < 0:
                keep = self._tail_prefix(self._buf, self.OPEN)
                if keep:
                    out.append(self._buf[:-keep])
                    self._buf = self._buf[-keep:]
                else:
                    out.append(self._buf)
                    self._buf = ""
                break
            out.append(self._buf[:idx])
            self._buf = self._buf[idx + len(self.OPEN):]
            self._suppress = True
        return "".join(out)

    def flush(self) -> str:
        """收尾：仍在抑制中说明调用块没闭合，剩余丢弃即可（执行用的是原始 content）。"""
        rest = "" if self._suppress else self._buf
        self._buf = ""
        return rest


def _extract_text_tool_calls(content: str) -> tuple[list[dict[str, Any]], str]:
    """兜底：本地模型常把工具调用写进文本 `<tool_call>{...}</tool_call>`，解析成伪 tool_calls。

    兼容三种写法：带 <tool_call> 标签；裸 JSON 且含 name；裸 JSON 仅含参数（按键反推）。
    返回 (tool_calls, 剥离调用块后的剩余文本)。
    """
    calls: list[dict[str, Any]] = []
    if not content:
        return calls, content or ""
    blocks = _TOOLCALL_RE.findall(content)
    remainder = _TOOLCALL_RE.sub("", content).strip()
    for block in blocks:
        try:
            obj = json.loads(block)
        except Exception:
            # 模型写坏了调用 JSON。不能静默 continue，否则它以为已经调用过、继续编答案。
            # 变成一条伪调用，由编排循环回一条"格式不对，请重试"的观察消息。
            calls.append({
                "id": uuid.uuid4().hex[:8],
                "type": "function",
                "function": {"name": _BAD_CALL, "arguments": "{}"},
            })
            continue
        if isinstance(obj, dict) and obj.get("name"):
            args = obj.get("arguments") or {}
            calls.append({
                "id": uuid.uuid4().hex[:8],
                "type": "function",
                "function": {
                    "name": obj["name"],
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            })
            continue
        # 是合法 JSON 但没有 name：先按键反推工具名，反推不出来才当坏块提示重写
        if isinstance(obj, dict):
            # 形如 {"arguments": {...}} 的残缺调用，先剥掉外壳再反推
            _inner = obj.get("arguments")
            _probe = _inner if isinstance(_inner, dict) and len(obj) == 1 else obj
            tname, targs = _infer_tool_name(_probe)
        else:
            tname, targs = "", {}
        if tname:
            calls.append({
                "id": uuid.uuid4().hex[:8],
                "type": "function",
                "function": {
                    "name": tname,
                    "arguments": json.dumps(targs, ensure_ascii=False),
                },
            })
        else:
            calls.append({
                "id": uuid.uuid4().hex[:8],
                "type": "function",
                "function": {"name": _BAD_CALL, "arguments": "{}"},
            })
    # 无标签块时，尝试把整段文本当作裸 JSON 解析（弱模型常省略标签与 name）
    if not calls:
        try:
            obj = json.loads(remainder)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            tname, args = _infer_tool_name(obj)
            if tname:
                calls.append({
                    "id": uuid.uuid4().hex[:8],
                    "type": "function",
                    "function": {
                        "name": tname,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                })
                remainder = ""
    return calls, remainder


def _local_tool_guidance(defs: list[dict[str, Any]]) -> str:
    """为本地 GGUF 模型生成工具调用引导（文本兜底式 function calling）。

    本地模型不产出原生 OpenAI tool_calls，这里把工具清单与
    `<tool_call>` 输出格式写进 system，配合 _extract_text_tool_calls 兜底解析。
    """
    if not defs:
        return ""
    lines: list[str] = ["你可以在需要时调用下列工具获取信息或操作文件。可用工具："]
    for d in defs:
        name = d.get("name", "")
        desc = (d.get("description", "") or "").rstrip("。.")
        props = (d.get("parameters") or {}).get("properties") or {}
        arg_desc = [f'"{p}": "{(pdef or {}).get("description", "")}"' for p, pdef in props.items()]
        args_str = ", ".join(arg_desc) if arg_desc else "无参数"
        lines.append(f"- {name}：{desc}。参数：{{{args_str}}}")
    lines += [
        "",
        "调用规则：",
        "1. 问题需要联网资料、查阅知识库或读写文件时，先调用对应工具；不依赖工具的问题直接回答。",
        "2. 需要调用工具时，本轮只输出一个调用块，不要附带其他解释；name 必须填写工具名，不能省略，格式严格为：",
        '<tool_call>{"name": "工具名", "arguments": {"参数名": "参数值"}}</tool_call>',
        "   示例：<tool_call>{\"name\": \"web_search\", \"arguments\": {\"query\": \"佛山今天天气\"}}</tool_call>",
        "3. 工具结果返回后，再依据结果用中文回答用户；不要编造工具结果。",
    ]
    # 真装了技能才补这条硬规则：一个技能都没有（或全被停用）时写了也是让模型白调一轮 load_skill
    if any(d.get("name") == "load_skill" for d in defs) and \
            any(not skills_store.is_disabled(x["name"]) for x in skills_store.scan()):
        lines.append(
            "4. 上面有「你可以调用技能」清单时：用户的要求只要与某个技能的描述相符，"
            "必须先调用 load_skill 读出该技能全文，再严格按里面的步骤、模板与输出结构作答；"
            "不要凭印象直接写。技能写到的附件用 load_skill 的 file 参数读取。"
        )
    return "\n".join(lines)


@app.get("/api/agent/tools")
def agent_tools() -> dict[str, Any]:
    return {"items": tools.list_tool_definitions()}


@app.get("/api/skills")
def skills_list(reload: int = 0) -> dict[str, Any]:
    """技能清单（只读）。reload=1 时强制重扫 skills/ 目录。"""
    if reload:
        skills_store.reload()
    else:
        skills_store.scan()
    items = skills_store.summary()
    cfg = config.get("skills") or {}
    return {
        "items": items,
        "count": len(items),
        "dir": str(skills_store.skills_dir()),
        "config": {
            "enabled": bool(cfg.get("enabled", True)),
            "auto_load": bool(cfg.get("auto_load", True)),
            "index_limit": int(cfg.get("index_limit", 2000)),
            "auto_load_limit": int(cfg.get("auto_load_limit", 4000)),
            "auto_attach_chars": int(cfg.get("auto_attach_chars", 2500)),
            "disabled": skills_store.disabled_names(),
        },
    }


def _recycle_path(path: Path) -> None:
    """把文件/目录送进回收站（FOF_ALLOWUNDO），不做不可恢复的硬删除。"""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 0x0004, 0x0010, 0x0040, 0x0400
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = str(path) + "\0"          # 末尾的 \0 由 ctypes 补，这里凑成双 \0 结尾
    op.fFlags = FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0 or op.fAnyOperationsAborted:
        raise OSError(f"送回收站失败（code {code}）")


@app.post("/api/skills/toggle")
def skills_toggle(payload: dict[str, Any]) -> dict[str, Any]:
    """启用 / 停用某个技能：只改 config.json 的 skills.disabled，不碰技能文件。"""
    name = str(payload.get("name") or "").strip()
    if not name:
        return {"ok": False, "message": "缺少技能名"}
    enabled = bool(payload.get("enabled", True))
    try:
        fresh = load_config()
    except Exception:
        fresh = json.loads(json.dumps(config, ensure_ascii=False))
    sec = fresh.get("skills")
    if not isinstance(sec, dict):
        sec = {}
        fresh["skills"] = sec
    cur = sec.get("disabled")
    names = [str(x) for x in cur] if isinstance(cur, list) else []
    if enabled:
        names = [n for n in names if n.strip().lower() != name.lower()]
    elif name.lower() not in {n.strip().lower() for n in names}:
        names.append(name)
    sec["enabled"] = sec.get("enabled", True)
    sec["disabled"] = names
    try:
        save_config(fresh)
    except Exception as exc:
        return {"ok": False, "message": f"配置写入失败：{exc}"}
    config["skills"] = sec
    skills_store.set_disabled(names)
    return {"ok": True, "name": name, "enabled": enabled, "disabled": skills_store.disabled_names()}


@app.post("/api/skills/delete")
def skills_delete(payload: dict[str, Any]) -> dict[str, Any]:
    """删除某个技能：目录型删整个技能目录，单文件型删那个 md；一律送回收站。"""
    name = str(payload.get("name") or "").strip()
    item = next((x for x in skills_store.summary() if x["name"] == name), None)
    if not item:
        return {"ok": False, "message": f"没有名为「{name}」的技能"}
    root = skills_store.skills_dir().resolve()
    try:
        src = (root / item["rel"]).resolve()
        target = src if item.get("single_file") else src.parent
    except OSError as exc:
        return {"ok": False, "message": f"路径解析失败：{exc}"}
    if target == root or not target.is_relative_to(root):
        return {"ok": False, "message": "目标不在 skills 目录内，已拒绝"}
    if not target.exists():
        return {"ok": False, "message": "技能文件已不存在，可点 ⟳ 重扫"}
    try:
        _recycle_path(target)
    except Exception as exc:
        return {"ok": False, "message": f"删除失败：{exc}"}
    # 删掉的技能从停用名单里一并清掉，免得 config 里攒一堆无效名字
    if skills_store.is_disabled(name):
        kept = [n for n in skills_store.disabled_names() if n.lower() != name.lower()]
        try:
            fresh = load_config()
            sec = fresh.get("skills")
            if isinstance(sec, dict):
                sec["disabled"] = kept
                save_config(fresh)
                config["skills"] = sec
        except Exception:
            pass
        skills_store.set_disabled(kept)
    skills_store.reload()
    return {"ok": True, "name": name, "path": str(target), "message": "已移到回收站"}


_BAD_SKILL_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_IMPORT_MAX_BYTES = 30 * 1024 * 1024
_IMPORT_MAX_FILES = 2000


def _safe_skill_name(raw: str) -> str:
    """技能目录名/文件名只留安全字符：去掉路径分隔符、Windows 非法字符与控制符。"""
    s = _BAD_SKILL_NAME.sub("", str(raw or "")).strip().strip(".").strip()
    return s[:40]


@app.post("/api/skills/create")
def skills_create(payload: dict[str, Any]) -> dict[str, Any]:
    """新建一个技能：建目录 + 写一份带 front matter 的 SKILL.md 骨架。"""
    name = _safe_skill_name(payload.get("name"))
    if not name:
        return {"ok": False, "message": '名字不能为空，也不能含 \\ / : * ? " < > |'}
    desc = " ".join(str(payload.get("description") or "").split())[:300] or "一句话说明「什么情况下该用它」"
    body = str(payload.get("body") or "").strip() or "## 步骤\n\n1. \n\n## 输出格式\n\n"
    root = skills_store.skills_dir()
    target = root / name
    if target.exists() or (root / f"{name}.md").exists():
        return {"ok": False, "message": f"已经有一个叫「{name}」的技能了，换个名字或先删掉旧的"}
    try:
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\n{body}\n",
            encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "message": f"创建失败：{exc}"}
    skills_store.reload()
    return {"ok": True, "name": name, "path": str(target),
            "message": f"已创建 skills/{name}/SKILL.md，点开可以对照着改"}


@app.post("/api/skills/save")
def skills_save(payload: dict[str, Any]) -> dict[str, Any]:
    """保存技能正文或某个附件：先留一份 .bak，再原子写（UTF-8 无 BOM）。"""
    name = str(payload.get("name") or "").strip()
    rel = str(payload.get("file") or "").strip().replace("\\", "/").lstrip("/")
    content = payload.get("content")
    if not isinstance(content, str):
        return {"ok": False, "message": "内容必须是文本"}
    if len(content.encode("utf-8")) > 512 * 1024:
        return {"ok": False, "message": "超过单文件 512KB 上限"}
    item = next((x for x in skills_store.summary() if x["name"] == name), None)
    if not item:
        return {"ok": False, "message": f"没有名为「{name}」的技能"}
    if skills_store.is_disabled(name):
        return {"ok": False, "message": f"技能「{name}」已停用，先启用再改"}
    root = skills_store.skills_dir().resolve()
    try:
        src = (root / item["rel"]).resolve()
        if not src.is_relative_to(root):
            return {"ok": False, "message": "技能路径不在 skills 目录内，已拒绝"}
        if rel:
            if item.get("single_file"):
                return {"ok": False, "message": "单文件技能没有附件，只能改它自己的正文"}
            base = src.parent
            target = (base / rel).resolve()
            if not target.is_relative_to(base):
                return {"ok": False, "message": f"路径越界，禁止写技能目录之外的文件：{rel}"}
            if not target.exists():
                return {"ok": False, "message": f"附件不存在：{rel}"}
        else:
            target = src
    except OSError as exc:
        return {"ok": False, "message": f"路径解析失败：{exc}"}
    if not target.is_relative_to(root):
        return {"ok": False, "message": "目标不在 skills 目录内，已拒绝"}
    if target.suffix.lower() not in skills_store._TEXT_EXTS:
        return {"ok": False, "message": f"只能保存文本文件，不接受 {target.suffix or '无扩展名'}"}
    try:
        shutil.copy2(target, target.with_name(target.name + ".bak"))
        _atomic_write_text(target, content)
    except OSError as exc:
        return {"ok": False, "message": f"保存失败：{exc}"}
    skills_store.reload()
    return {"ok": True, "name": name, "file": rel, "chars": len(content),
            "message": f"已保存 {rel or 'SKILL.md'}（{len(content)} 字），原文件留了一份 .bak"}


@app.post("/api/skills/import")
async def skills_import(request: Request, name: str = "", overwrite: int = 0) -> dict[str, Any]:
    """导入 zip 包：把豆包/Claude 导出的 skill 压成 zip 直接丢进来。

    不依赖 python-multipart：前端把文件原始字节当请求体发过来。解包自己做（不用
    extractall），逐条校验越界路径与体积，最后把识别到的技能目录搬进 skills/。
    """
    raw = await request.body()
    if not raw:
        return {"ok": False, "message": "没有收到文件内容"}
    if len(raw) > _IMPORT_MAX_BYTES:
        return {"ok": False, "message": f"压缩包超过 {_IMPORT_MAX_BYTES // 1048576}MB，请先精简再导入"}
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return {"ok": False, "message": "这不是 zip 压缩包：请把 skill 文件夹压缩成 .zip 再导入"}
    infos = [i for i in zf.infolist()
             if not i.is_dir() and "__MACOSX" not in i.filename and not i.filename.endswith(".DS_Store")]
    if len(infos) > _IMPORT_MAX_FILES:
        return {"ok": False, "message": f"压缩包内文件太多（{len(infos)} 个，上限 {_IMPORT_MAX_FILES}）"}
    total = 0
    for i in infos:
        norm = i.filename.replace("\\", "/")
        parts = Path(norm).parts
        if norm.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", norm):
            return {"ok": False, "message": f"压缩包里有越界路径，已拒绝：{i.filename}"}
        total += i.file_size
        if total > _IMPORT_MAX_BYTES:
            return {"ok": False, "message": "解压后体积过大，已拒绝"}

    root = skills_store.skills_dir()
    tmp = root / f".import_{uuid.uuid4().hex[:8]}"
    stage = tmp / "src"
    imported: list[str] = []
    skipped: list[str] = []
    try:
        stage.mkdir(parents=True)
        for i in infos:
            dest = (stage / i.filename.replace("\\", "/")).resolve()
            if not dest.is_relative_to(stage.resolve()):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(i) as src, open(dest, "wb") as out:
                while True:
                    chunk = src.read(262144)
                    if not chunk:
                        break
                    out.write(chunk)

        dirs = [d for d in [stage, *[x for x in stage.rglob("*") if x.is_dir()]]
                if any((d / n).exists() for n in ("SKILL.md", "skill.md", "skills.md"))]
        roots = [d for d in dirs if not any(p != d and p in d.parents for p in dirs)]
        singles: list[Path] = []
        for md in sorted(stage.glob("*.md")):
            if md.name.lower() in ("skill.md", "skills.md"):
                continue
            try:
                head = md.read_text(encoding="utf-8-sig", errors="replace")[:2000]
            except OSError:
                continue
            if head.startswith("---") and re.search(r"(?m)^name\s*:", head):
                singles.append(md)
        if not roots and not singles:
            return {"ok": False, "message": "包里没找到技能：需要 <技能名>/SKILL.md，或带 front matter 的单个 md"}

        for src_dir in roots:
            default_name = _safe_skill_name(name) if src_dir == stage else _safe_skill_name(src_dir.name)
            dest_name = default_name or f"导入技能-{uuid.uuid4().hex[:4]}"
            dest = root / dest_name
            if dest.exists():
                if not overwrite:
                    skipped.append(dest_name)
                    continue
                _recycle_path(dest)
            dest.mkdir(parents=True)
            for child in src_dir.iterdir():
                shutil.move(str(child), str(dest / child.name))
            imported.append(dest_name)

        for md in singles:
            dest_name = _safe_skill_name(md.stem) or f"导入技能-{uuid.uuid4().hex[:4]}"
            dest = root / f"{dest_name}.md"
            if dest.exists():
                if not overwrite:
                    skipped.append(dest_name)
                    continue
                _recycle_path(dest)
            shutil.move(str(md), str(dest))
            imported.append(dest_name)
    except OSError as exc:
        return {"ok": False, "message": f"解包失败：{exc}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        skills_store.reload()

    msg = f"导入 {len(imported)} 个技能" + (f"，跳过已存在的 {len(skipped)} 个：{'、'.join(skipped)}" if skipped else "")
    return {"ok": True, "imported": imported, "skipped": skipped, "message": msg}


@app.get("/api/skills/hits")
def skills_hits(limit: int = 20) -> dict[str, Any]:
    """最近哪些技能被命中过（自动预加载 / 模型主动 load），用来判断描述写得准不准。"""
    items = skills_store.hits(max(1, min(200, limit)))
    return {"items": items, "count": len(items)}


@app.get("/api/skills/detail")
def skills_detail(name: str, file: str = "") -> dict[str, Any]:
    """看技能里面到底写了什么（只读）：不传 file 读 SKILL.md 正文，传了读该附件。"""
    res = skills_store.load(name, file)
    body = res.get("content") or ""
    item = next((x for x in skills_store.summary() if x["name"] == res.get("name")), None)
    return {
        "ok": bool(res.get("found")),
        "name": res.get("name") or name,
        "file": (file or "").replace("\\", "/"),
        "content": body,
        "chars": len(body),
        "message": res.get("answer") or "",
        "description": (item or {}).get("description", ""),
        "attachments": (item or {}).get("attachment_list", []),
    }


@app.get("/api/mcp/status")
def mcp_status() -> dict[str, Any]:
    """MCP server 连接状态；未启用时返回空壳，前端据此决定是否显示入口。"""
    mgr = mcp_client.get_manager()
    if mgr is None:
        return {
            "enabled": False,
            "started": False,
            "loading": False,
            "servers": [],
            "server_count": 0,
            "tool_total": 0,
        }
    return mgr.status()


@app.post("/api/mcp/reload")
async def mcp_reload() -> dict[str, Any]:
    """重读 config.json 的 mcp 段并重连全部 server（改完配置不用重启主服务）。"""
    mcp_cfg = config.get("mcp") or {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            fresh = json.load(f)
        if isinstance(fresh, dict) and isinstance(fresh.get("mcp"), dict):
            mcp_cfg = fresh["mcp"]
            config["mcp"] = mcp_cfg
    except Exception:
        pass
    mgr = mcp_client.get_manager()
    if mgr is None:
        mcp_client.register_manager(mcp_cfg, BASE_DIR)
        return {"ok": True, "started": bool(mcp_cfg.get("enabled"))}
    mgr.cfg = mcp_cfg
    return mgr.reload(BASE_DIR)


@app.post("/api/agent/run-tool")
async def agent_run_tool(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    name = body.get("tool") or ""
    arguments = body.get("arguments") or {}
    confirmed = bool(body.get("confirmed", False))
    wid = body.get("workspace_id") or _default_workspace()["id"]
    if not name:
        return JSONResponse({"ok": False, "error": "缺少工具名"}, status_code=400)
    try:
        result = tools.execute_tool(name, arguments, wid, confirmed)
        return {"ok": True, "result": result}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/conversations")
async def create_conversation(req: Request) -> dict[str, Any]:
    try:
        body = await req.json()
    except Exception:
        body = {}
    title = (body.get("title") or "新对话").strip() or "新对话"
    data = new_conversation(title, body.get("workspace_id"))
    return data


@app.post("/api/conversations/{conv_id}/branch")
async def branch_conversation(conv_id: str, req: Request) -> Any:
    """从指定位置分叉：复制此前的内容为新会话，两边的后续各走各的。

    两种切法：
      index —— 按消息下标切（前端点某条消息上的「分支」）；
      seq   —— 按事件流序号切（Trajectory 面板点任意一条事件，精确到工具调用中间）。
    seq 优先：它由事件流重建，能反映重新生成 / 编辑重发造成的截断。
    """
    data = get_conversation(conv_id)
    if not data:
        return JSONResponse({"error": "会话不存在"}, status_code=404)
    try:
        body = await req.json()
    except Exception:
        body = {}
    msgs = data.get("messages") or []
    seq = body.get("seq")
    branch_index = None
    if seq is not None:
        try:
            seq_i = int(seq)
        except Exception:
            return JSONResponse({"error": "seq 非法"}, status_code=400)
        cut = session_log.derive_messages(conv_id, upto_seq=seq_i)
        if not cut:
            # 事件流里还没有可用的消息（老会话未产生日志）：回退按消息下标切
            if not msgs:
                return JSONResponse({"error": "这个会话还没有内容"}, status_code=400)
            cut = [dict(m) for m in msgs]
        base_msgs = cut
    else:
        try:
            idx = int(body.get("index", len(msgs) - 1))
        except Exception:
            idx = len(msgs) - 1
        if not msgs or idx < 0 or idx >= len(msgs):
            return JSONResponse({"error": "消息位置越界"}, status_code=400)
        base_msgs = [dict(m) for m in msgs[: idx + 1]]
        branch_index = idx
    base = (data.get("title") or "新对话").strip() or "新对话"
    child = new_conversation(f"{base} · 分支", data.get("workspace_id"))
    child["messages"] = base_msgs
    child["branch_from"] = conv_id
    if branch_index is not None:
        child["branch_index"] = branch_index
    if seq is not None:
        child["branch_seq"] = seq
    child["updated_at"] = time.time()
    save_conversation(child)
    session_log.append(conv_id, "fork_out", {"to": child["id"], "seq": seq,
                                             "index": branch_index})
    session_log.append(child["id"], "fork_in", {"from": conv_id, "seq": seq,
                                                "messages": len(base_msgs)})
    return child


# ---------- 事件流（Trajectory） ----------
@app.get("/api/conversations/{conv_id}/events")
def conversation_events(conv_id: str, after: int = 0, limit: int = 2000) -> dict[str, Any]:
    """按 seq 增量读事件流：Trajectory 面板滚动加载、运行中追更都走它。"""
    conv = get_conversation(conv_id)
    if conv is None:
        return {"error": "会话不存在", "items": [], "stats": {}}
    items = session_log.read(conv_id, after_seq=int(after or 0), limit=int(limit or 2000))
    return {"items": items, "stats": session_log.stats(conv_id),
            "derived_messages": len(session_log.derive_messages(conv_id))}


@app.get("/api/conversations/{conv_id}/trajectory")
def conversation_trajectory(conv_id: str, upto_seq: int = 0) -> dict[str, Any]:
    """Trajectory 概览：事件构成、工具调用序列、耗时区间、快照与事件流的偏差。

    `upto_seq>0` 时额外返回「截至该步重建出的消息」，供前端把事件流逐步回放进主对话区。
    """
    conv = get_conversation(conv_id)
    if conv is None:
        return {"error": "会话不存在"}
    st = session_log.stats(conv_id)
    derived = session_log.derive_messages(conv_id)
    snapshot = conv.get("messages") or []
    out: dict[str, Any] = {
        "stats": st,
        "derived_count": len(derived),
        "snapshot_count": len(snapshot),
        # 两者不一致说明有截断（重新生成 / 编辑重发）或历史遗留会话未产生日志
        "in_sync": len(derived) == len(snapshot),
        "log": session_log._path(conv_id).name,
    }
    if int(upto_seq or 0) > 0:
        cut = session_log.derive_messages(conv_id, upto_seq=int(upto_seq))
        out["upto_seq"] = int(upto_seq)
        out["messages"] = cut
        out["message_count"] = len(cut)
    return out


# ---------- 运行登记（调度层） ----------
@app.get("/api/agent/runs")
def agent_runs(active_only: bool = False) -> dict[str, Any]:
    """当前在跑 / 最近跑完的对话生成。前端拿它显示「谁在跑、跑了多久」。"""
    return {"items": runs.list_runs(active_only=active_only)}


@app.post("/api/agent/runs/{run_id}/cancel")
def agent_run_cancel(run_id: str) -> dict[str, Any]:
    """按运行 ID 停止：与前端 abort SSE 连接等价，但可以从任意设备发起。"""
    ok = runs.cancel(run_id)
    return {"ok": ok, "run": runs.snapshot(run_id)}


@app.get("/api/agent/manifest")
def agent_manifest() -> dict[str, Any]:
    """工具插件清单：权限、分类、是否需确认、能否干跑、运行账。"""
    items = tools.tool_manifest()
    return {
        "items": items,
        "counts": {
            "total": len(items),
            "write": sum(1 for i in items if i.get("permission") == "write"),
            "network": sum(1 for i in items if i.get("permission") == "network"),
            "confirm": sum(1 for i in items if i.get("needs_confirm")),
        },
    }


@app.get("/api/conversations")
def conversations(workspace_id: Optional[str] = None) -> dict[str, Any]:
    return {"items": list_conversations(workspace_id)}


@app.get("/api/conversations/search")
def search_conversations(q: str = "", workspace_id: Optional[str] = None,
                         limit: int = 20) -> dict[str, Any]:
    """会话全文搜索：标题 + 每条消息正文，返回命中片段。

    会话文件都在本地小文件，直接遍历比维护倒排索引省事；命中只保留前后各
    一段上下文，前端点开就跳到那条会话。
    """
    keyword = (q or "").strip()
    if not keyword:
        return {"items": [], "keyword": ""}
    needle = keyword.lower()
    default_id = _default_workspace()["id"]
    wid = workspace_id or default_id
    out: list[dict[str, Any]] = []
    for p in CONV_DIR.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("workspace_id", default_id) != wid:
            continue
        title = data.get("title", "新对话")
        hits: list[dict[str, Any]] = []
        for i, m in enumerate(data.get("messages", [])):
            text = m.get("content") or ""
            pos = text.lower().find(needle)
            if pos < 0:
                continue
            start = max(0, pos - 24)
            end = min(len(text), pos + len(needle) + 36)
            hits.append({
                "index": i,
                "role": m.get("role") or "user",
                "snippet": ("…" if start > 0 else "") + text[start:end].replace("\n", " ")
                           + ("…" if end < len(text) else ""),
            })
            if len(hits) >= 6:
                break
        title_hit = needle in (title or "").lower()
        if not hits and not title_hit:
            continue
        out.append({
            "id": data.get("id", p.stem),
            "title": title,
            "updated_at": data.get("updated_at", 0),
            "count": len(data.get("messages", [])),
            "pinned": bool(data.get("pinned")),
            "archived": bool(data.get("archived")),
            "title_hit": title_hit,
            "hits": hits,
            "hit_count": len(hits),
        })
    out.sort(key=lambda x: (bool(x.get("pinned")), float(x.get("updated_at") or 0)), reverse=True)
    return {"items": out[:max(1, min(int(limit or 20), 100))], "keyword": keyword}


@app.patch("/api/conversations/{conv_id}")
async def update_conversation(conv_id: str, req: Request) -> Any:
    """改标题 / 置顶 / 归档。只动这三个字段，不碰消息。"""
    data = get_conversation(conv_id)
    if data is None:
        return JSONResponse({"error": "会话不存在"}, status_code=404)
    try:
        body = await req.json()
    except Exception:
        body = {}
    if "title" in body:
        title = (body.get("title") or "").strip()
        if title:
            data["title"] = title[:80]
    for key in ("pinned", "archived"):
        if key in body:
            data[key] = bool(body.get(key))
    # 改名/置顶/归档都不算内容更新，不推 updated_at，免得把旧会话顶到列表最前
    save_conversation(data)
    return {"ok": True, "id": data["id"], "title": data.get("title", ""),
            "pinned": bool(data.get("pinned")), "archived": bool(data.get("archived"))}


@app.get("/api/conversations/{conv_id}")
def conversation_detail(conv_id: str) -> Any:
    data = get_conversation(conv_id)
    return data if data else JSONResponse({"error": "会话不存在"}, status_code=404)


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: str) -> dict[str, Any]:
    p = _conv_path(conv_id)
    if p.exists():
        p.unlink()
    # 事件流跟着会话一起清：留着既没人读，又白占地方
    session_log.delete(conv_id)
    return {"ok": True}


def _safe_file_name(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", (title or "对话")).strip()
    return name or "对话"


def _conversation_to_text(data: dict[str, Any]) -> str:
    lines = [
        f"标题：{data.get('title', '新对话')}",
        f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    for m in data.get("messages", []):
        role = "我" if m.get("role") == "user" else "AI"
        lines.append(f"【{role}】")
        lines.append(m.get("content", "") or "")
        lines.append("")
    return "\n".join(lines)


def _conv_has_images(data: dict[str, Any]) -> bool:
    return any(m.get("images") for m in data.get("messages", []))


def _build_docx(data: dict[str, Any]) -> bytes:
    import base64
    import io
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")

    doc.add_heading(data.get("title", "新对话"), level=1)
    doc.add_paragraph(f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")

    for m in data.get("messages", []):
        role = "我" if m.get("role") == "user" else "AI"
        doc.add_paragraph(f"【{role}】")
        if m.get("content"):
            doc.add_paragraph(m["content"])
        for uri in (m.get("images") or []):
            try:
                _, _, b64 = str(uri).partition(",")
                raw = base64.b64decode(b64)
                doc.add_picture(io.BytesIO(raw), width=Inches(4.5))
            except Exception:
                doc.add_paragraph("[图片]")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


@app.get("/api/conversations/{conv_id}/export")
def export_conversation(conv_id: str, format: str = "auto") -> Response:
    data = get_conversation(conv_id)
    if not data:
        return JSONResponse({"error": "会话不存在"}, status_code=404)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"{_safe_file_name(data.get('title'))}_{stamp}"
    has_img = _conv_has_images(data)

    if format == "json":
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"{base}.json"
        media = "application/json; charset=utf-8"
        ext = "json"
    elif format == "docx" or (format == "auto" and has_img):
        body = _build_docx(data)
        filename = f"{base}.docx"
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ext = "docx"
    else:
        body = _conversation_to_text(data).encode("utf-8")
        filename = f"{base}.txt"
        media = "text/plain; charset=utf-8"
        ext = "txt"

    fallback = f"conversation_{conv_id}.{ext}"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"
        )
    }
    return Response(content=body, media_type=media, headers=headers)


@app.post("/api/model/reload")
def reload_model() -> dict[str, Any]:
    try:
        engine.load(_active_model_cfg())
        return {"ok": True, "engine": engine.status()}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/model/unload")
def unload_model() -> dict[str, Any]:
    try:
        engine.unload()
        return {"ok": True, "engine": engine.status()}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


class _StreamCancelled(Exception):
    """用户点了「停止」：不是故障，按中断收尾，不落失败标记。"""


@app.post("/api/chat/stream")
async def chat_stream(req: Request) -> StreamingResponse:
    body = await req.json()
    conv_id = body.get("conversation_id")
    message = (body.get("message") or "").strip()
    raw_images = body.get("images") or []
    override = body.get("settings") or {}
    ws_id = body.get("workspace_id")
    quoted = body.get("quoted") or None

    conv = get_conversation(conv_id) if conv_id else None
    if conv is None:
        conv = new_conversation(message[:20] or "新对话", ws_id)

    # ---- 停止生成 ----
    # 前端点「停止」= abort 掉 SSE 连接。Starlette 的 StreamingResponse 一旦发现断连
    # 会直接取消整个流任务，sse_gen 里其实轮不到 except 收尾；所以断连由下面这个
    # 轮询任务负责：置位取消标志、关掉上游生成器（llama-server 随之停止解码）、
    # 再把已经吐出来的部分按「中断」落盘。
    cancel_event = threading.Event()
    finished_event = threading.Event()
    saved_state = {"done": False}

    # 已下发的原始增量（停止时据此保存半截回答）与本轮产物（跟着助手消息落盘）
    live: list[str] = []
    answer_images: list[str] = []
    answer_media: list[dict[str, str]] = []
    _upstream: dict[str, Any] = {"it": None}

    def _save_interrupted() -> None:
        """把手动停止时的半截回答按 interrupted 落盘（幂等，重复调用只存一次）。"""
        if saved_state["done"]:
            return
        saved_state["done"] = True
        part = clean_think("".join(live)).strip()
        try:
            if part:
                conv["messages"] = history + [
                    {"role": "user", "content": message, "images": images},
                    {"role": "assistant", "content": part, "images": list(answer_images),
                     "media": list(answer_media), "interrupted": True,
                     **({"thinking": "".join(think_live).strip()}
                        if "".join(think_live).strip() else {})},
                ]
            else:
                # 一个字都没吐出来：只留用户这条，别挂一条空回复
                conv["messages"] = history + [
                    {"role": "user", "content": message, "images": images},
                ]
            conv["updated_at"] = time.time()
            if not conv.get("title") or conv["title"] == "新对话":
                conv["title"] = (message[:20] or "新对话")
            save_conversation(conv)
        except Exception:  # noqa: BLE001
            pass

    async def _stop_upstream() -> None:
        """让当前这次生成真的停下来。

        本地模型是进程内 llama.cpp，只关上层生成器等于不取队列，worker 线程照样
        一路解码到底、还占着推理锁；所以先通知引擎自己放弃剩下的 token，再关生成器
        （云端模型 / httpx 那条路靠关流让服务端停止）。
        """
        try:
            engine.cancel()
        except Exception:  # noqa: BLE001
            pass
        for _ in range(10):
            it = _upstream["it"]
            if it is None:
                return
            try:
                it.close()
                _upstream["it"] = None
                return
            except Exception:  # noqa: BLE001
                await asyncio.sleep(0.3)

    async def _watch_disconnect() -> None:
        try:
            while not finished_event.is_set():
                if await req.is_disconnected():
                    cancel_event.set()
                    await _stop_upstream()
                    _save_interrupted()
                    return
                await asyncio.sleep(0.25)
        except Exception:  # noqa: BLE001
            return

    _watch_task = asyncio.create_task(_watch_disconnect())

    think_live: list[str] = []

    def _guarded(iterator):
        """逐块下发；退出时显式关闭上游生成器（正常结束、取消、异常都一样）。"""
        _upstream["it"] = iterator
        try:
            for item in iterator:
                if cancel_event.is_set():
                    raise _StreamCancelled()
                yield item
        finally:
            if _upstream["it"] is iterator:
                _upstream["it"] = None
            _close = getattr(iterator, "close", None)
            if _close is not None:
                try:
                    _close()
                except Exception:  # noqa: BLE001
                    pass

    _think_split = None

    def _with_think(iterator):
        """在 _guarded 之上再套一层：把思考段从正文里拆成 ('think', 文本)。"""
        nonlocal _think_split
        if _think_split is None:
            _think_split = _ThinkSplitter(lead=bool(active_cfg.get("enable_thinking")))
        for _item in _guarded(iterator):
            # 两种上游形态都要认：complete_stream 给 ("delta", 文本) 二元组，
            # chat_stream 直接给字符串。早先按二元组硬解包，纯对话路径（不带工具）
            # 一开流就报 "not enough values to unpack"，正文一个字都出不来。
            if isinstance(_item, tuple) and len(_item) == 2:
                _kind, _payload = _item
            else:
                _kind, _payload = "delta", _item
            if _kind != "delta":
                for _tag, _txt in _think_split.flush():
                    yield _tag, _txt
                yield _kind, _payload
                continue
            for _tag, _txt in _think_split.feed(str(_payload)):
                yield _tag, _txt

    defaults = config["defaults"]
    settings = {**defaults, **override}

    active_cfg = _active_model_cfg()
    vision = bool(active_cfg.get("vision"))

    # ---- 重新生成 / 编辑后重发 ----
    # 两者都是「先把会话截断到那一轮之前，再当成一次普通发送」：后面的落盘逻辑
    # 照旧 append 用户消息 + 助手回答，存下来就是正确结果，不用第二套保存代码。
    _regenerate = bool(body.get("regen"))
    _edit_index = body.get("edit_index")
    if _regenerate or _edit_index is not None:
        _msgs = conv.get("messages", [])
        if _regenerate:
            _idx = next((i for i in range(len(_msgs) - 1, -1, -1)
                         if _msgs[i].get("role") == "user"), None)
            if _idx is not None:
                message = (_msgs[_idx].get("content") or "").strip()
                raw_images = _msgs[_idx].get("images") or []
                conv["messages"] = _msgs[:_idx]
        else:
            try:
                _idx = int(_edit_index)
            except (TypeError, ValueError):
                _idx = -1
            if 0 <= _idx < len(_msgs) and _msgs[_idx].get("role") == "user":
                # 编辑后的正文由前端放在 message 里；没带图就沿用该条原有的图
                if not raw_images:
                    raw_images = _msgs[_idx].get("images") or []
                conv["messages"] = _msgs[:_idx]

    # ---- harness 层：事件流登记 + 运行登记 ----
    # 事件流是旁路，写失败不影响对话；运行登记让「谁在跑」可查、可远程停。
    conv_id_live = conv.get("id")
    # 顺序要紧：先把截断标记写进流，再写本轮提问。
    # 反过来的话，推导时「先追加新提问、再按 keep 截断」会把这条提问自己截掉，
    # 回放/分叉就得到一条没有问题的答案。
    if _regenerate or _edit_index is not None:
        # 重新生成 / 编辑重发把历史截短了：只在流里插标记，不回写旧事件
        session_log.append(conv_id_live, "rewind", {
            "keep": len(conv.get("messages") or []),
            "reason": "regenerate" if _regenerate else "edit",
        })
    session_log.append(conv_id_live, "user", {
        "content": message,
        "images": len(raw_images),
        "regen": bool(_regenerate),
        "edit_index": _edit_index,
        "quoted": bool(quoted),
    })
    _run = runs.start(
        conv_id_live,
        model=str(_active_model_cfg().get("name")
                  or _active_model_cfg().get("model") or ""),
        tools=bool(body.get("use_tools", True)),
        workspace_id=ws_id,
    )
    _run_id = _run["run_id"]
    # 取消开关挂上去：/api/agent/runs/{id}/cancel 与前端 abort 走同一个 Event
    runs.attach(_run_id, cancel_event)

    # 压缩并落盘本次图片（纯文字模型不收图）
    max_edge = int(settings.get("max_image_edge", 1024))
    images: list[str] = []
    image_errors: list[str] = []
    if vision:
        for idx, uri in enumerate(raw_images):
            try:
                images.append(encode_image_data_uri(uri, max_edge))
            except Exception as exc:  # noqa: BLE001
                # 不再静默丢图：记下来，在流里明确告知前端是哪一张、为什么失败
                image_errors.append(
                    f"第 {idx + 1} 张图片没能处理：{type(exc).__name__}: {exc}"
                )
    elif raw_images:
        image_errors.append(
            f"当前模型不支持看图，已忽略 {len(raw_images)} 张图片；换一个 VL 模型再试"
        )

    history = conv.get("messages", [])
    # 纯文字模型：剥离历史消息里的图片，只保留文字
    history_for_model = history if vision else [
        {**m, "images": []} for m in history
    ]

    # 知识库 RAG：检索当前工作区相关片段，拼入系统提示词
    use_rag = bool(body.get("use_rag", True))
    rag_context = ""
    rag_sources: list[dict[str, Any]] = []
    if use_rag and ws_id and rag_store.workspace_has_knowledge(ws_id):
        _rag_cfg = config.get("rag") or {}
        _rag_top_k = int(_rag_cfg.get("top_k", 5))
        _rag_threshold = float(_rag_cfg.get("score_threshold", 0.0))
        hits = rag_store.search(ws_id, message, top_k=_rag_top_k, score_threshold=_rag_threshold)
        if hits:
            rag_context = "\n".join(f"【{h['doc_name']}】{h['text']}" for h in hits)
            seen: set[str] = set()
            for h in hits:
                if h["doc_name"] in seen:
                    continue
                seen.add(h["doc_name"])
                rag_sources.append({
                    "doc_name": h["doc_name"],
                    "chunk_id": h["chunk_id"],
                    "chunk_index": h["chunk_index"],
                    "score": h["score"],
                    "preview": h["text"][:120],
                    "text": h["text"],
                })

    # 长期记忆：召回相关背景 / 偏好，拼入系统提示词
    use_memory = bool(body.get("use_memory", True))
    memory_context = ""
    if use_memory and memory_store.has_memory():
        mem_hits = memory_store.search(message, top_k=5)
        # 单条记忆本身可能很长（用户手记的项目设定），几条叠起来会把系统提示撑成大头，
        # 挤掉真正的历史；这里给注入设总量上限，超出的整条不带，并注明还有几条。
        _MEM_LIMIT = 1600
        picked: list[str] = []
        used = 0
        for h in mem_hits:
            line = "· %s" % h["content"]
            if used + len(line) > _MEM_LIMIT:
                continue
            picked.append(line)
            used += len(line)
            if used >= _MEM_LIMIT:
                break
        if picked:
            memory_context = "\n".join(picked)
            rest = len(mem_hits) - len(picked)
            if rest > 0:
                memory_context += "\n（另有 %d 条相关记忆因篇幅未带入，必要时可再召出）" % rest

    def sse_gen():
        # answer_images / answer_media / live 都提到外层了：断连时由 _watch_disconnect
        # 直接读 live 落盘，写在生成器里那个闭包就被一起取消了，取不到。
        # ---- P3 计时：请求进入 / 模型加载 / 首字 / 收尾 ----
        _t0 = time.perf_counter()
        _t_load = 0.0
        _t_gen = None      # 真正开始解码的时刻（不含模型加载与提示词组装）
        _t_first = None    # 第一个可见字到达的时刻

        def _mark_gen() -> None:
            nonlocal _t_gen, _t_first
            _t_gen = time.perf_counter()
            _t_first = None

        def _mark_delta() -> None:
            nonlocal _t_first
            if _t_first is None:
                _t_first = time.perf_counter()

        try:
            # 本地离线模式：拦截云端模型调用，不发起任何外网请求
            if _is_local_mode() and (active_cfg.get("provider") or "local").lower() == "openai_compatible":
                yield f"data: {json.dumps({'type': 'error', 'error': '当前为本地离线模式，已禁止调用云端模型；请先切回在线模式或选用本地模型。'}, ensure_ascii=False)}\n\n"
                return

            # 生成任务还在跑：对话模型已让出显存，这时再加载会两边一起 OOM
            if _HEAVY_BUSY.locked():
                yield f"data: {json.dumps({'type': 'error', 'error': '正在执行占用显存的生成任务（对话模型已让出显存），请等它完成后再发消息。'}, ensure_ascii=False)}\n\n"
                return

            # 确保模型已加载（预加载未完成时在此阻塞等待）
            if not engine.is_loaded():
                _tl = time.perf_counter()
                engine.load(_active_model_cfg())
                _t_load = time.perf_counter() - _tl

            if image_errors:
                for _warn in image_errors:
                    yield f"data: {json.dumps({'type': 'warning', 'text': _warn}, ensure_ascii=False)}\n\n"

            if rag_sources:
                yield f"data: {json.dumps({'type': 'sources', 'sources': rag_sources, 'query': message}, ensure_ascii=False)}\n\n"

            use_tools = bool(body.get("use_tools", True))
            local_only = bool(body.get("local_only", False)) or _is_local_mode()
            online = _reachable_online()
            _all_raw = tools.list_tool_definitions() if use_tools else []
            # 离线环境或本地优先模式：剔除联网工具，只保留知识库/文件等本地工具
            if local_only or not online:
                tool_defs_raw = [d for d in _all_raw if d.get("name") not in _WEB_TOOLS]
            else:
                tool_defs_raw = _all_raw
            tool_defs = [{"type": "function", "function": d} for d in tool_defs_raw]
            confirm_names = {
                d["name"] for d in tool_defs_raw if d.get("needs_confirm")
            }
            is_cloud = (active_cfg.get("provider") or "local").lower() == "openai_compatible"

            trimmed = _trim_history_by_rounds(history_for_model, settings.get("max_rounds", 100))
            sys_prompt = settings.get("system_prompt", "") or ""
            if rag_context:
                sys_prompt = (sys_prompt + "\n\n参考资料（来自知识库，优先依据以下内容回答）：\n" + rag_context).strip()
            if memory_context:
                sys_prompt = (sys_prompt + "\n\n用户长期记忆（以下为用户此前交代过的背景、项目设定与偏好，回答时结合使用）：\n" + memory_context).strip()
            # 技能清单：只注入「名字 + 一句话描述」，正文由 load_skill 按需读；
            # 没开工具时注入也没用（模型无法加载），所以跟着 use_tools 一起走。
            _skill_index = ""
            if use_tools and (config.get("skills") or {}).get("enabled", True):
                _skill_index = skills_store.index_text(
                    int((config.get("skills") or {}).get("index_limit", 2000))
                )
                if _skill_index:
                    sys_prompt = (sys_prompt + "\n\n" + _skill_index).strip()
            if use_tools and tool_defs_raw:
                sys_prompt = (sys_prompt + "\n\n" + _TOOL_IMAGE_NOTE).strip()
            # 本地模型：把工具清单与 <tool_call> 格式写进 system，走文本兜底解析；
            # 云端模型保留原生 tools 调用，不注入这段文本引导。
            if use_tools and not is_cloud and tool_defs_raw:
                guidance = _local_tool_guidance(tool_defs_raw)
                sys_prompt = (sys_prompt + "\n\n" + guidance).strip()
            # 技能命中即预加载：小模型不会主动调 load_skill，光给清单不保险；
            # 命中就把技能正文直接拼进系统提示（没命中零开销），正文过长会截断。
            if _skill_index and use_tools and (config.get("skills") or {}).get("auto_load", True):
                _auto_skill = skills_store.auto_context(
                    message,
                    int((config.get("skills") or {}).get("auto_load_limit", 4000)),
                    int((config.get("skills") or {}).get("auto_attach_chars", 2500)),
                )
                if _auto_skill:
                    sys_prompt = (sys_prompt + "\n\n" + _auto_skill).strip()
            # 按 token 预算二次裁剪历史：避免系统提示 + 历史 + 本次输入撞 n_ctx 上限，
            # 超预算从最旧一轮剔除；预留 max_tokens 给本次回答。
            n_ctx = int(active_cfg.get("n_ctx", 8192))
            max_tokens = int(settings.get("max_tokens", 4096))
            _budget = max(256, int(n_ctx - max_tokens - int(n_ctx * 0.08)))
            # 本轮输入不参与历史裁剪，它自己撑爆预算时历史清空也救不了，只能压这份副本；
            # 界面与存档仍保存原文。
            _room = max(160, _budget
                        - engine.estimate_tokens(sys_prompt)
                        - len(images) * IMAGE_TOKEN_EST)
            message_for_model = fit_text_for_budget(message, _room, engine.estimate_tokens)
            trimmed = trim_history_to_budget(
                engine, trimmed, sys_prompt, message_for_model, max_tokens, n_ctx,
                user_images=len(images),
            )
            # 引用锚点：被回看的历史消息补回本次上下文（去重），并在系统提示标注。
            # 补回后要再收敛一次预算——引用一条万字素材，只 append 不裁剪会直接顶爆上下文。
            if isinstance(quoted, dict):
                q_role = quoted.get("role")
                q_content = (quoted.get("content") or "").strip()
                q_images = quoted.get("images") or []
                if q_role in ("user", "assistant") and q_content:
                    q_fit = fit_text_for_budget(
                        q_content, max(160, int(_budget * 0.35)), engine.estimate_tokens
                    )
                    already = any(
                        m.get("role") == q_role
                        and (m.get("content") or "").strip() == q_fit
                        for m in trimmed
                    )
                    if not already:
                        trimmed.append({"role": q_role, "content": q_fit, "images": q_images})
                        trimmed = trim_history_to_budget(
                            engine, trimmed, sys_prompt, message_for_model, max_tokens, n_ctx,
                            user_images=len(images),
                        )
                    q_label = "用户提问" if q_role == "user" else "你的回答"
                    q_head = q_fit[:160] + ("…" if len(q_fit) > 160 else "")
                    sys_prompt = (
                        sys_prompt + f"\n\n用户本轮正在回看此前一条对话（{q_label}），"
                        + "该内容已在上下文中提供：\n" + q_head + "\n请结合这条上下文回答。"
                    ).strip()
            messages = build_messages(
                sys_prompt,
                trimmed,
                message_for_model,
                images,
                max_edge,
            )
            answer = ""

            # ---- 本轮上下文占用（真实送进模型的量）----
            # 历史被 token 预算裁剪、或快要撞 n_ctx 时，用户以前完全看不见；
            # 这里在开流前先推一条 usage 事件，前端显示「已用 / 总窗口 + 裁掉多少旧消息」。
            try:
                _prompt_tok = 0
                for _m in messages:
                    _c = _m.get("content")
                    if isinstance(_c, str):
                        _prompt_tok += engine.estimate_tokens(_c)
                    elif isinstance(_c, list):
                        for _part in _c:
                            if isinstance(_part, dict) and _part.get("type") == "text":
                                _prompt_tok += engine.estimate_tokens(_part.get("text") or "")
                            elif isinstance(_part, dict):
                                _prompt_tok += IMAGE_TOKEN_EST
                    _prompt_tok += 4  # 每条消息的角色封装开销
                yield f"data: {json.dumps({'type': 'usage', 'prompt_tokens': _prompt_tok, 'n_ctx': n_ctx, 'max_tokens': max_tokens, 'dropped': max(0, len(history_for_model) - len(trimmed)), 'cloud': is_cloud}, ensure_ascii=False)}\n\n"
            except Exception:
                pass

            # ---- 流式过程中的保底落盘 ----
            # 只在生成完全结束后保存一次的话，长回答中途断网、关页面或进程被杀，
            # 这一轮问答（含用户刚提的问题）会整体丢失。这里节流写盘（≥3s 一次），
            # 写入带 partial 标记的半成品；生成结束后的正式保存会覆盖掉它。
            _partial_state = {"ts": time.time()}

            def _persist_partial(chunks) -> None:
                now_p = time.time()
                if now_p - _partial_state["ts"] < 3.0:
                    return
                part = "".join(chunks)
                # 太短的半成品没有存盘价值，等积累到一定长度再写；
                # 时间戳不推进，下一个 delta 会重新判断。
                if len(part.strip()) < 20:
                    return
                _partial_state["ts"] = now_p
                conv["messages"] = history + [
                    {"role": "user", "content": message, "images": images},
                    {"role": "assistant", "content": part, "images": list(answer_images),
                     "media": list(answer_media), "partial": True},
                ]
                conv["updated_at"] = now_p
                try:
                    save_conversation(conv)
                except Exception:
                    pass

            if tool_defs:
                # ---- Agent 工具调用编排（流式循环，最多 3 轮）----
                # 每轮都边生成边下发：带 tool_calls 的轮结束后执行工具再进下一轮，
                # 不再攒完一次性吐出，云端开工具时也能逐字看到回答。
                cur = list(messages)
                agent_ok = True
                answer_parts: list[str] = []
                tool_fallback = ""  # 工具参数里携带的可展示正文（如 write_file.content）
                _last_call_key = ""  # 上一次的工具名+参数，用于识别原地打转
                repeat_hits = 0
                try:
                    for _ in range(3):
                        # 上一轮若为重资源工具让过显存（出图前卸载了对话模型），
                        # 这里把它拉回来；没卸载过时 is_loaded() 为真，直接跳过。
                        if not is_cloud and not engine.is_loaded():
                            yield f"data: {json.dumps({'type': 'notice', 'text': '正在重新加载对话模型（上一轮为出图让出过显存）'}, ensure_ascii=False)}\n\n"
                            engine.load(_active_model_cfg())
                        round_cols: list[str] = []
                        msg: dict[str, Any] = {}
                        _df = _TextDeltaFilter()
                        if _t_gen is None:
                            _mark_gen()
                        for _kind, _payload in _with_think(engine.complete_stream(cur, settings, tool_defs)):
                            if _kind == "think":
                                think_live.append(_payload)
                                yield f"data: {json.dumps({'type': 'think', 'text': _payload}, ensure_ascii=False)}\n\n"
                            elif _kind == "delta":
                                _mark_delta()
                                round_cols.append(_payload)
                                live.append(_payload)
                                _persist_partial(round_cols)
                                _out = _df.feed(_payload)
                                if _out:
                                    yield f"data: {json.dumps({'type': 'delta', 'text': _out}, ensure_ascii=False)}\n\n"
                            else:
                                msg = _payload
                        _tail = _df.flush()
                        if _tail:
                            yield f"data: {json.dumps({'type': 'delta', 'text': _tail}, ensure_ascii=False)}\n\n"
                        tool_calls = msg.get("tool_calls") or []
                        content = msg.get("content") or "".join(round_cols)
                        if not tool_calls:
                            # 兜底：解析模型写进文本的 <tool_call> 块
                            tool_calls, content = _extract_text_tool_calls(content)
                        if not tool_calls:
                            answer = content
                            break
                        # 工具调用轮：剥离调用块后，把可见正文累积下来，避免收尾丢文本
                        _, remainder = _extract_text_tool_calls(content)
                        if remainder.strip():
                            answer_parts.append(remainder.strip())
                        # 回填本轮 assistant 消息
                        if is_cloud:
                            cur.append({
                                "role": "assistant",
                                "content": content or None,
                                "tool_calls": tool_calls,
                            })
                        else:
                            # 本地模型：模板只认 system/user/assistant，不带伪 tool_calls
                            cur.append({"role": "assistant", "content": content or ""})
                        for tc in tool_calls:
                            fn = tc.get("function") or {}
                            tname = fn.get("name", "")
                            raw_args = fn.get("arguments") or "{}"
                            _tid = tc.get("id", "")

                            def _append_obs(_text: str, _name: str = tname, _id: str = _tid) -> None:
                                """把工具观察结果回灌进对话：云端走 tool 消息，本地走 user 观察。"""
                                if is_cloud:
                                    cur.append({
                                        "role": "tool",
                                        "tool_call_id": _id,
                                        "name": _name,
                                        "content": _text,
                                    })
                                else:
                                    cur.append({
                                        "role": "user",
                                        "content": f"【工具 {_name} 返回】\n{_text}",
                                    })

                            # 模型写坏的调用块：回一条格式纠正，不执行、也不猜参数
                            if tname == _BAD_CALL:
                                _append_obs(
                                    "上一轮的调用块不是合法 JSON，已忽略。请严格按 "
                                    '<tool_call>{"name": "工具名", "arguments": {"参数": "值"}}</tool_call>'
                                    " 重新输出。"
                                )
                                continue

                            # 参数必须是合法 JSON 对象；解析失败不能按空参执行
                            args, arg_err = _parse_tool_args(raw_args)
                            if arg_err:
                                _append_obs(
                                    f"工具参数不可用（{arg_err}），本轮未执行。"
                                    "请重新输出调用，arguments 必须是单个合法 JSON 对象。"
                                )
                                continue

                            # 原地打转检测：同样的工具+参数连续第 2 次出现就不再执行
                            call_key = tname + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
                            if call_key == _last_call_key:
                                repeat_hits += 1
                            else:
                                _last_call_key = call_key
                                repeat_hits = 0
                            if repeat_hits >= 2:
                                _append_obs(
                                    "检测到重复调用：同样的工具与参数已连续执行多次，结果不会变化。"
                                    "请停止调用工具，直接依据已有结果回答用户。"
                                )
                                continue

                            # 记录工具参数里携带的正文（write_file.content / text / prompt 等），
                            # 模型常把要回答用户的内容塞进工具参数，收尾可见文本为空时据此回填。
                            for _k in ("content", "text", "prompt", "query"):
                                _v = args.get(_k)
                                if isinstance(_v, str) and _v.strip():
                                    tool_fallback = _v.strip()
                                    break

                            # 出图类工具：提示词已经写好，先让用户点比例和尺寸再执行。
                            # 这里挂起等前端回传，超时按默认尺寸继续，不打断整条回答。
                            if _tool_needs_size(tname):
                                _rid = uuid.uuid4().hex
                                _slot = _SizeWait()
                                with _SIZE_LOCK:
                                    _SIZE_WAIT[_rid] = _slot
                                _opts = _size_options()
                                _dflt = _opts.get("default") or {"width": 768, "height": 768}
                                _min = _safe_int(_opts.get("min"), 512)
                                _max = _safe_int(_opts.get("max"), 1280)
                                _step = _safe_int(_opts.get("step"), 64)
                                # 模型的建议值只作初始值，先夹进合法范围再给前端看，
                                # 免得卡片上摆着一个 Z-Image 根本接不了的尺寸
                                _w0 = _clamp_size(args.get("width"), _min, _max, _step)
                                _h0 = _clamp_size(args.get("height"), _min, _max, _step)
                                try:
                                    yield f"data: {json.dumps({'type': 'size', 'id': _rid, 'tool': tname, 'prompt': str(args.get('prompt') or '')[:400], 'width': _w0, 'height': _h0, 'ratios': _opts.get('ratios') or [], 'tiers': _opts.get('tiers') or [], 'min': _min, 'max': _max, 'step': _step, 'default': _dflt, 'exec': {'width': _w0, 'height': _h0}, 'wait': _SIZE_WAIT_TIMEOUT}, ensure_ascii=False)}\n\n"
                                    _slot.event.wait(_SIZE_WAIT_TIMEOUT)
                                finally:
                                    with _SIZE_LOCK:
                                        _SIZE_WAIT.pop(_rid, None)
                                args = dict(args)
                                if _slot.choice:
                                    args["width"] = _slot.choice["width"]
                                    args["height"] = _slot.choice["height"]
                                else:
                                    # 没选就按卡片上写的那个尺寸走，而不是模型原始值
                                    args["width"] = _w0
                                    args["height"] = _h0

                            need_confirm = tname in confirm_names
                            # 重资源工具执行前把对话模型让出显存：此刻提示词已经在
                            # arguments 里、本轮对话的活干完了，是唯一安全的卸载时机。
                            # 下一轮生成开头的 is_loaded 检查会把它拉回来。
                            _heavy = False
                            if (not need_confirm and not is_cloud
                                    and mcp_client.should_release_chat(tname)):
                                # 上锁：生成期间别的对话请求会被挡在门外，
                                # 避免两边同时吃显存直接 OOM
                                _heavy = _HEAVY_BUSY.acquire(blocking=False)
                                if _heavy and engine.is_loaded():
                                    engine.unload()
                                    # 当场告知：出图要跑几十秒，等工具返回再提示就晚了
                                    yield f"data: {json.dumps({'type': 'notice', 'text': tname + '：已释放对话模型，正在生成…'}, ensure_ascii=False)}\n\n"
                            result: dict[str, Any] = {}
                            try:
                                result = tools.execute_tool(
                                    tname, args, ws_id, confirmed=not need_confirm
                                )
                                tool_text = json.dumps(result, ensure_ascii=False)
                            except KeyError:
                                # 工具名不存在：把可用清单一并给模型，避免它反复猜名字
                                _names = "、".join(d.get("name", "") for d in tool_defs_raw[:24])
                                tool_text = (
                                    f"工具 {tname} 不存在。可用工具：{_names}。"
                                    "请从中选一个重新调用，或直接回答用户。"
                                )
                            except Exception as exc:  # noqa: BLE001
                                if tname in _WEB_TOOLS:
                                    # 联网不可用/无结果：静默回退本地资料，不把错误抛给整段编排
                                    tool_text = "联网搜索不可用或未返回结果；请依据已有知识库和本地资料回答，不要编造外部信息。"
                                else:
                                    tool_text = f"工具执行失败：{exc}"
                            finally:
                                # 无论成功、超时还是异常，都要放锁，不然对话会被永久挡住
                                if _heavy:
                                    _HEAVY_BUSY.release()

                            # 外部 MCP 工具可能返回很长正文，截断避免撑爆上下文
                            if len(tool_text) > 12000:
                                tool_text = tool_text[:12000] + "\n…（工具输出过长，已截断）"

                            _append_obs(tool_text)

                            # 事件流：工具结果单独记一条 —— Trajectory 要看到工具到底回了什么，
                            # 而不是只看到「调用过」。截断由 session_log 统一做。
                            session_log.append(conv_id_live, "tool_result", {
                                "tool": tname, "ok": bool(result), "text": tool_text,
                            })

                            # 产物图直接下发给前端渲染，不指望模型把链接转述出来
                            for _u in _extract_image_urls(result):
                                if _u not in answer_images:
                                    answer_images.append(_u)
                            if answer_images:
                                yield f"data: {json.dumps({'type': 'image', 'items': list(answer_images)}, ensure_ascii=False)}\n\n"

                            # 音视频产物同理：模型转述不了可播地址，直接下发播放器
                            _known_media = {x["url"] for x in answer_media}
                            _new_media: list[dict[str, str]] = []
                            for _kind, _finder in (("audio", _extract_audio_urls),
                                                   ("video", _extract_video_urls)):
                                for _u in _finder(result):
                                    if _u in _known_media:
                                        continue
                                    _known_media.add(_u)
                                    _item = {"kind": _kind, "url": _u}
                                    answer_media.append(_item)
                                    _new_media.append(_item)
                            if _new_media:
                                yield f"data: {json.dumps({'type': 'media', 'items': _new_media}, ensure_ascii=False)}\n\n"

                            if need_confirm:
                                yield f"data: {json.dumps({'type': 'confirm', 'tool': tname, 'arguments': args, 'path': result.get('path'), 'preview': result.get('preview'), 'exists': result.get('exists')}, ensure_ascii=False)}\n\n"
                            else:
                                yield f"data: {json.dumps({'type': 'tool', 'tool': tname, 'arguments': args}, ensure_ascii=False)}\n\n"
                    else:
                        # 轮次用尽：先明确告知，再撤掉工具强制输出正文；
                        # 否则模型可能继续发工具调用，收尾拿不到可见回答。
                        cur.append({
                            "role": "user",
                            "content": "【系统】工具调用轮次已用完，请直接基于以上信息回答用户，不要再调用工具。",
                        })
                        final_cols: list[str] = []
                        final_msg: dict[str, Any] = {}
                        _df = _TextDeltaFilter()
                        if _t_gen is None:
                            _mark_gen()
                        for _kind, _payload in _with_think(engine.complete_stream(cur, settings, [])):
                            if _kind == "think":
                                think_live.append(_payload)
                                yield f"data: {json.dumps({'type': 'think', 'text': _payload}, ensure_ascii=False)}\n\n"
                            elif _kind == "delta":
                                _mark_delta()
                                final_cols.append(_payload)
                                live.append(_payload)
                                _persist_partial(final_cols)
                                _out = _df.feed(_payload)
                                if _out:
                                    yield f"data: {json.dumps({'type': 'delta', 'text': _out}, ensure_ascii=False)}\n\n"
                            else:
                                final_msg = _payload
                        _tail = _df.flush()
                        if _tail:
                            yield f"data: {json.dumps({'type': 'delta', 'text': _tail}, ensure_ascii=False)}\n\n"
                        answer = final_msg.get("content") or "".join(final_cols)
                        # 收尾仍无可见文本时，依次回退：工具轮累积正文 → 工具参数携带正文
                        if not answer.strip():
                            if answer_parts:
                                answer = "\n".join(answer_parts)
                            elif tool_fallback:
                                answer = tool_fallback
                except _StreamCancelled:
                    # 用户点了停止：别被下面的宽 except 当成「工具不支持」再回退重跑
                    raise
                except Exception as exc:  # noqa: BLE001
                    # 工具调用不被模型支持或出错，回退普通流式对话
                    agent_ok = False
                    last_agent_error = str(exc)

                if not agent_ok:
                    collected: list[str] = []
                    _df = _TextDeltaFilter()
                    if _t_gen is None:
                        _mark_gen()
                    for _tag, delta in _with_think(engine.chat_stream(messages, settings)):
                        if _tag == "think":
                            think_live.append(delta)
                            yield f"data: {json.dumps({'type': 'think', 'text': delta}, ensure_ascii=False)}\n\n"
                            continue
                        _mark_delta()
                        collected.append(delta)
                        live.append(delta)
                        _persist_partial(collected)
                        _out = _df.feed(delta)
                        if _out:
                            yield f"data: {json.dumps({'type': 'delta', 'text': _out}, ensure_ascii=False)}\n\n"
                    _tail = _df.flush()
                    if _tail:
                        yield f"data: {json.dumps({'type': 'delta', 'text': _tail}, ensure_ascii=False)}\n\n"
                    answer = clean_think("".join(collected))
                else:
                    # 正文已在流式过程中逐块下发，这里只做清洗；
                    # 最终显示由前端收到 done 后按 answer 重绘，保证与落盘内容一致。
                    answer = clean_think(answer)
            else:
                # ---- 普通流式对话 ----
                collected: list[str] = []
                _df = _TextDeltaFilter()
                if _t_gen is None:
                    _mark_gen()
                for _tag, delta in _with_think(engine.chat_stream(messages, settings)):
                    if _tag == "think":
                        think_live.append(delta)
                        yield f"data: {json.dumps({'type': 'think', 'text': delta}, ensure_ascii=False)}\n\n"
                        continue
                    _mark_delta()
                    collected.append(delta)
                    live.append(delta)
                    _persist_partial(collected)
                    _out = _df.feed(delta)
                    if _out:
                        yield f"data: {json.dumps({'type': 'delta', 'text': _out}, ensure_ascii=False)}\n\n"
                _tail = _df.flush()
                if _tail:
                    yield f"data: {json.dumps({'type': 'delta', 'text': _tail}, ensure_ascii=False)}\n\n"
                answer = clean_think("".join(collected))

            # 偶发空生成兜底：模型首轮 EOS / 上下文错位，或弱模型把正文包进工具调用块时，
            # 重建上下文普通流式重试一次；重试内容逐条下发给前端。
            if not answer.strip():
                retry_cols: list[str] = []
                _df = _TextDeltaFilter()
                if _t_gen is None:
                    _mark_gen()
                for _tag, delta in _with_think(engine.chat_stream(messages, settings)):
                    if _tag == "think":
                        think_live.append(delta)
                        yield f"data: {json.dumps({'type': 'think', 'text': delta}, ensure_ascii=False)}\n\n"
                        continue
                    _mark_delta()
                    retry_cols.append(delta)
                    live.append(delta)
                    _persist_partial(retry_cols)
                    _out = _df.feed(delta)
                    if _out:
                        yield f"data: {json.dumps({'type': 'delta', 'text': _out}, ensure_ascii=False)}\n\n"
                _tail = _df.flush()
                if _tail:
                    yield f"data: {json.dumps({'type': 'delta', 'text': _tail}, ensure_ascii=False)}\n\n"
                retry_raw = "".join(retry_cols)
                retry_calls, retry_remainder = _extract_text_tool_calls(retry_raw)
                if retry_remainder.strip():
                    answer = clean_think(retry_remainder)
                elif retry_calls:
                    # 正文被塞进工具参数（如 write_file.content）：从可展示字段回填
                    for tc in retry_calls:
                        fn = tc.get("function") or {}
                        try:
                            retry_args = json.loads(fn.get("arguments") or "{}")
                        except Exception:
                            retry_args = {}
                        for _k in ("content", "text", "prompt", "query"):
                            _v = retry_args.get(_k)
                            if isinstance(_v, str) and _v.strip():
                                answer = _v.strip()
                                break
                        if answer:
                            break
                else:
                    answer = clean_think(retry_raw)

            # 重试后仍为空：向前端显式报错，不写入空白助手消息污染历史
            if not answer.strip():
                yield f"data: {json.dumps({'type': 'error', 'error': '模型未生成有效内容，请调整问题后重试。'}, ensure_ascii=False)}\n\n"
                return

            # ---- P3 速度指标：首字延迟（ttft）与解码速度（tok/s）----
            # 口径：ttft 从真正开始解码算到第一个字到达，不含模型加载与提示词组装；
            # tok/s 只用「首字 → 收尾」这段纯解码时间，输出 token 数走本机分词器
            # 精确计数；云端没有分词器，按字符估算并标 approx，前端显示成「≈」。
            _t_end = time.perf_counter()
            _out_tok = engine.estimate_tokens(answer)
            _decode_s = (_t_end - _t_first) if _t_first else 0.0
            metrics = {
                "ttft_ms": int(round((_t_first - _t_gen) * 1000)) if (_t_first and _t_gen) else 0,
                "total_ms": int(round((_t_end - _t0) * 1000)),
                "load_ms": int(round(_t_load * 1000)),
                "out_tokens": _out_tok,
                "tps": round(_out_tok / _decode_s, 1) if (_decode_s > 0.05 and _out_tok) else 0.0,
                "cloud": is_cloud,
                "approx": is_cloud,
                "model": active_cfg.get("name") or active_cfg.get("model") or "",
            }

            # 落盘本轮
            # 先占住「已保存」：正常答完之后客户端可能立刻断开，断连轮询不该再用
            # 半截内容把这条完整回答盖掉。
            saved_state["done"] = True
            now = time.time()
            history.append({"role": "user", "content": message, "images": images})
            _think_text = "".join(think_live).strip()
            history.append({"role": "assistant", "content": answer, "images": answer_images,
                            "media": answer_media, "metrics": metrics,
                            **({"thinking": _think_text} if _think_text else {})})
            conv["messages"] = history
            conv["updated_at"] = now
            if not conv.get("title") or conv["title"] == "新对话":
                conv["title"] = (message[:20] or "新对话")
            save_conversation(conv)

            # 推荐追问：基于本轮对话轻量生成最多 3 个简短追问；失败静默，不阻断主回答。
            followups: list[str] = []
            try:
                fu_settings = dict(settings)
                fu_settings["max_tokens"] = 64
                fu_messages = list(messages)
                # 补入本轮助手回答，模型才能基于完整对话出追问，而不是继续作答
                fu_messages.append({"role": "assistant", "content": answer})
                fu_sys = ("根据以上这段对话，替用户想 3 个可以继续追问的简短问题，"
                          "每行一个，不要编号、不要解释、不要重复原话。")
                for _m in fu_messages:
                    if _m.get("role") == "system":
                        _m["content"] = (_m.get("content") or "") + "\n\n" + fu_sys
                        break
                fu_raw = engine.chat(fu_messages, fu_settings)
                cands: list[str] = []
                for line in clean_think(fu_raw).splitlines():
                    t = line.strip().lstrip("0123456789.、-）)# ").strip()
                    if t and t not in cands:
                        cands.append(t[:40])
                questions = [c for c in cands if ("？" in c or "?" in c)]
                followups = questions[:3]
            except Exception:
                followups = []

            # 记忆候选：只在用户本轮措辞有长期化信号时才多跑一次推理；
            # 抽到先弹卡，用户点「记住」才入库（source=auto），不自动写入。
            mem_cand: Optional[dict[str, str]] = None
            try:
                if _should_extract_memory(message):
                    mem_cand = _extract_memory_candidate(message, answer, settings)
            except Exception:
                mem_cand = None

            yield f"data: {json.dumps({'type': 'speed', **metrics}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'message': {'role': 'assistant', 'content': answer}}, ensure_ascii=False)}\n\n"
            if followups:
                yield f"data: {json.dumps({'type': 'followups', 'items': followups}, ensure_ascii=False)}\n\n"
            if mem_cand:
                yield f"data: {json.dumps({'type': 'memory', 'candidate': mem_cand}, ensure_ascii=False)}\n\n"
        except _StreamCancelled:
            # 用户点了「停止」：已产出的部分按「中断」存下来，不走失败分支，
            # 也不写 partial 标记（那是给崩溃兜底用的，这里是用户主动的选择）。
            # 实际落盘逻辑与断连轮询共用 _save_interrupted（幂等）。
            _save_interrupted()
            yield f"data: {json.dumps({'type': 'cancelled', 'text': '已停止生成', 'partial': clean_think(''.join(live)).strip()}, ensure_ascii=False)}\n\n"
        except Exception as exc:  # noqa: BLE001
            # 原来只把 str(exc) 发给前端，服务端日志啥也不留；
            # 像 "cannot release un-acquired lock" 这种只有一句话的错误无法定位出处。
            traceback.print_exc()
            yield f"data: {json.dumps({'type': 'error', 'error': str(exc)}, ensure_ascii=False)}\n\n"
        finally:
            # 关掉断开轮询：正常结束、报错、被取消都一样
            finished_event.set()

    def _tap(gen):
        """把下发给前端的事件同时抄一份进事件流。

        正文 / 思考增量按 800 字或 1 秒合并成一条，避免一 token 一行把文件撑爆；
        其他事件（工具调用、注入、用量、收尾）逐条落，顺序与前端所见一致。
        这里任何异常都只影响日志，不影响已经下发的内容。
        """
        buf: dict[str, list[str]] = {"delta": [], "think": []}
        state = {"chars": 0, "flush_ts": time.time()}

        def _flush_buf() -> None:
            for kind in ("delta", "think"):
                text = "".join(buf[kind])
                if text:
                    session_log.append(conv_id_live, kind, {"text": text})
                    buf[kind].clear()
            state["flush_ts"] = time.time()

        def _handle(etype: str, payload: dict[str, Any]) -> None:
            if etype in ("delta", "think"):
                text = payload.get("text") or ""
                if not text:
                    return
                buf[etype].append(text)
                if etype == "delta":
                    state["chars"] += len(text)
                if (sum(len(x) for x in buf[etype]) >= 800
                        or (time.time() - state["flush_ts"]) >= 1.0):
                    _flush_buf()
                    runs.touch(_run_id, chars=state["chars"])
                return
            _flush_buf()
            if etype == "tool":
                session_log.append(conv_id_live, "tool_call", {
                    "tool": payload.get("tool"),
                    "arguments": payload.get("arguments"),
                    "confirm": False,
                })
            elif etype == "confirm":
                session_log.append(conv_id_live, "tool_call", {
                    "tool": payload.get("tool"),
                    "arguments": payload.get("arguments"),
                    "confirm": True,
                    "path": payload.get("path"),
                    "exists": payload.get("exists"),
                })
            elif etype == "size":
                session_log.append(conv_id_live, "tool_call", {
                    "tool": payload.get("tool"),
                    "arguments": {"prompt": payload.get("prompt"),
                                  "width": payload.get("width"),
                                  "height": payload.get("height")},
                    "confirm": "size",
                })
            elif etype == "sources":
                session_log.append(conv_id_live, "inject", {
                    "kind": "rag",
                    "query": payload.get("query"),
                    "sources": [s.get("doc_name") for s in (payload.get("sources") or [])],
                })
            elif etype == "usage":
                session_log.append(conv_id_live, "usage", {
                    k: payload.get(k) for k in
                    ("prompt_tokens", "n_ctx", "max_tokens", "dropped", "cloud")
                })
            elif etype == "speed":
                session_log.append(conv_id_live, "metrics", payload)
            elif etype in ("image", "media"):
                session_log.append(conv_id_live, "artifact", {
                    "kind": etype, "items": payload.get("items")})
            elif etype in ("notice", "warning"):
                session_log.append(conv_id_live, "notice", {
                    "kind": etype, "text": payload.get("text")})
            elif etype == "error":
                session_log.append(conv_id_live, "error", {"error": payload.get("error")})
                runs.finish(_run_id, "error", str(payload.get("error") or ""))
            elif etype == "done":
                msg = payload.get("message") or {}
                session_log.append(conv_id_live, "final", {
                    "content": msg.get("content") or "",
                    "images": list(answer_images),
                    "media": list(answer_media),
                })
                runs.finish(_run_id, "done")
            elif etype == "cancelled":
                session_log.append(conv_id_live, "cancelled", {
                    "chars": state["chars"],
                    "partial_chars": len(payload.get("partial") or ""),
                })
                runs.finish(_run_id, "cancelled")
            elif etype in ("followups", "memory"):
                session_log.append(conv_id_live, "suggestion", {
                    "kind": etype,
                    "items": payload.get("items") or payload.get("candidate"),
                })

        try:
            for chunk in gen:
                yield chunk
                try:
                    if not isinstance(chunk, str) or not chunk.startswith("data: "):
                        continue
                    payload = json.loads(chunk[6:].strip())
                    _handle(payload.get("type") or "", payload)
                except Exception:  # noqa: BLE001
                    continue
        finally:
            _flush_buf()
            # 没收到 done / error / cancelled 就到这里：连接被硬断或进程收尾
            runs.finish(_run_id, "aborted")

    return StreamingResponse(_tap(sse_gen()), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def main() -> None:
    import uvicorn
    uvicorn.run(app, host=config["host"], port=int(config["port"]), log_level="info")


if __name__ == "__main__":
    main()
