---
project: ollama
feature: runner
title: Runner 生命周期
page_type: feature
schema_version: 1
refs:
  - path: llm/llama_server.go
    symbols: [llamaServerRunner, llamaServerLaunchConfig, ServerStatus]
  - path: llm/server.go
    symbols: [LlamaServer, LlamaServerConfig, NewLlamaServer]
---
## 一句话职责

管理一个 llama-server 子进程：从拉起、等它就绪、转发请求、到检测它崩掉并回收资源。

## 机制是什么

**「每个 runner 是一个独立的 llama-server 进程」**——**这是 ollama 最核心的资源隔离单位**。

**为什么用进程而不是线程或 goroutine？**

1. **GPU 上下文是独占的**——**一个 GPU 上下文只能被一个进程安全使用**；
2. **故障隔离**——**llama.cpp 段错误不会拖垮整个 ollama**；
3. **显存可控**——**进程退出时显存必然归还给驱动**（这比「Go 的 GC 何时回收显存」可靠得多）。

**第三条是最实际的理由**。**在 GPU 上，「显存什么时候还回来」是个真问题**——**用进程就由操作系统保证，用线程就得自己管**。

**runner 的生命周期有几个阶段**：

1. **构造**：**决定怎么起这个进程**（哪个 GPU、多少并行度、什么环境变量）；
2. **启动**：**fork/exec llama-server**；
3. **就绪等待**：**轮询或等待它能响应**；
4. **服务**：**接收请求并转发**；
5. **退出**：**进程结束，资源回收**。

**「就绪等待」这一环有个实际问题**：**llama-server 启动时要加载模型（几十秒到几分钟）**，**而调用方需要知道「什么时候可以发请求」**。

## 怎么实现的

**`LlamaServer` 是接口**（在 `llm/server.go`）：

```go
type LlamaServer interface {
    ModelPath() string
    Load(ctx context.Context, systemInfo ml.SystemInfo, gpus []ml.DeviceInfo, requireFull bool) ([]ml.DeviceID, error)
    Ping(ctx context.Context) error
    WaitUntilRunning(ctx context.Context) error
    Completion(ctx context.Context, req CompletionRequest, fn func(CompletionResponse)) error
    Chat(ctx context.Context, req ChatRequest, fn func(ChatResponse)) error
    ApplyChatTemplate(ctx context.Context, req ChatRequest) (string, error)
    Embedding(ctx context.Context, input string, media [][]byte) ([]float32, int, error)
    Tokenize(ctx context.Context, content string) ([]int, error)
    Detokenize(ctx context.Context, tokens []int) (string, error)
    ...
}
```

**接口的方法列表很能说明「llama-server 提供了什么能力」**：

- **`Load`**：**加载模型**——**返回用到的设备 ID**；
- **`Ping`**：**探活**；
- **`WaitUntilRunning`**：**等就绪**；
- **`Completion` / `Chat`**：**生成**——**注意它们接受一个回调 `fn func(CompletionResponse)`**，**这是流式的关键**；
- **`ApplyChatTemplate`**：**应用 chat 模板**——**llama.cpp 的模板能力被暴露成服务**；
- **`Embedding`**：**向量化**；
- **`Tokenize` / `Detokenize`**：**分词与反分词**。

**「`Tokenize` / `Detokenize` 是远程调用」值得注意**——**这意味着 ollama 知道「这个模型的 tokenizer 是什么」，但 tokenizer 实际跑在 llama-server 里**。

**「`ApplyChatTemplate` 是远程调用」更值得注意**——**这解决了渲染器的一个难题**：**渲染器要决定用不用 BOS、要不要加特殊标记**，**而这些细节 tokenizer 才知道**。**「让 tokenizer 自己回答」是跨进程架构下的必然选择**。

**`Completion` 接受回调而不是返回值**——**因为流式响应是「一系列事件」而不是「一个结果」**。

**`NewLlamaServer` 是构造函数**——**它接受 `LlamaServerConfig` 并返回实现**。

**`llamaServerRunner` 是具体实现**（在 `llm/llama_server.go`）——**它管着进程、HTTP 客户端、端口**。

**`llamaServerLaunchConfig` 是「启动配置」**——**「launch」这个词点明了它管的是「怎么把进程拉起来」**。

**`ServerStatus` 是「状态」**——**在 `llm/server.go` 与 `llm/llama_server.go` 两处都有定义**，**说明有「接口层的状态」与「实现层的状态」两套**。

**`ErrLoadRequiredFull` 是一个包级错误**：

```go
var ErrLoadRequiredFull = errors.New("unable to load full model on GPU")
```

**「无法把完整模型加载到 GPU」**——**这是一个具体且重要的失败场景**：**模型太大，显存装不下**。**用专门的错误类型（而不是字符串匹配）表达它，是让上层能「据此降级」的必要条件**。

**`filteredEnv` 是「过滤后的环境变量」**——**这是本组最值得注意的安全机制**：

```go
type filteredEnv []string

func (e filteredEnv) LogValue() slog.Value {
    var attrs []slog.Attr
    for _, env := range e {
        if key, value, ok := strings.Cut(env, "="); ok {
            if filteredEnvLogKey(key) {
                attrs = append(attrs, slog.String(key, filteredEnvLogValue(key, value)))
            }
        }
    }
    return slog.GroupValue(attrs...)
}
```

**三个机制叠在一起**：

1. **白名单**（`filteredEnvLogKey`）：**只记录 `CUDA_` / `ROCR_` / `ROCM_` / `HIP_` / `HSA_` / `GGML_` 前缀的，以及 `PATH` / `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH`**；
2. **脱敏**（`filteredEnvLogValue`）：**值里含 `API` / `KEY` / `TOKEN` / `SECRET` / `PASSWORD` / `PASS` / `CREDENTIAL` / `AUTH` 的，一律替换成 `[redacted]`**；
3. **`LogValue` 实现 `slog.LogValuer`**——**这让 `slog` 记录它时自动走这套过滤**。

**「实现 `slog.LogValuer` 接口」是 Go 1.21 之后的标准做法**——**它把「敏感信息过滤」嵌进了类型本身**，**而不是散落在每个日志调用点**。

**「脱敏靠值的关键词匹配」是一个务实的做法**——**它会误伤（比如某个无害的变量名里带 KEY）**，**但比不脱敏安全得多**。

## 关键取舍

**源码事实：** `llm/server.go`（299 行）定义 `LlamaServer` 接口（方法 `ModelPath` / `Load` / `Ping` / `WaitUntilRunning` / `Completion` / `Chat` / `ApplyChatTemplate` / `Embedding` / `Tokenize` / `Detokenize`）、`LlamaServerConfig`、`NewLlamaServer`、`ServerStatus`、`ServerStatusResponse`、`filteredEnv`。

**源码事实：** `filteredEnv` 实现 `slog.LogValuer` 的 `LogValue`；`filteredEnvLogKey` 白名单为 `CUDA_` / `ROCR_` / `ROCM_` / `HIP_` / `HSA_` / `GGML_` 前缀加 `PATH` / `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH`；`filteredEnvLogValue` 对含 `API` / `KEY` / `TOKEN` / `SECRET` / `PASSWORD` / `PASS` / `CREDENTIAL` / `AUTH` 的值返回 `[redacted]`。

**源码事实：** `llm/llama_server.go`（3107 行）定义 `llamaServerRunner` / `llamaServerLaunchConfig` / `ServerStatus`；包级 `var ErrLoadRequiredFull = errors.New("unable to load full model on GPU")`。

**架构推论：** 「用进程而非线程做 GPU 隔离」是**「把资源归还的责任交给操作系统」**的取舍。**进程退出时显存必然归还，线程退出时未必**——**这在 GPU 上是硬需求**。**这与主核的「backend 是独立进程」是同一理由**。

**架构推论：** 「`ApplyChatTemplate` 与 `Tokenize` 是远程调用」揭示了**「跨进程架构下，『谁拥有真相』要重新划分」**。**tokenizer 的真相在 llama-server 里**，**所以 ollama 必须问它**。**这与渲染器的 `LeadingBOS` 形成了一对——**一个问「要不要加」，一个说「加不加」**。

**架构推论：** 「生成接口接受回调」是**「流式是一等公民」的接口设计**。**如果接口返回单一结果，流式就得用 channel 或轮询另开一套**。**「用回调统一流式与非流式」是更简洁的做法**。

**架构推论：** 「专门的错误类型表达『装不下』」是**「让上层能据此降级」**的必要条件。**如果用字符串匹配，上层要么不可靠、要么要约定魔法字符串**。**这与主核的「`DB_E_*` 错误码体系」是同一纪律**。

**架构推论：** 「`LogValuer` 把脱敏嵌进类型」是**「安全机制要默认生效」**的典范。**如果脱敏靠每个调用点自觉，迟早有一处会漏**。**这与主核的「`latch_lock` / `latch_unlock` 必须成对」是同一类纪律**——**「把正确性约束从『调用者的自觉』变成『类型或接口的强制』」**。

**架构推论：** 「白名单 + 关键词脱敏」是**「日志的两级过滤」**。**白名单管「记什么」，关键词管「记的值能不能看」**。**这比「全记再脱敏」更安全，因为「漏掉一个有用的变量」比「多记一个无害变量」代价低**。

对 agent 工程最直接的价值有五条。其一，**「用进程做资源隔离」**：agent 的模型实例该用独立进程，**显存归还才可靠**。其二，**「跨进程时『谁拥有真相』要重划」**：agent 的分词、模板细节要问真正的持有者。其三，**「流式用回调统一」**：agent 的流式接口该用回调而非返回值。其四，**「专门的错误类型表达可降级的情况」**：agent 的「装不下」要有专门错误。其五，**「安全过滤嵌进类型」**：agent 的日志脱敏要靠实现 `LogValuer` 之类接口默认生效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `llm/server.go` | `LlamaServer` | runner 能力接口（十一个方法） |
| `llm/server.go` | `LlamaServerConfig` | runner 配置 |
| `llm/server.go` | `NewLlamaServer` | 构造 runner |
| `llm/server.go` | `ServerStatus` / `ServerStatusResponse` | runner 状态 |
| `llm/server.go` | `filteredEnv` | 日志用的过滤环境变量（实现 slog.LogValuer） |
| `llm/server.go` | `filteredEnvLogKey` | 环境变量白名单 |
| `llm/server.go` | `filteredEnvLogValue` | 敏感值脱敏 |
| `llm/llama_server.go` | `llamaServerRunner` | runner 实现 |
| `llm/llama_server.go` | `llamaServerLaunchConfig` | 进程启动配置 |
| `llm/llama_server.go` | `ErrLoadRequiredFull` | 「模型装不进显存」的错误 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：llm/server.go](https://github.com/ollama/ollama/blob/main/llm/server.go)
- [ollama 源码：llm/llama_server.go](https://github.com/ollama/ollama/blob/main/llm/llama_server.go)
- [Go 文档：slog.LogValuer](https://pkg.go.dev/log/slog#LogValuer)

## 与主核 / AI 的关系

ollama 的 runner 生命周期与主核（多模态数据库内核）的 **backend 进程生命周期** 在结构上几乎是同一件事——**「一个资源密集的子进程，由父进程管理它的生死」**。

**「用进程而非线程做 GPU 隔离」在主核里有精确对应。** **PostgreSQL 的 `postmaster` fork 出若干 backend 进程，每个 backend 有自己的共享内存段与信号处理**——**「进程是资源隔离的基本单位」**。**而 PG 的 `postmaster` 甚至用 `fork()` 而不是 `exec()`**——**因为 fork 保留了已加载的模型与共享内存映射**。

**「进程退出时资源必然归还」在主核里对应「backend 退出时共享内存段与锁必然释放」。** **PostgreSQL 的 backend 崩溃时，`postmaster` 通过 `waitpid` 感知到，然后清理该 backend 的资源**——**这与 ollama 的 `HasExited` 检测是同一机制**。**「让操作系统管资源回收」在两边都是明确的取舍**。

**「`ErrLoadRequiredFull` 让上层能降级」在主核里有精确对应：`ERROR_CODE_INSUFFICIENT_RESOURCES`。** **PostgreSQL 有专门的错误码表示「资源不足」**——**而 `out of memory` 与 `too many connections` 是不同的码**，**因为它们的处置方式不同**。**ollama 的 `ErrLoadRequiredFull` 是同一纪律**——**「能降级与不能降级的失败要用不同的类型表达」**。

**「`LogValuer` 把脱敏嵌进类型」在主核里有非常有意思的对照。** **PostgreSQL 有 `errhidecontext()`**——**「把某类错误信息从日志里隐藏」**；**还有 `log_min_messages` 与 `log_min_error_statement` 这样的配置**。**但 PG 的脱敏更多是「配置驱动」的，而 ollama 的 `LogValuer` 是「类型驱动」的**——**后者更可靠，因为不需要调用者自觉**。

**「白名单 + 关键词脱敏」在主核里对应 `log_parameter_max_length` 与参数日志。** **PostgreSQL 在 `log_statement = all` 时会记录 SQL，但会截断长参数**——**「记录但限制敏感内容」**。**ollama 的做法更严格：只记录白名单里的变量**。

**「跨进程架构下『谁拥有真相』要重划」在主核里有非常有意思的对照：PostgreSQL 的 `pg_stat_activity` 与 `pg_stat_statements`。** **「这个查询在跑什么」这个真相在 backend 进程里**——**所以 `pg_stat_activity` 要靠共享内存与 `pgstat` 结构来收集**。**ollama 的「tokenizer 的真相在 llama-server 里」是同一形态**——**但跨机器更麻烦，所以要用 RPC 问**。

**「生成接口接受回调」在主核里有精确对应：PostgreSQL 的 `PQsendQuery` 与异步查询。** **libpq 的异步接口用回调接收结果**——**「流式结果用回调逐条给」**。**ollama 的 `Completion(ctx, req, fn func(CompletionResponse))` 是同一形态**。

**而有一处主核明显更复杂：「进程的生命周期要能被恢复」。** **PostgreSQL 崩溃后重启，`postmaster.opts` 记录了启动参数，而共享内存里的状态位记录了「某个 backend 正在做什么」**——**这让清理能正确进行**。**ollama 的 runner 崩溃后，**「它持有的 GPU 上下文是否已经释放」需要靠进程退出保证**——**这更简单也更可靠**。

**「安全过滤靠类型而非配置」在主核里有一个反面教材值得记：** **PostgreSQL 的 `log_statement` 是全局配置**，**开了之后所有 SQL 都会记录**——**「敏感信息要靠每个调用点自觉过滤」在数据库里是靠不住的**。**ollama 的 `LogValuer` 是更好的做法**。

对 agent 工程最直接的价值有五条。其一，**「用进程做资源隔离」**：agent 的模型实例该用独立进程，显存归还才可靠。其二，**「跨进程时『谁拥有真相』要重划」**：agent 的分词、模板细节要问真正的持有者。其三，**「流式用回调统一」**：agent 的流式接口该用回调而非返回值。其四，**「专门的错误类型表达可降级的情况」**：agent 的「装不下」要有专门错误。其五，**「安全过滤嵌进类型」**：agent 的日志脱敏要靠实现 `LogValuer` 之类接口默认生效。
