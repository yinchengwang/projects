---
project: sglang
feature: model-loader
title: 权重加载
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/model_loader/loader.py
    symbols: [get_model_loader, DefaultModelLoader]
  - path: python/sglang/srt/model_loader/loader.py
    symbols: [BaseModelLoader, LayeredModelLoader, ShardedStateLoader]
---

# 权重加载

## 一句话职责

把磁盘上的模型权重变成 GPU 上可执行的模型：选对加载器、选对量化方案、决定权重搬运的时机与粒度。

## 机制是什么

模型加载看起来只是「读文件 → `load_state_dict`」，但在推理服务里它有三个真问题：

**问题一：权重从哪来、什么格式。** HF safetensors、GGUF、ModelOpt 量化包、远端实例的流式传输——**每种格式的搬运方式、量化处理、校验方式都不同**。**所以需要一族加载器，而不是一个函数。**

**问题二：什么时候加载。** 朴素做法是「启动时一次性加载完」。但这有两个问题：**启动慢**（一个 70B 模型从磁盘读要几分钟），以及**显存峰值高**（如果加载过程中同时存在原始权重与量化后权重，峰值是两倍）。

**问题三：加载粒度。** 整个模型一起加载，还是**按层加载**？按层加载能让「模型还没加载完就开始服务」成为可能。

**而最关键的是「什么时候真正生效」**——权重从磁盘到 GPU 有好几步（下载 → 读取 → 转到设备 → 量化 → 提交），**哪一步是「模型真正可用」的分界线**？

## 怎么实现的

**`get_model_loader` 是一串「特判优先」的分支**，它的判断顺序本身就说明了优先级：

```python
def get_model_loader(
    load_config: LoadConfig, model_config: Optional[ModelConfig] = None
) -> BaseModelLoader:
    """Get a model loader based on the load format."""

    if load_config.load_format == LoadFormat.DUMMY:
        return DummyModelLoader(load_config)

    if isinstance(load_config.load_format, type):
        return load_config.load_format(load_config)

    if model_config and model_config.quantization in ["auto-round-int8"]:
        logger.info("Using IncModelLoader due to AutoRound quantization config.")
        return IncModelLoader(load_config)
```

**第一个分支是 `DUMMY`——「加载一个空模型」。** 它的存在说明**「模型结构存在但权重是假的」是一种合法的运行模式**（测试、基准、压测 GPU 通信开销）。

**第二个分支最巧妙：`isinstance(load_config.load_format, type)`**——**如果 `load_format` 本身就是一个类，就直接用它当加载器**。**这让「自定义加载器」不需要改 sglang 的代码**——传一个类进去就行。**这是「开放扩展点」的标准做法：用「类型本身」作为「类型的实例」的替代方案**。

**第三个分支按量化方案分流**（`auto-round-int8` → `IncModelLoader`）。**注意它在判断 `load_format` 之后**——**「显式指定的加载格式」优先于「自动推导的量化方案」**。这个优先级很重要：**用户显式说了用什么格式，就不该被自动检测覆盖**。

**`modelopt` 的判断更复杂**，有两层：

```python
modelopt_workflow_requested = modelopt_config is not None and any((
    modelopt_config.checkpoint_restore_path,
    modelopt_config.checkpoint_save_path,
    modelopt_config.export_path,
))

# Online modelopt_fp4 converts weights through DefaultModelLoader unless the
# caller explicitly requests ModelOpt calibration/checkpoint/export work.
# Non-local loaders still own their weight transport path.
modelopt_fp4_online = (
    model_config
    and model_config.quantization == "modelopt_fp4"
    and not model_config._is_already_quantized()
    and not modelopt_workflow_requested
)
```

**注释解释了两条正交轴**：

- **「是否已经在 ModelOpt 的工作流里」**（`modelopt_workflow_requested`）——校准、存 checkpoint、导出，这些是 ModelOpt 的工具链职责，要用它自己的加载器；
- **「是否已经是量化过的」**（`_is_already_quantized()`）——**如果权重已经是 FP4 量化态，就不需要再转一次**。

**而 `modelopt_fp4_online` 的含义是「在线转 FP4」**：模型本身没量化，需要在加载过程中转换。**这种情况下走 `DefaultModelLoader`（它负责读原始权重），转量化只是它的一个后处理步骤**。**「在线转换」与「离线工具链」是两种完全不同的使用场景，用同一套加载器无法同时支持**——所以要分开判定。

**`model_optloader_allowed` 里有个额外的排除**：

```python
and load_config.load_format
not in (LoadFormat.RUNAI_STREAMER, LoadFormat.REMOTE_INSTANCE)
```

**「非本地的加载器自带自己的权重传输路径」**（注释原话）。**远程实例的权重根本不在本地磁盘上**，让 ModelOpt 的加载器去处理是没有意义的。**「加载器的能力边界要按「权重从哪来」划分，而不只按「怎么加载」划分」**——这是这一层设计的关键。

**`DefaultModelLoader` 的方法名揭示了「加载」被拆成了几个阶段**：

| 方法 | 阶段 |
|---|---|
| `download_model` | 把权重文件弄到本地 |
| `start_checkpoint_prefetch` | 预取 checkpoint |
| `initialize_model_for_startup` | 建立模型骨架（空权重） |
| `prepare_model_for_capture` | 为图捕获做准备 |
| `commit_model_weights` | **真正把权重落进去** |
| `load_weights_and_postprocess` | 加载并后处理 |
| `load_weights_only` | 只加载不后处理 |
| `postprocess_weights` | 后处理（量化、转换） |
| `restore_weights_before_loading` | 加载前把权重还原 |

**「`commit_model_weights` 是分界线」这一点非常重要。** 前面几步（下载、预取、初始化骨架、准备捕获）**都不影响模型正确性**，只是准备工作。**只有 `commit` 之后模型才能真正跑**。**这让「加载过程」可以是异步的、被分片的、被重试的**，而不影响服务的正确性。

**`initialize_model_for_startup` 与 `prepare_model_for_capture` 分成两步**——**「建骨架」与「为图捕获做准备」是两件事**：CUDA 图捕获要求模型的输入形状固定、参数布局确定，**这需要在权重落进去之前就把结构调好**。

**`restore_weights_before_loading` 的存在说明「加载会破坏现有状态」**——**重新加载权重前要先恢复到某个可加载的基线**。这在「热更新权重」的场景是必需的。

**`_filter_mtp_weights` 是一个具体的过滤器**：MTP（Multi-Token Prediction）是投机解码用的额外预测头，**在非投机解码场景下要过滤掉**（它们不在推理路径上，但会占显存与加载时间）。

**`_get_weights_iterator` / `_get_all_weights` / `resolve_model_weights` 构成「权重来源解析」链**——权重可能在一个目录里、也可能分散在多个分片里。

**`LayeredModelLoader(DefaultModelLoader)` 继承默认加载器**——**「分层加载」是在默认流程上加能力，而不是重写**。**`ShardedStateLoader` 则处理「分片状态」**——多机场景下每个节点只加载一部分权重。

**`QuantizedRLModelLoader(DefaultModelLoader)` 处理 RL 训练后的模型**——**它有一个 `_bind_method_to_cls(func, obj)` 这样的手法**，把方法绑到类上，**说明它需要在类层面覆写某些行为**。

## 关键取舍

**源码事实：** `get_model_loader` 的分支顺序是：`LoadFormat.DUMMY` → `isinstance(load_format, type)`（直接用该类）→ 量化方案 `auto-round-int8` → ModelOpt 相关判定 → 其余走默认。

**源码事实：** `modelopt_workflow_requested` 判据是 `checkpoint_restore_path` / `checkpoint_save_path` / `export_path` 任一非空；`modelopt_fp4_online` 判据是量化名为 `modelopt_fp4` 且 `not model_config._is_already_quantized()` 且未请求 ModelOpt 工作流。

**源码事实：** `model_optloader_allowed` 排除 `LoadFormat.RUNAI_STREAMER` 与 `LoadFormat.REMOTE_INSTANCE`，注释写「Non-local loaders still own their weight transport path」。

**源码事实：** `DefaultModelLoader` 的方法把加载拆成 `download_model` / `start_checkpoint_prefetch` / `initialize_model_for_startup` / `prepare_model_for_capture` / `commit_model_weights` / `load_weights_and_postprocess` / `load_weights_only` / `postprocess_weights` / `restore_weights_before_loading`。

**源码事实：** `_filter_mtp_weights` 过滤 MTP（投机解码）权重；`LayeredModelLoader` 与 `QuantizedRLModelLoader` 均继承 `DefaultModelLoader`。

**架构推论：** 「传一个类进来当加载器」是**最小的扩展点设计**。**不需要注册表、不需要装饰器、不需要改工厂函数**——只要满足 `BaseModelLoader` 的接口。**代价是「可用的加载器有哪些」在代码里不可见**，只能读文档或问用户。

**架构推论：** 「显式格式优先于自动量化」体现的是**「用户意图 > 系统推导」**。自动检测很方便，但**一旦用户显式指定了格式，自动逻辑就该让路**——否则用户会得到「我没要求却被改了」的结果，而且这类问题极难排查。

**架构推论：** 「在线转换 vs 离线工具链」的分离，说明**同一个「量化」概念在不同工作流里的责任归属不同**。**离线工具链拥有整个流程，在线转换只是加载流程里的一个后处理**。**把它们混在一个加载器里，会导致「导出 checkpoint 时用的是推理加载器」这种荒谬的错误**。

**架构推论：** 「准备阶段与提交阶段分离」是**让加载可异步化的前提**。**如果「加载」是一个不可分割的操作，那它就只能阻塞启动**；拆开后，「下载与预取可以在后台跑」「服务可以先起来再 commit」「失败可以只重试未提交的部分」都成为可能。**这与数据库的「先预分配再提交事务」是同一个模式**——**把不可逆的那一步单独隔离出来**。

**架构推论：** 「非本地的加载器自带传输路径」说明**加载器抽象的边界划在「权重来源」而非「加载动作」**。**远程实例的权重传输涉及协议、压缩、分片续传，这些与「怎么把权重放到 GPU 上」是两件事**。**抽象边界划错，就会出现「远程加载器要绕过主加载器的一半逻辑」的尴尬**。

对 agent 工程最直接的价值有五条。其一，**「准备与提交分离」**：agent 的模型加载可以后台进行，**服务先起来再就绪**。其二，**「显式配置优先于自动推导」**：agent 的模型配置里，**用户指定的加载方式不该被自动检测覆盖**。其三，**「扩展点用类本身表达」**：agent 若要支持自定义模型加载，传个类就行。其四，**「加载器边界按权重来源划分」**：agent 若要从远程拉模型，**传输路径与加载逻辑必须分开**。其五，**「恢复基线」**：agent 热更新模型权重时，**加载前要有明确的还原步骤**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/model_loader/loader.py` | `get_model_loader` | 加载器工厂（特判优先） |
| `python/sglang/srt/model_loader/loader.py` | `BaseModelLoader` | 加载器抽象基类 |
| `python/sglang/srt/model_loader/loader.py` | `DefaultModelLoader` | 默认加载器 |
| `python/sglang/srt/model_loader/loader.py` | `LayeredModelLoader` | 分层加载（继承默认） |
| `python/sglang/srt/model_loader/loader.py` | `ShardedStateLoader` | 分片状态加载 |
| `python/sglang/srt/model_loader/loader.py` | `QuantizedRLModelLoader` | RL 训练后模型的加载 |
| `python/sglang/srt/model_loader/loader.py` | `commit_model_weights` | 权重真正生效的分界线 |
| `python/sglang/srt/model_loader/loader.py` | `initialize_model_for_startup` | 建立模型骨架 |
| `python/sglang/srt/model_loader/loader.py` | `prepare_model_for_capture` | 为 CUDA 图捕获做准备 |
| `python/sglang/srt/model_loader/loader.py` | `restore_weights_before_loading` | 加载前还原基线 |
| `python/sglang/srt/model_loader/loader.py` | `_filter_mtp_weights` | 过滤投机解码的 MTP 权重 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/model_loader/loader.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/model_loader/loader.py)
- [sglang 文档：模型加载与量化](https://docs.sglang.ai/advanced_features/server_arguments.html)
- [Hugging Face：safetensors 格式说明](https://huggingface.co/docs/safetensors/index)

## 与主核 / AI 的关系

sglang 的权重加载与主核（多模态数据库内核）的「存储引擎打开」在形式上都是「把磁盘上的东西变成内存里的可执行结构」，但两者的困难点分布完全不同，而这决定了各自的机制重心。

**「权重在哪」与「数据在哪」的性质不同。** 主核的数据库文件在**本地磁盘**（或网络存储，但有自己的块层抽象），**加载路径是单一且固定的**；sglang 的权重可能来自本地 safetensors、GGUF、ModelOpt 包、远端实例的流式传输。**「来源多样」是推理引擎特有的复杂度**——这直接导致加载器要按来源分流，而且**「非本地加载器自带传输路径」成为一条边界规则**。

**「准备与提交分离」在数据库里几乎没有对应，因为数据库的打开是快速的。** 主核的 WAL 恢复是「加载前的准备」，但它**要么完全成功要么完全失败**，没有「提交」这一步。**sglang 的 `commit_model_weights` 之所以必要，是因为模型加载可能跨越很长时间且有多个阶段**——**「分界线」存在的唯一理由是「前后代价差异巨大」**：加载一个 70B 模型要几分钟，**不能让它成为「服务可用」的前置阻塞**。

**「按需求分层加载」两边都有，但粒度不同。** 主核的分层是**逻辑分层**（表空间 → 段 → 页）；sglang 的分层是**物理分层**（哪些层先加载、哪些后加载）。**「先加载热层、慢层后台补」这个思路在两边都成立**——数据库的「表级缓存预热」与推理的「层预取」是同一类优化。

**「显式配置优先于自动推导」两边都遵守，但表现形式不同。** 主核用 GUC 参数（`work_mem`、`shared_buffers`）**覆盖**自动选择；sglang 用「显式 load_format 优先于量化自动检测」。**共同点是「用户说的话比系统的猜测更重要」**——**这是所有「有自动优化」的系统的基本尊重**。

**「热更新要先还原基线」在数据库里有 WAL 回放与 checkpoint 恢复。** 但主核的恢复是**「重放到一致点」**（保证事务语义正确），sglang 的 `restore_weights_before_loading` 是**「回到一个可被覆盖的结构状态」**（保证加载不与残留状态冲突）。**前者关心语义正确性，后者关心内存布局的干净**。

**失败语义的差别值得注意。** 数据库打开失败就是打不开，服务起不来。**推理引擎的加载失败可以「降级」**：例如 `DummyModelLoader` 加载一个空模型——**结构存在、权重是假的，服务能起来、能接请求、能返回错误**。**这是「模型服务」与「数据库」的可用性模型差异**：数据库不可用就是全不可用，推理服务可以「起来但拒绝服务」。

对 agent 工程最直接的价值有五条。其一，**「准备与提交分离」**：agent 的模型加载可以后台进行，服务先起来再就绪。其二，**「显式配置优先于自动推导」**：agent 的模型配置里，用户指定的加载方式不该被自动检测覆盖。其三，**「扩展点用类本身表达」**：agent 若要支持自定义模型加载，传个类就行。其四，**「加载器边界按权重来源划分」**：agent 若要从远程拉模型，传输路径与加载逻辑必须分开。其五，**「可以降级为『空模型』」**：agent 的模型未就绪时，**服务本身可以正常起来并给出明确错误**，而不是整个进程挂掉。
