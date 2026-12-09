# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 嵌入模型封装（RAG 向量化）。

- 复用 llama.cpp 后端，加载本地 GGUF 嵌入模型（默认 bge-m3-Q4_K_M）。
- 模型文件位于本程序目录 models/embedding，整体搬文件夹后仍可用。
- 单例复用：已加载且路径一致则不重复重载。
"""
import gc
import threading
from pathlib import Path
from typing import Optional

import numpy as np
from llama_cpp import Llama

BASE_DIR = Path(__file__).resolve().parent
EMB_DIR = BASE_DIR / "models" / "embedding"
EMB_FILE = "bge-m3-Q4_K_M.gguf"


class Embedder:
    """嵌入模型单例。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._llm: Optional[Llama] = None
        self._path: Optional[str] = None

    @staticmethod
    def _model_path() -> Optional[str]:
        p = EMB_DIR / EMB_FILE
        return str(p) if p.exists() else None

    def load(self) -> None:
        with self._lock:
            path = self._model_path()
            if self._llm is not None and self._path == path:
                return
            self.unload()
            if not path:
                raise FileNotFoundError(
                    f"找不到嵌入模型：{EMB_FILE}（应位于 {EMB_DIR}）"
                )
            self._llm = Llama(
                model_path=path,
                embeddings=True,
                n_ctx=512,
                n_gpu_layers=-1,
                verbose=False,
            )
            self._path = path

    def unload(self) -> None:
        if self._llm is not None:
            try:
                self._llm.close()
            except Exception:
                pass
        self._llm = None
        self._path = None
        gc.collect()

    def is_loaded(self) -> bool:
        return self._llm is not None

    def available(self) -> bool:
        return self._model_path() is not None

    def embed(self, texts) -> list[list[float]]:
        """文本转向量，返回 L2 归一化后的向量列表。"""
        self.load()
        if isinstance(texts, str):
            texts = [texts]
        texts = [t if t else " " for t in texts]
        raw = self._llm.embed(texts)
        vecs = np.asarray(raw, dtype="float32")
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        vecs = vecs / norms
        return vecs.tolist()

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]


embedder = Embedder()
