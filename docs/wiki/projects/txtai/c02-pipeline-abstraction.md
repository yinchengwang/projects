---
project: txtai
feature: pipeline-abstraction
title: Pipeline 与组件工厂
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/pipeline/base.py
    symbols: [Pipeline, batch]
  - path: src/python/txtai/pipeline/factory.py
    symbols: [PipelineFactory, get, create, list]
---
## 一句话职责

用「只要求实现 `__call__`」的 `Pipeline` 基类和 `PipelineFactory` 的动态发现/解析机制，把 txtai 里所有模型与任务统一成一种可配置、可枚举、可替换的 callable 组件。

## 机制是什么

**`Pipeline` 基类只有 23 行，是刻意极小的接口**。docstring 原文：`Base class for all Pipelines. The only interface requirement is to define a __call___ method.`——注意原文把 `__call__` 写成了 `__call___` 三个下划线，这是源码里的真实笔误，但语义很清楚：唯一接口要求就是可调用。类里没有 `__call__` 的抽象定义，也没有 `NotImplementedError`，因为 txtai 的约定是「继承 `Pipeline` 并实现 `__call__`」，Python 鸭子类型天然允许直接调用。

**基类唯一提供的是 `batch(data, size)`**：`return [data[x : x + size] for x in range(0, len(data), size)]`，docstring 说明 `list of evenly sized batches with the last batch having the remaining elements`。这是一个纯静态切片工具，不依赖任何实例状态，却被放在基类上——所有管线都可以直接用 `self.batch(...)` 做批处理，不必各自实现一遍。

**`PipelineFactory` 提供三件事：发现（`list`）、解析（`get`）、实例化（`create`）**。这三层分离让「有哪些可用管线」「给定名字对应哪个类」「怎么把配置变成实例」变成三个独立问题。

**`list()` 用 `inspect` 动态发现**，而不是维护注册表。它先 `pipeline = sys.modules[".".join(__name__.split(".")[:-1])]` 拿到包名对应的模块对象（即 `txtai.pipeline`），然后 `for x in inspect.getmembers(pipeline, inspect.isclass)` 遍历其中所有类。入选条件是 `issubclass(x[1], Pipeline) and [y for y, _ in inspect.getmembers(x[1], inspect.isfunction) if y == "__call__"]`——既是 `Pipeline` 子类、又确实定义了 `__call__` 函数。结果 `pipelines[x[0].lower()] = x[1]` 用小写类名做短名。这意味着**只要把新 Pipeline 子类导出到 `txtai.pipeline` 包命名空间，它自动出现在可枚举清单里**，无需任何手动注册。

**`get(pipeline)` 有本地/自定义两条路径**：`if "." not in pipeline: return PipelineFactory.list()[pipeline]`——短名（如 `"rag"`、`"embeddings"`）从动态清单里查；含点号的名字则 `return Resolver()(pipeline)` 走完整 Python 路径导入。`Resolver.__call__` 会按点分路径 `__import__` 并逐段 `getattr`，这里没有传 `base=Pipeline`，所以自定义管线不强制继承基类——这是有意的宽松。

**`create(config, pipeline)` 把配置应用到类**：先 `pipeline = PipelineFactory.get(pipeline)`，然后 `return pipeline if isinstance(pipeline, (types.BuiltinFunctionType, types.FunctionType)) else pipeline(**config)`。注释原文 `# Return functions directly, otherwise create pipeline instance`——允许工厂直接返回函数（不实例化），这对轻量自定义管线很实用。

## 怎么实现的

**工厂的模块顶部导入了 `inspect`、`sys`、`types` 三个标准库，加一个内部的 `Resolver`**。整套实现 77 行，没有缓存、没有锁、没有插件元数据。`list()` 每次调用都会重新 `inspect.getmembers` 一遍——这带来一个隐含性质：如果在运行时往 `txtai.pipeline` 模块动态注入新类，下一次 `list()` 就能看到它，不需要重启。

**`get()` 的分支完全由字符串里有没有点号决定**：`"rag"` → 走 `list()["rag"]`，找不到就抛 `KeyError`；`"myapp.pipelines.MyPipeline"` → 走 `Resolver()`，找不到或导入失败则由 Resolver 抛出 `ImportError`。这是一种「约定优于配置」的命名协议：短名用于内置，全限定名用于扩展，两者不冲突。

**`create()` 对函数与类的分派用 `isinstance` 元组判断**：`(types.BuiltinFunctionType, types.FunctionType)` 覆盖内置函数与普通 Python 函数；其他可调用对象（包括 `functools.partial`、带 `__call__` 的实例、类）都走 `pipeline(**config)`。注意类也是 callable，所以 `pipeline(**config)` 对类就是构造实例——这一段同时处理了「get 返回函数」与「get 返回类」两种结果，代码只有一行。

**这条抽象在整个 txtai 里的位置**：`RAG` 继承 `Pipeline`（`from ..base import Pipeline`），`HFTrainer` 继承 `Tensors` 而 `Tensors` 继承 `Pipeline`，`Workflow`/`Task` 则是另一套不依赖 Pipeline 的抽象。`Embeddings` 本身不继承 Pipeline，但可以通过 `PipelineFactory.create` 包装成管线使用。工厂的 `list()` 之所以用 `inspect.isclass` + `issubclass`，就是为了把 txtai 官方内置管线（Embeddings、RAG、Extractor、Summarizer、Questions、Similarity、ObjectExtractor、TextClassifier、Translation、Threshold…）一网打尽。

**`batch()` 的使用模式**：它假设 `data` 支持 `len()` 与切片，`[data[x:x+size] for x in range(0, len(data), size)]` 对 list/tuple/numpy 都适用，但对生成器不适用。这是与 `Workflow.chunk()` 的关键区别——后者专门处理生成器输入（`if hasattr(elements, "__len__") and hasattr(elements, "__getitem__")` 走切片，否则逐元素累积）。两个批处理工具各管一种数据形态，不能混用。

**工厂与 RAG/Workflow 的调用关系**：`RAG.load()` 里用 `GenerationFactory.method(path, task)` 判定生成框架，这条工厂与 `PipelineFactory` 是同一套「名字 → 实现」的思路——`short name` 走内置分支、未知名字走 `Resolver()` 自定义解析；`HFTrainer` 则通过 `self.prepare(task, ...)` 把 `language-generation`、`question-answering`、`sequence-sequence` 等任务映射到不同的 `Texts`/`Questions`/`Sequences`/`Labels` 数据处理器，再由 `self.model()` 选择 `AutoModelForCausalLM`/`AutoModelForQuestionAnswering`/`AutoModelForSeq2SeqLM` 等类。也就是说 txtai 里「工厂 + 动态发现」不是只用于 Pipeline 一处，而是贯穿生成、训练、向量、评分、数据库、Agent 各个子系统的统一装配模式——理解了 `PipelineFactory.get/create/list` 三个方法，就理解了整库的扩展点布局。

## 关键取舍

**源码事实：** `src/python/txtai/pipeline/base.py`（23 行）的 docstring 原文为 `Base class for all Pipelines. The only interface requirement is to define a __call___ method.`；唯一方法 `batch(self, data, size)` 的实现是 `return [data[x : x + size] for x in range(0, len(data), size)]`。`src/python/txtai/pipeline/factory.py`（77 行）中 `get()` 的分支是 `if "." not in pipeline: return PipelineFactory.list()[pipeline]; return Resolver()(pipeline)`；`create()` 的分派是 `return pipeline if isinstance(pipeline, (types.BuiltinFunctionType, types.FunctionType)) else pipeline(**config)`；`list()` 的发现条件是 `issubclass(x[1], Pipeline) and [y for y, _ in inspect.getmembers(x[1], inspect.isfunction) if y == "__call__"]`，键为 `x[0].lower()`。

**架构推论：** 「只要求 `__call__`」把接口压缩到 Python 的最小公共面——任何 callable 都能当管线用，学习成本为零；代价是基类不提供任何强制校验，拼错方法名要到调用时才发现（docstring 里的 `__call___` 笔误也侧面说明这一点）。

**架构推论：** 「`inspect` 动态发现」免去了注册表维护，新类只要导出到包命名空间就可枚举；代价是每次 `list()` 都重新反射，且依赖包 `__init__.py` 的导出完整性——未导出的子类不会被发现。

**架构推论：** 「短名内置 / 点号自定义」用字符串形态做路由，无需额外配置字段；但短名查找失败抛 `KeyError` 而不是友好的 `ImportError`，错误信息对终端用户不够可操作。

**架构推论：** 「函数直接返回、类才实例化」让工厂同时支持重逻辑管线与轻量函数，一行分派覆盖两种形态；`batch()` 只支持可切片序列，与 `Workflow.chunk()` 的生成器分支形成互补而非重复。

**架构推论：** `list()` 每次调用都重新反射包命名空间，因此运行时注入的新类立即可见；这既是扩展性优点（无需重启）也是不确定性来源（导出面变化会改变可枚举清单），要求包的 `__init__.py` 成为显式契约。

**而有一处主核明显更强：** 主核 `engine/db/` 用 `engine/db/include/db.h` 与公开 API 前缀 `db_<模态>_<动作>` 把所有能力显式列在头文件里，新增入口有命名规范、分层门禁 `tools/check_deps.sh` 与 `-Werror` 编译门禁兜底；txtai 的 `PipelineFactory.list()` 靠运行时反射，接口是否完整取决于模块导出状态，既没有静态清单也没有「这个管线支持哪些参数」的描述能力。agent 若要枚举可用工具，前者可静态检查，后者只能运行时试错。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/pipeline/base.py` | `Pipeline` | 极小基类（23 行） |
| `src/python/txtai/pipeline/base.py` | `batch` | 等长切片批处理 |
| `src/python/txtai/pipeline/factory.py` | `PipelineFactory` | 管线工厂（77 行） |
| `src/python/txtai/pipeline/factory.py` | `get` / `create` / `list` | 解析、实例化、动态发现 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [txtai Pipeline 文档](https://docs.txtai.io/latest/pipelines)
- [Python inspect 模块官方文档](https://docs.python.org/3/library/inspect.html)

## 与主核 / AI 的关系

txtai 的 Pipeline 抽象与主核的 SPI/访问方法层都在解决「让实现可替换」，但方向相反。主核 `engine/db/src/spi/` 与 `engine/db/include/db.h` 把能力写成一组命名严格的函数（公开前缀 `db_<模态>_<动作>`），实现藏在 `storage/`、`index/`、`modalities/` 各层，靠 `check_deps.sh` 保证依赖方向；txtai 反过来——接口只是 `__call__`，实现通过 `inspect.getmembers` 从包命名空间里「捞」出来。

**逐项对照：** `PipelineFactory.list()` 对应主核的注册表 `registry.c` 与 `pg_am` 风格的能力目录，但主核的目录带静态能力标志（如索引能否支持某类排序），txtai 的清单只有类名→类对象；`get()` 的点号解析对应主核通过函数名查 SPI 的过程；`create()` 的 `pipeline(**config)` 对应主核各模态的 `*_create(DB*, config)` 入口；`batch()` 对应主核的 `db_batch_*` 批量接口。主核 `EXPLAIN` 与 `pg_settings.source` 风格的「可查询的配置来源与执行路径」，在 txtai 里没有——`Pipeline` 对象只暴露配置，不暴露「这个配置从哪来、实际跑了哪条分支」。

对 agent 工程最直接的五条启示。其一，**接口薄到只有一个动词**时，任何第三方 callable 都能接入，生态扩展成本最低；其二，**动态发现要用导出面做契约**，包 `__init__.py` 必须显式声明「哪些类算内置管线」；其三，**命名路由要区分内置与扩展**（短名 vs 点号全路径），并保持错误信息可操作；其四，**批处理工具要按数据形态分家**（可切片 vs 生成器），不要强行统一；其五，**可枚举性之外还需要能力描述**——agent 选择工具时不仅要看「有哪些」，还要像主核那样能问「这个工具支持什么、配置从哪来」，否则只能运行时试错。
