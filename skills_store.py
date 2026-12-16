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
- 统一按 `utf-8-sig` 读：Windows 记事本存出来的带 BOM 文件也能正常解析。
"""
import json
import re
import time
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
# 正文返回上限：app.py 回灌工具结果时会在 12000 字处硬截断，这里留出 JSON 包装的余量，
# 让「已截断」的说明由我们自己给出，而不是被外层无声切断。
_BODY_LIMIT = 11000
_INDEX_LIMIT = 2000          # 注入系统提示的技能清单字数上限
_MAX_ATTACH = 30             # 附件清单最多列多少项
_SKIP_DIRS = {"__pycache__", "node_modules", "assets"}  # assets 仍可读，只是不当作技能根继续下钻

_cache: dict[str, Any] = {"sig": None, "items": []}


def skills_dir() -> Path:
    d = (BASE_DIR / "skills").resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_text(path: Path) -> str:
    """统一入口：吃掉 UTF-8 BOM。

    记事本存「UTF-8」会写 BOM，`text.startswith("---")` 就永远不成立，
    front matter 整块失效、单文件技能甚至直接被跳过，所以所有读取都走这里。
    """
    return path.read_text(encoding="utf-8-sig", errors="replace")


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


# ---------- 启用/停用（开关状态由 config.json 的 skills.disabled 决定） ----------
_disabled: set[str] = set()


def set_disabled(names: Any) -> None:
    """设置停用名单。按技能显示名（不区分大小写）匹配。"""
    global _disabled
    if isinstance(names, str):
        names = [names]
    _disabled = {str(n).strip().lower() for n in (names or []) if str(n).strip()}


def disabled_names() -> list[str]:
    return sorted(_disabled)


def is_disabled(name: str) -> bool:
    return (name or "").strip().lower() in _disabled


# ---------- 命中记录（放在 skills/ 里，点开头，随目录一起搬） ----------
_HIT_FILE = ".hits.jsonl"
_HIT_KEEP = 200


def _log_hit(name: str, via: str, text: str) -> None:
    """记一条命中：谁、怎么命中（自动/工具）、当时的那句话。

    只留最近 200 条，直接覆盖写，不做无限增长；写失败就当没记，绝不影响回答。
    """
    try:
        p = skills_dir() / _HIT_FILE
        lines: list[str] = []
        if p.exists():
            try:
                lines = [x for x in _read_text(p).splitlines() if x.strip()]
            except OSError:
                lines = []
        rec = {
            "t": time.strftime("%Y-%m-%d %H:%M:%S"),
            "name": name,
            "via": via,
            "q": " ".join((text or "").split())[:80],
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
        p.write_text("\n".join(lines[-_HIT_KEEP:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def hits(limit: int = 20) -> list[dict[str, Any]]:
    p = skills_dir() / _HIT_FILE
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in _read_text(p).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return out[-max(1, limit):][::-1]


# ---------- 扫描 ----------
def _sig_of(root: Path) -> tuple:
    """目录签名：`skills/` 下所有文本文件的 (相对路径, 修改时间, 体积)。

    只看技能文件本身是不够的——改附件不改 `SKILL.md`，侧栏里的附件数、体积、
    时间就一直停在旧值。这里把文本文件都算进签名，任何一处改动都会让缓存失效。
    """
    sig: list[tuple] = []
    try:
        entries = list(root.rglob("*"))
    except OSError:
        return tuple(sig)
    for p in entries:
        try:
            if not p.is_file() or p.suffix.lower() not in _TEXT_EXTS:
                continue
            if any(part in _SKIP_DIRS or part.startswith(".") for part in p.relative_to(root).parts[:-1]):
                continue
            st = p.stat()
            sig.append((p.relative_to(root).as_posix(), st.st_mtime_ns, st.st_size))
        except (OSError, ValueError):
            continue
        if len(sig) >= 2000:                # 防止异常目录把扫描拖死
            break
    sig.sort()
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
            head = _read_text(p)[:2000]
        except OSError:
            continue
        if head.startswith("---") and re.search(r"(?m)^name\s*:", head):
            found.append(p)
    return found


def _build_item(path: Path, root: Path) -> Optional[dict[str, Any]]:
    try:
        text = _read_text(path)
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
            # 子技能的 SKILL.md 不当作父技能的附件；图片等非文本也列不进来（读不了）
            if p.name.lower() in SKILL_FILE_NAMES or p.suffix.lower() not in _TEXT_EXTS:
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            rel = p.relative_to(path.parent).as_posix()
            attach.append({"path": rel, "size": size})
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
    sig = _sig_of(root)
    if not force and _cache["sig"] == sig:
        return list(_cache["items"])
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in files:
        item = _build_item(p, root)
        if not item:
            continue
        # 同名技能不静默丢弃：后来的补一个「（目录名）」后缀，
        # 这样两个都能在侧栏看到、也都能被 load_skill 准确点到。
        base_name = item["name"]
        if base_name.lower() in seen:
            parent = Path(item["rel"]).parent.name
            cand = f"{base_name}（{parent}）" if parent and parent != Path(item["rel"]).name else base_name
            n = 2
            while cand.lower() in seen:
                cand = f"{base_name}（{parent}-{n}）"
                n += 1
            item["name"] = cand
        seen.add(item["name"].lower())
        items.append(item)
    items.sort(key=lambda x: x["name"].lower())
    _cache["sig"], _cache["items"] = sig, items
    return list(items)


def reload() -> list[dict[str, Any]]:
    return scan(force=True)


# ---------- 给系统提示的清单 ----------
def index_text(limit: int = _INDEX_LIMIT) -> str:
    items = [it for it in scan() if not is_disabled(it["name"])]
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
        # 单文件技能才用文件名当别名；目录型的 rel 是 SKILL.md，
        # 拿它的 stem 当别名会让 load_skill("skill") 命中列表里第一个技能。
        alias = Path(it["rel"]).stem.lower() if it["single_file"] else ""
        if Path(it["path"]).parent.name.lower() == key or (alias and alias == key):
            return it
    for it in items:                       # 宽松匹配：包含即算，方便模型少踩空
        if key in it["name"].lower():
            return it
    return None


def load(name: str, rel_file: str = "") -> dict[str, Any]:
    """读技能正文，或读它目录下的某个附件。"""
    item = _find(name)
    if not item:
        names = "、".join(x["name"] for x in scan() if not is_disabled(x["name"]))[:10] or "（当前没有任何技能）"
        return {"answer": f"没有名为「{name}」的技能。可用技能：{names}", "found": False}
    if is_disabled(item["name"]):
        return {"answer": f"技能「{item['name']}」已被停用（config.json 的 skills.disabled），"
                          f"本次不加载。如确需使用，请先在侧栏把它重新启用。",
                "found": False, "name": item["name"], "disabled": True}

    rel = (rel_file or "").strip().replace("\\", "/").lstrip("/")
    if not rel:
        try:
            text = _read_text(Path(item["path"]))
        except OSError as exc:
            return {"answer": f"技能文件读取失败：{exc}", "found": True}
        _log_hit(item["name"], "工具", name)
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

    # 单文件技能没有自己的目录，base 会是整个 skills/ 根，
    # 那样 file 参数就能读到别人的技能文件——直接拒绝，别留这个口子。
    if item.get("single_file"):
        return {"answer": f"技能「{item['name']}」是单文件技能，没有附件可读；正文已在上一次返回里。",
                "found": True, "name": item["name"]}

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
    text = _read_text(target)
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

    打分 = 共同二元组数 / min(描述长度, 60)，同时要求绝对重合数达标：
    问题越长分母不跟着膨胀，否则「写了一整段素材 + 顺口说要纪要」这种就会被稀释掉。
    重合门槛对短描述放宽（描述只有十几个二元组时，固定要 6 个等于永远命不中），
    但仍要求分数 ≥ 0.1，宁可漏判也别乱塞。
    """
    t = _bigrams(text)
    if len(t) < 4:
        return []
    out: list[dict[str, Any]] = []
    for it in scan():
        if is_disabled(it["name"]):
            continue
        d = _bigrams(it["name"] + " " + (it["description"] or ""))
        if not d:
            continue
        # 描述越短，二元组总数越少：门槛随之降到自身的一半（下限 3），
        # 否则「天气预报 / 查今天天气」这种短语技能永远走不到预加载。
        need = min(min_overlap, max(3, len(d) // 2))
        inter = len(t & d)
        if inter < need:
            continue
        score = inter / max(1, min(len(d), 60))
        if score < min_score:
            continue
        out.append({"name": it["name"], "description": it["description"], "score": round(score, 3)})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:max(1, top_k)]


def _attach_excerpts(item: dict[str, Any], budget: int) -> str:
    """把技能自带模板/参考文件的开头摘出来（最多 3 个、每个最多 800 字）。

    技能真正的价值常常在 `references/` 里的模板，但小模型命中后往往不会再去调
    `load_skill(file=...)`。命中即把开头一起塞进提示，模型照着结构写就行；
    超长文件跳过，剩下的仍可让模型按需读。
    """
    if budget <= 0:
        return ""
    parts: list[str] = []
    used = 0
    for a in item.get("attachments") or []:
        if len(parts) >= 3:
            break
        p = Path(item["dir"]) / a["path"]
        try:
            if p.stat().st_size > 64 * 1024:
                continue
            text = _read_text(p).strip()
        except OSError:
            continue
        if not text:
            continue
        room = min(800, budget - used)
        if room < 200:
            break
        chunk = text[:room] + ("…（后面还有，需要时用 load_skill 的 file 参数读全）" if len(text) > room else "")
        parts.append(f"--- 附件 {a['path']} ---\n{chunk}")
        used += len(chunk)
    if not parts:
        return ""
    return ("\n\n以下是该技能自带的模板/参考文件开头（直接照它的结构与措辞用，不必再调工具读一遍）：\n"
            + "\n\n".join(parts))


def auto_context(text: str, limit: int = 4000, attach_budget: int = 2500) -> str:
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
    _log_hit(item["name"], "自动", text)
    try:
        raw = _read_text(Path(item["path"]))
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
        tail = _attach_excerpts(item, attach_budget) + tail
    return head + "\n\n" + body + tail


def summary() -> list[dict[str, Any]]:
    """给接口 / 前端用的精简清单。"""
    out = []
    for it in scan():
        try:
            st = Path(it["path"]).stat()
            size, mtime = st.st_size, st.st_mtime
        except OSError:
            size, mtime = 0, 0
        # 侧栏的「体积 / 时间」算整个技能（正文 + 文本附件），
        # 只算 SKILL.md 的话，改附件时这两个数字看着像冻住的。
        for a in it["attachments"]:
            try:
                ast = (Path(it["dir"]) / a["path"]).stat()
            except OSError:
                continue
            size += ast.st_size
            mtime = max(mtime, ast.st_mtime)
        out.append({
            "name": it["name"],
            "description": it["description"],
            "rel": it["rel"],
            "single_file": it["single_file"],
            "attachments": len(it["attachments"]),
            "attachment_list": [a["path"] for a in it["attachments"]],
            "size": size,
            "mtime": mtime,
            "disabled": is_disabled(it["name"]),
        })
    return out