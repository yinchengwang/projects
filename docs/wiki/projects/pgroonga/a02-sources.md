---
project: pgroonga
feature: sources
title: 索引创建：sources 表与词典的装配
page_type: feature
schema_version: 2
refs:
  - path: src/pgroonga.c
    symbols: [PGrnCreate, PGrnSetSources, PGrnIsForFullTextSearchIndex, PGrnIsForRegexpSearchIndex, PGrnIsForPrefixSearchIndex, PGrnRemoveUnusedTable]
  - path: src/pgrn-create.c
    symbols: [PGrnCreateSourcesTable, PGrnCreateSourcesTableFinish, PGrnCreateLexicon, PGrnCreateDataColumn, PGrnCreateIndexColumn]
  - path: src/pgrn-create.h
    symbols: [PGrnCreateData]
  - path: src/pgrn-options.c
    symbols: [PGrnResolveOptionValues, PGrnResolveOptionValuesTokenizer]
  - path: src/pgrn-constant.h
    symbols: [PGrnBuildingSourcesTableNameFormat, PGrnSourcesTableNameFormat, PGrnLexiconNameFormat]
  - path: src/pgrn-alias.c
    symbols: [PGrnAliasAdd]
---

# 索引创建：sources 表与词典的装配

## 先讲个场景

上一页讲完 `pgroonga_handler`，你已经知道 `CREATE INDEX ... USING pgroonga (content)` 最终会落到 `ambuild`，也就是 `pgroonga_build`。这一页从 `pgroonga_build` 的第五行往下走。

现在想象你真的敲下这条语句，表里有三百万行日文与中文混排的正文。你会看到什么？从 PostgreSQL 的角度，它只是在建一个索引：分配一个 relfilenode、调一次 `ambuild`、把返回的 `IndexBuildResult` 记进 `pg_class`。但从 Groonga 的角度，这一条语句在几秒到几分钟里造出了一整套对象：一张叫 `BuildingSources16384` 的哈希表，最终改名成 `Sources16384`；一张叫 `Lexicon16384_0` 的词典；词典上一个叫 `index` 的索引列；sources 表上一个用 `@04e2d@06587` 这种编码命名的数据列；外加 `Aliases` 表里的一条别名记录。这些东西都不在 PostgreSQL 的目录里，你 `\d` 看不到它们，`pg_class` 里也没有它们——它们在 Groonga 自己的数据库文件里。

于是就冒出一串必须回答的问题。索引里的"一行"到底是什么？为什么它需要一张单独的"来源表"而不是直接往词典里塞？词典为什么要跟数据列分开建？为什么代码里写的是 `BuildingSources` 而你在别处看到的名字是 `Sources`？`WITH (tokenizer='TokenMecab')` 这个字符串是在哪一步变成 Groonga 词典的一个属性的？如果建到一半报错，那堆半成品对象谁来清？

这一页把这些问题的答案按**创建顺序**铺开。核心结论先给：pgroonga 的索引不是"一个索引结构"，而是**四层对象的一次装配**——sources 表（存原始行）、词典（存切出来的词）、索引列（把词映射到记录 ID）、packed ctid（把记录 ID 映射回 PG 的行）。装配顺序不是随意的：先建表、再逐列建词典和数据列、再灌数据、最后才把索引列挂到来源列上——**倒排索引是在"挂 source"那一步一次性建出来的，不是在逐行插入时维护的**。

## 一句话职责

`PGrnCreate`（在 `src/pgroonga.c`）是 `CREATE INDEX USING pgroonga` 在 Groonga 侧的全部装配动作：它先按索引的 relfilenode 号探测旧的 `Sources<relNumber>` 表并清理同名残留，再建一张以打包 ctid 为键的哈希表当来源表，然后逐列按 opclass 探测出的用途（全文 / 正则 / 前缀 / 语义 / 仅 INCLUDE）建词典与数据列、建挂在词典上的 `index` 列，最后由 `pgroonga_build` 灌完数据、`PGrnSetSources` 把 `index` 列的 source 指回数据列、`PGrnCreateSourcesTableFinish` 把临时名改成正式名并写 alias。

## 机制是什么

### 它解决什么

**第一，把"PG 的行"翻译成 Groonga 能检索的记录。** Groonga 不认识 heap tuple，也不认识 `Datum`。它只认识"表 + 记录 ID + 列"。所以要检索 PG 的表，必须先在 Groonga 里造一张**影子表**，把每一行的列值抄一份进去，让 Groonga 在这份副本上建倒排。这份影子表就是 sources 表，它的每一行对应 PG 堆表的一行，映射关系靠**打包后的 ctid**（块号左移 16 位、再按位或上行内偏移）当主键。检索命中之后，pgroonga 从记录里取出 packed ctid，解包成 `ItemPointerData` 去回表——本页最后一节会走一遍这条回程。

**第二，把"一种列用途"翻译成"一套 Groonga 对象组合"。** PostgreSQL 只告诉 AM 一件事：这一列的 opclass 是什么。pgroonga 用 `get_opfamily_member` 反查策略号来判断用途：这个 opfamily 里有没有 9 号（`@@`）或 28 号（`&@~`）或 15 号（`` &` ``）决定是不是全文检索用途，有没有 10 号（`@~`）或 22 号（`&~`）决定是不是正则用途，有没有 16 号（`&^`）或 20 号（`&^|`）决定是不是前缀用途，opfamily 名字是不是 `pgroonga_text_semantic_search_ops_v2` 决定是不是语义用途。而不同的用途需要**不同的对象组合**：全文检索需要一个带 `TokenBigram` 的词典加一个带 `WITH_POSITION` 的索引列；前缀检索需要数据列直接以词典为 range（键就是词典里的词条 ID）；纯比较用途（`int4`、`timestamp`）只需要一个 `PAT_KEY` 词典和一个不带位置的索引列。这套"用途 → 对象组合"的映射全在 `PGrnCreate` 的那个 `for` 循环里。

**第三，让"建索引"这件事对 Groonga 是批量的。** 如果每插一行就维护一次倒排，三百万行就是三百万次 B+ 树插入加三百万条 WAL。pgroonga 的做法是：先把 sources 表灌满（这一步只有数据列写入，没有倒排维护），灌完之后再 `grn_obj_set_info(indexColumn, GRN_INFO_SOURCE, source)`——Groonga 在这一刻看到"来源列里已经有这么多记录"，于是一次性把倒排建出来。`pgroonga_build` 里进度回调的挂载位置就是证据：`grn_ctx_set_progress_callback` 紧贴在 `PGrnSetSources` 前面，紧接着才 `grn_ctx_set_progress_callback(ctx, NULL, NULL)` 摘掉；而回调处理的正是 `GRN_PROGRESS_INDEX_*` 那一族阶段（import / index / load / commit）。**倒排构建的时间窗口就是 `PGrnSetSources` 这一行。**

### 它不解决什么

**不解决"索引里能不能查到已删除的行"。** sources 表里有多少记录，取决于复制那一刻堆表里有多少行；行被 `DELETE` 之后 Groonga 侧的那条记录还在，靠 `ambulkdelete`（`PGrnBulkDelete`）按 ctid 存活性判定去删。`PGrnCtidIsAlive` 走的是 `heap_hot_search_buffer`，也就是**用 PG 的快照判断这条 ctid 还活着没有**——Groonga 自己不知道 MVCC。

**不解决跨列的一致性。** 每一列各自建自己的词典与数据列，列与列之间没有外键、没有事务。一个 `Lexicon16384_0` 和 `Lexicon16384_1` 之间唯一的联系是它们共享同一张 sources 表，并且记录 ID 相同。

**不解决 DDL 期间的并发可见性。** 装配过程发生在 `pgroonga_build` 的 `PG_TRY()` 里，全程是一个 PG 事务；Groonga 侧的对象是**立即可见**的（没有 MVCC），所以代码用"临时名 + 最后改名"来兜住"半成品被别人看见"的问题，而不是靠事务回滚。

**不做 opclass 校验。** 上一页说过 `pgroonga_validate` 恒返回 `true`。所以这里 `get_opfamily_member` 探测出来的用途，是**盲目相信 opclass 定义正确**的前提下算出来的。一个自己写的、策略号填错的 opclass 会让这一列被判定成错误的用途，直到检索阶段才发现。

### 上下游是谁

- **上游**：`pgroonga_build`（`ambuild` 回调）准备好 `PGrnCreateData` 的骨架——`heap`、`index`、`indexInfo`、`desc`（索引的元组描述符，注意不是堆表的）、`relNumber`、以及两个 `GRN_PTR` 向量 `lexicons` 与 `supplementaryTables`（用来在失败时回收）。然后调 `PGrnCreate(&data)`。
- **下游**：`PGrnCreate` 里的每一次建对象都经 `PGrnCreateTable` / `PGrnCreateColumn`，这两个函数各自"做两件事"——真的建对象，以及写一条 WAL 记录（`PGrnWALCreateTable` / `PGrnWALCreateColumn`）。所以装配过程本身是可重放的。
- **邻居**：`pgrn-options.c` 的 `PGrnResolveOptionValues` 负责把 reloption 字符串解析成 `PGrnResolvedOptions`（tokenizer / normalizers / tokenFilters / plugins / lexiconType / lexiconFlags / indexFlags）；`pgrn-alias.c` 的 `PGrnAliasAdd` 负责在改名之后补一条旧名到新名的映射；`pgrn-jsonb.c` 的 `PGrnJSONBCreate` 是 JSONB 列的旁路装配。

<figure class="wiki-viz" data-viz="pgroonga-create-layers" data-kind="layer-graph" data-title="sources 表、词典、索引列与原始元组四层：记录 ID 与 packed ctid 是两条不同的回程路"></figure>

## 数据结构长什么样

### PGrnCreateData：一次创建的全部上下文

`src/pgrn-create.h` 里这个结构体只有二十来个字段，但它是理解装配顺序的钥匙：

```c
typedef struct PGrnCreateData
{
	Relation heap;
	Relation index;
	IndexInfo *indexInfo;
	grn_obj *sourcesTable;
	grn_obj *sourcesCtidColumn;
	grn_obj *supplementaryTables;
	grn_obj *lexicons;
	TupleDesc desc;
	PGrnRelFileNumber relNumber;
	int i;
	bool forFullTextSearch;
	bool forRegexpSearch;
	bool forPrefixSearch;
	bool forSemanticSearch;
	grn_id attributeTypeID;
	unsigned char attributeFlags;
} PGrnCreateData;
```

四段读法。

**第一段是"两个 Relation"**：`heap` 是堆表（`pgroonga_buildempty` 里传 `NULL`，因为 UNLOGGED 表的空索引没有堆表可扫），`index` 是索引关系。后面所有建对象调用都把 `index` 传进去，用途只有一个：**取出它所在的表空间**，让 Groonga 的对象文件落在同一个 tablespace 目录下。

**第二段是"两个回收清单"**：`lexicons` 和 `supplementaryTables` 是 `GRN_OBJ_VECTOR` 类型的指针向量。每建一张词典就往 `lexicons` 里 `GRN_PTR_PUT` 一次；JSONB 的 paths / types / values 三张表往 `supplementaryTables` 里推。失败时按这两个清单逐个 `grn_obj_remove`。**为什么要单独记账**：`PG_CATCH` 里拿不到"刚才建了哪些表"的其它线索——Groonga 没有"列出某次操作建的对象"这种接口，只能自己记。

**第三段是"每列的临时状态"**：`i`（当前列号）、`forFullTextSearch` / `forRegexpSearch` / `forPrefixSearch` / `forSemanticSearch`（四个用途位）、`attributeTypeID` 与 `attributeFlags`（这一列映射成的 Groonga 类型与向量位）。这些字段在 `for` 循环里**每轮被覆写**，是典型的"循环变量塞进上下文结构"的写法。要注意的是四个用途位是**独立的布尔量**而非枚举，消费它们的 `PGrnCreateLexicon` 用 `if / else if` 链取第一个为真的——**优先级写在书写顺序里**。

**第四段是两个命名相关的字段**：`desc` 是索引的元组描述符（`RelationGetDescr(index)`），`relNumber` 是 `PGRN_RELATION_GET_LOCATOR_NUMBER(index)` 取出的 relfilenode 号。**所有 Groonga 对象名里的那个数字都是 relNumber，不是 OID**。原因是 OID 会回卷复用，而 relfilenode 与物理文件一一对应；用 relNumber 命名，`DROP`/重建后的残留对象才不会撞到新索引头上。

### sources 表的键是打包后的 ctid

`sourcesTable` 是哈希表，`GRN_OBJ_TABLE_HASH_KEY`，键类型 `GRN_DB_UINT64`。这一点常被读错，因为结构体里还留着一个 `sourcesCtidColumn` 字段，看起来像是"无键表 + 一个 ctid 列"的老布局。实际代码里：

- `PGrnCreateSourcesTable` 建表之后立刻 `data->sourcesCtidColumn = NULL;`；
- `PGrnInsert` 里那句 `if (sourcesTable->header.type == GRN_TABLE_NO_KEY)` 分支才是"无键表 + 写 ctid 列"的老路，而新建的表是 `HASH_KEY`，永远走 `else` 分支——直接 `grn_table_add(ctx, sourcesTable, &packedCtid, sizeof(uint64_t), NULL)`，**把 packed ctid 当键**；
- 于是 `Sources16384._key` 就是 packed ctid，`Sources16384.ctid` 这个列名在新建的索引里根本不存在。

`PGrnCtidPack` 的两行代码说明了打包格式：`((uint64_t) blockNumber << 16) | offsetNumber`。块号是 `BlockNumber`（32 位），左移 16 位后落在 64 位的第 16–47 位；行内偏移 `OffsetNumber`（16 位）占低 16 位。解包是 `PGrnCtidUnpack`，反着算：`ItemPointerSet(&ctid, (packedCtid >> 16) & 0xFFFFFFFF, packedCtid & 0xFFFF)`。

打包带来的第一个好处是**类型对齐**：`GRN_DB_UINT64` 是 Groonga 的内建标量，比较、哈希、序列化都是现成的；而 `ItemPointerData` 是 6 字节结构体，Groonga 没有对应类型，硬塞只能当二进制 blob。第二个好处是**唯一性天然成立**：一个 ctid 在一张堆表里唯一，所以它可以直接当哈希键，不需要额外加一个自增 ID。第三个好处是**少一列**——老布局要单独建一个 `ctid` 列存这个值，新布局把它提升成 `_key`，省掉了一次列写入与一次列读取。

代价是**它把 6 字节的 ctid 塞进 8 字节，抬高了词典的键开销**：真正用到的只有低 48 位（块号 32 位 + 偏移 16 位），**高 16 位永远是 0**，那 2 个字节在每条记录上都白白占着。选 `UINT64` 而不是更窄的类型，是因为 Groonga 的内建整数类型只有 8/16/32/64 四档，而 ctid 的 48 位超出 32 位——这一档没有别的选择。

为什么键要打包而不是直接把 6 字节的 `ItemPointerData` 塞进去？因为 `GRN_DB_UINT64` 是 Groonga 的内建标量类型，比较、哈希、序列化都是现成的；而 `ItemPointerData` 是一个 6 字节的结构体，Groonga 没有对应的类型。

### 词典的三个描述符

词典（lexicon）是 Groonga 里的"词表"，它的行为由三个描述符决定，而 `PGrnCreateLexicon` 恰好把这三个都填了：

**表类型（`grn_table_flags`）**决定"词怎么存"。三个取值：

| 表类型 | Groonga 常量 | 能力 | pgroonga 什么时候选它 |
|---|---|---|---|
| 哈希表 | `GRN_OBJ_TABLE_HASH_KEY` | 只能等值查，O(1) | 语义检索的默认值；`lexicon_type='hash_table'` 显式指定 |
| 帕特里夏 trie | `GRN_OBJ_TABLE_PAT_KEY` | 支持前缀查、支持 `common_prefix_search` | **默认值**（`PGrnResolveOptionValues` 里 `else` 分支） |
| 双数组 trie | `GRN_OBJ_TABLE_DAT_KEY` | 支持前缀查，内存更省但构建慢 | `lexicon_type='double_array_trie'` |

默认给 `PAT_KEY` 是有理由的：前缀检索（`&^`）和 `prefix_rk_search` 都要求词典能按前缀遍历，哈希表做不到。反过来，语义检索的键是向量或它的哈希值，等值查就够，所以默认给 `HASH_KEY` 省内存。

**键类型（`grn_id typeID`）**决定"词长什么样"。这里有一处容易忽略的收窄：

```c
	switch (data->attributeTypeID)
	{
	case GRN_DB_TEXT:
	case GRN_DB_LONG_TEXT:
		typeID = GRN_DB_SHORT_TEXT;
		break;
	default:
		typeID = data->attributeTypeID;
		break;
	}
```

`TEXT` 与 `LONG_TEXT`（PG 的 `text` 与 `xml`）建词典时键类型统一降到 `SHORT_TEXT`，也就是 **4 KiB 上限**。也就是说一个词的键最长 4 KiB——这够所有自然语言的词，但意味着"整段当键"的用法（比如把一整篇文章当唯一词条）会撞上限。

**分词三元组**：`tokenizer`、`normalizers`、`tokenFilters`。三个都是 `grn_obj *`，`NULL` 表示"不设这个属性"。它们最终由 `PGrnCreateTableRawWithSize` 里的三句 `grn_obj_set_info` 写进词典：

```c
	if (PGrnTableModuleValueIsPresent(tokenizer))
		grn_obj_set_info(ctx, table, GRN_INFO_DEFAULT_TOKENIZER, tokenizer);
	...
	if (PGrnTableModuleValueIsPresent(normalizers))
		grn_obj_set_info(ctx, table, GRN_INFO_NORMALIZERS, normalizers);
	...
	if (PGrnTableModuleValueIsPresent(tokenFilters))
		grn_obj_set_info(ctx, table, GRN_INFO_TOKEN_FILTERS, tokenFilters);
```

`PGrnTableModuleValueIsPresent` 是个小守卫：它不是判 `NULL`，而是判"这个 `grn_obj` 的文本长度是不是零"。所以空串与 `NULL` 等价，两者都不设属性。

### 列名编码：为什么数据列叫 `@04e2d`

sources 表的列名不是 PG 的列名。`PGrnCreateDataColumn` 里：

```c
		PGrnColumnNameEncode(TupleDescAttr(data->desc, data->i)->attname.data,
							 columnName);
```

`PGrnColumnNameEncode` 的规则（`pgrn-column-name.h`）是逐字符走：ASCII 字母、数字、下划线原样保留；**其它一切字符**（包括中文、空格、`-`、以及首字符为 `_` 的情况）编码成 `@%05x` 形式的六字符组，其中 `%05x` 是该字符的 Unicode 码点。

于是列名 `内容` 会变成 `@05185@05bb9`。这条编码带来三个后果。

**一是可逆性放弃了一半**：`PGrnColumnNameDecode` 在整个文件里只有一句 `/* TODO */ return 0;`。也就是说编码是单向的，Groonga 里看到 `@05185...` 无法还原成 PG 的列名。这条信息只能从 PG 的元组描述符里重新算出来——`PGrnLookupColumn` 每次都重新编码一遍再查。

**二是长度会膨胀**：一个中文字从 3 字节 UTF-8 变成 6 字节 ASCII。列名上限是 `GRN_TABLE_MAX_KEY_SIZE`，`PGrnColumnNameCheckSize` 在每一步都检；超了就报 `too large encoded column name`。

**三是非 UTF-8 编码直接不支持**：`PGrnColumnNameEncodeWithSize` 里，如果 `GRN_CTX_GET_ENCODING(ctx)` 不是 UTF-8，那么多字节字符会被判成 `multibyte character isn't supported for column name except UTF-8 encoding`。所以 pgroonga 的数据库编码必须是 UTF-8 才能用非 ASCII 列名。

<figure class="wiki-viz" data-viz="pgroonga-create-roles" data-kind="graph-relate" data-title="四种用途判定各自换来什么对象：策略号、词典类型、数据列 range、索引列 flags 逐项对照"></figure>

## 怎么实现的

### 第一步：复用检测——先看看同名的 sources 表在不在

`PGrnCreate` 的第一段不是建对象，而是**清理**：

```c
	{
		char sourcesTableName[GRN_TABLE_MAX_KEY_SIZE];
		grn_obj *sourcesTable;

		snprintf(sourcesTableName,
				 sizeof(sourcesTableName),
				 PGrnSourcesTableNameFormat,
				 data->relNumber);
		sourcesTable = grn_ctx_get(ctx, sourcesTableName, -1);
		if (sourcesTable)
		{
			grn_obj_unlink(ctx, sourcesTable);
			PGrnRemoveUnusedTable(data->index, data->relNumber);
		}
	}
```

注释把动机写得很直白：**同一事务里 `CREATE TABLE` 之后紧接 `TRUNCATE TABLE`，PostgreSQL 会复用刚建的表而不是新建一张**，于是 relfilenode 不变，而旧的 Groonga 对象还在。如果不清，新索引会直接接在被 `TRUNCATE` 掉的旧数据上。

注意这里用的是**正式名** `Sources%u` 去探测，不是临时名 `BuildingSources%u`。原因是"上一次建到一半就崩了"留下的残留，正式名可能还不存在（改名没走到），但临时名一定在——而临时名的清理交给 `PGrnAutoClose`（`pgrn-auto-close.c` 的前缀表里同时列了 `BuildingSources%u` 与 `Sources%u`）以及下一次 `PGrnCreate` 里的 `PGrnRemoveUnusedTable`。

`PGrnRemoveUnusedTable` 的清理顺序值得单独看，因为它决定了**哪些东西会被当成"这个索引的"**：

1. 从 `Lexicon%u_0` 开始逐个 `grn_ctx_get`，命中就 `PGrnRemoveColumns`（把这个词典上的列全删掉），直到第一个查不到的名字为止——**所以列号必须连续**；
2. `PGrnRemoveObjectForce` 删 `Sources%u`；
3. `PGrnAliasDeleteRaw` 删 alias 记录；
4. `PGrnIndexStatusDeleteRaw` 删索引状态行（`max_record_size` 与 `wal_applied_position`）；
5. 再从头扫一遍 `Lexicon%u_%u`，这次连词典本身一起删；
6. `PGrnJSONBRemoveUnusedTables` 清 JSONB 三表。

"先删列再删表"和"先扫一遍再扫一遍"不是多余的：第一遍删列时词典还活着（删列要在词典上操作），第二遍才敢删词典本身。

### 第二步：把 sources 表建成哈希表

```c
	data->sourcesTable = PGrnCreateTable(data->index,
										 buildingSourcesTableName,
										 GRN_OBJ_TABLE_HASH_KEY,
										 grn_ctx_at(ctx, GRN_DB_UINT64),
										 NULL,
										 NULL,
										 NULL);
	data->sourcesCtidColumn = NULL;
```

四个参数位各自有含义：`data->index` 只用来取表空间；`buildingSourcesTableName` 是 `BuildingSources%u`（注意前缀是 `BuildingSources`，不是 `Sources`）；`GRN_OBJ_TABLE_HASH_KEY` 加 `GRN_DB_UINT64` 决定了键是 64 位整数；后三个 `NULL` 是 tokenizer / normalizers / tokenFilters——**sources 表是纯数据表，不分词**。

这里有个容易漏的细节：`PGrnCreateTable` 内部会 `if (name) flags |= GRN_OBJ_PERSISTENT;`。也就是说只要给了名字，表就是持久化的（落盘、进 `grn_ctx_db` 的对象表）；不给名字才是临时表。装配阶段给的都是名字，所以全部落盘。

再往下走一层是 `PGrnCreateTableRawWithSize`：它先根据表空间算出一个**文件路径**：

```c
			databasePath = GetDatabasePath(MyDatabaseId, tableSpaceID);
			snprintf(filePath, sizeof(filePath), "%s.%.*s",
					 PGrnDatabaseBasename, (int) nameSize, name);
			join_path_components(pathBuffer, databasePath, filePath);
```

`PGrnDatabaseBasename` 是 `"pgrn"`。所以一个放在自定义表空间里的索引，它的 Groonga 对象文件路径是 `<tablespace>/PG_<version>_<dboid>/pgrn.Sources16384`。**Groonga 的对象布局被 PG 的表空间语义接管了**，代价是 pgroonga 必须自己拼路径，好处是 `ALTER TABLE ... SET TABLESPACE` 与 `DROP TABLESPACE` 能正常作用于索引数据。

### 第三步：逐列判定用途

主循环长这样（省略 JSONB 分支）：

```c
	for (data->i = 0; data->i < data->desc->natts; data->i++)
	{
		bool forInclude = PGrnIsForInclude(data->index, data->i);
		...
		data->forFullTextSearch =
			PGrnIsForFullTextSearchIndex(data->index, data->i);
		data->forRegexpSearch =
			PGrnIsForRegexpSearchIndex(data->index, data->i);
		data->forPrefixSearch =
			PGrnIsForPrefixSearchIndex(data->index, data->i);
		data->forSemanticSearch =
			PGrnIsForSemanticSearchIndex(data->index, data->i);
		data->attributeTypeID =
			PGrnGetType(data->index, data->i, &(data->attributeFlags));
		PGrnCreateCheckType(data);
		if (!forInclude || data->forPrefixSearch)
			PGrnCreateLexicon(data);
		PGrnCreateDataColumn(data);
		if (forInclude)
			continue;
		PGrnCreateIndexColumn(data);
	}
```

四个判定函数做的事都一样：拿 `index->rd_opfamily[nthAttribute]`、左类型 `index->rd_opcintype[nthAttribute]`、右类型（多数情况等于左类型，数组类型会换成元素类型），去 `get_opfamily_member` 查某个策略号在不在。**在就是真，不在就是假。**

`PGrnIsForFullTextSearchIndex` 是三个子判定的或：`PGrnIsQueryStrategyIndex`（查 9 号 `@@`、28 号 `&@~`、13 号 `&?` 这个已废弃的号）、`PGrnIsQueryInStrategyIndex`（查 30 号 `&@~|`、19 号 `&?|`、27 号 `&?>|`）、`PGrnIsScriptStrategyIndex`（查 15 号 `` &` ``）。任意一个命中就返回真。

**这四个布尔位虽然独立，但在随附的 31 个 opclass 上不会同时为真。** 我把 `data/pgroonga.sql` 里全部 opclass 的策略号抽出来跑了一遍：`pgroonga_text_full_text_search_ops_v2` 登记了 6/7/8/9/12/13/14/15/18/19/26/27/28/29/30/31/32/33/34/42/43，命中全文（9/28/13/30/19/27/15），**但不含 16/20/44/37 里的任何一个，也不含 10/22**，所以前缀与正则两位是假；`pgroonga_text_term_search_ops_v2` 含 16/17/20/21/36/37/44，命中前缀，但不含全文与正则的号；`pgroonga_text_regexp_ops_v2` 含 10/22/35，只命中正则。**31 个 opclass 逐个跑，没有一个能同时点亮两位。** 所以真实语义是"一列一用途"，只是这个约束由 opclass 的写法保证，代码里没有任何断言。

`PGrnIsForPrefixSearchIndex` 查五个号：16（`&^`）、44（`&^` 的 condition 版）、37（`&^` 的 FTS condition 版）、24（`&^>`，已废弃）、20（`&^|` 多条件版）。**它不查 17 号**——`&^~`（prefix RK）走的是另一个判定路径，不在这个函数里。

`PGrnIsForRegexpSearchIndex` 只查两个号：10（`@~`，v1 老正则）与 22（`&~`，v2 正则）。**它不查 35 号**（`&~|` 多条件版），尽管 `pgroonga_text_regexp_ops_v2` 里登记了 35——所以一个只登记了 35 的 opclass 会被判成"非正则用途"，这一列不会被 `WITH_POSITION` 加冕。

`PGrnIsForSemanticSearchIndex` 走的是另一条路——不看策略号，看 **opfamily 的名字**：

```c
	name = pgrn_get_opfamily_name(opFamilyOID, false);
	forSemanticSearch =
		(strcmp(name, "pgroonga_text_semantic_search_ops_v2") == 0);
```

这是全页唯一一处用字符串比较判定用途的地方。原因大概是语义检索的算子号与全文检索重叠，光看策略号分不开。

`PGrnIsForInclude` 更简单：`nthAttribute >= IndexRelationGetNumberOfKeyAttributes(index)`。**INCLUDE 列就是"列号大于等于键列数"的那些列**。

### 第四步：词典在数据列之前建

顺序是 `PGrnCreateLexicon` → `PGrnCreateDataColumn` → `PGrnCreateIndexColumn`。不能换。

为什么词典必须先建？因为**前缀检索的数据列以词典为 range**。`PGrnCreateDataColumn` 开头：

```c
	if (data->forPrefixSearch)
	{
		snprintf(lexiconName, sizeof(lexiconName), PGrnLexiconNameFormat,
				 data->relNumber, data->i);
		range = PGrnLookup(lexiconName, ERROR);
		rangeID = grn_obj_id(ctx, range);
	}
	else
	{
		rangeID = data->attributeTypeID;
		range = grn_ctx_at(ctx, rangeID);
	}
```

前缀检索时数据列的 range 不是 PG 类型映射过来的 Groonga 类型，而是**这张词典本身**。于是数据列里存的是"词典条目 ID"而不是原文——前缀检索要的正是"这些记录的词条 ID 落在哪个前缀区间"，存 ID 才能走词典的前缀游标。

而 `PGrnCreateIndexColumn` 也要先 `PGrnLookup(lexiconName)` 拿到词典，因为它要**在词典上建列**：`PGrnCreateColumn(data->index, lexicon, PGrnIndexColumnName, flags, data->sourcesTable)`。索引列的宿主是词典，range 是 sources 表。这就是"四层"里那条最关键的边：**索引列把词典条目连接到 sources 表的记录 ID**。

`PGrnCreateIndexColumn` 的标志位组装是纯规则式的：

```c
	grn_column_flags flags = GRN_OBJ_COLUMN_INDEX;

	if (data->forFullTextSearch || data->forRegexpSearch)
	{
		flags |= GRN_OBJ_WITH_POSITION;
		if (data->attributeFlags & GRN_OBJ_VECTOR)
			flags |= GRN_OBJ_WITH_SECTION;
	}
	else
	{
		if (data->attributeFlags & GRN_OBJ_VECTOR)
			flags |= GRN_OBJ_WITH_POSITION;
	}
```

三种情况：全文与正则 → 要位置（`WITH_POSITION`，短语检索与高亮都依赖它），若来源是数组还要分段（`WITH_SECTION`，数组的每个元素算一段）；其它用途但是向量 → 也要位置；其它且标量 → 都不要，纯倒排。

最后还有一句 `flags |= resolvedOptions.indexFlags;`，这次 `PGrnResolveOptionValues` 传的 `useCase` 是 `PGRN_OPTION_USE_CASE_UNKNOWN`、默认名全是 `NULL`——意思是"只要 `index_flags_mapping` 这一项"，不要任何默认值。

### 第五步：数据列——PG 类型到 Groonga 类型的映射

`PGrnGetType` 只是一层包装，真正的映射在 `PGrnPGTypeToGrnType`：`bool` → `GRN_DB_BOOL`、`int2/int4/int8` → `INT16/INT32/INT64`、`float4/float8` → `FLOAT32/FLOAT`、`timestamp`/`timestamptz` → `GRN_DB_TIME`、`text`/`xml` → `LONG_TEXT`、`varchar` → `SHORT_TEXT`（注释直接标了 `4KB`）、`uuid` → `SHORT_TEXT`、三种数组类型 → 元素类型加 `GRN_OBJ_VECTOR` 位。不在表里的一律 `unsupported type`。

`text` 与 `varchar` 映射成不同宽度这件事值得记一笔：`text` 走 `LONG_TEXT`（无实际上限，Groonga 会溢出到单独的文件），`varchar` 走 `SHORT_TEXT`。而 `PGrnCreateCheckType` 在非全文、非正则用途下会拒绝"声明长度超过 4096 字节的 varchar"：

```c
	case VARCHAROID:
	case VARCHARARRAYOID:
		maxLength = type_maximum_size(VARCHAROID, attr->atttypmod);
		if (maxLength > 4096)
			PGrnCheckRC(GRN_FUNCTION_NOT_IMPLEMENTED,
						"%s 4097bytes over size varchar isn't supported: %d",
						tag, maxLength);
```

报错文案里的 `4097bytes` 是代码里写死的字符串常量，与 `> 4096` 这个判据对应。全文与正则用途在这句之前就 `return` 了，所以豁免。

数据列本身还要决定标量还是向量（看 `attributeFlags & GRN_OBJ_VECTOR`），以及对文本类型加压缩：

```c
	if (compressable &&
		(PGrnIsLZ4Available || PGrnIsZlibAvailable || PGrnIsZstdAvailable))
	{
		switch (rangeID)
		{
		case GRN_DB_SHORT_TEXT:
		case GRN_DB_TEXT:
		case GRN_DB_LONG_TEXT:
			flags = PGrnAddCompressionColumnFlag(flags);
```

`PGrnAddCompressionColumnFlag` 的优先级是 **zstd > lz4 > zlib**，按编译期是否可用逐级降。只有三种文本类型会被压缩——数字、时间、bool 压不了。

语义检索还有个附加动作：给数据列旁边多建一个 `<列名>_code` 列，类型 `GRN_DB_BINARY`，用来存语言模型需要的"代码"（`PGrnCodeColumnNameEncode` 只是在列名后追 `_code`）。这段被 `#if GRN_VERSION_OR_LATER(15, 1, 8)` 包着，低版本直接报 `Groonga 15.1.8 or later is required for semantic search`。

### 第六步：JSONB 列走另一套装配

主循环里有一句提前分叉：

```c
		if (PGrnAttributeIsJSONB(attribute->atttypid))
		{
			if (forInclude)
				continue;
			data->forFullTextSearch = false;
			...
			PGrnJSONBCreate(data);
		}
```

`jsonb` 列不看策略号判定用途，而是看另一件事：这个 opfamily 里有没有 script 策略号。有 → 走完整三表（paths / types / values）；没有 → 说明是"只做全文检索"的 opclass，退化成普通文本列的处理方式（`PGrnCreateLexicon` + `PGrnCreateDataColumn` + `PGrnCreateIndexColumn`，`attributeTypeID` 强制设成 `GRN_DB_TEXT`、`attributeFlags` 强制 `GRN_OBJ_VECTOR`）。

三表路径里，`PGrnJSONBCreateTables` 建三张表并全部推进 `supplementaryTables` 回收清单；`PGrnJSONBCreateDataColumns` 在 values 表上建 `path`（标量）与 `paths`（向量）两个指向 paths 表的列，还有一个压缩的文本列；`PGrnJSONBCreateIndexColumns` 建 values 表指向 sources 表的 `index` 列、paths 表指向 values 表的 `index` 列，以及四张按类型分开的词典：`String`（`PAT_KEY` + `SHORT_TEXT`）、`Number`（`PAT_KEY` + `FLOAT`）、`Boolean`（`HASH_KEY` + `BOOL`）、`Size`（`PAT_KEY` + `UINT32`），最后 `PGrnJSONBCreateFullTextSearchIndexColumn` 再补一张带 `TokenBigram` 的全文词典——**但前提是 `resolvedOptions.tokenizer` 非空**，`tokenizer='none'` 时这张词典根本不建。

三表路径走完之后，`data->attributeTypeID` 被设成 `grn_obj_id(ctx, jsonbData.valuesTable)`——也就是 sources 表上那个"jsonb 数据列"的 range 是 values 表。所以一条 jsonb 文档在 Groonga 里是"一条 sources 记录 + N 条 values 记录"。

### 第七步：批量复制原始行

装配完所有对象之后，`pgroonga_build` 开始灌数据：

```c
#ifdef PGRN_SUPPORT_PARALLEL_INDEX_BUILD
		if (indexInfo->ii_ParallelWorkers > 0 && PGrnEnableParallelBuildCopy)
			pgroonga_build_copy_source_parallel(&data, &bs);
		else
			pgroonga_build_copy_source_serial(&data, &bs);
#else
		pgroonga_build_copy_source_serial(&data, &bs);
#endif
```

`pgroonga_build_copy_source_serial` 就是 `pgroonga_build_copy_source_execute(data, bs, true, NULL)`。这个函数做四件事，顺序很讲究：

1. 如果 `bs->isBulkInsert`，开一条批量 WAL 记录（`PGrnWALStart` + `PGrnWALBulkInsertStart`）；
2. **把 WAL role 临时关掉**（`grn_ctx_set_wal_role(ctx, GRN_WAL_ROLE_NONE)`）。注释解释：构建期间不需要 Groonga 自己的 WAL，因为"如果构建崩了，这张 sources 表会在下一次 VACUUM 里被删掉"；
3. `table_index_build_scan(...)` 逐行回调 `PGrnBuildCallback`；
4. 把 WAL role 恢复、**`grn_obj_flush_recursive` 刷盘**（这样 sources 表不会因为崩溃而半坏），然后关掉批量 WAL 记录。

`PGrnBuildCallback` 每行的动作很轻：切到 `bs->memoryContext`、调 `PGrnInsert`、更新 `maxRecordSize`、`nIndexedTuples++`、切回来、`MemoryContextReset`。**每行都 Reset 一次**，所以构建期的内存占用不随表行数涨。

`PGrnInsert` 在哈希表分支只做一件事：`grn_table_add(ctx, sourcesTable, &packedCtid, sizeof(uint64_t), NULL)`，然后逐列 `PGrnInsertColumn` 写值。**注意这里只有数据列写入，没有任何倒排维护**——因为索引列的 source 还没挂上。

并行版本（`PGRN_SUPPORT_PARALLEL_INDEX_BUILD`）默认是关的，代码注释解释了原因："并行源复制不稳定，在某些测试里比串行还慢。瓶颈不是读 PG 数据或写 Groonga，而是把源数据 cast 成参考值——那一步要给 Groonga 表加记录，需要锁"。所以 `PGrnEnableParallelBuildCopy` 这个 GUC 默认 `false`，实际跑的还是串行。

### 第八步：挂 source——倒排就是在这时候建的

复制完成后回到 `pgroonga_build`：

```c
		grn_ctx_set_progress_callback(ctx, PGrnProgressCallback, &state);
		PGrnSetSources(index, bs.sourcesTable);
		grn_ctx_set_progress_callback(ctx, NULL, NULL);
```

`PGrnSetSources` 做的事对每一列都一样：

```c
		source = PGrnLookupColumn(sourcesTable, name->data, ERROR);
		PGrnIndexColumnSetSource(index, indexColumn, source);
```

`PGrnIndexColumnSetSource` 把 source 的 `grn_obj_id` 塞进 `buffers->sourceIDs` 这个 `UINT32` 向量（只有一个元素），再调 `PGrnIndexColumnSetSourceIDs` → `PGrnIndexColumnSetSourceIDsRaw`（`grn_obj_set_info(GRN_INFO_SOURCE)`）+ `PGrnWALSetSourceIDs`。

**这一句就是分水岭。** 在这之前，索引列是一个空的、没有来源的列；在这之后，Groonga 知道"这个索引列的数据来自 sources 表的某一列"，于是它会把来源列里已有的全部记录**一次性**建成倒排。`pgroonga_build` 把进度回调恰好套在这一步的外面，回调处理的阶段是 `GRN_PROGRESS_INDEX_IMPORT` / `INDEX` / `INDEX_LOAD` / `INDEX_COMMIT` / `INDEX_DONE`，`INDEX_COMMIT` 分支里报的进度单位是"terms"而不是"records"——因为这时候处理的对象已经从"行"变成了"词"。

这就解释了为什么 `pgroonga_build` 的性能特征是"前半段快、后半段慢"：复制阶段每行只写几个列值，挂 source 阶段要建整棵倒排树。

### 第九步：改名与 alias

最后一步 `PGrnCreateSourcesTableFinish`：

```c
	snprintf(sourcesTableName, sizeof(sourcesTableName),
			 PGrnSourcesTableNameFormat, data->relNumber);
	PGrnRenameTable(data->index, data->sourcesTable, sourcesTableName);
	if (!data->sourcesCtidColumn)
		PGrnAliasAdd(data->index);
```

两件事。**改名**：`BuildingSources16384` → `Sources16384`，走 `grn_table_rename` + `PGrnWALRenameTable`。**加 alias**：`PGrnAliasAdd` 往 `Aliases` 表里插一条，键是 `Sources16384.ctid`，值（`Aliases.real_name` 列）是 `Sources16384._key`。

这条 alias 是为**Groonga 侧的旧名字**准备的兼容垫片。老版本的 sources 表是**无键表 + 一个 `ctid` 列**，新版本改成**哈希表 + 键就是 ctid**，于是 `Sources16384.ctid` 这个名字在新布局里不存在了——但外部还可能有东西按旧名找它。仓库里那次改动（"Use _key for ctid instead of column"）的说明写得很直白：加别名是为了保持 `pgroonga_tuple_is_alive(ctid)` 的向后兼容。

别名解析本身要靠 Groonga 的一个 config 项启用：`PGrnInitializeAliasUpdateConfig` 把 `alias.column` 设成 `Aliases.real_name`，也就是告诉 Groonga「要解析别名时，去这张表的这一列查真实名字」。设之前先比一次现值（`PGrnInitializeAliasUpdateConfigNeeded`），不一致才写——所以这个 config 项是幂等的、每个库里只写一次。

`if (!data->sourcesCtidColumn)` 这个条件是恒真的（第二步已经把它设成 `NULL`），所以**每个新建索引都会写一条 alias**。

顺带一个对照组：读取路径其实并不依赖 alias。`pgrn-groonga-tuple-is-alive.c` 里自己判了一次表类型——`if (table->header.type == GRN_TABLE_NO_KEY) ctid_column_name = PGrnSourcesCtidColumnName; else ctid_column_name = GRN_COLUMN_NAME_KEY;`——新布局走 `_key`，根本不查 `ctid` 这个名字。**所以 alias 是给"我们控制不到的访问者"留的，不是给 pgroonga 自己用的。**

### 第十步：失败回滚与"下一次创建来收拾"

`pgroonga_build` 的 `PG_CATCH` 里有五组清理，顺序是：

1. 恢复并行 worker 数（如果开过）；
2. 恢复 WAL role（如果改过）；
3. `PGrnWALAbort(bs.bulkInsertWALData)`（如果开着批量记录）；
4. 遍历 `lexicons` 逐个 `grn_obj_remove`；
5. 遍历 `supplementaryTables` 逐个 `grn_obj_remove`；
6. `if (data.sourcesTable) grn_obj_remove(ctx, data.sourcesTable)`；
7. 摘掉进度回调；
8. `PG_RE_THROW()`。

**先删词典再删 sources 表**，因为索引列长在词典上、range 指向 sources 表，反过来删会留下悬空引用。`grn_obj_remove` 本身会处理依赖，但顺序对能少走一些 `REMOVE_DEPENDENT` 的路径。

注意清理清单里**没有** `Aliases` 的那条记录——因为失败时改名还没走到，alias 也还没写。但反过来说，如果失败发生在 `PGrnCreateSourcesTableFinish` 之后（比如 `PGrnUpdateMaxRecordSize` 报错），alias 与正式名都会留下，这时候靠的是**下一次** `PGrnCreate` 的复用检测：它用正式名 `Sources%u` 探测，命中就调 `PGrnRemoveUnusedTable` 把词典、sources 表、alias、index status 全部清掉。**所以"回滚"是两段式的：本次的 `PG_CATCH` 清当场对象，下一次创建的复用检测清跨事务残留。**

### 第十一步：选项怎么进到词典里

`WITH (tokenizer='TokenMecab,TokenBigram')` 这种字符串要走三段才能变成词典属性。

**第一段在 reloption 注册期**（`_PG_init` 里的 `PGrnInitializeOptions`）：每个选项名通过 `add_string_reloption` 登记，同时绑定一个校验函数。`PGrnOptionValidateTokenizer` 的做法是建一张临时词典（`PGrnOptionEnsureLexicon`），把用户写的名字设进它的 `GRN_INFO_DEFAULT_TOKENIZER`——Groonga 找不到这个模块就会返回失败，`PGrnCheck` 随即抛出 `invalid tokenizer: <...>`。**所以写错 tokenizer 名字在建索引之前就会报错，而不是等到装配。** 顺带一个短路：如果名字恰好等于 `PGRN_DEFAULT_TOKENIZER`，校验函数直接 `return`，连临时词典都不建。

**第二段在 reloption 解析期**（`pgroonga_options` → `build_reloptions`）：字符串被塞进 `PGrnOptions` 的尾部数据区，`tokenizerOffset` 记住偏移。这一步只做搬运，不解释语义。

**第三段才在装配期**（`PGrnCreateLexicon` → `PGrnResolveOptionValues`）。这里的逻辑按优先级叠了四层：

```c
	if (options->tokenizerMappingOffset != 0 && i >= 0)
	{
		/* 逐列覆盖：tokenizer_mapping 是个 JSONB，键是列名 */
		...
		isTarget = (value.val.string.len == strlen(name->data) &&
					memcmp(value.val.string.val, name->data,
						   value.val.string.len) == 0);
```

第一层是 `tokenizer_mapping` / `normalizers_mapping` 这种**按列名覆盖**的 JSONB；命中就 `PGrnStringSubstituteVariables` 做变量替换并直接返回，不再看别的。变量语法只有 `${table:<索引名>}` 这一种（`pgrn-string.c` 里 `VARIABLE_TYPE_TABLE` 唯一实现，`${index_column:...}` 只留了注释掉的 TODO），作用是把索引名换成它的 sources 表名——这是给"同一个 tokenizer 参数要引用自己那张 sources 表"的场景准备的。第二层是**用途决定默认值**，这一层**完全忽略用户写的 `tokenizer=`**：正则检索直接 `PGrnLookup(defaultTokenizer)`（即硬编码的 `TokenRegexp`）、前缀检索直接 `NULL`、语义检索直接拼 `TokenLanguageModelKNN("model", ..., "code_column", ...)`。第三层才是**用户显式写的值**，但它只在前两种用途都没命中时才被读到——也就是只有 `useCase == PGRN_OPTION_USE_CASE_FULL_TEXT_SEARCH` 或 `UNKNOWN` 时 `rawTokenizer` 才参与，其中 `'none'` 有两档语义：`PGrnIsExplicitNoneValue` 认空串与 `none` → 彻底不设（词典不带 tokenizer，等价于整串当键）；`PGrnIsNoneValue` 认 `NULL`、空串、`none` → 用默认值。第四层是**兜底默认**：`PGRN_DEFAULT_TOKENIZER`（`TokenBigram`）与 `PGRN_DEFAULT_NORMALIZERS`（`NormalizerAuto`）。

如果整个索引**没有任何 reloption**（`index->rd_options` 为空），`PGrnResolveOptionValues` 走一条极短的快路：tokenizer 直接 lookup 默认名、normalizers 直接设默认名、`lexiconType |= GRN_OBJ_TABLE_PAT_KEY`，然后 `return`。**这条快路是整个函数里唯一不读 `PGrnOptions` 的分支**，也是绝大多数索引走的路。

### 第十二步：`lexicon_type` 与索引列的 flags 不是一回事

两个 reloption 名字很像，作用层完全不同：

- `lexicon_type` 影响**词典的表类型**（`PGrnResolveOptionValues` 里那三个 `strcmp` → `HASH_KEY` / `PAT_KEY` / `DAT_KEY`），交给 `PGrnCreateLexicon` 的 `flags` 参数；
- `index_flags_mapping` 影响**索引列的标志位**（`PGrnResolveOptionValuesIndexFlags`），交给 `PGrnCreateIndexColumn` 里那句 `flags |= resolvedOptions.indexFlags`；`lexicon_flags_mapping` 同理，落到词典的 `lexiconFlags`。

这两个 mapping 都是 JSONB，键是列名。区别是 `index_flags_mapping` 的解析在 `PGrnCreateIndexColumn` 里用 `USE_CASE_UNKNOWN` 单独跑了一次——因为 `PGrnCreateLexicon` 那次调用时还不知道索引列要什么 flag。

## 一次操作里数据怎么变
一个空库，`CREATE INDEX pgroonga_content_index ON articles USING pgroonga (content)`。表里有三行，`content` 分别是 `"東京"`、`"京都"`、`"東京都"`。

| 步 | 谁在动 | Groonga 侧对象变化 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 无 | `Sources16384` 不存在，复用检测跳过 |
| 1 | `PGrnCreateSourcesTable` | 新建 `BuildingSources16384`（HASH_KEY + UINT64） | 空表，无列 |
| 2 | `PGrnCreateLexicon` | 新建 `Lexicon16384_0`（PAT_KEY + SHORT_TEXT + TokenBigram + NormalizerAuto） | 空词典 |
| 3 | `PGrnCreateDataColumn` | 在 `BuildingSources16384` 上建列 `content`（LONG_TEXT + 压缩） | 列存在，无数据 |
| 4 | `PGrnCreateIndexColumn` | 在 `Lexicon16384_0` 上建列 `index`（INDEX + WITH_POSITION，range=BuildingSources16384） | **空索引列，未挂 source** |
| 5 | `PGrnProgressCallback` | 无 | 子阶段 `import` |
| 6 | `PGrnBuildCallback` ×3 | `BuildingSources16384` 多三条记录，键是三个 packed ctid | 记录 ID 1/2/3，数据列有值 |
| 7 | `PGrnSetSources` | `index` 列的 `GRN_INFO_SOURCE` 被设成 `content` 列 ID | **倒排在这一步建出来**：`TokenBigram` 把三条文本切成二元组入词典 |
| 8 | `PGrnCreateSourcesTableFinish` | `BuildingSources16384` 改名成 `Sources16384` | WAL 里多一条 rename |
| 9 | `PGrnAliasAdd` | `Aliases` 表多一条 `Sources16384.ctid` → `Sources16384._key` | 老代码可继续按 `ctid` 列名访问 |
| 10 | `pgroonga_build` 收尾 | 无 | `IndexBuildResult` 里 `heap_tuples=3`、`index_tuples=3` |

四个值得停一下的点。

**第一，第 4 步和第 7 步之间是"索引不可用"的窗口。** 索引列存在但没有 source，此时任何检索都会拿到空结果。这个窗口在整个 `PG_TRY` 里，外面看不见——因为 `CREATE INDEX` 还没提交，PG 侧也还没有这个索引。但如果有人在中间崩溃，留下的就是一个垃圾索引列，靠下一次复用检测清。

**第二，第 6 步写的记录数和第 10 步报的 `index_tuples` 是同一个数**，但两者的语义不同：前者是"Groonga 表里加了几条记录"，后者是"PG 认为索引里有几条"。`bs.nIndexedTuples++` 只在 `PGrnBuildCallback` 里加，而回调对 `!tupleIsAlive` 的行直接 `return`——所以 `index_tuples` 只数活行。

**第三，第 7 步的 `index` 列上会多出"词条"这一层。** 三个文档切出来的词条去重之后进词典，倒排里记的是"词条 ID → 记录 ID 列表"。所以词典大小与文档数无关，只与词汇量有关——这是全文索引与 B 树索引最本质的差别。

**第四，`max_record_size` 不在这条链上。** 它在 `bs.maxRecordSize` 里逐行累加最大值，但要到 `PGrnUpdateMaxRecordSize` 才写进 `IndexStatuses` 表，而且只有当最大值超过 `INDEX_SIZE_MASK * 0.9` 才真的写。三行小文本永远触发不了。

**第五，`heap_tuples` 与 `index_tuples` 是两个不同的计数器。** 前者是 `table_index_build_scan` 的返回值，即扫过的堆行总数；后者是 `bs.nIndexedTuples`，只在 `PGrnBuildCallback` 里 `++`，而回调对 `if (!tupleIsAlive) return;` 的行直接跳过。所以**只要表里存在不可见行（已删除、未 VACUUM），`index_tuples` 就会小于 `heap_tuples`**。这不是 bug，是定义差异：PG 内核自己的 `index_build` 也这么算，两者最终都写进 `pg_class.reltuples` 与 `relpages` 的估算里。`pgroonga_build` 结尾把这两个值原样塞进 `IndexBuildResult`，之后的统计与 `EXPLAIN` 都由内核消费——**它们不参与任何正确性判断**，所以排查"索引里行数比表少"时先看 VACUUM，而不是先怀疑漏建。

**第六，失败点不同，清理覆盖面也不同。** `PG_TRY()` 的范围是 `PGrnCreate` 到 `PGrnCreateSourcesTableFinish` 这一整段，所以第 1–9 步里任何一步失败都走同一个 `PG_CATCH`：先恢复 worker 数与 WAL role、`PGrnWALAbort`（若开着批量记录）、遍历 `lexicons` 删词典、遍历 `supplementaryTables` 删 JSONB 三表、最后 `grn_obj_remove(data.sourcesTable)`。**顺序是先词典后 sources 表**，因为 `index` 列长在词典上、range 指向 sources 表；反过来删会先留下悬空引用再靠 `GRN_OBJ_REMOVE_DEPENDENT` 兜。所以第 7 步（建倒排）失败时清理其实是最完整的——删词典就把它上面的半成品倒排一起删了。

**真正落在 `PG_TRY()` 之外的只有一步**：`PGrnUpdateMaxRecordSize` 在 `PG_END_TRY()` 之后才调。这一步只是在 `IndexStatuses` 表里写一行 `max_record_size`，出错不会留下 Groonga 表，只会让这次 `CREATE INDEX` 失败而 alias 已经写好——下一次 `PGrnCreate` 用正式名 `Sources16384` 探测时会命中残留的 sources 表，进而 `PGrnRemoveUnusedTable` 把词典、sources 表、alias、index status 一并清掉。**这就是"两段式回滚"的第二段：本事务的 `PG_CATCH` 清当场对象，下一次创建的复用检测清跨事务残留。**

<figure class="wiki-viz" data-viz="pgroonga-create-steps" data-kind="step-machine" data-title="PGrnCreate 的九步推进：临时名建表、先建词典、空索引列、灌数据、挂 source、改名、写 alias"></figure>

## 关键取舍

### 取舍一：先用 `BuildingSources` 临时名，最后再改名

代价是**两次元数据操作加一条 WAL rename 记录**，而且中途崩了会留下一个叫 `BuildingSources16384` 的孤儿表——它不在任何地方的正式命名空间里，只能靠 `PGrnAutoClose` 的前缀表或下一次 `PGrnCreate` 顺手清掉。

为什么要这么绕：Groonga 的对象是**立即全局可见**的，没有 MVCC、没有"未提交"状态。如果直接用正式名 `Sources16384` 建表，那么在灌数据的那几分钟里，任何别的连接看到这个名字都会以为"这个索引已经建好了"，然后拿到一张只填了一半的表去检索——结果是静默漏行，比报错难查得多。**用一个没人会去查的临时名，等于给"半成品"上了一把锁。** 而 `Sources%u` 这个正式名字只在最后一步出现，出现的时候数据已经全了、倒排已经建好了。

### 取舍二：装配与灌数据分成两段，靠"挂 source"触发建索引

代价是**建索引全程是一个大事务、大 `PG_TRY`**，中间任何一步失败都得回滚一堆 Groonga 对象；而且索引在 `PGrnSetSources` 之前完全不可用，无法"边建边查"。同时它把性能曲线拉成了两段：前半段（复制）是顺序写，后半段（建倒排）是随机写加排序，两段的 IO 特征完全不同，`max_parallel_workers` 这类调优参数对后半段基本无效。

为什么不用"逐行插入 + 逐行维护倒排"：三百万行就是三百万次倒排插入，每次都要走一遍词典查找加一次 B+ 树写，还各带一条 WAL。批量建倒排可以先把所有 (词, 记录ID) 对攒起来排序，再顺序写——这是全文检索引擎的通用做法，Lucene 的 segment、Groonga 的 `INDEX_LOAD` 阶段都是这个思路。`pgroonga_build` 的进度回调把 `INDEX_LOAD` 单列成一个阶段，说明这一步在 Groonga 内部确实是独立的、可观测的一段时间。

### 取舍三：Groonga 对象文件跟着 PG 的表空间走

代价是 pgroonga 必须自己拼路径（`GetDatabasePath` + `"pgrn." + 名字`），而且这个路径在**建对象时**就要定死。如果之后表空间被改名或移动，pgroonga 并不知道，只能靠 Groonga 自己按名字找。另外并行构建时 worker 进程要重新拼一遍同样的路径，两边算错一个字符就会建出两张同名不同路径的表。

为什么还是要跟着走：索引数据占了磁盘的绝大部分，如果不跟表空间走，`ALTER INDEX ... SET TABLESPACE` 就只搬了一个空的 relfilenode 而把真正的数据留在原地，`DROP TABLESPACE` 也会因为"还有文件在用"而失败。**把 Groonga 的文件布局硬绑到 PG 的表空间语义上，换来的是 DBA 的运维直觉不被打断**——他看到的是"这个索引在这个表空间里"，而不是"PG 里在这里、Groonga 里在别处"。

## 边界与常见误解

**误解一：以为 sources 表是"无键表 + 一个 ctid 列"。** 那是老版本的布局，代码里还留着兼容分支（`PGrnInsert` 里 `if (sourcesTable->header.type == GRN_TABLE_NO_KEY)` 那一支，以及 `PGrnLookupSourcesCtidColumn`），但新建的索引一律是 `GRN_OBJ_TABLE_HASH_KEY` + `GRN_DB_UINT64` 键，**packed ctid 就是键**，`Sources%u.ctid` 这个列根本不存在。你如果在 `pgroonga_index_column_name` 之外的地方看到 `Sources16384.ctid` 这个名字，那是 alias 造出来的假象——`Aliases` 表把它映射到 `_key` 上。判据在运行期也有：`if (sourcesTable->header.type == GRN_TABLE_NO_KEY)` 这一句在扫描、插入、vacuum 三条路径上都出现，说明两条布局真的要并存。

**误解二：以为 `WITH (tokenizer=...)` 是在建索引那一刻才校验的。** 不是，`PGrnOptionValidateTokenizer` 在 reloption 注册时就绑上了，任何一次带这个选项的 `CREATE INDEX` / `ALTER INDEX SET` 都会先跑校验函数：建一张临时词典，把名字设进它的 `GRN_INFO_DEFAULT_TOKENIZER`，Groonga 认不出模块就 `PGrnCheck` 抛 `invalid tokenizer: <...>`。所以你写错 tokenizer 名字，报错发生在解析 reloption 的时候，装配阶段根本还没开始。同理 `lexicon_type` 只接受三个字符串：`hash_table`、`patricia_trie`、`double_array_trie`，写别的由 `PGrnOptionValidateLexiconType` 直接报错。

但**校验通过不等于真的用了**。这是本页最容易被忽略的一处：正则用途与语义用途的 tokenizer 由 `PGrnResolveOptionValuesTokenizer` 里的 `useCase` 分支**强行指定**，那两条分支不读 `options->tokenizerOffset`。所以 `WITH (tokenizer='TokenMecab')` 在一个正则用途的索引上会通过校验、然后被静默丢掉。

**误解三：以为四个用途位是互斥的枚举。** 它们在代码里是四个独立布尔量，`PGrnCreateLexicon` 里用的是 `if / else if` 链：`forFullTextSearch` 优先，其次 `forRegexpSearch`，其次 `forPrefixSearch`，最后 `forSemanticSearch`。但**在随附的 31 个 opclass 上，一个列不会同时点亮两位**——我逐个抽策略号验过，全文 opclass 只有 9/28/13/15 那组，term_search 只有 16/17/20/21/36/37/44 那组，regexp 只有 10/22/35，互不交叉。所以"一列一用途"这条性质是**由 opclass 的写法保证的，不是由代码强制的**：自己写一个同时登记 28 与 16 的 opclass，这一列会走全文分支拿到 `WITH_POSITION`，前缀检索看上去也能用，但它拿到的词典是 `TokenBigram` 分过词的——前缀匹配会以"词"为单位而不是以"字符前缀"为单位，结果静默偏移。

**误解四：以为 INCLUDE 列也会建索引列。** 不会。主循环里 `if (forInclude) continue;` 跳过了 `PGrnCreateIndexColumn`，所以 INCLUDE 列只有数据列、没有倒排。唯一的例外是 `if (!forInclude || data->forPrefixSearch) PGrnCreateLexicon(data);`——**前缀检索的 INCLUDE 列会建词典**，因为它需要一份词表来做前缀匹配，但依然不建索引列。这也解释了为什么 `amcaninclude = true` 的 pgroonga 索引，INCLUDE 列只能被读、不能被检索。

**误解五：以为 `GRN_OBJ_PERSISTENT` 是显式设的。** 不是。`PGrnCreateTableWithSize` 和 `PGrnCreateColumnWithSize` 里都是 `if (name) flags |= GRN_OBJ_PERSISTENT;`——**只要给了名字就持久化**。所以"临时对象"与"持久对象"的区别不在于谁设了个标志，而在于调用时传不传名字。`PGrnInitializeAlias` 里建 `Aliases` 表时传了名字，所以它持久化；但那里传的 `index` 参数是 `NULL`，所以 `PGrnWALCreateTable` 的第一句 `if (!RelationIsValid(index)) return;` 直接返回，**这条建表不写 WAL**。跨库共享的元数据表与按索引命名的数据表，在 WAL 上的待遇是不一样的。

**误解六：以为建索引失败的清理全靠 `PG_CATCH`。** 不全靠。`PG_CATCH` 只清"这一次创建、而且已经登记在 `lexicons` / `supplementaryTables` 两个向量里"的对象，加上 `data.sourcesTable`。它**不清** `Aliases` 记录、不清 `IndexStatuses` 行、不清那些名字已被 Groonga 记住但向量里没登记的对象。这些残留要靠下一次 `PGrnCreate` 的复用检测（用正式名 `Sources%u` 探测 → `PGrnRemoveUnusedTable` 全清）或 `VACUUM` 里的 `PGrnRemoveUnusedTables`（按 `Sources` 前缀扫全库，找 relfilenode 已经不存在的）来收。

**误解七：以为 `lexicon_type='hash_table'` 只是省内存。** 它还会**关掉前缀检索能力**。前缀检索的 `PGrnCreateDataColumn` 分支要求能从词典按前缀遍历，而哈希表做不到——`grn_table_cursor_open` 带 `GRN_CURSOR_PREFIX` 在 `HASH_KEY` 表上不会按你要的语义工作。所以在一个要支持 `&^` 的列上设 `lexicon_type='hash_table'`，建索引不会报错，检索会给出错的结果。这是本页最危险的一处静默失败：**装配阶段没有任何检查拦它**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgroonga.c` | `PGrnCreate` | 全页主角：复用检测 → sources 表 → 逐列词典/数据列/索引列 |
| `src/pgroonga.c` | `PGrnSetSources` | 复制完成后把索引列的 source 指回数据列，触发倒排构建 |
| `src/pgroonga.c` | `PGrnIsForFullTextSearchIndex` | 查 28 号与 in/script 变体判定全文用途 |
| `src/pgroonga.c` | `PGrnIsForPrefixSearchIndex` | 查 15/17 号及 condition 变体判定前缀用途 |
| `src/pgroonga.c` | `PGrnNeedMaxRecordSizeUpdate` | 决定要不要逐行统计记录大小（text/数组/两列以上 varchar） |
| `src/pgrn-create.c` | `PGrnCreateSourcesTable` | 建 `BuildingSources%u` 哈希表，键 `GRN_DB_UINT64` |
| `src/pgrn-create.c` | `PGrnCreateSourcesTableFinish` | 改名成 `Sources%u`，并写 alias |
| `src/pgrn-create.c` | `PGrnCreateLexicon` | 用途 → useCase → `PGrnResolveOptionValues` → 建词典 |
| `src/pgrn-create.c` | `PGrnCreateDataColumn` | type/flags 决定标量或向量，文本加压缩，前缀以词典为 range |
| `src/pgrn-create.c` | `PGrnCreateIndexColumn` | 在词典上建 `index` 列，`WITH_POSITION` / `WITH_SECTION` 按用途 |
| `src/pgrn-create.h` | `PGrnCreateData` | 一次创建的全部上下文：两个 Relation、两个回收清单、四个用途位 |
| `src/pgrn-options.c` | `PGrnResolveOptionValues` | 无 reloption 快路、逐列 mapping、用途默认值、`lexicon_type` 三分支 |
| `src/pgrn-options.c` | `PGrnResolveOptionValuesTokenizer` | tokenizer 的四层优先级与语义检索的参数串拼接 |
| `src/pgrn-constant.h` | `PGrnSourcesTableNameFormat` | `Sources%u`，`%u` 是 relfilenode 号不是 OID |
| `src/pgrn-constant.h` | `PGrnBuildingSourcesTableNameFormat` | `BuildingSources%u`，装配期的临时名 |
| `src/pgrn-constant.h` | `PGrnLexiconNameFormat` | `Lexicon%u_%u`，第二个 `%u` 是列号 |
| `src/pgrn-alias.c` | `PGrnAliasAdd` | 写 `Sources%u.ctid` → `Sources%u._key` 的老名映射 |

## 参考

- [pgroonga 官方仓库](https://github.com/pgroonga/pgroonga)：本页所有符号的出处，`src/pgrn-create.c`（283 行）与 `src/pgroonga.c` 里的 `PGrnCreate` / `PGrnSetSources` 覆盖整条装配链。
- [pgroonga 文档：CREATE INDEX 的参数](https://pgroonga.github.io/reference/create-index-parameters.html)：`tokenizer`、`normalizers`、`token_filters`、`lexicon_type`、`plugins` 的官方语义，与本文第十一节的四层优先级对应。
- [Groonga 文档：テーブル（表）](https://groonga.org/docs/reference/commands/table_create.html)：`TABLE_HASH_KEY` / `TABLE_PAT_KEY` / `TABLE_DAT_KEY` 三种表类型的能力差异，是第二节那张表的权威来源。
- [Groonga 文档：インデックスカラム（索引列）](https://groonga.org/docs/reference/commands/column_create.html)：`WITH_POSITION` / `WITH_SECTION` / `GRN_INFO_SOURCE` 的含义，以及"设置 source 时对已有记录建索引"的行为。
- [PostgreSQL 文档：Index Access Method 的 ambuild](https://www.postgresql.org/docs/current/index-functions.html)：`ambuild` 的调用约定与 `IndexBuildResult` 的两个计数字段。

## 与主核 / AI 的关系

主核的索引创建是"一种索引一套 `switch`"，没有"先建影子表、再挂 source 批量建倒排"这个两段式。对照这一页，六条工程启示：

1. **"影子数据表 + 元数据词典"是外挂检索的标准形状。** 任何想在不改内核的前提下接第三方检索库的实现，都要先在对方的存储模型里造一份可写入的副本，再用一个稳定的物理标识（这里是 packed ctid）把两边对齐。这个形状换到别的引擎上照样成立——换 Groonga 成 Elasticsearch，sources 表就变成 ES 的 source field，词典变成 inverted index，逻辑一模一样。
2. **临时名 + 最后改名，是替代"未提交可见性"的唯一手段。** Groonga 没有 MVCC，对象一建就全局可见。"半成品不能被查到"这条要求只能靠命名空间隔离来满足，而不是靠事务隔离。任何跨存储引擎的组合系统都会撞上这道墙，解法通常就这两种：临时名，或者加一个"就绪"标志位让读路径先查。
3. **用途判定靠 opclass 反查策略号，是一种"用目录当配置"的设计。** pgroonga 没有自己的"这一列是什么用途"的元数据，全部从 `pg_opfamily` 里反查。好处是不需要额外的 DDL 语法，坏处是**用途只能表达成"这个 opfamily 里登记了哪些算子"**，一旦两个用途共用算子号（语义检索与全文检索就是这样），就不得不退化到比较 opfamily 名字这种脆弱手段。
4. **建索引分两段（复制 + 建倒排），把 IO 特征劈成了两半。** 前半段顺序写、后半段排序加随机写，两段的最优参数完全不同。没有把这两段拆成两个可独立调度的阶段，是 pgroonga 建索引调优空间受限的根本原因；而 `CREATE INDEX CONCURRENTLY` 之所以慢，也是因为它把这两段都塞进了一个更长的事务里。
5. **回收清单（`lexicons` / `supplementaryTables`）是 C 里做异常安全的常见妥协。** 没有 RAII，`PG_CATCH` 里只能靠手工登记的指针向量逐个清。代价是清单必须**在每次建对象之后立刻追加**——漏一行的后果是泄漏，而漏掉的那一行在后面的清理循环里完全看不出来。
6. **"跨事务残留靠下一次操作来收"是一种务实的懒清理。** `PG_CATCH` 清当场对象，`PGrnRemoveUnusedTable` 清历史残留，`VACUUM` 清全库无主表——三层各管一段，每层都不完整，但叠起来能收敛。这种设计的前提是"残留对象不影响正确性、只浪费空间"，一旦残留能被误查到，懒清理就不成立了。
