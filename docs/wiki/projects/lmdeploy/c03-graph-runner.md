---
project: lmdeploy
feature: graph-runner
title: CUDA 图运行器
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/backends/graph_runner.py
    symbols: [GraphRunner, GraphRunnerMeta]
---

# CUDA 图运行器

## 一句话职责

用捕获好的 CUDA 图替代逐次的前向调用，省掉每次前向的 kernel 启动开销——并管好「哪些批大小有图」「没有图怎么办」。

## 机制是什么

**一次推理前向要启动几百到上千个 kernel。** 每个 kernel 启动的开销是几微秒，**几百个 kernel 就是几毫秒**。**而 decode 阶段的整个前向可能只有十几毫秒**——**启动开销占了相当大的比例**。

**CUDA graph 的做法是：把一整串 kernel 启动录制成一个「图」，之后每次只提交这个图**。**图的执行是 GPU 内部的命令流，启动开销只有一次提交**。

**但 CUDA graph 有一个硬性要求：形状必须固定。** **图里记录的每一个张量地址、每一个尺寸都是捕获时的快照**。

**这带来三个直接后果**：

- **只能为有限的几个批大小捕获图**——**因为批大小是有限的几个**；
- **批大小不是那些值时必须走普通路径**——**不能凑**；
- **图要占用显存**——**每个图都要有一份独立的内存池**。

**第二个难点是「prefill 与 decode 的形状空间完全不同」。** decode 每步只算 1 个 token，**形状非常规整**（批大小 × 1）；**prefill 要算一整段 prompt，形状不规整**。**所以两类都要有图，但捕获策略不同**。

**第三个难点是「warmup」。** **CUDA graph 捕获要求先跑几次让 cuBLAS 分配好工作空间、让各个 autotuner 选定 kernel**——**第一次跑是「预热」，不能录**。**而且预热本身要花时间**，**如果每次服务启动都重做一遍预热，启动就慢了**。

## 怎么实现的

**`GraphRunner` 的结构很有意思——它本身几乎没有实现**：

```python
class GraphRunner:
    """Graph runner."""

    def __init__(self, model, model_config, cache_config, backend_config, device, **kwargs):
        self.model = model
        self.ctx_mgr = model.ctx_mgr
        ...
        self._runner_meta = GraphRunnerMeta()

    def __call__(self, **kwargs):
        """Call graph runner forward."""
        return self.model(**kwargs)
```

**`__call__` 只是转发给模型**——**这意味着「基类的图运行器等价于不用图」**。**具体的 CUDA 图实现由子类（后端专属的）提供**。**「基类是空壳，能力在子类」的模式让这个文件只有 142 行**。

**但基类里那些「能力探测」式的转发方法才是重点**：

```python
def get_logits(self, hidden_states: torch.Tensor):
    if not hasattr(self.model, 'get_logits'):
        return hidden_states
    return self.model.get_logits(hidden_states)

def update_model_metas(self, ...):
    if hasattr(self.model, 'update_model_metas'):
        return self.model.update_model_metas(...)
    return None

def get_input_processor(self):
    if hasattr(self.model, 'get_input_processor'):
        return self.model.get_input_processor()
    else:
        return None
```

**三处 `hasattr` 检查的共同模式是「模型有这个能力就用，没有就退化」**：

- **没有 `get_logits` 就直接返回 hidden_states**——**有些模型只在最后一步算 logits，中间的 hidden_states 就是输出**；
- **没有 `update_model_metas` 就什么都不做**；
- **没有 `get_input_processor` 就返回 None**。

**「用 `hasattr` 做能力探测」在 Python 里是常见手法，但它是「弱契约」**——**方法名拼错了不会报错，只会静默走退化路径**。**这与 [c01](c01-backend-spec.md) 里 `OpsBackend` 的「默认返回 False / None」是同一类设计**。

**捕获批次列表的生成是本组最实用的一段**：

```python
@functools.lru_cache
def _get_capture_batch_size_impl(max_batches: int):
    """Capture batch size."""
    ret = []
    batch_size = 1
    while batch_size < max_batches:
        ret.append(batch_size)
        batch_size *= 2
    ret.append(max_batches)
    return ret
```

**生成的是「1, 2, 4, 8, 16, 32, ..., max_batches」**——**标准的倍增序列**。

**为什么是倍增？因为「实际批大小往往落在 2 的幂附近」**。**「用倍增做采样点，是因为批大小分布通常在对数尺度上更均匀」**——**这与 vllm 的 `cudagraph_capture_sizes` 默认策略一致**。

**「最后追加 `max_batches`」是一个细节**——**倍增序列不保证包含上限，所以要显式加上**。**这样「最大批」的请求一定有图可用**。

**`@functools.lru_cache` 在这里**——**「同样的 `max_batches` 总是得到同样的列表」，所以可以缓存**。**这与 `make_alibi_slopes` 的缓存是同一判据**。

**`get_capture_batch_sizes` 允许配置覆盖**：

```python
def get_capture_batch_sizes(self) -> list[int]:
    if self.cache_config.cudagraph_capture_batch_sizes is not None:
        self.cache_config.cudagraph_capture_batch_sizes = normalize_cudagraph_capture_batch_sizes(
            self.cache_config.cudagraph_capture_batch_sizes, self.cache_config.max_batches)
        return self.cache_config.cudagraph_capture_batch_sizes
    return _get_capture_batch_size_impl(self.cache_config.max_batches)
```

**「用户配了就用用户的，没配就用默认的倍增序列」**。**注意它把归一化结果写回了 `cache_config`**——**这是一个「惰性归一化并缓存」的写法**，**代价是 `get_capture_batch_sizes` 有副作用**（修改了配置对象）。

**「归一化」这一步很重要**：**用户可能配了 `[1, 2, 4, 5, 7]` 这样的列表**，**但 5 和 7 对应的图可能永远用不上（实际批大小不会是 5），或者不捕获就会走慢路径**。**归一化的具体规则要看 `normalize_cudagraph_capture_batch_sizes`**。

**「prefill warmup」用 ContextVar 实现**：

```python
_preparing_prefill: ContextVar[bool] = ContextVar('graph_runner_preparing_prefill', default=False)

@contextmanager
def prefill_preparation_scope():
    """Mark ModelAgent-controlled graph-runner prefill warmup.

    Only ModelAgent warmup enters this scope, during startup or an explicit graph refresh.

    The CUDA runner may build missing piecewise plans here. **Serving-time dummy ranks never capture.**
    """
    token = _preparing_prefill.set(True)
    try:
        yield
    finally:
        _preparing_prefill.reset(token)
```

**「ContextVar 而不是普通全局变量」是关键的**——**因为它是「任务局部」的**：**一个 asyncio 任务里的预热标记不会泄漏到另一个任务**。**「服务期的 dummy rank 永不捕获」这句注释是关键约束**。

**为什么用 ContextVar 而不是普通布尔？** **因为要区分「这个任务在预热」与「其他任务在服务」**。**普通全局布尔会在并发场景下误判**——**一个任务在预热时，另一个任务的正常推理会被误认为是「预热中」，从而走了不该走的路径**。

**「`finally` 里 reset token」是 ContextVar 的正确用法**——**即使预热抛异常，标记也要清掉**。**「token 化的 set/reset」保证嵌套调用能正确恢复**。

**`is_preparing_prefill()` 是一个简单的读取函数**——**供 CUDA runner 查询「现在能不能捕获图」**。

**`reset()` 的 docstring 说明了它的用途**：

```python
def reset(self):
    """Remove all graphs to prevent hanging on exit."""
    self._runner_meta.padding_batch_size = None
```

**「移除所有图以避免退出时挂起」**——**这是一个真实的问题**：**CUDA graph 持有的显存如果不释放，进程退出时可能卡在销毁顺序上**。**「主动清理以避免退出挂起」是一个务实的细节**。

**`GraphRunnerMeta` 只有一个字段 `padding_batch_size`**——**「填充后的批大小」**。**这就是「凑批」的记录**：**实际批是 5、有图的是 4 或 8**，**要么补到 4（浪费一点）、要么用 8 的图（浪费更多）**。**这个字段记录了当前图对应的实际批大小**。

**`get_prefill_warmup_token_sizes` 默认返回空列表**——**「基类不做 prefill 预热，具体的图策略由子类决定」**。

## 关键取舍

**源码事实：** `GraphRunner.__init__` 保存 model / ctx_mgr / device / 三份 config 与 `_runner_meta`；`__call__` 直接 `return self.model(**kwargs)`。

**源码事实：** `get_logits` / `update_model_metas` / `get_input_processor` 三处用 `hasattr(self.model, ...)` 做能力探测并退化。

**源码事实：** `_get_capture_batch_size_impl(max_batches)` 生成 1、2、4、8… 的倍增序列并最后追加 `max_batches`，带 `@functools.lru_cache`。

**源码事实：** `get_capture_batch_sizes` 优先用 `cache_config.cudagraph_capture_batch_sizes`（经 `normalize_cudagraph_capture_batch_sizes` 归一化后写回），否则用默认倍增序列。

**源码事实：** `prefill_preparation_scope` 用 `ContextVar` 标记预热中；docstring 写「Only ModelAgent warmup enters this scope, during startup or an explicit graph refresh. The CUDA runner may build missing piecewise plans here. Serving-time dummy ranks never capture.」；`finally` 里 reset token。

**源码事实：** `reset()` 的 docstring 写「Remove all graphs to prevent hanging on.」；`GraphRunnerMeta.padding_batch_size` 记录填充批大小。

**架构推论：** 「倍增采样点」是**「在内存成本与命中率之间取平衡」**的具体做法。**如果每个批大小都捕获，图的数量 = max_batches 个，每个图都占显存**；**如果只捕获 1 和 max，命中率太低**。**倍增序列的命中率在「对数尺度上均匀」这个假设下最优**。**这与 vllm、sglang 的默认策略一致**——**说明这是这个领域的共识做法**。

**架构推论：** 「ContextVar 而非全局布尔」是为了**「并发任务的状态隔离」**。**asyncio 里多个请求处理任务共享一个线程**，**普通全局变量会让一个任务的状态影响另一个**。**「任务局部状态用 ContextVar，进程级状态用普通变量」是 asyncio 编程的一条基本纪律**。

**架构推论：** 「`reset()` 避免退出挂起」揭示了**「资源清理的顺序问题」**。**CUDA graph 持有显存与 CUDA context，进程退出时销毁顺序不当会死锁**。**「主动在正常路径上释放，而不是依赖解释器退出时的清理」是所有持有底层资源的代码都该做的**。

**架构推论：** 「`hasattr` 能力探测」是**「弱契约」**。**它让模型可以「部分支持」这个接口，但代价是「拼错方法名不会报错，只会静默退化」**。**这与静态契约的 `OpsBackend` 形成取舍**——**前者灵活，后者安全**。

**架构推论：** 「`get_capture_batch_sizes` 把归一化结果写回 config」是**「惰性归一化 + 记忆化」**。**好处是「归一化只做一次」，代价是「这个方法有副作用，不是纯函数」**——**读代码的人容易忽略这一点**。

对 agent 工程最直接的价值有五条。其一，**「倍增采样点」**：agent 的模型服务若做图捕获，**批大小采样点该用倍增**。其二，**「ContextVar 做任务局部状态」**：agent 的并发请求处理里，**预热标记不能是全局变量**。其三，**「退出前主动释放图」**：agent 的服务热重启不能因为图未释放而挂起。其四，**「凑批要记录」**：agent 的批处理若为凑齐图而补空位，**必须知道补了多少**以便核算浪费。其五，**「能力探测是弱契约」**：agent 的模型适配层若用 `hasattr`，**必须有测试覆盖每个可选方法真的被调用了**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunner` | 图运行器基类 |
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunner.get_capture_batch_sizes` | 捕获批次列表（可配置覆盖） |
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunner.reset` | 移除所有图，避免退出挂起 |
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunner.get_logits` | 能力探测：模型无此法则退化 |
| `lmdeploy/pytorch/backends/graph_runner.py` | `GraphRunnerMeta` | 图运行器元数据（含填充批大小） |
| `lmdeploy/pytorch/backends/graph_runner.py` | `_get_capture_batch_size_impl` | 默认倍增捕获批次序列 |
| `lmdeploy/pytorch/backends/graph_runner.py` | `prefill_preparation_scope` | ContextVar 标记的预热作用域 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/backends/graph_runner.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/backends/graph_runner.py)
- [PyTorch 文档：CUDA Graphs](https://pytorch.org/docs/stable/notes/cuda.html#cuda-graphs)
- [NVIDIA 文档：CUDA Graphs](https://docs.nvidia.com/cuda/cuda-c-programming-guide/index.html#cuda-graphs)

## 与主核 / AI 的关系

lmdeploy 的 CUDA 图运行器与主核（多模态数据库内核）在「**把一串重复的操作固化下来以省掉每次的固定开销**」这个问题上同构，但两者的「固化对象」完全不同——**这个差别照出了两类系统的本质**。

**「固定开销」在数据库里是「查询规划的固定开销」，在推理里是「kernel 启动的固定开销」。**

**PostgreSQL 的一次简单查询，规划可能占了几十微秒到几百微秒**，**而执行本身可能只要几十微秒**——**所以 PG 引入了 prepared statement 与 plan cache**，**让重复执行同一查询时跳过规划**。**这与 CUDA graph 省掉 kernel 启动是完全同构的**。

**但两者的固化粒度天差地别。** **PG 的 plan cache 缓存的是「查询计划」——一个数据结构**；**CUDA graph 缓存的是「一整串 kernel 及其参数」——包括地址、尺寸、配置**。**前者是「逻辑复用」，后者是「物理复用」**。

**这个差别导致了完全不同的风险模式。** **plan cache 缓错了，最坏是「用了一个 suboptimal 的计划」，性能下降但结果正确**；**CUDA graph 缓错了，可能是「用错了内存地址」，结果是数值错误或崩溃**。**这正是 CUDA graph 对「形状固定」要求如此严格的原因**。

**主核在这一点上有一个更贴近 GPU 的先例：prepared statement 的「参数类型推断」与「通用计划」**。**PG 有一个有趣的机制：当同一 prepared statement 执行 5 次以上，它会尝试生成一个「通用计划」（generic plan），不再依赖具体参数值**。**这与 CUDA graph 的「为了固定形状而牺牲灵活性」是同一个方向的取舍**——**都是「用灵活性换复用」**。

**「倍增采样点」在数据库里没有直接对应，但有一个精神相似的：索引的「分层采样」。** **主核的向量索引在 IVF 之上做「粗排 + 精排」时，nprobe 的选择也是离散的几个档位**——**「在连续的参数空间里选有限的几个档位来覆盖典型场景」是同一思路**。

**「ContextVar 做任务局部状态」在主核里对应「会话局部状态与全局状态的分离」。** **PostgreSQL 的会话级 GUC（`SET` 参数）与会话状态存放在 `MyBackend`（后端局部结构）里，不是全局变量**——**这在多进程环境里是必须的**。**ContextVar 是 Python 版的同一件事**。

**「退出前主动释放图」在主核里对应「进程退出前要清理共享内存与信号量」。** **PostgreSQL 的 postmaster 在退出时要发信号给所有后端、让它们清理共享内存段**——**「不依赖 OS 的自动清理，而是显式有序地释放」是所有持有 OS 级资源的程序都该做的**。

**但主核有一个推理引擎不需要的负担，而推理引擎有一个主核不需要的负担。** **主核要处理「进程被 kill -9 之后共享内存段残留」**（要靠 `postmaster.opts` 里的记录清理）；**推理引擎要处理「GPU 显存不够时图捕获失败」**（要决定降级策略）。**「各自领域特有的运维负担」是这类系统差异的体现**。

对 agent 工程最直接的价值有五条。其一，**「倍增采样点」**：agent 的模型服务若做图捕获，批大小采样点该用倍增。其二，**「ContextVar 做任务局部状态」**：agent 的并发请求处理里，预热标记不能是全局变量。其三，**「退出前主动释放图」**：agent 的服务热重启不能因为图未释放而挂起。其四，**「凑批要记录」**：agent 的批处理若为凑齐图而补空位，必须知道补了多少以便核算浪费。其五，**「能力探测是弱契约」**：agent 的模型适配层若用 hasattr，必须有测试覆盖每个可选方法真的被调用了。
