---
project: ollama
feature: renderers
title: 提示词渲染器
page_type: feature
schema_version: 1
refs:
  - path: model/renderers/renderer.go
    symbols: [Renderer, Register, RenderWithRenderer, LeadingBOSForRenderer]
  - path: model/renderers/image_tags.go
    symbols: [renderContentWithImageTags]
---
## 一句话职责

把消息列表与工具定义渲染成模型能吃的提示词文本——并且处理「每个模型家族的格式都不一样」。

## 机制是什么

**这是 llama.cpp 那套「对话模板」的工业化版本，但形态完全不同。**

**llama.cpp 的做法是「用 Jinja 模板（来自模型仓库）渲染」**——**通用、灵活，但依赖模板引擎**。

**ollama 的做法是「用 Go 代码写死每个家族的渲染逻辑」**——**每家一个 `Renderer` 实现**。

**为什么不用 Jinja？** **三个现实理由**：

1. **ollama 要支持自己的模型格式**（`Modelfile` 里定义的模板语法与 Jinja 不同）；
2. **Go 代码可以被编译与优化**，**而 Jinja 需要额外的模板引擎依赖**（ollama 要保持「一个静态二进制」）；
3. **渲染器要处理多模态（图像标签、音频）、思考开关、工具格式**——**这些在 Jinja 里写起来很别扭，在 Go 里是普通代码**。

**渲染器要处理的四件事**：

1. **消息格式**：**每个家族的「角色标记」不同**（ChatML / Llama3 / Gemma / Mistral）；
2. **工具格式**：**有的用 JSON，有的用 XML，有的用特定标记**；
3. **思考开关**：**用户要不要 thinking，模板要相应变化**；
4. **多模态占位**：**图像/音频在文本里用什么标记占位**。

## 怎么实现的

**`Renderer` 接口只有三个方法**：

```go
type Renderer interface {
    Thinking() *model.Thinking
    Render(messages []api.Message, tools []api.Tool, think *api.ThinkValue) (string, error)
    LeadingBOS() string
}
```

**三个方法对应三件事**：

- **`Render`**：**主渲染**——**消息 + 工具 + think 值 → 提示词文本**；
- **`Thinking()`**：**返回这个渲染器的思考配置**（**模型默认是否思考**）；
- **`LeadingBOS()`**：**返回开头要不要加 BOS 标记**——**这是一个极其精细的细节**。

**「`LeadingBOS` 单独成一个方法」值得展开**。**BOS（beginning of sequence）是 tokenizer 的特殊 token**——**有些模型要求提示词以 BOS 开头，有些不要**。**如果多加了，模型看到的 token 序列就与训练时不同，效果会变差**。

**为什么它要单独成为接口方法而不是 `Render` 内部处理？** **因为调用方有时需要「知道要不要加 BOS」而不实际渲染**——**比如算 token 数的时候**。

**「注册表 + 内置 switch」的双轨结构与解析器完全一致**：

```go
func RenderWithRenderer(name string, msgs []api.Message, tools []api.Tool, think *api.ThinkValue) (string, error) {
    renderer := rendererForName(name)
    if renderer == nil {
        return "", fmt.Errorf("unknown renderer %q", name)
    }
    return renderer.Render(msgs, tools, think)
}
```

**「找不到就报 `unknown renderer %q`」**——**错误信息带上了名字**。

**内置 switch 的分支形态与解析器一样是「同结构体不同参数」**：

```go
case "qwen3-vl-instruct":
    renderer := &Qwen3VLRenderer{isThinking: false, useImgTags: RenderImgTags}
    return renderer
case "qwen3-vl-thinking":
    renderer := &Qwen3VLRenderer{isThinking: true, useImgTags: RenderImgTags}
    return renderer
case "qwen3.5", "tev1":
    renderer := &Qwen35Renderer{isThinking: true, emitEmptyThinkOnNoThink: true, useImgTags: RenderImgTags}
    return renderer
```

**「`isThinking` 决定这个变体默认是否输出思考段」**——**这解释了为什么同一个厂商要分 `-instruct` 与 `-thinking` 两个渲染器名**。

**「`emitEmptyThinkOnNoThink`」是一个很有意思的标志**——**「用户不要思考时，也要输出一个空的思考段」**。

**为什么需要这个？** **因为模型是在「有思考段」这个格式上训练的**——**如果推理时突然少了思考段，模型会困惑**。**「格式恒定比内容正确更重要」是这类模型的现实约束**。

**`RenderImgTags` 是一个全局标志**：

```go
// RenderImgTags is a global flag that tells renderers to use [img] tags
// for images. This is set by the Ollama server package on init, or left as
// false for other environments where renderers are used
var RenderImgTags bool
```

**「一个全局布尔开关」**——**注释说明了理由**：「由 Ollama server 包在初始化时设置，或者在其他使用渲染器的环境里保持 false」。

**「全局变量做配置」在 Go 里通常是要避免的**（难测试、隐式依赖），**但这里被接受了**——**理由是「它是所有渲染器共享的、且在进程初始化时就定下来的」**。

**「用 `[img]` 标签而不是别的形式」**——**这是一个兼容性妥协**：**不同的模型对图像占位符的期待不同**，**有些模型训练时用的是 `[img]`**。

**`renderContentWithImageTags`（在 `image_tags.go`）是「用图像标签渲染内容」的辅助函数**。

**渲染器目录有 33 个文件**——**包括 `audio.go`（音频）、`gemma4_audio.go`（Gemma4 音频）、`image_tags.go`（图像标签）**。

**这说明「多模态渲染」与「文本渲染」是分开的文件**——**因为图像与音频的占位逻辑差异很大**。

## 关键取舍

**源码事实：** `Renderer` 接口方法为 `Thinking() *model.Thinking` / `Render(messages, tools, think) (string, error)` / `LeadingBOS() string`；`RendererConstructor` 与 `RendererRegistry`（`renderers map[string]RendererConstructor`）；`Register` / `RenderWithRenderer` / `LeadingBOSForRenderer` / `rendererForName`。

**源码事实：** `RenderImgTags` 是包级全局 bool，注释写「a global flag that tells renderers to use [img] tags for images. This is set by the Ollama server package on init, or left as false for other environments where renderers are used」。

**源码事实：** 内置 switch 含 `&Qwen3VLRenderer{isThinking: false, useImgTags: RenderImgTags}` 与 `&Qwen3VLRenderer{isThinking: true, useImgTags: RenderImgTags}`（同结构体不同参数）、`&Qwen35Renderer{isThinking: true, emitEmptyThinkOnNoThink: true, useImgTags: RenderImgTags}`；`model/renderers/` 共 33 个文件，含 `audio.go` / `gemma4_audio.go` / `image_tags.go`。

**架构推论：** 「用 Go 代码而非模板引擎渲染」是**「编译期固化 vs 运行时解释」的取舍**。**Jinja 的优势是「不改代码就能支持新模型」，劣势是「依赖模板引擎 + 渲染慢 + 难以做类型检查」**。**ollama 选了前者——**代价是「加一个新模型的渲染支持要发版」**。

**架构推论：** 「`emitEmptyThinkOnNoThink`」揭示了**「格式恒定有时比内容正确更重要」**这条经验规律。**模型对输入格式的敏感性远高于人类**——**人类觉得「没有思考段」很正常，模型会觉得「格式变了」**。

**架构推论：** 「`LeadingBOS` 独立成方法」说明**「有些决策要被多个调用方共享」**。**渲染一次要用 BOS，算一次 token 数也要用 BOS**——**如果 BOS 藏在 `Render` 里，调用方就没法算准 token 数**。

**架构推论：** 「全局 `RenderImgTags`」是一个**「有意识的例外」**。**Go 的惯例是不用全局可变状态**，**但「这个开关在进程生命周期内不变、且所有渲染器都要用」让它成为合理的例外**。

**架构推论：** 「渲染器与解析器成对存在」是**「输入侧与输出侧对称」**的设计。**同一个厂商通常既需要特殊的提示词格式，也需要特殊的输出格式**——**`renderers/qwen3.go` 与 `parsers/qwen3.go` 是一对**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `model/renderers/renderer.go` | `Renderer` | 渲染器接口（三个方法） |
| `model/renderers/renderer.go` | `RendererRegistry` / `RendererConstructor` | 渲染器注册表与工厂 |
| `model/renderers/renderer.go` | `Register` | 注册渲染器 |
| `model/renderers/renderer.go` | `RenderWithRenderer` | 按名渲染（找不到即报错） |
| `model/renderers/renderer.go` | `LeadingBOSForRenderer` | 查该渲染器是否要加 BOS |
| `model/renderers/renderer.go` | `RenderImgTags` | 图像占位用 [img] 标签的全局开关 |
| `model/renderers/image_tags.go` | `renderContentWithImageTags` | 用图像标签渲染内容 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：model/renderers/renderer.go](https://github.com/ollama/ollama/blob/main/model/renderers/renderer.go)
- [ollama 文档：Modelfile 与模板](https://github.com/ollama/ollama/blob/main/docs/modelfile.md)
- [llama.cpp 的对话模板实现](https://github.com/ggml-org/llama.cpp/blob/master/common/chat.cpp)

## 与主核 / AI 的关系

ollama 的提示词渲染器与主核（多模态数据库内核）在「**同一份结构化输入要按目标形态渲染**」这个问题上同构——**主核的多模态数据也必须按目标模态的格式渲染**。

**「渲染器按目标形态分化」在主核里有精确对应：PostgreSQL 的输出格式。** **`COPY ... TO` 有 CSV / TSV / BINARY / JSON 四种格式**，**每种格式对 NULL、特殊字符、日期的表示方式都不同**——**这正是「同一个逻辑数据，按目标形态渲染」的四种实现**。

**「`LeadingBOS` 独立成方法」在主核里对应「输出的编码细节要能被单独查询」。** **PostgreSQL 的 `COPY TO` 有 `ENCODING` / `DELIMITER` / `NULL` / `FORCE_QUOTE` 等选项，**每一个都影响输出但不是输出本身**——**它们被单独暴露为选项而不是藏在转换函数里**。

**「格式恒定比内容正确更重要」在主核里有一个精确的对应：PostgreSQL 的 CSV 引号规则。** **CSV 的规范说「字段里含逗号时要加引号」，但「什么时候加引号」各家实现不同**——**这导致「同一个 CSV 文件在不同实现下解析结果不同」**。**PostgreSQL 的做法是严格按规范**：**「格式必须确定，不能『差不多就行』」**。

**ollama 的 `emitEmptyThinkOnNoThink` 是同一原则在模型侧的体现**——**「模型看到的格式必须与训练时一致，哪怕内容是空的」**。**这与主核的「宁可报错也不能产出格式不合规的 CSV」是同一种严格性**。

**「用代码而非模板引擎」在主核里对应「SQL 是语言不是配置」。** **PostgreSQL 坚持 SQL 是标准语言而不是可配置的模板**——**代价是「不能靠改配置支持新方言」，收益是「行为可预测、可被形式化分析」**。**ollama 不用 Jinja 是同一取向**。

**「多模态占位按模型训练格式来」在主核里有非常有意思的对照：PostgreSQL 的 `bytea` 输出格式。** **同一个二进制值，输出成 hex 形式还是转义格式，取决于客户端的期望**——**PostgreSQL 内部存的是同一种东西，输出时才决定形态**。**这与「同一段内容按不同模型的训练格式渲染」完全同构**。

**「渲染器与解析器成对」在主核里对应「编码与解码成对」。** **PostgreSQL 的 `client_encoding` 同时影响「输入怎么解释」与「输出怎么编码」**——**两侧必须一致**。**ollama 的 renderers/parsers 成对是同一纪律**。

**而有一处 ollama 明显更简单：「渲染只产生文本，不产生结构化的中间表示」。** **PostgreSQL 的 `COPY TO JSON` 会产出真正的 JSON 值（带类型），而 ollama 的渲染只拼字符串**——**这意味着「渲染后的结果不能再被程序化地检查」**。**「渲染成文本」简单直接，代价是失去了「渲染结果可验证」的能力**。

对 agent 工程最直接的价值有五条。其一，**「渲染器与解析器成对」**：agent 接一个新模型时要同时改提示词与输出解析。其二，**「格式恒定比内容正确更重要」**：agent 的思考段开关要保证格式不突变。其三，**「可被多方查询的决策要提取」**：agent 的 BOS 之类决策该独立可查。其四，**「多模态占位按模型训练格式来」**：agent 的图像占位符要匹配模型预期。其五，**「同一份数据按目标形态渲染」**：agent 的多后端输出格式差异要用同一套抽象收敛。
