# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— RAG 知识库存储与检索。

- 按工作区隔离：rag/<workspace_id>/ 下存 docs.json（文档元信息）与 chunks.json（切片+向量）。
- 支持 TXT、DOCX、PDF、MD、CSV、HTML、XLSX、PPTX。
- 向量由 embedder 归一化后存入，检索用点积（等价余弦相似度）。
"""
import csv
import io
import json
import re
import time
import uuid
import zipfile
from pathlib import Path
from typing import Optional

import numpy as np
from bs4 import BeautifulSoup

from embedder import embedder

BASE_DIR = Path(__file__).resolve().parent
RAG_DIR = BASE_DIR / "rag"

CHUNK_SIZE = 480      # 每片最大字符数
CHUNK_OVERLAP = 64    # 相邻片重叠字符数
SUPPORTED_EXT = {".txt", ".docx", ".pdf", ".md", ".markdown", ".csv", ".html", ".htm", ".xlsx", ".pptx"}

# 资料包（zip）解压兜底上限，防压缩包炸弹 / 越界路径
MAX_PACKAGE_ENTRIES = 500
MAX_PACKAGE_FILE_BYTES = 20 * 1024 * 1024


# ---------- 文档解析 ----------
def _read_txt(data: bytes) -> str:
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def _read_docx(data: bytes) -> str:
    import io
    from docx import Document

    doc = Document(io.BytesIO(data))
    paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    return "\n".join(paras)


def _read_pdf(data: bytes) -> str:
    import io
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    parts: list[str] = []
    for page in reader.pages:
        text = (page.extract_text() or "").strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


def _read_md(data: bytes) -> str:
    """Markdown 去标记符号，保留正文。"""
    text = _read_txt(data)
    lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^[-*+]\s+", "", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        lines.append(s)
    return "\n".join(lines)


def _read_csv(data: bytes) -> str:
    text = _read_txt(data)
    rows = list(csv.reader(io.StringIO(text)))
    lines: list[str] = []
    for row in rows:
        cells = [c.strip() for c in row if c.strip()]
        if cells:
            lines.append("，".join(cells))
    return "\n".join(lines)


def _read_html(data: bytes) -> str:
    html = _read_txt(data)
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines)


def _read_xlsx(data: bytes) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts: list[str] = []
    for ws in wb.worksheets:
        rows: list[str] = []
        for row in ws.iter_rows(values_only=True):
            cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
            if cells:
                rows.append("，".join(cells))
        if rows:
            parts.append(f"【{ws.title}】\n" + "\n".join(rows))
    return "\n\n".join(parts)


def _read_pptx(data: bytes) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    parts: list[str] = []
    for si, slide in enumerate(prs.slides, start=1):
        texts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = (para.text or "").strip()
                    if t:
                        texts.append(t)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [(c.text or "").strip() for c in row.cells]
                    cells = [c for c in cells if c]
                    if cells:
                        texts.append("，".join(cells))
        if texts:
            parts.append(f"【幻灯片 {si}】\n" + "\n".join(texts))
    return "\n\n".join(parts)


def parse_document(filename: str, data: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".txt":
        return _read_txt(data)
    if ext == ".docx":
        return _read_docx(data)
    if ext == ".pdf":
        return _read_pdf(data)
    if ext in (".md", ".markdown"):
        return _read_md(data)
    if ext == ".csv":
        return _read_csv(data)
    if ext in (".html", ".htm"):
        return _read_html(data)
    if ext == ".xlsx":
        return _read_xlsx(data)
    if ext == ".pptx":
        return _read_pptx(data)
    raise ValueError(f"暂不支持的文件类型：{ext}（支持 TXT、DOCX、PDF、MD、CSV、HTML、XLSX、PPTX）")


# ---------- 切片 ----------
def _chunk_cfg() -> tuple[int, int]:
    """切片长度与重叠字符，可在 config.json 的 rag 段覆盖。"""
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        rag = cfg.get("rag") or {}
        size = int(rag.get("chunk_size", CHUNK_SIZE))
        overlap = int(rag.get("chunk_overlap", CHUNK_OVERLAP))
        size = min(4096, max(64, size))
        overlap = max(0, min(overlap, size - 1))
        return size, overlap
    except Exception:
        return CHUNK_SIZE, CHUNK_OVERLAP


def _split_text(text: str) -> list[str]:
    chunk_size, overlap = _chunk_cfg()
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        if len(buf) + len(para) <= chunk_size:
            buf = f"{buf}\n{para}".strip() if buf else para
        else:
            if buf:
                chunks.append(buf)
            # 单段超长再按窗口硬切
            if len(para) <= chunk_size:
                buf = para
            else:
                start = 0
                while start < len(para):
                    chunks.append(para[start:start + chunk_size])
                    start += chunk_size - overlap
                buf = ""
    if buf:
        chunks.append(buf)
    return chunks


# ---------- 路径与读写 ----------
def _ws_dir(workspace_id: str) -> Path:
    safe = "".join(c for c in workspace_id if c.isalnum() or c in "-_")
    d = RAG_DIR / safe
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def _save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def list_documents(workspace_id: str) -> list[dict]:
    docs = _load_json(_ws_dir(workspace_id) / "docs.json", [])
    return docs


def add_document(workspace_id: str, filename: str, data: bytes, tags: Optional[list[str]] = None) -> dict:
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXT:
        raise ValueError(f"暂不支持的文件类型：{ext}（支持 TXT、DOCX、PDF、MD、CSV、HTML、XLSX、PPTX）")

    text = parse_document(filename, data)
    chunks_text = _split_text(text)
    if not chunks_text:
        raise ValueError("文档内容为空，无法入库")

    vectors = embedder.embed(chunks_text)

    ws = _ws_dir(workspace_id)
    docs = _load_json(ws / "docs.json", [])
    chunks = _load_json(ws / "chunks.json", [])

    # 同名文档覆盖更新：先移除旧文档及其切片，避免重复累积
    docs = [d for d in docs if d.get("name") != filename]
    chunks = [c for c in chunks if c.get("doc_name") != filename]

    doc_id = uuid.uuid4().hex[:12]
    now = time.time()
    new_chunks = []
    for idx, (ct, vec) in enumerate(zip(chunks_text, vectors)):
        new_chunks.append({
            "chunk_id": uuid.uuid4().hex[:12],
            "doc_id": doc_id,
            "doc_name": filename,
            "chunk_index": idx,
            "text": ct,
            "vector": vec,
        })
    chunks.extend(new_chunks)

    docs.append({
        "doc_id": doc_id,
        "name": filename,
        "ext": ext,
        "uploaded_at": now,
        "chunk_count": len(new_chunks),
        "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
    })

    _save_json(ws / "docs.json", docs)
    _save_json(ws / "chunks.json", chunks)

    return {"doc_id": doc_id, "name": filename, "chunk_count": len(new_chunks)}


def _safe_member_path(name: str) -> Optional[str]:
    """规范化 zip 成员相对路径，拒绝绝对路径与 `..` 越界。"""
    p = (name or "").replace("\\", "/")
    if not p or p.startswith("/"):
        return None
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in parts):
        return None
    return "/".join(parts)


def import_package(
    workspace_id: str,
    data: bytes,
    tags: Optional[list[str]] = None,
) -> dict:
    """解压 zip 资料包，逐条把受支持文档入库；保留包内相对路径作为文件名。"""
    results: list[dict] = []
    ok_count = 0

    zf = zipfile.ZipFile(io.BytesIO(data))
    members = [m for m in zf.infolist() if not m.is_dir()]
    if len(members) > MAX_PACKAGE_ENTRIES:
        raise ValueError(
            f"资料包条目过多（{len(members)}，上限 {MAX_PACKAGE_ENTRIES}）"
        )

    for m in members:
        rel = _safe_member_path(m.filename)
        if not rel:
            continue
        ext = Path(rel).suffix.lower()
        if ext not in SUPPORTED_EXT:
            continue
        if m.file_size > MAX_PACKAGE_FILE_BYTES:
            results.append({"filename": rel, "ok": False, "error": "单文件超出大小上限"})
            continue
        try:
            raw = zf.read(m)
            if len(raw) > MAX_PACKAGE_FILE_BYTES:
                results.append({"filename": rel, "ok": False, "error": "文件超出大小上限"})
                continue
            info = add_document(workspace_id, rel, raw, tags=tags)
            ok_count += 1
            results.append({"filename": rel, "ok": True, "chunk_count": info.get("chunk_count")})
        except Exception as exc:
            results.append({"filename": rel, "ok": False, "error": str(exc)})

    return {"ok_count": ok_count, "fail_count": len(results) - ok_count, "results": results}


def delete_document(workspace_id: str, doc_id: str) -> bool:
    ws = _ws_dir(workspace_id)
    docs = _load_json(ws / "docs.json", [])
    chunks = _load_json(ws / "chunks.json", [])
    before = len(docs)
    docs = [d for d in docs if d.get("doc_id") != doc_id]
    chunks = [c for c in chunks if c.get("doc_id") != doc_id]
    _save_json(ws / "docs.json", docs)
    _save_json(ws / "chunks.json", chunks)
    return len(docs) < before


def update_tags(workspace_id: str, doc_id: str, tags: list[str]) -> bool:
    ws = _ws_dir(workspace_id)
    docs = _load_json(ws / "docs.json", [])
    clean: list[str] = []
    for t in (tags or []):
        s = str(t).strip()
        if s and s not in clean:
            clean.append(s)
    for d in docs:
        if d.get("doc_id") == doc_id:
            d["tags"] = clean
            _save_json(ws / "docs.json", docs)
            return True
    return False


def reindex_document(workspace_id: str, doc_id: str, data: bytes,
                     filename: Optional[str] = None, tags: Optional[list[str]] = None) -> dict:
    """单篇原地重新解析切片：清掉旧切片，按当前切片参数重建，保留原标签（可覆盖）。"""
    ws = _ws_dir(workspace_id)
    docs = _load_json(ws / "docs.json", [])
    chunks = _load_json(ws / "chunks.json", [])
    target = next((d for d in docs if d.get("doc_id") == doc_id), None)
    if not target:
        raise ValueError("文档不存在")

    name = (filename or target.get("name") or "").strip()
    ext = Path(name).suffix.lower()
    if ext not in SUPPORTED_EXT:
        raise ValueError(f"暂不支持的文件类型：{ext}（支持 TXT、DOCX、PDF、MD、CSV、HTML、XLSX、PPTX）")

    text = parse_document(name, data)
    chunks_text = _split_text(text)
    if not chunks_text:
        raise ValueError("文档内容为空，无法重新入库")
    vectors = embedder.embed(chunks_text)

    # 移除该文档旧切片
    chunks = [c for c in chunks if c.get("doc_id") != doc_id]
    new_chunks = []
    for idx, (ct, vec) in enumerate(zip(chunks_text, vectors)):
        new_chunks.append({
            "chunk_id": uuid.uuid4().hex[:12],
            "doc_id": doc_id,
            "doc_name": name,
            "chunk_index": idx,
            "text": ct,
            "vector": vec,
        })
    chunks.extend(new_chunks)

    if tags is None:
        clean_tags = target.get("tags") or []
    else:
        clean_tags = [str(t).strip() for t in tags if str(t).strip()]

    target.update({
        "name": name,
        "ext": ext,
        "uploaded_at": time.time(),
        "chunk_count": len(new_chunks),
        "tags": clean_tags,
    })

    _save_json(ws / "docs.json", docs)
    _save_json(ws / "chunks.json", chunks)
    return {"doc_id": doc_id, "name": name, "chunk_count": len(new_chunks)}


def search(
    workspace_id: str,
    query: str,
    top_k: int = 5,
    score_threshold: float = 0.0,
) -> list[dict]:
    chunks = _load_json(_ws_dir(workspace_id) / "chunks.json", [])
    if not chunks or not query.strip():
        return []

    qvec = np.asarray(embedder.embed_one(query), dtype="float32")
    matrix = np.asarray([c["vector"] for c in chunks], dtype="float32")
    scores = matrix @ qvec  # 向量已归一，点积即余弦
    order = np.argsort(-scores)[:top_k]

    results = []
    for i in order:
        score = float(scores[int(i)])
        if score < score_threshold:
            continue
        c = chunks[int(i)]
        results.append({
            "chunk_id": c["chunk_id"],
            "doc_id": c["doc_id"],
            "doc_name": c["doc_name"],
            "chunk_index": c["chunk_index"],
            "text": c["text"],
            "score": round(score, 4),
        })
    return results


def workspace_has_knowledge(workspace_id: str) -> bool:
    chunks = _load_json(_ws_dir(workspace_id) / "chunks.json", [])
    return bool(chunks)
