---
project: lmdeploy
feature: engine
title: 引擎门面
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/engine/engine.py
    symbols: [Engine, InferOutput]
---

# 引擎门面

## 一句话职责

对外暴露一个「提交请求、拿结果」的入口，内部把请求转给引擎循环、把结果整理成带元数据的输出对象。

## 机制是什么

推理引擎的「门面」看起来是最简单的一层——**一个 `generate()` 方法进去，一个结果出来**。但它藏着几个真问题。

**第一个问题是「输出不只是 token」。** 真实场景要的输出是**一整套**：生成的 token、是否结束、logprobs（对数概率）、路由到的专家（MoE 模型）、请求级指标、输入的 NLL（困惑度相关）。**「一次推理产出一堆东西」意味着门面要负责把分散在各处的结果收集起来**。

**第二个问题是「引擎有两套实现」。** lmdeploy 有 `turbomind/`（自研 C++/CUDA）与 `pytorch/`（PyTorch）两套引擎，**共用 `serve/` 的 API 层**。**这意味着门面必须与具体引擎解耦**——**上层不能知道底下跑的是哪一套**。

**第三个问题是「会话（session）」与「请求」的区分。** lmdeploy 的接口里同时有「加消息」（`ADD_MESSAGE`）与「加会话」（`ADD_SESSION`）两种请求类型——**说明它的模型是「会话式」的，而不是「一次请求一次生成」的**。**这对 agent 场景极重要**：多轮对话的上下文是累积的，会话状态要跨请求保持。

## 怎么实现的

**`InferOutput` 是一个 dataclass，它就是「一次推理产出什么」的完整定义**：

```python
@dataclass
class InferOutput:
    """The output of the model inference."""

    session_id: int
    resp: Response
    token_ids: np.ndarray | list[int]
    meta: Any = None
    finish: bool = False
    logits: torch.Tensor = None
    logprobs: torch.Tensor = None

    # send cache blocks back for migration in Disaggregated LLM Serving
    # when Prefill Engine is Done.
    cache_block_ids: list[int] = None

    # for logging
    req_metrics: RequestMetrics = None

    # expert ids
    routed_experts: np.ndarray = None

    # summed, unnormalized cross-entropy (NLL) of the input prompt
    ce_loss: float = None
```

**七个字段分三类**：

- **基本输出**：`token_ids`（用 `np.ndarray | list[int]` 联合类型——**numpy 数组与普通列表的区分很重要**，因为前者可以在 GPU 侧直接用）、`finish`、`logits`、`logprobs`；
- **协作状态**：`session_id`、`resp`、`meta`、`cache_block_ids`；
- **观测与训练**：`req_metrics`、`routed_experts`、`ce_loss`。

**`cache_block_ids` 的注释极其关键**：

> send cache blocks back for migration in Disaggregated LLM Serving when Prefill Engine is Done.

**「在 Prefill 引擎完成时，把 cache 块交回去用于迁移」**——**这是 PD 分离的产物**。**prefill 机器算完，KV 块要交给别的机器（decode 机器）继续用**，**所以块号必须随输出一路传出去**。

**这是一个「输出携带资源句柄」的设计**。**如果只返回 token，块就丢了**——而块的归属是这次推理的一部分。**「输出必须携带它占用的资源标识」是所有「有副作用的返回值」的通用要求**。

**`routed_experts` 是 MoE 专用的**——**「这个 token 路由到了哪些专家」**。**这是可观测性的重要一环**：**专家路由不均衡是 MoE 推理最常见的性能问题**，**没有这个字段就没法诊断**。

**`ce_loss` 是「输入提示词的和、未归一化的交叉熵」**——**这个字段说明 lmdeploy 支持「训练/评测混合」的场景**：**推理引擎顺便算一下 loss，用于 RL 训练或质量评估**。**「推理引擎顺便提供训练信号」是 agent 时代的新需求**——**RL 训练需要 rollout，rollout 就要在推理引擎里跑**。

**`req_metrics` 单独标注「for logging」**——**说明「面向用户的输出」与「面向运维的输出」被刻意分开**。**日志用的指标不该污染协议输出**。

**模块级的常量揭示了请求类型体系**：

```python
_INPUT_REQUEST_TYPES = {RequestType.ADD_SESSION, RequestType.ADD_MESSAGE}
_SLEEPING_TAGS = {'weights', 'kv_cache'}
```

**`_INPUT_REQUEST_TYPES` 是「会改变会话状态的请求」**——**会话式接口必然要区分「纯查询」与「改变状态」**。

**`_SLEEPING_TAGS = {'weights', 'kv_cache'}` 是「睡眠时可以释放的资源」**——**「睡眠」是推理引擎的常见运维动作**：**模型不用时把显存释放掉**（weights 与 kv_cache 是两类可释放的资源）。**「睡眠标签」是可释放资源的枚举**，这个设计与 sglang 的 `sleep` 方法（见 vllm 的 e02 提到 `SLEEP_TAGS`）是同一套模式。

**`Engine` 依赖的组件从 import 就能看出来**：

```python
from ..paging import Scheduler
from ..strategies import build_strategy_factory
from .base import EngineBase
from .config_builder import ConfigBuilder
from .engine_checker import EngineChecker
from .executor import build_executor, get_distributed_executor_backend
from .request import Request, RequestManager, RequestType, Response
```

**七个依赖分三层**：`Scheduler`（分页调度）、`build_strategy_factory`（策略工厂）、`EngineBase`（基类）、`ConfigBuilder`（配置）、`EngineChecker`（校验）、`executor`（执行器）、`request`（请求模型）。**「门面同时依赖调度与执行」说明它不是纯粹的门面——它要做跨层的协调**。

**`build_strategy_factory` 的存在说明「策略」是可插拔的**——**不同的调度/采样策略通过工厂注入**。

**`_build_seq_meta` 是「从配置造出会话元信息」**——**注意它接收四个参数（model_config、cache_config、seq_strategy、sampling_strategy）**。**「序列策略」与「采样策略」是两个独立的维度**——**序列策略管「上下文怎么排、怎么分块」，采样策略管「token 怎么挑」**。**把它们分开是策略模式的标准做法**。

## 关键取舍

**源码事实：** `InferOutput` 是 dataclass，字段含 `session_id` / `resp` / `token_ids`（`np.ndarray | list[int]`）/ `meta` / `finish` / `logits` / `logprobs` / `cache_block_ids` / `req_metrics` / `routed_experts` / `ce_loss`。

**源码事实：** `cache_block_ids` 的注释写「send cache blocks back for migration in Disaggregated LLM Serving when Prefill Engine is Done」。

**源码事实：** `routed_experts` 注释「expert ids」；`ce_loss` 注释「summed, unnormalized cross-entropy (NLL) of the input prompt」；`req_metrics` 注释「for logging」。

**源码事实：** 模块级常量 `_INPUT_REQUEST_TYPES = {RequestType.ADD_SESSION, RequestType.ADD_MESSAGE}` 与 `_SLEEPING_TAGS = {'weights', 'kv_cache'}`。

**源码事实：** `Engine` 依赖 `Scheduler` / `build_strategy_factory` / `EngineBase` / `ConfigBuilder` / `EngineChecker` / `build_executor` / `RequestManager` 等；`_build_seq_meta` 接受 model_config、cache_config、seq_strategy、sampling_strategy 四个参数。

**架构推论：** 「输出携带资源句柄」是**「有副作用的操作必须把副作用的所有权信息一起返回」**的通用模式。**PD 分离下 KV 块要跨机器迁移，不返回块号就等于 KV 丢了**。**这与数据库里「DELETE 返回被删除的行」是同一类设计**——**返回值要能回答「我动了什么」**。

**架构推论：** 「会话式接口」是**agent 时代的形态变化**。**一次请求一次生成的接口（completion）无法表达「多轮对话的上下文是累积的」**——要么客户端每次重发全部历史（浪费 prefill、且破坏前缀缓存），要么服务端维护会话状态。**lmdeploy 选了后者**，**这与 sglang 的 `SessionParams`、vllm 的会话管理是同一趋势**。

**架构推论：** 「推理顺便提供训练信号」（`ce_loss`）反映**RL 训练对推理引擎的需求**。**RL 的 rollout 本质上就是大量推理**，**若推理引擎不吐 loss，训练侧要另写一套**。**「把训练信号做进推理输出」是 agent / RL 时代推理引擎的新职责**。

**架构推论：** 「日志用指标与协议输出分开」是**「一份输出服务多种消费者」的必要纪律**。**日志指标的结构会随运维需求变化，协议输出受客户端约束**——**混在一起会让两边都难演进**。

**架构推论：** 「睡眠时可释放的资源按标签枚举」是**「资源管理要细粒度」**的体现。**「释放权重」与「释放 KV cache」是两种不同代价的操作**——**权重释放后要重新加载（慢），KV 释放后要重算（更慢但比重训模型快）**。**把它们做成可独立选择的标签，运维才能按需取舍**。

对 agent 工程最直接的价值有五条。其一，**「输出携带资源句柄」**：agent 的会话状态、KV 缓存、工具配额都是资源，**返回时必须带上它们的标识**。其二，**「会话式接口」**：agent 的多轮对话必然是会话式，**上下文累积在服务端比客户端重发更省**。其三，**「推理顺便提供训练信号」**：agent 的 RL / 自我改进流程需要引擎直接吐 loss。其四，**「日志指标与协议输出分开」**：agent 的协议层与运维层要能独立演进。其五，**「资源可按标签独立释放」**：agent 服务的显存管理需要这种粒度。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/engine.py` | `Engine` | 引擎门面 |
| `lmdeploy/pytorch/engine/engine.py` | `InferOutput` | 一次推理的完整输出结构 |
| `lmdeploy/pytorch/engine/engine.py` | `InferOutput.cache_block_ids` | 供 PD 分离迁移的 KV 块号 |
| `lmdeploy/pytorch/engine/engine.py` | `InferOutput.routed_experts` | MoE 专家路由记录 |
| `lmdeploy/pytorch/engine/engine.py` | `InferOutput.ce_loss` | 输入提示词的交叉熵（训练信号） |
| `lmdeploy/pytorch/engine/engine.py` | `_INPUT_REQUEST_TYPES` | 会改变状态的请求类型 |
| `lmdeploy/pytorch/engine/engine.py` | `_SLEEPING_TAGS` | 睡眠时可释放的资源标签 |
| `lmdeploy/pytorch/engine/engine.py` | `_build_seq_meta` | 从配置造会话元信息 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/engine/engine.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/engine.py)
- [lmdeploy 文档：TurboMind 引擎](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [lmdeploy 文档：PD 分离部署](https://lmdeploy.readthedocs.io/en/latest/index.html)

## 与主核 / AI 的关系

sglang 与 lmdeploy 的引擎门面与主核（多模态数据库内核）在「**一次操作返回什么**」这个问题上同构，而 lmdeploy 的 `InferOutput` 恰好展示了主核的一个对照面。

**「返回值要能回答『我动了什么』」在数据库里是标准。** PostgreSQL 的 `DELETE ... RETURNING` 返回被删的行、`UPDATE ... RETURNING` 返回新值——**这不是可选的便利功能，而是让调用方能确认操作效果的标准做法**。lmdeploy 的 `cache_block_ids` 是同一件事：**「这次推理占了哪些 KV 块」是推理操作的一部分，必须随结果返回**。

**但两者的「副作用范围」差别很大。** 数据库的 DELETE 影响的是**数据**——**数据的变更会被 WAL 记录、会被事务保护、会被其他会话看到**。推理的 KV 块占用是**「资源预留」而非「数据变更」**——**它对其他请求不可见，只影响后续能不能复用**。**「资源预留」比「数据变更」简单得多**，所以不需要 WAL、不需要隔离级别。

**「会话式接口 vs 一次一请求」在数据库里也有对照。** 数据库的连接是「一次一事务」（除非显式开事务），HTTP 是「一次一请求」；**而 chat 接口是「会话式」的**——**这在 Web 时代是新的**。**主核若要提供「会话」语义（比如一个长事务跨多次 HTTP 调用），就要引入会话状态与恢复机制**——**这与 lmdeploy 的 `ADD_SESSION` / `ADD_MESSAGE` 两类请求是同一类需求**。

**「推理顺便提供训练信号」在数据库里没有对应，但有类比。** PostgreSQL 的 `EXPLAIN ANALYZE` 会返回真实的执行统计（不是估算），**这个「顺便产出诊断信息」的习惯与 `ce_loss` 是一脉相承的**——**「主流程顺手把副产品带出来，避免用户再跑一次」**。**代价是主路径变重**——所以 PostgreSQL 的 `EXPLAIN ANALYZE` 要显式写出来，而 lmdeploy 的 `ce_loss` 是可选字段。

**「日志指标与协议输出分开」在数据库里对应「统计视图与系统表分开」。** PostgreSQL 把 `pg_stat_*` 视图（运维用）与 `pg_class` 等系统表（引擎用）分开，**因为它们的消费者与演进节奏完全不同**。lmdeploy 的 `req_metrics` 标注「for logging」是同一纪律。

**「资源可按标签独立释放」对应数据库的「表空间与临时对象分离」。** PostgreSQL 里 `temp_buffers`（临时表）与 `shared_buffers`（共享页）是两套独立的内存池，**因为它们的生命周期与复用策略完全不同**。lmdeploy 的 `_SLEEPING_TAGS = {'weights', 'kv_cache'}` 是同一思路——**「weights 与 kv_cache 的释放代价差一个数量级，必须能分别控制」**。

对 agent 工程最直接的价值有五条。其一，**「输出携带资源句柄」**：agent 的会话状态、KV 缓存、工具配额都是资源，返回时必须带上它们的标识。其二，**「会话式接口」**：agent 的多轮对话必然是会话式，上下文累积在服务端比客户端重发更省。其三，**「推理顺便提供训练信号」**：agent 的 RL 与自我改进流程需要引擎直接吐 loss。其四，**「日志指标与协议输出分开」**：agent 的协议层与运维层要能独立演进。其五，**「资源可按标签独立释放」**：agent 服务的显存管理需要这种粒度。
