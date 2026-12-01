---
project: onyx
feature: connector-runner
title: 连接器批次编排
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/connectors/connector_runner.py
    symbols: [ConnectorRunner, CheckpointOutputWrapper, batched_doc_ids, include_permissions, _separate_batch]
---
## 一句话职责

把五种连接器形态抹平成同一条输出流：每轮产出「一批文档、一批层级节点、一条失败、一个新检查点」这四元组。

## 机制是什么

a01 那篇讲了「连接器有五种形态」。但消费这些连接器的 docfetching 任务只想知道一件事：**「给我一批文档，我处理完再来要下一批」**。如果每个调用点都写 `if isinstance(connector, PollConnector): for batch in connector.poll_source(...)`，那这段分支会散落在 docfetching、docconversion、pruning、权限同步四处，改一处漏三处。

**`ConnectorRunner` 就是把这段分支收成一处的那个类**。它的 docstring 只有三行，把职责写得很干脆：

```
Handles:
    - Batching
    - Additional exception logging
    - Combining different connector types to a single interface
```

**第一件事是「统一成四元组」**。`ConnectorRunner.run(checkpoint)` 的返回类型注解写死：

```python
Generator[
    tuple[
        list[Document] | None,
        list[HierarchyNode] | None,
        ConnectorFailure | None,
        CT | None,
    ],
    None,
    None,
]
```

**四种产出各自占据四元组的一个位置，每轮只填一个**。docstring 把这条约定逐条列出：`(doc_batch, None, None, None)` 是文档批次、`(None, hierarchy_batch, None, None)` 是层级批次、`(None, None, failure, None)` 是一条失败、`(None, None, None, checkpoint)` 是新检查点。**消费方用解构赋值就能拿到四种情况，不必判类型**。

**第二件事是「批大小由编排层定，不由连接器定」**。`ConnectorRunner.__init__` 收 `batch_size`，连接器本身只管 `yield` 单条文档。这样同一份连接器代码，在调试时可以 `batch_size=1`，在生产时可以 `batch_size=100`，**批大小变成一个可调参数，而不是嵌在连接器里**。

**第三件事是「层级节点必须先于文档出队」**。源码在批量判定处留了注释：

```python
# Yield hierarchy nodes batch if it reaches batch_size
# (yield nodes before docs to maintain parent-before-child invariant)
```

判文档批次之前还有一次强制冲刷：

```python
if len(self.doc_batch) >= self.batch_size:
    # First flush any pending hierarchy nodes to ensure parents exist
    if len(self.hierarchy_node_batch) > 0:
        yield None, self.hierarchy_node_batch, None, None
        self.hierarchy_node_batch = []
    yield self.doc_batch, None, None, None
```

**「父先于子」在这里是靠出队顺序保证的**：层级节点在前、文档在后，消费方按流顺序写入就不会出现「接子节点时父节点还不存在」的外键问题。这是把一条不变量压进编排层的典型做法——**不变量不该由每个连接器各自保证**。

**第四件事是「检查点永远最后出、且一定出」**。`CheckpointOutputWrapper.__call__` 在流结束后必做一步：

```python
if self.next_checkpoint is None:
    raise RuntimeError(
        "Checkpoint is None. This should never happen - the connector should always return a checkpoint."
    )
yield None, None, None, self.next_checkpoint
```

**注释里那句 `should never happen` 是刻意留的**——它把「连接器必须返回检查点」从文档约定升级成运行期硬失败。同一处还有一句更细的说明：`# this is guaranteed to always run at least once with next_checkpoint being non-None`（在 `run` 里那句注释），指的是**生成器至少迭代一次**，也就保证了「检查点一定被观察到」。

**第五件事是「非检查点连接器也要伪造一个终点检查点」**。`PollConnector` 与 `LoadConnector` 分支里都先建一个：

```python
finished_checkpoint = self.connector.build_dummy_checkpoint()
finished_checkpoint.has_more = False
```

**`has_more = False` 是这里唯一一句真正的「语义改写」**——它把「这一轮拉完了」翻译成检查点协议的「没有更多了」。`build_dummy_checkpoint` 在基类的默认值是 `has_more=True`（见 a01），所以这里必须显式改回 `False`，否则消费方会无限循环。

**第六件事是「权限同步是一条开关，不是一个 subtype」**。`include_permissions` 在构造函数里就做了一次合法性检查：

```python
if not isinstance(connector, CheckpointedConnector) and include_permissions:
    raise ValueError(
        "include_permissions cannot be True for non-checkpointed connectors"
    )
```

然后在 `run` 里再判一次：`if not isinstance(self.connector, CheckpointedConnectorWithPermSync): raise ValueError("Connector does not support permission syncing")`。**两级检查的位置是有讲究的**：构造函数里拦「形态不支持」，`run` 里拦「支持续跑但没实现带权限续跑」。两者是不同层次的契约，报错信息也不同。

## 怎么实现的

**`CheckpointOutputWrapper` 用 `yield from` 捕获生成器返回值**。核心是这个内部函数：

```python
def _inner_wrapper(
    checkpoint_connector_generator: CheckpointOutput[CT],
) -> CheckpointOutput[CT]:
    self.next_checkpoint = yield from checkpoint_connector_generator
    return self.next_checkpoint  # not used
```

**`yield from` 会把子生成器的 `return` 值交回来**，于是 `self.next_checkpoint` 被赋值，而外层 `for item in _inner_wrapper(...)` 逐条拿到数据。这个类的 docstring 把「为什么要包一层」说清楚了：

```
The connector format is easier for the connector implementor (e.g. it enforces exactly
one new checkpoint is returned AND that the checkpoint is at the end), thus the different
formats.
```

**这是「生产端好用、消费端难用」与「消费端好用、生产端难用」之间的一次转换**：连接器作者只管 `yield` 数据再 `return` 检查点；消费方拿到的是规整的四元组。

**分派逻辑按类型顺序展开**，不是查表：

```python
if isinstance(self.connector, CheckpointedConnector):
    ...
elif isinstance(self.connector, PollConnector):
    for batch in self.connector.poll_source(start=..., end=...):
        docs, nodes = self._separate_batch(batch)
        if nodes:
            yield None, nodes, None, None
        if docs:
            yield docs, None, None, None
    yield None, None, None, finished_checkpoint
elif isinstance(self.connector, LoadConnector):
    ...
else:
    raise ValueError(f"Invalid connector. type: {type(self.connector)}")
```

**顺序有语义**：`CheckpointedConnector` 先判，因为它可能同时继承 `PollConnector`（带检查点的增量本质仍是增量）。如果反过来先判 `PollConnector`，检查点路径永远走不到。**这是一处「继承顺序即分派顺序」的隐式契约**，源码没注释但在类型设计上是必然的。

**`_separate_batch` 是「混合批次拆两路」的适配器**：

```python
for item in batch:
    if isinstance(item, Document):
        docs.append(item)
    elif isinstance(item, HierarchyNode):
        nodes.append(item)
return docs, nodes
```

注意它**静默丢弃未知类型**（没有 `else` 分支抛错）。这与检查点路径的 `CheckpointOutputWrapper` 形成对照——后者遇到未知类型是 `raise ValueError(f"Invalid connector output type: {type(item)}")`。**两条路径的严格度不同**：检查点路径严（新代码，要求明确），老式 `LoadConnector` / `PollConnector` 路径宽（兼容存量连接器可能 yield 的其它对象）。

**`batched_doc_ids` 是个独立的辅助生成器，专门服务 slim 侧**：

```python
for document, _hierarchy_node, failure, _next_checkpoint in CheckpointOutputWrapper[
    CT
]()(checkpoint_connector_generator):
    if document is not None:
        batch.add(document.id)
    elif (
        failure and failure.failed_document and failure.failed_document.document_id
    ):
        batch.add(failure.failed_document.document_id)
    # HierarchyNodes don't have IDs that need to be batched for doc processing
```

**它把「失败文档」也塞进 ID 批次**，理由是那批文档仍需要按 ID 处理（重试或删除）。注释也直说了层级节点不需要进批次。**这是「同一份流、两种消费粒度」的复用**：同一个 `CheckpointOutputWrapper` 既服务文档正文流，也服务纯 ID 流。

**异常处理只在最外层包一次**：

```python
except Exception as e:
    logger.error("Error in connector. type: %s", type(e).__name__)
    raise
```

**只记类名不记完整堆栈**（`type(e).__name__`），然后原样重抛。这是刻意的：上层 docfetching 会自己记堆栈并写进 `ConnectorFailure` 表，**这里只是给日志加一个「哪类连接器炸了」的标记**。重复记堆栈只会让日志翻倍。

## 关键取舍

**源码事实：** `backend/onyx/connectors/connector_runner.py`（272 行）里 `class CheckpointOutputWrapper(Generic[CT])` 的 `__call__` 用 `self.next_checkpoint = yield from checkpoint_connector_generator` 捕获生成器返回值，末尾 `if self.next_checkpoint is None: raise RuntimeError("Checkpoint is None. This should never happen - the connector should always return a checkpoint.")` 再 `yield None, None, None, self.next_checkpoint`；docstring 原文 `The connector format is easier for the connector implementor (e.g. it enforces exactly one new checkpoint is returned AND that the checkpoint is at the end), thus the different formats.`。`class ConnectorRunner(Generic[CT])` 的 docstring 三行 `Handles: - Batching - Additional exception logging - Combining different connector types to a single interface`；`__init__` 里 `if not isinstance(connector, CheckpointedConnector) and include_permissions: raise ValueError("include_permissions cannot be True for non-checkpointed connectors")`；`run` 里注释 `# yield nodes before docs to maintain parent-before-child invariant` 与 `# this is guaranteed to always run at least once with next_checkpoint being non-None`；非检查点分支先 `finished_checkpoint = self.connector.build_dummy_checkpoint()` 再 `finished_checkpoint.has_more = False`；`_separate_batch` 只处理 `Document` 与 `HierarchyNode` 且无 `else` 抛错分支；末尾 `except Exception as e: logger.error("Error in connector. type: %s", type(e).__name__); raise`。同文件 `batched_doc_ids(checkpoint_connector_generator, batch_size)` 把失败文档的 `document_id` 也并入 `batch`，注释 `# HierarchyNodes don't have IDs that need to be batched for doc processing`。

**架构推论：** 「四元组每轮只填一格」是**用位置代替判别式**。消费方解构赋值就知道此刻拿到的是文档、节点、失败还是检查点，不需要 `type` / `kind` 字段。代价是四个分支的语义必须靠 docstring 记住——**这是一处没有类型系统保护的约定，写错位置不会报错，只会静默少一批数据**。

**架构推论：** 「批大小在编排层而不是连接器」把**吞吐调参从代码变成配置**。同一份连接器实现可以让调试跑 `batch_size=1`、生产跑 `batch_size=100`，这是把「性能参数」与「数据语义」解耦。

**架构推论：** 「父先于子」写在编排层而不是各连接器，是**把不变量从 N 个实现点收成 1 个**。代价是这条不变量只对走 `ConnectorRunner` 的路径成立；任何绕过 Runner 直接消费连接器的代码都失去这层保证。

**架构推论：** 两条路径的严格度刻意不同——检查点路径对未知输出类型 `raise ValueError`，老式路径 `_separate_batch` 静默丢弃。**这是「新接口从严、老接口兼容」的渐进策略**，但代价是「一个连接器 yield 了错误类型」在两种形态下表现不同：一种立刻炸，一种静默丢。

**而有一处主核明显更强：「一条不变量应当在系统层强制，而不是靠消费方守约定」。** onyx 的「父先于子」只是出队顺序的注释；**主核的外键约束会直接拒绝插入一个父节点不存在的子节点**——顺序错了就是硬错误，不是数据缺失。

对 agent 工程最直接的价值有五条。其一，**「形态分派要收成一处」**：`isinstance` 链只能有一个入口，散落即失控。其二，**「批大小外置」**：agent 的批处理粒度应当由编排层传参，不写死在生产端。其三，**「四元组不如带判别式的对象」**：多返回值靠位置约定的接口，一旦某个位置语义变了就是静默 bug。其四，**「检查点必须在流的末尾」**：这是消费方能「流走完再拿状态」的前提，用 `yield from` 的返回语义实现最干净。其五，**「不变量要下沉」**：父先于子这类顺序约束应尽量交给存储层（外键），而不是编排层注释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/connectors/connector_runner.py` | `ConnectorRunner` | 按连接器类型分派、批处理、日志与四元组输出 |
| `backend/onyx/connectors/connector_runner.py` | `CheckpointOutputWrapper` | `yield from` 接住检查点并转换成 `(docs,nodes,failure,checkpoint)` |
| `backend/onyx/connectors/connector_runner.py` | `batched_doc_ids` | 从检查点流提取文档 ID（含失败文档）并按大小分批 |
| `backend/onyx/connectors/connector_runner.py` | `_separate_batch` | 将混合的 `Document` / `HierarchyNode` 拆为两批 |
| `backend/onyx/connectors/connector_runner.py` | `run` | 父节点先出队、末尾输出检查点、统一异常日志 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：connector_runner.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/connectors/connector_runner.py)
- [Python yield from 语义](https://docs.python.org/3/reference/expressions.html#yield-expressions)
- [Celery 任务重试与幂等](https://docs.celeryq.dev/en/stable/userguide/tasks.html#retrying)

## 与主核 / AI 的关系

`ConnectorRunner` 与多模态数据库内核 `engine/db/` 在「**如何让一批外部输入可暂停、可恢复、可验证地进入系统**」上同构。

**检查点与 WAL / buffer pool 页的对应。** `CheckpointOutputWrapper` 把连接器生成器的返回值保存为 `CT`，再在最后一个四元组输出；主核的 WAL 用 LSN 记录「写到哪里」，buffer pool 用页号和脏位记录「哪一页要刷回」。三者都把**进度从数据本身分离**：文档是数据，检查点/LSN/脏位是控制状态。

**父先于子与 MVCC 可见性。** onyx 用「先 yield `HierarchyNode`、再 yield `Document`」维护 parent-before-child；主核用外键约束与 MVCC 可见性维护行关系。onyx 的顺序约束只在 Runner 内成立；PG 的约束会在任何入口拒绝非法行。

**批大小与 `COPY`。** Runner 的 `batch_size` 类似 `COPY` 的批量写入：小批降低单次内存，大批提高吞吐。主核还能在 `EXPLAIN ANALYZE` 里看每批耗时；onyx 只在 `logger.debug("Connector took %s seconds...")` 写一条日志，没有可查询的批次统计表。

**失败四元组与 `pg_stat_activity.wait_event_type`。** onyx 把 `ConnectorFailure` 单独占一个位置，消费方可决定重试或落表；PG 把等待事件单独暴露为列，诊断工具不必解析 SQL 文本。两者都把「异常/等待」从正常数据通道里分离。

**对 agent 的启示。** 其一，把长任务进度设计成独立 checkpoint；其二，父子依赖由存储层约束而非注释；其三，批大小要能调且可观测；其四，失败结果要结构化，避免用空列表表示失败；其五，所有批次、重试和检查点都应可像 `pg_stat_activity` 一样查询，而不是只在日志里出现。
