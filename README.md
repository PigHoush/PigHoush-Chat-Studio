![PigHoush Chat Studio](web/banner.jpg)

# PigHoush Chat Studio

![Python](https://img.shields.io/badge/Python-3.13-3776AB)
![License](https://img.shields.io/badge/License-MIT-3DA639)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D6)
![FastAPI](https://img.shields.io/badge/FastAPI-0.163-009688)
![llama.cpp](https://img.shields.io/badge/llama.cpp-GGUF-1F2937)
![Zero CDN](https://img.shields.io/badge/Frontend-Zero%20CDN-4B5563)

本地运行的 AI 对话工作台：在自己的显卡上跑 GGUF 模型，聊天、看图、查知识库、
调工具，也可以随时切到在线模型。

不依赖 ComfyUI，不绑定固定盘符，整个目录可以直接搬到另一台机器继续用。

> **官方仓库**：`https://github.com/PigHoush/PigHoush-Chat-Studio`
>
> 本项目以 MIT 许可证开源；"PigHoush" 名称与 Logo 保留权利，详见 [LICENSE](LICENSE)。
> 请认准上述官方地址，其他渠道的打包版本未必来自作者。

---

## 功能

- **文字对话** —— 流式输出，多轮上下文，长对话按 token 预算自动裁剪历史
- **看图理解** —— 接入 VL 多模态模型，直接丢图片提问
- **多模型档案** —— 本地 GGUF 与在线 API 混排，一键切换，随时卸载显存
- **知识库 RAG** —— 导入文档、切块向量化，回答时检索引用
- **Agent 工具调用** —— 模型可主动调用本地工具，思考过程可见
- **离线实用工具** —— 不依赖模型也能用的文本与表格处理
- **多工作区** —— 不同项目分开存会话与文件，互不干扰
- **会话记录** —— 自动落盘，可回看、可引用历史消息继续追问
- **硬件监控** —— 顶栏实时显示 CPU / GPU / 显存 / 内存
- **皮肤切换** —— 深色与浅色两套主题
- **零外链** —— 前端单文件内联，不请求任何 CDN，断网可用（在线模型除外）

## 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 / 11（当前版本仅在此验证） |
| Python | 3.13（开发与验证版本 3.13.11） |
| 显卡 | NVIDIA GPU，建议 12 GB 显存以上；纯 CPU 可跑但很慢 |
| 依赖 | 见 `requirements.txt` |

## 快速开始

**1. 克隆仓库**

```bash
git clone https://github.com/PigHoush/PigHoush-Chat-Studio.git
cd PigHoush-Chat-Studio
```

**2. 准备 Python 环境**

```bash
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

`torch` / `torchaudio` 请按自己的 CUDA 版本从 <https://pytorch.org> 安装。
直接 `pip install torch` 会装到与本机驱动不匹配的版本，可能导致启动失败。

`llama-cpp-python` 若需要 GPU 加速，要带编译参数重装：

```bash
set CMAKE_ARGS=-DGGML_CUDA=on
pip install llama-cpp-python --no-cache-dir --force-reinstall
```

**3. 放模型**

在 `models/` 下按档案结构放入 GGUF 文件，或在界面的模型档案里指向已有路径。

**4. 启动**

```bash
python app.py
```

浏览器打开 `http://127.0.0.1:8811`。

## 配置

配置文件为 `config.json`，**首次启动自动生成，并已被 `.gitignore` 排除**。
端口、模型目录、API Key 等都在里面。

常用环境变量：

| 变量 | 作用 |
|---|---|
| `PIG_NO_PRELOAD=1` | 启动时不自动加载模型，先让界面起来 |

字段说明见 `说明书.md` 的「配置文件」一节。

## 接入在线模型

v0.4.0 起支持 OpenAI 兼容接口：

顶栏 `⚙ 档案` → 「接入方式」选 **在线 API** → 填接口地址、API Key、模型名 →
「测试连接」→ 保存。

- 接口地址可省略 `/v1`，程序会自动补
- Key 只存本地 `config.json`，界面仅回显后四位
- 已保存的 Key 可在弹窗里勾选「清除已保存密钥」
- 离线模式与在线调用互斥，切回网络后才能访问外网

## 目录结构

```
PigHoush Chat Studio/
├─ app.py            FastAPI 入口与路由
├─ engine.py         本地推理引擎（llama.cpp）
├─ tools.py          Agent 工具注册与分发
├─ rag_store.py      RAG 知识库存储与检索
├─ embedder.py       向量化封装
├─ memory_store.py   长期记忆
├─ asr_store.py      本地语音识别
├─ draft_store.py    成稿结构化导出
├─ file_tools.py     受限目录内的文件读写
├─ web_search.py     联网搜索
├─ web/              前端（单文件内联）
├─ models/           模型权重（不入库）
├─ conversations/    会话记录（不入库）
├─ config.json       本地配置（不入库，含密钥）
└─ 说明书.md         完整使用说明
```

## 依赖与许可证

依赖均为宽松许可，无 GPL / AGPL：

| 库 | 许可证 |
|---|---|
| fastapi | MIT |
| uvicorn | BSD-3-Clause |
| httpx | BSD-3-Clause |
| requests | Apache-2.0 |
| llama-cpp-python | MIT |
| numpy | BSD-3-Clause |
| torch / torchaudio | BSD-3-Clause |
| transformers | Apache-2.0 |
| Pillow | MIT-CMU |
| psutil | BSD-3-Clause |
| beautifulsoup4 | MIT |
| python-docx / python-pptx / openpyxl | MIT |
| pypdf | BSD-3-Clause |

**模型权重不在本项目授权范围内**，请遵守各模型发布方的许可条款。

## 声明

- 本项目为个人自用工具开源，按"现状"提供，不附带任何担保
- `web_search.py` 通过抓取公开搜索结果实现，请仅用于个人学习，并遵守目标站点的服务条款
- 商用或品牌授权请联系作者

## 许可证

[MIT](LICENSE)，另附名称与商标保留条款。