# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 本地 LLM 推理引擎（剥离 ComfyUI 耦合）。

路径可移植：模型文件位于本程序目录下 models/LLM，配置里存相对路径，
运行时以 __file__ 所在目录为基准拼绝对路径。整个文件夹搬走、models 跟随
迁移即可正常使用，不绑定旧盘符或外部 ComfyUI 目录。
"""
import base64
import gc
import io
import json
import queue
import re
import threading
import traceback
from concurrent import futures
from pathlib import Path
from typing import Any, Optional

import httpx
from PIL import Image

from llama_cpp import Llama

BASE_DIR = Path(__file__).resolve().parent
MODELS_DIR = BASE_DIR / "models" / "LLM"

_THINK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.DOTALL | re.IGNORECASE)
_TOOLCALL_RE = re.compile(r"<tool_call\b[^>]*>.*?</tool_call>", re.DOTALL | re.IGNORECASE)

# 走 OpenAI 兼容 HTTP 的接入方式：
#   openai_compatible —— 云端 API，要外网，本地离线模式下禁用
#   local_http        —— 本机或局域网上的推理服务（llama-server / LM Studio / Strata / Ollama …），
#                        同样吃 /v1/chat/completions，但不该被「离线模式」拦
_HTTP_PROVIDERS = ("openai_compatible", "local_http")


def read_gguf_chat_template(path: str) -> str:
    """从 GGUF 元数据里取 chat template；取不到返回空串。"""
    try:
        import gguf  # llama-cpp-python 自带
        r = gguf.GGUFReader(path, "r")
        f = r.get_field("tokenizer.chat_template")
        if not f:
            return ""
        return bytes(f.parts[f.data[0]].tolist()).decode("utf-8", "ignore")
    except Exception:
        return ""


def build_nothink_handler(model_path: str):
    """给纯文字 Qwen3 一类模型装一个"关思考"的 chat handler。

    这些模型的 chat template 用 `enable_thinking` 控制是否先写 <think>；
    纯文字分支此前没有 chat_handler，这个开关根本没传进去，
    于是每轮都先吐一长段思考——既吃掉 max_tokens，又让"只许输出一行 JSON"
    这类小请求整段被截断、清理后为空。这里是模板级把变量钉成 false。

    模板不含 enable_thinking 时返回 None（不干预）。
    """
    tpl = read_gguf_chat_template(model_path)
    if not tpl or "enable_thinking" not in tpl:
        return None
    try:
        from llama_cpp.llama_chat_format import Jinja2ChatFormatter
        tpl = "{%- set enable_thinking = false %}\n" + tpl
        fmt = Jinja2ChatFormatter(template=tpl, eos_token="<|im_end|>",
                                  bos_token="", add_generation_prompt=True)
        return fmt.to_chat_handler()
    except Exception:
        traceback.print_exc()
        return None


def clean_think(text: str) -> str:
    """剥离 think 思考块与 tool_call 调用块。"""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    out = _THINK_RE.sub("", text)
    out = _TOOLCALL_RE.sub("", out)
    if re.search(r"</think>", out, re.IGNORECASE):
        out = re.sub(r"^.*?</think>\s*", "", out, count=1, flags=re.DOTALL | re.IGNORECASE)
    return out.replace("<think>", "").replace("</think>", "").strip()


def encode_image_data_uri(data_uri: str, max_edge: int) -> str:
    """把上传的图片压缩重编码为 JPEG data_uri，控制体积与上下文占用。"""
    if not data_uri:
        return data_uri
    if not str(data_uri).startswith("data:image/"):
        # 原来这里原样透传，非图片内容会被当成图片塞给模型、且用户毫无提示。
        # 改成抛错，让 chat_stream 收进 image_errors 并以 warning 事件告知前端。
        raise ValueError("图片数据格式不对：应为 data:image/... 开头的 base64 内容")
    header, _, b64 = str(data_uri).partition(",")
    raw = base64.b64decode(b64)
    with Image.open(io.BytesIO(raw)) as pil:
        pil = pil.convert("RGB")
        w, h = pil.size
        if max_edge > 0 and max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            pil = pil.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BICUBIC)
        buf = io.BytesIO()
        pil.save(buf, format="JPEG", quality=85, optimize=True)
        body = buf.getvalue()
    return "data:image/jpeg;base64," + base64.b64encode(body).decode("utf-8")


def _trim_history_by_rounds(history: list[dict], max_rounds: int) -> list[dict]:
    """按一问一答保留最近 N 轮，开头若是助手消息则剔除。"""
    max_messages = max(1, int(max_rounds)) * 2
    trimmed = list(history[-max_messages:])
    while trimmed and trimmed[0]["role"] == "assistant":
        trimmed.pop(0)
    return trimmed


def _content_text(item: dict) -> str:
    """从历史消息内容取纯文本（兼容多模态 parts 列表）。"""
    content = item.get("content") or ""
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


# 一张图按多少 token 计入预算：llama.cpp 的视觉编码大致按 max_edge 分块出 token，
# 1024 边长约 1k 上下，取这个数只为不把图片算成 0（文本预算漏算图片会直接撑爆上下文）。
IMAGE_TOKEN_EST = 1024


def _shorten_for_budget(text: str, cur_tok: int, keep_tok: int,
                        tok) -> str:
    """把一条过长的消息压到 keep_tok 以内：保留首尾、中间标省略量。

    整条丢弃会让模型完全看不见那段素材（"按上面的格式改"就变成凭空要求），
    所以超长素材改为截断保留，至少首尾还在。
    """
    n = len(text)
    if n <= 0 or keep_tok <= 0 or cur_tok <= keep_tok:
        return text
    ratio = keep_tok / cur_tok
    head = max(40, int(n * ratio * 0.6))
    tail = max(40, int(n * ratio * 0.35))
    if head + tail >= n:
        return text
    omitted = n - head - tail
    return (text[:head]
            + "\n…（中间省略 %d 字，原文过长已截断）…\n" % omitted
            + text[-tail:])


def fit_text_for_budget(text: str, budget_tok: int, tok) -> str:
    """把单段文本压进给定 token 预算（供"本轮输入自己就超预算"时使用）。

    本轮消息不参与历史裁剪，它自己超长时历史清空也救不了；只能截它本身。
    界面与存档仍保存原文，这里只处理送给模型的副本。
    """
    cur = tok(text or "")
    if cur <= budget_tok:
        return text
    return _shorten_for_budget(text or "", cur, budget_tok, tok)


def _images_of(item: dict) -> int:
    """历史一条里带了几张图。兼容 images 列表与多模态 parts。"""
    imgs = item.get("images") or []
    if isinstance(imgs, (list, tuple)):
        n = len(imgs)
    elif imgs:
        n = 1
    else:
        n = 0
    content = item.get("content")
    if isinstance(content, list):
        n += sum(1 for p in content
                 if isinstance(p, dict) and p.get("type") in ("image_url", "image"))
    return n


def trim_history_to_budget(engine: "Engine", history: list[dict], system_prompt: str,
                           user_text: str, max_tokens: int, n_ctx: int,
                           reserve_ratio: float = 0.08,
                           user_images: int = 0) -> list[dict]:
    """按 token 预算二次裁剪历史。

    预算 = n_ctx - 生成预留(max_tokens) - 安全余量；超预算时从最旧一条整轮剔除，
    保留系统提示词与最近对话。本地模型用分词器精确计数；云端无分词器按字符粗估。

    单条用户消息自己就吃掉预算四成以上时（长贴稿、大段参考提示词），
    不整条丢，而是先压成"首尾 + 省略标记"，再按老规则丢更旧的。
    工具结果（role=tool）同理：读文件 / 出图返回的长 JSON 截断比整条删更不容易丢线索。
    """
    reserve = int(n_ctx * reserve_ratio)
    budget = max(256, int(n_ctx - max_tokens - reserve))

    def tok(text: str) -> int:
        return engine.estimate_tokens(text or "")

    trimmed = list(history)
    # 第一步：超长单条就地截断（用户素材与工具结果都截；助手回答丢整条不影响素材连续性）
    big_share = max(192, int(budget * 0.4))
    keep_share = max(160, int(budget * 0.45))
    for i, item in enumerate(trimmed):
        if item.get("role") not in ("user", "tool"):
            continue
        raw = _content_text(item)
        cur = tok(raw)
        if cur <= big_share:
            continue
        short = _shorten_for_budget(raw, cur, keep_share, tok)
        if short != raw:
            copy = dict(item)
            copy["content"] = short
            trimmed[i] = copy

    total = tok(system_prompt) + tok(user_text) + max(0, int(user_images)) * IMAGE_TOKEN_EST
    for item in trimmed:
        total += tok(_content_text(item)) + _images_of(item) * IMAGE_TOKEN_EST

    while trimmed and total > budget:
        dropped = trimmed.pop(0)
        total -= tok(_content_text(dropped)) + _images_of(dropped) * IMAGE_TOKEN_EST

    while trimmed and trimmed[0]["role"] == "assistant":
        trimmed.pop(0)
    return trimmed


def build_messages(system_prompt: str, history: list[dict], user_text: str,
                   user_images: list[str], max_edge: int) -> list[dict]:
    """组装 llama.cpp chat_completion 消息列表，含多模态图片项。"""
    messages: list[dict] = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})

    for item in history:
        role = item.get("role")
        content = item.get("content") or ""
        images = item.get("images") or []
        if role == "user" and images:
            parts: list[dict] = [{"type": "text", "text": content}]
            for uri in images:
                parts.append({"type": "image_url", "image_url": {"url": uri}})
            messages.append({"role": "user", "content": parts})
        else:
            messages.append({"role": role, "content": content})

    if user_images:
        parts = [{"type": "text", "text": user_text}]
        for uri in user_images:
            parts.append({"type": "image_url", "image_url": {"url": uri}})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": user_text})
    return messages


class Engine:
    """模型单例：已加载且配置一致则复用，否则卸载重载。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 本地 llama.cpp 实例非线程安全：对话/翻译/摘要等所有本地推理
        # 必须经这把锁串行化，避免并发调用把上下文写坏而产生空回答。
        self._infer_lock = threading.RLock()
        # 本地流式生成固定跑在这唯一一条线程上。Starlette 会把同步生成器的
        # 每次 next() 派到线程池里的任意线程，而 RLock 只能由加锁线程释放，
        # 中途换线程就会抛 "cannot release un-acquired lock"。
        self._stream_pool = futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="llm-stream"
        )
        # 正在进行的本地生成的中断开关。本地推理是进程内 llama.cpp，上层把生成器
        # 关掉只是不取队列了，worker 线程照样一路解码到底、还占着 _infer_lock，
        # 所以「停止生成」必须在这里置位，worker 才会主动放弃剩下的 token。
        self._cancel_lock = threading.Lock()
        self._active_cancel: Optional[threading.Event] = None
        self.llm: Optional[Llama] = None
        self._settings: Optional[dict] = None
        self._cloud: Optional[dict] = None
        # 文案用的后端称呼：本地 API / 云端接口，报错时按它拼句子
        self._cloud_label: str = "云端接口"
        self.last_error: str = ""

    # ---------- 路径解析 ----------
    @staticmethod
    def _resolve(rel: Optional[str]) -> Optional[str]:
        if not rel or rel == "无":
            return None
        p = MODELS_DIR / rel
        return str(p) if p.exists() else None

    # ---------- 加载 / 卸载 ----------
    def load(self, model_cfg: dict) -> None:
        with self._lock:
            if self._settings == model_cfg:
                return
            self.unload()

            provider = (model_cfg.get("provider") or "local").lower()

            # OpenAI 兼容分支（云端 API 与本地 HTTP 后端共用）：不加载本地权重，只存连接配置
            if provider in _HTTP_PROVIDERS:
                base_url = (model_cfg.get("base_url") or "").strip().rstrip("/")
                cloud_model = (model_cfg.get("cloud_model") or model_cfg.get("model") or "").strip()
                api_key = model_cfg.get("api_key") or ""
                if not base_url or not cloud_model:
                    label = "本地 HTTP 后端" if provider == "local_http" else "云端模型"
                    raise ValueError(f"{label}缺少接口地址或模型名（base_url / 模型名）")
                self._cloud = {
                    "base_url": base_url,
                    "cloud_model": cloud_model,
                    "api_key": api_key,
                }
                self._cloud_label = "本地 API" if provider == "local_http" else "云端接口"
                self._settings = dict(model_cfg)
                self.last_error = ""
                return

            model_path = self._resolve(model_cfg.get("model"))
            if not model_path:
                raise FileNotFoundError(
                    f"找不到主模型文件：{model_cfg.get('model')}（应位于 {MODELS_DIR}）"
                )
            mmproj_path = self._resolve(model_cfg.get("mmproj"))

            n_ctx = int(model_cfg.get("n_ctx", 8192))
            n_gpu_layers = int(model_cfg.get("n_gpu_layers", -1))
            enable_think = bool(model_cfg.get("enable_thinking", False))
            preserve_think = bool(model_cfg.get("preserve_thinking", False))

            family = (model_cfg.get("family") or "").lower()
            chat_handler = None
            if mmproj_path:
                if family.startswith("minicpm"):
                    from llama_cpp.llama_chat_format import MiniCPMv45ChatHandler
                    chat_handler = MiniCPMv45ChatHandler(
                        mmproj_path=mmproj_path,
                        enable_thinking=enable_think,
                        verbose=False,
                    )
                else:
                    from llama_cpp.llama_chat_format import Qwen35ChatHandler
                    try:
                        chat_handler = Qwen35ChatHandler(
                            mmproj_path=mmproj_path,
                            enable_thinking=enable_think,
                            preserve_thinking=preserve_think,
                            add_vision_id=True,
                            verbose=False,
                        )
                    except TypeError:
                        # 版本参数名差异兜底
                        chat_handler = Qwen35ChatHandler(
                            mmproj_path=mmproj_path,
                            enable_thinking=enable_think,
                            preserve_thinking=preserve_think,
                            verbose=False,
                        )
            elif not enable_think:
                # 纯文字模型：默认 chat template 不带 enable_thinking 参数，思考关不掉。
                chat_handler = build_nothink_handler(model_path)

            self.llm = Llama(
                model_path=model_path,
                chat_handler=chat_handler,
                n_ctx=n_ctx,
                n_gpu_layers=n_gpu_layers,
                verbose=False,
            )
            self._settings = dict(model_cfg)
            self.last_error = ""

    def unload(self) -> None:
        try:
            if self.llm is not None and hasattr(self.llm, "close"):
                self.llm.close()
        except Exception:
            pass
        self.llm = None
        self._cloud = None
        self._cloud_label = "云端接口"
        self._settings = None
        gc.collect()

    def is_loaded(self) -> bool:
        return self.llm is not None or self._cloud is not None

    def status(self) -> dict:
        s = self._settings or {}
        provider = (s.get("provider") or "local").lower()
        return {
            "loaded": self.is_loaded(),
            "provider": provider,
            "model": s.get("cloud_model") or s.get("model", ""),
            "family": s.get("family", ""),
            "vision": bool(s.get("vision")) or (bool(s.get("mmproj")) and s.get("mmproj") != "无"),
            "error": self.last_error,
        }

    # ---------- 推理 ----------
    def estimate_tokens(self, text: str) -> int:
        """估算文本 token 数：本地模型走分词器精确计数；云端无分词器按字符粗估（约 1.6 字/token）。"""
        if not text:
            return 0
        if self.llm is not None:
            try:
                return len(self.llm.tokenize(text.encode("utf-8"), add_bos=False))
            except Exception:
                pass
        return max(1, round(len(text) / 1.6))

    def _params(self, settings: dict) -> dict:
        seed = int(settings.get("seed", 0) or 0)
        if settings.get("seed_mode", "randomize") == "randomize":
            seed = 0
        return {
            "max_tokens": int(settings.get("max_tokens", 4096)),
            "temperature": float(settings.get("temperature", 0.7)),
            "top_p": float(settings.get("top_p", 0.9)),
            "top_k": int(settings.get("top_k", 20)),
            "repeat_penalty": float(settings.get("repeat_penalty", 1.0)),
            "frequency_penalty": float(settings.get("frequency_penalty", 0.0)),
            "presence_penalty": float(settings.get("presence_penalty", 0.0)),
            "seed": seed,
        }

    # ---------- 云端（OpenAI 兼容）----------
    @staticmethod
    def _cloud_urls(base_url: str) -> list[str]:
        """展开接口基址：原样 + 自动补 /v1（多数国产服务要带 /v1）。"""
        b = (base_url or "").strip().rstrip("/")
        if not b:
            return []
        if b.endswith("/chat/completions"):
            return [b]
        urls = [b + "/chat/completions"]
        if not b.endswith("/v1"):
            urls.append(b + "/v1/chat/completions")
        return urls

    def _cloud_err(self, code: int, text: str) -> str:
        """把接口返回的错误翻成一句能照做的话（本地 API 与云端共用，文案按后端区分）。"""
        label = self._cloud_label
        detail = ""
        try:
            obj = json.loads(text or "{}")
            err = obj.get("error") if isinstance(obj, dict) else None
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("type") or "")
            elif err:
                detail = str(err)
        except Exception:
            detail = (text or "").strip()
        detail = " ".join(detail.split())[:300]
        if code in (401, 403):
            tip = ("本地后端拒绝访问，检查是否需要 API Key" if label == "本地 API"
                   else "API Key 无效或无权限，请在模型档案里重新填写密钥")
        elif code == 404:
            tip = "接口路径不存在，检查基址是否要带 /v1（多数本地后端的路径是 http://IP:端口/v1）"
        elif code == 429:
            tip = "触发限流或额度不足，稍后重试"
        elif code == 400:
            tip = "请求被拒绝，模型名可能写错（本地后端要填它 /v1/models 里列出的标识）"
        elif code >= 500:
            tip = f"{label}服务端错误"
        else:
            tip = f"{label}返回异常"
        return f"{tip}（HTTP {code}）{('：' + detail) if detail else ''}"

    @staticmethod
    def _cloud_headers(api_key: str) -> dict:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _cloud_stream(self, messages: list[dict], settings: dict):
        """OpenAI 兼容云端流式输出。"""
        cfg = self._cloud or {}
        cloud_model = cfg.get("cloud_model") or ""
        params = self._params(settings)
        payload = {
            "model": cloud_model,
            "messages": messages,
            "stream": True,
            "max_tokens": params["max_tokens"],
            "temperature": params["temperature"],
            "top_p": params["top_p"],
        }
        headers = self._cloud_headers(cfg.get("api_key") or "")
        urls = self._cloud_urls(cfg.get("base_url") or "")
        if not urls:
            raise RuntimeError("云端模型缺少接口地址，请在模型档案里补上 base_url")

        reasoning: list[str] = []
        got_content = False
        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
                for idx, url in enumerate(urls):
                    with client.stream("POST", url, json=payload, headers=headers) as resp:
                        if resp.status_code == 404 and idx < len(urls) - 1:
                            resp.read()
                            continue
                        if resp.status_code >= 400:
                            raise RuntimeError(
                                self._cloud_err(resp.status_code, resp.read().decode("utf-8", "replace"))
                            )
                        for line in resp.iter_lines():
                            if not line:
                                continue
                            if line.startswith("data:"):
                                line = line[5:].strip()
                            if line == "[DONE]":
                                break
                            try:
                                obj = json.loads(line)
                                delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                                piece = delta.get("content")
                                think = delta.get("reasoning_content") or delta.get("reasoning")
                            except Exception:
                                piece = None
                                think = None
                            if think:
                                reasoning.append(str(think))
                            if piece:
                                got_content = True
                                yield piece
                        break
        except httpx.TimeoutException as exc:
            if self._cloud_label == "本地 API":
                raise RuntimeError("本地 API 响应超时：后端可能还在加载模型，稍等再试或调小 max_tokens") from exc
            raise RuntimeError("在线接口响应超时：既可能是网络慢，也可能是该模型排队，换一个模型或稍后重试") from exc
        except httpx.HTTPError as exc:
            if self._cloud_label == "本地 API":
                raise RuntimeError(
                    f"连不上本地 API（{type(exc).__name__}）：确认后端已启动、端口与路径对得上（如 http://127.0.0.1:8080/v1）"
                ) from exc
            raise RuntimeError(f"连不上在线接口（{type(exc).__name__}）：检查网络、代理与接口地址") from exc

        # 推理类模型（R1 等）可能只给 reasoning_content：把它当正文输出，避免整段空回答
        if not got_content and reasoning:
            yield "".join(reasoning)

    def _cloud_complete(self, messages: list[dict], settings: dict,
                        tools: Optional[list[dict]] = None) -> dict:
        """OpenAI 兼容云端非流式，返回完整 message dict（含 tool_calls）。"""
        cfg = self._cloud or {}
        cloud_model = cfg.get("cloud_model") or ""
        params = self._params(settings)
        payload: dict[str, Any] = {
            "model": cloud_model,
            "messages": messages,
            "stream": False,
            "max_tokens": params["max_tokens"],
            "temperature": params["temperature"],
            "top_p": params["top_p"],
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        headers = self._cloud_headers(cfg.get("api_key") or "")
        urls = self._cloud_urls(cfg.get("base_url") or "")
        if not urls:
            raise RuntimeError("云端模型缺少接口地址，请在模型档案里补上 base_url")

        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
                last_text = ""
                for idx, url in enumerate(urls):
                    resp = client.post(url, json=payload, headers=headers)
                    if resp.status_code == 404 and idx < len(urls) - 1:
                        last_text = resp.text
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(self._cloud_err(resp.status_code, resp.text))
                    data = resp.json()
                    message = (data.get("choices") or [{}])[0].get("message") or {}
                    if not message.get("content") and message.get("reasoning_content"):
                        message["content"] = message["reasoning_content"]
                    return message
                raise RuntimeError(self._cloud_err(404, last_text))
        except httpx.TimeoutException as exc:
            raise RuntimeError("在线接口响应超时：既可能是网络慢，也可能是该模型排队，换一个模型或稍后重试") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"连不上在线接口（{type(exc).__name__}）：检查网络、代理与接口地址") from exc

    def complete(self, messages: list[dict], settings: dict,
                 tools: Optional[list[dict]] = None) -> dict:
        """非流式返回完整 message dict；本地与云端统一，message 可能带 tool_calls。"""
        if self._cloud is not None:
            return self._cloud_complete(messages, settings, tools)
        if self.llm is None:
            raise RuntimeError("模型尚未加载。")
        kwargs = self._params(settings)
        kwargs["messages"] = messages
        # 本地 GGUF 经 llama.cpp 对 OpenAI tools 结构兼容有限：
        # 工具清单与调用格式由 system 文本引导，模型以 <tool_call> 文本块兜底，
        # 这里不再向本地 create_chat_completion 注入 tools，避免参数不兼容导致整段编排回退。
        with self._infer_lock:
            resp = self.llm.create_chat_completion(**kwargs)
        return resp["choices"][0]["message"]

    def complete_stream(self, messages: list[dict], settings: dict,
                        tools: Optional[list[dict]] = None):
        """带工具的流式输出：边生成边吐字，流结束后给出完整 message。

        逐条 yield ("delta", 文本片段)，供上层实时下发；
        最后 yield ("message", 完整 message dict)，可能带 tool_calls。

        云端带 tools 时走流式并在途中累积 tool_calls 分片；本地模型与无工具
        场景回退原来的非流式实现，行为完全不变。
        """
        if self._cloud is None:
            # 本地模型的工具调用是写进 system 的文本块（<tool_call>），不需要等
            # 完整 tool_calls 才能决定下一步，所以照样可以边生成边吐字；
            # 结束后把整段文本交给上层去解析调用块。
            parts: list[str] = []
            for piece in self.chat_stream(messages, settings):
                parts.append(piece)
                yield ("delta", piece)
            yield ("message", {"role": "assistant", "content": "".join(parts)})
            return
        if not tools:
            yield ("message", self.complete(messages, settings, tools))
            return

        cfg = self._cloud
        params = self._params(settings)
        payload: dict[str, Any] = {
            "model": cfg.get("cloud_model") or "",
            "messages": messages,
            "stream": True,
            "max_tokens": params["max_tokens"],
            "temperature": params["temperature"],
            "top_p": params["top_p"],
            "tools": tools,
            "tool_choice": "auto",
        }
        headers = self._cloud_headers(cfg.get("api_key") or "")
        urls = self._cloud_urls(cfg.get("base_url") or "")
        if not urls:
            raise RuntimeError("云端模型缺少接口地址，请在模型档案里补上 base_url")

        content_parts: list[str] = []
        reasoning: list[str] = []
        # index -> 累积后的 tool_call；OpenAI 流式把 name 与 arguments 拆成多片
        calls: dict[int, dict] = {}
        got_content = False

        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=20.0)) as client:
                for idx, url in enumerate(urls):
                    with client.stream("POST", url, json=payload, headers=headers) as resp:
                        if resp.status_code == 404 and idx < len(urls) - 1:
                            resp.read()
                            continue
                        if resp.status_code >= 400:
                            raise RuntimeError(
                                self._cloud_err(resp.status_code, resp.read().decode("utf-8", "replace"))
                            )
                        for line in resp.iter_lines():
                            if not line:
                                continue
                            if line.startswith("data:"):
                                line = line[5:].strip()
                            if line == "[DONE]":
                                break
                            try:
                                obj = json.loads(line)
                                delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                            except Exception:
                                continue
                            for tc in delta.get("tool_calls") or []:
                                i = tc.get("index", 0)
                                slot = calls.setdefault(i, {
                                    "id": "", "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                })
                                if tc.get("id"):
                                    slot["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["function"]["name"] = fn["name"]
                                if fn.get("arguments"):
                                    slot["function"]["arguments"] += fn["arguments"]
                            piece = delta.get("content")
                            think = delta.get("reasoning_content") or delta.get("reasoning")
                            if think:
                                reasoning.append(str(think))
                            if piece:
                                got_content = True
                                content_parts.append(piece)
                                yield ("delta", piece)
                    break
        except httpx.TimeoutException as exc:
            raise RuntimeError("在线接口响应超时：既可能是网络慢，也可能是该模型排队，换一个模型或稍后重试") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"连不上在线接口（{type(exc).__name__}）：检查网络、代理与接口地址") from exc

        message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if calls:
            message["tool_calls"] = [calls[k] for k in sorted(calls)]
        # 推理类模型只给 reasoning_content：当正文兜底，避免整段空回答
        if not got_content and reasoning and not calls:
            message["content"] = "".join(reasoning)
            yield ("delta", message["content"])
        yield ("message", message)

    def chat_stream(self, messages: list[dict], settings: dict):
        if self._cloud is not None:
            yield from self._cloud_stream(messages, settings)
            return
        llm = self.llm
        if llm is None:
            raise RuntimeError("模型尚未加载。")
        kwargs = self._params(settings)
        kwargs["messages"] = messages
        kwargs["stream"] = True

        # 本地推理非线程安全，且 RLock 必须由加锁线程释放。把整段生成交给
        # 唯一的工作线程，主线程只从队列取字：无论上层在哪条线程 next()，
        # 锁都在 worker 线程内部成对持有，不会跨线程释放。
        q: queue.Queue = queue.Queue()
        cancel = threading.Event()
        with self._cancel_lock:
            self._active_cancel = cancel

        def _worker() -> None:
            try:
                with self._infer_lock:
                    if cancel.is_set():
                        return
                    stream = llm.create_chat_completion(**kwargs)
                    for chunk in stream:
                        if cancel.is_set():
                            # 用户点了停止：关掉 llama.cpp 的流，剩余 token 不再算
                            try:
                                close_stream = getattr(stream, "close", None)
                                if close_stream is not None:
                                    close_stream()
                            except Exception:  # noqa: BLE001
                                pass
                            break
                        try:
                            piece = chunk["choices"][0]["delta"].get("content")
                        except (KeyError, IndexError, TypeError):
                            piece = None
                        if piece:
                            q.put(("delta", piece))
            except BaseException as exc:  # noqa: BLE001
                if not cancel.is_set():
                    q.put(("error", exc))
            finally:
                with self._cancel_lock:
                    if self._active_cancel is cancel:
                        self._active_cancel = None
                q.put(("done", None))

        self._stream_pool.submit(_worker)

        while True:
            kind, payload = q.get()
            if kind == "delta":
                yield payload
            elif kind == "error":
                raise payload
            else:
                return

    def cancel(self) -> bool:
        """中断正在进行的本地生成（「停止生成」用）。没有在跑就返回 False。"""
        with self._cancel_lock:
            ev = self._active_cancel
        if ev is None:
            return False
        ev.set()
        return True

    def chat(self, messages: list[dict], settings: dict) -> str:
        if self._cloud is not None:
            return "".join(self._cloud_stream(messages, settings))
        if self.llm is None:
            raise RuntimeError("模型尚未加载。")
        kwargs = self._params(settings)
        kwargs["messages"] = messages
        kwargs["stream"] = False
        with self._infer_lock:
            result = self.llm.create_chat_completion(**kwargs)
        try:
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return str(result)
        if isinstance(content, list):
            parts = [p.get("text", "") if isinstance(p, dict) else str(p) for p in content]
            content = "\n".join(parts)
        return str(content)
