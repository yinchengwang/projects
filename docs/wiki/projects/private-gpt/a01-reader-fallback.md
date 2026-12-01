---
project: private-gpt
feature: reader-fallback
title: 多读取器链式回退
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/ingest/parse_component.py
    symbols: [ParseComponent, FileParseResult, _try_readers, _next_reader, _resolve_reader, load_and_validate_file, file_to_nodes]
  - path: private_gpt/components/ingest/ingest_helper.py
    symbols: [IngestionHelper, validate_file_info, _REJECTED_EXTENSIONS]
  - path: private_gpt/components/ingest/page_quality.py
    symbols: [QualityFilter, evaluate_document_quality, is_broken_table, has_glued_numbers]
---
## 一句话职责

按文件扩展名依次尝试一组 reader，抽取失败就回退到下一个，并在入库前用 markdown 质量闸门识别「看起来解析坏了」的页面。

## 机制是什么

**private-gpt 的摄取入口不是「一个扩展名对应一个 reader」，而是「一个扩展名对应一条 reader 链」。** `_resolve_reader` 先问 `ReaderComponent.get_reader_names(extension)` 拿到该扩展名的候选列表并取第一个；`_try_readers` 里用一个 `while reader is not None` 循环逐个尝试，每次失败后由 `_next_reader` 从列表里取出紧跟其后的那个名字。**docstring 明确说这是为了「pdf-inspector → docling」这类回退而不硬编码具体名字**。

**第一次闸门在「文件是否被允许进入」**：`IngestionHelper.validate_file_info` 检查 `file_size`（必须 > 0）、扩展名（空或命中 `_REJECTED_EXTENSIONS = frozenset({".zip"})` 就判 `UNKNOWN_FILE_EXTENSION`）、`is_magic_available()` 时的 `actual_mime_type`、guest 与 actual MIME 不一致（且不在白名单）、超过 `max_file_size` / `max_file_pages` 只给 warning、`config` 里 `error` 判 `MALFORMED_FILE`、`is_encrypted` 判 `SPECIAL_ENCRYPTED_FILE`。注释解释 `.zip` 被拒的原因：「Archives are containers, not documents. Without this check a `.zip` falls through to the text reader, which decodes any bytes and yields garbage nodes.」

**第二次闸门在「抽出来的页面是否可信」**：`page_quality.py` 的 docstring 说明它按页检查 markdown，判断「broken table、fragmented figure text」等单一质量维度，`QualityFilter` 把检查聚合为「坏页占适用页的比例」，`evaluate_document_quality` 依次运行 filters 并返回第一个失败项。

**这就是 private-gpt 与朴素 RAG 的一个实质区别：坏抽取被视为一种需要被检测的状态，而不是静默写入索引的垃圾向量。**

## 怎么实现的

**`ParseComponent` 是 `@singleton` + `@inject`**，构造时只依赖 `Settings` 与 `ReaderComponent`，保存 `_generate_fake_percentage` 与 `_enable_vision_fallback` 两个开关。**对外两个入口**：`load_and_validate_file(file_data, ...)` 在 `notify_progress(status_class=ValidationProgressStatus)` 里算 `file_info` 并调 `_validate_file`，返回 `(file_info, errors, warnings)`；`file_to_nodes(file_info, ...)` 先 `convert_unsupported_file` 再调用 `_try_readers`，若返回空则抛 `InvalidFileError(errors=[IngestionLoadErrors.NO_VALID_FILES])`，否则返回 `FileParseResult(nodes=nodes, reader=resolved_reader)`。

**`_try_readers` 的循环体每层都开一个 `start_span(f"reader.{reader}", SpanKind.CHAIN, ...)`**：成功时把 `_nodes_summary(nodes)` 写进 span 属性并返回 `(nodes, reader)`；零节点时 `set_span_status(span, error="No nodes extracted")`；捕获 `PdfInspectorFallbackError` / `ExtractionUnsuccessfulError` / `RuntimeError` 记 warning 与 `record_exception`，其他 `Exception` 记 error 后也继续；随后 `reader = self._next_reader(extension, reader)`。**异常被「记录后继续」而不是冒泡，是整条链能走完的关键**。

**质量闸门的判定是「比例超过阈值才算坏」**：`QualityFilter.evaluate(pages_markdown)` 先用 `applies` 筛出适用页（例如只看含表格的页），`bad_count / len(applicable)` 得 `ratio`，`ratio <= threshold` 返回 None，否则返回 `QualityIssue(name, reason)`，reason 原文形如「`{ratio:.2%} of applicable pages failed the '{name}' quality check, above threshold ({threshold:.2%}).`」。`evaluate_document_quality` 对 filters 逐个 evaluate 并「return the first quality issue found」。

**四种具体启发式都有明确 defines**：`is_broken_table` 统计单元格词数，`avg_words_per_cell >= threshold` 或「长单元格占比 ≥ threshold」即判坏，docstring 说它检测「pdf-inspector 把叙述文字切进表格单元格」；`empty_cell_ratio` / `is_sparse_chart_table` 检测「图表被抽成表格后只有一列有值」；`glued_numbers_ratio` / `has_glued_numbers` 用 `_DECIMAL_POINT_RE = re.compile(r"\d\.\d")` 找「一个单元格里粘连两个以上小数（如 0.3830.207）」；`fragmented_text_ratio` / `is_fragmented_text` 统计「字母数字片段 ≤ 2 字符」的 token 占比，检测「"Qw en3-" instead of "Qwen3-"」这类碎字。

## 关键取舍

**源码事实：** `private_gpt/components/ingest/parse_component.py`（339 行）里 `ParseComponent._try_readers` 的 docstring 原文是「Tries readers in a chain for a given file/extension. Returns (nodes, reader_used), or ([], None) if all of them fail.」；`_next_reader` 的注释是「Used to fall back to the next entry in the extension's reader chain (e.g. pdf-inspector -> docling) without hardcoding a specific name.」。`private_gpt/components/ingest/page_quality.py`（约 260 行）定义 `QualityFilter`（字段 `name` / `applies` / `is_bad` / `threshold`，`model_config = ConfigDict(frozen=True)`）与 `evaluate_document_quality`（docstring「Run every filter in order and return the first quality issue found.」）。`private_gpt/components/ingest/ingest_helper.py`（114 行）定义 `_REJECTED_EXTENSIONS = frozenset({".zip"})`，`validate_file_info` 返回 `(list(set(errors)), list(set(warnings)))`。

**架构推论：** 「reader 链 + 异常记录后继续」把「某个解析器不可用」降级为可恢复事件，但代价是**错误可能被最后的 text reader 掩盖**——文件仍会产出节点，只是质量更差。

**架构推论：** 「比例阈值而非单页否决」允许个别坏页存在，适合 PDF 这种天然有图表页的文档；`applies` / `is_bad` 两个 callable 让不同维度共用一套聚合框架。

**架构推论：** 「验证错误分 errors 与 warnings 两级」让 `max_file_size` 超限仍可摄取但给出提示——**严格性与可用性按风险分级**，而不是一刀切。

**架构推论：** 「每个 reader 一个 CHAIN span」把回退过程变成可观测事件，排障时能直接看到哪一层失败、哪一层成功。

**而有一处主核明显更强：「坏数据要能被隔离而不是只被报告」。** private-gpt 的质量闸门只返回 `QualityIssue`，**没有「拒绝写入 / 隔离到死信区」的事务性动作**；PG 的 `CHECK` 约束会在写入时直接拒绝不合法行，`COPY ... ON_ERROR` 还能把坏行单独隔离。

对 agent 工程最直接的价值有五条。其一，**「解析链要可配置」**：同一扩展名允许多个解析器依次回退。其二，**「坏输入要有明确闸门」**：校验分 errors/warnings 两级。其三，**「质量判定要按维度可组合」**：`applies`/`is_bad`/`threshold` 是可复用的框架。其四，**「回退过程要可观测」**：每一层带 span。其五，**「报告之外还要能拒绝」**：agent 摄取管线的质量闸门应能真正阻断写入。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/ingest/parse_component.py` | `ParseComponent` | 摄取解析组件（@singleton） |
| `private_gpt/components/ingest/parse_component.py` | `_try_readers` | reader 链循环与 span 记录 |
| `private_gpt/components/ingest/parse_component.py` | `_next_reader` | 取链中下一个 reader |
| `private_gpt/components/ingest/parse_component.py` | `load_and_validate_file` | 文件校验入口 |
| `private_gpt/components/ingest/parse_component.py` | `FileParseResult` | 结果（nodes + reader） |
| `private_gpt/components/ingest/ingest_helper.py` | `validate_file_info` | 五级校验与 errors/warnings |
| `private_gpt/components/ingest/ingest_helper.py` | `_REJECTED_EXTENSIONS` | 拒收扩展名（.zip） |
| `private_gpt/components/ingest/page_quality.py` | `QualityFilter` | 单维度质量判定 |
| `private_gpt/components/ingest/page_quality.py` | `evaluate_document_quality` | 依次运行 filters |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 摄取解析源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/ingest/parse_component.py)
- [LlamaIndex 文档解析（Node Parsing）](https://docs.llamaindex.ai/en/stable/module_guides/loading/node_parsers/)
- [PostgreSQL COPY 错误处理文档](https://www.postgresql.org/docs/current/sql-copy.html)

## 与主核 / AI 的关系

private-gpt 的 reader 链与质量闸门，在主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）里对应的是「**输入解析 + 约束检查**」这条链路——**而 PG 有更强的「拒绝写入」能力**。

**「reader 链回退」在主核里有精确对应：PG 的类型输入函数（input function）。** `COPY` 与 `INSERT` 解析文本时按目标类型调用 `int4in` / `timestamptz_in` 等，**一种类型一套解析函数，失败即报错**；private-gpt 则是「一个扩展名一套 reader 链，逐个尝试直到成功」，**前者严谨、后者宽容**。

**「校验分 errors/warnings」在主核里有对应：`COPY` 的 `ON_ERROR` 选项与 `CHECK` 约束。** warning 类似 `ON_ERROR 'ignore'`（跳过坏行但继续），error 类似约束失败（整行拒绝）——**private-gpt 把风险分级，PG 把选择权交给调用者**。

**「质量比例阈值」在主核里有对应：`VACUUM` 的死元组比例与 autovacuum 阈值。** 都是「比例超过阈值才触发动作」，**而不是单条异常就停工**。

**「每 reader 一个 CHAIN span」在主核里有精确对应：`EXPLAIN ANALYZE` 的每个执行节点与 `pg_stat_activity.wait_event_type`。** **「每个环节都要可观测」是两者的共同纪律**。

**而有一处主核明显更强：「坏数据要能被隔离而不是只被报告」。** private-gpt 的 `QualityIssue` 只是一个返回值，**调用方是否阻断完全靠约定**；PG 的 `CHECK` 约束在存储层强制拒绝，`COPY ... ON_ERROR 'ignore'` 还能把坏行落到错误表——**「报告 + 强制 + 隔离」三层齐全**。

对 agent 工程最直接的价值有五条。其一，**「解析链要可配置」**：同一扩展名允许多个解析器回退。其二，**「坏输入要有明确闸门」**：校验分 errors/warnings 两级。其三，**「质量判定要按维度可组合」**：`applies`/`is_bad`/`threshold` 可复用。其四，**「回退过程要可观测」**：每一层带 span。其五，**「报告之外还要能拒绝」**：agent 摄取管线的质量闸门应能真正阻断写入。**
