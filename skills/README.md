# 技能目录（Skills）

把技能放进这个目录，Chat Studio 会自动发现并让模型按需加载。整个 `skills/` 跟着程序目录走，换机器时一起拷贝即可。

## 支持的结构

```
skills/
├── 示例-会议纪要/            ← 目录型（推荐）：文件夹名随意，靠 front matter 里的 name 识别
│   ├── SKILL.md              ← 必须有
│   └── references/example.md ← 附件，模型用 load_skill(name, file="references/example.md") 读
├── 某分类/某技能/SKILL.md    ← 允许中间夹一层分类目录，最多向下 3 层
└── 台账整理.md               ← 单文件技能：必须在 front matter 里写 name，否则跳过
```

`SKILL.md`（或 `skill.md`）开头的 YAML front matter 至少要给 `name` 和 `description`：

```markdown
---
name: 技能名（也是模型调用时用的名字）
description: 一句话说明「什么情况下用它」，越具体命中率越高
---

正文：步骤、模板、注意事项都写这里。
```

- `description` 是唯一会被注入系统提示的内容（每个技能一行，最多约 2000 字），所以**写清触发场景**比写长更重要。
- 正文只在模型调用 `load_skill` 时才读，写多长都不影响日常对话的开销（单次返回上限 11000 字，超出会标注已截断）。
- front matter 缺失时，目录型技能会退回「一级标题当名字 + 首段当描述」；本文件这类没有 `name` 的根目录 md 会被跳过，不会误当技能。
- 编码按 `utf-8-sig` 读，记事本存的带 BOM 文件也能认；但内容本身要是 UTF-8，GBK 存的中文会变乱码。
- 两个技能写了同一个 `name` 时，后加载的会自动带目录名后缀（如 `会议纪要（写作）`），两条都保留、都能点到。
- 附件清单只列文本文件（md / txt / json 等），图片、字体这类二进制不会列出来——加载器只读文本，列了也读不了。子技能自己的 `SKILL.md` 不算父技能的附件。
- 单文件技能没有附件，只能读它自己。
- 只读：加载器不写、不删、不执行技能里的任何脚本，脚本只能作为文本参考。

## 兼容性

豆包、Claude 导出的 skill 目录一般都能直接用（都是 `SKILL.md + front matter + references/`）。带 `allowed-tools`、`license` 之类额外字段不影响加载，会被忽略。