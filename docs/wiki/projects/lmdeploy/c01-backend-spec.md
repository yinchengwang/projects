---
project: lmdeploy
feature: backend-spec
title: 后端规格与实现
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/backends/base.py
    symbols: [OpsBackend, BuildSpec]
  - path: lmdeploy/pytorch/backends/selector.py
    symbols: [get_backend, init_backend]
---

# 后端规格与实现

## 一句话职责

定义「算子后端」这套抽象：一个**规格（BuildSpec）**描述「要什么」，一个**实现（Impl）**提供「怎么做」，后端负责把规格变成可用的算子实例。

## 机制是什么

lmdeploy 要在多种硬件上跑：NVIDIA CUDA、华为昇腾（Ascend）、沐曦（MACA）、燧原（CAMB）。**每种硬件的算子形态、块布局、缓存布局都不同。**

**最直接的解法是「每个后端继承一个抽象基类，实现所有方法」**——vllm 就是这么做的（`AttentionBackend` / `AttentionImpl`）。**但这有一个问题：不同后端支持的能力不一样，基类里塞满了「有的后端支持、有的不支持」的方法。**

**lmdeploy 选了另一条路：「BuildSpec + Impl」分离。**

- **`BuildSpec`** 是一份**声明**——「我要什么形状的块、什么 dtype、什么元数据类」；
- **`Impl`** 是**实现**——「实际怎么算」；
- **`OpsBackend.build_op(spec)`** 是**工厂**——「按规格造一个实现」。

**这个分离带来的关键好处是「类型安全」**。**`BuildSpec` 是泛型的**（`BuildSpec(Generic[ImplT])`），**类型参数是「产出的实现接口」**。**这意味着「用 A 后端的规格去问 B 后端要实现」在类型上就是错的**——**虽然运行时未必拦住，但至少类型签名表达了意图**。

**第二个好处是「规格可以被复用与组合」。** **同一份 BuildSpec 可以喂给不同的后端**，**也可以由不同的代码路径构造**——**规格是数据，实现是绑定**。

**第三个好处是「后端的默认行为可以分层」。** 注意 `OpsBackend` 里有一批方法**没有 `@abstractmethod`**：

- `get_v4_attention_metadata_cls()`：**默认返回 `V4AttentionMetadata`，只有做 V4 专属预计算的后端才覆盖**；
- `update_step_context(cls, step_context)`：**默认原样返回，注释说「attention meta should be built here」**；
- `model_build_context(ctx_mgr)`：**默认是个空的 context manager**（用 `yield` 什么都不做）；
- `device_count()`：**默认返回 `None`**；
- `support_ray()`：**默认返回 `False`**。

**「默认返回 False / None / 空上下文」而不是「抛异常」，是「能力探测」而非「能力强制」**。

## 怎么实现的

**`BuildSpec` 是一个空壳泛型类**：

```python
ImplT = TypeVar('ImplT')

class BuildSpec(Generic[ImplT]):
    """Build request whose type parameter is the result interface."""
```

**它只有一个 docstring，没有任何字段**——**这意味着它是「纯类型标记」**。**它的作用是给静态类型检查器看的**：**「build_op 的参数类型是 BuildSpec[X]，返回值是 X」**。**运行时它什么也不做**。

**这是一个很有意思的设计：「规格」在运行时是空的，在编译期是关键的**。**它把「这个后端支持哪种规格」这件事编码进了类型系统**，**而不需要任何运行时代价**。

**`OpsBackend` 的抽象方法清单就是「一个算子后端必须回答的问题」**：

```python
@staticmethod
@abstractmethod
def get_name() -> str:
@classmethod
@abstractmethod
def build_op(cls, spec: BuildSpec[ImplT], *, enable_deterministic: bool = False) -> ImplT:
@staticmethod
@abstractmethod
def get_attention_metadata_cls():
@staticmethod
@abstractmethod
def get_k_block_shape(block_size, num_heads, head_size, dtype) -> tuple[int, ...]:
@staticmethod
@abstractmethod
def get_v_block_shape(block_size, num_heads, head_size, dtype) -> tuple[int, ...]:
@classmethod
@abstractmethod
def get_cache_backend(cls) -> type[CacheBackend]:
```

**「块形状」是这里的重点**：`get_k_block_shape` 与 `get_v_block_shape` 返回 K 与 V 的**物理块布局**。**为什么 K 与 V 要分开问？** **因为有些硬件上 K 与 V 的块布局不同**（比如 V 可以压缩、或者两者用不同的量化格式）。**「K 与 V 的布局可以不同」是一个真实的硬件事实**——**所以接口不能假设它们一样**。

**「注意力元数据类」也是单独问的**——**不同后端需要的元数据不同**（FlashAttention 要 `cu_seqlens`，别的可能要别的）。**`get_attention_metadata_cls` 让「元数据类型」成为后端的一部分**。

**`build_op` 带一个 `enable_deterministic` 关键字参数**——**「要不要确定性模式」是构造算子时的选项，不是运行时开关**。**这说明确定性是「换一套实现」而不是「运行时参数」**——**因为确定性通常需要不同的 kernel**。

**`get_cache_backend` 返回一个 `CacheBackend` 类型**——**「缓存后端」与「算子后端」是分开的两个东西**。**算子后端决定「怎么算」，缓存后端决定「存哪、什么布局」**。**这两件事在硬件上确实可以独立选择**（比如算子用 CUDA 的、缓存用自己的管理）。

**`build_communicator` 与 `build_graph_runner` 都是 `@staticmethod` 且带延迟导入**：

```python
@classmethod
def build_communicator(cls, cpu_group, device_group, dist_config, *, group_name='tp'):
    from .communicator import build_communicator
    ...
@staticmethod
def build_graph_runner(model, model_config, cache_config, backend_config, device):
    from .graph_runner import GraphRunner
    return GraphRunner(...)
```

**方法体内 `from .xxx import` 是「函数内延迟导入」**——**这是打破循环导入的标准手法**。**注意注释里写的「文件尾部再导出 + 函数内延迟 import 共同绕开循环导入」在 vllm 里也出现过**——**两个项目在这个坑上踩过同一条路**。

**`selector.py` 的后端选择逻辑异常简单**：

```python
def _get_backend() -> type[OpsBackend]:
    device_mgr = get_device_manager()
    device_ctx = device_mgr.current_context()
    device_type = device_ctx.device_type

    if device_type == 'cuda':
        from .cuda import CudaOpsBackend
        return CudaOpsBackend
    if device_type == 'ascend':
        from .ascend import AscendOpsBackend
        return AscendOpsBackend
    ...
    else:
        raise RuntimeError(f'Unsupported device type: {device_type}')
```

**「每个分支里才导入具体后端」——这是「延迟导入」的第二层用法**：**不用的后端根本不会被 import**。**这在多后端项目里是必需的**——**昇腾后端要导入昇腾专有库，在 NVIDIA 机器上导入会直接失败**。

**「选择依赖『设备上下文』而不是全局变量」**——`get_device_manager().current_context()` 说明设备类型是**上下文状态**。**这比全局变量好：同一个进程里可以同时存在多种设备上下文**。

**`get_backend(device_type=None)` 支持显式指定**——**「不指定就用当前的」**。**这个签名兼顾了「内部自动选」与「外部显式选」**。

**`init_backend(device_type)` 是「取后端并初始化」**——**「取」与「初始化」分成两个动作**，**说明后端的初始化可能有副作用（编译 kernel、分配显存）**，**不该在「取」的时候发生**。

**注意文件头的版权声明**：

```python
# Copyright (c) OpenMMLab. All rights reserved.
# modify from:
# https://github.com/vllm-project/vllm/blob/main/vllm/attention/backends/abstract.py
```

**「modify from vllm 的 attention/backends/abstract.py」**——**这说明 lmdeploy 的后端抽象是从 vllm 改的**。**但改动的方向是「从继承改成规格/实现分离」**——**这本身就是对这个设计决策的最好论证**：**「同样的问题，两个项目给出了不同的答案，而 lmdeploy 的答案更好」**。

## 关键取舍

**源码事实：** `BuildSpec(Generic[ImplT])` 是空壳类，只有 docstring「Build request whose type parameter is the result interface」；`ImplT = TypeVar('ImplT')`。

**源码事实：** `OpsBackend` 的抽象方法含 `get_name` / `build_op(spec, *, enable_deterministic=False)` / `get_attention_metadata_cls` / `get_k_block_shape` / `get_v_block_shape` / `get_cache_backend`。

**源码事实：** `get_v4_attention_metadata_cls()` 非抽象，默认返回 `V4AttentionMetadata`，docstring 写「backends with V4-specific pre-computation should override this to return their subclass」。

**源码事实：** 非抽象方法含 `update_step_context`（默认原样返回，注释「attention meta should be built here」）、`model_build_context`（默认空 context manager）、`device_count`（默认 `None`）、`support_ray`（默认 `False`）、`build_communicator` / `build_graph_runner`（均函数内延迟导入）。

**源码事实：** `selector.py` 的 `_get_backend()` 按 `device_ctx.device_type` 分支返回 `CudaOpsBackend` / `AscendOpsBackend` / `MacaOpsBackend` / `CambOpsBackend`，否则抛 `RuntimeError`；每个分支内才 import 具体后端。`get_backend(device_type=None)` 支持显式指定，`init_backend(device_type)` 取后端并调用 `backend.init()`。

**源码事实：** `base.py` 头部注释「modify from: https://github.com/vllm-project/vllm/blob/main/vllm/attention/backends/abstract.py」。

**架构推论：** 「BuildSpec 是纯类型标记」是**「用类型系统表达约束而不付运行时代价」**的典范。**它不携带任何数据，但保证了「A 后端的规格不能喂给 B 后端」这件事在类型上可见**。**代价是「规格」在运行时是空的，调试时看不出规格的具体内容**——**要看代码才知道要了什么**。

**架构推论：** 「默认实现而非抽象方法」是**「能力探测」的设计**。**`support_ray()` 默认 False、`device_count()` 默认 None**——**这让「基类」同时承担了「能力声明」的角色**。**代价是「忘记覆盖某个默认方法」会静默得到错误的行为**（比如某后端其实支持 ray 但忘了覆盖，于是 ray 集群起不来）。**「默认 False」比「默认抛异常」更常见，但更危险**。

**架构推论：** 「K 与 V 的块形状分开问」揭示了**「硬件布局的自由度」**。**如果强行假设 K 与 V 布局相同，就没法支持 V 压缩、不对称量化这类优化**。**「接口的形状要覆盖硬件的真实自由度」是抽象设计的黄金准则**——**多一个参数换一种硬件能力，值**。

**架构推论：** 「延迟导入的两层用法」——**选择器按需导入后端、工厂方法内延迟导入依赖**——是**「多后端项目的必需品」**。**昇腾后端要 import 昇腾专有库，在 NVIDIA 机器上顶层 import 会直接崩**。**代价是「import 错误会在运行时才暴露而不是启动时」**。

**架构推论：** 「取后端」与「初始化后端」分成两个动作，说明**初始化有副作用且不便宜**（编译 kernel、分配工作空间）。**「获取」应该是廉价的、可重复的；「初始化」是昂贵的一次性动作**——**这个分离让「什么时候初始化」成为一个可决策的点**。

对 agent 工程最直接的价值有五条。其一，**「规格与实现分离」**：agent 若要支持多种推理后端，**「要什么」与「怎么做」分开能大幅降低适配成本**。其二，**「能力用默认实现表达」**：agent 的后端适配层应该提供「默认不支持」的基线。其三，**「接口形状要覆盖硬件真实自由度」**：agent 若要支持 K/V 不对称压缩，接口不能假设它们一样。其四，**「延迟导入是多后端项目的必需品」**：agent 的插件式后端不能顶层 import。其五，**「获取与初始化分离」**：agent 的后端热切换需要「取得到但没初始化」这个状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/backends/base.py` | `BuildSpec` | 泛型规格标记（类型参数为产出接口） |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend` | 算子后端抽象基类 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.build_op` | 按规格造实现（含确定性开关） |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.get_k_block_shape` | K 的物理块布局 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.get_v_block_shape` | V 的物理块布局（可与 K 不同） |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.get_attention_metadata_cls` | 注意力元数据类 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.get_cache_backend` | 缓存后端提供者 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.get_v4_attention_metadata_cls` | V4 元数据类（默认可覆盖） |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.update_step_context` | 每步更新 step 上下文 |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.build_communicator` | 构造设备通信器（延迟导入） |
| `lmdeploy/pytorch/backends/base.py` | `OpsBackend.build_graph_runner` | 构造图运行器（延迟导入） |
| `lmdeploy/pytorch/backends/selector.py` | `get_backend` | 按设备类型取后端 |
| `lmdeploy/pytorch/backends/selector.py` | `init_backend` | 取后端并初始化 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/backends/base.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/backends/base.py)
- [lmdeploy 源码：lmdeploy/pytorch/backends/selector.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/backends/selector.py)
- [lmdeploy 文档：后端配置](https://lmdeploy.readthedocs.io/en/latest/index.html)

## 与主核 / AI 的关系

lmdeploy 的 BuildSpec/Impl 分离与主核（多模态数据库内核）在「**如何支持多种存储引擎 / 多种执行策略**」这个问题上有精确的对照，而 lmdeploy 的做法恰好点出了主核可以借鉴的一点。

**「规格与实现分离」在数据库里的对应是「存储引擎接口」。** PostgreSQL 的 `TableAm`（表访问方法）与 `IndexAm`（索引访问方法）是一组「**能力声明 + 函数指针表**」的结构：每个存储引擎实现一套回调，PostgreSQL 通过这张表来调用。**这与 `OpsBackend` 的抽象方法表是同一个模式**——**「一组回调就是插件契约」**。

**但 PostgreSQL 的函数指针表是「运行时的多态」，lmdeploy 的 BuildSpec 是「编译期的多态」。** PostgreSQL 的 `TableAm` 实例在运行时被间接调用，**「这个引擎支持什么」靠 `relam` 字段与一堆 `amcanxxx` 布尔位表达**；lmdeploy 的 `BuildSpec(Generic[ImplT])` 让「规格类型」与「产出类型」在编译期绑定。**「运行时的能力位」vs「编译期的类型参数」是两种表达同一件事的方式**。

**主核目前是「单引擎」的**，所以它不需要这个抽象层——**但它的可插拔点应该放在哪里，是值得从这个对比里借鉴的**。**如果主核将来要支持「不同的存储引擎 / 不同的索引实现」，那么「规格与实现分离」比「一个大抽象基类 + 一堆能力布尔位」更好扩展**——**因为规格类型本身就是文档**。

**「K 与 V 的块形状分开问」在数据库里的对应是「行格式与页格式分开」。** PostgreSQL 里，一行的内部格式（tuple format）与它所在的页格式（page layout）是两回事——**行里有头部、有可能被 TOAST 出去的字段，页里是定长的槽位数组**。**「两者形状不同」是存储引擎的常态**。

**「延迟导入」在数据库侧对应「扩展的动态加载」。** PostgreSQL 的扩展（extension）机制要求「只有真正用到才 dlopen」——**否则装一堆用不上的扩展会拖慢启动、还可能因为缺库而失败**。**lmdeploy 的「按需 import 后端」是同一个道理**，**而主核若要支持可插拔的存储引擎，也必须这样做**。

**「获取与初始化分离」在数据库里对应「连接与事务分离」。** 拿到一个连接（`get_backend`）是廉价的；开始一个事务（`init_backend`）才有实际开销。**「把廉价的获取与昂贵的启动分开」是所有资源管理系统的通用分层**。

对 agent 工程最直接的价值有五条。其一，**「规格与实现分离」**：agent 若要支持多种推理后端，「要什么」与「怎么做」分开能大幅降低适配成本。其二，**「能力用默认实现表达」**：agent 的后端适配层应该提供「默认不支持」的基线。其三，**「接口形状要覆盖硬件真实自由度」**：agent 若要支持 K/V 不对称压缩，接口不能假设它们一样。其四，**「延迟导入是多后端项目的必需品」**：agent 的插件式后端不能顶层 import。其五，**「获取与初始化分离」**：agent 的后端热切换需要「取得到但没初始化」这个状态。
