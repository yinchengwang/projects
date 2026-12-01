---
project: r2r
feature: chunking-splitter
title: 可覆盖的切分策略
page_type: feature
schema_version: 1
refs:
  - path: py/core/providers/ingestion/r2r/base.py
    symbols: [R2RIngestionConfig, _build_text_splitter, chunk]
  - path: py/shared/abstractions/vector.py
    symbols: [IndexMeasure, VectorQuantizationSettings]
---
## 一句话职责

按 `chunking_strategy` 构建对应的 TextSplitter，并支持用 `ingestion_config_override` 在单次请求里覆盖全局切分参数。

## 机制是什么

**切分是 RAG 的第一性环节**：切太大噪声多、切太小丢上下文。R2R 的做法是**「策略可配置 + 单次可覆盖」**。

**`R2RIngestionConfig` 定义四个核心字段**：`chunk_size=1024`、`chunk_overlap=512`、`chunking_strategy=ChunkingStrategy.RECURSIVE`、`separator=None`——**默认递归切分，块间重叠 50%**。

**`_build_text_splitter()` 是策略分派中心**：`RECURSIVE` → `RecursiveCharacterTextSplitter`；`CHARACTER` → `CharacterTextSplitter`；`BASIC` 与 `BY_TITLE` 直接 `raise NotImplementedError`——**作者明确只实现两种，其余留桩**。

**「override 优先于全局配置」是关键设计**：`chunk()` 方法若收到 `ingestion_config_override`，就临时用 `_build_text_splitter(override)` 重建切分器，**不动实例的 `self.text_splitter`**——**单次请求的参数隔离**。

## 怎么实现的

`_build_text_splitter()` 的取值逻辑体现了「覆盖优先」的严谨写法：

```python
chunk_size = (
    ingestion_config_override.get("chunk_size")
    if ingestion_config_override.get("chunk_size") is not None
    else self.config.chunk_size
)
```

**用 `is not None` 而非 `or`**：允许显式传 `0` 或空值覆盖——**避免假值被误判为「未提供」**。`chunking_strategy` 则用 `override.get(...) or self.config.chunking_strategy`，因为策略是字符串、不存在假值陷阱。

`CHARACTER` 分支的 separator 取值是三级回退：**override → config.separator → `CharacterTextSplitter.DEFAULT_SEPARATOR`**，并固定 `keep_separator=False` / `strip_whitespace=True`。

`chunk()` 是异步生成器：

```python
def chunk(self, parsed_document, ingestion_config_override) -> AsyncGenerator:
    text_spliiter = self.text_splitter
    if ingestion_config_override:
        text_spliiter = self._build_text_splitter(ingestion_config_override)
    if isinstance(parsed_document, DocumentChunk):
        parsed_document = parsed_document.data
    chunks = text_spliiter.create_documents([parsed_document])
    for chunk in chunks:
        yield (chunk.page_content if hasattr(chunk, "page_content") else chunk)
```

**注意变量名拼写错误 `text_spliiter`**——源码事实，说明这段是快速迭代产物。**输入若是 `DocumentChunk` 就取 `.data`，若是字符串就包成单元素列表喂给 splitter**。

**`validate_config()` 只有一行**：`return self.config.chunk_size > 0 and self.config.chunk_overlap >= 0`——**块大小必须正、重叠不能负**。

`py/shared/abstractions/vector.py` 里定义 `IndexMeasure`（cosine_distance / l2_distance / hamming_distance 等）与 `VectorQuantizationSettings`——**切分产出的 chunk 后续要用这些度量建索引**，是切分与检索之间的契约面。

## 关键取舍

**源码事实：** `py/core/providers/ingestion/r2r/base.py`（441 行）`R2RIngestionConfig` 默认 `chunk_size=1024` / `chunk_overlap=512` / `chunking_strategy=RECURSIVE`；`_build_text_splitter` 只对 `RECURSIVE` 与 `CHARACTER` 返回实现，`BASIC` / `BY_TITLE` 抛 `NotImplementedError`；`chunk_size` / `chunk_overlap` 取值用 `is not None` 判断，策略用 `or`；`chunk()` 用变量名 `text_spliiter`（拼写错误）；`validate_config` 只有 `chunk_size > 0 and chunk_overlap >= 0`。`py/shared/abstractions/vector.py` 定义 `IndexMeasure` 与 `VectorQuantizationSettings`。

**架构推论：** 「override 单次隔离」让同一份文档能用不同切分策略重试——**不污染全局配置，适合 A/B 对比**。

**架构推论：** 「`is not None` 而非 `or`」是**假值正确的取值模式**——**数值型配置尤其要注意**。

**架构推论：** 「两种实现 + 两种抛错桩」说明**策略枚举先行、实现补后**——**接口稳定但能力不完整**。

**架构推论：** 「重叠 50%」是 RAG 的常见折中——**用冗余换边界语义完整**。

**而有一处主核明显更强：「切分参数要能被审计」。** R2R 的 override 是**单次请求的内存字典**，切完即弃，**没有 PG 的 `pg_settings.source` 那种「这次执行用了什么参数、来自哪里」的记录**——**「执行时的实际参数」在主核是可查询的，R2R 不是**。

对 agent 工程最直接的价值有五条。其一，**「策略可配置」**：agent 的处理策略用枚举 + 工厂分派。其二，**「单次覆盖隔离」**：请求级参数不改全局状态。其三，**「假值正确的取值」**：用 `is not None` 判断数值覆盖。其四，**「接口先行、实现补后」**：枚举可先定义，未实现要明确抛错。其五，**「执行参数要可审计」**：agent 的每次调用要记录实际生效的参数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `py/core/providers/ingestion/r2r/base.py` | `R2RIngestionConfig` | 切分默认参数（1024/512/RECURSIVE） |
| `py/core/providers/ingestion/r2r/base.py` | `_build_text_splitter` | 策略分派与 override 取值 |
| `py/core/providers/ingestion/r2r/base.py` | `chunk` | 异步切分生成器 |
| `py/shared/abstractions/vector.py` | `IndexMeasure` | 切分后索引的度量枚举 |
| `py/shared/abstractions/vector.py` | `VectorQuantizationSettings` | 向量量化配置 |

## 参考

- [R2R 源码仓库](https://github.com/SciPhi-AI/R2R)
- [R2R 源码：py/core/providers/ingestion/r2r/base.py](https://github.com/SciPhi-AI/R2R/blob/main/py/core/providers/ingestion/r2r/base.py)
- [R2R 源码：py/shared/abstractions/vector.py](https://github.com/SciPhi-AI/R2R/blob/main/py/shared/abstractions/vector.py)
- [PostgreSQL pg_settings 视图](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

R2R 的切分策略与主核在「**参数如何分层与生效**」这个问题上同构。

**「全局配置 + 单次 override」在主核里有精确对应：PG 的 GUC 三级设置**——`ALTER SYSTEM` / 数据库级 `ALTER DATABASE SET` / 会话级 `SET`，**作用域逐层覆盖**。`pg_settings.source` 能查到当前值来自哪一级。

**「`is not None` 判断覆盖」对应 PG 区分 `NULL` 与「未设置」**——**二者语义不同**。

**「重叠 50%」对应 PG 索引的 fillfactor**——**用空间冗余换后续更新/边界性能**。

**「接口先行、实现抛桩」对应 PG 的 `amcanorder` 等能力标志**——**接口存在不等于能力可用，要能探测**。

**「执行参数要可审计」在主核里有教科书级对应：`EXPLAIN ANALYZE` 输出里的 `Buffers` / `Sort Method` / 实际行数**——**「这次执行实际用了什么」可查询**。R2R 的 override 是内存字典，执行后无痕。

对 agent 工程最直接的价值有五条。其一，**「策略可配置」**：枚举 + 工厂分派。其二，**「单次覆盖隔离」**：请求级参数不改全局。其三，**「假值正确的取值」**：`is not None`。其四，**「接口先行、实现补后」**：未实现要明确抛错。其五，**「执行参数要可审计」**：记录实际生效参数。
