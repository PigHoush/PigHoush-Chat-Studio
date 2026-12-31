# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 会话事件流（append-only session log）。

每轮对话发生的事按顺序追加到 conversations/_events/<conv_id>.jsonl 一行一条：
用户输入、上下文注入、思考、正文增量、工具调用与结果、用量、指标、中断、
错误、收尾。用途有三：

  1. 重放（replay / resume）：不看 conversations/<id>.json 的快照，直接按事件重建。
  2. 派生（fork）：从任意一条事件的 seq 切一刀，派生出一个新会话。
  3. 观测（Trajectory）：前端按来源分栏看这一轮到底发生了什么。

设计约束：
  - 只追加，不改旧行。历史被截断（重新生成 / 编辑重发）不回头改文件，
    只在流里插一条 type=rewind 的标记，重放时按它截断。
  - 事件流是旁路：任何写入异常都不能影响对话本身，全部内部吞掉并打印告警。
  - 单进程多线程（uvicorn + 生成线程）写入，用模块级锁串行化。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent
EVENTS_DIR = BASE_DIR / "conversations" / "_events"

_LOCK = threading.Lock()
# 每行上限：工具输出、长正文都截断，避免单行几十 MB 拖垮读取
_MAX_FIELD = 20000

# 属于「消息」的事件类型：重放时据此重建 messages
_MESSAGE_TYPES = ("user", "final")


def _warn(msg: str) -> None:
    print(f"[session_log] {msg}", file=sys.stderr)


def _path(conv_id: str) -> Path:
    safe = "".join(c for c in str(conv_id) if c.isalnum() or c in "-_")
    return EVENTS_DIR / f"{safe}.jsonl"


def _clip(text: Any, limit: int = _MAX_FIELD) -> Any:
    if isinstance(text, str) and len(text) > limit:
        return text[:limit] + f"…（已截断，原 {len(text)} 字）"
    return text


def _last_record(path: Path) -> Optional[dict[str, Any]]:
    """稳健地取最后一条完整事件。

    只读尾部 8KB 是不够的：单条事件被截到 20000 字，中文一行就能到 60KB，
    从中间切会解析失败。所以从尾部开始，窗口不够就翻倍往前扩，直到
    能解析出最后一行，或者整份文件都读进来（那样最后一行必然完整）。
    """
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        if size == 0:
            return None
        back = 8192
        while True:
            back = min(back, size)
            f.seek(size - back)
            chunk = f.read(back).decode("utf-8", "ignore")
            # 从尾往前找「能完整解析」的一行：第一条能解析且不是半行的记录
            lines = chunk.splitlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                return rec
            if back >= size:
                return None
            back = min(back * 4, size)


def _next_seq(path: Path) -> int:
    """取最后一条的 seq + 1；空文件或读不到从 1 开始。"""
    try:
        rec = _last_record(path)
        if not rec:
            return 1
        return int(rec.get("seq") or 0) + 1
    except Exception:  # noqa: BLE001
        return 1


def append(conv_id: str, etype: str, data: Optional[dict[str, Any]] = None) -> Optional[int]:
    """追加一条事件，返回 seq；失败返回 None（绝不抛给调用方）。"""
    if not conv_id:
        return None
    try:
        EVENTS_DIR.mkdir(parents=True, exist_ok=True)
        path = _path(conv_id)
        with _LOCK:
            seq = _next_seq(path)
            rec = {"seq": seq, "ts": round(time.time(), 3), "type": etype,
                   "data": _clip_fields(data or {})}
            line = json.dumps(rec, ensure_ascii=False) + "\n"
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
        return seq
    except Exception as exc:  # noqa: BLE001
        _warn(f"append 失败 conv={conv_id} type={etype}: {type(exc).__name__}: {exc}")
        return None


def _clip_fields(data: dict[str, Any]) -> dict[str, Any]:
    """只截断长字符串字段，结构原样保留。"""
    out: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, str):
            out[k] = _clip(v)
        elif isinstance(v, list):
            out[k] = [_clip(x) if isinstance(x, str) else x for x in v]
        else:
            out[k] = v
    return out


def append_many(conv_id: str, items: list[tuple[str, dict[str, Any]]]) -> int:
    """批量追加（同一把锁内连续写），返回写入条数。"""
    if not conv_id or not items:
        return 0
    try:
        EVENTS_DIR.mkdir(parents=True, exist_ok=True)
        path = _path(conv_id)
        with _LOCK:
            seq = _next_seq(path)
            lines = []
            for etype, data in items:
                rec = {"seq": seq, "ts": round(time.time(), 3), "type": etype,
                       "data": _clip_fields(data or {})}
                lines.append(json.dumps(rec, ensure_ascii=False))
                seq += 1
            with path.open("a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        return len(items)
    except Exception as exc:  # noqa: BLE001
        _warn(f"append_many 失败 conv={conv_id}: {type(exc).__name__}: {exc}")
        return 0


def read(conv_id: str, after_seq: int = 0, limit: int = 0) -> list[dict[str, Any]]:
    """读事件；after_seq 之后，limit=0 表示不限。坏行跳过。"""
    path = _path(conv_id)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if int(rec.get("seq") or 0) <= after_seq:
                    continue
                out.append(rec)
                if limit and len(out) >= limit:
                    break
    except Exception as exc:  # noqa: BLE001
        _warn(f"read 失败 conv={conv_id}: {exc}")
    return out


def derive_messages(conv_id: str, upto_seq: int = 0) -> list[dict[str, Any]]:
    """按事件重建消息列表；遇到 rewind 就截断到 keep 条。

    upto_seq>0 时只看该 seq 及之前的事件（fork 用）。
    """
    msgs: list[dict[str, Any]] = []
    for ev in read(conv_id):
        seq = int(ev.get("seq") or 0)
        if upto_seq and seq > upto_seq:
            break
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype in _MESSAGE_TYPES:
            msg = {"role": "user" if etype == "user" else "assistant",
                   "content": data.get("content") or ""}
            for key in ("images", "media", "metrics", "thinking", "interrupted"):
                if data.get(key):
                    msg[key] = data[key]
            msgs.append(msg)
        elif etype == "rewind":
            try:
                keep = int(data.get("keep") or 0)
            except Exception:  # noqa: BLE001
                keep = 0
            msgs = msgs[:max(0, keep)]
    return msgs


def stats(conv_id: str) -> dict[str, Any]:
    """Trajectory 概览：事件数、类型计数、工具调用次数、耗时区间。"""
    events = read(conv_id)
    counts: dict[str, int] = {}
    tools: list[str] = []
    first_ts = last_ts = None
    for ev in events:
        etype = ev.get("type") or "?"
        counts[etype] = counts.get(etype, 0) + 1
        ts = ev.get("ts")
        if isinstance(ts, (int, float)):
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
        if etype == "tool_call":
            name = (ev.get("data") or {}).get("tool")
            if name:
                tools.append(name)
    return {
        "event_count": len(events),
        "counts": counts,
        "tools": tools,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "has_log": bool(events),
    }


def fork_messages(conv_id: str, seq: int) -> list[dict[str, Any]]:
    """派生前校验：返回从开头到 seq 的消息列表。

    seq 落在消息事件上就取含它；落在中间（delta/工具）就取它之前已完成的轮次。
    """
    return derive_messages(conv_id, upto_seq=seq)


def list_logged() -> list[dict[str, Any]]:
    """已产生事件流的会话清单（按最近写入排序）。"""
    if not EVENTS_DIR.exists():
        return []
    items = []
    for p in EVENTS_DIR.glob("*.jsonl"):
        try:
            items.append({"conv_id": p.stem, "size": p.stat().st_size,
                          "mtime": p.stat().st_mtime})
        except Exception:  # noqa: BLE001
            continue
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def delete(conv_id: str) -> None:
    """会话被删除时一并清掉事件流。"""
    try:
        p = _path(conv_id)
        if p.exists():
            p.unlink()
    except Exception as exc:  # noqa: BLE001
        _warn(f"delete 失败 conv={conv_id}: {exc}")
