# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 运行登记与取消（run registry）。

把「一次对话生成」当成一条有身份的运行记录管起来，和具体的生成循环解耦：
app.py 的 chat_stream 只负责在开跑时登记、在收尾时销账，取消、查询、并发
观察都走这一层。这样以后把循环搬进独立进程/线程池时，这层不用动。

  登记：run_id = 短的 uuid，记会话、模型、是否带工具、开跑时间
  观察：/api/agent/runs 看当前在跑什么、跑了多久、吐了多少字
  取消：按 run_id 置位它自己的 cancel_event，并回调停上游（引擎 / httpx）
  销账：done / cancelled / error，保留一小时供前端回看

纯内存，进程重启即清空 —— 运行是瞬态状态，不该落盘。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Optional

_LOCK = threading.Lock()
_RUNS: dict[str, dict[str, Any]] = {}
_KEEP_SECONDS = 3600  # 结束后的运行记录保留时长


def _gc_locked(now: float) -> None:
    for rid in list(_RUNS):
        rec = _RUNS[rid]
        if rec.get("status") in ("done", "cancelled", "error"):
            if now - float(rec.get("ended_at") or 0) > _KEEP_SECONDS:
                _RUNS.pop(rid, None)


def start(conv_id: str, *, model: str = "", kind: str = "chat",
          tools: bool = True, workspace_id: Optional[str] = None) -> dict[str, Any]:
    """登记一条运行，返回可交给前端的运行记录（含 run_id）。"""
    now = time.time()
    rec = {
        "run_id": uuid.uuid4().hex[:10],
        "conv_id": conv_id,
        "kind": kind,
        "model": model,
        "tools": bool(tools),
        "workspace_id": workspace_id,
        "status": "running",
        "started_at": now,
        "ended_at": None,
        "chars": 0,
        "rounds": 0,
        "error": "",
    }
    with _LOCK:
        _gc_locked(now)
        _RUNS[rec["run_id"]] = rec
    return dict(rec)


def attach(run_id: str, cancel_event: Optional[threading.Event] = None,
           stop: Optional[Callable[[], Any]] = None) -> None:
    """把取消开关和停上游的钩子挂到运行上。"""
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is None:
            return
        if cancel_event is not None:
            rec["_cancel"] = cancel_event
        if stop is not None:
            rec["_stop"] = stop


def touch(run_id: str, *, chars: Optional[int] = None,
          rounds: Optional[int] = None) -> None:
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is None:
            return
        if chars is not None:
            rec["chars"] = chars
        if rounds is not None:
            rec["rounds"] = rounds


def finish(run_id: str, status: str = "done", error: str = "") -> None:
    """销账。cancelling 是「取消已下发、等生成器退出」的中间态，也要能收尾。"""
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is None:
            return
        if rec.get("status") not in ("running", "cancelling"):
            return
        rec["status"] = status
        rec["ended_at"] = time.time()
        if error:
            rec["error"] = error
        rec.pop("_cancel", None)
        rec.pop("_stop", None)


def cancel(run_id: str) -> bool:
    """置位取消开关并调用停上游钩子；返回是否确实找到了在跑的运行。"""
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is None or rec.get("status") != "running":
            return False
        ev = rec.get("_cancel")
        stop = rec.get("_stop")
    if ev is not None:
        try:
            ev.set()
        except Exception:  # noqa: BLE001
            pass
    if stop is not None:
        try:
            stop()
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is not None and rec.get("status") == "running":
            rec["status"] = "cancelling"
    return True


def snapshot(run_id: str) -> Optional[dict[str, Any]]:
    with _LOCK:
        rec = _RUNS.get(run_id)
        return _public(rec) if rec else None


def _public(rec: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in rec.items() if not k.startswith("_")}
    now = time.time()
    started = float(out.get("started_at") or now)
    out["elapsed_s"] = round((float(out.get("ended_at") or now)) - started, 1)
    return out


def list_runs(active_only: bool = False) -> list[dict[str, Any]]:
    with _LOCK:
        _gc_locked(time.time())
        items = [_public(r) for r in _RUNS.values()]
    if active_only:
        items = [r for r in items if r.get("status") in ("running", "cancelling")]
    items.sort(key=lambda r: float(r.get("started_at") or 0), reverse=True)
    return items


def cancel_all() -> int:
    """停机时兜底：把所有在跑的运行都停掉。"""
    n = 0
    for r in list_runs(active_only=True):
        if cancel(r["run_id"]):
            n += 1
    return n
