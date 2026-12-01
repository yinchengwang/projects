---
project: onyx
feature: connector-interface
title: 连接器能力分层
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/connectors/interfaces.py
    symbols: [BaseConnector, LoadConnector, PollConnector, SlimConnector, SlimConnectorWithPermSync, CheckpointedConnector, OAuthConnector, parse_metadata, normalize_url, build_dummy_checkpoint, source_api_limiter, run_scoped_cache_factory, raw_file_callback]
---
## 一句话职责

用一个抽象基类加若干能力子类，把「全量拉、增量拉、只拉 ID、只拉 ID 加权限、可续跑」这几种外部知识源接入形态统一成一条文档发生器接口。

## 机制是什么

onyx 要接的外部知识源有 393 个连接器文件（`backend/onyx/connectors/`，11.6 万行），而它们的抓取形态差异极大：Confluence 能按「上次同步时间」做增量，Google Drive 只能整树遍历，Slack 每次只能拿到消息 ID 再回填正文，Notion 的权限要单独一次同步。**如果只提供一个 `load()` 抽象，每个连接器都要自己发明「我做的是全量还是增量」**，上层编排层就无从判断该传什么参数、能不能续跑、能不能只走枚举。

**onyx 的答案是把拉取形态拆成能力子类，全部继承同一个 `BaseConnector`**：

- **`LoadConnector`**：只实现 `load_from_state()`，源码注解写 `# Large set update or reindex, generally pulling a complete state or from a savestate file`；
- **`PollConnector`**：只实现 `poll_source(start, end)`，注解写 `# Small set updates by time`；
- **`SlimConnector`**：只实现 `retrieve_all_slim_docs(start, end, callback)`，注解写 `# Slim connectors retrieve just the ids of documents`；
- **`SlimConnectorWithPermSync`**：再加一个 `retrieve_all_slim_docs_perm_sync(...)`，注解写 `# Slim connectors retrieve both the ids AND permission syncing information for connected documents`；
- **`CheckpointedConnector`**：实现 `load_from_checkpoint(start, end, checkpoint)`，把「新一轮抓取」变成「从检查点续跑」；
- **`CheckpointedSlimConnector`**、**`OAuthConnector`**、**`CredentialsConnector`**、**`HierarchyConnector`**、**`Resolver`** 是正交的横切能力，不与上面的拉取形态互斥。

**「slim 形态」是这套分层里最关键的一处设计**。它把「枚举文档 ID」与「抓取文档正文」拆成两个独立过程：删除检测与权限同步只需枚举 ID，不必把全公司文档正文重拉一遍；正文抓取交给后续的 docfetching 阶段按 ID 点取。方法名里的 `all` 说的正是「一次走完枚举」。

**第二个关键设计是「注入钩子，而非构造函数参数」**。`BaseConnector` 上挂着四个可注入槽位：`source_api_limiter`（该源共享的 API 调用预算）、`run_scoped_cache_factory`（同一轮列举里多个 worker 共享的缓存，类型别名 `RunScopedCacheFactory = Callable[[str], RunScopedCache]` 的注释写 `# Builds the cache of one listing run, from the run id.`）、`raw_file_callback`（每次尝试保存原始字节的回调）、以及 `set_allow_images`。注入方式一律是 `set_xxx(...)`，**docstring 明确写「连接器不关心就可以忽略，槽位保持 None」**——这样三百多个连接器不必为一个新能力逐个改构造函数签名。

**第三个设计是「类变量声明事实，而非运行时试探」**：

```python
# True when the slim listing filters `start` by the same date as indexing,
# so a prune can list only the documents from the indexing start.
slim_listing_honors_indexing_start: ClassVar[bool] = False
```

`OAuthConnector` 的 `supports_pkce` 与 `supports_manual_credentials` 同理，都是 `ClassVar[bool]` 加默认 `False`：支持 PKCE 的连接器覆写为 `True` 并接收 `code_challenge` / `code_verifier`，不支持的调用方传 `None`。**能力声明与参数可选性成对出现，不靠文档约定**。

**第四个设计是「用返回值而不是异常表达『没实现』」**。`normalize_url` 默认返回 `NormalizationResult(normalized_url=None, use_default=True)`，docstring 写 `Returns NormalizationResult with use_default=True if not implemented.`。调用方拿到 `use_default=True` 就走默认归一化，不必 try/except——布尔标志比异常更廉价，也更适合「大多数连接器不需要」的可选能力。

## 怎么实现的

**`parse_metadata` 用异常表达「需要自定义解析」**：值只能是 `str` 或全为 `str` 的 `list`，否则抛 `RuntimeError("Specific metadata parsing required, connector has not implemented it.")`。默认实现覆盖大多数情况，少数复杂连接器显式声明需要覆写——这是「默认能跑，例外显式说」。

**`validate_perm_sync` 是一条反向约束**。docstring 直接写 `Don't override this; add a function to perm_sync_valid.py in the ee package to do permission sync validation`，实现里用 `fetch_ee_implementation_or_noop("onyx.connectors.perm_sync_valid", "validate_perm_sync", noop_return_value=None)` 取 EE 实现。**社区版与商业版的差异被压在「同一个入口、不同实现」之后**，连接器作者看不到分支，也就不会写错。

**`build_dummy_checkpoint` 的基类默认值是「还有更多」**：`return ConnectorCheckpoint(has_more=True)`，并带一行 `# ty: ignore[invalid-return-type]`。这个默认值是刻意的：编排层拿到「还有更多」会继续循环，而真正的 `CheckpointedConnector` 必须覆写它；**如果默认返回 `has_more=False`，一个漏写覆写的连接器会静默地只索引第一批**，那是最难查的一类数据缺失。

**三个输出类型别名把「流里能出现什么」写死在类型上**：

```python
CheckpointOutput: TypeAlias = Generator[
    Document | HierarchyNode | ConnectorFailure, None, CT
]
SlimCheckpointOutput: TypeAlias = Generator[
    SlimDocument | HierarchyNode | ConnectorFailure, None, CT
]
```

**`Generator[..., None, CT]` 的第三个参数才是关键：生成器的返回值就是新检查点。** `load_from_checkpoint` 的 docstring 特意给了两种取值方式——`except StopIteration as e: checkpoint = e.value`，或者 `checkpoint = yield from connector.load_from_checkpoint(...)`。把状态放在生成器的 `return` 而不是塞进流里，流只承载数据、状态走返回值，两者永不混淆。`CheckpointedSlimConnector` 的 docstring 还加了一条纪律：`A connector that also implements CheckpointedConnector uses one checkpoint model for the two listings. Do not move one checkpoint between them.`

**`prune_listing_honors_indexing_start` 把类变量收成一次判定**：

```python
if issubclass(connector_class, (SlimConnector, SlimConnectorWithPermSync)):
    return connector_class.slim_listing_honors_indexing_start
if issubclass(connector_class, LoadConnector):
    return False
return issubclass(connector_class, (PollConnector, CheckpointedConnector))
```

三级判定对应三种语义：slim 列举是否按索引起点过滤要问连接器自己；全量load 无法过滤，直接 `False`；poll 与 checkpoint 天然按时间过滤，直接 `True`。**「能不能过滤」这件事被写成一个可单测的纯函数，而不是散落在调用方的 if 里。**

**`CredentialsProviderInterface` 承认「凭据可能在使用中被换掉」**：要求实现方给出 `get_provider_key()`（docstring 写 `a unique key that the connector can use to lock around a credential that might be used simultaneously`）与 `is_dynamic()`。后者注释把语义说透：`If dynamic, the credentials may change during usage ... If static, the client can simply reference the credentials once and use them through the entire indexing run.`——静态凭据可整轮持有，动态凭据必须每次进锁重取。

**`Resolver` 的 `resolve_targets` 默认实现是「全部转成失败再走 reindex」**：

```python
yield from self.reindex(
    [
        ConnectorFailure(
            failed_document=DocumentFailure(
                document_id=target.document_id,
                document_link=target.document_link,
            ),
            failure_message="Conversion target",
        )
        for target in targets
    ],
    include_permissions,
)
```

**这条默认路径是「能工作但低效」的**——它把目标转成 `ConnectorFailure` 复用重试通道，做了一次语义借用；docstring 也直说 `A connector overrides it to convert from the payload with no more source calls than it needs.`

## 关键取舍

**源码事实：** `backend/onyx/connectors/interfaces.py`（515 行）定义 `class BaseConnector(abc.ABC, Generic[CT])`，类体内四个注入槽位 `raw_file_callback` / `source_api_limiter` / `run_scoped_cache_factory` / `slim_listing_honors_indexing_start`，唯一抽象方法是 `load_credentials`；子类 `LoadConnector.load_from_state`、`PollConnector.poll_source`、`SlimConnector.retrieve_all_slim_docs`、`SlimConnectorWithPermSync.retrieve_all_slim_docs_perm_sync`、`CheckpointedConnector.load_from_checkpoint`、`CheckpointedConnector.build_dummy_checkpoint`、`CheckpointedConnector.validate_checkpoint_json`、`CheckpointedSlimConnector.retrieve_slim_docs_from_checkpoint`、`Resolver.reindex`、`Resolver.resolve_targets`、`HierarchyConnector.load_hierarchy`、`OAuthConnector.oauth_authorization_url` / `oauth_code_to_token`、`CredentialsConnector.set_credentials_provider`。`parse_metadata` 原文抛 `RuntimeError("Specific metadata parsing required, connector has not implemented it.")`；`normalize_url` 原文返回 `NormalizationResult(normalized_url=None, use_default=True)`；`validate_perm_sync` docstring 原文 `Don't override this; add a function to perm_sync_valid.py in the ee package to do permission sync validation`；`build_dummy_checkpoint` 基类返回 `ConnectorCheckpoint(has_more=True)` 并标 `# ty: ignore[invalid-return-type]`。末段 `prune_listing_honors_indexing_start` 按 `issubclass` 三级判定。

**架构推论：** 把「形态」做成子类而不是参数，是一条**用类型承担分支**的路。上层 `isinstance(connector, CheckpointedConnector)` 一次判定就知道该调哪个方法、要不要传 time_range、能不能要权限——**判断依据是静态类型，不是配置字段**，因此漏判会在类型检查期暴露，而不是等到生产环境的某个租户。

**架构推论：** `Generator[..., None, CT]` 用生成器返回值携带检查点，**把「数据流」与「控制状态」彻底分成两个通道**。这比「在流末尾 yield 一个特殊对象」干净：消费方不需要识别哨兵值，`yield from` 天然把返回值交上去。

**架构推论：** 四个注入槽位默认 `None`、由 `set_xxx` 后置注入，是**为「能力后加」留的缝**。代价是属性可变、连接器实例不再是冻结构；收益是新增一项横切能力时，393 个文件里改 0 个。

**架构推论：** `is_dynamic()` 承认凭据会在使用中变化，等于承认「长任务期间凭据可能失效」这一现实；静态凭据路径因此可以做零加锁快路径，动态路径才走 `get_provider_key()` 锁。

**而有一处主核明显更强：「接口能力的缺失要能被查询」。** onyx 的能力分层是编译期的：`isinstance` 判完就走，**运行期没有任何「这个连接器支持什么」的可查清单**；主核的 `pg_catalog` 把类型、操作符、索引访问方法全部登记成行，任何缺失都是可 SELECT 出来的事实。

对 agent 工程最直接的价值有五条。其一，**「形态用类型、不用配置」**：agent 的工具/子代理优先级用类型层级，而不是一个 `mode: str`。其二，**「后置注入而非构造参数」**：新增横切能力用 `set_xxx`，不必改所有调用点。其三，**「默认值要偏向『继续』」**：状态机的默认 `has_more` 若取 `False`，漏写实现会静默截断。其四，**「可选能力用标志位表达」**：`use_default=True` 比抛异常更适合「大多数实现不需要」。其五，**「假实现的默认路径要显式标注」**：`resolve_targets` 的默认实现能用但低效，docstring 必须点名覆写，否则性能坑会变成隐性债务。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/connectors/interfaces.py` | `BaseConnector` | 连接器基类（515 行）：凭据、元数据、四个注入槽位 |
| `backend/onyx/connectors/interfaces.py` | `LoadConnector` | 全量拉取形态（`load_from_state`） |
| `backend/onyx/connectors/interfaces.py` | `PollConnector` | 按时间窗增量形态（`poll_source`） |
| `backend/onyx/connectors/interfaces.py` | `SlimConnector` / `SlimConnectorWithPermSync` | 只枚举 ID / 枚举 ID 加权限 |
| `backend/onyx/connectors/interfaces.py` | `CheckpointedConnector` | 可续跑形态（`load_from_checkpoint` + 检查点三件套） |
| `backend/onyx/connectors/interfaces.py` | `CheckpointedSlimConnector` | 可续跑的 slim 列举 |
| `backend/onyx/connectors/interfaces.py` | `Resolver` | 失败文档重解析通道（`reindex` / `resolve_targets`） |
| `backend/onyx/connectors/interfaces.py` | `OAuthConnector` / `CredentialsConnector` | OAuth 与动态凭据两条横切能力 |
| `backend/onyx/connectors/interfaces.py` | `CheckpointOutput` | `Generator[Document\|HierarchyNode\|ConnectorFailure, None, CT]` |
| `backend/onyx/connectors/interfaces.py` | `prune_listing_honors_indexing_start` | 三级 `issubclass` 判定「能否按索引起点过滤」 |
| `backend/onyx/connectors/interfaces.py` | `parse_metadata` / `normalize_url` | 元数据默认解析 / URL 归一化默认实现 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：backend/onyx/connectors/interfaces.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/connectors/interfaces.py)
- [onyx 文档：连接器概览](https://docs.onyx.app/connectors/overview)
- [Python abc 抽象基类文档](https://docs.python.org/3/library/abc.html)
- [PEP 484 类型注解：Generator 三参数形态](https://peps.python.org/pep-0484/#generator-types)

## 与主核 / AI 的关系

onyx 的连接器分层与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**如何把 N 种形态收敛成一条消费接口**」这个问题上同构——**而 PG 的访问方法（access method）体系是最完整的答案**。

**「能力混入而非一个大类」在主核里有精确对应：PG 的索引访问方法表。** `pg_am` 登记 btree / hash / gin / gist 各自支持什么（`amstrategies` / `amsupport` / `amcanorder`），**能力是表里的列，不是类继承**；onyx 用 `abc.ABC` 子类表达同一件事，代价是**能力集合无法被查询**——想知道「哪些连接器支持权限同步」，只能遍历 Python 类，不能 `SELECT`。

**「检查点走生成器返回值」在主核里有对照：WAL 的 `LSN`。** PG 每次 checkpoint 落盘后把位置写进 `pg_control`，续跑从那个 LSN 开始；onyx 用 `has_more` 加一个可序列化的 `CT` 做同一件事。差别在于**PG 的检查点位置是全局可查的（`pg_controldata` / `pg_stat_bgwriter`）**，onyx 的检查点只在任务的 JSON 列里。

**「slim 只枚举 ID」在主核里有教科书级对应：`COPY` 的元数据先行。** 想判断「哪些行需要重写」，先读索引和 `pg_class.reltuples`，再去读堆表；onyx 的 slim 列举就是「先只拿 ID 建立全集，再按需回填正文」这一条的检索版。

**「按时间过滤能力由类变量声明」在主核里有对照：`pg_settings.source`。** PG 会告诉你某个设置是来自配置文件、命令行还是 `ALTER SYSTEM`；onyx 的 `slim_listing_honors_indexing_start` 只是一个布尔，**没有「为什么是 False」这条信息**——这正是主核比它多出来的一层。

**「四种形态收敛成一条流」在 agent 工程里最该学的是『消费方不需要知道生产者的形态』。** 编排层只看到 `(docs, nodes, failures, checkpoint)` 四元组，不必写 `if isinstance(connector, PollConnector)`——**这条纪律对应主核的『执行器只认执行器接口，不认具体计划节点』**。

对 agent 工程最直接的价值有五条。其一，**「形态用类型、不用配置字符串」**：agent 的子代理与工具优先级应成类型层级，让漏判在类型检查期暴露。其二，**「状态与数据分两个通道」**：检查点走返回值或独立字段，不要塞进数据流里做哨兵。其三，**「默认可续跑」**：状态机的默认 `has_more` 必须偏向「继续」，否则漏写实现会静默截断。其四，**「后置注入横切能力」**：新增限流、缓存、原始字节落盘这类能力，用 `set_xxx` 而不是改所有构造函数。其五，**「能力集合要能被查询」**：这是 onyx 明显弱于主核的一处——PG 的 `pg_am` 可以 SELECT，onyx 的 `isinstance` 只能运行时逐个判，**agent 的工具清单同样应当是可枚举、可过滤的数据，而不是靠反射猜**。
