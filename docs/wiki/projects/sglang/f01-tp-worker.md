---
project: sglang
feature: tp-worker
title: 张量并行 worker
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/tp_worker.py
    symbols: [TpModelWorker, BaseTpWorker]
---

# 张量并行 worker

## 一句话职责

在张量并行下，单个 GPU 上那一部分模型由谁负责：装载哪一半权重、算哪一部分前向、把结果通过集合通信拼回去。

## 机制是什么

张量并行的思路是**把一个权重矩阵按行或列切开，分到多张卡上**，每张卡算一部分，然后用一次集合通信（all-reduce 或 reduce-scatter）把结果拼回来。

**「切哪一半」由具体的算子决定**，不是全局统一规则：

- **线性层**（`RowParallelLinear` / `ColumnParallelLinear`）按输出维或输入维切——**切的方式决定了要不要通信、通信在什么方向**；
- **词嵌入**按词表切——**每张卡只存一部分词**；
- **注意力头**按头数切——**每张卡算自己的头**。

**这意味着「TP worker」的职责不是单一的，而是「一堆不同切法的统一封装」。**

**第二个困难是「有些参数不能切」。** 比如 LayerNorm 的权重是逐元素的（只有一份，不能切），但它必须出现在每张卡上。**「哪些参数切、哪些复制」是每个模型自己决定的**，但**「切的部分怎么通信」是框架统一的**。

**第三个困难是「秩的划分」。** 8 张卡要跑一个 12 层的模型，**怎么分？** 有两种分法：**按层分（流水线并行 PP）** 与 **按张量分（TP）**。**在 2D/3D 并行里，这两种分法会组合**，**「这个 worker 在各并行维度上的身份」必须被正确计算**。

## 怎么实现的

**`BaseTpWorker` 是抽象基类，抽象方法只有两个**：

```python
class BaseTpWorker(ABC):
    @abstractmethod
    def forward_batch_generation(self, forward_batch: ForwardBatch):
        pass

    @property
    @abstractmethod
    def model_runner(self) -> ModelRunner:
        pass
```

**「只有两个抽象方法」说明大部分逻辑是共享的**——**所有 TP 变体（普通 TP、PP+TP 混合、投机解码的 draft worker）共用同一份基础实现**。

**但基类里有一批具体的属性方法，它们暴露了这个 worker 的能力清单**：

```python
def sliding_window_size(self) -> Optional[int]:
def is_hybrid_swa(self) -> bool:
def get_tokens_per_layer_info(self):
def graph_memory_usage(self) -> dict[str, float]:
def graph_time_usage(self) -> dict[str, float]:
def weight_load_time(self) -> float:
def preloaded_weights_bytes(self) -> int:
def get_pad_input_ids_func(self):
def get_memory_pool(self) -> Tuple[ReqToTokenPool, BaseTokenToKVPoolAllocator]:
```

**`sliding_window_size` 与 `is_hybrid_swa` 是关于模型结构的询问**——**「这个模型有滑窗吗、滑窗多大、是混合滑窗吗」**。**这些信息由 worker 提供给外部（调度器），因为调度策略需要知道**（滑窗模型的 KV 生命周期不同）。

**`graph_memory_usage` 与 `graph_time_usage` 返回字典**——**「图占多少显存」「图捕获花了多少时间」**。**「把运行时开销暴露成可查询的字典」是运维接口的标准形态**。

**`weight_load_time` 与 `preloaded_weights_bytes` 说明「权重加载是可观测的」**——**预加载了多少字节**这个指标很有意思：**它能反映「这个模型有多大」**。

**`get_pad_input_ids_func` 返回一个「函数」而不是「结果」**——**「给我一个能生成 padding input ids 的函数」**。**这个设计暗示 padding 的具体做法依赖运行时状态，调用者要的是能力而不是快照**。

**`get_memory_pool` 返回 `(ReqToTokenPool, BaseTokenToKVPoolAllocator)`**——**映射表与物理分配器是一对**（见 [c04](c04-memory-pool.md)）。

**`last_shared_read_runner` 这个属性很有意思**——**「最后一个读完共享数据的 runner」**。**这与 [e01](e01-attn-backend-contract.md) 里的 `SharedReadEnds` 是配套的**：**在流水线并行里，下一个 stage 要等所有上游 stage 读完共享数据才能开始**，**这个属性就是「我是不是最后一个」**。

**权重同步机制占了很大篇幅**，方法名说明了全貌：

```python
def init_weights_update_group(self, recv_req: InitWeightsUpdateGroupReqInput):
def destroy_weights_update_group(self, recv_req: DestroyWeightsUpdateGroupReqInput):
def init_weights_send_group_for_remote_instance(...):
def send_weights_to_remote_instance(...):
def deserialize_own_rank(self, serialized_named_tensors):
def get_weights_by_name(self, recv_req: GetWeightsByNameReqInput):
```

**「更新组（update group）」是一个专门的通信组**——**权重更新走的是一条独立的通道，不与前向计算混用**。**这很重要**：前向计算对延迟敏感、权重更新对带宽敏感，**混在一条通道上会互相拖累**。

**`deserialize_own_rank` 的命名揭示了分布式权重的传递方式**：**「反序列化自己那一份」**。**说明权重更新是「一个 rank 序列化、发给各 rank、各 rank 只取自己需要的部分」**——**而不是每个 rank 都收全量**。**这是带宽优化的关键**。

**LoRA 相关方法有三个**：

```python
def load_lora_adapter(self, recv_req: LoadLoRAAdapterReqInput):
def unload_lora_adapter(self, recv_req: UnloadLoRAAdapterReqInput):
def load_lora_adapter_from_tensors(self, ...):
```

**「从张量加载」与「从文件加载」是两条路径**——**前者用于「LoRA 权重已经在内存里」（比如从控制平面传来），后者用于「磁盘上的 adapter 文件」**。

**`TpModelWorker` 的初始化与一系列 `init_*` 方法构成了「worker 的启动序列」**：

```python
def alloc_memory_pool(self, ...):
def init_attention_backends(self):
def init_cuda_graphs(self, capture_decode_cuda_graph: bool = True):
def ensure_decode_cuda_graphs(self, capture_bs: Optional[List[int]] = None):
def get_decode_cuda_graph_bs(self) -> List[int]:
def start_startup_weight_load(self) -> None:
```

**这个顺序就是启动的依赖关系**：**先分配内存池（要知道要多大）→ 再初始化注意力后端（要知道后端的显存需求）→ 再捕获 CUDA 图（要用前两者的结果）→ 最后启动权重加载（后台异步）**。

**`init_cuda_graphs` 与 `ensure_decode_cuda_graphs` 分成两个方法，说明「图可以后补」**——**`ensure_*` 的语义是「如果没有就补上」**，**它接受一个可选的 `capture_bs` 列表**——**可以按需捕获特定批大小**。**这与 [d03](d03-cuda-graph.md) 里的「槽位池按需增长」一致**。

**`start_startup_weight_load` 明确是「启动时」的后台加载**——**注意它排在最后**：**权重加载是最慢的一步，所以放在启动序列的最后、异步进行**。**这与 [d02](d02-model-loader.md) 里「准备与提交分离」的机制呼应**——**服务可以先起来，权重后到**。

**`forward_batch_embedding` 与 `forward_batch_generation` 是两种前向**——**生成（逐 token）与嵌入（一次性算完）**。

**`runtime_context` 的一组 getter（`get_device` / `get_exec` / `get_model` / `get_parallel` / `get_schedule` / `get_serving` / `get_spec`）说明 worker 的依赖是「从运行时上下文取的」而不是构造时注入的**——**一种「服务定位器」模式**，避免了层层传参。

## 关键取舍

**源码事实：** `BaseTpWorker` 只有两个抽象方法（`forward_batch_generation` 与 `model_runner` 属性），其余为具体实现。

**源码事实：** 基类提供 `sliding_window_size` / `is_hybrid_swa` / `get_tokens_per_layer_info` / `graph_memory_usage` / `graph_time_usage` / `weight_load_time` / `preloaded_weights_bytes` / `get_pad_input_ids_func` / `get_memory_pool` / `last_shared_read_runner` 等。

**源码事实：** 权重同步方法含 `init_weights_update_group` / `destroy_weights_update_group` / `init_weights_send_group_for_remote_instance` / `send_weights_to_remote_instance` / `deserialize_own_rank` / `get_weights_by_name`；LoRA 方法含 `load_lora_adapter` / `unload_lora_adapter` / `load_lora_adapter_from_tensors`。

**源码事实：** `TpModelWorker` 的启动序列为 `alloc_memory_pool` → `init_attention_backends` → `init_cuda_graphs` / `ensure_decode_cuda_graphs` / `get_decode_cuda_graph_bs` → `start_startup_weight_load`。

**源码事实：** worker 通过 `runtime_context` 的 `get_device` / `get_exec` / `get_model` / `get_parallel` / `get_schedule` / `get_serving` / `get_spec` 取依赖。

**架构推论：** 「只有两个抽象方法」是**「变化点最小化」**的设计。**所有 TP 变体共享绝大部分逻辑，只有前向与 runner 访问需要各自实现**。**代价是基类里混进了很多「不是所有子类都有意义」的方法**（比如 draft worker 未必有 CUDA 图）。

**架构推论：** 「权重更新走独立通信组」是**「不同流量特征要分通道」**的经典做法。**前向计算是小消息、高频、对延迟敏感；权重更新是大消息、低频、对带宽敏感**。**混用会让权重更新阻塞前向**——**这是「按流量特征分队列」在分布式系统里的一致体现**。

**架构推论：** 「每个 rank 只取自己那一份」是**带宽优化的核心**。**8 卡 TP 更新 70B 模型的权重，如果每个 rank 都收全量，带宽是 8 倍浪费**。**「序列化一次、按需分发」是分布式数据分发的标准做法**。

**架构推论：** 启动序列的顺序是**依赖图的直接体现**。**「先知道要多少显存才能分显存，先分好显存才能初始化后端，先初始化后端才能捕获图」**——**把权重加载放最后并异步化，是因为它最慢且不影响正确性**。**「启动序列本身是一条依赖链」是所有复杂系统启动流程的通用形态**。

**架构推论：** 「runtime_context 的服务定位器」避免了层层传参。**传统做法是构造函数注入一串依赖，而这里是从一个全局上下文按需取**。**好处是类的构造签名简单；代价是依赖关系变成隐式的，单元测试更难隔离**。

对 agent 工程最直接的价值有五条。其一，**「按流量特征分通道」**：agent 的模型调用（小消息高频）与工具结果回传（大消息低频）**不该走同一条队列**。其二，**「每个副本只取自己那一份」**：agent 的多实例部署分发提示词模板时，同样不能每个都收全量。其三，**「启动序列是一条依赖链」**：agent 的启动顺序（先连数据库、再加载模型、再接流量）**必须按依赖排**。其四，**「最慢的一步放最后且异步」**：agent 的服务可以先起来再加载模型。其五，**「服务定位器避免层层传参」**：agent 的组件间依赖多时，这能显著简化构造逻辑。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker` | worker 抽象基类 |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker` | 张量并行模型 worker |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.forward_batch_generation` | 生成前向（抽象） |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.model_runner` | 模型执行器访问（抽象） |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.last_shared_read_runner` | 共享数据读完的顺序判定 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.get_memory_pool` | 映射表与物理分配器 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.get_pad_input_ids_func` | 生成 padding input ids 的函数 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.graph_memory_usage` | 图显存占用统计 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.init_weights_update_group` | 权重更新通信组 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.deserialize_own_rank` | 只反序列化本 rank 需要的那份 |
| `python/sglang/srt/managers/tp_worker.py` | `BaseTpWorker.load_lora_adapter_from_tensors` | 从内存张量加载 LoRA |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker.alloc_memory_pool` | 分配内存池 |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker.init_attention_backends` | 初始化注意力后端 |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker.init_cuda_graphs` | 捕获 CUDA 图 |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker.ensure_decode_cuda_graphs` | 按需补捕获 decode 图 |
| `python/sglang/srt/managers/tp_worker.py` | `TpModelWorker.start_startup_weight_load` | 启动时异步加载权重 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/tp_worker.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/tp_worker.py)
- [sglang 文档：分布式与多卡推理](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [Megatron-LM 论文：张量并行（arXiv:1909.08053）](https://arxiv.org/abs/1909.08053)

## 与主核 / AI 的关系

sglang 的 TP worker 与主核（多模态数据库内核）在「**把一份计算切给多台机器**」这个问题上同构，但两者的切法、失效模式与运维形态差别很大。

**「切什么」两边不同。** 主核的分布式切的是**数据**（分片表按行范围分、按哈希分），**每个分片的数据是完全独立的**；sglang 的 TP 切的是**算子内部的维度**（矩阵的行或列、词表的区间、注意力头），**每张卡算的是同一个逻辑操作的一部分**。**「数据分片 vs 算子切分」是分布式系统的两种基本形态**——前者的并行度受数据量限制，后者的并行度受模型结构限制。

**「哪些东西不能切」两边都有。** 主核里主键索引（一张表的路由）、系统表不能分片；sglang 里 LayerNorm 权重、embedding 的一部分不能切。**「不可切的部分必须在每个节点上有一份」是共同的结构约束**。

**「通信模式」差别显著。** 主核的数据分片在正常查询时**几乎不需要通信**（各查各的），只在分布式事务与重分布时通信；**sglang 的 TP 每一步前向都要 all-reduce**——**通信在关键路径上**。**这是「数据并行」与「模型并行」最本质的区别**——**后者把通信延迟直接加到了每次请求上**。

**「启动序列是一条依赖链」两边完全一致。** 主核的启动是「分配共享内存 → 初始化缓冲池 → 预读系统表 → 启动后端进程」；sglang 是「分配内存池 → 初始化注意力后端 → 捕获 CUDA 图 → 异步加载权重」。**「先算清要多少资源、再分配资源、最后装数据」是所有存储与计算系统的通用启动顺序**。

**「最慢的一步放最后且异步」在数据库里对应「检查点与压缩的调度」**——PostgreSQL 把 checkpoint 放在低峰期后台跑，**不阻塞正常查询**。**「重活后台化」在两边都是基本纪律**。

**「按流量特征分通道」主核也有对应。** PostgreSQL 把「用户查询」与「复制流」「WAL 写入」分不同的进程与不同的通道，**避免复制延迟影响查询延迟**。**sglang 把「前向计算」与「权重更新」分不同的通信组是同一个道理**。

**「服务定位器 vs 构造注入」的取舍两边不同。** 主核的 backend 进程由 `postmaster` 统一 fork 并通过共享内存与信号通信，**依赖是隐式的**；sglang 的 worker 从 `runtime_context` 取依赖，**依赖也是隐式的**。**两者的共同点是「在多进程系统里，构造注入 impractical」**——**进程边界迫使依赖变成运行时查找**。

对 agent 工程最直接的价值有五条。其一，**「按流量特征分通道」**：agent 的模型调用与工具结果回传不该走同一条队列。其二，**「每个副本只取自己那一份」**：agent 多实例部署分发模板时同样不能每个都收全量。其三，**「启动序列是一条依赖链」**：agent 的启动顺序必须按依赖排。其四，**「最慢的一步放最后且异步」**：agent 的服务可以先起来再加载模型。其五，**「服务定位器避免层层传参」**：agent 的组件间依赖多时能显著简化构造逻辑。
