---
project: triton-server
feature: simple-server
title: 简单服务模式
page_type: feature
schema_version: 1
refs:
  - path: src/simple.cc
    symbols: [Create, TRITONSERVER_ServerOptions]
  - path: src/multi_server.cc
    symbols: [Create, TRITONSERVER_ServerOptions]
---
## 一句话职责

用最少的东西跑通一次推理：一个模型目录、一个请求、拿到结果——作为理解 Triton 全部机制的教科书。

## 机制是什么

**`simple.cc`（1017 行）不是一个「简化版服务器」，而是一个「完整的示例程序」**——**它演示了如何用 Triton 的 C API 从零搭一个推理服务**。

**它演示了五件事**：

1. **创建服务器选项与实例**；
2. **注册输出缓冲区分配回调**（`ResponseAlloc`）；
3. **注册释放回调**（`ResponseRelease` / `InferRequestRelease`）；
4. **构造推理请求**（`InferRequestRelease` / `GenerateInputData`）；
5. **发请求、收结果、释放**。

**「为什么要有这样一个文件？」** **因为 Triton 的核心是「库 + 后端」，**而库怎么用**只能通过示例展示**。

**`multi_server.cc`（1011 行）是它的多模型版本**——**差别在于「多模型 + 异步」**。

**第二个要点是「回调式 API」**——**Triton 的 C API 全是回调风格**：

- **`ResponseAlloc`**：**核心要输出缓冲区时回调用户**；
- **`ResponseRelease`**：**缓冲区用完时回调用户**；
- **`InferRequestRelease`**：**请求用完时回调用户**；
- **`InferResponseComplete`**：**推理完成时回调用户**。

**「为什么是回调而不是返回值？」** **因为输出缓冲区的大小与位置在请求发出时是不知道的**——**它取决于模型输出的形状，而形状要等推理完才知道**（**或者在模型配置里声明，但仍然要按实际分配**）。

**这与 HTTP 的「先算后发」不同**——**回调让核心在知道结果的那一刻就能准备好缓冲区**。

## 怎么实现的

**`ResponseAlloc` 的注释把机制讲得很清楚**：

> When triton needs a buffer to hold an output tensor, it will ask us to provide the buffer. In this way we can have any buffer

**「核心向用户要缓冲区」**——**这就是「提供者模式（provider pattern）」**。

**分配逻辑里有一段有意思的注释**：

> Initially attempt to make the actual memory type and id that we allocate be the same as preferred memory type
> Use CPU memory if the requested memory type is unknown
> If 'byte_size' is zero just return 'buffer' == nullptr, we don't

**三条规则**：

1. **「尽量按请求的内存类型分配」**（**GPU 就给 GPU 内存**）；
2. **「未知类型就用 CPU 内存」**（**兜底**）；
3. **「大小为零就返回空指针」**（**不分配**）。

**「`ResponseAlloc` 里 `switch` 语句多」**——**因为要按 `TRITONSERVER_MEMORY_TYPE_CPU` / `_CPU_PINNED` / `_GPU` 分别处理**。

**`ResponseRelease` 也有对应的 `switch`**——**「释放也要按类型来」**。

**关于拷贝有一段诚实的注释**：

> We make a copy of the data here... which we could avoid for performance reasons but ok for this simple example.

**「这里做了一次拷贝……出于性能原因其实可以避免，但对这个简单示例来说没关系」**——**示例代码里明说「这不够快，但示例就这样」**，**这比假装高性能要好**。

**「就绪判定」的注释揭示了平台的语义**：

> appear "ready" until all models are loaded and ready to receive
> that all models are also ready. But as an example we also wait for a specific model to become available.

**「服务『看起来就绪』的条件是所有模型都就绪」**——**这与启动参数里的 `strict_readiness_{true}` 呼应**（见 [a01](a01-cli.md)）。

**`ParseModelMetadata` 是「解析模型元数据」**——**注释说「先把表示模型元数据的 JSON 字符串解析出来」**。

**`GenerateInputData` 是「构造输入数据」**，**`CompareResult` 是「比较结果」**（**示例里用来验证正确性**）。

**`main` 里的循环结构是「反复发请求、收结果」**——**多个 `while` 嵌套**。

**`multi_server.cc` 的对应物是 `TRITONSERVER_ServerOptionsSetModelControlMode` + `TRITONSERVER_ServerOptionsSetModelRepositoryPath`**——**多模型模式需要指定模型仓库与控制模式**。

## 关键取舍

**源码事实：** `src/simple.cc`（1017 行）与 `src/multi_server.cc`（1011 行）均含 `Create` 与 `TRITONSERVER_ServerOptions`；`simple.cc` 含 `ResponseAlloc` / `ResponseRelease` / `InferRequestRelease` / `InferResponseComplete` / `ParseModelMetadata` / `GenerateInputData` / `CompareResult` / `Usage`；注释含「When triton needs a buffer to hold an output tensor, it will ask us to provide the buffer. In this way we can have any buffer」「Initially attempt to make the actual memory type and id that we allocate be the same as preferred memory type」「Use CPU memory if the requested memory type is unknown」「If 'byte_size' is zero just return 'buffer' == nullptr」「We make a copy of the data here... which we could avoid for performance reasons but ok for this simple example.」「appear "ready" until all models are loaded and ready to receive」「Parse the JSON string that represents the model metadata into the」。

**架构推论：** 「示例代码诚实承认低效」是**「教学材料与生产代码应分开，但要说清差距」**的纪律。**这比「示例看起来很高效但其实是假的」好得多**。

**架构推论：** 「回调式缓冲区分配」是**「输出形状在请求时未知」**的直接后果。**这与数据库的「`SELECT` 的结果大小事先不知道」是同一类问题**——**PG 的做法是「执行时逐行产出」**，**Triton 的做法是「执行后回调用户分配」**。

**架构推论：** 「内存类型按请求分配、未知时兜底 CPU」是**「类型系统要处理『不确定』」**。**这与主核的多模态「某些模态可能没有对应硬件加速」是同一类问题**。

**架构推论：** 「就绪的条件是所有模型都就绪」是**「平台级就绪语义」**。**单模型服务只需看自己**，**多模型平台必须定义聚合语义**。**这与 Kubernetes 的 readiness probe 的聚合逻辑是同一类问题**。

**而有一处主核明显更成熟：「缓冲区所有权要能自动回收」。** **Triton 的示例里要用户自己写 `ResponseRelease` 与 `InferRequestRelease` 两个回调**——**漏掉任何一个就是内存泄漏**。**PostgreSQL 的 `palloc` 在内存上下文里，事务结束自动释放**——**「自动回收」优于「靠回调纪律」**。

**这个对照对 agent 很有价值**：**agent 的工具调用如果用「回调分配资源」的风格，同样会面临「用户忘记释放」的问题**。

对 agent 工程最直接的价值有五条。其一，**「回调式分配 vs 自动回收」**：agent 的资源 API 要考虑自动回收而非只靠回调纪律。其二，**「内存类型按请求分配、未知时兜底」**：agent 的加速后端要能优雅降级到 CPU。其三，**「就绪语义要定义聚合规则」**：agent 多模型服务要明确就绪条件。其四，**「示例代码要诚实承认低效」**：agent 的示例与文档要标注性能差距。其五，**「输出来源由用户决定」**：agent 的推理结果缓冲要允许调用方指定位置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/simple.cc` | `Create` | 服务器创建入口 |
| `src/simple.cc` | `ResponseAlloc` | 输出缓冲区分配回调（按内存类型分派） |
| `src/simple.cc` | `ResponseRelease` | 输出缓冲区释放回调 |
| `src/simple.cc` | `InferRequestRelease` | 请求释放回调 |
| `src/simple.cc` | `InferResponseComplete` | 推理完成回调 |
| `src/simple.cc` | `ParseModelMetadata` | 解析模型元数据 JSON |
| `src/simple.cc` | `GenerateInputData` | 构造输入数据 |
| `src/simple.cc` | `CompareResult` | 结果比较（示例里的校验） |
| `src/multi_server.cc` | `Create` | 多模型模式的创建入口 |
| `src/multi_server.cc` | `TRITONSERVER_ServerOptions` | 多模型的服务选项 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/simple.cc](https://github.com/triton-inference-server/server/blob/main/src/simple.cc)
- [Triton 文档：模型仓库](https://github.com/triton-inference-server/server/blob/main/docs/model_repository.md)
- [Triton 文档：性能调优](https://github.com/triton-inference-server/server/blob/main/docs/user_guide/performance.md)

## 与主核 / AI 的关系

Triton 的简单服务模式与主核（多模态数据库内核）的**执行器与结果产出机制**在「**输出缓冲区由谁分配、谁释放」**这个问题上同构——**而这个对照照出了主核在这块的一个明显优势**。

**「回调式缓冲区分配」在主核里有精确对应：PostgreSQL 的 `DestReceiver` 与 `Tuplestore`。** **PG 的执行器把结果交给一个「接收者」**（**`DestReceiver` 抽象**）——**顺序扫描交给 `tuplestore`（物化到内存或磁盘），索引扫描交给 `DestReceiver`（直接写给客户端）**。**这与 Triton 的「核心向用户要缓冲区」是同一形态**。

**「输出形状在请求时未知」在主核里有教科书级对应。** **PG 的 `SELECT` 在执行前不知道结果行数**，**所以用游标 / `FETCH` / `tuplestore` 三种方式应对**——**「先算后发」「分批取」「先物化」**。**Triton 选择的是「先算、再回调分配、再发」**。

**「内存类型按请求分配、未知时兜底 CPU」在主核里有一个非常有意思的对照：PostgreSQL 的 `TABLESPACE` 与 `temp_buffers`。** **PG 的临时表可以放在不同的表空间（不同的存储介质）**，**而选错了位置会报错**。**Triton 的兜底策略更宽松**（**「拿不到 GPU 内存就用 CPU」**）——**这在推理场景是合理的**（**降级比失败好**），**但在数据库场景通常不可接受**（**「临时表放错盘会拖垮性能」**）。

**这个对照点出一个重要规律：「降级策略要按场景定」。** **数据库宁可报错也不降级，**因为**「数据放错地方」的代价是隐性的**；**推理服务可以降级，**因为**「慢一点」的代价是显性的**。

**「就绪语义要定义聚合规则」在主核里有极其精确的对应：PostgreSQL 的 hot standby 与同步复制状态。** **PG 的 `pg_is_in_recovery()` 与「同步复制是否有 standby 跟上」**，**都是「多个实例的聚合就绪语义」**。**Triton 的「所有模型都就绪才算就绪」是同一类**。

**而有一处主核明显更强：「缓冲区所有权能自动回收」。** **PG 的 `palloc` 在当前内存上下文里分配，**`pfree` 可提前释放，**而上下文销毁（事务结束、语句结束）时自动回收所有**。**这意味着「用户不写释放代码，也不会泄漏」**。

**Triton 的示例要求用户实现 `ResponseRelease` 与 `InferRequestRelease` 两个回调**——**漏掉就是泄漏**。

**这个对照对 agent 系统的启示非常直接**：**agent 的工具调用如果返回大对象（文件内容、检索结果、模型输出），**「谁释放」必须有明确答案**。**主核式的「内存上下文」是个很好的模型**——**「每次任务一个上下文，任务结束自动回收」**。

**「示例代码诚实承认低效」在主核里有精确对应：主核的 `engine/db/test/` 里的测试与 `engine/db/bench/` 的基准。** **主核的纪律是「测试代码可以简化，但基准代码要与生产同路径」**——**这个分工比「示例即基准」更清晰**。

**「输出来源由用户决定」在主核里也有对照：PostgreSQL 的 `COPY ... TO PROGRAM` 与 `COPY ... TO STDOUT`。** **PG 让用户选输出去向（文件、管道、标准输出、表）**——**Triton 让用户选缓冲区类型（CPU / GPU / 共享内存）**。**同一思想**。

对 agent 工程最直接的价值有五条。其一，**「回调式分配 vs 自动回收」**：agent 的资源 API 要考虑自动回收而非只靠回调纪律。其二，**「降级策略要按场景定」**：agent 的后端不可用时该降级还是该报错，取决于代价是否隐性。其三，**「就绪语义要定义聚合规则」**：agent 多模型服务要明确就绪条件。其四，**「示例代码要诚实承认低效」**：agent 的示例与文档要标注性能差距。其五，**「每次任务一个内存上下文」**：agent 的大对象返回可以照此设计回收。
