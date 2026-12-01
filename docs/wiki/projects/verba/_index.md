---
project: verba
page_type: overview
display_name: Verba
repo: https://github.com/weaviate/verba
license: BSD-3-Clause
language: Python
stars: 7688
stars_as_of: 2026-11-23
refs:
  - path: goldenverba/components/interfaces.py
    symbols: [VerbaComponent, Reader]
  - path: goldenverba/components/retriever/WindowRetriever.py
    symbols: [WindowRetriever]
  - path: goldenverba/verba_manager.py
    symbols: [VerbaManager]
---
## 一句话职责

Weaviate 官方的用户友好 RAG UI：把五种 RAG 组件做成可枚举、可选择、带能力探测的配置目录。

## 机制是什么

**Verba 的价值在于「把 RAG 的五种组件做成可枚举、可选择、可配置的能力目录」**，**并显式暴露「这个组件现在能不能用」**。

**核心抽象在 `components/interfaces.py`**：

- **`VerbaComponent`**：**所有组件的基类**，**带 `get_meta()` / `check_available()`**；
- **五种组件接口**：`Reader` / `Embedding` / `Chunker` / `Retriever` / `Generator`；
- **每种组件有若干实现**（**Reader 7 种、Chunker 8 种、Embedder 8 种、Retriever 1 种、Generator 9 种**）。

**独特点在于「能力元数据是一等公民」**：**`get_meta()` 返回 `name` / `variables`（需要的环境变量）/ `library`（需要的库）/ `description` / `type` / `config`（配置 schema）/ `available`（当前环境是否满足依赖）**，**前端直接根据 `available` 决定组件是否可选**。

**第二个独有面是 `VerbaManager`**（827 行）——**「管理所有组件」的总控**，**配套 `components/managers.py`（1289 行）的五个 manager 与 Weaviate 连接管理**。

**第三个独有面是 `WindowRetriever`**——**检索 chunk 后按「窗口」把相邻 chunk 加入上下文**，**只对高分 chunk 应用窗口**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 组件接口与元数据（2 篇）**、**B 读取与切分（2 篇）**、**C 嵌入与检索（2 篇）**、**D 生成与编排（2 篇）**、**E 存储与服务（2 篇）**。

**A 组讲「组件抽象」。** 接口那一篇讲 **`VerbaComponent.get_meta()` / `check_available()` 双列表检查**，*config 用 `model_dump()` 序列化给前端生成表单*，*五种组件继承同一基类*。文档与块那一篇讲 **`Document` 构造时按 `MAX_BATCH_SIZE=500000` 分批做 spaCy NLP**，*`Chunk` 的 `content`/`content_without_overlap` 双字段（检索 vs 展示）*，*pca 可视化坐标字段*。

**B 组讲「读取与切分」。** 读取器那一篇讲 **`BasicReader` 一个 reader 支持 20+ 扩展名、按扩展名分派**，*requires_library 显式声明驱动 UI 置灰*，*GitReader 单独处理代码仓库*。切分器那一篇讲 **八种 Chunker**，*`RecursiveChunker` 的分隔符含中文标点*，*`SemanticChunker` 用 `suppress(Exception)` 优雅降级可选依赖*。

**C 组讲「嵌入与检索」。** 嵌入器那一篇讲 **八种 Embedder**，*key/url 优先级链*，*构造时 `get_models()` 动态发现模型*，*环境有的配置不重复填*。窗口检索那一篇讲 **混合检索 + 按文档分组 + 归一化 + 按阈值扩展窗口**，*window/threshold 的 clamp 边界保护*，*chunk_id 连续假设*，*指出归一化 max==min 除零缺陷*。

**D 组讲「生成与总控」。** 生成器那一篇讲 **九种 Generator**，*`context_window=10000` 声明约束供编排层用*，*本地 Ollama 一等实现*。组件总控那一篇讲 **`VerbaManager` 组合持有五个 manager + 存储 manager**，*启动时 verify_* 依赖自检*，*固定 UUID 定位配置*，*connect 后 verify_collection*。

**E 组讲「管理与服务」。** 组件管理那一篇讲 **名字→实例字典注册、计时上报、溯源注入、异常带组件名**，*`generate_stream` 用 async generator 不缓冲*。服务契约那一篇讲 **pydantic 请求模型 + `FileStatus` 阶段枚举**，*`BatchManager` 按 fileID 聚合分片*，*指出状态机缺跃迁校验*。

**盘点范围**：`goldenverba/` 下 54 个 py 文件、约 8294 行（*`components/` 约 6500、`server/` 1248、`verba_manager.py` 827*）。*`tests/` 不建页。*

## 关键取舍

**Verba 最重要的取舍是「组件目录 + 能力探测」。** 每个组件声明自己的依赖与配置，**前端据此动态生成可用组件列表与表单**。

**第二个取舍是「能力探测前置胜过运行时报错」。** `check_available()` 在选组件之前就判断，**用户不会选了之后才失败**。

**第三个取舍是「组件声明约束供编排层使用」。** `context_window` / `available` / `config` 都是组件暴露的属性，**编排层读取后决策**。

**第四个取舍是「配置存数据库、固定 UUID 定位」。** 用户修改能持久，**但「一个部署一份配置」限制多租户**。

**与主核（多模态数据库内核）的关系**：**两者在「能力标志注册」「依赖声明与检查」「溯源注入」「长任务阶段视图」「组合式总控」五个问题上同构**，*但成熟度差距明显*。**PG 有 `pg_am` 能力标志、`pg_stat_progress_*` 阶段视图、`pg_settings.source` 配置来源、`pg_stat_activity` 连接健康，Verba 都只有简化版或没有**——**「能力、进度、来源、健康要能查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：**Verba 的五个机制对 agent 系统直接有用**。*其一，**「能力探测是一等元数据」**——*agent 的工具目录要标注可用性*。*其二，**「组件声明约束」**——*agent 的工具要暴露 token 上限等约束*。*其三，**「配置选项动态发现」**——*agent 的模型列表要实时拉取*。*其四，**「状态机要有非法转换校验」**——*agent 的状态跃迁要校验*。*其五，**「注册与调用要能被枚举观测」**——*agent 的工具调用要有统计视图*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/interfaces.py` | `VerbaComponent` | 组件基类 + 能力探测 |
| `goldenverba/components/document.py` | `Document` | 文档模型（分批 NLP） |
| `goldenverba/components/chunk.py` | `Chunk` | 块模型（双内容字段） |
| `goldenverba/components/chunking/SemanticChunker.py` | `SemanticChunker` | 语义切分 |
| `goldenverba/components/embedding/OpenAIEmbedder.py` | `OpenAIEmbedder` | 动态模型发现 |
| `goldenverba/components/retriever/WindowRetriever.py` | `WindowRetriever` | 窗口检索 |
| `goldenverba/components/generation/OpenAIGenerator.py` | `OpenAIGenerator` | 生成器（上下文窗口） |
| `goldenverba/verba_manager.py` | `VerbaManager` | 组件总控 |
| `goldenverba/components/managers.py` | `WeaviateManager` | 存储与组件管理 |
| `goldenverba/server/types.py` | `FileStatus` | 处理阶段枚举 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 文档](https://docs.weaviate.io/weaviate/verba)
- [Weaviate 向量数据库文档](https://docs.weaviate.io/weaviate)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)

## 与主核 / AI 的关系

Verba 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，能力标志注册。** `VerbaComponent.get_meta()` 的 `available` 与 PG 的 `pg_am` 能力标志（`amcanorder` / `amcanreturn`）同构——**「能力随组件一起注册，使用方据此决策」**。

**其二，依赖声明与检查。** `check_available()` 双列表检查与 `engine/db/tools/check_deps.sh` 依赖门禁同构——**「依赖显式声明并检查」**。

**其三，溯源注入。** `document.meta["Reader"]` 与 PG 元组的 `ctid` / `tableoid` 系统列同构——**「每行自带来源标识」**。

**其四，长任务阶段视图。** `FileStatus` 枚举与 PG 的 `pg_stat_progress_*` 同构——**「长任务有明确阶段」**。

**其五，组合式总控。** `VerbaManager` 用组合持有五个 manager 与 PG 的 postmaster 初始化各子系统同构——**「总控持有子系统、逐个初始化」**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「能力、进度、来源、健康要能查询」。** **PG 有 `pg_am` 能力标志、`pg_stat_progress_*` 阶段视图、`pg_settings.source` 配置来源、`pg_stat_activity` 连接健康**；**Verba 的 `context_window` 是硬编码、`check_available()` 只返回 bool、FileStatus 只是枚举、连接只在 connect 时打一次日志**——**「系统当前能力、进度、配置来源、健康状态必须能回答」**。

**对 AI 工程，Verba 的五个机制直接可用。** 其一，**「能力探测是一等元数据」**：agent 的工具目录要标注可用性。其二，**「组件声明约束」**：agent 的工具要暴露 token 上限等约束。其三，**「配置选项动态发现」**：agent 的模型列表要实时拉取。其四，**「状态机要有非法转换校验」**：agent 的状态跃迁要校验。其五，**「注册与调用要能被枚举观测」**：agent 的工具调用要有统计视图。**
