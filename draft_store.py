# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 成稿结构化导出。

区别于整段会话存档：把最终成稿文本导出为可交付件：
- `docx`：纯成稿文档（标题 + 正文段落）
- `script`：台本（角色台词加粗、动作 / 叙述斜体分段）
- `storyboard`：分镜表 XLSX（序号 / 画面动作 / 台词 / 备注）
依赖 python-docx、openpyxl（便携环境已装），全程本地离线。
"""
import io
import re
import time
from typing import Callable, Optional

ROLE_RE = re.compile(r"^([^：:]{1,12})[：:](.*)$")


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip())
    return name or "成稿"


def _new_doc(title: str):
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    doc.add_heading(title, level=1)
    return doc


def build_docx(title: str, text: str) -> bytes:
    doc = _new_doc(title)
    for ln in _lines(text):
        doc.add_paragraph(ln)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_script(title: str, text: str) -> bytes:
    doc = _new_doc(title)
    for ln in _lines(text):
        m = ROLE_RE.match(ln)
        if m:
            p = doc.add_paragraph()
            head = p.add_run(m.group(1) + "：")
            head.bold = True
            p.add_run(m.group(2))
        else:
            p = doc.add_paragraph()
            r = p.add_run(ln)
            r.italic = True
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_storyboard(title: str, text: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = "分镜表"
    headers = ["序号", "画面 / 动作", "台词", "备注"]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")

    for idx, ln in enumerate(_lines(text), 1):
        m = ROLE_RE.match(ln)
        if m:
            ws.append([idx, "", m.group(2), ""])
        else:
            ws.append([idx, ln, "", ""])

    widths = [8, 40, 40, 16]
    for col, w in zip("ABCD", widths):
        ws.column_dimensions[col].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


FORMATS: dict[str, dict] = {
    "docx": {
        "label": "成稿文档",
        "builder": build_docx,
        "media": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "ext": "docx",
    },
    "script": {
        "label": "台本",
        "builder": build_script,
        "media": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "ext": "docx",
    },
    "storyboard": {
        "label": "分镜表",
        "builder": build_storyboard,
        "media": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "ext": "xlsx",
    },
}


def export_draft(title: str, text: str, kind: str) -> dict:
    spec = FORMATS[kind]
    body: bytes = spec["builder"](title, text)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"{_safe_name(title)}_{spec['label']}_{stamp}.{spec['ext']}"
    return {
        "body": body,
        "filename": filename,
        "media": spec["media"],
        "ext": spec["ext"],
        "label": spec["label"],
    }
