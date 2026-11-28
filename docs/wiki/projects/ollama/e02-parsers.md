---
project: ollama
feature: parsers
title: 输出解析器
page_type: feature
schema_version: 1
refs:
  - path: model/parsers/parsers.go
    symbols: [Parser, ParserRegistry, ParserConstructor, PassthroughParser]
  - path: model/parsers/deepseek3.go
    symbols: [DeepSeek3Parser, DeepSeek3ParserState, parseEvents]
---
## 一句话职责

把模型输出的流式文本解析成「正文 / 推理内容 / 工具调用」三部分——因为每个模型家族的输出格式都不一样。

## 机制是什么

**这是 sglang 那组「40 多个厂商方言」的对应物，但形态不同。**

**sglang 的做法是「每个厂商一个 `*_detector.py` + 一个手写名字列表 + 单元测试守着」**。

**ollama 的做法是「一个 `Parser` 接口 + 一个注册表 + 25 个实现」**。

**两者的差别在于「同一个厂商的不同变体要不要单独一个解析器」**：

**ollama 的注册表里能看到这个模式**——

```go
case "qwen3":
    p = &Qwen3Parser{hasThinkingSupport: false, defaultThinking: false}
case "qwen3-thinking":
    p = &Qwen3Parser{hasThinkingSupport: true, defaultThinking: true}
case "qwen3-vl-instruct":
    p = &Qwen3VLParser{hasThinkingSupport: false}
case "qwen3-vl-thinking":
    p = &Qwen3VLParser{hasThinkingSupport: true}
```

**「同一个结构体，靠不同的构造参数变成不同的解析器」**——**这比「每个变体写一个文件」精简得多**。**「带 thinking 与不带 thinking」的差异，往往只是「默认行为」与「能力位」不同**。

**第二个关键点是「解析器的四个能力」**——**它们决定了「同一个模型在不同配置下要用不同的解析器」**：

```go
type Parser interface {
    Init(tools []api.Tool, lastMessage *api.Message, thinkValue *api.ThinkValue) []api.Tool
    Add(s string, done bool) (content string, thinking string, calls []api.ToolCall, err error)
    PreservedTokens() []string
    ThinkingClose() []string
    HasToolSupport() bool
    HasThinkingSupport() bool
}
```

**`HasToolSupport` 与 `HasThinkingSupport` 是两个能力位**——**这与 llama.cpp 的 `get_can_shift`、lmdeploy 的 `get_caps` 是同一模式**。

**第三个关键点是 `Init` 的返回值**——**它返回「处理后的工具列表」**：

> Returns processed tools if the parser needs to modify them (e.g., **harmony renames them**)

**「harmony 会重命名工具」**——**这说明「工具名在协议层与模型层可能不一致，解析器负责对齐」**。**这是一个非常实际的考虑**：**GPT-OSS 的 harmony 格式对工具名有命名约束**，**所以要改**。

**第四个关键点是 `PreservedTokens`**：

> PreservedTokens returns parser grammar tokens that must remain visible in **llama-server detokenized output** for this parser to recognize boundaries.

**「返回解析器需要保持在 llama-server 反分词输出里可见的语法 token」**——**这是一个非常精细的机制**。

**问题在于：模型输出的是「特殊 token」而不是「文本」。** **llama-server 反分词时，如果一个特殊 token 不在「保留列表」里，就会被跳过或替换成空格**——**那么解析器就再也看不到边界了**。**所以解析器要声明「我的边界 token 必须留着」**。

**「反分词时哪些 token 要保留」是个真实的坑**——**这与 sglang 的 `parser_names.py` 里的问题完全不同，是更底层的一个细节**。

**第五个关键点是 `ThinkingClose`**：

> ThinkingClose returns the strings any of which ends the thinking the response begins with, or none when it starts in content. **Answered after Init**, which decides that from the think value, a prefill, and the parser's default.

**「什么时候回答」被显式写在注释里**——**「在 `Init` 之后才能回答」**。

**为什么？** **因为答案取决于三件事**：

1. **`thinkValue`**（用户是否要求思考）；
2. **prefill**（最后一条消息是不是 assistant 的半截输出）；
3. **解析器的默认值**。

**「这取决于 `Init` 的输入，所以只能在 `Init` 之后回答」**——**这是一个「依赖初始化状态的能力查询」**。

**这与 llama.cpp 的 `get_can_shift`（不依赖状态）不同**——**ollama 的 `ThinkingClose` 是「有状态的查询」**。

**第六个关键点是 `Add` 的 `done` 标志**：

> The done flag indicates if this is the last chunk (used for **draining accumulators**)

**「done 标志用来排空累加器」**——**流式解析里，很多工具调用的参数是分片到达的**，**要等流结束才能确定完整**。**「drain」这个词用得很准**。

**这与 sglang 的「流式增量解析」是同一类问题**，**但 ollama 把它显式做进了接口签名**——**而不是像 sglang 那样靠「解析器内部状态 + 特殊调用」**。

## 怎么实现的

**`ParserRegistry` 是注册表**：

```go
type ParserRegistry struct {
    constructors map[string]ParserConstructor
}

func (r *ParserRegistry) Register(name string, constructor ParserConstructor) {
    r.constructors[name] = constructor
}
```

**「注册表 + 构造函数」而不是「注册表 + 实例」**——**因为解析器是有状态的**（每个请求要一个独立实例）。**「注册的是工厂，不是对象」是「有状态组件注册」的标准做法**。

**`ParserForName(name)` 是「按名字取解析器」**——**但它先查注册表，查不到才走一大串 `switch`**：

```go
func ParserForName(name string) Parser {
    if parser, ok := registry.constructors[name]; ok {
        return parser()
    }
    var p Parser
    switch name {
    case "ripple":
        p = &RippleParser{}
    ...
```

**「注册表优先、内置 switch 兜底」是一个有意思的双轨设计**。**为什么要有 switch？** **因为内置解析器要「带特定构造参数」**（如 `&Qwen3Parser{hasThinkingSupport: false, defaultThinking: false}`），**而外部注册的解析器是零参数的工厂**。

**这是一个务实的妥协**：**核心解析器走 switch（有特殊配置），第三方走注册表（简单统一）**。

**`PassthroughParser` 是「直通解析器」**——**什么都不做，原样输出**。**它对应「模型没有特殊格式，用普通文本就行」**。

**`harmony.NewHarmonyMessageHandler()` 是个例外**——**它返回的不是本包的类型，而是 harmony 包的一个实现**。**「接口可以由不同包实现」——这正是接口存在的意义**。

**具体解析器的内部结构有共同的模式**。**看 DeepSeek 3 的**：

- **`DeepSeek3ParserState`**：**解析器的状态**；
- **`deepseekEvent`**：**事件类型**——**`deepseekEventThinkingContent` / `deepseekEventContent` / `deepseekEventToolCall`**；
- **`parseEvents`**：**把文本解析成事件序列**。

**「先解析成事件、再从事件派生内容」的中间层**——**这让「事件流」成为统一表示**。**同样的模式在 Cogito、Gemma4、GLM46、LFM2、Ministral、Olmo3、Qwen3、Qwen35 等多个解析器里重复出现**（它们的类型命名高度相似）。

**「事件流」这个中间层的好处是**：**「工具调用的参数在多个片段里陆续到达」可以在事件层累积**，**而「正文与思考内容的分离」在事件层就已经确定**。

**具体的文件清单显示了方言的多样性**（25 个非测试文件）：

`cogito` / `cohere` / `deepseek3` / `flint` / `functiongemma` / `gemma4` / `glimmer` / `glm46` / `glm47` / `glmocr` / `inkling2` / `laguna` / `lfm2` / `lfm3` / `lfm3audio` / `ministral` / `nemotron3nano` / `olmo3` / `olmo3_think` / `qwen3` / `qwen35` / `qwen3coder` / `qwen3vl` / `ripple`。

**注意 `glm47.go` 只有 22 行、`glmocr.go` 只有 17 行、`flint.go` 只有 34 行**——**它们是「复用别的解析器 + 改几个参数」的薄封装**。**这印证了「带参数复用同一结构体」的模式**。

## 关键取舍

**源码事实：** `model/parsers/parsers.go` 定义 `Parser` 接口（方法 `Init` / `Add` / `PreservedTokens` / `ThinkingClose` / `HasToolSupport` / `HasThinkingSupport`）、`ParserConstructor`、`ParserRegistry`（含 `Register`）、包级 `registry` 与 `Register`、`ParserForName`、`PassthroughParser`。

**源码事实：** `Init` 的注释写「Returns processed tools if the parser needs to modify them (e.g., harmony renames them)」；`PreservedTokens` 注释写「parser grammar tokens that must remain visible in llama-server detokenized output for this parser to recognize boundaries」；`ThinkingClose` 注释写「Answered after Init, which decides that from the think value, a prefill, and the parser's default」；`Add` 的 `done` 注释写「used for draining accumulators」。

**源码事实：** `ParserForName` 先查注册表，查不到才走内置 `switch`；内置分支为 `&Qwen3Parser{hasThinkingSupport: false, defaultThinking: false}` / `&Qwen3Parser{hasThinkingSupport: true, defaultThinking: true}` / `&Qwen3VLParser{hasThinkingSupport: false}` 等「同结构体不同参数」形式；`harmony` 分支返回 `harmony.NewHarmonyMessageHandler()`。

**源码事实：** `model/parsers/deepseek3.go` 定义 `DeepSeek3ParserState` / `DeepSeek3Parser` / `deepseekEvent` / `deepseekEventThinkingContent` / `deepseekEventContent` / `deepseekEventToolCall` 与函数 `parseEvents`；`glm47.go` 仅 22 行、`glmocr.go` 17 行、`flint.go` 34 行，均为薄封装。

**架构推论：** 「注册工厂而非实例」是**「有状态组件的正确注册方式」**。**如果注册实例，多个并发请求会共享同一份解析器状态——那是灾难性的**。**这与主核的「连接池里放的是连接工厂的结果、且每个连接独立」是同一原则**。

**架构推论：** 「注册表优先 + 内置 switch 兜底」是**「核心与扩展的双轨」**。**核心解析器需要特殊构造参数所以走 switch；第三方零参数所以走注册表**。**代价是「两套机制、查名字要查两处」**——**但避免了「为了统一而把特殊参数塞进注册表接口」**。

**架构推论：** 「`PreservedTokens` 解决的是「反分词会吃掉边界」」——**这是流式协议里极隐蔽的一类 bug**：**输出看起来正常，但解析器找不到边界，于是工具调用没被识别**。**「协议层要显式声明「哪些标记不许被中间层吃掉」是所有流式系统的必要机制**。

**架构推论：** 「`ThinkingClose` 依赖 `Init` 才能回答」揭示了**「能力查询分为『静态的』与『依赖状态的』两类」**。**静态的（能否工具调用、能否思考）可以在构造后立刻问；依赖状态的（本次的思考在哪里结束）必须等初始化完成**。**「把这两类混在一个接口里会让人误用」**。

**架构推论：** 「事件流作为中间层」是**「解析的两阶段化」**：**文本 → 事件 → 结构化输出**。**好处是「工具参数的片段累积」与「正文/思考分离」都能在事件层统一处理**。**主核的多模态输出解析也应照此分层**。

**架构推论：** 「薄封装复用同一结构体」是**「方言差异其实很小时不该复制文件」**的判断。**glm47 与 glmocr 只有十几行，说明「它们与既有解析器的差别只是名字与几个标志」**——**复制文件会让人误以为它们有独立逻辑**。

对 agent 工程最直接的价值有五条。其一，**「注册工厂而非实例」**：agent 的解析器插件必须每请求独立实例。其二，**「反分词要保留边界 token」**：agent 的流式协议要显式声明哪些标记不可被吃掉。其三，**「静态能力 vs 依赖状态的能力要分开」**：agent 的能力查询接口要注意时机。其四，**「事件流作中间层」**：agent 的流式解析应先出事件再派生结构。其五，**「薄封装复用同一结构体」**：agent 的方言差异小时不要复制文件。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `model/parsers/parsers.go` | `Parser` | 解析器接口（六个方法） |
| `model/parsers/parsers.go` | `ParserRegistry` | 解析器注册表 |
| `model/parsers/parsers.go` | `ParserConstructor` | 解析器工厂类型 |
| `model/parsers/parsers.go` | `ParserForName` | 按名字取解析器（注册表 + 内置 switch 双轨） |
| `model/parsers/parsers.go` | `PassthroughParser` | 直通解析器（无特殊格式时用） |
| `model/parsers/deepseek3.go` | `DeepSeek3Parser` | DeepSeek 3 解析器 |
| `model/parsers/deepseek3.go` | `DeepSeek3ParserState` | 解析器状态 |
| `model/parsers/deepseek3.go` | `parseEvents` | 文本 → 事件流 |
| `model/parsers/deepseek3.go` | `deepseekEventThinkingContent` / `_Content` / `_ToolCall` | 事件类型 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：model/parsers/parsers.go](https://github.com/ollama/ollama/blob/main/model/parsers/parsers.go)
- [ollama 源码：model/parsers/deepseek3.go](https://github.com/ollama/ollama/blob/main/model/parsers/deepseek3.go)
- [Harmony 格式（GPT-OSS）](https://github.com/ollama/ollama/tree/main/harmony)

## 与主核 / AI 的关系

ollama 的输出解析器与主核（多模态数据库内核）在「**把一段不可靠的字节流切成有语义的部分**」这个问题上同构——**但两边的关键差别是「输入是否可信」，这个差别决定了整套设计**。

**「解析不可信输入必须宽容」在主核里有一个精确的对照：PostgreSQL 的 `COPY` 与「非结构化数据导入」。** **PostgreSQL 解析 SQL 是严格的**——**语法错了就报错，因为用户会改**；**但 `COPY` 从 CSV 导入时是宽容的**——**列数不匹配会截断、类型不对会报错但能跳过某些行**。**「数据来源不同，解析策略不同」**。

**ollama 的输出解析器面对的是「模型生成的文本」——它比 CSV 更不可信**。**模型可能不闭合标记、可能嵌套错误、可能输出与训练分布不同的内容**。**所以 `Add` 返回 `err` 但解析器仍要尽力产出部分结果**。

**「事件流作为中间层」在主核里有非常有意思的对照：PostgreSQL 的 `COPY` 也用「行事件」的形式流过。** **更贴近的对照是「JSON 流的解析」**——**PostgreSQL 的 `jsonb` 解析也是「先扫成一个事件序列（token + 结构），再构造值」**。**「文本 → 事件 → 结构」是所有流式解析的标准三段式**。

**「`PreservedTokens` 解决「中间层吃掉边界」」在主核里对应「词法分析器要保留原始 token 文本」。** **PostgreSQL 的 `jsonb` 解析保留原始文本就是为了一致性检查与错误报告**；**ollama 的 `PreservedTokens` 是为「边界不能丢」**。**两者都是「中间表示转换时不能丢掉原始形态」**。

**「能力位（`HasToolSupport` / `HasThinkingSupport`）」在主核里有精确对应：PostgreSQL 的表访问方法能力位。** **`amcanparallel` / `amcaninclude` / `amgetbitmap` 等布尔位**——**「这个实现支持什么」是接口的一部分**。**这与 llama.cpp 的 `get_can_shift` 是同一模式**。

**「`ThinkingClose` 依赖 `Init`」在主核里对应「查询计划依赖参数」。** **PostgreSQL 的 prepared statement 有「generic plan」（不依赖具体参数）与「custom plan」（依赖参数）之分**——**「计划的行为取决于初始化时看到的东西」**。**ollama 的 `ThinkingClose` 是同一形态的轻量版**。

**「注册工厂而非实例」在主核里有精确对应：PostgreSQL 的索引 AM 注册与并发建索引。** **PG 的 `CREATE INDEX CONCURRENTLY` 会为每个并发事务创建独立的索引构建状态**——**「注册的是能力，每个使用者要独立实例」**。

**而有一处 ollama 明显更成熟：「方言差异很小时用薄封装而非复制文件」。** **PostgreSQL 的方言支持（pg_dump 的各种方言、FDW 的各种外部表）也踩过这个坑**——**方言太多时，要么复制代码，要么抽公共逻辑**。**ollama 的 `glm47.go`（22 行）与 `glmocr.go`（17 行）是「薄封装」的正确示范**。

**「同一厂商不同变体靠构造参数区分」在主核里对应「同一个索引类型支持不同的参数组合」。** **PostgreSQL 的 GIN 索引有 `fastupdate` / `gin_pending_list_limit` 等选项**——**「同一种能力，不同的配置」**。**这比「为每个选项组合写一个类型」灵活得多**。

对 agent 工程最直接的价值有五条。其一，**「注册工厂而非实例」**：agent 的解析器插件必须每请求独立实例。其二，**「反分词要保留边界 token」**：agent 的流式协议要显式声明哪些标记不可被吃掉。其三，**「静态能力 vs 依赖状态的能力要分开」**：agent 的能力查询接口要注意时机。其四，**「事件流作中间层」**：agent 的流式解析应先出事件再派生结构。其五，**「薄封装复用同一结构体」**：agent 的方言差异小时不要复制文件。
