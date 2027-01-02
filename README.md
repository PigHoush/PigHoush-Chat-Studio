![PigHoush Chat Studio](web/banner.jpg)

# PigHoush Chat Studio

![Python](https://img.shields.io/badge/Python-3.13-3776AB)
![License](https://img.shields.io/badge/License-MIT-3DA639)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D6)
![FastAPI](https://img.shields.io/badge/FastAPI-0.163-009688)
![llama.cpp](https://img.shields.io/badge/llama.cpp-GGUF-1F2937)
![MCP](https://img.shields.io/badge/MCP-stdio%20%2B%20http-6E56CF)
![Zero CDN](https://img.shields.io/badge/Frontend-Zero%20CDN-4B5563)

**给创作者用的本地 AI 工作台，而不是又一个聊天客户端。**

你机器上大概已经有一堆只在本地跑的创作工具：出图的、剪片的、排分镜的、
生成视频的。它们各自都有界面，但没有一个地方能让你用一句话把它们串起来。

这个项目就是那个地方。本地 GGUF 模型在你的显卡上思考，通过 MCP 把指令派发给这些工具，
结果回到同一段对话里。模型不需要多大——**能不能调对工具，取决于调度层做得够不够稳，
而不是参数量。**

> **官方仓库**：`https://github.com/PigHoush/PigHoush-Chat-Studio`
>
> 本项目以 MIT 许可证开源；"PigHoush" 名称与 Logo 保留权利，详见 [LICENSE](LICENSE)。
> 请认准上述官方地址，其他渠道的打包版本未必来自作者。

---

## 为什么不直接用现成的客户端

大多数桌面 AI 客户端默认使用者是开发者：给你一个填 API Key 的框，剩下的自己想办法。
创作者要的不是这个，而是"我说要什么，工具就动起来"。

所以这里做了两件别处不常见的事：

- **MCP 客户端**：社区维护的 MCP server 直接接进来就能用，不用自己写工具
- **工具调用可靠性层**：本地小模型调工具最容易出的四类错，逐条堵掉

第二件才是关键。一个 9B 模型调工具失败，八成不是它笨，是调度层把它的错误悄悄吞了。

## 功能

- **Agent 工具调用** —— 模型可主动调用本地工具与 MCP 工具，思考过程可见
- **MCP 客户端** —— 支持 stdio 与 http 两种传输，多 server 并存
- **文字对话** —— 流式输出，多轮上下文，长对话按 token 预算自动裁剪历史；单条超长素材只裁中间、保留首尾，贴大段格式模板再追问不会丢；上下文用量条实时可见，旧消息被裁时明说裁了几条、点 💬 引用就能召回
- **轨迹与回放** —— 每轮对话按 append-only 事件流落盘（提问、注入、思考、工具调用与结果、指标），顶栏 `轨迹` 摊开逐条看，点任一步可回放，按该步 `seq` 分叉出副本
- **参数看得懂** —— 温度、Top P / K、生成上限等数字项都配三档命名档位 + 人话读数 + 「默认 X」，点档即填，偏离默认一键回
- **拖拽即用** —— 文件和图片拖到窗口任意位置都接住：进对话、进知识库、进技能区按落点分流，遮罩写清松手后会去哪
- **看图理解** —— 接入 VL 多模态模型，直接丢图片提问
- **多模型档案** —— 本地 GGUF 与在线 API 混排，一键切换，随时卸载显存
- **知识库 RAG** —— 导入文档、切块向量化，回答时检索引用
- **技能目录（Skills）** —— `skills/` 下放 `SKILL.md` 即可扩展能力，兼容豆包 / Claude 的 skill 目录格式；清单渐进披露，描述命中时自动预加载，侧栏点开就能看技能里写了什么
- **长期记忆** —— 手动保存 + 对话中自动抽候选，点一下才入库，跨会话生效
- **产物直接显示** —— 出图、配音、视频的产物在对话里出图卡 / 播放器，不用另开页面
- **离线实用工具** —— 不依赖模型也能用的文本与表格处理
- **多工作区** —— 不同项目分开存会话与文件，互不干扰
- **硬件监控** —— 顶栏实时显示 CPU / GPU / 显存 / 内存
- **零外链** —— 前端单文件内联，不请求任何 CDN，断网可用（在线模型除外）

## 界面

![主界面：本地模型对话、顶栏硬件监控与左侧资料库入口](docs/screenshots/ui-chat.webp)

左栏是工作区、会话列表与资料库入口（知识库 / 文件 / 技能）；顶栏常驻 CPU / GPU / 显存 / 内存占用，右侧只留一个 `⚙` 下拉（卸载显存 / 模型档案 / 参数）与 `轨迹`；
底栏收到五件：`＋ 附件`、`工具`、上下文用量、在线 / 本地、发送；每条回答默认只露 💬 🔊 ⋯，其余动作悬停才出现。输入框上沿那条 2px 细条是本轮上下文占用。截图里这条回答由本机 Qwen3-8B GGUF 在断网状态下生成。

![生成参数：角色预设、系统提示词与采样参数](docs/screenshots/ui-params.webp)

顶栏 `⚙` →「参数」打开的抽屉把角色预设、写作模板、系统提示词与采样参数放在一处：温度、Top P / Top K、历史轮数、
知识库切片长度与召回 Top-K 都能改，保存后对后续对话即时生效。每个数字项带三档命名档位与一行人话读数
（「当前 0.70 → 均衡：日常问答、润色改写的通用档」），点档即填、偏离默认一键回，越界输入框转黄。

## MCP 客户端

MCP（Model Context Protocol）是模型与外部工具之间的标准协议：
一行一条 JSON-RPC，客户端负责握手、列出工具、转发调用。

本项目的实现（`mcp_client.py`）不依赖官方 `mcp` SDK，只用 `httpx` 与标准库：

| 能力 | 说明 |
|---|---|
| 传输 | `stdio`（子进程，逐行 JSON）、`http`（含 SSE 响应与 `Mcp-Session-Id`） |
| 协议版本 | `2025-06-18` |
| 多 server | 并存，工具统一注册进模型可见的工具列表 |
| 命名空间 | 工具名自动加前缀 `<tool_prefix>__<原名>`，避免重名 |
| 写操作确认 | `confirm_mode` 控制是否需要用户点确认后才执行 |
| 热重载 | 改完配置调 `POST /api/mcp/reload`，不用重启服务 |

### 配置

`config.json` 里加 `mcp` 段（默认 `enabled: false`）：

```json
{
  "mcp": {
    "enabled": true,
    "servers": [
      {
        "id": "fs",
        "name": "本地文件",
        "transport": "stdio",
        "command": "C:\\Python313\\python.exe",
        "args": ["C:\\mcp\\fs_server.py"],
        "env": {},
        "tool_prefix": "fs",
        "confirm_mode": "auto",
        "enabled": true
      },
      {
        "id": "draw",
        "name": "出图服务",
        "transport": "http",
        "url": "http://127.0.0.1:9000/mcp",
        "headers": { "Authorization": "Bearer <token>" },
        "tool_prefix": "draw",
        "confirm_mode": "always",
        "enabled": true
      }
    ]
  }
}
```

| 字段 | 说明 |
|---|---|
| `id` | 唯一标识，也是日志文件名 |
| `name` | 界面显示名 |
| `transport` | `stdio` 或 `http` |
| `command` / `args` / `env` | stdio 专用。Windows 上 `.cmd` / `.bat` 会自动经 `cmd.exe /c` 调起 |
| `url` / `headers` | http 专用 |
| `tool_prefix` | 工具名前缀，建议短且唯一 |
| `confirm_mode` | `auto`（按工具名关键词猜）/ `always` / `never` |
| `timeout` | 单 server 调用超时（秒），出图/渲染这类要放宽，默认 90 |
| `release_chat` | 执行前是否让本地对话模型退出显存：不填=不让位，`true`=全部工具让位，`["工具名"]`=只让指定工具让位 |
| `enabled` | 单个 server 开关 |

> **stdio 的坑**：子进程的 stdout 是协议通道，日志必须走 stderr。
> 本实现把 stderr 重定向到 `_mcp_logs/<id>.log`，并在 Windows 上用
> `CREATE_NO_WINDOW` 避免每次调用闪黑窗。

### 接口

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET` | `/api/mcp/status` | 已连 server 数、工具总数、是否就绪 |
| `POST` | `/api/mcp/reload` | 重读配置并重连 |

### 把创作工具接进来

这是本项目的实际用法：给出图的、剪片的、排分镜的、生成视频的工具
各写一个薄薄的 MCP server（stdin 读 JSON、stdout 回 JSON），
接进来之后模型就能在同一段对话里"先出图、再剪片、最后配音"。

这些工具别人复制不了，也是本项目与通用客户端的真正差异所在。

### 随附示例：Z-Image 出图

`mcp_servers/zimage_server.py` 是一个可以直接用的示例，把
PigHoush Z-Image Studio 的 HTTP 接口包成四个工具，纯标准库，无第三方依赖。

| 工具 | 作用 |
|---|---|
| `zimage_generate` | 文生图，返回图片绝对路径、尺寸、种子、耗时 |
| `zimage_status` | 后端是否已加载、输出目录在哪 |
| `zimage_history` | 最近生成记录，可挑图或复现 |
| `zimage_unload` | 卸载后端释放显存（auto 模式下会先问你要不要执行） |

配置：

```json
"mcp": {
  "enabled": true,
  "servers": [
    {
      "id": "zi",
      "name": "Z-Image 出图",
      "transport": "stdio",
      "command": "C:\\Python313\\python.exe",
      "args": ["mcp_servers/zimage_server.py"],
      "env": { "ZIMAGE_BASE": "http://127.0.0.1:8813" },
      "tool_prefix": "zi",
      "confirm_mode": "auto",
      "timeout": 600,
      "release_chat": ["zimage_generate"],
      "enabled": true
    }
  ]
}
```

两个值得注意的点：

- **`timeout` 要放宽**。默认调用超时 90 秒，出图首次要加载模型，很容易超。
  这里给 600 秒，按 server 单独生效。
- **服务没在跑会自己拉起来**。出图前先探 `/api/info`，连不上就按 `ZIMAGE_HOME`
  （默认 `D:\PigHoush Studio WebUI\PigHoush Z-Image Studio`）起 8813 壳——
  隐藏窗口、不开浏览器，壳再按自己 `config.json` 的 `auto_start_backend`
  拉起 8000 推理后端。最多等 180 秒（`ZIMAGE_BOOT_TIMEOUT`），期间用
  `_mcp_logs\zimage_launch.lock` 防并发重复拉起，残留锁超 5 分钟自动回收。
  首次出图会搭上模型加载时间（实测 512×512：冷启动 353 秒、热态 2.6 秒），
  返回文本会写清这一点。不想要这套行为就设 `ZIMAGE_AUTOSTART=0`。
  只有 `zimage_generate` 会自启；`status` / `history` 为了不白占显存不会，
  它们只会提示"生成时会自动启动"。
- **`zimage_unload` 会走确认**。工具名里出现 `unload` / `release` / `stop` / `abort`
  会被判定为破坏性操作，即使 `confirm_mode` 是 `auto` 也要你点一下，
  避免它在你别的任务还在跑的时候把显存抽走。
- **`release_chat` 让本地对话模型先让位**。本地 9B 常驻约 8.2GB，出图要 16GB 以上，
  两边一起占，32GB 卡只剩 4–5GB 余量。配成 `["zimage_generate"]` 后，模型把提示词
  写完、真正调出图之前会先把对话模型卸出显存，下一轮对话再自动加载回来；
  `status` / `history` 这种只读工具不受影响。
- **想让产物直接显示在对话里，工具返回文本里得带一个 `http(s)` 图片地址**。前端会把
  返回值中所有图片链接（`png` / `jpg` / `webp` / `gif` / `bmp`，单轮最多 8 张）直接
  渲染成图，紧跟在那条工具提示下面，并随消息一起存进会话。本地绝对路径只当文本展示——
  页面本身是 http 打开的，`file://` 读不了。`mcp_servers/zimage_server.py` 就是照这个
  做的：在每张图的路径行下面多写一行 `   图片地址：<url>`。
- **尺寸不让小模型算**。`width` / `height` 是纯数字字段，让 9B 自己把"16:9"换算成
  1024×576 这种活儿极不稳定，会漏传、算错，或干脆用默认值。所以命中 `_SIZE_TOOLS`
  里的工具（目前是 `zimage_generate`）时，服务端会在真正执行前暂停：先发一个 `size`
  事件把提示词摘要、比例表、建议尺寸推给前端，前端弹卡让你点，选完 POST
  `/api/agent/size` 回来唤醒，同一路 SSE 继续跑。建议尺寸和超时后要执行的尺寸都会
  先对齐 16、夹进 512–2048——模型自己算的常越界（实测给 768×1344），越界值 Z-Image
  不校验，会照单全收。卡片上的尺寸下拉列的是官方推荐的三档（1024 / 1280 / 1536 档），
  档位表随 `tiers` 字段一起下发，前端不另抄一份。
  比例与档位不在这里定义——`/api/size/options` 代理 Z-Image 网关的
  `/api/size-options`，取不到时退回内置同内容兜底，避免两边各写一套。

### 随附示例二：OmniVoice 配音

`mcp_servers/voice_server.py` 是第二个可直接用的示例，把 PigHoush Voice Studio 的
OmniVoice 子后端（默认 `127.0.0.1:8810`）包成三个工具，同样纯标准库。

| 工具 | 作用 |
|---|---|
| `voice_speak` | 文本转语音；建任务、轮询队列，跑完返回 wav 文件名与播放地址 |
| `voice_voices` | 列出已上传的参考音色（文件名与时长） |
| `voice_status` | 后端是否已加载、队列里有没有在跑 |

配置与出图那份同构，差别只在 `env`（`VOICE_BASE`）、`timeout` 给 300 秒、
`release_chat` 挂 `["voice_speak"]`——配音要独占显存，开跑前先把对话模型让出去。

**服务没在跑也会自己拉起来**，和 Z-Image 同一套：合成前探 `/api/info`，连不上就按
`VOICE_HOME`（默认 `…\PigHoush Voice Studio\omni`）用 `MWAI\python.exe` 起 `app.py`，
隐藏窗口、不开浏览器。只拉 omni 这一个引擎，不碰 8816 壳与 vox / asr / cover，
避免为了配一句话把四个引擎全叫起来。等就绪上限 `VOICE_BOOT_TIMEOUT`（180 秒），
锁文件 `_mcp_logs\voice_launch.lock`，日志 `_mcp_logs\voice_launch.log`，
关掉用 `VOICE_AUTOSTART=0`。实测：冷启动 8 秒就绪、首次合成 59.7 秒（含加载），
热态 4.1 秒。

工具返回文本里带一行 `音频地址：http://127.0.0.1:8810/output/*.wav`，前端就能渲染：
音频认 `wav / mp3 / m4a / aac / ogg / oga / flac`、视频认 `mp4 / webm / mov / m4v / mkv`，
单轮各最多 4 条，直接出带下载的播放器，并随消息一起存进会话。

照着这个文件改十几行就能接自己的工具：把 `_request` 指向你的服务，
把 `TOOLS` 里的 schema 换成你的参数，`HANDLERS` 里实现对应函数即可。

## 工具调用可靠性层

本地小模型调工具，失败大多集中在四种情形。这里逐条处理，而不是让它自己重试：

| 问题 | 原来的后果 | 现在的处理 |
|---|---|---|
| **参数 JSON 写坏**（尾逗号、少引号） | 按空参执行，`write_file` 可能真去写文件 | 拒绝执行，把解析错误回给模型要求重写 |
| **调用块本身不是 JSON** | 静默丢弃，模型以为调过了，继续编答案 | 标记为坏块，回一条格式说明强制重写 |
| **工具名不存在** | 模型反复猜名字，浪费轮次 | 回一条"工具 X 不存在"并附可用工具清单 |
| **相同调用重复发起** | 同一个工具连调多次，卡死或重复写盘 | 第 2 次命中即熔断，要求停止调用 |

另外两条：

- **参数外壳剥离**：模型常写成 `{"arguments": {...}}` 却漏掉 `name`，
  会先剥壳再按键反推工具名，而不是直接放弃
- **轮次用尽强制收尾**：3 轮工具调用用完后注入系统提示并撤掉 `tools`，
  保证一定有可见回答，而不是最后一张空卡片

参数解析与调用块解析各有边界用例单测（9 组 + 5 组），覆盖尾逗号、顶层非对象、
双层编码、残缺外壳、纯文本等情况。

## 会话事件流：轨迹、回放与分叉

v0.7.0 起，会话不只是一份消息快照，还多了一条 append-only 的事件流
（`conversations/_events/<conv_id>.jsonl`）：`user`、`delta`、`think`、`final`、
`tool_call`、`tool_result`、`inject`、`usage`、`metrics`、`rewind`、`cancelled`、
`fork_out`、`fork_in`，每条带自增 `seq`。

| 能力 | 做法 |
|---|---|
| 轨迹 | 顶栏 `轨迹` 打开右侧面板，按 `seq` 摊开本轮注入、思考、工具调用与指标 |
| 回放 | 点轨迹行 `▶ 回放`，对话区重放到该步，只读，`Esc` 退出 |
| 按步分叉 | 轨迹面板每行右侧 `⑂ 分叉`，按该事件 `seq` 切出新会话（面板底部另有 `⑂ 整段分叉`），原会话不动 |
| 追溯一致性 | `GET /api/conversations/{id}/trajectory` 对照「事件重建」与「会话快照」的偏差 |
| 谁在跑 | 运行登记 `GET /api/agent/runs`，`POST /api/agent/runs/{id}/cancel` 远程停 |

事件流是旁路：写失败只打日志，不影响对话本身；正文增量按 800 字 / 1 秒合并，
单字段截断 20000 字。事件流里 `rewind` 一定写在产生该轮内容的事件**之前**，
否则重建时新提问会被自己截掉（v0.7.2 修）。

## 环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 / 11（当前版本仅在此验证） |
| Python | 3.13（开发与验证版本 3.13.11） |
| 显卡 | NVIDIA GPU，建议 12 GB 显存以上；纯 CPU 可跑但很慢 |
| 依赖 | 见 `requirements.txt`（MCP 客户端无新增依赖） |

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

页面自动以独立应用窗口打开（找不到 Edge/Chrome 时回退默认浏览器）；也可以手动用浏览器访问 `http://127.0.0.1:8811`。

## 配置

配置文件为 `config.json`，**首次启动自动生成，并已被 `.gitignore` 排除**。
端口、模型目录、API Key、MCP server 都在里面。

常用环境变量：

| 变量 | 作用 |
|---|---|
| `PIG_NO_PRELOAD=1` | 启动时不自动加载模型，先让界面起来 |

字段说明见 `说明书.md` 的「配置文件」一节。

## 接入在线模型

v0.4.0 起支持 OpenAI 兼容接口：

顶栏 `⚙` →「⚙ 模型档案」→「接入方式」选 **在线 API** → 填接口地址、API Key、模型名 →
「测试连接」→ 保存。

- 接口地址可省略 `/v1`，程序会自动补
- Key 只存本地 `config.json`，界面仅回显后四位
- 已保存的 Key 可在弹窗里勾选「清除已保存密钥」
- 离线模式与在线调用互斥，切回网络后才能访问外网

## 接入本地推理服务（本地 API）

v0.6.17 起，「接入方式」多了第三档 **本地 API**：把已经跑在本机或局域网、说 OpenAI 兼容协议的服务接进来
（llama-server / LM Studio / Ollama / Strata 等），换取更大的模型与更大的上下文。

- 填 `http://127.0.0.1:8080/v1` 这类地址 + 服务里列出的模型名即可，不加载本地权重
- 离线模式下可用（地址须指向本机 / 局域网），云端那档仍被拒绝
- 「测试连接」会拉取 `/v1/models` 候选，直接点选
- 上下文默认 32768，按后端实际设置改；工具调用走 system 文本引导 + `<tool_call>` 解析

## 绿色便携

顺手做到的，不是设计目标：不绑定固定盘符、不写注册表、不依赖 ComfyUI 的安装位置。
整个目录搬到另一台机器，改一下 `config.json` 里的模型路径就能继续用。

需要的话，把 `python\` 运行时一起拷进目录，就是一个自包含的绿色包。

## 目录结构

```
PigHoush Chat Studio/
├─ app.py            FastAPI 入口与路由、Agent 编排循环
├─ engine.py         本地推理引擎（llama.cpp）
├─ mcp_client.py     MCP 客户端（stdio + http + 工具注册）
├─ mcp_servers/      随附的 MCP server 示例（zimage_server.py）
├─ tools.py          Agent 工具注册与分发
├─ session_log.py    会话事件流：append-only 事件、按 seq 重建消息、分叉与统计
├─ runs.py           运行登记（running → done / cancelled / error，结束保留 1 小时）
├─ rag_store.py      RAG 知识库存储与检索
├─ embedder.py       向量化封装
├─ memory_store.py   长期记忆
├─ asr_store.py      本地语音识别
├─ draft_store.py    成稿结构化导出
├─ file_tools.py     受限目录内的文件读写
├─ skills_store.py   技能目录扫描与按需加载（skills/）
├─ web_search.py     联网搜索
├─ web/              前端（单文件内联）
├─ models/           模型权重（不入库）
├─ conversations/    会话记录（不入库）
│  └─ _events/       会话事件流 JSONL（不入库）
├─ _mcp_logs/        MCP server 的 stderr 日志（不入库）
├─ skills/           技能目录（一个子目录一个 SKILL.md，随附示例）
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