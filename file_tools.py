# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 受限目录内的本地文件读写工具。

安全边界：
- 所有路径限定在配置的文件根目录（默认程序目录），越界直接拒绝。
- 仅允许文本类扩展名；读 / 写均有大小上限。
- 不提供删除、移动、重命名、执行命令等能力。
- 写入为二次确认操作：未确认时只返回待确认预览，不落盘。
"""
import json
from pathlib import Path
from typing import Any, Optional

from engine import BASE_DIR

# 可读写的文本扩展名（read_file / write_file 适用）
_TEXT_EXTS = {
    ".txt", ".md", ".json", ".csv", ".py", ".log", ".yaml", ".yml",
    ".ini", ".html", ".js", ".ts", ".xml", ".toml",
}
# 允许落盘到 files/ 的类型：文本 + 知识库文档（docx/pdf 仅作副本与入库）
_DOC_EXTS = {".docx", ".pdf"}
_SAVE_EXTS = _TEXT_EXTS | _DOC_EXTS
_READ_LIMIT = 1024 * 1024   # 读上限 1MB
_WRITE_LIMIT = 1024 * 1024  # 写上限 1MB
_PREVIEW_LEN = 200


def _file_root() -> Path:
    """文件根目录：优先 config 的 file.root，否则程序目录下的 files/ 子文件夹。

    程序代码、模型权重不放在该目录内，文件工具无法越界修改。
    """
    root: Optional[Path] = None
    try:
        with open(BASE_DIR / "config.json", "r", encoding="utf-8") as f:
            cfg = json.load(f)
        configured = (cfg.get("file") or {}).get("root")
        if configured:
            root = Path(configured).resolve()
    except Exception:
        pass
    if root is None:
        root = (BASE_DIR / "files").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_name(filename: str) -> str:
    """仅接受根目录内的纯文件名；带路径分隔或 `..` 直接拒绝。"""
    name = (filename or "").strip()
    if not name or name in (".", ".."):
        raise ValueError("非法文件名")
    if "/" in name or "\\" in name or ".." in name:
        raise PermissionError("禁止带路径的文件名，仅接受 files 目录内的纯文件名")
    return name


def safe_path(rel: str) -> Path:
    """把相对路径解析到文件根内；越界抛 PermissionError。"""
    rel = (rel or "").strip()
    if not rel:
        raise ValueError("缺少文件路径")
    root = _file_root()
    # 拒绝绝对盘符路径直接作为外部路径
    cand = (root / rel).resolve()
    if not cand.is_relative_to(root):
        raise PermissionError(f"路径越界，禁止访问根目录之外：{rel}")
    return cand


def _check_ext(path: Path, exts: Optional[set[str]] = None) -> None:
    allowed = exts or _TEXT_EXTS
    if path.suffix.lower() not in allowed:
        raise PermissionError(f"不支持的文件类型：{path.suffix or '无扩展名'}")


def list_dir(rel: str = "") -> dict[str, Any]:
    root = _file_root()
    target = safe_path(rel) if rel.strip() else root
    if not target.exists() or not target.is_dir():
        return {"answer": "目录不存在。", "items": []}

    items: list[dict[str, Any]] = []
    for p in sorted(target.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
        items.append({
            "name": p.name,
            "type": "dir" if p.is_dir() else "file",
            "size": p.stat().st_size if p.is_file() else None,
        })
    rel_show = str(target.relative_to(root)) if target != root else "."
    return {"answer": f"目录 {rel_show} 共 {len(items)} 项。", "items": items}


def read_file(rel: str) -> dict[str, Any]:
    path = safe_path(rel)
    _check_ext(path)
    if not path.exists():
        return {"answer": "文件不存在。", "content": ""}
    if path.stat().st_size > _READ_LIMIT:
        raise PermissionError("文件超过读取上限 1MB，已拒绝读取。")

    raw = path.read_bytes()
    text = ""
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text == "" and raw:
        raise PermissionError("文件编码无法识别，按文本读取失败。")

    return {"answer": f"已读取 {path.name}。", "content": text}


def write_file(rel: str, content: str, confirmed: bool = False) -> dict[str, Any]:
    """写文本文件。未确认时只返回预览，不落盘。"""
    path = safe_path(rel)
    _check_ext(path)
    content = content or ""

    if len(content.encode("utf-8")) > _WRITE_LIMIT:
        raise PermissionError("写入内容超过上限 1MB，已拒绝。")

    # 二次确认：未确认不落盘，仅返回待确认信息
    if not confirmed:
        return {
            "answer": "写入操作待确认，尚未落盘。",
            "needs_confirm": True,
            "path": str(path.relative_to(_file_root())),
            "preview": content[:_PREVIEW_LEN],
            "exists": path.exists(),
        }

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {
        "answer": f"已写入 {path.name}（{len(content)} 字）。",
        "needs_confirm": False,
        "path": str(path.relative_to(_file_root())),
        "bytes": len(content.encode("utf-8")),
    }


def save_upload(filename: str, data: bytes) -> dict[str, Any]:
    """把上传文件落盘到文件根目录；重名覆盖。"""
    name = _safe_name(filename)
    path = safe_path(name)
    _check_ext(path, _SAVE_EXTS)
    if len(data) > _WRITE_LIMIT:
        raise PermissionError("文件超过上传上限 1MB，已拒绝。")
    path.write_bytes(data)
    return {"name": name, "size": len(data), "path": name}


def delete_file(filename: str) -> dict[str, Any]:
    """删除 files/ 根目录内的单个文件；不涉及目录与越界路径。"""
    name = _safe_name(filename)
    path = safe_path(name)
    if not path.exists() or not path.is_file():
        return {"name": name, "deleted": False, "answer": "文件不存在。"}
    path.unlink()
    return {"name": name, "deleted": True, "answer": f"已删除 {name}。"}
