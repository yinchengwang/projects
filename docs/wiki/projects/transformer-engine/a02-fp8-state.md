---
project: transformer-engine
feature: fp8-state
title: FP8 全局状态
page_type: feature
schema_version: 1
refs:
  - path: transformer_engine/pytorch/quantization.py
    symbols: [_update_amax_history, _compute_scaling_factor, _amax_and_scale_update, get_meta_tensor_key, is_fp8_available, is_nvfp4_available]
---
## 一句话职责

维护每个量化张量的 amax 历史与缩放因子，并且给每个「autocast 区域 × 前后向」组合分配独立的全局缓冲区键。

## 机制是什么

**FP8 缩放因子的计算是「历史依赖」的**——**不能只看当前张量，要看过去若干步的最大绝对值**。

**所以 TE 维护一份「amax 历史」**（**一个长度通常是 16 的环形缓冲**）：

- **每步**：**把当前 amax 写进历史**；
- **算 scale 时**：**从历史里取最大值或最近值**；
- **`max` 算法更稳但滞后，`most_recent` 更灵敏但可能抖动**。

**第二个要点是「4 种边界情况的显式处理」**——**`_default_sf_compute` 的 docstring 列了四种**：**amax=0 / amax 极小 / 正常 / amax=inf 或 nan**。**每种都有明确行为**。

**第三个要点是「全局缓冲区按 key 隔离」**——**不同 autocast 区域、不同 recipe、不同进程组、前向与反向，各自有独立的 amax 与 scale 缓冲**。**如果共用一个缓冲，**不同配置的量化会互相污染**。

## 怎么实现的

**`_update_amax_history` 是「环形缓冲」的实现**：

```python
def _update_amax_history(amax_history: torch.Tensor) -> torch.Tensor:
    """Update amax history and set next amax to zero."""
    if amax_history.shape[0] > 1:
        new_amax_history = torch.roll(amax_history, -1, 0)
        amax_history.copy_(new_amax_history)
    amax_history[0].fill_(0.0)
    return amax_history
```

**三步**：**`torch.roll(-1)` 把历史往前滚一格 → `copy_` 原地写回 → 槽位 0 清零等下一步填**。

**「原地操作（`copy_` 与 `fill_`）」**——**避免每步分配新张量**。

**「`@jit_fuser` 装饰器」**——**把这几个函数融合进 TorchScript / 编译路径**，**减少 kernel 启动次数**。

**`_default_get_amax_and_update_history` 展示两种算法**：

```python
if amax_compute_algo == "max":
    amax = torch.max(amax_history, dim=0).values
else:  # amax_compute_algo == "most_recent"
    amax = amax_history[0].clone()
```

**「`max` vs `most_recent`」**——**前面说过，稳与灵的取舍**。

**`_default_sf_compute` 的四种情况处理极完整**：

```python
sf = (fp8_max / amax) / (2**margin)
sf = torch.where(amax > 0.0, sf, scale)
sf = torch.where(torch.isfinite(amax), sf, scale)
sf = torch.where(torch.isinf(sf), torch.full_like(sf, _fp32_max), sf)
```

docstring 明确列出：

1. **`amax == 0`**：**无能为力，沿用旧 scale**（**或 1**）；
2. **`0 < amax < tiny_amax`**：**scale 会在 FP32 里变成 inf**，**设成 FP32_max**；
3. **`tiny_amax <= amax < FP32_max`**：**正常公式 `fp8_max / amax`**；
4. **`amax == inf` 或 `nan`**：**无能为力，沿用旧 scale**。

**「三种 `torch.where` 分别处理三种异常」**——**这比写一堆 if 更适合 GPU**（**没有分支发散**）。

**「`/ (2**margin)`」**——**margin 是安全余量**，**避免刚好顶到 FP8 最大值而溢出**。

**`get_meta_tensor_key` / `get_fwd_bwd_key` / `get_key_in_buffer` / `split_key_in_buffer` 是「键管理四件套」**：

```python
def get_meta_tensor_key(forward: bool = True) -> str:
    """Returns scaling key in `fp8_meta`."""
    if forward:
        return "scaling_fwd"
    return "scaling_bwd"

def get_fwd_bwd_key(forward: bool = True) -> str:
    """Convert bool `forward` to string."""
    return "forward" if forward else "backward"
```

**「`get_key_in_buffer` 把 autocast key 与前后向 key 拼起来」**：

```python
autocast_key = cls.get_unique_autocast_key(fp8_recipe, fp8_group)
fwd_bwd_key = cls.get_fwd_bwd_key(forward)
return f"{fwd_bwd_key}_{autocast_key}"
```

**「`split_key_in_buffer` 用 `key.split("_", 1)` 拆回来」**——**`maxsplit=1` 保证只拆第一个下划线**，**这样 autocast key 里可以含下划线**。

**「key 的构造与解析成对出现」是好的设计**——**保证「写入」与「查找」用同一个规则**。

**`get_buffer_info` 返回一个 key 存「模块在全局缓冲中的索引 + autocast 信息」**——**「每个模块需要知道自己的槽位在哪」**。

**`is_fp8_available` / `is_mxfp8_available` / `is_fp8_block_scaling_available` / `is_nvfp4_available` 四个能力探测**——**返回一个 `(bool, str)` 二元组**，**str 是「为什么不可用」的解释**。**这比只返回 bool 好**，**用户能知道缺什么**。

## 关键取舍

**源码事实：** `transformer_engine/pytorch/quantization.py`（2063 行）定义 `def _update_amax_history(amax_history)`（docstring「Update amax history and set next amax to zero.」，`torch.roll(amax_history, -1, 0)` 后 `amax_history.copy_(new_amax_history)`、`amax_history[0].fill_(0.0)`）、`@jit_fuser def _default_get_amax_and_update_history(amax_history, amax_compute_algo)`（`amax_compute_algo == "max"` 用 `torch.max(amax_history, dim=0).values`，否则用 `amax_history[0].clone()`）、`@jit_fuser def _default_sf_compute(amax, scale, fp8_max, margin, _fp32_max=...)`（docstring 列四种情况：amax==0 / 0<amax<tiny / tiny<=amax<FP32_max / amax==inf 或 nan；`sf = (fp8_max / amax) / (2**margin)` 加三个 `torch.where`）、`get_meta_tensor_key`（返回 `scaling_fwd` / `scaling_bwd`）、`get_fwd_bwd_key`、`get_key_in_buffer`（`f"{fwd_bwd_key}_{autocast_key}"`）、`split_key_in_buffer`（`key.split("_", 1)`）、`get_buffer_info`（返回 `buffer_index_and_autocast_key`）、四个 `is_*_available` 能力探测（返回 `(bool, str)`）。

**架构推论：** 「环形 amax 历史」是**「用有界历史换稳定缩放」**。**历史越长越稳但越滞后**——**这与主核的「指数移动平均统计信息」是同一类取舍**。

**架构推论：** 「用 `torch.where` 而非 if 处理边界」是**「GPU 上无分支」的纪律**。**这与主核的「CPU 上用 switch」形成对比**——**硬件不同，控制流形态不同**。

**架构推论：** 「`/ (2**margin)` 安全余量」是**「不要顶到边界」**。**这与主核的「fillfactor 留空洞」是同一思想**——**为未来的变化留余量**。

**架构推论：** 「key 的构造与解析成对」是**「协议要可双向」**。**这与主核的「编码与解码函数必须成对」是同一纪律**。

**架构推论：** 「能力探测返回 (bool, str)」是**「不仅要说能不能，还要说为什么」**。**这与 Triton 的两条共享内存错误消息是同一水平**。

**而有一处主核明显更强：「统计历史要能被查询」。** **TE 的 amax 历史是量化_state 的内部张量，**没有对外查询接口**；**PG 的 `pg_stat_statements` 把查询统计做成可查询视图**，**能看每次调用的耗时、缓存命中率**。

对 agent 工程最直接的价值有五条。其一，**「有界历史换稳定」**：agent 的速率限制与统计用滑动窗口。其二，**「GPU 上无分支用 where」**：agent 的条件逻辑要按执行硬件选形态。其三，**「不要顶到边界，留安全余量」**：agent 的资源上限要留 margin。其四，**「协议构造与解析成对」**：agent 的 key 生成与解析要共用规则。其五，**「能力探测要说为什么」**：agent 的能力检查要返回 (bool, 原因)。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `transformer_engine/pytorch/quantization.py` | `_update_amax_history` | 环形 amax 历史（roll + 原地写回） |
| `transformer_engine/pytorch/quantization.py` | `_default_get_amax_and_update_history` | max / most_recent 两种取 amax 算法 |
| `transformer_engine/pytorch/quantization.py` | `_default_sf_compute` | amax → scale（四种边界情况 + margin） |
| `transformer_engine/pytorch/quantization.py` | `get_meta_tensor_key` | `scaling_fwd` / `scaling_bwd` |
| `transformer_engine/pytorch/quantization.py` | `get_key_in_buffer` / `split_key_in_buffer` | 全局缓冲键的构造与解析 |
| `transformer_engine/pytorch/quantization.py` | `get_buffer_info` | 模块在全局缓冲中的索引 |
| `transformer_engine/pytorch/quantization.py` | `is_fp8_available` / `is_nvfp4_available` | 能力探测（返回 (bool, str)） |

## 参考

- [Transformer Engine 源码仓库](https://github.com/NVIDIA/TransformerEngine)
- [Transformer Engine 源码：transformer_engine/pytorch/quantization.py](https://github.com/NVIDIA/TransformerEngine/blob/main/transformer_engine/pytorch/quantization.py)
- [FP8 训练数值稳定性论文（arXiv:2303.17123）](https://arxiv.org/abs/2303.17123)
- [PyTorch `torch.where` 文档](https://pytorch.org/docs/stable/generated/torch.where.html)

## 与主核 / AI 的关系

Transformer Engine 的 FP8 状态层与主核（多模态数据库内核）在「**有界历史统计怎么支撑稳定的自动决策**」这个问题上同构——**而 PG 的统计系统是世界上最成熟的实现之一**。

**「环形 amax 历史」在主核里有极其精确的对应：PostgreSQL 的统计收集与指数移动平均。**

**PG 的 `pg_stat_statements` 记录每次查询的累计耗时、调用次数、共享缓冲命中数**——**这些是「有界历史统计」**（**可以通过 `pg_stat_statements_reset()` 清空重新开始**）。**PG 的 autovacuum 阈值判断也用「自上次 vacuum 以来的死元组比例」**——**又是一个有界历史**。

**「历史越长越稳但越滞后」在两边完全一致**。

**「`max` vs `most_recent` 两种算法」在主核里有精确对应：PostgreSQL 的 `ANALYZE` 采样 vs 实时统计。** **`max` 对应「用历史统计做规划」（**稳但可能过时**），**`most_recent` 对应「用当前采样做决策」（**灵敏但可能抖动**）**。

**「`torch.where` 处理边界而非 if」在主核里有非常有意思的对照：PostgreSQL 的 `coalesce` 与 NULL 处理。** **PG 的 SQL 里用 `COALESCE(a, 0)` 而不是 `IF a IS NULL THEN 0 ELSE a END`**——**「无分支的表达式」在 SQL 里是常态**，**因为便于优化器处理**。**TE 的 `torch.where` 是同一追求的 GPU 版本**。

**「margin 安全余量」在主核里有教科书级对应：PostgreSQL 的 `fillfactor`。** **PG 的 B-tree 页默认只填 90%，**留 10% 给后续插入**——**「不要填满，为未来留余量」**。

**TE 的 `/ (2**margin)` 是同一纪律在数值上的体现**——**不让 scale 把张量顶到 FP8 的最大值**。

**「key 构造与解析成对」在主核里有精确对应：PostgreSQL 的 `pq_send` 与 `pq_getmsg` 协议函数。** **PG 的每条协议消息都有「发送端」与「接收端」，**必须严格对称**——**否则协议错乱**。**TE 的 `get_key_in_buffer` 与 `split_key_in_buffer` 是同一纪律**。

**「能力探测返回 (bool, str)」在主核里有精确对应：PostgreSQL 的 `pg_settings` 的 `boot_val` 与 `source` 两列。** **PG 不只告诉你「参数值是多少」，还告诉你「它来自哪里」**——**「不只说能不能，还说为什么」**。

**而有一处主核明显更强：「统计历史要能被查询」。** **PG 的统计通过 `pg_stat_statements` / `pg_stat_activity` / `pg_stat_bgwriter` 等一系列视图暴露给用户**，**用户能直接 SELECT 查看**；**TE 的 amax 历史是 `FP8GlobalState` 的内部张量**，**没有对外的查询接口**。

**这对 agent 系统的启示很具体**：**agent 若用滑动窗口做速率限制、用历史统计做模型选择，**这些历史要能被查看**——**「为什么这个时刻选了这个模型」必须能追溯到当时的统计值**。

**「有界历史 + 自动决策」对 agent 还有一层价值**：**agent 的工具选择可以基于「最近 N 次调用的成功率与耗时」动态调整**，**而 TE 的 amax 历史管理是现成的模板**。

对 agent 工程最直接的价值有五条。其一，**「有界历史换稳定」**：agent 的速率限制与统计用滑动窗口。其二，**「无分支表达式按硬件选形态」**：agent 的条件逻辑要按执行环境选形态。其三，**「不要顶到边界，留安全余量」**：agent 的资源上限要留 margin。其四，**「能力探测要说为什么」**：agent 的能力检查要返回 (bool, 原因)。其五，**「统计历史要能被查询」**：agent 的自动决策要能追溯到当时的统计值。**
