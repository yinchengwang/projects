---
project: manticoresearch
feature: attribute-row-locator
title: 属性定位器与行式属性存储
page_type: feature
schema_version: 1
refs:
  - path: src/schema/locator.h
    symbols: [SmallAttrLocator_t, CSphAttrLocator, IsBitfield, sphGetRowAttr, sphSetRowAttr]
  - path: src/attribute.h
    symbols: [BlobAttrInput_e, BlobRowBuilder_i, sphGetBlobAttr, sphGetBlobRow, sphIsBlobAttr, sphGetDocidName]
  - path: src/match.h
    symbols: [CSphMatch, m_pStatic, m_pDynamic, m_iWeight, SetAttr]
  - path: src/schema/schema.h
    symbols: [CSphSchema, RebuildLocators, HasBlobAttrs, GetRowSize]
  - path: src/docstore.h
    symbols: [Docstore_i, DocstoreBuilder_i, DocstoreRT_i, CollectDocstoreFields]
---
## 一句话职责

一个属性在内存里到底占哪几个 bit、变长属性去哪里找、一次查询的匹配对象怎么把「索引里的行」与「临时算出来的列」拼在一起；本页讲这套定位与分层。

## 机制是什么

**属性定位不用指针，用「bit 偏移 + bit 数」。** `SmallAttrLocator_t` 只有两个 int：`m_iBitOffset` 与 `m_iBitCount`（默认 `ROWITEM_BITS`，即一个 `CSphRowitem` 的位宽）。`IsBitfield()` 的判据是 `m_iBitCount < ROWITEM_BITS || ( m_iBitOffset % ROWITEM_BITS ) != 0`——**只要不是「整字对齐且占满整字」，就算位域**。`CalcRowitem()` 则相反：只有非位域时才能直接算出「第几个 rowitem」（`m_iBitOffset / ROWITEM_BITS`），位域返回 -1。**这两个方法把「能不能用一次整数读取拿到值」这件事变成了类型查询。**

**读取有快慢两条路。** `sphGetRowAttr` 先 `int iItem = tLoc.m_iBitOffset >> ROWITEM_SHIFT`（`ROWITEM_SHIFT = 5`，因为 `ROWITEM_BITS = 32`），然后按 `m_iBitCount` switch：等于 32 就 `return SphAttr_t( pRow[iItem] )`；等于 64 就按端序 `*(SphAttr_t*)( pRow + iItem )` 或手工拼两次移位；其它情况走 `default`：`( pRow[iItem] >> iShift ) & ( ( 1UL << tLoc.m_iBitCount ) - 1 )`。**三条路径分别是「一次读、一次 64 位读、一次读加移位加掩码」，这是把位域成本压到最低的写法。** `sphSetRowAttr` 对称，64 位那条注释还带一句「actually it became 1 op in release asm」。

**`CSphAttrLocator` 在定位器上又加了三件与变长属性相关的事。** `m_iBlobAttrId`（blob 池里的第几个 blob，-1 表示不是 blob）、`m_iBlobRowOffset`（blob 行内的偏移，默认 1——**默认不是 0 是因为行头要占一格**）、`m_nBlobAttrs`（这一行总共有几个 blob）。`IsBlobAttr()` 就是 `m_iBlobAttrId >= 0`。它还带一份自定义的 `FNV( uHash )`，注释点明「just sphFNV64(&loc,sizeof(loc)) isn't correct as members are not aligned」——**因为结构体有填充字节，直接哈希整块会把填充的垃圾一起算进去**，所以逐字段 `sphUnalignedWrite` 成字节流再哈希。`operator==` 也分两支：blob 属性只比 `m_iBlobAttrId` 与 `m_nBlobAttrs`（偏移与位宽对 blob 无意义），普通属性才比位偏移与位宽。

**`CSphMatch` 把「行」拆成静态与动态两半。** 类里第一个成员是 `CSphRowitem* m_pDynamic`，注释解释这个顺序是刻意的：「m_pDynamic intentionally placed first, to allow copying subset of match without it」。其余是 `const CSphRowitem* m_pStatic`（注释「stored in and owned by the index」，即索引拥有、查询只借）、`RowID_t m_tRowID`、`int m_iWeight`、`int m_iTag`。**「静态部分由索引持有、动态部分是本次查询算出来的」是这套设计的核心：一次查询里绝大多数属性读的是索引里的原始行，只有排序键、聚合中间值这类才需要额外空间。**

**动态部分按查询即时分配。** `Reset( int iDynamic )` 收的是「要几个 rowitem」，`ResetDynamic()` 是清空，`Combine( const CSphMatch&, int iDynamic )` 是把另一个 match 的静态+动态一起搬过来。`~CSphMatch()` 会释放 `m_pDynamic`——所以类继承 `ISphNoncopyable`，只允许 `Swap`。**`CleanGarbage()` 这个函数名的存在说明有一处会把裸内存 reinterpret 成 match**，注释写明「ensure d-tr will not do sad things as delete garbaged m_pDynamic」。

**变长属性集中在一个池里。** `BlobRowBuilder_i` 的接口是「按属性号设值 → 批量 `Flush()` 拿一对偏移 → `Done()`」，其中 `Flush()` 有两个重载，第二个接受 `const BYTE* pOldRow` 做增量更新。`BlobAttrInput_e` 只有三个取值：`RAW_BYTES`、`MVA_INT64`、`MVA_DWORD`——**即「原始字节」「64 位整型数组」「32 位整型数组」三种输入形态，字符串、JSON、向量都走 RAW_BYTES，MVA 走后两者。**

**读侧有一整套 `sphGetBlobAttr` 重载。** 有接受 `CSphMatch` 的、接受 `const CSphRowitem*` 的、接受裸 `const BYTE* pBlobRow` 的，返回类型有 `const BYTE*` + 输出长度、也有 `ByteBlob_t`（指针 + 长度的轻量视图）。另有 `sphGetBlobRow`（只算行地址，不碰池内容）、`sphGetBlobTotalLen`（整行长度）、`sphPrefetchBlobRow` 与 `sphPrefetchBlobRowOffset`（软件预取，注释写「so a subsequent sphGetBlobAttr doesn't stall reading that offset」）。**预取有两个粒度：只取「持有池偏移的那几个字节」，或取「整个 blob 行的头部」——对应「先判有没有」与「准备读内容」两种使用节奏。**

**stored fields 是第四条独立的存储路径。** `Docstore_i` 只负责「按 rowid 取文档」：`CreateReader( iSessionId )`、`GetDoc( RowID_t, const VecTraits_T<int>* pFieldIds, iSessionId, bPack )`、`GetDocstoreSettings()`。`DocstoreBuilder_i` 是写侧，`Doc_t` 里是 `CSphVector<VecTraits_T<BYTE>> m_dFields`。`DocstoreRT_i` 同时继承两者，为 RT 索引提供内存版，并额外有 `SwapRows` / `DropTail` / `AddPackedDoc` / `AllocatedBytes`。**`CollectDocstoreFields` 的注释把布局规则写死：「the docstore layout of a table is a pure function of its schema: stored fields, then stored attributes, then one DOCSTORE_KNN_CHUNK_SPANS entry per vector attribute」——即布局可由 schema 推导，不需要额外元数据。**

## 怎么实现的

**第一步，schema 负责把「列名到 bit 位置」算出来。** `CSphSchema::RebuildLocators()` 的做法很干脆：先把 `m_dAttrs` 备份成 `dBackup`，清空 `m_dDynamicUsed` / `m_dStaticUsed`、`ResetSchemaHelper()`、`m_dAttrs.Reset()`、两个字段长度属性索引复位，然后**逐个把备份里的列重新 `AddAttr( i, i.m_tLocator.m_bDynamic )`**。这意味着「定位器不是被手工算出来的，而是重建出来的」——`AddAttr` 内部按 static/dynamic 两个池各自累加 bit 偏移。

**第二步，`AddAttr` 按动态性分池。** static 池（`m_dStaticUsed`）记的是每个 rowitem 已用位数，dynamic 池（`m_dDynamicUsed`）同理。`GetRowSize()` 返回 `GetStaticSize() + GetDynamicSize()`，两个 size 就是两个向量的长度。**所以「行有多大」是「静态部分几个字 + 动态部分几个字」，一次查询的 match 大小等于这两者之和。**

**第三步，位域分配是「能塞就塞」。** 一个 `bool` 只要 1 位，一个 `uint16` 只要 16 位，`AddAttr` 会尝试在当前 rowitem 剩余位里放下；放不下才推进到下一个 rowitem。这解释了 `IsBitfield()` 为什么按「是否整字对齐且占满整字」判断——**只有「整字对齐且满字」的属性才能被当作独立 rowitem 直接索引**，其它都得套移位掩码。`ROWITEM_MAX = UINT_MAX` 是单个 rowitem 的取值上限。

**第四步，定位器的哈希与比较都被特化过。** `CSphAttrLocator::FNV( uHash )` 用 `sphUnalignedWrite` 把六个字段依次写成字节流：`m_iBitOffset`、`m_iBitCount`、`m_iBlobAttrId`、`m_iBlobRowOffset`、`m_nBlobAttrs`、`m_bDynamic`，再用 `sphFNV64( sBuf, p - sBuf, uHash )` 累积。**这样得到的哈希只与语义字段有关，与编译器填充无关。** `operator==` 的分支逻辑见「关键取舍」。

**第五步，`CSphMatch` 的生命周期要小心。** 它 `#pragma pack(push,4)` 包起来（因为要紧凑），析构函数释放 `m_pDynamic`，赋值靠 `Combine`（把另一个 match 的 static 指针直接拿过来、dynamic 逐字拷贝）。`m_iWeight` 是打分结果、`m_iTag` 是「我属于哪个索引分片」的标记。`GetAttr`/`SetAttr` 是 `FORCE_INLINE` 定义在 `match_impl.h` 里，直接调 `sphGetRowAttr`/`sphSetRowAttr`；另有 `GetAttrFloat`/`GetAttrDouble`/`SetAttrFloat`/`SetAttrDouble` 做类型转换，`AddCounterScalar`/`AddCounterAttr` 做累加（聚合用），`FetchAttrData` 专门取变长属性（注释「fetches blobs from both data ptr attrs and pooled blob attrs」——**两种变长存储形态在同一个入口收口**）。

**第六步，blob 行的格式由 `sphGetBlobRow` / `sphGetBlobTotalLen` / `sphGetBlobAttr` 三个函数共同定义。** `sphGetBlobRow` 只做地址计算（注释「needs only the match row, the pool itself is not touched」），`sphGetBlobTotalLen` 读行头拿整行长度，`sphGetBlobAttr` 用 `m_iBlobRowOffset` 跳到具体属性。**行内第 0 格是长度（所以 `m_iBlobRowOffset` 默认 1），后面依次是各 blob 的长度或内联值。**

**第七步，ALTER 是靠重写 blob 行实现的。** `sphAddAttrToBlobRow` 与 `sphRemoveAttrFromBlobRow` 都接受旧池、旧行位置与新的属性集合，把旧行读出来、按新布局重写一份。`sphCheckBlobRow` 则是校验器，签名带 `DebugCheckReader_i` 与 `sphCheckBlobRow` 的错误输出。**「加一列」在行式存储里等于「重写每一行」，这是这套设计的固有成本。**

**第八步，stored fields 的布局是 schema 的纯函数。** `CollectDocstoreFields( tSchema, dFields, bWithChunkSpans )` 把「stored fields 在前、stored attributes 居中、每个向量属性的 chunk span 在后」这个顺序写进一个向量；`SetupDocstoreFields` 用它去配置 builder。`DocstoreFieldDesc_t` 只有名字与 `DocstoreDataType_e` 两个字段。**`bWithChunkSpans` 这个参数的存在说明「自动生成的 chunk 向量」也需要占位**，`AddEmptyKnnChunkSpansToDoc` 的注释补充「spans of auto-generated chunk vectors are filled in when the embeddings get generated; every other writer stores them empty」——**即某些字段先写空、后面异步填。**

**第九步，`GetDocidName()` 这类函数把内部列名收口。** `attribute.h` 里同时声明了 `sphGetDocidName()`、`sphGetDocidStr()`、`sphGetBlobLocatorName()`、`GetNullMaskAttrName()` 四个「内部列名」访问器，以及 `sphIsInternalAttr` 两个重载。**这四类列（docid、blob 定位符、null 掩码、以及其它内部列）会出现在 schema 里但对用户不可见**，靠这四个函数统一判定，避免各处硬编码字符串。

## 关键取舍

**源码事实：** `src/schema/locator.h` 里 `SmallAttrLocator_t` 只有 `m_iBitOffset = -1` 与 `m_iBitCount = -1`；`locator_impl.h` 里 `IsBitfield()` 是 `( m_iBitCount < ROWITEM_BITS || ( m_iBitOffset % ROWITEM_BITS ) != 0 )`，`CalcRowitem()` 是 `IsBitfield() ? -1 : ( m_iBitOffset / ROWITEM_BITS )`。`CSphAttrLocator` 追加 `m_iBlobAttrId = -1`、`m_iBlobRowOffset = 1`、`m_nBlobAttrs = 0`、`m_bDynamic = true`，并在注释里提醒「todo: don't forget to update sphCalcLocatorHash when adding fields!」。`operator==` 的第一句是 `if ( m_iBlobAttrId == -1 )`。`src/sphinxdefs.h` 里 `using CSphRowitem = DWORD`、`ROWITEM_BITS = 8*sizeof(CSphRowitem)`、`ROWITEM_SHIFT = 5`。`src/match.h` 里 `m_pDynamic` 是第一个成员并带注释说明为什么；类继承 `ISphNoncopyable`；`CSphMatch` 被 `#pragma pack(push,4)` 包住。`src/docstore.h` 的 `CollectDocstoreFields` 注释写明布局是「stored fields, then stored attributes, then one DOCSTORE_KNN_CHUNK_SPANS entry per vector attribute」。

**架构推论：** 「bit 偏移定位」让一个 `bool` 只占 1 位、一个 `uint16` 只占 16 位，**同一行里能塞下的属性数只受总位数限制**；代价是所有非整字对齐的属性访问都要「读字 + 移位 + 掩码」三步，且 `IsBitfield()` 这条判据必须在分配与访问两侧一致，任何一侧写错都会读到相邻属性的位。

**架构推论：** 「static / dynamic 双池」让索引持有的部分与查询期算出的部分彻底分开：索引侧的行可以是只读映射（`m_pStatic` 就是 `const` 指针），查询侧按需分配。**这是「同一份数据被多次查询复用」的基础**，但也意味着 `GetRowSize()` 这个数字对「本次查询要分配多大」只是近似——真实分配由 `Reset( iDynamic )` 显式指定。

**架构推论：** 「`operator==` 对 blob 属性只比 ID 与数量」是因为 blob 的位置信息在池里而不在行里。**这个不对称让「定位器相等」有两种语义**：普通属性是「同一个 bit 区间」，blob 属性是「同一个池内序号」。混用会得到错误结论。

**架构推论：** 「`FNV` 逐字段写字节流」是对结构体填充的防御，**代价是每加一个字段就必须记得更新哈希函数**（源码里那句 todo 就是这个风险的注脚）。一旦忘改，两个语义不同的定位器会撞哈希。

**架构推论：** 「stored fields 布局是 schema 的纯函数」是一条强保证：**任何 writer 都不需要额外元数据描述文档存储的排布**，只要 schema 一样，布局就一样。代价是 schema 一变（ALTER 加一列 stored field）就必然要重写所有文档。

**架构推论：** 「`m_iBlobRowOffset` 默认 1」把「行头占一格」这个约定编码进默认值。**这类「默认值即约定」的写法很省代码但很难发现**——读代码的人必须知道第 0 格是长度。

**而有一处主核明显更强：「属性读写的路径与代价可观测」。** 主核 `engine/db/src/storage/record.c` 与 `storage/value.c` 把「读第几列的哪个偏移」做成了带错误返回的显式 API，`query/exec_explain.c` 能报出每步读了多少行；Manticore 的 `sphGetRowAttr` 是 `FORCE_INLINE` 的无错误返回函数，**位偏移算错不会报错、只会读到位垃圾，且没有任何计数器能告诉你「这一步花了多少次属性访问」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/schema/locator.h` | `SmallAttrLocator_t` | bit 偏移 + bit 数的定位器基类 |
| `src/schema/locator.h` | `CSphAttrLocator` | 追加 blob 信息的完整定位器 |
| `src/schema/locator_impl.h` | `IsBitfield` | 是否非整字对齐或未满字 |
| `src/schema/locator_impl.h` | `sphGetRowAttr` | 三条路径的属性读取 |
| `src/schema/locator_impl.h` | `sphSetRowAttr` | 对称的属性写入 |
| `src/schema/locator_impl.h` | `CSphAttrLocator::FNV` | 逐字段的稳定哈希 |
| `src/attribute.h` | `BlobAttrInput_e` | 三种变长输入形态 |
| `src/attribute.h` | `BlobRowBuilder_i` | blob 行构建与增量更新 |
| `src/attribute.h` | `sphGetBlobAttr` | 六个重载的变长读取收口 |
| `src/attribute.h` | `sphGetBlobRow` | 只算行地址不碰池内容 |
| `src/attribute.h` | `sphIsBlobAttr` | 是否变长属性（两个重载） |
| `src/attribute.h` | `sphGetDocidName` | 内部列名（docid） |
| `src/match.h` | `CSphMatch` | 静态/动态两半的匹配对象 |
| `src/match.h` | `m_pStatic` | 索引拥有、查询只借的行 |
| `src/match.h` | `m_pDynamic` | 本次查询算出的额外列 |
| `src/schema/schema.h` | `CSphSchema` | 列定义的容器与定位器分配者 |
| `src/schema/schema.h` | `RebuildLocators` | 清空并按序重建全部定位器 |
| `src/schema/schema.h` | `HasBlobAttrs` | 是否存在变长属性 |
| `src/schema/schema.h` | `GetRowSize` | 静态 + 动态的总字数 |
| `src/docstore.h` | `Docstore_i` | 按 rowid 取文档原文 |
| `src/docstore.h` | `DocstoreBuilder_i` | 文档存储的写侧 |
| `src/docstore.h` | `DocstoreRT_i` | RT 索引的内存版文档存储 |
| `src/docstore.h` | `CollectDocstoreFields` | schema → 文档存储布局 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：属性类型](https://manual.manticoresearch.com/Creating_a_table/Data_types)
- [Manticore 官方文档：stored fields](https://manual.manticoresearch.com/Creating_a_table/Data_types#Stored-fields)
- [Manticore 官方文档：ALTER TABLE 与属性变更](https://manual.manticoresearch.com/Updating_documents/ALTER)

## 与主核 / AI 的关系

行式属性存储是所有数据库的公共话题，Manticore 与主核（`engine/db/`）在**「行怎么划定边界」**这件事上给出不同答案。

**其一，行的边界。** Manticore 的行是「N 个 32 位字 + 一个 blob 池偏移」，静态部分由索引持有、动态部分由查询分配；主核的行是 `storage/heap.c` 里变长元组（头部 + 列偏移数组 + 值区），一个元组必须整块落在页内（或走 TOAST）。**前者是固定宽 + 旁挂池，后者是变长元组 + 溢出页**。

**其二，列定位。** Manticore 用 bit 偏移，`bool` 只占 1 位；主核的 `storage/record.c` 按列号查 `record` 描述符里的偏移，按对齐规则排布。**前者的位域更省空间，后者的对齐访问更快且更易调试**。

**其三，变长值。** Manticore 用「行头长度 + 各 blob 长度」的 blob 行，全部集中在一个池里，读时算偏移；主核用 `modalities/blob/blob.c` 与 `blob_am.c` 做独立的大对象分配器，大 JSON 还走 `json_ovf.c` 的溢出页链。**前者是同池紧凑排布，后者是分层大对象链**。

**其四，ALTER 的代价。** Manticore 加/删 blob 属性要把每一行 blob 重写一遍（`sphAddAttrToBlobRow`/`sphRemoveAttrFromBlobRow`）；主核的 `catalog/catalog_write.c` 支持加列的元数据级变更，物理数据按需回填。**前者是立即重写全部，后者是惰性回填**。

**其五，文档存储。** Manticore 有独立的 `Docstore_i` 走 `.spds` 文件、`DocstoreRT_i` 走内存，布局是 schema 的纯函数；主核把原文存进堆元组的文本列，溢出部分走 TOAST。**前者把「可检索全文」与「原文回显」分成两条存储，后者统一**。

**而有一处主核明显更强：「读取越界与类型错配会报错」。** 主核的 `storage/value.c` 与 `storage/record.c` 对每次读都返回明确状态，`modalities/doc/jsonb_get.c` 读 JSON 路径失败有错误码；Manticore 的 `sphGetRowAttr` 是内联无返回值函数，**位偏移错、类型错、blob 偏移错都不会报错，只会读到垃圾字节**，这类缺陷只能在结果异常时倒推。

**对 agent 工程的 5 条启示：**

1. **紧凑布局要配「能不能一次读到」的显式查询。** `IsBitfield()` 让调用方先问「这个字段能直读吗」，比无条件走慢路径或无条件走快路径都安全；agent 处理异构数据结构时也该有这种前置判定。
2. **固定宽度 + 旁挂池是省心的分工。** 定长值内联、变长值集中，读的时候一次定位两次跳转；把两种形态混在一处会同时损失紧凑性与可预测性。
3. **结构体哈希要逐字段。** 直接哈希整块内存会把填充垃圾算进去；agent 做内容指纹时必须显式枚举参与字段。
4. **默认值即约定要写进注释。** `m_iBlobRowOffset = 1` 这个「默认 1」如果没人解释，后来者一定会在行头长度上踩坑。
5. **布局可由 schema 推导是一种强保证。** `CollectDocstoreFields` 让「文档怎么排」不需要额外元数据；agent 的产物布局若也能从 schema 纯函数推出，就不再需要版本化的布局描述文件。
