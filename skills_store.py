# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 技能（Skills）加载器。

技能 = 一份事先写好的作业流程/规范，放在程序目录的 `skills/` 下，随程序整体搬迁。
只把「名字 + 一句话描述」注入系统提示（渐进披露），正文与附件由模型按需用
`load_skill` 读取，避免把几十个技能全文塞进上下文。

自动识别的结构（不挑来源，豆包 / Claude / 手写都吃）：
    skills/<技能名>/SKILL.md          标准结构（front matter 里的 name / description）
    skills/<分类>/<技能名>/SKILL.md   允许中间夹分类目录，最多向下 3 层
    skills/<技能名>.md                单文件技能（必须有 front matter 的 name:）

front matter 缺失时：目录型技能退回「一级标题当名字、首段正文当描述」；单文件技能
不猜，直接跳过（免得 README.md 之类被当成技能）。

安全边界：
- 只读，不写不删不执行；所有路径限定在该技能自己的目录内，越界拒绝。
- 只认文本扩展名，单文件读取上限 512KB。
"""
import re
from pathlib import Path
from typing import Any, Optional

from engine import BASE_DIR

MAX_SCAN_DEPTH = 3          # skills/ 往下找 SKILL.md 的最大层数
SKILL_FILE_NAMES = ("skill.md", "skills.md")
_TEXT_EXTS = {
    ".md", ".txt", ".json", ".csv", ".py", ".yaml", ".yml", ".ini",
    ".html", ".js", ".ts", ".xml", ".toml", ".sh", ".ps1", ".bat",
}
_READ_LIMIT = 512 * 1024     # 单个附件读取上限
_BODY_LIMIT = 16000          # 正文返回上限（超出截断并提示分段读）
_INDEX_LIMIT = 2000          # 注入系统提示的技能清单字数上限
_MAX_ATTACH = 30             # 附件清单最多列多少项
_SKIP_DIRS = {"__pycache__", "node_modules", "assets"}  # assets 仍可读，只是不当作技能根继续下钻

_cache: dict[str, Any] = {"sig": None, "items": []}


def skills_dir() -> Path:
    d = (BASE_DIR / "skills").resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- front matter 解析 ----------
def _strip_quotes(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def _parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    """解析 `---` 包裹的 YAML front matter（只取标量，够用即可，不引入 PyYAML）。

    支持 `key: value`、引号、`key: >` / `key: |` 折行块；返回 (meta, 去掉头部的正文)。
    """
    meta: dict[str, str] = {}
    if not text.startswith("---"):
        return meta, text
    lines = text.splitlines()
    if not lines or lines[0].strip() not in ("---", "---\r"):
        return meta, text
    end = -1
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end < 0:
        return meta, text
    block = lines[1:end]
    key = ""
    buf: list[str] = []
    folding = ""

    def flush() -> None:
        nonlocal key, buf, folding
        if key:
            if folding:
                joiner = " " if folding == ">" else "\n"
                meta[key] = joiner.join(x.strip() for x in buf).strip()
            else:
                meta[key] = _strip_quotes(" ".join(x.strip() for x in buf))
        key, buf, folding = "", [], ""

    for raw in block:
        if not raw.strip():
            if key:
                buf.append("")
            continue
        if raw[:1] in (" ", "\t"):        # 缩进：属于上一个键的折行内容
            if key:
                buf.append(raw)
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", raw)
        if not m:
            continue
        flush()
        k = m.group(1).lower().replace("-", "_")
        v = m.group(2).strip()
        key = k
        if v in (">", "|", ">-", "|-", ">+", "|+"):
            folding = v[0]
            buf = []
        else:
            buf = [v]
    flush()
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return meta, body


def _fallback_meta(body: str, default_name: str) -> tuple[str, str]:
    """没有 front matter：拿一级标题当名字、首个正文段落当描述。"""
    name, desc = default_name, ""
    lines = body.splitlines()
    for ln in lines:
        s = ln.strip()
        if s.startswith("#"):
            name = s.lstrip("#").strip() or default_name
            break
    para: list[str] = []
    started = False
    for ln in lines:
        s = ln.strip()
        if not started:
            if s.startswith("#") or not s:
                continue
            started = True
        if not s:
            if para:
                break
            continue
        para.append(s)
    desc = " ".join(para)
    return name[:60], desc[:300]


# ---------- 扫描 ----------
def _sig_of(files: list[Path]) -> tuple:
    sig = []
    for p in files:
        try:
            sig.append((str(p), p.stat().st_mtime_ns, p.stat().st_size))
        except OSError:
            sig.append((str(p), 0, 0))
    return tuple(sig)


def _find_skill_files(root: Path) -> list[Path]:
    """找出所有候选技能文件：目录型 SKILL.md + 根目录下带 front matter 的单文件。"""
    found: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            entries = sorted(cur.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for p in entries:
            if p.is_dir():
                if p.name.startswith(".") or p.name.startswith("_") or p.name in _SKIP_DIRS:
                    continue
                if depth + 1 <= MAX_SCAN_DEPTH:
                    stack.append((p, depth + 1))
                continue
            if p.suffix.lower() == ".md" and p.name.lower() in SKILL_FILE_NAMES:
                found.append(p)
    # 单文件技能：只看 skills/ 根目录的 *.md（子目录里的散装 md 当附件，不当技能）
    for p in sorted(root.glob("*.md"), key=lambda x: x.name.lower()):
        if p.name.lower() in SKILL_FILE_NAMES or p.suffix.lower() != ".md":
            continue
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:2000]
        except OSError:
            continue
        if head.startswith("---") and re.search(r"(?m)^name\s*:", head):
            found.append(p)
    return found


def _build_item(path: Path, root: Path) -> Optional[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, body = _parse_front_matter(text)
    single = path.parent == root
    name = (meta.get("name") or "").strip()
    desc = (meta.get("description") or meta.get("when_to_use") or meta.get("summary") or "").strip()
    if single and not name:
        return None                       # 根目录散装 md 且没声明 name：不当技能
    if not name or not desc:
        fb_name, fb_desc = _fallback_meta(body, path.parent.name if not single else path.stem)
        name = name or fb_name
        desc = desc or fb_desc
    name = name.strip()
    if not name:
        return None
    attach: list[dict[str, Any]] = []
    if not single:
        for p in sorted(path.parent.rglob("*")):
            if not p.is_file() or p == path:
                continue
            rel = p.relative_to(path.parent).as_posix()
            attach.append({"path": rel, "size": p.stat().st_size})
            if len(attach) >= _MAX_ATTACH:
                break
    return {
        "name": name,
        "description": desc,
        "path": str(path),
        "rel": path.relative_to(root).as_posix(),
        "dir": str(path.parent),
        "single_file": single,
        "attachments": attach,
    }


def scan(force: bool = False) -> list[dict[str, Any]]:
    """扫描 skills/ 返回技能清单（按 mtime 签名缓存，目录变动自动失效）。"""
    root = skills_dir()
    files = _find_skill_files(root)
    sig = _sig_of(files)
    if not force and _cache["sig"] == sig:
        return list(_cache["items"])
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in files:
        item = _build_item(p, root)
        if not item:
            continue
        key = item["name"].lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    items.sort(key=lambda x: x["name"].lower())
    _cache["sig"], _cache["items"] = sig, items
    return list(items)


def reload() -> list[dict[str, Any]]:
    return scan(force=True)


# ---------- 给系统提示的清单 ----------
def index_text(limit: int = _INDEX_LIMIT) -> str:
    items = scan()
    if not items:
        return ""
    head = ("你可以调用技能（Skills）：技能是事先写好的作业流程、模板与输出规范。"
            "判断依据是技能描述里的触发场景——命中就必须先用 load_skill 读到该技能全文，"
            "再严格按其中的步骤与输出结构作答，**不要凭印象自己发挥，也不要因为“看起来会做”就跳过**。"
            "技能里提到的附件（如 references/xxx.md）用 load_skill(name, file=...) 读取；"
            "不确定有哪些技能时先调 list_skills。\n")
    lines: list[str] = []
    used = len(head)
    for it in items:
        desc = " ".join((it["description"] or "").split())
        if len(desc) > 160:
            desc = desc[:160] + "…"
        line = f"- {it['name']}：{desc}"
        if used + len(line) > limit:
            lines.append(f"- ……另有 {len(items) - len(lines)} 个技能未列出，可用 list_skills 查看")
            break
        lines.append(line)
        used += len(line) + 1
    return head + "\n".join(lines)


# ---------- 按需加载 ----------
def _find(name: str) -> Optional[dict[str, Any]]:
    key = (name or "").strip().lower()
    if not key:
        return None
    items = scan()
    for it in items:
        if it["name"].lower() == key:
            return it
    for it in items:
        if Path(it["path"]).parent.name.lower() == key or Path(it["rel"]).stem.lower() == key:
            return it
    for it in items:                       # 宽松匹配：包含即算，方便模型少踩空
        if key in it["name"].lower():
            return it
    return None


def load(name: str, rel_file: str = "") -> dict[str, Any]:
    """读技能正文，或读它目录下的某个附件。"""
    item = _find(name)
    if not item:
        names = "、".join(x["name"] for x in scan()[:10]) or "（当前没有任何技能）"
        return {"answer": f"没有名为「{name}」的技能。可用技能：{names}", "found": False}

    rel = (rel_file or "").strip().replace("\\", "/").lstrip("/")
    if not rel:
        try:
            text = Path(item["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"answer": f"技能文件读取失败：{exc}", "found": True}
        _, body = _parse_front_matter(text)
        body = body.strip()
        attach = [a["path"] for a in item.get("attachments") or []]
        note = ""
        if len(body) > _BODY_LIMIT:
            note = f"\n\n（正文较长，已截断到 {_BODY_LIMIT} 字；剩余内容请按需读附件或分段处理）"
            body = body[:_BODY_LIMIT]
        return {
            "answer": f"已加载技能「{item['name']}」" + (f"，附件 {len(attach)} 个：{'、'.join(attach)}" if attach else "") + note,
            "found": True,
            "name": item["name"],
            "content": body,
            "attachments": attach,
        }

    base = Path(item["dir"]).resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        return {"answer": f"路径越界，禁止读取技能目录之外的文件：{rel}", "found": True}
    if target.suffix.lower() not in _TEXT_EXTS:
        return {"answer": f"不支持的附件类型：{target.suffix or '无扩展名'}", "found": True}
    if not target.exists() or not target.is_file():
        attach = "、".join(a["path"] for a in item.get("attachments") or []) or "无"
        return {"answer": f"附件不存在：{rel}。该技能现有附件：{attach}", "found": True}
    if target.stat().st_size > _READ_LIMIT:
        return {"answer": f"附件超过读取上限 {_READ_LIMIT // 1024}KB，已拒绝。", "found": True}
    text = target.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > _BODY_LIMIT
    if truncated:
        text = text[:_BODY_LIMIT]
    return {
        "answer": f"已读取技能「{item['name']}」的 {rel}"
                  + (f"（已截断到 {_BODY_LIMIT} 字）" if truncated else ""),
        "found": True,
        "name": item["name"],
        "file": rel,
        "content": text,
    }


# ---------- 轻量命中判断（给小模型的确定性提示） ----------
def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", (s or "").lower())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def match(text: str, top_k: int = 1, min_score: float = 0.1, min_overlap: int = 6) -> list[dict[str, Any]]:
    """拿用户这句话跟技能描述做字符二元组重合度比较，命中就返回候选。

    小模型（9B 级）常「觉得自己会做」就不去加载技能，光靠系统提示里的清单不保险。
    这里做一次确定性匹配，命中的技能名直接写进本轮提示，模型就不用自己挑名字了。

    打分 = 共同二元组数 / min(描述长度, 60)，同时要求绝对重合数 ≥ 6：
    问题越长分母不跟着膨胀，否则「写了一整段素材 + 顺口说要纪要」这种就会被稀释掉。
    实测（示例技能）正例重合 7~21、负例 0~3，阈值取 6 分得开；宁可漏判也别乱塞。
    """
    t = _bigrams(text)
    if len(t) < 4:
        return []
    out: list[dict[str, Any]] = []
    for it in scan():
        d = _bigrams(it["name"] + " " + (it["description"] or ""))
        if not d:
            continue
        inter = len(t & d)
        if inter < min_overlap:
            continue
        score = inter / max(1, min(len(d), 60))
        if score < min_score:
            continue
        out.append({"name": it["name"], "description": it["description"], "score": round(score, 3)})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:max(1, top_k)]


def auto_context(text: str, limit: int = 4000) -> str:
    """命中即预加载：把匹配到的技能正文直接拼进系统提示。

    9B 级小模型经常「觉得自己会做」就不去调 load_skill，光在提示里给清单不保险。
    这里用确定性匹配兜底：命中就把正文塞进去，模型不调工具也能照模板做；
    没命中不产生任何开销。附件仍留给 load_skill(name, file=...) 按需读。
    """
    hits = match(text, top_k=1)
    if not hits:
        return ""
    item = _find(hits[0]["name"])
    if not item:
        return ""
    try:
        raw = Path(item["path"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    _, body = _parse_front_matter(raw)
    body = body.strip()
    if len(body) > limit:
        body = body[:limit] + "\n（技能正文较长，已截断；其余内容可用 load_skill 读取）"
    head = (f"本次请求与技能「{item['name']}」匹配，已自动加载它的说明。"
            f"请严格按其中的步骤、模板与输出结构作答，不要自行发挥成别的格式。")
    tail = ""
    attach = [a["path"] for a in item.get("attachments") or []]
    if attach:
        tail = (f"\n该技能还有附件：{'、'.join(attach)}；"
                f"需要时用 load_skill(name=\"{item['name']}\", file=\"<附件路径>\") 读取。")
    return head + "\n\n" + body + tail


def summary() -> list[dict[str, Any]]:
    """给接口 / 前端用的精简清单。"""
    out = []
    for it in scan():
        try:
            size = Path(it["path"]).stat().st_size
        except OSError:
            size = 0
        out.append({
            "name": it["name"],
            "description": it["description"],
            "rel": it["rel"],
            "single_file": it["single_file"],
            "attachments": len(it["attachments"]),
            "attachment_list": [a["path"] for a in it["attachments"]],
            "size": size,
            "mtime": Path(it["path"]).stat().st_mtime if size else 0,
        })
    return out