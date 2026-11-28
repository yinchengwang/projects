---
project: ollama
feature: llama-server
title: llama-server 协议
page_type: feature
schema_version: 1
refs:
  - path: llm/llama_server.go
    symbols: [llamaServerCompletionRequest, llamaServerCompletionResponse, llamaServerChatRequest, llamaServerChatResponse]
  - path: llm/llama_server.go
    symbols: [llamaServerToolCallAccumulator, llamaServerTimings, llamaServerApplyTemplateResponse, Grammar]
---
## 一句话职责

与外部 llama-server 进程之间的一层适配：把 ollama 内部的请求结构翻译成 llama.cpp 的 HTTP 协议，再把它的响应翻译回来。

## 机制是什么

**ollama 最重要的架构决策是「不自己实现推理」**——**它把 llama.cpp 编译成一个独立的 `llama-server` 可执行文件**，**每个 runner 就是一个这个进程的实例**。

**这带来三个直接后果**：

1. **推理能力完全来自 llama.cpp**——**ollama 不需要维护 kernel、不需要跟进新模型架构**；
2. **进程边界清晰**——**一个模型一个进程（或几个并行进程），崩了不影响别人**；
3. **协议成为硬边界**——**ollama 与 llama.cpp 之间只有 HTTP 与 JSON**。

**第三个后果决定了本组这一页的全部内容**：**跨越进程边界时，很多在进程内可以「传对象」的东西必须改成「传数据」**。

**具体的转换难点**：

- **ollama 的 `api.Message` 有结构化的 `Images` / `ToolCalls`**——**llama-server 只认「提示词文本 + 多模态数据」**；
- **ollama 的工具调用在响应里是完整对象**——**llama-server 流式返回的是增量片段**；
- **ollama 的 usage 统计是它自己算的**——**llama-server 有自己的 timings**。

## 怎么实现的

**`llm/llama_server.go` 共 3107 行**。

**请求侧的类型**：

- **`llamaServerCompletionRequest`**：**发给 llama-server 的补全请求**；
- **`llamaServerMultimodalPrompt`**：**多模态提示的结构**；
- **`llamaServerApplyTemplateResponse`**：**「应用模板」的响应**——**这是 llama.cpp 的模板能力被暴露出来**；
- **`schemaGrammar`**：**结构化输出的语法约束**——**对应 llama.cpp 的 GBNF**。

**响应侧的类型**：

- **`llamaServerCompletionResponse`**：**补全响应**；
- **`llamaServerChatChoice`** / **`llamaServerChatResponse`**：**OpenAI 风格的 chat 响应**；
- **`llamaServerTokenProb`**：**token 的概率**（logprobs）；
- **`llamaServerTimings`**：**性能计时**——**`prompt_n` / `prompt_ms` / `eval_n` / `eval_ms` 等**。

**`llamaServerToolCallAccumulator` 是本组最值得注意的类型**——**它解决「流式工具调用参数分片到达」的问题**。

**流式返回工具调用时，参数是分片的**：

```
第 1 片：{"name": "get_weather", "arguments": "{\"city\""
第 2 片：                           ": \"北京\"}"}
```

**累积器要做的事**：

1. **按 index 归并**（多个工具调用交错到达）；
2. **拼接参数字符串**；
3. **最后解析成结构**。

**这与 sglang 的「流式增量解析」是同一类问题**——**但 ollama 把它做成了一个独立的、可复用的类型**。

**`memoryBuffer` / `memoryBufferKey` / `memoryParsingWriter` 是另一个有意思的机制**——**「流式解析用的缓冲」**。

**「`memoryParsingWriter`」这个命名说明它是一个 `io.Writer` 实现**——**它把「写进来的字节」变成「解析出来的对象」**。**这是「流式解析器 = 一个 Writer」的经典设计**。

**`tokenizerAddsBOS` 是一个函数**——**「这个 tokenizer 要不要加 BOS」**。**它与渲染器的 `LeadingBOS` 是同一件事的两端**：**渲染器说「要不要加」，llama-server 这边说「加不加」**。

**`completionPrompt` / `completionPromptForRequest` 是「构造发给 llama-server 的提示词」**——**注意有两个版本**（一个通用、一个按请求定制）。

**`requestDisablesShift` 揭示了一个 llama.cpp 的特性**——**「请求可以禁用 context shift」**。**这是「上下文滑动」的开关**（见 [e01](../llama.cpp/e01-memory-abstraction.md) 里 llama.cpp 的 `get_can_shift`）。

**`llamaServerMediaMarker` 是「媒体标记」**——**多模态数据的占位标记**。

**`httpClient` / `GetPort` / `Pid` / `HasExited` 是「进程管理」的部分**——**`HasExited` 让上层能检测到进程崩了**。

**`llamaServerLaunchConfig` 是「启动配置」**——**包含端口、GPU 选择、并行度等**（见 [b02](b02-runner.md)）。

**`llamaServerRunner` 是「runner 的实现」**——**它把「一个 llama-server 进程」包装成 ollama 内部可用的形式**。

## 关键取舍

**源码事实：** `llm/llama_server.go` 共 3107 行；类型含 `llamaServerCompletionRequest` / `llamaServerCompletionResponse` / `llamaServerChatRequest` / `llamaServerChatResponse` / `llamaServerChatChoice` / `llamaServerToolCallAccumulator` / `llamaServerTimings` / `llamaServerApplyTemplateResponse` / `llamaServerTokenProb` / `llamaServerMultimodalPrompt` / `schemaGrammar` / `memoryBuffer` / `memoryBufferKey` / `memoryParsingWriter` / `llamaServerLaunchConfig` / `llamaServerRunner` / `llamaServerMediaMarker`。

**源码事实：** 含函数 `tokenizerAddsBOS` / `completionPrompt` / `completionPromptForRequest` / `requestDisablesShift` / `GetPort` / `Pid` / `HasExited`；`llamaServerChatToolCall` 亦为类型之一。

**架构推论：** 「不自己实现推理」是**「把复杂度外包给一个更专注的项目」**的决策。**ollama 换来的是「推理能力永远追得上 llama.cpp」，代价是「多一层协议转换 + 多一个进程」**。**这与主核的「把某些重活交给外部库」是同一策略**。

**架构推论：** 「进程边界把「传对象」变成「传数据」」是**「分布式系统的基本代价」**。**进程内的 `api.Message.ToolCalls` 是一个 Go 结构，带指针；跨进程只能是 JSON**——**所以类型要成对定义（内部一套、线上一套）」**。**「每个边界都要有内外两套表示」是所有跨进程系统的必然**。

**架构推论：** 「工具调用累积器独立成类型」是**「把一个 tricky 的问题封装起来」**的典范。**流式参数拼接很容易写错**（**漏片、乱序、JSON 不完整**），**抽成一个有名字的、可测试的类型，比散落在 handler 里可靠得多**。**这与主核的「把复杂机制收敛到少数几个明确命名的结构」是同一纪律**。

**架构推论：** 「`memoryParsingWriter` = 流式解析器是 Writer」是**「把解析做成 IO 语义」**的优雅手法。**它让「解析」能被通用的 IO 组合起来（缓冲、限流、tee）**。

**架构推论：** 「`tokenizerAddsBOS` 与渲染器的 `LeadingBOS` 呼应」揭示了**「同一个语义在两端各有一份实现，靠约定保持一致」**。**这是一件危险的事**——**如果两边不一致，BOS 就会被加两次或都不加**。**「跨边界的约定必须有单一权威来源」是这类系统最容易出问题的地方**。

**架构推论：** 「`requestDisablesShift` 暴露了 llama.cpp 的能力」说明**「跨进程协议会顺带把对方的内部能力暴露出来」**。**这既是便利（能精细控制）也是负担（对方的实现变了协议就得变）**。

对 agent 工程最直接的价值有五条。其一，**「每个边界都要有内外两套表示」**：agent 的 RPC 边界要成对定义类型。其二，**「流式参数拼接要封装成独立类型」**：agent 的流式工具调用解析要有专门的结构。其三，**「流式解析器做成 Writer」**：agent 的流式解析能复用通用 IO 组合。其四，**「跨边界约定要有单一权威」**：agent 的 BOS、结束标记等约定不能两边各写一套。其五，**「不自己实现核心能力，把复杂度外包」**：agent 若能力聚焦在编排层，就该复用而非重造。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `llm/llama_server.go` | `llamaServerCompletionRequest` | 发给 llama-server 的补全请求 |
| `llm/llama_server.go` | `llamaServerCompletionResponse` | 补全响应 |
| `llm/llama_server.go` | `llamaServerChatRequest` / `llamaServerChatResponse` | OpenAI 风格 chat 请求与响应 |
| `llm/llama_server.go` | `llamaServerChatChoice` | chat 响应的一个候选 |
| `llm/llama_server.go` | `llamaServerToolCallAccumulator` | 流式工具调用参数的累积与归并 |
| `llm/llama_server.go` | `llamaServerTimings` | 性能计时（prompt/eval 数量与耗时） |
| `llm/llama_server.go` | `llamaServerApplyTemplateResponse` | 模板应用的响应 |
| `llm/llama_server.go` | `llamaServerTokenProb` | token 概率（logprobs） |
| `llm/llama_server.go` | `schemaGrammar` | 结构化输出的语法约束 |
| `llm/llama_server.go` | `memoryParsingWriter` / `memoryBuffer` | 流式解析缓冲 |
| `llm/llama_server.go` | `tokenizerAddsBOS` | 该 tokenizer 是否要加 BOS |
| `llm/llama_server.go` | `requestDisablesShift` | 请求级禁用上下文滑动 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：llm/llama_server.go](https://github.com/ollama/ollama/blob/main/llm/llama_server.go)
- [llama.cpp 的 server 实现](https://github.com/ggml-org/llama.cpp/tree/master/tools/server)
- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)

## 与主核 / AI 的关系

ollama 的 llama-server 协议层与主核（多模态数据库内核）的 **frontend/backend 协议层** 在「**跨进程边界的表示转换**」这个问题上完全同构——**而且两边都是「一种外部协议 + 若干内部表示」的结构**。

**「进程边界把传对象变成传数据」在主核里有最经典的对照：PostgreSQL 的行格式。** **一个 `HeapTuple` 是进程内的 C 结构（带指针、varlena 的长度编码在指针的低位），但它在共享内存里是「一段连续的字节」**——**跨进程（backend 与 backend 之间）传递行时，必须序列化成字节**。**这与 ollama 的「内部 `api.Message` 结构 vs 线上 JSON」是同一形态**。

**「每个边界都要有内外两套表示」在主核里体现得更彻底。** **PostgreSQL 有至少四套行表示**：

- **`HeapTuple`**：backend 内存里的形式；
- **`HeapTupleHeader` + 数据区**：共享内存里的形式；
- **`tupDesc`（元组描述符）**：描述「这个表的列是什么类型」；
- **`Datum`（PG_VALUE 数组）**：函数调用时的参数形式。

**每一套都是「同一种逻辑数据的不同物理表示」**。**ollama 的「内部结构 vs 线上 JSON」是它的简化版**。

**「工具调用累积器」在主核里有精确对应：PostgreSQL 的 `COPY` 与增量解析。** **更贴近的是「增量接收 JSON 并累积成完整对象」**——**PostgreSQL 的 `jsonb` 解析器是流式的，但 `json_populate_record` 之类要做「累积到完整再应用」**。**ollama 的 `llamaServerToolCallAccumulator` 就是「流式累积成完整调用」的专门结构**。

**「流式解析器做成 Writer」在主核里有非常有意思的对照：`pg_logical_emit` 与复制槽。** **PostgreSQL 的逻辑复制把变更编码成一种「可流式传输的格式」——而且它确实是 Writer 式的（`pg_logical_emit_message` 往槽里写字节）**。**「把结构化的东西编码成可流式传输的字节流」是复制与远程调用共用的技术**。

**「跨边界约定要有单一权威」在主核里对应「协议版本与编码的兼容性规则」。** **PostgreSQL 的协议版本（3.0）在握手时协商，编码（UTF8 / LATIN1）在连接参数里指定**——**这些约定必须在两端一致，否则就是乱码或解析错误**。**ollama 的 BOS 约定是同一类**——**「跨边界的隐含约定是最容易出错的地方」**。

**「不自己实现推理」在主核里对应「把某些能力交给扩展」。** **PostgreSQL 把索引类型交给 AM 框架、把类型交给类型系统、把外键交给 trigger**——**核心只提供框架**。**ollama 把推理交给 llama.cpp**——**核心只提供产品化的调度与分发**。**「核心小、能力强」是两者共同的产品哲学**。

**而有一处主核明显更严谨：「协议版本要能协商」。** **PostgreSQL 的握手包含协议版本号，双方可以协商出共同支持的最高版本**；**ollama 与 llama-server 之间是「同一版本一起发布」的**——**「版本一起发布」比「版本协商」简单，但代价是「升级必须原子」**。

**「`requestDisablesShift` 把对方的内部能力暴露出来」在主核里对应「PostgreSQL 把执行策略的旋钮暴露成 GUC」。** **`enable_seqscan` / `max_parallel_workers_per_gather` 都是「让用户精细控制执行策略」的旋钮**——**而它们的实现细节（内部有没有这种计划）是在内部决定的**。**ollama 的 `requestDisablesShift` 是同一形态**——**「把执行策略的旋钮透传到被调用的引擎」**。

对 agent 工程最直接的价值有五条。其一，**「每个边界都要有内外两套表示」**：agent 的 RPC 边界要成对定义类型。其二，**「流式参数拼接要封装成独立类型」**：agent 的流式工具调用解析要有专门的结构。其三，**「流式解析器做成 Writer」**：agent 的流式解析能复用通用 IO 组合。其四，**「跨边界约定要有单一权威」**：agent 的 BOS、结束标记等约定不能两边各写一套。其五，**「版本一起发布 vs 版本协商」**：agent 与其推理后端耦合时要选一种明确策略。
