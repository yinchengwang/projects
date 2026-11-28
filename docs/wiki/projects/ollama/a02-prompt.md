---
project: ollama
feature: prompt
title: 提示词与分词
page_type: feature
schema_version: 1
refs:
  - path: server/prompt.go
    symbols: [tokenizeFunc]
  - path: server/model_thinking.go
    symbols: [modelCaches]
---
## 一句话职责

把消息列表变成能塞进上下文窗口的提示词：渲染、超长时截断、并算准 token 数。

## 机制是什么

**这一层要解决一个很具体的问题：提示词可能太长。**

**模型有上下文窗口**（比如 8K、32K、128K token），**而用户可能送来一个更长的对话**。**这时必须裁剪**。

**裁剪不能随便裁**。**至少要保住三样东西**：

1. **最后一条消息**——**用户的当前问题，没它就没法回答**；
2. **系统消息**——**角色的设定与工具定义常常在这里**；
3. **对话的连贯性**——**前面的消息要按顺序保留，不能打乱**。

**第二个问题是「token 数怎么算」。** **渲染完的提示词是文本，但上下文限制是 token 数**——**必须 tokenize 一次才知道**。**而 tokenize 是一次远程调用**（走 llama-server，见 [d01](d01-llama-server.md)）。

**第三个问题是「多模态怎么算」。** **一张图片占多少 token？** **这取决于模型的 projector**——**但通用估算是「一张图约 768 token」**。

## 怎么实现的

**`server/prompt.go` 只有 167 行**，**但它是这一层全部逻辑的所在**。

**`tokenizeFunc` 是一个函数类型**：

```go
type tokenizeFunc func(context.Context, string) ([]int, error)
```

**「分词是一个可注入的函数」**——**这是这一层最重要的设计**。**因为分词必须问 llama-server（它才知道 tokenizer），**但**调度器不该被绑死在这个实现上**。

**「函数类型而非接口」在 Go 里表达「一个可替换的依赖」**——**与 ollama 调度器里的 `loadFn` / `newServerFn` 是同一手法**。

**`chatPrompt` 是主函数**，**签名里有一堆信息值得读**：

```go
func chatPrompt(ctx context.Context, m *Model, tokenize tokenizeFunc, opts *api.Options,
    msgs []api.Message, tools []api.Tool, think *api.ThinkValue, truncate bool) (prompt string, media []llm.MediaData, _ error)
```

- **`m *Model`**：**模型对象**（**要读它的 `ProjectorPaths` 判断是否多模态**）；
- **`tokenize tokenizeFunc`**：**注入的分词函数**；
- **`opts *api.Options`**：**运行选项**（**要读 `opts.NumCtx` 知道窗口多大**）；
- **`think *api.ThinkValue`**：**思考开关**（**影响渲染结果**）；
- **`truncate bool`**：**要不要截断**；
- **返回 `media []llm.MediaData`**：**多模态数据单独返回**——**因为它不走文本通道**。

**「渲染结果与媒体分开返回」是本组的关键结构**。**提示词是文本、媒体是二进制**，**两者在 llama-server 的协议里是不同的字段**。

**截断算法是「从前往后试」**：

```go
for i := 0; i <= lastMsgIdx; i++ {
    // Collect system messages from the portion we're about to skip
    system = make([]api.Message, 0)
    for j := range i {
        if msgs[j].Role == "system" {
            system = append(system, msgs[j])
        }
    }
    p, err := renderPrompt(m, append(system, msgs[i:]...), tools, think)
    ...
    s, err := tokenize(ctx, p)
    ...
    ctxLen := len(s)
    if m.ProjectorPaths != nil {
        for _, msg := range msgs[i:] {
            ctxLen += imageNumTokens * len(msg.Images)
        }
    }
    if ctxLen <= opts.NumCtx {
        currMsgIdx = i
        break
    }
```

**算法是「假设从第 i 条开始保留，逐个试，第一个装得下的就是答案」**。

**「系统消息要被单独收集并提到最前面」**是这段代码的精髓：

```go
system = make([]api.Message, 0)
for j := range i {
    if msgs[j].Role == "system" {
        system = append(system, msgs[j])
    }
}
p, err := renderPrompt(m, append(system, msgs[i:]...), tools, think)
```

**注意 `for j := range i`——只收集被丢弃部分里的系统消息**，**然后把它们接到保留部分前面**。

**「系统消息提到最前」的必要性**：**系统消息通常在对话开头**，**如果按原顺序保留，截断会把它们丢掉**——**而系统消息里往往有角色设定与工具定义**。**所以必须「捞出来、提到前面」**。

**这是一个很实际的工程细节**——**它保证了「无论对话多长，系统的设定都不丢」**。

**「图像 token 用固定值估算」并附带了一条 TODO**：

```go
// TODO: This is only a truncation heuristic; llama-server handles the
// actual image/media inputs. Replace this with projector/model-aware media
// token accounting so image history is neither over-packed nor over-trimmed.
// Clip images are represented as 768 tokens, each an embedding.
imageNumTokens := 768
```

**注释非常坦诚**：**「这只是个截断启发式，真正的图像/媒体输入由 llama-server 处理」**，**「应该换成感知 projector 与模型的媒体 token 计算，这样图像历史既不会装太满也不会裁太多」**。

**「768 token 是 CLIP 图的表示」**——**这是所有 CLIP 视觉塔的标准分辨率（336×336 切成 24×24 patch 再加 CLS）**。

**「TODO 承认这是启发式」是一个值得学习的做法**——**代码里明说「这里不精确」，比让人误以为精确要好**。

**「注释里还说明了为什么现在不能精确算」：真正的媒体 token 数只有 llama-server 知道**（**它才知道模型用了哪种 projector、图像被切成几块**）。**这与「跨进程架构下『谁拥有真相』」是同一主题**。

**`renderPrompt` 是「调用渲染器」**——**它把 `m`（模型）、消息、工具、think 值交给对应的 `Renderer`**（见 [e01](e01-renderers.md)）。

**`server/model_thinking.go` 里的 `modelCaches`** ——**「模型能否思考」的能力判断被缓存**——**因为它影响渲染结果，需要在每次渲染前查**。

## 关键取舍

**源码事实：** `server/prompt.go` 共 167 行；定义 `type tokenizeFunc func(context.Context, string) ([]int, error)`；`chatPrompt(ctx, m, tokenize, opts, msgs, tools, think, truncate) (prompt string, media []llm.MediaData, err error)`；内部用 `imageNumTokens := 768` 估算图像 token。

**源码事实：** `chatPrompt` 的 docstring 写「chatPrompt truncates any messages that exceed the context window of the model, making sure to always include 1) the latest message and 2) system messages」；截断循环中 `system` 从被丢弃部分收集系统消息，再 `append(system, msgs[i:]...)` 拼回。

**源码事实：** 注释写「This is only a truncation heuristic; llama-server handles the actual image/media inputs. Replace this with projector/model-aware media token accounting so image history is neither over-packed nor over-trimmed. Clip images are represented as 768 tokens, each an embedding.」

**源码事实：** `server/model_thinking.go` 引用 `modelCaches`。

**架构推论：** 「从前往后试第一个装得下的」是**「O(n) 次渲染 + O(n) 次分词」**的算法。**这在长对话里很贵**（每次试都要完整渲染 + 远程分词）。**更聪明的做法是「先估 token 数、缩小范围、再精确验证」**。**ollama 选了最简单正确的做法**——**代价是「长对话的截断开销随对话长度线性增长」**。

**架构推论：** 「系统消息提到最前」是**「有些内容的优先级与位置无关」**的体现。**这与数据库的「外键约束不受行顺序影响」是同一类语义**——**「顺序有语义时顺序重要；顺序无语义时顺序可重排」**。

**架构推论：** 「媒体 token 用固定值估算 + 显式 TODO」是**「知道不精确、并且把不精确的原因写清楚」的工程态度**。**比「假装精确」好，也比「干脆不做截断」好**。**「在注释里说明当前的近似及其原因」是这类启发式代码的标准写法**。

**架构推论：** 「渲染结果与媒体分开返回」是**「不同类型的数据走不同的通道」**。**llama-server 的协议里文本与媒体是不同的字段**——**如果混在一个结构里，传输层就要做类型分派**。

**架构推论：** 「分词作为注入的函数」是**「把『必须问别人』这件事表达成依赖」**。**这让调度器与提示词层解耦**——**也让它可测试**（**测试时注入一个假的分词器即可**）。

对 agent 工程最直接的价值有五条。其一，**「系统消息与工具定义不能因截断而丢失」**：agent 的长会话截断必须显式保住它们。其二，**「不同类型的数据走不同通道」**：agent 的文本与多模态要分开传。其三，**「分词作为注入依赖」**：agent 的提示词层不该绑死具体实现。其四，**「近似要写清原因与 TODO」**：agent 的估算逻辑要标注不确定性。其五，**「有些内容的优先级与位置无关」**：agent 的关键上下文该被提到固定位置而不是依赖顺序。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/prompt.go` | `tokenizeFunc` | 可注入的分词函数类型 |
| `server/prompt.go` | `chatPrompt` | 渲染 + 截断 + 算 token 的主函数 |
| `server/prompt.go` | `chatPrompt` 的 `imageNumTokens` | 图像 token 的固定估算值（768） |
| `server/prompt.go` | `renderPrompt` | 调用对应渲染器 |
| `server/model_thinking.go` | `modelCaches` | 「模型能否思考」的能力缓存 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：server/prompt.go](https://github.com/ollama/ollama/blob/main/server/prompt.go)
- [ollama 源码：server/model_thinking.go](https://github.com/ollama/ollama/blob/main/server/model_thinking.go)
- [CLIP 模型结构说明](https://github.com/openai/CLIP)

## 与主核 / AI 的关系

ollama 的提示词与分词层与主核（多模态数据库内核）在「**内容超限了怎么办**」这个问题上同构——**而两边对「超限」的处理方式恰好相反，这个对照很有价值**。

**「从前往后试第一个装得下的」在主核里有精确对应：PostgreSQL 的 `work_mem` 与排序溢出。** **PG 的排序算子在 `work_mem` 不够时会「溢写到磁盘」**——**它不是「截断」，而是「换一种更省的执行方式」**。**ollama 的截断是「真的扔掉一部分历史」**，**而 PG 的溢出是「换个地方放，结果不变」**。

**这个差别揭示了一个本质区分：「超限」有两种性质**：

- **「装不下但结果必须完整」**——**数据库的排序、哈希、聚合属于这一类**，**所以要溢出而不是截断**；
- **「装不下且历史可以被舍弃」**——**对话历史属于这一类**，**所以截断是合理的**。

**主核在多模态场景下也会遇到第二类问题**——**一条记录的多模态内容太大装不进一页**，**这时只能截断或外置**。**ollama 的做法（估算 + 截断 + 保住关键项）是主核该参考的**。

**「系统消息提到最前」在主核里有精确对应：PostgreSQL 的 `ORDER BY` 与索引。** **当一个查询要按某个列排序、而那个列上的索引不完整时，PG 会对未索引的部分做排序**——**「关键部分被特殊对待」**。**更贴近的对照是「部分索引（partial index）」**——**只索引满足特定条件的行**，**而那些行被特殊对待**。

**「不同类型的数据走不同通道」在主核里有教科书级对应：PostgreSQL 的 TOAST。** **大字段被外置到 TOAST 表，主表里只留一个指针**——**「大对象走专门的通道」**。**ollama 的「文本 + 媒体分开返回」是同一形态的协议版**。

**「分词作为注入的依赖」在主核里有精确对应：`TSTORE`（临时存储）。** **PG 的 `tuplestore` 是一个抽象接口**，**有内存实现与磁盘实现**——**「调用方只管往里放数据，不关心它落在哪」**。**这与 ollama 的「提示词层不关心 tokenize 具体怎么实现」是同一设计**。

**「近似要写清原因与 TODO」在主核里有非常值得学习的对照：PostgreSQL 的成本估算。** **PG 的 `estimate_rel_size` 是基于统计信息的估算**，**它明确知道自己不准**，**并且用 `rows_est` 与真实的 `rows` 的对比来持续校准**（`EXPLAIN ANALYZE` 的输出里能看到）。**「知道自己不准、并且提供校准手段」是估算代码的标准范式**。

**而有一处主核明显更严谨：「截断的语义要精确」。** **ollama 的截断是「丢掉最老的消息，但保住系统消息」**——**这是一个启发式**；**而主核的 `LIMIT` / `OFFSET` 是精确的语义**——**「前 N 行」有明确的定义与稳定的实现**。**主核的多模态截断如果要做到精确，得先定义「哪部分可以被丢」**。

**「渲染结果与媒体分开返回」在主核里对应「SPI 的参数数组与 `Datum`」。** **PG 的函数调用参数与返回值都是 `Datum` 数组**，**但大对象（varlena）有自己的存储形式**——**「同一种逻辑类型有不同的大小表示」**。

**「有些内容的优先级与位置无关」在主核里有一个更精确的对照：PostgreSQL 的 `PRIMARY KEY` 与物理顺序无关。** **表的物理顺序与逻辑主键完全无关**——**「顺序可重排但语义不变」**。**ollama 的「系统消息提到最前」是这条原则在对话历史上的应用**。

对 agent 工程最直接的价值有五条。其一，**「超限有两种性质」**：agent 要区分「必须完整的结果」与「可舍弃的历史」，**前者要外置、后者才截断**。其二，**「系统消息与工具定义不能因截断而丢失」**：agent 的长会话截断必须显式保住它们。其三，**「不同类型的数据走不同通道」**：agent 的文本与多模态要分开传。其四，**「分词作为注入依赖」**：agent 的提示词层不该绑死具体实现。其五，**「近似要写清原因与提供校准手段」**：agent 的估算逻辑要标注不确定性，并要有校准路径。
