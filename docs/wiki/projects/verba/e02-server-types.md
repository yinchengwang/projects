---
project: verba
feature: server-types
title: 服务与数据契约
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/server/types.py
    symbols: [Credentials, ConversationItem, ChunksPayload]
  - path: goldenverba/server/helpers.py
    symbols: [LoggerManager, BatchManager]
---
## 一句话职责

用 pydantic 模型定义 HTTP 请求体与「文件处理阶段」枚举，并用 LoggerManager / BatchManager 支撑进度上报与分片上传。

## 机制是什么

**Verba 的 HTTP 层是「契约先行」的**——**每个请求体是一个 pydantic `BaseModel`**：**`Credentials`（连接信息）、`ConversationItem`（对话项）、`ChunksPayload`、`GetChunkPayload`、`GetVectorPayload`、`LoadPayload`、`ImportPayload` 等**。**「API 边界用类型定义」**。

**第二个要点是 `FileStatus` 枚举**——**`READY` / `CREATE_NEW` / `STARTING` / `LOADING` / `CHUNKING` / `EMBEDDING` / `INGESTING` / `NER` / `EXTRACTION` / `SUMMARIZING`**。**「文件处理是一个有明确阶段的状态机」**，**前端据此显示进度**。

**第三个要点是 `BatchManager.add_batch`**——**大文件分片上传**，**按 `fileID` 聚合分片**（`self.batches[payload.fileID]`），**等所有片到齐再处理**。**「分批上传、按 ID 重组」**。

## 怎么实现的

**`server/types.py` 的请求模型**：

```python
class ConversationItem(BaseModel):
    type: str
    content: str

class ChunksPayload(BaseModel):
    uuid: str
    page: int
    pageSize: int
    credentials: Credentials

class DataBatchPayload(BaseModel):
    chunk: str
    isLastChunk: bool
    total: int
    fileID: str
    order: int
    credentials: Credentials

class LoadPayload(BaseModel):
    reader: str
    chunker: str
    embedder: str
    fileBytes: list[str]
    fileNames: list[str]
    ...
```

**`DataBatchPayload` 的分片字段**：**`chunk`（这一片的内容）、`isLastChunk`、`total`、`fileID`、`order`**——**「分片上传的必要五元组」**。

**`LoadPayload` 把「用哪个 reader/chunker/embedder」也放进请求体**——**「组件选择在请求时决定」**，**与 `rag_config` 配合**。

**`FileStatus` 是 `str, Enum` 双继承**——**既是字符串又是枚举**，**能直接序列化到 JSON 又有类型约束**。

**`BatchManager.add_batch`**：

```python
class BatchManager:
    def __init__(self):
        self.batches = {}
    def add_batch(self, payload: DataBatchPayload) -> FileConfig:
        if payload.fileID not in self.batches:
            self.batches[payload.fileID] = {
                "fileID": payload.fileID, "total": payload.total, "chunks": {},
            }
```

**「按 fileID 建桶，chunks 字典按 order 填」**——**重组时按 order 排序拼接**。**「乱序到达也能重组」**。

## 关键取舍

**源码事实：** `goldenverba/server/types.py`（259 行）定义多个 pydantic BaseModel（`Credentials` / `ConversationItem`（`type` / `content`）/ `ChunksPayload`（uuid/page/pageSize/credentials）/ `GetChunkPayload` / `GetVectorPayload` / `ConnectPayload` / `DataBatchPayload`（chunk/isLastChunk/total/fileID/order/credentials）/ `LoadPayload`（reader/chunker/embedder/fileBytes/fileNames/...）/ `ImportPayload` / `GetComponentPayload` / `SetComponentPayload`）与 `FileStatus(str, Enum)`（READY / CREATE_NEW / STARTING / LOADING / CHUNKING / EMBEDDING / INGESTING / NER / EXTRACTION / SUMMARIZING）；`goldenverba/server/helpers.py`（79 行）定义 `LoggerManager` / `BatchManager`（`self.batches = {}`，`add_batch` 按 `fileID` 建桶，`{"fileID", "total", "chunks"}`）。

**架构推论：** 「API 边界用 pydantic 类型」是**「契约显式化」**。**与主核的 SQL 协议（`RowDescription` 等结构化消息）是同一纪律**。

**架构推论：** 「文件处理是显式状态机（FileStatus）」是**「长任务要有阶段视图」**。**与主核的 `pg_stat_progress_*` 同构**。

**架构推论：** 「按 fileID 聚合分片」是**「乱序到达可重组」**。**与主核的 TOAST chunk 按序重组同构**。

**架构推论：** 「组件选择在请求体里」是**「策略可逐请求覆盖」**。**不同文件可以用不同 reader/chunker**。

**而有一处主核明显更强：「状态机要有非法转换校验」。** **Verba 的 `FileStatus` 只是枚举**，**没有「从 READY 直接跳到 INGESTING」的校验**；**主核的 buffer pin 状态、TE 的卸载四态机都有 `_validate_state`**。

对 agent 工程最直接的价值有五条。其一，**「API 边界用类型定义」**：agent 的工具入参用 schema。其二，**「长任务要有阶段枚举」**：agent 的处理进度要显式分阶段。其三，**「乱序分片可重组」**：agent 的流式输入要按 ID 聚合。其四，**「策略可逐请求覆盖」**：agent 每次调用可选不同后端。其五，**「状态机要有非法转换校验」**：agent 的状态跃迁要校验。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/server/types.py` | `Credentials` / `ConversationItem` | 连接与对话模型 |
| `goldenverba/server/types.py` | `DataBatchPayload` | 分片上传五元组 |
| `goldenverba/server/types.py` | `LoadPayload` | 组件选择 + 文件数据 |
| `goldenverba/server/types.py` | `FileStatus` | 文件处理阶段枚举（str, Enum） |
| `goldenverba/server/helpers.py` | `LoggerManager` | 进度上报 |
| `goldenverba/server/helpers.py` | `BatchManager` | 按 fileID 聚合分片 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/server/types.py](https://github.com/weaviate/verba/blob/main/goldenverba/server/types.py)
- [Pydantic BaseModel 文档](https://docs.pydantic.dev/latest/concepts/models/)
- [PostgreSQL `pg_stat_progress_*` 文档](https://www.postgresql.org/docs/current/monitoring-progress.html)

## 与主核 / AI 的关系

Verba 的服务契约与主核（多模态数据库内核）在「**API 边界怎么定义、长任务阶段怎么暴露**」这个问题上同构。

**「API 边界用 pydantic 类型」在主核里有极其精确的对应：PostgreSQL 的协议消息（`RowDescription` / `DataRow` / `Query`）与 SPI 的 `Datum`。** **边界用结构化类型，内部用统一值表示**——**「契约显式化」**。

**「文件处理是显式状态机（FileStatus）」在主核里有极其精确的对应：PG 的 `pg_stat_progress_vacuum` / `pg_stat_progress_create_index` 的 `phase` 字段**——**「长任务有明确的阶段」**。

**「按 fileID 聚合分片」在主核里有极其精确的对应：TOAST 的 chunk 重组与 WAL 记录的跨页续写**——**「乱序/分块到达，按 ID 与序号重组」**。

**「组件选择在请求体里」在主核里有精确对应：PG 的 `EXPLAIN` 提示（`SET enable_seqscan=off`）与 per-query GUC**——**「策略可逐请求覆盖」**。

**「状态机要有非法转换校验」在主核里有教科书级对应：TE 的卸载四态机 `_validate_state` 与主核的 buffer pin 成对操作**——**Verba 的 FileStatus 只是枚举，缺跃迁校验**。

对 agent 工程最直接的价值有五条。其一，**「API 边界用类型定义」**：agent 的工具入参用 schema。其二，**「长任务要有阶段枚举」**：agent 的处理进度要显式分阶段。其三，**「乱序分片可重组」**：agent 的流式输入要按 ID 聚合。其四，**「策略可逐请求覆盖」**：agent 每次调用可选不同后端。其五，**「状态机要有非法转换校验」**：agent 的状态跃迁要校验。**
