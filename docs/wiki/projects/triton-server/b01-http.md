---
project: triton-server
feature: http
title: HTTP 前端
page_type: feature
schema_version: 1
refs:
  - path: src/http_server.h
    symbols: [HTTPServer, HTTPAPIServer, InferRequestClass, AllocPayload, TritonOutput, RequestReleasePayload]
  - path: src/http_server.cc
    symbols: [HTTPAPIServer, InferRequestClass]
---
## 一句话职责

接住 HTTP 推理请求，把它翻译成核心的 C API 调用，再把结果以 JSON、二进制或共享内存三种形态之一返回。

## 机制是什么

**Triton 的 HTTP 前端是一个「协议适配器」**——**它自己不推理**，**只做「HTTP 语义 → 核心 API 语义」的翻译**。

**但这层翻译要做的事比想象中多**，**因为 Triton 支持三种输出形态**：

1. **JSON**：**普通请求用**，**输出嵌在 JSON 里**；
2. **BINARY**：**输出是张量数据**，**直接以二进制流返回**；
3. **SHM**：**输出放在共享内存里**，**HTTP 响应只带一个「句柄」**，**客户端自己去共享内存读**。

**第三种是 Triton 独有的**，**它解决的问题是「大输出」**：**如果模型输出一个 100MB 的张量，**走 HTTP 响应体传输很慢，**而走共享内存就几乎零拷贝**。

**第二个要点是「请求释放要显式管理」**——**`RequestReleasePayload` 与 `AllocPayload` 的存在说明「输出的缓冲区归谁释放」是个真实问题**。

**第三个要点是「有『受限功能』的概念」**——**`RestrictedFeatures` 说明某些 API 可以被禁止**。

## 怎么实现的

**`HTTPAPIServer::Create` 的参数列表就是这份设计的摘要**：

```cpp
static TRITONSERVER_Error* Create(
    const std::shared_ptr<TRITONSERVER_Server>& server,
    triton::server::TraceManager* trace_manager,
    const std::shared_ptr<SharedMemoryManager>& smb_manager,
    const int32_t port, const bool reuse_port, const std::string& address,
    const std::string& header_forward_pattern, const int thread_cnt,
    const size_t max_input_size, const RestrictedFeatures& restricted_apis,
    std::unique_ptr<HTTPServer>* http_server);
```

**十一个参数里，五个是「安全与限制」相关的**：

- **`reuse_port`**：**是否允许 SO_REUSEPORT**；
- **`address`**：**绑定地址**（**默认只听 127.0.0.1 还是 0.0.0.0，是个安全决定**）；
- **`header_forward_pattern`**：**哪些 HTTP 头要转发给后端**；
- **`max_input_size`**：**请求体大小上限**；
- **`restricted_apis`**：**哪些 API 被禁用**。

**「`max_input_size` 是必填参数而不是配置」**——**请求体大小限制是防 DoS 的第一道防线**。

**「`restricted_apis` 是结构化参数而不是布尔开关」**——**因为限制的粒度是「每个 API 一个标记」**。

**`AllocPayload` 是「分配回调的载荷」**——**它携带了「输出要放到哪」的完整信息**：

```cpp
struct AllocPayload {
    struct OutputInfo {
      enum Kind { JSON, BINARY, SHM };

      Kind kind_;
      void* base_;
      uint64_t byte_size_;
      TRITONSERVER_MemoryType memory_type_;
      int64_t device_id_;
      uint32_t class_cnt_;
      evbuffer* evbuffer_;
      char* cuda_ipc_handle_;
```

**九个字段覆盖了「输出放在哪、什么类型、多大、在哪个设备上」**。

**「`cuda_ipc_handle_`」值得注意**——**这是 CUDA 的 IPC 句柄**，**用于跨进程共享 GPU 显存**。**「输出可以直接放在另一个进程能访问的 GPU 显存里」**——**这是 Triton 共享内存机制的高阶形态**。

**「`evbuffer_` 是 libevent 的 buffer」**——**HTTP 响应体的缓冲**，**且在析构时 `evbuffer_free`**。

**「`Kind` 枚举有三种」**——**JSON / BINARY / SHM**。

**`InferRequestClass` 与 `GenerateRequestClass` 是「两个请求类型」**——**`Inference`（给模型喂输入拿输出）与 `Generate`（文本生成）**。**这与 OpenAI 的 `/v1/completions` 与 `/v1/chat/completions` 是同一区分**。

**`TritonOutput` 是「输出描述」**——**说明输出张量的名字、形状、类型、数据指针**。

**`RequestReleasePayload` 是「请求释放载荷」**——**请求结束时归还缓冲区**。

**`HTTPServer` 是基类**——**它还派生 `HTTPMetricsServer`（Prometheus 指标端点）**。

**`MappingSchema` 与 `HttpTextMapCarrier` 是「追踪相关」**——**把 HTTP 头映射到追踪上下文**。

## 关键取舍

**源码事实：** `src/http_server.h` 定义 `class HTTPAPIServer : public HTTPServer`（两个 `Create` 重载）、`struct AllocPayload`（内含 `struct OutputInfo`，`enum Kind { JSON, BINARY, SHM }`，字段 `kind_` / `base_` / `byte_size_` / `memory_type_` / `device_id_` / `class_cnt_` / `evbuffer_` / `cuda_ipc_handle_`，析构时 `evbuffer_free`）、`struct OutputInfo`、`struct TritonOutput`、`struct RequestReleasePayload`、`class InferRequestClass`、`class GenerateRequestClass`、`class HTTPMetricsServer`、`class MappingSchema`、`class HttpTextMapCarrier`。

**源码事实：** `HTTPAPIServer::Create` 参数含 `port` / `reuse_port` / `address` / `header_forward_pattern` / `thread_cnt` / `max_input_size` / `RestrictedFeatures& restricted_apis` / `SharedMemoryManager& smb_manager` / `TraceManager* trace_manager`。

**架构推论：** 「三种输出形态」是**「输出大小决定传输方式」**的通用规律。**Triton 把它做成了显式的枚举，而不是「自动决定」**——**「让客户端明确声明想要什么」**。

**架构推论：** 「共享内存输出解决大输出传输」是**「零拷贝跨进程数据交换」的经典方案**。**这与主核的「共享内存里的 buffer pool」是同一技术**——**「数据留在产生它的地方，别的进程通过句柄来取」**。

**架构推论：** 「`max_input_size` 是构造参数而非可选项」是**「安全边界要在最外层、不可绕过」**的纪律。**如果它是可选项，**某个部署就可能忘了设**，**而 DoS 防护不能依赖用户记得配**。

**架构推论：** 「`restricted_apis` 用结构化参数而非布尔开关」是**「限制的粒度要能扩展」**。**一个布尔只能表达「开/关」，而「哪些 API 被禁」需要一张表**。

**架构推论：** 「显式释放载荷」是**「跨进程缓冲区的所有权必须明确」**。**谁分配的谁释放，跨进程尤其不能含糊**——**这与主核的「公开 API 的内存归属要写清楚」是同一纪律**。

**架构推论：** 「`cuda_ipc_handle_` 支持跨进程共享 GPU 显存」是**「把零拷贝做到硬件级」**。**这比「共享 CPU 内存」更进一步**——**避免了「GPU 显存 → CPU 内存 → 对方 GPU 显存」的两次拷贝**。

**而有一处主核明显更成熟：「协议层的错误分类」。** **Triton 的 HTTP 层把核心的 `TRITONSERVER_Error` 转成 HTTP 状态码**，**但错误分类的粒度取决于核心的错误码体系**；**PG 的 SQLSTATE 有五大类、**每类对应不同的客户端行为**（**「事务已失败，要回滚」vs「语法错误，改了重试」**）。**「错误分类决定客户端能不能自动恢复」**。

对 agent 工程最直接的价值有五条。其一，**「输出形态由客户端显式声明」**：agent 的大输出要走零拷贝路径而非 JSON。其二，**「安全边界在最外层不可绕过」**：agent 的请求体上限不能是可选项。其三，**「限制粒度要能扩展」**：agent 的功能开关要用表而非布尔。其四，**「跨进程缓冲区的所有权必须明确」**：agent 的共享内存要有明确的释放协议。其五，**「错误分类决定客户端能否自动恢复」**：agent 的错误码要能区分「重试有用」与「改了才有用的」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/http_server.h` | `HTTPAPIServer` | HTTP API 服务（`Create` 两重载） |
| `src/http_server.h` | `AllocPayload` | 分配回调载荷（输出落点信息） |
| `src/http_server.h` | `AllocPayload::OutputInfo` | 输出信息（JSON / BINARY / SHM 三态） |
| `src/http_server.h` | `AllocPayload::OutputInfo::cuda_ipc_handle_` | 跨进程共享 GPU 显存的句柄 |
| `src/http_server.h` | `InferRequestClass` | 推理请求类型 |
| `src/http_server.h` | `GenerateRequestClass` | 生成请求类型 |
| `src/http_server.h` | `TritonOutput` | 输出张量描述 |
| `src/http_server.h` | `RequestReleasePayload` | 请求释放载荷 |
| `src/http_server.h` | `HTTPServer` / `HTTPMetricsServer` | 基类与指标端点 |
| `src/http_server.cc` | `HTTPAPIServer` | 实现 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/http_server.h](https://github.com/triton-inference-server/server/blob/main/src/http_server.h)
- [Triton 文档：HTTP API](https://github.com/triton-inference-server/server/blob/main/docs/protocol/extension_http_api.md)
- [CUDA IPC 文档](https://docs.nvidia.com/cuda/cuda-c-programming-guide/index.html#cuda-ipc)

## 与主核 / AI 的关系

Triton 的 HTTP 前端与主核（多模态数据库内核）的**协议层**在「**把外部协议的请求翻译成内部调用，并把结果按合适的形态送回去**」这件事上同构——**而 Triton 的「三种输出形态」恰好照出了主核多模态场景的一个真实难题**。

**「JSON / BINARY / SHM 三态输出」在主核里有极其精确的对应：PostgreSQL 的 `COPY TO` 的四种格式。** **PG 的 `COPY TO CSV / BINARY / JSON` 与 `COPY TO PROGRAM`**——**同一次查询的结果，可以是「文本」「紧凑二进制」「结构化 JSON」「管道给外部程序」**。**Triton 的三种形态是同一思想**——**「输出形态由传输效率与消费方式决定，不由查询语义决定」**。

**而 SHM 形态在主核里有一个绝妙的对应：PostgreSQL 的 `COPY ... TO PROGRAM` 与大对象外置。** **PG 遇到大结果集时，客户端可以用 `cursor` 分批取**（**这本质上是「不把大结果一次性塞进网络缓冲」**）；**Triton 的 SHM 输出是「把大结果留在服务端，客户端自己去取」**。**两条路解决同一个问题**——**「大结果不该在协议层来回搬」**。

**「共享内存输出」在主核里有教科书级对应：`shm_open` 与 PG 的 `dsm`（dynamic shared memory）。** **PG 13 引入的并行查询用的 `dsm` 就是一块跨进程共享内存**，**worker 通过它传 hash 表**。**Triton 的 `SharedMemoryManager` 是同一形态**——**「进程间传大块的正确方式」**。

**「`cuda_ipc_handle_` 支持跨进程共享 GPU 显存」在主核里有一个技术上的类比：PG 的 `shmem` 与 `mmap` 的区别。** **`shmem` 是「多个进程映射同一个文件到各自的地址空间」，而 `cuda_ipc_handle` 是「多个进程映射同一块 GPU 显存」**——**原理完全一样，只是对象从「文件」换成了「显存」**。

**「显式释放载荷」在主核里有精确对应：PostgreSQL 的 `AllocatedBuffer` 与 `palloc` 的所有权。** **PG 里 `palloc` 的内存由当前内存上下文管理，**`pfree` 可以提前释放**，**但谁分配的谁负责这件事必须清楚**。**Triton 的 `RequestReleasePayload` 把这个「释放时机」显式化了**。

**「`max_input_size` 是构造参数而非可选项」在主核里有精确对应：PostgreSQL 的 `max_connections` 与 `client_connection_check_interval`。** **更贴近的是 PG 的 `shared_buffers` 之外的「单条语句长度限制」**——**PG 没有直接的「请求体大小」概念**，**但它的 `max_stack_depth` 与 `MaxAllocSize` 是同一类「不可绕过的硬限制」**。

**「`restricted_apis` 用结构化参数」在主核里有精确对应：PostgreSQL 的 `pg_hba.conf` 的规则列表。** **PG 不是用「一个开关 + 一个白名单」**，**而是「一串有序的规则，每条规则有类型、数据库、用户、地址、方法」**。**Triton 的 `RestrictedFeatures` 是同一形态的简化版**。

**「错误分类决定客户端能否自动恢复」在主核里有教科书级对应：PostgreSQL 的 SQLSTATE 五大类。** **PG 把错误分成 `08`（连接异常）、`22`（数据异常）、`23`（完整性约束）、`25`（事务状态非法）、`40`（事务回滚）**——**「`40xxx` 意味着『这个事务已经废了，必须回滚后再重试』，而 `22xxx` 意味着『改对了再试』」**。**Triton 的 HTTP 层把核心错误转成状态码，但错误分类的粒度取决于核心**。

**这里给主核一个直接启示**：**「多模态推理的失败要让 agent 知道该怎么办」**——**「显存不足（换个更小的模型）」与「输入格式错（改了重试）」与「后端崩溃（换个后端）」**是三种完全不同的处置，**必须能被区分**。

**而有一处主核明显更强：「协议错误要能区分『这次请求错了』与『连接废了」」。** **PG 的 `08xxx` 专门表示连接层问题**，**客户端据此决定是否重连**；**Triton 的 HTTP 层是请求级的，连接问题由 HTTP 栈处理**——**这两者职责划分不同，但主核的 agent 客户端在长连接上会遇到同样的问题**。

对 agent 工程最直接的价值有五条。其一，**「输出形态由客户端显式声明」**：agent 的大输出要走零拷贝路径而非 JSON。其二，**「安全边界在最外层不可绕过」**：agent 的请求体上限不能是可选项。其三，**「跨进程大块数据走共享内存」**：agent 的多进程协作要设计共享内存路径。其四，**「错误分类决定客户端能否自动恢复」**：agent 的错误码要区分「重试有用」与「改了才有用」与「换个后端有用」。其五，**「限制粒度要能扩展」**：agent 的功能开关要用表而非布尔。
