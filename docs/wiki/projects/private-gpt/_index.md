---
project: private-gpt
page_type: overview
display_name: privateGPT
repo: https://github.com/zylon-ai/private-gpt
license: Apache-2.0
language: Python
stars: 57644
stars_as_of: 2026-11-23
refs:
  - path: private_gpt/components/ingest/parse_component.py
    symbols: [ParseComponent]
  - path: private_gpt/components/llm/registry.py
    symbols: [LLMRegistry]
  - path: private_gpt/settings/settings_loader.py
    symbols: [active_profiles]
  - path: private_gpt/components/chat/processors/events/citations/citations.py
    symbols: [process_citations]
---
## 一句话职责

本地优先、可自托管的企业级 RAG/agent 平台：把「文档 → 节点 → 向量索引 → 检索 → 引用 → 工具执行」整条链路做成可替换组件，用 DI 容器装配，并允许模型与工具全部跑在本地或兼容端点。

## 机制是什么

**private-gpt 的价值在于「全链路可替换 + 配置即运行时真相」。** 源码盘点显示 `private_gpt/` 下 715 个 py 文件、104951 行，其中 `components/` 495 文件/68525 行是主体，`server/` 89 文件/16280 行是对外 API，`events/`（3502 行）与 `observability/`（3125 行）承担流式事件与 OpenTelemetry 追踪。**这不是一个单纯的 RAG 库，而是一个带完整服务端、任务队列与沙箱执行的应用平台**。

**第一层是「文档进入」的可替换性。** `ParseComponent` 按扩展名尝试整条 reader 链（`_try_readers` / `_next_reader`），带 CHAIN span 观测；`page_quality.py` 用 markdown 正则识别「被切坏的表格、空单元格图表、粘连小数、碎字」四类抽取失败；`SentenceTreeNodeParser` 先把 markdown 树化（`MarkdownTreeNodeParser` 的 `section_stack`），再在每个叶子节点按句切块并保留父子关系。**「坏抽取要被检测」「检索粒度与上下文粒度分离」是这一层的两个设计纪律**。

**第二层是「存储与检索」的可替换性。** `VectorStoreFactory` / `NodeStoreComponent` 都用模块级 `_PROVIDERS` 字典做工厂注册；`VectorStoreComponent.get_filters` 把 artifact、collection 与逻辑多租户条件合成 `MetadataFilters`；`IngestComponent.retrieve_ingested_nodes` 按文件哈希做两级去重（同 artifact 内、跨 artifact 复用）。**「后端可换、租户隔离靠过滤、摄取幂等靠哈希」**。

**第三层是「模型与配置」的运行时装配。** `LLMRegistry` 把「模型 + 分词器」注册到名字/别名空间，`"default"` 是稳定别名；`LLMComponent._initialize_models` 对非默认模型失败只 warning；`settings_loader.py` 把 `settings.yaml` → override → `PGPT_PROFILES` → test 四层 profile 用 `deep_update` 合并，还从 `PGPT_MODELS_*` / `PGPT_OBSERVABILITY_EXPORTERS_*` 环境变量追加模型与导出器；`di.py` 把 injector 挂到 asyncio loop（`_INJECTOR_KEY`）而非简单全局，fork 后显式 `discard_inherited_injectors`。

**第四层是「生成与执行」的流式化与实际隔离。** `process_citations` 在每个 SSE 增量上全量重算引用再按前缀差量发送，`generate_shorter_id` 生成 4 位稳定短 ID；`condense_chat_history` 用字节上界快速跳过 tokenizer、按 TLDR 裁剪；`ToolPipeline` 把 15 个 processor 顺序注入请求，`ToolSchedulerFactory` 在本地与 Celery 调度器间切换；`SkillLoader` 把技能解析成 `access="ro"` 的文件夹挂载，`SandboxComponent` 按配置创建会话。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 摄取与切分（2 篇）**、**B 索引与存储（2 篇）**、**C 模型与配置（2 篇）**、**D 引用与记忆（2 篇）**、**E 工具与执行（2 篇）**。

**A 组讲「文档进入」。** 多读取器回退那一篇讲 `ParseComponent._try_readers` 的 while 链、`_next_reader` 不硬编码具体名字、`IngestionHelper.validate_file_info` 的 errors/warnings 分级（`_REJECTED_EXTENSIONS = frozenset({".zip"})`），以及 `QualityFilter` 的 `applies`/`is_bad`/`threshold` 比例闸门。句子窗口那一篇讲 `MarkdownTreeNodeParser` 的标题栈树化、`SentenceTreeNodeParser._parse_nodes` 的递归切块、`DEFAULT_WINDOW_SIZE = 3` 与 `window`/`original_text` 两个 metadata key、阿拉伯文回退切分和 `chunk_size=0.9×context_window` 的兜底 splitter。

**B 组讲「索引与存储」。** 向量工厂那一篇讲 `register_vector_store` 的覆盖语义、`all_providers = {"qdrant": ..., **_PROVIDERS}`、模型 embed_dim 优先于配置、`get_filters` 用 `FilterCondition.AND` 包住租户条件。节点去重那一篇讲 `_simple_index_store` / `_postgres_index_store` 两种后端、`retrieve_ingested_nodes` 的两级哈希查找与跨 artifact 复用时的 metadata 改写、`get_nodes` 的 `hasattr` 能力探测。

**C 组讲「模型与配置」。** LLM 注册表那一篇讲 `register` 的原子性（任一重名即全盘拒绝）、`get_aliases` 按实例身份去重、`filter` 用 `id()` 去重枚举、默认模型失败即 fail-fast。多 Profile 那一篇讲 `active_profiles` 的四级优先级、`merge_settings` 的 `deep_update`、`discover_models_from_environment` 的 `PGPT_MODELS_*` 解析、injector 绑定 loop 与 fork 后丢弃继承引用。

**D 组讲「引用与记忆」。** 流式引用那一篇讲 `process_citations` 对 `TextDelta`/`ThinkingDelta` 的差量发送、`asyncio.to_thread` 避免阻塞、`citation_indices` 跨增量状态、`generate_shorter_id` 的稳定短 ID 与 `<citation>` 完整溯源属性。记忆压缩那一篇讲 `condense_chat_history` 的 TLDR 裁剪与字节上界快速跳过、`CACHE_CONDENSE_STRATEGY`、`TrimmingMemory` 的 FIRST/LAST 策略与 `validate_memory` 构造期校验。

**E 组讲「工具与执行」。** 工具调度那一篇讲 `ToolPipeline` 显式注入 15 个 processor 并深拷贝请求、`BaseToolScheduler` 契约、`LocalToolScheduler` 与 `CeleryToolScheduler` 的双实现、`TOOL_TASK_NAME = "private_gpt.tools.run"` 与取消清理。技能挂载那一篇讲 `SkillLoader` 的 `access="ro"` 文件夹挂载、`fetch_ref` 字符串跨 JSON 往返、`MountFile` 的 `0o444` 权限、`SandboxComponent.create_session` 与 `bundle_specs` 通道。

**盘点范围**：`private_gpt/` 715 个 py 文件、104951 行（*components/ 495 文件/68525 行，server/ 89 文件/16280 行*）。*`tests/`、`ui/`、`fern/`、`scripts/` 不建页。*

## 关键取舍

**private-gpt 最重要的取舍是「可替换性优先于单一实现」。** 向量存储、节点存储、reader、LLM 工厂、tokenizer、prompt style、工具调度器、沙箱 provider 都有注册或工厂层，**换实现不改主流程**。

**第二个取舍是「配置即数据」。** 多层 profile 深合并 + 环境变量发现让部署无需改代码，但**环境变量值都是字符串，类型安全依赖下游 pydantic 转换**。

**第三个取舍是「摄取幂等与质量闸门前置」。** 哈希去重在解析之前、质量检查在入库之前，**坏数据被尽早拦截**，但**去重哈希不含解析器版本**，配置变了可能错误复用。

**第四个取舍是「流式一致性与成本」。** 引用按全量重算 + 前缀差量保证一致性，代价是**长回答的解析成本近似平方增长**。

**与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）的关系**：两者在「工厂按名解析实现」「租户隔离」「配置来源」「引用约束」「任务状态」五个问题上同构，**但成熟度差距明显**：PG 有 `pg_am` 的系统表注册、RLS 的存储层隔离、`pg_settings.source` 的来源追踪、外键的引用校验、`pg_stat_activity` 的任务视图，private-gpt 分别用字典、调用方过滤、模块变量、标签拼接、进程内集合实现——**「隔离与约束要在存储层强制、状态要可查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：private-gpt 的十个机制对 agent 系统直接有用。**其一，「解析链 + 质量闸门」**：摄取要能回退且能拒绝坏数据。**其二，「检索粒度与上下文粒度分离」**：句子检索、窗口生成。**其三，「别名层稳定 + 注册原子」**：下游用逻辑名。**其四，「配置可分层 + 来源可查」**：容器部署友好。**其五，「引用随流式同步生成且带完整溯源」**。**其六，「记忆有预算且可跳过昂贵计算」**。**其七，「工具注入与执行分层」**。**其八，「技能按版本挂载且跨序列化可恢复」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/ingest/parse_component.py` | `ParseComponent` | 多 reader 回退解析 |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `SentenceTreeNodeParser` | 句子窗口切分 |
| `private_gpt/components/vector_store/factory.py` | `VectorStoreFactory` | 向量存储工厂注册 |
| `private_gpt/components/node_store/node_store_component.py` | `NodeStoreComponent` | 节点存储后端 |
| `private_gpt/components/llm/registry.py` | `LLMRegistry` | LLM 别名注册表 |
| `private_gpt/settings/settings_loader.py` | `active_profiles` | 多 profile 配置合并 |
| `private_gpt/components/chat/processors/events/citations/citations.py` | `process_citations` | 流式引用抽取 |
| `private_gpt/components/chat/processors/chat_history/memory/tldr_processor.py` | `condense_chat_history` | 会话记忆压缩 |
| `private_gpt/components/tools/tool_pipeline.py` | `ToolPipeline` | 工具处理器管线 |
| `private_gpt/components/skills/services/skill_loader.py` | `SkillLoader` | 只读技能挂载 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [privateGPT 官方文档](https://docs.privategpt.dev/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)

## 与主核 / AI 的关系

private-gpt 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在五个核心问题上给出同构但成熟度不同的答案——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，工厂按名解析实现。** `VectorStoreFactory` / `NodeStoreComponent` 的 `_PROVIDERS` 字典对应 PG 的 `pg_am` 系统表——**「按名查实现」**，但 PG 的注册受系统表约束，private-gpt 的字典可被覆盖。

**其二，租户隔离。** `VectorStoreComponent.get_filters` 的 collection 过滤对应 PG 的 Row-Level Security——**前者靠调用方主动调用，后者在存储层强制**。

**其三，配置来源。** `settings_loader.active_profiles` 对应 PG 的 `pg_settings.source`——**前者只有 profile 列表，后者能回答「值从哪来、改了是否要重启」**。

**其四，引用约束。** `<citation>` 标签带 artifact/source/correlation 字段对应 PG 的外键——**private-gpt 只生成标签不校验目标，PG 在写入时强制检查被引用行存在**。

**其五，任务状态。** `CeleryToolScheduler._background_tasks` 对应 PG 的 `pg_stat_activity` / `pg_locks`——**前者是进程内集合不可持久查询，后者提供运行语句与锁等待的视图**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「隔离与约束要在存储层强制、状态要可查询」。** PG 有 `pg_constraint` / `GRANT` / `pg_stat_activity`，private-gpt 的很多保证停留在「调用方按约定正确使用组件」——**「系统当前处于什么状态、为什么这样、约束是否被绕过」必须能回答**。

**对 AI 工程，private-gpt 的十个机制直接可用。** 其一，**「解析链 + 质量闸门」**：摄取要能回退且能拒绝坏数据。其二，**「检索粒度与上下文粒度分离」**：句子检索、窗口生成。其三，**「别名层稳定 + 注册原子」**：下游用逻辑名。其四，**「配置可分层 + 来源可查」**：容器部署友好。其五，**「引用随流式同步生成且带完整溯源」**。其六，**「记忆有预算且可跳过昂贵计算」**。其七，**「工具注入与执行分层」**。其八，**「技能按版本挂载且跨序列化可恢复」**。其九，**「后端能力要探测」**：不要假设所有实现都支持同一操作。其十，**「外部内容权限要存储层强制」**：agent 沙箱不能只靠挂载约定。**
