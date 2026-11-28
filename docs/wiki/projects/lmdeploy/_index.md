---
project: lmdeploy
page_type: overview
display_name: LMDeploy
repo: https://github.com/InternLM/lmdeploy
license: Apache-2.0
language: Python
stars: 6221
stars_as_of: 2026-11-29
refs:
  - path: lmdeploy/pytorch/engine/engine.py
    symbols: [Engine]
  - path: lmdeploy/pytorch/backends/base.py
    symbols: [OpsBackend]
  - path: lmdeploy/pytorch/kv_connector/base.py
    symbols: [KVConnectorRole]
---

# LMDeploy

## 一句话职责

把「一个请求」变成「一段 token」的整条流水线：tokenize、批处理、分页、算子、采样、回包——并且能同时跑在两种不同的引擎实现上。

## 机制是什么

lmdeploy 与本库所有 AI 类项目的差别是**它不是编排框架，也不解决 RAG 分解问题，而是「把 LLM 编排得更高效」**。它解决的是「**怎么让 GPU 每秒钟多吐几个 token**」。

**而 lmdeploy 最独特的一点是「双引擎」：`turbomind/` 是自研的 C++/CUDA 引擎，`pytorch/` 是基于 PyTorch 的引擎，两套实现共用 `serve/` 的 API 层与模型定义。**

**这个设计换来的是「按场景切换」**：**生产上用 turbomind 拿性能，开发时用 pytorch 拿灵活性与算子生态**，**而且两边的模型权重、配置、请求语义完全一致**。**这与 vllm（纯 PyTorch + 自研 kernel）、sglang（纯 PyTorch）都不同——它们只有一套引擎**。

**第二个独特点是「KV 连接器」**：**把 KV cache 存到外部存储、按需取回**。**这是「跨实例复用前缀」的基础设施**——**sglang 的 PD 分离是「拆计算」（prefill 与 decode 分开跑），lmdeploy 的连接器是「拆存储」（KV 存到外面再取回）**，**两者互补**。

**第三个独特点是「后端的第三种组织方式」**：**`BuildSpec`（规格）+ `Impl`（实现）分离**，**用泛型 `BuildSpec(Generic[ImplT])` 在类型层面绑定「规格 → 产出」**。**vllm 用类继承，sglang 用模块级常量字典，lmdeploy 用规格/实现二元结构**——**这是第三种答案**。

## 怎么实现的

本文按下列顺序组织 **6 个机制域、共 14 篇机制页**：

**A 引擎与请求循环（5 篇）**、**B 分页调度与状态（2 篇）**、**C 算子后端（3 篇）**、**D KV 连接器与跨实例（1 篇）**、**E 投机解码（1 篇）**、**F 服务入口与响应解析（2 篇）**。

**这个顺序不是随意的**：*A 决定「一次请求走什么路」，B 决定「显存放哪」，C 决定「每一步怎么算」，D 决定「KV 存哪去」，E 决定「能不能多吐几个 token」，F 是外壳。*

**A 组讲的是「一次请求长什么样」。** `Engine` 是门面，`EngineLoop` 是循环，`InferOutput` 定义了「一次推理产出什么」。**最有意思的是 `RunableEventAsync`——它的 `set()` 不是「置位」而是「同步到实际状态」**：*有活就置位、没活就清除。*这就是「处理完还要再问一遍还有没有活」的正确写法。*而 `CounterEvent` 则是「多等待者不漏唤醒」的计数式事件。*

**B 组讲的是「显存放哪」。** `Scheduler` 的核心是**「逻辑页 ID 与物理页 ID 分离 + 保存租约」**：*物理块在异步 I/O 期间会被复用，所以要有一个稳定的逻辑句柄把它钉住，直到所有 TP rank 完成 I/O。* `StateManager` 处理的是 Mamba 类模型的**「运行时状态 / 检查点状态 / 存储快照」三态共用一个池子**，*用「运行时上限」防止前缀检查点饿死活跃请求，用引用计数处理「派发副本活得比源更久」。*

**C 组讲的是「每一步怎么算」。** **`OpsBackend` + `BuildSpec` 是 lmdeploy 最独特的一层**：*规格用泛型绑定产出类型，运行时是空的、编译期是关键。* `AttentionImpl` 与 `V4AttentionImpl` 分成两套契约——*因为 DeepSeek-V4 的稀疏注意力要处理「逻辑压缩 KV 索引」「环形缓冲区」「attn_sink」，塞进稠密注意力的接口只会臃肿。* `GraphRunner` 管 CUDA 图的**倍增捕获批次**与 **ContextVar 标记的预热作用域**。

**D 组讲的是「KV 存哪去」。** `KVConnectorRole` 把连接器分成**调度器侧与 worker 侧**（决策与执行分离）；`KVConnectorOutput` 的 docstring 里那句 **「加载完成用请求 ID、保存完成用操作 ID」**，是因为*加载时一个请求只有一个活跃加载，而 chunked prefill 会让一个请求产生多个并发保存。*

**E 组讲的是「能不能多吐几个 token」。** `_expand_sampling_inputs` 把批级采样参数展开到 token 级，**最精细的是 `_SCALAR_FIELDS` 与 `_GLOBAL_FIELDS` 的区分**——*`max_top_k` 是本来就该共享的标量，而 `session_to_cleanup` 虽然是个列表、语义上却是全局的，重复展开会导致会话被重复清理。*

**F 组是外壳。** `APIServer` 继承 `uvicorn.Server` 并带一个 `draining: Event`（**排空能力**），`ServerContext` 提供 HTTP 请求到引擎会话的映射，**`validate_parser_names` 的 docstring 写着「在昂贵的引擎启动之前校验」**。

**盘点范围**：`lmdeploy/` 下 845 个 py 文件、约 19.3 万行。*`tests/`、`autotest/`、`benchmark/`、`docs/`、`eval/` 不建页。* **`turbomind/`（C++/CUDA 引擎）本轮只作对照、不单独建页**——它是另一套实现，机制与 pytorch/ 侧不重叠。

## 关键取舍

**lmdeploy 最重要的取舍是「双引擎」。** *一套引擎要么性能好、要么开发方便，两难。* **lmdeploy 的答案是「两套都做、共用上层」**——*换来的是场景全覆盖，代价是「两套实现要同步演进」。*

**第二个取舍是「规格 / 实现分离」而非类继承。** *类继承会让基类塞满「有的后端支持、有的不支持」的方法。* **规格分离让「要什么」与「怎么做」解耦**，*而且泛型把「规格 → 产出」的绑定搬到了编译期。*

**第三个取舍是「KV 连接器作为可选插件」而非核心路径。** *KV 不存到外面只是慢一点，不会错；存到外面是优化。* **所以它做成可插拔的连接器**，*而 sglang 的 PD 分离是「拆计算」、是架构级选择。*

**第四个取舍是「上下文分块必须与缓存路径一致」。** *`LongContextChunker` 的 docstring 明确写着「抬高的上限仍要从整个请求历史推导，这样剩余的文本尾部与无缓存路径的分块方式一致」。* **这是本组最精细的一条**——*若两条路径切出的块边界不同，缓存里的块永远对不上，缓存会**静默失效**，而且是那种「命中率显示正常但实际没省算力」的隐性失效。*

**与主核（多模态数据库内核）的关系**：**两者在「批处理」「长任务不阻塞短任务」「逻辑 ID 与物理 ID 分离」「资源准入」四个问题上给出同构的答案，但代价结构完全不同**。*数据库的批是「共享资源访问机会」的协调单位，lmdeploy 的批是「共享算力」的分配单位；数据库用「限时 / 限资源」处理大查询，lmdeploy 用「切碎 + 穿插」处理长 prefill；数据库的页是自描述的（页头有元数据），Mamba 的状态槽位必须由引擎自己维护语义。*

**与 AI 工程的关系**：**lmdeploy 的四个机制对 agent 系统直接有用**。*其一，**KV 连接器**是「跨实例复用公共提示词」的基础设施——*这是 agent 成本结构里最大的单项。* 其二，**「逻辑 ID 与租约」**——*agent 的会话状态在异步写盘期间不能被别人抢走。* 其三，**「处理完重新判断」**——*agent 的事件循环不能只在收到事件时置位，「工具调用完成」也是唤醒源。* 其四，**「失败也是终态要释放」**——*agent 的记忆写入失败不能泄漏槽位。*

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/engine.py` | `Engine` | 引擎门面与 `InferOutput` |
| `lmdeploy/pytorch/engine/engine_loop.py` | `EngineLoop` | 引擎循环与唤醒信号 |
| `lmdeploy/pytorch/paging/scheduler.py` | `Scheduler` | 分页调度与租约 |
| `lmdeploy/pytorch/paging/state_manager.py` | `StateManager` | 状态分配与所有权 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend` / `BuildSpec` | 后端抽象与规格 |
| `lmdeploy/pytorch/backends/attention.py` | `AttentionImpl` / `V4AttentionImpl` | 两套注意力契约 |
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunner` | CUDA 图运行 |
| `lmdeploy/pytorch/kv_connector/base.py` | `KVConnectorRole` / `KVSaveBlockLease` | KV 连接器契约 |
| `lmdeploy/pytorch/spec_decode/spec_agent.py` | `SpecModelAgent` | 投机解码代理 |
| `lmdeploy/serve/openai/api_server.py` | `APIServer` | HTTP 服务与排空 |
| `lmdeploy/serve/parsers/response_parser.py` | `ResponseParserManager` | 响应解析器注册表 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 文档](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [lmdeploy 论文（arXiv:2407.00131）](https://arxiv.org/abs/2407.00131)
- [vLLM 的 PagedAttention 论文（arXiv:2309.01180）](https://arxiv.org/abs/2309.01180)
---
project: lmdeploy
page_type: overview
display_name: LMDeploy
repo: https://github.com/InternLM/lmdeploy
license: Apache-2.0
language: Python
stars: 6221
stars_as_of: 2026-11-29
refs:
  - path: lmdeploy/pytorch/engine/engine.py
    symbols: [Engine]
  - path: lmdeploy/pytorch/backends/base.py
    symbols: [OpsBackend]
  - path: lmdeploy/pytorch/kv_connector/base.py
    symbols: [KVConnectorRole]
---

# LMDeploy

## 与主核 / AI 的关系

lmdeploy 与主核（多模态数据库内核）在四个核心问题上给出同构的答案，但代价结构完全不同——**这四个同构点恰好是本组 14 篇机制页的骨架**。

**其一，批处理的含义不同。** 数据库的批是「共享资源访问机会」的协调单位（多个查询共享 buffer pool 与锁），lmdeploy 的批是「共享算力」的分配单位（多个序列共享一次 GPU 前向）。*数据库的批要处理互斥与隔离，lmdeploy 的批只要处理「形状对齐」*——这正是 [a04](a04-inputs-maker.md) 里 prefill 与 decode 要拼成一次前向的原因。

**其二，长任务不阻塞短任务的手段不同。** 数据库用「限时 / 限资源」（`max_execution_time`、并行度上限）——本质是**不让长任务跑快**；lmdeploy 用「切碎 + 穿插」——本质是**让长任务跑慢一点但不停下来**。*后者不损失吞吐，是更优的解法*，见 [a04](a04-inputs-maker.md) 的 `LongContextChunker`。

**其三，逻辑 ID 与物理 ID 分离在两边各出现一次。** 数据库是「页号 → 页帧号」（buffer mapping），lmdeploy 是「逻辑块 ID → 物理块 ID」（分页调度器与注意力后端各一次）。*同一条原则在两个层次上重复出现，说明它是这类系统的基础约定而不是偶然*。

**其四，资源准入是独立概念。** 数据库的 `max_connections` 与 lmdeploy 的「运行时状态上限」都在回答同一个问题：**「资源不够时，是拒绝、排队还是降级？」** 见 [b02](b02-state-manager.md)。

**但有一处根本差别值得点明：数据库的槽位是「页」，推理的槽位是「有状态模型的隐状态」。** PostgreSQL 的页内容是自描述的（页头有元数据，读出来就知道是什么）；**Mamba 的状态槽位是纯粹的张量，必须由引擎自己维护其语义**。**这意味着推理引擎的槽位管理要多承担一层「语义正确性」的责任**——见 [b02](b02-state-manager.md) 的引用计数与交叉释放检查。

**对 AI 工程，lmdeploy 的四个机制直接可用。** 其一，**KV 连接器**是「跨实例复用公共提示词」的基础设施——这是 agent 成本结构里最大的单项，见 [d01](d01-kv-connector.md)。其二，**「逻辑 ID 与租约」**——agent 的会话状态在异步写盘期间不能被别人抢走，见 [b01](b01-paging-scheduler.md) 与 [d01](d01-kv-connector.md)。其三，**「处理完重新判断」**——agent 的事件循环不能只在收到事件时置位，「工具调用完成」也是唤醒源，见 [a02](a02-engine-loop.md)。其四，**「失败也是终态要释放」**——agent 的记忆写入失败不能泄漏槽位，见 [d01](d01-kv-connector.md)。
