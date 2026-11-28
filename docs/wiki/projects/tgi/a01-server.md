---
project: tgi
feature: server
title: 服务入口
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/server.py
    symbols: [TextGenerationService, serve, SignalHandler]
---
## 一句话职责

接住推理请求并流式返回结果：GRPC 为主、HTTP 为辅，一个进程内跑完整个推理。

## 机制是什么

**TGI 的服务层与 vllm / sglang 有个结构性差别：它是 GRPC 优先的。**

**「GRPC 优先」不是随便选的**——**TGI 最早的目标用户是「大规模部署的推理集群」**，**而 gRPC 的流式与 proto 定义更适合跨机器的标准化客户端**。

**第二个特点是「单进程跑完整个推理」**。**没有 router、没有独立的 worker 进程、没有连续批**——**一次请求进来，在同一个进程里完成「拼批 → 前向 → 采样 → 流式吐 → 结束」**。

**这听起来比现代引擎「落后」，但它有一个真实优势**：**延迟路径极短**。**没有跨进程通信、没有请求队列的排队延迟、没有批处理的等待**——**单请求的延迟就是纯计算时间**。

**第三个特点是「HTTP 是二等公民」**。**OpenAI 兼容接口是通过额外的 HTTP 服务器挂上去的**，**核心协议仍是 gRPC**。

**第四个特点值得注意：「模型与缓存是构造时注入的」**——**`TextGenerationService(model, cache, server_urls)`**。**这意味着「一个进程一个模型」**。

## 怎么实现的

**`TextGenerationService` 继承 `generate_pb2_grpc.TextGenerationServiceServicer`**——**它是由 proto 生成的 servicer 基类**。

**构造函数只有三个参数**：

```python
class TextGenerationService(generate_pb2_grpc.TextGenerationServiceServicer):
    def __init__(self, model: Model, cache: Cache, server_urls: List[str]):
        self.cache = cache
        self.model = model
        # Quantize is resolved during model loading
        self.quantize = model.quantize
        self.server_urls = server_urls
```

**「`self.quantize = model.quantize`」配一条注释「Quantize is resolved during model loading」**——**这说明「量化参数是模型加载时确定的，不是服务层的选择」**。**服务层只是把它透传给下游**。

**「`server_urls` 是「本进程在集群里的地址」」**——**它被传给模型层**，**因为 TP/PP 的 worker 之间要互相通信**（见 [b02](b02-dist.md)）。

**`SignalHandler` 是「优雅退出」的实现**：

```python
class SignalHandler:
    KEEP_PROCESSING = True

    def __init__(self):
        signal.signal(signal.SIGINT, self.exit_gracefully)
        signal.signal(signal.SIGTERM, self.exit_gracefully)

    def set_keep_processing(self, value: bool):
        self.KEEP_PROCESSING = value

    def exit_gracefully(self, signum, frame):
        print(f"Exiting gracefully: Signal {signum}")
        self.set_keep_processing(False)
```

**「收到 SIGINT / SIGTERM 后不立刻退出，而是把 `KEEP_PROCESSING` 置为 False」**——**这让在途的请求能跑完**。**这与 sglang 的「排空」是同一机制**（见 ollama 的 [b01](b01-scheduler.md)）。

**注意 `KEEP_PROCESSING` 是类变量而不是实例变量**——**因为信号处理器是全局注册的，一个进程只有一个**。

**「`ExceptionInterceptor`」是「异常拦截器」**——**GRPC 的服务端拦截器**，**把 Python 异常转成 gRPC 状态码**。

**「`UDSOpenTelemetryAioServerInterceptor`」是「追踪拦截器」**——**OpenTelemetry 的 GRPC 拦截器**，**自动给每个 RPC 打 span**。**「用拦截器做可观测性」是 GRPC 的标准做法**。

**「`VLM_BATCH_TYPES` 是一个集合，且导入可能失败」**：

```python
try:
    from text_generation_server.models.vlm_causal_lm import VlmCausalLMBatch
    ...
    VLM_BATCH_TYPES = {VlmCausalLMBatch, IdeficsCausalLMBatch, MllamaCausalLMBatch}
except (ImportError, NotImplementedError):
    # These imports can fail on CPU/Non flash.
    VLM_BATCH_TYPES = set()
```

**「注释说『这些导入在 CPU / 非 flash 环境下会失败』」**——**这说明 TGI 的多模态模型依赖 flash-attn 等可选依赖**。

**这个 `try/except` 的写法很重要**：**可选功能缺失时降级为「不支持」而不是「启动失败」**。**这与 llama.cpp 的「模型不支持某能力时用能力位表达」是同一思路**。

**「`set_max_prefill_tokens` 从 `utils.prefill_chunking` 导入」**——**服务层在启动时设置「单次 prefill 的最大 token 数」**（见 [b02](b02-dist.md) 与分块相关机制）。

**「`set_adapter_to_index` 从 `models.globals` 导入」**——**LoRA adapter 的索引映射是全局状态**。

## 关键取舍

**源码事实：** `server/text_generation_server/server.py` 共 325 行；`TextGenerationService(generate_pb2_grpc.TextGenerationServiceServicer)` 构造参数为 `(model, cache, server_urls)`；`self.quantize = model.quantize` 配注释「Quantize is resolved during model loading」；`SignalHandler` 处理 SIGINT/SIGTERM 并置 `KEEP_PROCESSING = False`；`ExceptionInterceptor` 与 `UDSOpenTelemetryAioServerInterceptor` 为 GRPC 拦截器。

**源码事实：** `VLM_BATCH_TYPES` 在 `try` 中导入 `VlmCausalLMBatch` / `IdeficsCausalLMBatch` / `MllamaCausalLMBatch`，`except (ImportError, NotImplementedError)` 时置为空集，注释「These imports can fail on CPU/Non flash.」；另导入 `set_max_prefill_tokens` 与 `set_adapter_to_index`。

**架构推论：** 「GRPC 优先」是**「目标用户决定协议」**的体现。**vllm / sglang 选 HTTP 是因为「OpenAI 兼容是硬需求」；TGI 选 gRPC 是因为「它诞生于大规模自建集群的场景」**。**这解释了为什么 TGI 的 OpenAI 兼容层是后加的**。

**架构推论：** 「单进程跑完推理」是**「延迟换吞吐」**的取舍。**没有连续批就没有高并发吞吐**，**但单请求延迟最优**。**这与 vllm 的连续批是相反的赌注**——**vllm 赌「吞吐更重要」，TGI 赌「延迟更重要且请求量不大」**。**在「大模型 API 服务」的今天，vllm 的赌注更主流；但在「自建集群、模型专用」的早期，TGI 的赌注更合理**。

**架构推论：** 「`try/except` 让可选功能优雅降级」是**「能力缺失不等于启动失败」**的纪律。**这与主核的「扩展不可用时跳过而不是崩溃」是同一原则**——**但主核用「扩展控制文件」表达，TGI 用「异常捕获」表达，后者更粗糙但更省事**。

**架构推论：** 「信号处理只置标志位」是**「优雅退出的正确形态」**。**信号处理器里做复杂操作是危险的**（**信号处理上下文受限、不能随便加锁**），**所以只置一个标志，由主循环去检查**。**这与主核的 postmaster 收到 SIGTERM 后「通知所有 backend 退出」是同一形态**。

**架构推论：** 「模型与缓存构造时注入」是**「一个进程一个模型」**的直接后果。**这让「换模型」等于「重启进程」**——**这是 vllm / sglang 的引擎级模型管理所不存在的问题**。

对 agent 工程最直接的价值有五条。其一，**「协议由目标用户决定」**：agent 的服务协议要看部署形态选。其二，**「延迟换吞吐」**：agent 若要单请求低延迟且并发不高，单进程够用。其三，**「可选功能缺失要降级而不是崩」**：agent 的可选依赖要 try/except 保护。其四，**「信号处理只置标志位」**：agent 的优雅退出要在主循环检查。其五，**「换模型等于重启」**：agent 若要热切换模型，得先有模型级管理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/server.py` | `TextGenerationService` | gRPC 服务实现（继承 proto 生成的 servicer） |
| `server/text_generation_server/server.py` | `TextGenerationService.__init__` | 注入模型、缓存与集群地址 |
| `server/text_generation_server/server.py` | `SignalHandler` | 优雅退出（只置 `KEEP_PROCESSING` 标志） |
| `server/text_generation_server/server.py` | `serve` | 服务启动入口 |
| `server/text_generation_server/server.py` | `VLM_BATCH_TYPES` | 多模态批类型集合（导入失败则降级为空） |
| `server/text_generation_server/server.py` | `ExceptionInterceptor` | 异常转 gRPC 状态码 |
| `server/text_generation_server/server.py` | `UDSOpenTelemetryAioServerInterceptor` | OpenTelemetry 追踪 |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/server.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/server.py)
- [TGI 文档：部署与配置](https://github.com/huggingface/text-generation-inference/blob/main/docs/source/basic_tutorials/launching.md)
- [gRPC Python 文档](https://grpc.io/docs/languages/python/)

## 与主核 / AI 的关系

TGI 的服务入口与主核（多模态数据库内核）的 **PostgreSQL 前端/后端协议**在「**接住客户端请求并把结果流式返回**」这件事上同构——**而且 TGI 是这几个推理项目里唯一「协议先行」的**，这让它与数据库的对照特别直接。

**「GRPC 优先 vs HTTP 优先」在主核里有精确对应：PostgreSQL 支持多种协议但以扩展查询协议为主。** **PG 的 frontend 解析完协议就把它变成内部的查询树**——**「协议多样、执行统一」**。**TGI 的 gRPC 与 HTTP 最终都变成同一个「模型前向 + 流式返回」**——**同一形态**。

**「一个进程一个模型」在主核里有精确对应：PostgreSQL 的一个 postmaster 服务多个数据库。** **PG 的 postmaster 里可以同时挂着多个 database，但每个 database 有自己的表空间与系统目录**；**TGI 的一个进程只服务一个模型**。**「服务单元的粒度」两边不同，但「每个服务单元的资源是独占的」一致**。

**「优雅退出只置标志位」在主核里对应 `postmaster` 的信号处理。** **PostgreSQL 的 `postmaster` 收到 SIGTERM 时会设置 `ShutdownFlag`**，**然后由各 backend 在检查点（如 `ProcSleep`）里看到它并退出**——**「信号处理器只置标志，退出逻辑在正常路径上」**。**TGI 的 `KEEP_PROCESSING` 是同一形态**。

**「异常拦截器把异常转成状态码」在主核里有教科书级对应。** **PostgreSQL 的 `elog` 机制把内部错误映射到 SQLSTATE 类别**（**`ERRCODE_...` 一大堆常量**）——**「内部异常要转成协议层的标准错误」**。**TGI 的 `ExceptionInterceptor` 是 gRPC 版的同一件事**。

**「OpenTelemetry 拦截器自动打 span」在主核里有精确对应：`pg_stat_activity` 与 `auto_explain`。** **PG 的 `auto_explain` 可以在语句执行时自动记录执行计划**——**「不用改业务代码就能获得观测」**。**TGI 的追踪拦截器是同一思路**。

**「可选功能导入失败则降级」在主核里对应「扩展的可用性检查」。** **PostgreSQL 在 `CREATE EXTENSION` 前会检查该扩展在当前平台是否可用**（**通过 `pg_available_extensions` 视图与控制文件**）——**「能力缺失时明确降级而不是启动失败」**。**TGI 用 `try/except` 更粗糙，但效果相同**。

**而有一处主核明显更成熟：「优雅退出要保证不丢数据」。** **PostgreSQL 的 smart shutdown 会等所有会话结束**，**而 fast shutdown 会终止活跃连接**——**「退出策略的语义是分级的」**。**TGI 的 `KEEP_PROCESSING` 只有一个布尔，没有分级**。

**「延迟换吞吐」在主核里对应「连接池大小与并发查询的权衡」。** **PG 的 `max_connections` 决定了并发上限**，**而每个连接一个 backend 进程**——**「PG 实际上是『延迟优先』的：每个连接独立，不排队」**。**这与 TGI 的单进程模型是同一气质**。

**「换模型等于重启」在主核里对应「PG 的 cluster 不能换数据目录」。** **要换一套数据就要起一个新的 postmaster**——**这与 TGI 的「一个进程一个模型」是同一种刚性**。**vllm / sglang 的引擎级模型管理恰恰是打破这种刚性的产物**。

对 agent 工程最直接的价值有五条。其一，**「协议由目标用户决定」**：agent 的服务协议要看部署形态选。其二，**「延迟换吞吐」**：agent 若要单请求低延迟且并发不高，单进程够用。其三，**「可选功能缺失要降级而不是崩」**：agent 的可选依赖要 try/except 保护。其四，**「信号处理只置标志位」**：agent 的优雅退出要在主循环检查。其五，**「退出策略要分级」**：agent 的服务重启要能区分「等在途请求跑完」与「立刻断」。
