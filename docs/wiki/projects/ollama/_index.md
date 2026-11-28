---
project: ollama
page_type: overview
display_name: Ollama
repo: https://github.com/ollama/ollama
license: MIT
language: Go
stars: 187816
stars_as_of: 2026-11-29
refs:
  - path: server/sched.go
    symbols: [Scheduler]
  - path: server/routes.go
    symbols: [GenerateHandler, ChatHandler]
  - path: llm/server.go
    symbols: [LlamaServer]
---
## 一句话职责

把大模型变成一个「装了就能用」的服务：管模型的下载与分层存储、按显存预算调度、启动推理进程、对外同时提供原生与 OpenAI 兼容接口。

## 机制是什么

**前五个项目都是「引擎」——llama.cpp 是 C++ 的，vllm / sglang / lmdeploy 是 Python 的。**

**ollama 是「产品化的模型分发与运行平台」**——**它的核心不是「怎么算」，而是「怎么把模型跑起来并且让人用起来方便」**。

**这个定位带来四个别处没有的机制**：

1. **llama-server 作为外部进程**（`llm/llama_server.go` 3107 行）——**ollama 不自己实现推理，而把 llama.cpp 编译成独立的 `llama-server` 跑**。**调度器通过 HTTP 与之通信**。**这是「进程隔离 + HTTP 边界」的架构，与 sglang 的多进程 + IPC 呼应但边界画在 HTTP 上**。
2. **模型与层的分离存储**（`server/images.go` 1888 行）——**模型是「manifest + 分层 blob」，相同层在多个模型间共享**。**这让「拉一个模型只下载差异部分」与「磁盘占用远小于模型大小之和」成为可能**。
3. **渲染器与解析器的分离**（`model/renderers/` 33 个 + `model/parsers/` 25 个）——**渲染器把请求变成提示词、解析器把输出变成结构**。**这是 llama.cpp 那套「对话模板」的工业化版本，而且按厂商拆分得更细**。
4. **自包含的模型创建**（`server/create.go` 1291 行）——**`ollama create` 可以从 GGUF、safetensors 甚至一张 Modelfile 里造出模型**。

**而「Go 语言 + 静态二进制 + 零依赖」是这一切的实现基础**——**ollama 要能在 Mac、Linux、Windows、树莓派上一条命令装上**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 服务入口与请求路由（2 篇）**、**B 调度与并发模型（2 篇）**、**C 模型注册表与分层存储（2 篇）**、**D llama-server 进程与协议（2 篇）**、**E 渲染器与解析器（2 篇）**。

*这个顺序不是随意的：A 决定「请求怎么进来」，B 决定「谁来干活」，C 决定「干活的原料从哪来」，D 决定「怎么跟引擎对话」，E 是提示词与输出的两侧。*

**A 组讲「入口」。** 路由表本身就是 ollama 产品面的说明书——*`/api/generate`、`/api/chat`、`/api/embed`、`/api/ps`、`/api/blobs/:digest`，加上 OpenAI 兼容的 `/v1/chat/completions`、`/v1/responses`、`/v1/responses/compact`、`/v1/audio/*`*。**`chatExecutionMode` 这个类型说明「同一个 chat 请求，不同模型可能有不同执行路径」**。提示词那一篇讲**「从前往后试第一个装得下的」截断算法**，*以及「系统消息要从被丢弃的部分里捞出来提到最前」这个精妙细节*，*还有图像 token 用 768 估算并配一条诚实 TODO*。

**B 组讲「调度」。** `Scheduler` 的四个通道（`pendingReqCh` / `finishedReqCh` / `expiredCh` / `unloadedCh`）构成骨架，*而 `loadFn` / `newServerFn` / `getGpuFn` / `getSystemInfoFn` 四个函数字段是「依赖注入」*——**打破包循环依赖 + 让调度逻辑可测**。*注释写清了「加载排他、推理并行」*，*`ByDurationAndName` 是按「运行时长 + 名字」的驱逐排序*。runner 那一篇讲**「用进程而非线程做 GPU 隔离」**（*因为进程退出时显存必然归还*），*以及 `filteredEnv` 实现 `slog.LogValuer` 把日志脱敏嵌进类型*。

**C 组讲「存储」。** `GetModel` / `Manifest` / `GetSHA256Digest` / `PruneLayers` 构成内容寻址的层模型——*「相同层在多个模型间共享」*，*而 `PruneLayers` 回收内容寻址必然产生的孤儿层*。模型创建那一篇讲*从 Modelfile（派生）、从 GGUF（登记）、从 safetensors（重活转换）三条路*，*以及「能力用位值编码」「子项签名支撑增量更新」「链结或复制做第二层去重」*。

**D 组讲「与引擎对话」。** `llamaServerCompletionRequest` / `llamaServerChatResponse` 是线上表示，*`llamaServerToolCallAccumulator` 解决「流式工具调用参数分片到达」*，*`memoryParsingWriter` 把流式解析做成 Writer 语义*，*`tokenizerAddsBOS` 与渲染器的 `LeadingBOS` 呼应*。二进制那一篇讲**「同名的辅助程序在六种平台布局里位置都不同」**如何被枚举、去重、*以及失败时返回候选列表*，*还有 GBNF 的闭合自动机检查（保证生成的语法不会导致无限生成）*。

**E 组讲「提示词与输出」。** `Renderer` 接口只有三个方法，*其中 `LeadingBOS()` 单独成方法是因为「算 token 数也要用 BOS」*；*`emitEmptyThinkOnNoThink` 揭示了「格式恒定比内容正确更重要」*。解析器那一篇讲*「注册工厂而非实例」*（*因为解析器有状态*）、*`PreservedTokens` 解决「反分词会吃掉边界」*、*`ThinkingClose` 依赖 `Init` 才能回答*、*以及「先解析成事件流再派生内容」的两阶段结构*。

**盘点范围**：`ollama/` 下 1179 个 Go 文件、约 40.7 万行（*`mlxrunner/` 约 9 万、`cmd/launch/` 约 5 万、`server/` 4.3 万、`model/parsers/` 2.3 万、`model/renderers/` 2.2 万*）。*`integration/`、`mlx/`、`app/` 的界面代码不建页。*

## 关键取舍

**ollama 最重要的取舍是「不自己实现推理」。** *把 llama.cpp 编译成外部进程，推理能力永远追得上上游*，*代价是多一层协议转换与多一个进程*。**这与主核的「把索引类型交给 AM 框架」是同一产品哲学：核心小、能力强**。

**第二个取舍是「进程边界而非线程边界」。** *GPU 上下文只能被一个进程安全使用；进程退出时显存必然归还给驱动，而线程退出时未必*。

**第三个取舍是「内容寻址的层模型」。** *拉一个模型只下差异部分、磁盘占用远小于模型大小之和*，*代价是「必然产生孤儿层，需要 GC」*。

**第四个取舍是「用 Go 代码写渲染器而不是用 Jinja 模板」。** *保持静态二进制、渲染快、类型安全*，*代价是「加一个新模型的渲染支持要发版」*。

**与主核（多模态数据库内核）的关系**：**两者在「逻辑位置到物理槽位的映射」「能力位代替类型判断」「跨进程时『谁拥有真相』要重划」「超限有两种性质（溢出 vs 截断）」「强约束到弱约束的降级」五个问题上给出同构的答案**，*但代价结构完全不同*。**数据库的批是「元组集合」且逐行流过算子，ollama 的批是「请求」且转发给外部进程**；**数据库用固定大小的共享内存池，ollama 用内容寻址的层文件**；**数据库的溢出写磁盘、ollama 的截断真扔历史**。

**与 AI 工程的关系**：**ollama 的六个机制对 agent 系统直接有用**。*其一，**「进程做资源隔离」**——*agent 的模型实例该用独立进程，显存归还才可靠*。*其二，**「内容寻址 + 共享」**——*agent 的技能包、提示词模板可跨实例共享，**这是成本结构里最大的单项**。*其三，**「系统消息与工具定义不能因截断而丢失」**——*agent 的长会话截断必须显式保住它们*。*其四，**「注册工厂而非实例」**——*agent 的解析器插件必须每请求独立实例*。*其五，**「安全过滤嵌进类型」**——*agent 的日志脱敏要靠实现 `LogValuer` 之类接口默认生效*。*其六，**「跨边界约定要有单一权威」**——*agent 的 BOS、结束标记等约定不能两边各写一套*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/routes.go` | `GenerateHandler` / `ChatHandler` | 生成与对话的 HTTP 入口 |
| `server/prompt.go` | `chatPrompt` | 渲染 + 截断 + token 计数 |
| `server/sched.go` | `Scheduler` | 请求排队与模型生命周期 |
| `server/images.go` | `GetModel` / `Manifest` | 模型解析与清单 |
| `server/create.go` | `CreateHandler` | 从 Modelfile / 文件创建模型 |
| `llm/server.go` | `LlamaServer` | runner 能力接口 |
| `llm/llama_server.go` | `llamaServerRunner` | llama-server 进程封装 |
| `llm/llama_binary.go` | `findLlamaCppBinary` | 定位 llama.cpp 可执行文件 |
| `model/renderers/renderer.go` | `Renderer` | 提示词渲染器接口 |
| `model/parsers/parsers.go` | `Parser` | 输出解析器接口 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 文档](https://github.com/ollama/ollama/blob/main/README.md)
- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [ollama 论文（arXiv:2405.03532）](https://arxiv.org/abs/2405.03532)

## 与主核 / AI 的关系

ollama 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但代价结构完全不同——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，逻辑位置到物理槽位的映射。** 数据库是「页号 → 页帧号」，ollama 是「模型名 → manifest → 层」。**两边都是「用稳定的逻辑标识指向会被复用的物理资源」**。

**其二，能力位代替类型判断。** 数据库的 `amcanparallel` / `amcaninclude`，ollama 的 `capabilitiesValue` 位值编码。**「能不能做某件事由实现回答，不由调用方猜」**。

**其三，跨进程时「谁拥有真相」要重划。** 数据库的 tokenizer 真相在 backend 里（靠共享内存 + `pgstat` 收集）；ollama 的 tokenizer 真相在 llama-server 里（**只能靠 RPC 问**）。**跨机器比跨进程更受限**。

**其四，超限有两种性质。** 数据库的排序溢出写磁盘（**结果必须完整**）；ollama 的对话截断真扔历史（**历史可舍弃**）。**主核的多模态记录太大时属于第二类**。

**其五，强约束到弱约束的降级。** 数据库的 `LIKE '%x'` 用不上索引、`IS NOT DISTINCT FROM` 用不了普通索引；ollama 的 JSON Schema 正则转 GBNF 只能近似。**两边都靠代价估算反映出降级**。

**但有一处代价结构差别值得点明：中间数据的驻留方式。** **PostgreSQL 的算子逐行流过，中间结果是一个元组；ollama 的推理完全在外部进程里，中间结果是那个进程的显存**——**这让「跨进程边界的表示转换」成为 ollama 的固有成本，而主核没有这一层**。

**另有一处差别在内存哲学：数据库用固定大小的共享内存池，ollama 用内容寻址的层文件。** **前者适合负载稳定的 OLTP，后者适合「模型大、磁盘宽、显存窄」的现实**。

**对 AI 工程，ollama 的六个机制直接可用。** 其一，**「进程做资源隔离」**——agent 的模型实例该用独立进程，显存归还才可靠。其二，**「内容寻址 + 共享」**——agent 的技能包、提示词模板可跨实例共享，这是成本结构里最大的单项。其三，**「系统消息与工具定义不能因截断而丢失」**——agent 的长会话截断必须显式保住它们。其四，**「注册工厂而非实例」**——agent 的解析器插件必须每请求独立实例。其五，**「安全过滤嵌进类型」**——agent 的日志脱敏要靠实现 `LogValuer` 之类接口默认生效。其六，**「跨边界约定要有单一权威」**——agent 的 BOS、结束标记等约定不能两边各写一套。
