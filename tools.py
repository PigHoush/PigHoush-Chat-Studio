# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— Agent 工具注册表与执行分发。

- 内置工具：知识库检索、联网搜索、受限目录文件读写、技能加载。
- 预留 MCP 扩展点：外部 MCP server 提供的工具可经 register_mcp_tool 挂载，
  执行入口与内置工具统一走 execute_tool。
- 工具定义采用 OpenAI function calling 结构，便于后续对接支持 tools 参数的模型。

注册表分两层：
  definition —— 纯 OpenAI function schema（name/description/parameters），发给模型用；
  manifest   —— 插件式描述符（权限、分类、是否需确认、能否干跑、能否撤销、来源），
                给前端、权限门和调度层用，不混进模型提示。
执行侧统一记账（调用次数 / 失败次数 / 平均耗时 / 最近调用），Trajectory 与
工具面板都读这份账。
"""
import time
from typing import Any, Callable, Optional

import rag_store
import web_search
import file_tools
import skills_store

# name -> {"definition": dict, "manifest": dict, "handler": Callable, "stats": dict}
_REGISTRY: dict[str, dict] = {}
# MCP 外部工具预留区
_MCP_TOOLS: dict[str, dict] = {}

# 权限档：read 只读 / write 落盘 / network 出网 / exec 起子进程
PERMISSIONS = ("read", "write", "network", "exec")


def _new_stats() -> dict[str, Any]:
    return {"calls": 0, "errors": 0, "total_ms": 0.0, "last_ts": None, "last_ok": None}


def register_tool(
    name: str,
    description: str,
    parameters: dict[str, Any],
    handler: Callable[..., Any],
    needs_confirm: bool = False,
    *,
    permission: str = "read",
    category: str = "local",
    dry_run: bool = False,
    undo: bool = False,
    source: str = "builtin",
) -> None:
    """注册内置工具。definition 只放模型该看的东西，其余进 manifest。"""
    _REGISTRY[name] = {
        "definition": {
            "name": name,
            "description": description,
            "parameters": parameters,
            "needs_confirm": needs_confirm,
        },
        "manifest": {
            "name": name,
            "summary": (description or "").split("；")[0][:80],
            "permission": permission if permission in PERMISSIONS else "read",
            "category": category,
            "needs_confirm": bool(needs_confirm),
            "dry_run": bool(dry_run),
            "undo": bool(undo),
            "source": source,
            "params": sorted((parameters or {}).get("properties", {}).keys()),
        },
        "handler": handler,
        "stats": _new_stats(),
    }


def register_mcp_tool(name: str, definition: dict[str, Any], handler: Callable,
                      *, permission: str = "network", category: str = "mcp") -> None:
    """MCP 扩展点：挂载外部 MCP server 提供的工具。"""
    _MCP_TOOLS[name] = {
        "definition": definition,
        "manifest": {
            "name": name,
            "summary": ((definition or {}).get("description") or "")[:80],
            "permission": permission,
            "category": category,
            "needs_confirm": bool((definition or {}).get("needs_confirm")),
            "dry_run": False,
            "undo": False,
            "source": "mcp",
            "params": sorted(((definition or {}).get("parameters") or {})
                             .get("properties", {}).keys()),
        },
        "handler": handler,
        "stats": _new_stats(),
    }


def tool_manifest() -> list[dict[str, Any]]:
    """全量插件式描述符 + 运行账，供工具面板与 Trajectory 使用。"""
    out = []
    for name, rec in list(_REGISTRY.items()) + list(_MCP_TOOLS.items()):
        m = dict(rec.get("manifest") or {})
        st = rec.get("stats") or {}
        calls = int(st.get("calls") or 0)
        m["stats"] = {
            "calls": calls,
            "errors": int(st.get("errors") or 0),
            "avg_ms": round(float(st.get("total_ms") or 0) / calls, 1) if calls else 0.0,
            "last_ts": st.get("last_ts"),
            "last_ok": st.get("last_ok"),
        }
        out.append(m)
    out.sort(key=lambda x: (x.get("source") != "builtin", x["name"]))
    return out


def describe(name: str) -> Optional[dict[str, Any]]:
    rec = _REGISTRY.get(name) or _MCP_TOOLS.get(name)
    if not rec:
        return None
    m = dict(rec.get("manifest") or {})
    m["stats"] = rec.get("stats") or {}
    return m


def needs_confirm(name: str) -> bool:
    rec = _REGISTRY.get(name) or _MCP_TOOLS.get(name)
    return bool((rec or {}).get("manifest", {}).get("needs_confirm"))


def permission_of(name: str) -> str:
    rec = _REGISTRY.get(name) or _MCP_TOOLS.get(name)
    return ((rec or {}).get("manifest", {}) or {}).get("permission", "read")


def clear_mcp_tools() -> None:
    """清空全部外部 MCP 工具；重载 server 配置时先调用，避免旧工具残留。"""
    _MCP_TOOLS.clear()


def list_tool_definitions() -> list[dict[str, Any]]:
    return [v["definition"] for v in _REGISTRY.values()] + [
        v["definition"] for v in _MCP_TOOLS.values()
    ]


def list_openai_tools() -> list[dict[str, Any]]:
    """包装成 OpenAI / llama.cpp 通用的 tools 外层结构。"""
    return [{"type": "function", "function": d} for d in list_tool_definitions()]


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    workspace_id: Optional[str] = None,
    confirmed: bool = False,
) -> Any:
    """统一执行入口：跑 handler 并记账（次数 / 失败 / 耗时 / 最近调用）。"""
    rec = _REGISTRY.get(name) or _MCP_TOOLS.get(name)
    if rec is None:
        raise KeyError(f"未知工具: {name}")
    st = rec.setdefault("stats", _new_stats())
    t0 = time.perf_counter()
    try:
        out = rec["handler"](arguments or {}, workspace_id, confirmed)
    except Exception:
        st["calls"] += 1
        st["errors"] += 1
        st["total_ms"] = float(st.get("total_ms") or 0) + (time.perf_counter() - t0) * 1000
        st["last_ts"] = time.time()
        st["last_ok"] = False
        raise
    st["calls"] += 1
    st["total_ms"] = float(st.get("total_ms") or 0) + (time.perf_counter() - t0) * 1000
    st["last_ts"] = time.time()
    st["last_ok"] = True
    return out


# ---------- 内置工具：知识库检索 ----------
def _search_knowledge(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    query = (args.get("query") or "").strip()
    if not query or not workspace_id:
        return {"answer": "知识库中未提供检索内容。", "hits": []}
    hits = rag_store.search(workspace_id, query, top_k=5)
    if not hits:
        return {"answer": "知识库中未找到相关内容。", "hits": []}
    text = "\n".join(f"【{h['doc_name']}】{h['text']}" for h in hits)
    return {"answer": text, "hits": hits}


register_tool(
    "search_knowledge",
    "在当前工作区知识库中检索与问题相关的文档片段，用于回答需要查阅资料的问题。",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索关键词或问题"}
        },
        "required": ["query"],
    },
    _search_knowledge,
    permission="read", category="knowledge",
)


# ---------- 内置工具：联网搜索 ----------
def _web_search(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    query = (args.get("query") or "").strip()
    if not query:
        return {"answer": "未提供搜索关键词。", "hits": []}
    hits = web_search.search(query, top_k=5)
    return {"answer": web_search.format_hits(hits), "hits": hits}


register_tool(
    "web_search",
    "联网搜索公开网页资料，用于查询时效性强、本地知识库没有的信息，如新闻、天气、价格、政策、最新动态等；可返回命中网页的正文摘录。",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词或问题"}
        },
        "required": ["query"],
    },
    _web_search,
    permission="network", category="web",
)


# ---------- 内置工具：受限目录文件读写 ----------
def _list_files(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    return file_tools.list_dir(args.get("path") or "")


def _read_file(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    return file_tools.read_file(args.get("path") or "")


def _write_file(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    return file_tools.write_file(args.get("path") or "", args.get("content") or "", confirmed)


register_tool(
    "list_files",
    "列出受限目录下的文件与子目录；可传相对路径查看子目录。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对目录路径，留空为根目录"}
        },
    },
    _list_files,
    False,
    permission="read", category="files",
)

register_tool(
    "read_file",
    "读取受限目录内的文本文件内容（txt / md / json / csv / py / log 等）。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件相对路径"}
        },
        "required": ["path"],
    },
    _read_file,
    False,
    permission="read", category="files",
)

register_tool(
    "write_file",
    "把文本内容写入受限目录内的文件；覆盖已有文件前需要用户二次确认。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件相对路径"},
            "content": {"type": "string", "description": "要写入的文本内容"},
        },
        "required": ["path", "content"],
    },
    _write_file,
    True,
    permission="write", category="files", dry_run=True,
)


# ---------- 内置工具：技能（Skills） ----------
def _list_skills(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    items = skills_store.scan()
    if not items:
        return {"answer": "skills/ 目录下没有可用技能。", "items": []}
    lines = [f"- {it['name']}：{' '.join((it['description'] or '').split())[:200]}" for it in items]
    return {"answer": "可用技能：\n" + "\n".join(lines), "items": [
        {"name": it["name"], "description": it["description"], "rel": it["rel"]} for it in items
    ]}


def _load_skill(args: dict[str, Any], workspace_id: Optional[str], confirmed: bool = False) -> dict[str, Any]:
    return skills_store.load(args.get("name") or "", args.get("file") or "")


register_tool(
    "list_skills",
    "列出 skills/ 目录下的全部技能（名字 + 一句话描述）。不确定有哪些技能可用时先调用它。",
    {"type": "object", "properties": {}},
    _list_skills,
    False,
    permission="read", category="skills",
)

register_tool(
    "load_skill",
    "按名字加载某个技能的完整说明（SKILL.md 正文）；技能里提到的附件用 file 参数读取，例如 file=\"references/xxx.md\"。",
    {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "技能名，如 markdown-to-ppt"},
            "file": {"type": "string", "description": "技能目录内的附件相对路径，留空则读 SKILL.md 正文"},
        },
        "required": ["name"],
    },
    _load_skill,
    False,
    permission="read", category="skills",
)
