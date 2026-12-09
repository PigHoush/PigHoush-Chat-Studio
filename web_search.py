# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 联网搜索（Bing 网页抓取 + 命中正文提取）。

- 默认走 Bing 中国版结果页 HTML 抓取，无需 API Key。
- 可选对前 N 条命中网页二次请求，提取正文摘录回填给模型。
- 搜索源可在 config.json 的 ``search`` 段配置；Bing Web API / SerpAPI 为预留入口。
"""
import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"}
_TIMEOUT = 6

_DEFAULTS: dict[str, Any] = {
    "provider": "bing_html",      # bing_html | bing_api | serpapi（后两者预留）
    "api_key": "",
    "base_url": "",
    "fetch_content": True,         # 是否抓取命中网页正文
    "fetch_top_k": 3,              # 前几条抓取正文
    "snippet_max": 220,
    "content_max": 1500,
}

_NOISE_TAGS = ("script", "style", "nav", "header", "footer", "aside",
               "noscript", "svg", "form", "iframe", "button")


def _load_cfg() -> dict[str, Any]:
    cfg = dict(_DEFAULTS)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            user = json.load(f)
        search = user.get("search") or {}
        cfg.update({k: v for k, v in search.items() if v is not None})
    except Exception:
        pass
    return cfg


def _clean_soup(soup: BeautifulSoup) -> None:
    for tag in soup(_NOISE_TAGS):
        tag.decompose()


def extract_text(html: str, max_len: int) -> str:
    """从网页 HTML 提取干净正文，压空白后截断到 max_len。"""
    soup = BeautifulSoup(html, "lxml")
    _clean_soup(soup)
    node = soup.select_one("article") or soup.select_one("main") or soup.body or soup

    paras = [p.get_text(" ", strip=True) for p in node.select("p")]
    paras = [p for p in paras if len(p) > 1]
    if not paras:
        paras = [t.strip() for t in node.stripped_strings if t.strip()]

    text = "\n".join(paras)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def fetch_page(url: str, max_len: int) -> str:
    """抓取单个网页正文；失败返回空串，不抛出。"""
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        r.raise_for_status()
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return extract_text(r.text, max_len)
    except Exception:
        return ""


def _bing_html(query: str, top_k: int, snippet_max: int) -> list[dict[str, Any]]:
    url = f"https://cn.bing.com/search?q={quote(query)}&setlang=zh-CN&count={top_k}"
    resp = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "lxml")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        if not a:
            continue
        link = (a.get("href") or "").strip()
        if not link or link in seen:
            continue
        title = a.get_text(strip=True)
        cap = li.select_one(".b_caption p")
        snippet = (cap.get_text(strip=True) if cap else "")[:snippet_max]
        seen.add(link)
        items.append({"title": title, "url": link, "snippet": snippet, "content": ""})
        if len(items) >= top_k:
            break

    return items


def search(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """检索公开网页。

    返回列表，每项：``title / url / snippet / content``；无结果返回 []。
    ``content`` 为命中网页正文摘录（未开启抓取或抓取失败时为空）。
    """
    query = (query or "").strip()
    if not query:
        return []

    cfg = _load_cfg()
    provider = cfg.get("provider", "bing_html")

    # bing_api / serpapi 为预留搜索源：需 api_key + base_url，尚未接入真实请求。
    if provider in ("bing_api", "serpapi"):
        return []

    hits = _bing_html(query, top_k, int(cfg.get("snippet_max", 220)))

    if cfg.get("fetch_content", True):
        fetch_top = min(int(cfg.get("fetch_top_k", 3)), len(hits))
        content_max = int(cfg.get("content_max", 1500))
        for h in hits[:fetch_top]:
            h["content"] = fetch_page(h["url"], content_max)

    return hits


def format_hits(hits: list[dict[str, Any]]) -> str:
    """把命中条目拼成给模型阅读的文本块。"""
    if not hits:
        return "联网搜索未找到相关内容。"
    lines = []
    for i, h in enumerate(hits, 1):
        block = (
            f"[{i}] {h.get('title', '')}\n"
            f"链接：{h.get('url', '')}\n"
            f"摘要：{h.get('snippet', '')}"
        )
        content = h.get("content") or ""
        if content:
            block += f"\n正文摘录：{content}"
        lines.append(block)
    return "\n\n".join(lines)
