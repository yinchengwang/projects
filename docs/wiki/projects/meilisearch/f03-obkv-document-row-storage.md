---
project: meilisearch
feature: obkv-document-row-storage
title: 文档的 OBKV 行式存储：命中之后怎么按 ID 取回原始 JSON
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/documents/mod.rs
    symbols: [obkv_to_object, DocumentsBatchIndex, DOCUMENTS_BATCH_INDEX_KEY]
  - path: crates/milli/src/documents/builder.rs
    symbols: [DocumentsBatchBuilder, append_json_object, into_inner]
  - path: crates/milli/src/documents/reader.rs
    symbols: [DocumentsBatchReader, from_reader, DocumentsBatchCursor]
  - path: crates/milli/src/index.rs
    symbols: [Index, document, iter_documents, documents, external_id_of]
  - path: crates/milli/src/external_documents_ids.rs
    symbols: [ExternalDocumentsIds, get]
  - path: crates/milli/src/update/index_documents/typed_chunk.rs
    symbols: [write_typed_chunk_into_index, KvWriter]
---

# 文档的 OBKV 行式存储：命中之后怎么按 ID 取回原始 JSON

## 先讲个场景

用户在搜索框里输入 "wireless headphones"，毫秒级拿到十条结果，每条都带着标题、价格、品牌、图片 URL 等原始字段。你可能会想：这些字段是不是也存在倒排表里？答案是「不全是」。倒排表只存「词项 → 文档 ID 位图」，它回答的是「哪几篇文档命中」，但回答不了「这篇文档的标题原文是什么」。原始字段存在另一套结构里——以内部文档 ID 为键、以一整行紧凑字节为值的行存库 `documents`。

这行字节不是原始 JSON 原文，而是一种叫 OBKV（Ordered Binary Key-Value）的紧凑编码：字段名被换成数字字段 ID，值序列化成 JSON 字节，按字段 ID 升序连续排在一行里。{"id":"a","title":"耳机","price":299} 存进 OBKV 后，重复的字段名字符串只留一份映射（在字段表里），每行只写字段号与值。搜索命中给出内部 ID 后，引擎一次点查取出这行字节，再用字段表把字段号翻译回名字、把值反序列化成 JSON——这就是「显示原始文档」的全过程。

这一页讲的就是这行 OBKV 的结构、它怎么被写入与回读，以及「只回传部分字段」为什么低成本。读完你会明白：为什么字段 ID 必须有序、为什么改字段映射会让旧文档读不出来、以及行存与倒排为什么在数据形状上完全不同。

## 一句话职责

`DocumentsBatchBuilder::append_json_object` 把一篇 JSON 文档的字段名通过 `DocumentsBatchIndex` 换成 `FieldId`、值序列化成 JSON 字节，按字段号升序写进一行 OBKV（键是内部文档号）；回读时 `Index::document(rtxn, id)` 按内部号取出 `KvReaderU16`，`obkv_to_object` 用字段表把字段号翻译回名字并反序列化值——行存负责「还原原文」，倒排负责「找到谁」。

## 机制是什么

### 它解决什么

**第一，让回显成本与命中数成正比。** 搜索的 Top-K 命中只有十条量级，若把整篇原文塞进倒排表的每条 posting，倒排体积会爆炸且无法位打包。行存把原文单独放，按内部 ID 点查——取十条文档就是十次 LMDB 点查，与索引总规模无关。`Index::document` 的实现就是 `self.documents.get(rtxn, &id)`，一次 B-tree 查找。

**第二，省掉重复字段名。** 一万篇文档都有 "title" 字段，若每行写一遍 "title" 字符串，浪费大量空间。OBKV 用数字字段 ID 代替字段名：字段号到名字的映射只存一份（`DocumentsBatchIndex` / `FieldsIdsMap`），每行只存「字段号 + 值字节」。字段号是 `u16`（`KvReaderU16`），比字符串短得多；值仍是序列化的 JSON 字节，所以嵌套对象、数组等复杂值也能原样保留。

**第三，支持只回传部分字段。** 命中十条结果但用户只要标题与价格时，回读可以只遍历需要的字段号，不必把整行所有字段都反序列化。`obkv_to_object` 遍历的是 `obkv.iter()` 的每个 (field_id, value)——理论上可以按字段号过滤（这是 f01 讲过的字段能力在展示侧的延伸）。行式布局让「一篇文档的所有字段挨在一起」，按文档取字段很自然；列存（fast field 那类结构）则让「跨文档取同一字段」高效——两者互补。

<figure class="wiki-viz" data-viz="meilisearch-obkv-document-row-storage-struct" data-kind="struct-layout" data-title="OBKV 值里字段 ID 与字段值字节的排布"></figure>

### 它为什么值得单独讲

行存是「搜索结果能不能正确显示」的最后一环。倒排、排序、过滤做得再快，若行存取回的字段错位或缺字段，用户看到的就是错误结果。OBKV 的有序约束、字段映射的一致性、值反序列化的错误路径，都是排障时经常碰到的点。而且它把 f01（字段 ID 分配）与 f02（文档 ID 映射）串起来：字段号来自 `FieldsIdsMap`，行键来自 `ExternalDocumentsIds` 翻译出的内部号——两套 ID 在这里汇合。

### 它不解决什么

- **不压缩字段值。** OBKV 省的是重复字段名，字段值本身仍是 `serde_json::to_writer` 写出的 JSON 字节；值的压缩属于 docstore 层或 grenad 压缩，不在这行编码里。
- **不保存字段类型的强约束。** 值是任意 JSON（`serde_json::Value`），字段类型由 schema/settings 在抽取时校验，行存只负责原样保存与还原。
- **不处理字段映射的演进。** 字段号与名字的绑定一旦写进文档，改映射后旧行可能读不出字段名；`obkv_to_object` 找不到字段号会报 `FieldIdMapMissingEntry`。
- **不提供「按字段值查询」。** 取行只能按内部文档号；按值查找是倒排和过滤索引的职责。

### 上下游是谁

- **上游**：`DocumentsBatchBuilder::append_json_object` 在导入批次里构造 OBKV；`typed_chunk.rs` 把 del/add 合并后的最终文档写进 `index.documents`。
- **下游**：`obkv_to_object` 把行还原成 JSON 对象；`Index::external_id_of` 从行里取出主键字段、配合映射库翻译回业务 ID；搜索结果组装时按命中 ID 批量取文档。
- **邻居**：`FieldsIdsMap` / `DocumentsBatchIndex` 管字段号到名字的映射；`ExternalDocumentsIds` 管业务主键到内部号的映射。

## 数据结构长什么样

### OBKV 是「字段号→值字节」的有序序列

OBKV crate 不在 milli 仓内（它是独立依赖），但从调用代码能确定它的契约：`obkv::KvWriter::new(&mut buffer)` 建写入器，`writer.insert(field_id, &value_bytes)` 按字段号插入，`writer.into_inner()` 取出整行字节；回读用 `obkv::KvReader`，`iter()` 按字段号升序产出 `(field_id, value)`。builder 的注释明确要求字段号有序：`append_json_object` 先 `object.keys().map(|k| fields_index.insert(k))` 收集字段号，再 `fields_ids.sort_unstable()` 排序，才逐个 `writer.insert`——如果顺序错了，OBKV 写入器会拒绝或产生非法行。

一行 OBKV 的逻辑形状是：`[(fid_0, value_bytes_0), (fid_1, value_bytes_1), ...]`，字段号升序、值连续。没有字段名字符串、没有类型转换、没有占位符。字段号是 `u16`（`KvReaderU16`），值与 JSON 原文一一对应。值的字节就是 `serde_json::to_writer` 的输出，字符串带引号、数字是十进制文本、嵌套对象与数组保持原始 JSON 形态——OBKV 不解释值的语义，只负责按号存放与按号切分。

### 有序字段号为什么是硬约束

`KvWriter` 的插入必须升序，这不是性能建议而是格式契约：读端 `KvReader::iter()` 按字节顺序线性扫描字段号，靠递增关系判断边界。如果写入顺序打乱，读端会把后续字段误当成前一个字段的值。builder 在收集字段号后立刻 `sort_unstable()`，就是为了保证这一点；而字段号又来自 `DocumentsBatchIndex::insert` 的分配顺序，所以「字段名→号」的映射与「号→值」的行字节必须来自同一张字段表——跨批次混用字段表会导致号对不上值，这是字段号一旦分配就不能复用的根本原因。

### DocumentsBatchIndex 是批次内的字段表

`DocumentsBatchIndex(pub BiHashMap<FieldId, String>)` 是一张双向映射：字段名→字段号、字段号→字段名都有。`insert(field)` 查 `get_by_right(field)`，已存在就返回旧号，否则用 `self.0.len() as FieldId` 当新号插入。`append_json_object` 每处理一篇文档都用它把字段名换成号，处理完所有文档后，`into_inner` 把整张 `DocumentsBatchIndex` 序列化成 JSON、写到 grenad 文件的最后一个键 `DOCUMENTS_BATCH_INDEX_KEY = u64::MAX.to_be_bytes()`——用一个不可能与文档号冲突的最大键存「字段表」，读的时候先 `move_on_key_equal_to` 取它，再流式读文档行。

### documents 库以内部 ID 为键

`Index::document` 用 `self.documents.get(rtxn, &id)` 从 LMDB 取行，`id` 是 `DocumentId(u32)`（由 f02 的内部号分配得到）。取不到抛 `UserError::UnknownInternalDocumentId`。`iter_documents(ids)` 按给定 ID 顺序迭代，`documents()` 收集成 `Vec<(DocumentId, KvReaderU16)>`，`all_documents()` 用 `documents_ids(rtxn)?` 的主位图遍历全部存活文档。批量取行时「缺失一篇就报错」——这是行存与位图一致性的体现：位图说某号存活，行存却找不到，属于数据损坏。

### 从行里反查业务主键

`Index::external_id_of(rtxn, id, fields_ids_map)` 从内部号出发还原业务主键：先 `document(rtxn, id)` 取行，再从行里找到主键字段的值。配合 `ExternalDocumentsIds::get(rtxn, external_id)` 的正向查询，两个方向构成闭环——搜索命中内部号后展示业务 ID，或用户给业务 ID 反查内部号。

<figure class="wiki-viz" data-viz="meilisearch-obkv-document-row-storage-steps" data-kind="step-machine" data-title="从内部文档 ID 取回并反序列化文档的步骤"></figure>

## 怎么实现的

### 第一步：导入时把 JSON 切成字段号与值

`DocumentsBatchBuilder::append_json_object` 拿到一个 `Object`（`serde_json::Map`），先把每个 key 通过 `fields_index.insert(k)` 换成字段号，排序，然后清空复用缓冲区：对每个字段号，从字段表取回名字 `name(field_id)`，用 `to_writer(&mut value_buffer, &object[key])` 把值序列化成 JSON 字节，`writer.insert(field_id, &value_buffer)` 写进 OBKV。字段号有序是硬约束，排序那一步不能省。

### 第二步：内部号当键，整行当值

一行写完后，`let internal_id = self.documents_count.to_be_bytes()` 用递增计数器当临时内部号（批次内从 0 开始），`document_bytes = writer.into_inner()?` 取出整行，`self.writer.insert(internal_id, &document_bytes)` 以 grenad 有序文件的形式落盘。`documents_count += 1` 推进下一行。注意这里的内部号是批次内的临时号，正式写入索引时会由 `transform.rs` 的 `ExternalDocumentsIds` 映射转换成正式内部号——批次文件只是中间格式。

### 第三步：字段表放在文件末尾

`into_inner()` 把 `DocumentsBatchIndex` 序列化成 JSON，写到 `DOCUMENTS_BATCH_INDEX_KEY`（`u64::MAX` 的大端字节）这个绝对最后的键。因为 grenad 文件按键有序，u64::MAX 保证它排在所有文档行之后。读端 `DocumentsBatchReader::from_reader` 先 `move_on_key_equal_to(DOCUMENTS_BATCH_INDEX_KEY)` 取出字段表，拿不到就报 `InvalidDocumentFormat`；拿到后构造 reader，之后每个文档行都能用这张表翻译字段号。

### 第四步：写进索引的 documents 库

`typed_chunk.rs` 的 `write_typed_chunk_into_index` 处理 `TypedChunk::Documents` 时，用 `KvWriter` 逐字段构造最终 OBKV 行，以正式内部号 `docid` 为键 `db.put(wtxn, &docid, &writer.into_inner()?)` 写进 `index.documents`。若文档被删空（OBKV 为空），走 `db.delete(wtxn, &docid)`。这里与 f02 的映射变更同一个事务：写行、写映射、写位图一起提交。

### 第五步：回读时一次点查取整行

搜索拿到命中 ID 后，`Index::document(rtxn, id)` 做一次 `self.documents.get(rtxn, &id)` 拿到 `KvReaderU16`。这是内存映射的零拷贝读取——`KvReaderU16` 借用的是 LMDB 页面的字节，不需要复制整行。`iter_documents` 按 ID 顺序批量取，`documents()` 收集成向量；命中十条就十次点查，成本与命中数成正比。

### 第六步：字段号翻译回名字，值反序列化

`obkv_to_object(obkv, index)` 遍历 `obkv.iter()`，对每个 `(field_id, value)`：先 `index.name(field_id)` 拿字段名，拿不到报 `FieldIdMapMissingEntry { field_id, process: "obkv_to_object" }`；再 `serde_json::from_slice(value)` 把值字节反序列化成 JSON 值，失败报 `InternalError::SerdeJson`；最后收集成 `(字段名, 值)` 的对象。这一步把紧凑的二进制行还原成用户看到的 JSON 文档。

### 第七步：只回传部分字段为什么可行

因为每行是「字段号→值」的序列，回读时可以只取需要的字段号：`obkv.iter()` 是按需遍历，配合字段号过滤就能跳过不需要的字段值，避免反序列化大字段。设置一个查询只请求 `title` 时，引擎只需遍历到 `title` 的字段号、反序列化那一个值。行式布局让「按文档取字段」成为自然操作——所有字段挨在一起，一次点查就拿到整行的字段号序列；若用列存，取一篇文档的所有字段反而要跨多个列拼接。

### 第八步：字段映射错位的失败模式

`obkv_to_object` 最典型的失败是字段表与行里的字段号对不上：旧文档用字段号 5 表示 "title"，新的字段表里 5 指向 "price"，回读就会把标题当价格显示（静默错位）；若新表根本没有 5，就报 `FieldIdMapMissingEntry`。字段号是 `DocumentsBatchIndex` / `FieldsIdsMap` 分配的下标，改 schema 时字段号必须保持一致——这就是 f01 讲的「字段删除留空洞、不立即复用」在展示侧的必要性：复用旧号会让旧行读出错误字段。

### 第九步：值不是原始 JSON 字节的保证

`append_json_object` 用 `serde_json::to_writer` 序列化值，`obkv_to_object` 用 `serde_json::from_slice` 反序列化——往返是 JSON 语义，不保证字节完全一致（键顺序、空格等可能变化）。文档注释说的是「还原成 JSON 对象」，不是「还原原始字节」。对展示来说语义等价就够了；若需要字节级原文，得由调用层额外保存。

### 第十步：行存与倒排的分工总结

倒排回答「哪些文档命中」（位图），行存回答「命中文档的原文是什么」（OBKV 行）。两者用同一个内部文档号连接：倒排位图里的 u32 与 `documents` 库的键是同一个号。写入时一次导入同时产出两路数据，查询时先走倒排/排序得到 Top-K 的 ID，再按 ID 取行组装结果。两路数据的一致性由「同一事务写回」保证——f02 讲过映射、位图、行在同事务变，任一路缺失都会导致 `UnknownInternalDocumentId` 或字段错位。

<figure class="wiki-viz" data-viz="meilisearch-obkv-document-row-storage-diff" data-kind="state-diff" data-title="同一文档在保存字段名与改成字段号后的字节数差异"></figure>

## 一次操作里数据怎么变

### 从 JSON 到 OBKV 行的六步

以文档 `{"id":"a","title":"无线耳机","price":299}` 为例，假设字段表已把 id→0、title→1、price→2。这条路径每一步只改一处状态：字段表的映射、值的字节缓冲、 grenad 中间文件、LMDB 映射库、位图，各自独立推进。

1. **归一化**：`object.keys()` 得到 `id/title/price`，`fields_index.insert` 返回字段号 `[0,1,2]`，`sort_unstable()` 后仍是有序的。
2. **编码值**：对字段 0，`value_buffer` 写入 `"a"` 的 JSON 字节（含引号）；对字段 1 写 `"无线耳机"`；对字段 2 写 `299`。每个字段值都单独 `serde_json::to_writer`。
3. **写 OBKV 行**：`KvWriter::insert(0, "\"a\"")`、`insert(1, "\"无线耳机\"")`、`insert(2, "299")` 按序写，`writer.into_inner()` 得到一整行紧凑字节——只有字段号与值，没有 "id"/"title"/"price" 字符串。
4. **落中间文件**：`internal_id = documents_count.to_be_bytes()`（批次内号，比如 0），grenad 写入 `(0, obkv_bytes)`，计数器加一。
5. **写正式索引**：`typed_chunk.rs` 用正式内部号（比如 3，来自 f02 的映射）为键，把这行 OBKV 写进 `index.documents`；同一事务里映射库加 `"a"→3`、位图加 3。
6. **查询回显**：搜索 "耳机" 命中内部号 3，`Index::document(rtxn, 3)` 从 LMDB 取出 OBKV 行，`obkv_to_object` 遍历：`(0,"\"a\"")` → "id":"a"，`(1,"\"无线耳机\"")` → "title":"无线耳机"，`(2,"299")` → "price":299，组装成原文档展示给用户。
7. **只要部分字段**：若请求只要 `title`，回读时遇到字段号 1 才反序列化，跳过 0 与 2——大字段多时省下可观的解析成本。

### 失败路径：字段号错配的两种后果

若字段表被错误地重建、字段号 1 不再存在，`obkv_to_object` 遍历到 `(1, ...)` 时 `index.name(1)` 返回 None，抛 `FieldIdMapMissingEntry`，整篇文档回显失败——这是响亮的失败。更隐蔽的是字段号 1 被重分配给别的字段：行字节没变，但 `index.name(1)` 给出了另一个字段名，文档静默显示错字段，没有任何错误日志。这解释了为什么字段号一旦分配就不能复用，也解释了 `ExternalDocumentsIds` 与 `DocumentsBatchIndex` 为什么必须一起进事务：行的号与表的号必须在同一提交点一致。

### 事务边界

第 5 步里「写 documents 行 + 写外部 ID 映射 + 置位图」属于同一 LMDB 写事务。任何一步失败整批回滚，不会出现「位图说某号存活、映射库查不到外部 ID」的半提交状态。grenad 中间文件则处于事务之外：它是批次内的临时产物，事务失败时直接丢弃整个文件，不污染正式索引。

## 关键取舍

**OBKV 行存 vs 直接存 JSON 原文。** OBKV 省掉重复字段名、支持按字段号部分回读，代价是回显必须查字段表翻译、字段号映射必须稳定。直接存 JSON 原文回显零翻译，但每行背着完整字段名、无法部分解析。搜索引擎选前者，因为「取回命中文档」是高频操作、字段名重复率极高。

**行式 vs 列式。** 行式让「按文档取所有字段」一次点查完成，适合展示 Top-K 结果；列式让「跨文档取同一字段」连续读取，适合排序聚合。milli 两者都有：OBKV 行存负责回显，fast field 列存负责排序/分面——同一份字段值写两遍，各服务一种访问模式。

**批次字段表 vs 索引字段表。** `DocumentsBatchIndex` 是批次内的临时映射， grenad 中间文件末尾存一份；正式索引用 `FieldsIdsMap`。两者都遵循「字段号稳定」原则，但生命周期不同——批次文件读完后字段表随 reader 释放，索引字段表持久化在 meta 里。

**零拷贝读取 vs 反序列化。** `KvReaderU16` 借用 LMDB 页面字节，取行不复制；`serde_json::from_slice` 才把值字节变成 JSON 对象。把「取行」与「解码」分开，让只回传部分字段成为可能，也让大字段可以延迟处理。

## 边界与常见误解

- **以为 OBKV 里存的是原始 JSON 字符串**：不是。字段名被换成 `u16` 字段号，值才是序列化的 JSON 字节；往返保证 JSON 语义等价，不保证字节一致。
- **以为文档号就是 grenad 里的临时号**：不是。批次文件里用 `documents_count` 当临时键，正式写进 `index.documents` 时换成 f02 分配的正式内部号。
- **以为回读会取回整行所有字段**：不必。`obkv.iter()` 可按字段号过滤，只反序列化需要的字段——这是「只回传部分字段」的实现基础。
- **以为字段号可以随便改**：不能。行里存的是号，改映射会让旧行读出错误字段（静默错位）或 `FieldIdMapMissingEntry`。
- **以为 OBKV 文件在 milli 仓内**：不在。`obkv` 是独立依赖 crate，仓里只有调用代码；不要臆测它的头部字节或 varint 编码。
- **以为字段表在文件开头**：在末尾。`DOCUMENTS_BATCH_INDEX_KEY = u64::MAX.to_be_bytes()` 保证它排在所有文档行之后，读端先取它。
- **以为行存也负责按值查找**：不负责。行存只能按内部 ID 点查；按值找文档是倒排与过滤索引的职责。
- **以为取行会复制整行字节**：不会。`KvReaderU16` 借 LMDB 页面的内存，零拷贝；复制发生在反序列化成 JSON 对象时。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/documents/builder.rs` | `DocumentsBatchBuilder` / `append_json_object` / `into_inner` | 字段名换号、值序列化、按号排序写 OBKV 行 |
| `crates/milli/src/documents/mod.rs` | `DocumentsBatchIndex` / `obkv_to_object` / `DOCUMENTS_BATCH_INDEX_KEY` | 双向字段表；行还原成 JSON；末尾字段表键 |
| `crates/milli/src/documents/reader.rs` | `DocumentsBatchReader` / `from_reader` | 先读末尾字段表，再流式读文档行 |
| `crates/milli/src/index.rs` | `Index` / `document` / `iter_documents` / `external_id_of` | 按内部号点查取行、批量取行、反查业务主键 |
| `crates/milli/src/external_documents_ids.rs` | `ExternalDocumentsIds` / `get` | 业务主键与内部号的正向翻译 |
| `crates/milli/src/update/index_documents/typed_chunk.rs` | `write_typed_chunk_into_index` / `KvWriter` | 把最终 OBKV 行以正式内部号为键写进 documents 库 |

## 参考

- [meilisearch 官方仓库](https://github.com/meilisearch/meilisearch)：milli 引擎源码，本页符号出处。
- [meilisearch 文档：文档与主键](https://www.meilisearch.com/docs/learn/core_concepts/documents)：用户视角的文档模型与主键语义。
- [serde_json 文档](https://docs.rs/serde_json/latest/serde_json/)：字段值的序列化与反序列化语义。
- [LMDB 与 heed 文档](https://docs.rs/heed/latest/heed/)：`documents` 库的点查与内存映射读取。

## 与主核 / AI 的关系

主核 `engine/db/` 的行存是堆页里的元组，字段按偏移定位、原地可更新，读取要经过 buffer pool 与 latch；milli 的 OBKV 行是不可变的紧凑字节，按内部号点查、零拷贝读取，更新靠「写新行覆盖旧键」。两者都把「定位」与「解码」分开，但一个为 OLTP 的原地更新优化，一个为搜索结果的批量回显优化。

对 agent 工程的启示有三条。其一，**回显路径要与检索路径分开设计**：倒排负责「找谁」，行存负责「显示什么」，用内部号连接——agent 设计搜索系统时别把原文塞进倒排。其二，**稳定 ID 是跨结构一致性的前提**：字段号与文档号一旦复用或改动，行存里的旧数据就会错位；把「不复用」做成分配器的不变量，比在读取时修补更可靠。其三，**零拷贝与延迟解码要显式分层**：先取紧凑字节、再按需解码需要的字段，让「只回传部分字段」成为自然能力，而不是事后优化。
