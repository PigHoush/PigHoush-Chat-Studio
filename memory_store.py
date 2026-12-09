# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 本地长期记忆库。

- 跨会话记住用户事实、项目设定、角色口径与写作偏好，不依赖网络。
- 记忆条目由内置嵌入模型（bge-m3）向量化，对话时按当前输入召回相关记忆，注入系统提示词。
- 存储于程序目录 `memory/memories.json`，随工作区打包迁移一同带走。
"""
import json
import time
import uuid
from pathlib import Path
from typing import Optional

import numpy as np

from embedder import embedder

BASE_DIR = Path(__file__).resolve().parent
MEM_DIR = BASE_DIR / "memory"
MEM_FILE = "memories.json"

CATEGORIES = ("project", "character", "preference", "fact")
DEFAULT_TOP_K = 5


def _mem_path() -> Path:
    MEM_DIR.mkdir(parents=True, exist_ok=True)
    return MEM_DIR / MEM_FILE


def _load() -> list[dict]:
    p = _mem_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def _save(mems: list[dict]) -> None:
    _mem_path().write_text(
        json.dumps(mems, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _public(m: dict) -> dict:
    return {k: m.get(k) for k in (
        "mem_id", "content", "category", "source", "created_at", "updated_at"
    )}


def list_memories() -> list[dict]:
    return [_public(m) for m in _load()]


def add_memory(content: str, category: str = "fact", source: str = "manual") -> dict:
    content = (content or "").strip()
    if not content:
        raise ValueError("记忆内容为空")
    if category not in CATEGORIES:
        category = "fact"

    vec = embedder.embed_one(content)
    now = time.time()
    mem = {
        "mem_id": uuid.uuid4().hex[:12],
        "content": content,
        "category": category,
        "source": source,
        "created_at": now,
        "updated_at": now,
        "vector": vec,
    }
    mems = _load()
    mems.append(mem)
    _save(mems)
    return _public(mem)


def delete_memory(mem_id: str) -> bool:
    mems = _load()
    before = len(mems)
    mems = [m for m in mems if m.get("mem_id") != mem_id]
    _save(mems)
    return len(mems) < before


def search(query: str, top_k: int = DEFAULT_TOP_K) -> list[dict]:
    mems = _load()
    if not mems or not query.strip():
        return []
    q = np.asarray(embedder.embed_one(query), dtype="float32")
    matrix = np.asarray([m["vector"] for m in mems], dtype="float32")
    scores = matrix @ q  # 向量已归一，点积即余弦
    order = np.argsort(-scores)[:top_k]
    results: list[dict] = []
    for i in order:
        m = mems[int(i)]
        results.append({
            "mem_id": m["mem_id"],
            "content": m["content"],
            "category": m.get("category"),
            "score": round(float(scores[int(i)]), 4),
        })
    return results


def has_memory() -> bool:
    return bool(_load())
