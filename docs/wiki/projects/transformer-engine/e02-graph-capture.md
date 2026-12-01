---
project: transformer-engine
feature: graph-capture
title: 图捕获
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/graph.py
    symbols: [make_graphed_autograd_function, _capture_backward_dw, _run_warmup_forward]
---
## 一句话职责

把前反向的计算图捕获成 CUDA Graph，重放时不再有 kernel 启动开销，并用静态输入缓冲区处理变化的张量地址。

## 机制是什么

**推理与训练的性能瓶颈之一是「kernel 启动开销」**——**每个小 kernel 从 CPU 发起到 GPU 执行有几十微秒延迟**。**一个 Transformer 层有几十个 kernel，**启动开销可能超过计算本身**。

**CUDA Graph 的解法是「把一串 kernel 捕获成一张图，**之后一次 `replay()` 就把整串发下去」**。**启动开销从 O(kernel 数) 降到 O(1)**。

**但 CUDA Graph 有一个硬约束**：**图里记录的是「内存地址」而非「张量对象」**。**所以每次重放必须把新输入拷进「捕获时的静态缓冲区」**。

**这就是 `static_input_surface` 的作用**——**一批固定的缓冲区**，**每次 forward 先 `copy_` 进去，再 `replay()`**。

**第二个要点是「reset 后不能再用」**——**`ensure_not_reset()` 在 forward 与 backward 里都调用**，**抛 RuntimeError**。**「图捕获对象有明确生命周期」**。

**第三个要点是「跨流同步」**——**如果图在单独的 stream 上 replay，**要先 `wait_stream` 等主流的输入准备好，**再让主流 `wait_event` 等图执行完**。

## 怎么实现的

**`make_graphed_autograd_function` 返回一个 `Graphed` autograd.Function**：

```python
def make_graphed_autograd_function(fwd_graph, bwd_graph, module_params,
        kwargs_keys, len_user_args, output_unflatten_spec,
        static_input_surface, static_outputs, static_grad_outputs,
        static_grad_inputs, returned_param_grad_clone_slots):
    is_reset = False

    def ensure_not_reset():
        """Reject replay after this callable's graph state has been released."""
        if is_reset:
            raise RuntimeError("This graphed callable has been reset and can no longer be used.")

    class Graphed(torch.autograd.Function):
        """Autograd function for graph replay."""

        @staticmethod
        def forward(ctx, skip_fp8_weight_update, cuda_graph_stream,
                    cuda_graph_event, *inputs):
            ensure_not_reset()
            ctx.is_first_module = FP8GlobalStateManager.is_first_fp8_module()
            ...
            # Copy values from new tensors into static tensors
            for i in range(len_user_args):
                if (isinstance(static_input_surface[i], torch.Tensor)
                    and static_input_surface[i].data_ptr() != inputs[i].data_ptr()):
                    static_input_surface[i].copy_(inputs[i])

            # Replay forward graph
            if cuda_graph_stream != torch.cuda.current_stream():
                cuda_graph_stream.wait_stream(torch.cuda.current_stream())
                with cuda_graph_stream:
                    fwd_graph.replay()
                if cuda_graph_event is not None:
                    torch.cuda.current_stream().wait_event(cuda_graph_event)
                else:
                    torch.cuda.current_stream().wait_stream(cuda_graph_stream)
            else:
                fwd_graph.replay()
```

**五个关键点**：

1. **`data_ptr()` 比较**——**只有当「新输入的地址与静态缓冲不同」时才 copy**。**如果调用方恰好传了静态缓冲本身，就省一次拷贝**；
2. **`copy_` 原地写**——**不换地址**，**因为图里记的是地址**；
3. **跨流分支**——**不同流时才做同步**，**同一流直接 replay**；
4. **`skip_fp8_weight_update`**——**第一个 FP8 模块才设置**，**避免每个模块都更新权重**（**与 [a01](a01-autocast.md) 的全局状态呼应**）；
5. **`@torch.autograd.function.once_differentiable`**——**明确声明只可微一次**。

**`_capture_backward_dw`**——**捕获权重梯度（`dw = dW`）**。**权重的梯度需要特殊处理**（**因为参数在多个 micro-batch 间共享**）。

**`_run_warmup_forward` / `_run_warmup_backward`**——**捕获前要「预热」**。**第一次执行会做 lazy 初始化（分配工作区、选算法），**这些不能进图**——**所以先跑几次预热，等状态稳定了再捕获**。

**「预热后再捕获」是本组最实用的一个工程细节**——**它保证图里只有「稳定态的执行」**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/graph.py`（1744 行）定义 `def make_graphed_autograd_function(fwd_graph, bwd_graph, module_params, kwargs_keys, len_user_args, output_unflatten_spec, static_input_surface, static_outputs, static_grad_outputs, static_grad_inputs, returned_param_grad_clone_slots)`，内含 `is_reset` 标志与 `ensure_not_reset()`（「Reject replay after this callable's graph state has been released.」抛 RuntimeError）、`class Graphed(torch.autograd.Function)`；`forward` 中 `ctx.is_first_module = FP8GlobalStateManager.is_first_fp8_module()`、`static_input_surface[i].copy_(inputs[i])`（先比较 `data_ptr()`）、跨流时 `cuda_graph_stream.wait_stream(...)` 后 `fwd_graph.replay()` 再 `current_stream().wait_event(...)`、`@torch.autograd.function.once_differentiable` 装饰的 `backward`；另有 `_capture_backward_dw` / `_run_warmup_forward` / `_run_warmup_backward` / `_returned_param_grad_clone_slots` 等。

**架构推论：** 「CUDA Graph 记地址而非张量」是**「捕获机制决定了内存布局不可变」**。**与 [b02](b02-linear.md) 的「工作区要在图捕获前分配」是同一约束的两面**。

**架构推论：** 「静态输入缓冲 + copy_ 而不是换指针」是**「用一次拷贝换整图启动开销的消除」**。**拷贝远比几十次 kernel 启动便宜**。

**架构推论：** 「reset 后不能用」是**「捕获对象有生命周期」**。**与 GPU 资源的显式释放纪律一致**。

**架构推论：** 「预热后再捕获」是**「lazy 初始化不能进图」**。**这与 [e01](e01-cpp-kernels.md) 的「工作区预分配」是同一原因**——**图捕获要求「一切都已确定」**。

**架构推论：** 「第一个 FP8 模块才更新权重」是**「全局状态变更只能发生一次」**。**这与上下文中「谁来做这件事」的显式归属是同一纪律**。

**而有一处主核明显更强：「图的捕获与重放要能被观测」。** **PG 有 `auto_explain` 能记录实际执行计划与耗时**，**TE 的图重放没有对外的耗时统计**。

对 agent 工程最直接的价值有五条。其一，**「用一次拷贝换启动开销消除」**：agent 的批量调用要攒成一批。其二，**「捕获机制决定内存布局不可变」**：agent 的批处理一旦开始就不能换结构。其三，**「预热后再固化」**：agent 的缓存要 warmup 后再使用。其四，**「全局状态变更只能发生一次」**：agent 的初始化要明确归属。其五，**「固化执行要能被观测」**：agent 的批处理要有耗时统计。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/graph.py` | `make_graphed_autograd_function` | 把前反向图封装成可重放的 autograd.Function |
| `transformer_engine/pytorch/graph.py` | `static_input_surface` | 静态输入缓冲（图记地址） |
| `transformer_engine/pytorch/graph.py` | `ensure_not_reset` | reset 后拒绝重放 |
| `transformer_engine/pytorch/graph.py` | `forward` 中的 `data_ptr()` 比较 | 地址相同则省一次拷贝 |
| `transformer_engine/pytorch/graph.py` | 跨流同步 | `wait_stream` / `wait_event` |
| `transformer_engine/pytorch/graph.py` | `_capture_backward_dw` | 权重梯度捕获 |
| `transformer_engine/pytorch/graph.py` | `_run_warmup_forward` / `_run_warmup_backward` | 捕获前预热 |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/graph.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/graph.py)
- [CUDA Graph 文档](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__GRAPH.html)
- [PostgreSQL `auto_explain` 文档](https://www.postgresql.org/docs/current/auto-explain.html)

## 与主核 / AI 的关系

TE 的图捕获与主核（多模态数据库内核）在「**把一串反复执行的操作固化下来以消除准备开销**」这个问题上同构——**而 PG 的 prepared statement 是最经典的例子**。

**「CUDA Graph 记地址而非张量」在主核里有极其精确的对应：PostgreSQL 的 prepared statement 的 plan 缓存。** **PG 缓存的是「计划树」**（**算子节点 + 参数位置**），**不是「这一次的查询文本」**——**所以每次执行要绑新参数**。**CUDA Graph 缓存的是「kernel 序列 + 内存地址」，**所以每次重放要拷新输入**。

**「静态输入缓冲 + copy_」与 PG 的「参数绑定」是同一机制的不同形态**。

**「预热后再捕获」在主核里有精确对应：PostgreSQL 的 custom plan → generic plan 转换。** **PG 的前 5 次执行用 custom plan（**根据实际参数值定制**），**之后才可能转成 generic plan**——**「先收集信息再固化」**。

**「reset 后不能用」在主核里有精确对应：PostgreSQL 的 plan cache 失效。** **DDL 变更后相关 plan 被 invalidate**，**下次执行要重新规划**——**「固化对象有生命周期与失效条件」**。

**「跨流同步」在主核里有精确对应：PostgreSQL 的并行查询的 `Gather` 节点。** **多个 worker 各自执行，**最后要在 Gather 处同步**——**「并行执行要有汇聚点」**。

**「第一个 FP8 模块才更新权重」在主核里有精确对应：PostgreSQL 的 `Barrier` 与 `CheckPoint`。** **检查点只能有一个进程做**，**其他进程等它完成**——**「全局状态变更的唯一归属」**。

**而有一处主核明显更强：「固化执行要能被观测」。** **PG 的 `auto_explain.log_analyze` 能记录实际执行耗时与行数**，**`pg_prepared_statements` 能看到缓存的语句**；**TE 的图重放没有对外的耗时与命中统计**。

**对 agent 的启示很直接**：**agent 若把高频流程固化（比如把常用工具链编成一条流水线），**必须能回答「这条固化流程跑了多少次、平均多久、什么时候失效」**。

对 agent 工程最直接的价值有五条。其一，**「用一次拷贝换启动开销消除」**：agent 的批量调用要攒成一批。其二，**「固化记的是地址/结构，不是值」**：agent 的固化流程每次要绑新数据。其三，**「预热后再固化」**：agent 的流程要 warmup 后再缓存。其四，**「固化对象要有失效条件」**：agent 的缓存要明确何时作废。其五，**「固化执行要能被观测」**：agent 的批处理要有耗时统计。**
