---
project: qanything
feature: file-ingest
title: 多格式文件接入与元数据注入
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/core/retriever/general_document.py
    symbols: [LocalFileForInsert, split_file_to_docs, table_process, inject_metadata]
  - path: qanything_kernel/utils/splitter/chinese_text_splitter.py
    symbols: [ChineseTextSplitter, split_text]
---
## 一句话职责

把 FAQ、URL、PDF、Word、Excel、图片、Markdown 等十几种输入按扩展名路由到各自的 loader，处理表格切片，并把统一的身份元数据（user_id/kb_id/file_id/headers/images）注入到每个文档片段。

## 机制是什么

`LocalFileForInsert`（524 行）是入库流程的「文件层编排器」：`__init__` 按 `file_location` 决定数据来源（FAQ 从 MySQL 取问答对、URL 保留 file_url、本地文件重建安全路径），`split_file_to_docs` 是一个大 `if/elif` 扩展名分派器，最后统一调 `inject_metadata` 给所有片段打标签。

**它的价值在于「把千差万别的格式收敛成一种 Document」**：无论来源是网页抓取、OCR、PDF 版面解析还是 Excel 转 Markdown，下游 `ParentRetriever` 看到的都是带同一套 metadata 的 `langchain.schema.Document`。源码末尾 `raise TypeError("文件类型不支持，目前仅支持：[md,txt,pdf,jpg,png,jpeg,docx,xlsx,pptx,eml,csv]")` 明确了支持边界。

**第二个机制面是「分级容错」。** 几乎每条分支都有 fallback：Markdown 解析失败退到 `UnstructuredFileLoader(strategy="fast")`；PDF 强大解析失败退到 `UnstructuredPaddlePDFLoader`；Word 失败退到 `docx2txt`；Excel 失败退到 pandas 读表再逐 sheet 转 CSV + `CSVLoader`。**「好路径优先、快路径兜底」是这里反复出现的模式**。

**第三个机制面是 `ChineseTextSplitter.split_text`**：一组纯正则的中英文断句规则，四级递进（单字符断句符→省略号→引号边界→逗号/空格降级），并且 `create_documents` 支持 `threading.Event` 中途取消（网页抓取超时时 `local_file.event.set()` 会让切分循环停下）。

## 怎么实现的

**路径安全在构造时就做。** `__init__` 里对 URL 和本地文件都先 `validate_filename(self.file_name)`，再用 `safe_join(UPLOAD_ROOT_PATH, user_id)` / `safe_join(upload_path, self.kb_id, self.file_id, self.file_name)` 重建路径——源码注释明确「Rebuild the expected path from trusted identifiers instead of trusting a path persisted in the database」，这是修复过路径穿越后的写法。

**表格处理 `table_process` 是「保头切片」。** 用 `get_table_infos` 找到 Markdown 表格的 `head_line`/`end_line`/`head`，若 `title_lst + 表头 + 表格` 的 token 数不超过 `chunk_size` 就整体保留；否则先把表格前的内容单独成块，再逐行累加表格内容，超限时产出一块并**用标题+表头重新起一块**，表格后的内容也单独成块。这样每个切片都带表头，避免「表格片段丢失列名」。

**`markdown_process` 给切片补标题上下文。** 若只有一个 slice，直接前置 `'\n\n'.join(title_lst)`；多个 slice 则每段前置标题加 `f'\n\n###### 第{idx+1}段内容如下：\n'`——**让每个 chunk 自包含章节路径**。

**`split_file_to_docs` 的多路分支：** FAQ 用问题做 page_content；URL 先 `url_to_documents` 走 `https://r.jina.ai/{file_url}`（带 `X-Return-Format: markdown` 头，`max_retries=3`、失败 `await asyncio.sleep(30)`），失败退 `newspaper.article`，再退 `MyRecursiveUrlLoader`；`.pdf` 走 `get_pdf_result_sync` 的独立解析服务并把图片复制到 `IMAGES_ROOT_PATH/file_id`；`.jpg/.png/.jpeg` 走 `image_ocr_txt` 调 OCR 服务；`.md/.xlsx` 转成 Markdown 后走 `convert_markdown_to_langchaindoc` + `markdown_process`。

**`inject_metadata` 做两件事。** 一是文本归一化：`re.sub(r'\t+', ' ', ...)`、`re.sub(r'\n{3,}', '\n\n', ...)`、`.strip()`。二是注入字段，其中 `images = re.findall(r'!\[figure]\(\d+-figure-\d+.jpg.*?\)', page_content)` 从正文里的图片标记抽出图片引用；`headers = {"知识库名": kb_name, '文件名': self.file_name}` 把来源层级写进 metadata。注入后还有一次「短文档合并」：`num_tokens_embed(last) + num_tokens_embed(cur) <= child_chunk_size`（`child_chunk_size = min(DEFAULT_CHILD_CHUNK_SIZE, int(self.chunk_size / 2))`）或当前文档小于 `child_chunk_size/4` 就合并，并合并 title_lst / has_table / images。

**`ChineseTextSplitter.split_text` 的四级递进：** 先把 `[;；.!?。！？]` 后加换行（但引号内的句号要延后到引号之后），英文/中文省略号单独处理；超长行再按 `[,，.]` 切；还超长按双空格或多个换行切；最后按单空格切。注释解释：「很多规则中会考虑分号;，但是这里我把它忽略不计」。

## 关键取舍

**源码事实：** `qanything_kernel/core/retriever/general_document.py`（524 行）中 `LocalFileForInsert.__init__` 用 `validate_filename` + `safe_join` 重建路径，注释「Rebuild the expected path from trusted identifiers instead of trusting a path persisted in the database」；`table_process` 逐行累加表格时以 `num_tokens_embed(table_content + '\n' + line) > self.chunk_size` 为切分条件；`markdown_process` 给多切片前置 `###### 第{idx+1}段内容如下：`；`inject_metadata` 里 `images = re.findall(r'!\[figure]\(...`，短文档合并阈值是 `child_chunk_size/4`；URL 抓取重试间隔硬编码 `await asyncio.sleep(30)`。`ChineseTextSplitter.split_text` 注释「此处需要进一步优化逻辑」。

**架构推论：** 「强解析失败退快解析」保证可用性，但不同 loader 产出的 metadata 质量不一致（例如 fallback 的 `docx2txt` 没有 title_lst），下游只能靠 `.get(..., default)` 兜底。

**架构推论：** 「表格保头切片」是实用的，但 `get_table_infos` 用「连续两个 `|` 行且分隔行全是 `---`」判定表格，遇到合并单元格就失效。

**架构推论：** 「URL 三步降级」把外部依赖（jina.ai、newspaper）变成软失败，但 30 秒固定退避在网络差时会显著拖慢入库。

**架构推论：** 文本归一化与元数据注入合并在一个方法里，耦合了「清洗」与「标注」两件事，`create_documents` 的 Event 取消只覆盖切分循环。

**而有一处主核明显更强：「输入的元数据来源与转换过程要可追溯」。** PG 的 `COPY` 有明确的格式解析与错误行处理，`pg_stat_activity` 能看当前正在处理什么；QAnything 的 loader 降级路径只写 warning 日志，最终 Document 的 metadata 里没有「这是从哪条降级路径来的」标记。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/core/retriever/general_document.py` | `LocalFileForInsert` | 文件层编排器（524 行） |
| `qanything_kernel/core/retriever/general_document.py` | `split_file_to_docs` | 按扩展名路由到 loader，带降级 |
| `qanything_kernel/core/retriever/general_document.py` | `table_process` | 表格保头切片 |
| `qanything_kernel/core/retriever/general_document.py` | `inject_metadata` | 文本归一化 + 元数据注入 + 短文档合并 |
| `qanything_kernel/utils/splitter/chinese_text_splitter.py` | `ChineseTextSplitter` | 中文断句切分器 |
| `qanything_kernel/utils/splitter/chinese_text_splitter.py` | `split_text` | 四级递进正则断句 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：general_document.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/core/retriever/general_document.py)
- [LangChain Document Loaders 文档](https://python.langchain.com/docs/how_to/document_loader_text/)
- [PostgreSQL COPY 文档](https://www.postgresql.org/docs/current/sql-copy.html)

## 与主核 / AI 的关系

多格式接入与主核（多模态数据库内核）在「**异构输入如何收敛成统一表示**」这个问题上同构——而 PG 的 `COPY` 与外部表把这件事做成了声明式契约。

**「扩展名路由 + 分级容错」对应 PG 的 `COPY` 格式选项与外部数据包装器。** PG 的 `COPY ... CSV/TEXT/BINARY` 对不同格式有明确 parser，遇到坏行可用 `ON_ERROR` 处理；QAnything 的 if/elif 是硬编码分派，错误只落日志，没有「拒绝哪些行、如何报告」的契约。

**「safe_join 重建路径」对应 PG 的 `pg_locks` 与事务隔离下的资源定位。** PG 对对象的引用走 OID 而非用户给的路径字符串，天然避免路径穿越；QAnything 需要在应用层用 `validate_filename` + `safe_join` 手工防守——这正是近期 commit `fix: prevent upload filename path traversal` 的由来。

**「metadata 注入」对应 PG 的系统列与 `pg_settings.source`。** `headers = {"知识库名": ..., "文件名": ...}` 相当于给每行打上来源标签，但 PG 的 `xmin/xmax/cmin/cmax` 由系统维护且含事务语义，QAnything 的 metadata 是普通 JSON，可被下游任意改写。

**「短文档合并」对应 PG 的 TOAST 与填充因子。** 都是「小对象合并/大对象外挂」的存储优化，但 PG 可通过 `ALTER TABLE ... SET (fillfactor=...)` 配置，QAnything 的 `child_chunk_size/4` 是写死的启发式。

**而有一处主核明显更强：「转换路径要能被观测」。** PG 的 `EXPLAIN ANALYZE` 能展示执行路径、`pg_stat_activity` 能看当前查询；QAnything 的「jina 失败退 newspaper 再退 recursive loader」只在 warning 日志里留下痕迹，最终 Document 不携带来源路径标记——**agent 调试「为什么这个文档解析质量差」时缺少结构化依据**。

对 agent 工程最直接的价值有五条。其一，**「多源收敛到统一 Document」**：agent 的工具输出要归一化 metadata。其二，**「强路径 + 快兜底」**：关键解析服务要有降级方案。其三，**「路径安全在构造时做」**：不要信任数据库里存的路径。其四，**「表格保头切片」**：结构化数据在分块时不能丢列名。其五，**「降级路径要进 metadata」**：让下游能观测到数据处理走了哪条路。
