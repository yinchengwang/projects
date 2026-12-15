---
project: manticoresearch
feature: docstore-exprdocstore
title: docstore 与 exprdocstore 的文档存取：只存必要字段，需要原文时按 RowID 定位、按 DocID 回取
page_type: feature
schema_version: 2
refs:
  - path: src/docstore.cpp
    symbols: [Docstore_c, Docstore_c::Init, FindBlock, Docstore_c::GetDoc, ReadDocFromSmallBlock, ReadDocFromBigBlock, CreateFieldRemap, BLOCK_TYPE_SMALL, BLOCK_TYPE_BIG, STORAGE_VERSION, BlockCache_c]
  - path: src/docstore.h
    symbols: [Docstore_i, DocstoreBuilder_i, DocstoreRT_i, DocstoreSession_c, DocstoreFieldDesc_t, CollectDocstoreFields, SetupDocstoreFields]
  - path: src/exprdocstore.cpp
    symbols: [Expr_GetStored_T, CreateExpr_GetStoredField, CreateExpr_GetStoredAttr, GetBlob, GetDocID, SPH_EXPR_SET_DOCSTORE_ROWID, SPH_EXPR_SET_DOCSTORE_DOCID]
  - path: src/sphinxexpr.h
    symbols: [SPH_EXPR_SET_DOCSTORE_ROWID, SPH_EXPR_SET_DOCSTORE_DOCID]
  - path: src/sphinxexpr.cpp
    symbols: [UsesDocstore, CreateExpr_GetStoredField, IsStored]
  - path: src/daemon/minimize_aggr_result.cpp
    symbols: [SetupPostlimitExprs, EvalPostlimitExprs]
---

# docstore 与 exprdocstore 的文档存取：只存必要字段，需要原文时按 RowID 定位、按 DocID 回取

## 先讲个场景

你执行 `SELECT body FROM t WHERE title='hello'`，返回的不是匹配到的词，而是存入时的原文 `body`。但倒排索引里只保存 docid、词位置和字段掩码，并不保存整段原文——否则索引会膨胀到和原始语料一样大。Manticore 的做法是把「检索所需的最小信息」放在倒排里，把「用户可能想看但检索用不到」的字段单独放进 docstore（磁盘上通常是 `.spds` 文件），并且**默认只有显式标记 stored 的字段才会进去**。查询执行时，排完序、确定要返回哪些行之后，才通过 exprdocstore 的表达式按 docid（或按 RowID）回查 docstore，把原文取回来填进结果集。这篇讲的就是这条「先检索、后取回」的链：docstore 文件里行号到块偏移的映射怎么做到随机取回近乎常数时间，exprdocstore 的表达式怎么在求值时才触发取回，以及为什么默认只存 ID 是一个划算的取舍。理解这条链的关键，是把「写索引时的字段布局」「磁盘文件的物理结构」「查询期的会话装配」三件事分开：它们分别解决「存什么」「怎么快速找到」「何时取回」三个独立问题，耦合点只有一个——schema 推导出来的字段序号表。

## 一句话职责

`Docstore_c` 用有序的块偏移表把 RowID 映射到文件块，按块读取并解压后取出指定字段；`Expr_GetStored_T` 作为「存储字段表达式」持有 docstore 会话，在 `Eval` / `IntEval` / `StringEval` 求值时用当前匹配的 DocID（postlimit 阶段）或 RowID（最终阶段）调 `GetDoc` 回取原文，把取回推迟到真正需要输出的时刻。

## 机制是什么

### 它解决什么

**第一，把原文从检索路径里剥离。** 倒排索引只需要词、docid、位置和字段掩码就能完成匹配与打分。`DocstoreFieldDesc_t` 的布局是 schema 的纯函数：`CollectDocstoreFields` 先遍历所有字段，只有 `IsFieldStored` 为真的才以 `DOCSTORE_TEXT` 加入；再遍历属性，只有 `IsAttrStored` 为真的才以 `DOCSTORE_ATTR` 加入；最后对带 `HasKnnChunkSpans` 的向量属性追加 `DOCSTORE_KNN_CHUNK_SPANS` 条目——**但前提是前面已经有条目，span 条目自己不会凭空创建一份 docstore**。检索路径完全不知道这些字段的存在，取回是独立的一步。

**第二，用块偏移表换掉全文件扫描。** `Docstore_c::Init` 读文件头里的版本、块大小、压缩方式、字段表，再读块数 `uNumBlocks` 与块表起始偏移 `tHeaderOffset`，跳到块表逐个读 `(m_tRowID, m_eType, m_tOffset)`。相邻两条块记录的差值就是上一块的大小；块按 RowID 有序。`FindBlock` 用 `sphBinarySearchFirst` 在块表里找出「起始 RowID ≤ 目标 RowID 的最大那块」，然后 `GetDoc` 据块类型分派到小块的 `ReadDocFromSmallBlock` 或大块的 `ReadDocFromBigBlock`。**随机取一篇文档是一次二分 + 一次块读取，与文档总数无关。**

**第三，把取回绑定到表达式求值。** `exprdocstore.cpp` 里的 `Expr_GetStored_T<POSTLIMIT>` 是一个 `ISphExpr`，`IsStored()` 与 `UsesDocstore()` 都返回 true。它的 `Command` 接收 `SPH_EXPR_SET_DOCSTORE_DOCID`（postlimit 阶段，按 docid 取）或 `SPH_EXPR_SET_DOCSTORE_ROWID`（最终阶段，按 RowID 取），记下 docstore 指针、session id 与字段 id；真正的取回发生在 `Eval` / `IntEval` / `StringEval` 被调用时，即 sorter 需要输出某一列的那一行。**这就是为什么取回发生在求值阶段：表达式只有在被求值那一刻才知道当前是哪一行。**

<figure class="wiki-viz" data-viz="manticoresearch-docstore-rowid-offset" data-kind="struct-layout" data-title="docstore 块表中 RowID 到文件偏移的映射" data-steps="1"></figure>

### 它不解决什么

- **不参与匹配。** 没有被标记 stored 的字段不进 docstore，查询条件也不会从 docstore 里取词——它只服务输出。
- **不存全文字段的倒排。** docstore 存的是原文字节，检索仍然走 `.spd` / `.spp` / `.spe`。
- **不保证每次都读盘。** 解压后的块会进 `BlockCache_c`（LRU），同一块内的多篇文档取回会命中缓存。
- **不负责高亮。** 高亮依赖原文，但把原文交给 snippet 模块是查询层的事，docstore 只提供字节。
- **不自己决定哪些字段 stored。** 布局由 schema 决定（见 f01/d01），docstore 只按 `SetupDocstoreFields` 建好的字段表读写。

### 上下游是谁

- **上游**：索引构建器在 `sphinx.cpp` / `accumulator.cpp` / `attrindex_merge.cpp` 里 `CreateDocstoreBuilder` + `SetupDocstoreFields` + `AddDoc`，把标记 stored 的字段写进 `.spds`。
- **下游**：`SetupPostlimitExprs` 在最终聚合阶段给存储字段表达式装会话；sorter 求值 `Expr_GetStored_T` 时回取原文。
- **协作方**：`DocstoreSession_c` 提供 session id，`DocstoreReaders_c` 按 session 复用 `CSphReader`，`BlockCache_c` 缓存解压块，二者都由 `InitDocstore(iCacheSize)` 初始化。

## 数据结构长什么样

docstore 文件由三部分组成：头部、块表、块数据区。头部依次是 `uStorageVersion`（当前 `STORAGE_VERSION = 1`）、块大小 `m_uBlockSize`（默认 `DEFAULT_DOCSTORE_BLOCK = 16384`）、压缩字节、字段表（`DocstoreFields_c::Load`）、块数 `uNumBlocks` 与块表偏移 `tHeaderOffset`。块表里每条是一个 `Block_t`：`m_tRowID` 用差分 zip 编码（`UnzipRowid`），`m_tOffset` 也是差分（`UnzipOffset`），`m_eType` 是 `BLOCK_TYPE_SMALL` 或 `BLOCK_TYPE_BIG`，大块还多一个 `m_uHeaderSize`。**块按 RowID 升序、按偏移升序排布，且块间无空洞**——这是二分查找与「用下一块偏移减当前偏移得到块大小」两个技巧成立的前提。

小块把多行文档打包在一起，每次读取整块解压，用 `MemoryReader2_c` 在内存里逐行扫描：每行以一个 `DOC_FLAG_ALL_EMPTY` / `DOC_FLAG_EMPTY_BITMASK` 标志开头，若带 bitmask 则用 `CSphBitvec` 标记哪些字段为空，非空字段依次是 zip 编码的长度和字节内容；`ProcessSmallBlockDoc` 用 `CreateFieldRemap` 把文件字段序号映射到结果集字段序号，只把请求的那几个字段填进结果。大块则把一个大字段单独存，`FieldInfo_t` 记录 `m_uFlags` / `m_uCompressedLen` / `m_uUncompressedLen`，`UncompressBigBlockField` 按字段偏移单独读取解压。

`DocstoreSession_c` 里有两种会话信息：`InfoRowID_t` 只有 `m_pDocstore` 与 `m_iSessionId`，用于最终阶段按 RowID 取；`InfoDocID_t` 多一个 `std::optional<CSphAttrLocator> m_tDocidLocator`，用于 postlimit 阶段从 match 属性里取 docid。`Expr_GetStored_T<false>` 特化走 RowID 路径，`<true>` 走 DocID 路径，**模板参数 POSTLIMIT 直接编码了「用哪种键回取」这一差异**。把字段表、块表、会话信息三层结构合起来看，键的流转是：查询拿到 match → 表达式从 match 取 RowID 或 DocID → `GetDoc` 二分定位块 → 块内定位行 → 填回结果字段。

还有一个容易被忽略的细节：小块的 `MemoryReader2_c` 是在**解压后的内存块**上逐行推进的，行与行之间没有索引，全靠字段长度前缀跳过。所以「常数时间取回」准确说是「与块大小成正比、与文档总数无关」——默认 16 KB 的块把常数压得很小，加上 LRU 缓存，热点块的取回几乎不碰磁盘。大块则不同：它把一个超长字段单独放，`FieldInfo_t` 直接给出该字段的压缩长度与原始长度，`UncompressBigBlockField` 按字段偏移精确读取，不必扫描同块的其他字段。两种块型的分工是「短字段批量打包、长字段单独成块」，对应的是文档字段长度分布里绝大多数短、极少数长的现实分布。文件头里的 `m_uBlockSize` 不只是写盘时的打包粒度，也是读取时的预取粒度：`CreateReader(iSessionId)` 把块大小交给 `DocstoreReaders_c`，后者按 session 为每条查询流准备独立的 `CSphReader`，`ReadFromFile` 就按块偏移做一次定长预读。会话级 reader 与 LRU 块缓存是两层不同的加速：前者省掉重复的系统调用与 seek，后者省掉重复的解压计算——**它们的键分别是 session id 和 (index id, block offset)，互不干扰**。

## 怎么实现的

### 第一步：从 schema 推导字段布局

`SetupDocstoreFields(tFields, tSchema, bWithChunkSpans)` 先调 `CollectDocstoreFields` 得到字段描述表，再逐条 `AddField`，最后断言表非空。`bWithChunkSpans` 控制是否追加 KNN span 条目——旧布局（`bLegacyLayout = false`）不追加。`GetNumKnnChunkSpansDocstoreFields` 在没有 stored 字段也没有 stored 属性时直接返回 0。`AddEmptyKnnChunkSpansToDoc` 给文档追加空 span 条目，等 embedding 生成时再回填。**布局是 schema 的纯函数，所以同一张表的所有 chunk 共享同一份字段序号，这是跨 chunk 合并 docstore 的前提。**

### 第二步：加载文件与块表

`Docstore_c::Init` 打开 `.spds`，读版本（大于 `STORAGE_VERSION` 就报「file is v.X, binary is v.1」）、块大小、压缩方式、字段表；`uNumBlocks` 为 0 就是空索引。随后 `tReader.SeekTo(tHeaderOffset, 0)` 读块表，逐条累加 RowID 与偏移的差分值，大块额外读 `m_uHeaderSize`；最后用相邻偏移差算出每块大小，末块大小由 `tHeaderOffset - 最后一块偏移` 得出。

### 第三步：定位块

`FindBlock(tRowID)` 用 `sphBinarySearchFirst(m_dBlocks.Begin(), m_dBlocks.End()-1, bind(&Block_t::m_tRowID), tRowID)` 找第一个 RowID 不小于目标的块。若找到的块起始 RowID 大于目标，就返回它的前一块（除非它已是第一块）。**这块就是目标 RowID 所在的压缩块**——块内有多行，所以还要进一步定位行。

### 第四步：小块内逐行扫描

`ReadDocFromSmallBlock` 先查 `BlockCache_c`，未命中就 `UncompressSmallBlock` 读盘解压（块的 `BLOCK_FLAG_COMPRESSED` 决定是否有压缩长度字段），把结果加入 LRU 缓存。然后 `CreateFieldRemap` 建字段映射，`MemoryReader2_c` 从块首开始逐行 `ProcessSmallBlockDoc`：行号从块起始 RowID 递增，命中目标就填字段并 break；`DOC_FLAG_ALL_EMPTY` 直接把结果字段全部清空，`DOC_FLAG_EMPTY_BITMASK` 用位图跳过空字段。**小块扫描的代价被块大小（默认 16 KB）与 LRU 缓存压住，不是按文档数增长。**

### 第五步：大块按字段读取

`ReadDocFromBigBlock` 面对单字段超长的情况：按字段序号定位 `FieldInfo_t`，`UncompressBigBlockField` 按 `m_uCompressedLen` 或 `m_uUncompressedLen` 读字节并解压，`ProcessBigBlockField` 把结果装进 `tResult.m_dFields[iFieldInRset]`。`bPack` 为真时走 `PackData` 打包形式，供 packed 表达式直接返回指针。

### 第六步：表达式在求值时取回

`Expr_GetStored_T::Command` 收到 `SPH_EXPR_SET_DOCSTORE_DOCID` 时记下 `InfoDocID_t`，用 `GetFieldId(m_sField, m_eDocstoreType)` 拿到字段 id；收到 `SPH_EXPR_SET_DOCSTORE_ROWID` 时记下 `InfoRowID_t`。`GetBlob` 先检查 `m_pDocstore` 与字段 id 都有效，再用 `GetDocID`（按 locator 或 `sphGetDocID`）取键，调 `GetDoc`；`StringEval` 把第一个字段的数据指针交出去，`IntEval` / `Int64Eval` 按 blob 长度（4 或 8 字节）转成整数。`GetBlobPacked` 传 `bPack=true`，让 `StringEvalPacked` 直接返回打包指针。

<figure class="wiki-viz" data-viz="manticoresearch-exprdocstore-eval-flow" data-kind="flow-chart" data-title="exprdocstore 表达式取字段的分支" data-steps="5"></figure>

## 一次操作里数据怎么变

以 `SELECT stored_body FROM t WHERE title='hello' LIMIT 10` 且 `stored_body` 是 stored 字段为例：

1. **建索引期**：`SetupDocstoreFields` 按 schema 建字段表，`AddDoc(RowID, Doc)` 把原文写进 `.spds`，块按 RowID 顺序追加。
2. **检索期**：`title='hello'` 走倒排，得到 10 条结果的 RowID；docstore 完全不参与。
3. **装会话**：`SetupPostlimitExprs` 给 `stored_body` 对应的 `Expr_GetStored_T<true>` 发 `SPH_EXPR_SET_DOCSTORE_DOCID`，记下当前 docstore 与 session id。
4. **排序后输出**：sorter 为每条结果求值 `StringEval` → `GetBlob` → `GetDoc`：`FindBlock` 二分定位块，小块路径查 LRU 缓存或解压，逐行扫到目标 RowID，只把 `stored_body` 字段填进结果。
5. **返回**：10 行原文被填进结果集，未被请求的其他 stored 字段一概不取。

把这五步按「谁持有键」再读一遍会更清楚：建索引期键是 RowID（文档在表内的物理行号），它随写入分配、随合并重排；查询期 WHERE 命中的是 docid，排序后 sorter 里每条 match 同时带着 docid 与 RowID；postlimit 表达式用 docid 回取（因为此时 RowID 尚未最终确定），最终阶段用 RowID 回取（此时行已经定稿）。docstore 文件本身只认 RowID，所以 `Expr_GetStored_T<true>` 的 `GetDocID` 拿到 docid 后，还要靠索引的 docid→RowID 映射才能落到块表——这一步属于索引层，不在 docstore 文件里。**「docid 是逻辑身份、RowID 是物理位置」这条区分，是理解两条取回路径为何并存的关键。** 一个边界情形也值得记：多表聚合的结果里，同名的 stored 字段可能来自不同 chunk，`CreateFieldRemap` 把文件字段序号映射到**该文件自己的**结果字段位置，而 `DocstoreSession_c` 的 session id 决定用哪个 reader 与缓存——两层合起来保证「A 表的 body 不会被 B 表的 body 串走」。

贯穿这五步的不变量是：**取回的键来自 match，取回的时机在求值，取回的范围只有被请求字段**。变体也清楚：最终阶段的表达式用 `<false>` 特化，按 `m_tRowID` 取；postlimit 阶段用 `<true>` 特化，按 match 属性里的 docid 取；涉及 `float_vector` / `int64set` 等指针属性时 `Int64Eval` 走 `sphPackPtrAttr` 打包路径。一个字段若没有 stored 标记，`GetFieldId` 返回 -1，表达式的 `m_dFieldIds` 为空，`GetBlob` 直接返回空——**缺失字段不报错，只是取不到内容**。

再补两个实现层的细节，说明「惰性取回」并不是无代价的：其一，`CreateFieldRemap` 用二分查找把文件的字段序号映射到结果集字段序号，只有映射不为 -1 的字段才被 `PackData` 填进结果，所以「只取被请求字段」是通过字段 remap 表实现的，而不是靠扫描时跳过；其二，多表聚合时每条 match 可能来自不同的 docstore，`SetupPostlimitExprs` 把 docstore 指针与 session id 装进表达式，sorter 在合并后再求值，靠的就是这个会话指针区分来源。这两点合起来解释了为什么 exprdocstore 需要一个独立的 `DocstoreSession_c` 而不是直接持有全局 docstore——**会话是按查询、按来源动态的，不能是静态配置**。

<figure class="wiki-viz" data-viz="manticoresearch-docstore-stored-state" data-kind="state-diff" data-title="stored 字段开启前后的索引体积与取回路径" data-steps="3"></figure>

## 关键取舍

**默认只存 ID vs 存全部原文。** stored 字段让索引多一份原文副本，显著增大体积；不存则无法高效回取原文。Manticore 选择默认不存、按需标记，代价是需要原文时必须走一次 docstore 读取，收益是倒排索引保持紧凑、缓存友好。

**块式压缩 vs 逐文档存储。** 多行打包进 16 KB 块再整体压缩，压缩率高、随机取回靠块表二分；代价是取一行也要解压整块。LRU 块缓存把同一块内的多次取回摊薄，适合「结果集里相邻文档」的访问模式。

**按 RowID 与按 DocID 两套键 vs 统一一种。** postlimit 阶段 match 里只有 docid，最终阶段有 RowID，于是用模板参数分出两条路径；代价是两套特化代码，收益是各自阶段都不用额外转换。

**取回推迟到求值 vs 检索时预先取。** 预先取会把所有候选文档的原文都读一遍，绝大多数用不到；推迟到求值只取真正输出的行，这是「惰性取回」的典型收益。

## 边界与常见误解

- **以为 docstore 里能搜到词，其实它只存原文字节**：匹配走倒排，docstore 不建索引。
- **以为所有字段都会自动 stored，其实只有 `IsFieldStored` / `IsAttrStored` 为真的字段才进 docstore**：默认字段不存。
- **以为随机取文档要扫全文件，其实 `FindBlock` 二分定位块、块表给出偏移**：取回时间与文档总数无关。
- **以为每次取回都读盘，其实解压块进 `BlockCache_c`（LRU）**：同块多次取回命中缓存。
- **以为 `stored_body` 这类字段在 WHERE 阶段就被取出，其实它在 sorter 求值时才取**：`UsesDocstore()` 为真就是把取回推迟到求值。
- **以为缺失字段会报错，其实 `GetFieldId` 返回 -1 后 `GetBlob` 直接返回空**：结果里那一列是空值。
- **以为 KNN span 条目会单独创建 docstore，其实 `CollectDocstoreFields` 只在已有 stored 条目时才追加它**：没有原文可指时 span 没有意义。
- **以为 `Docstore_i::GetDoc` 按 docid 定位，其实它按 RowID**：按 docid 的转换由 `Expr_GetStored_T<true>` 的 `GetDocID` 完成。
- **以为 RT 表有和磁盘表一样的 `.spds` 文件，其实 `DocstoreRT_c` 的内存 docstore 随 RAM 段存盘**：接口同源，物理位置不同。
- **以为「常数时间取回」等于一次读一个字段，其实小块在解压后的内存块里逐行推进**：代价与块大小（默认 16 KB）成正比，只是与文档总数无关。
- **以为 `m_dFieldIds` 为空是配置错误，其实它只是说明这个字段没有 stored 标记**：`GetBlob` 返回空 blob，结果列留空，不抛异常。

## 源码落点

块表与取回实现在 `src/docstore.cpp` 的 `Docstore_c` / `Docstore_c::Init` / `FindBlock` / `Docstore_c::GetDoc` / `ReadDocFromSmallBlock` / `ReadDocFromBigBlock` / `CreateFieldRemap` / `BlockCache_c`，块类型与版本常量在同文件的 `BLOCK_TYPE_SMALL` / `BLOCK_TYPE_BIG` / `STORAGE_VERSION`。接口与布局推导在 `src/docstore.h` 的 `Docstore_i` / `DocstoreBuilder_i` / `DocstoreRT_i` / `DocstoreSession_c` / `CollectDocstoreFields` / `SetupDocstoreFields`。表达式取回在 `src/exprdocstore.cpp` 的 `Expr_GetStored_T` / `CreateExpr_GetStoredField` / `CreateExpr_GetStoredAttr` / `GetBlob` / `GetDocID`，会话命令常量在 `src/sphinxexpr.h` 的 `SPH_EXPR_SET_DOCSTORE_ROWID` / `SPH_EXPR_SET_DOCSTORE_DOCID`，postlimit 会话装配在 `src/daemon/minimize_aggr_result.cpp` 的 `SetupPostlimitExprs` / `EvalPostlimitExprs`。

## 参考

- [Manticore 官方手册：stored fields 与 docstore](https://manual.manticoresearch.com/Creating_a_table/Data_types#Stored-fields)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方手册：SELECT 的表达式与列](https://manual.manticoresearch.com/Searching/Expressions)

## 与主核 / AI 的关系

这一页对应「检索结构与展示数据分离」这一通用模式：把高频检索所需的最小信息放在快路径，把低频但昂贵的原文放在慢路径，只在真正需要输出时按 id 回取。对 agent 系统来说，向量库只存 embedding、原文放在对象存储、检索后用 id 回取正文，几乎是同一套骨架。Manticore 给出三条可借鉴的纪律：**布局由 schema 决定**（字段序号是跨 chunk 的稳定契约）、**用有序块表 + 二分把随机取回压到与总量无关**、**把昂贵取回推迟到求值时刻**（`UsesDocstore()` 把「这一列会触发回取」变成可查询的属性）。同时也要看到代价：stored 字段让索引多一份原文，块压缩让取一行也要解一块，这两笔账要在建表时根据「是否真要回原文」来决定——**默认不存、按需开启，是把选择权交给使用者的务实做法**。
