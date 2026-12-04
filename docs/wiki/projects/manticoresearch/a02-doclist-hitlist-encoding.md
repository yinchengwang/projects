---
project: manticoresearch
feature: doclist-hitlist-encoding
title: 文档列表的变长编码与跳表加速
page_type: feature
schema_version: 1
refs:
  - path: src/sphinx.cpp
    symbols: [CSphHitBuilder, DoclistBeginEntry, DoclistEndEntry, DoclistEndList, SkiplistEntry_t, sphDoclistHintPack]
  - path: src/indexformat.h
    symbols: [DiskIndexQwordTraits_c, DoclistHintUnpack, DOCLIST_HINT_THRESH, HITLESS_DOC_FLAG]
  - path: src/diskqword.h
    symbols: [DiskIndexQword_c, DiskIndexQwordSetup_c, RawReader_t, BlockReader_t, PrefetchGate_t, DiskPayloadQword_c]
  - path: src/diskqword.cpp
    symbols: [QwordSpawn, PrefetchDoclist, PrefetchPayload]
---
## 一句话职责

一个词项的倒排表在磁盘上是「变长整数串 + 每 N 个文档一个采样点」，本页讲这些字节怎么排、采样点怎么算，以及查询期两条截然不同的读取路径如何共用同一套解码逻辑。

## 机制是什么

**倒排表在 Manticore 里被拆成三个文件**：`.spd` 存 doclist（谁命中了），`.spp` 存 hitlist（命中在文档里的位置），`.spe` 存 skiplist（采样点）。这个拆分本身就是一次取舍——doclist 是「必须顺序扫」的，hitlist 是「按需跳读」的，两者访问模式不同，混在一个文件里会让预读粒度被迫迁就两者中较差的那个。

**doclist 的条目格式在源码注释里被写得毫不含糊**（`sphinx.cpp` 里 `CSphHitBuilder` 的注释块）：

```
zint docid_delta
zint doc_hits
if doc_hits==1:
    zint field_pos
    zint field_no
else:
    zint field_mask
    zint hlist_offset_delta
```

**这不是「一条记录」而是「一条紧凑的两种形态」**。命中数等于 1 时，位置直接内联进 doclist（`field_pos` 拆成低 23 位与高位两个 zint，`field_no` 是字段号），hitlist 里什么也不写；命中数大于 1 时，doclist 只留字段掩码与 hitlist 的相对偏移，真正的位置串在 `.spp` 里。注释给的实测区间是「每文档最少 4 字节，平均 4 到 6 字节」。**内联单命中是这套格式最赚钱的一处优化**：绝大多数词项在绝大多数文档里只出现一次，把这一次的位置塞进 doclist 等于省掉一次完整的 hitlist 随机读。

**`field_mask` 不是字段号列表，是位图。** 它来自 `FieldMask_t m_dLastDocFields`，用 `GetMask32()` 取 32 位；`DoclistEndEntry` 每次结束都会 `m_dLastDocFields.UnsetAll()` 并把 `m_uLastDocHits` 归零，所以跨条目没有残留状态。**这套「字段掩码 + 32 位上限」意味着单表可全文检索的字段数被隐式限制在 32 个以内**，超过就得走另一条路径。

**skip 采样点的三个量各有一条差分技巧。** 一个 `SkiplistEntry_t` 记 `m_tBaseRowIDPlus1`（行号 +1，让 0 成为合法哨兵）、`m_iOffset`（doclist 文件位置）、`m_iBaseHitlistPos`（hitlist 基址）。写回 `.spe` 时源码注释列出了三条规则：**其一，第一条不写**，因为基值都为零、偏移等于词项的 doclist 偏移，可以从词典条目重建；**其二，rowid 与 offset 各再减去一个已知下界**（`m_iSkiplistBlockSize` 与 `4*m_iSkiplistBlockSize`），因为相邻采样点至少隔这么远；**其三，零增量合法且不作为任何标记**，因为采样点个数是精确已知的（由词项的文档数推得）。**三条规则合起来把一个采样点从 12 字节压到通常 4 到 6 字节。**

**「跳过多少文档采一次」是配置项，默认 32。** `CSphIndexSettings::m_iSkiplistBlockSize {32}`；`DoclistBeginEntry` 用 `( m_tWord.m_iDocs & ( m_iSkiplistBlockSize-1 ) )==0` 判断是否该采样，**这要求块大小是 2 的幂**。老索引（v.56 之前）反序列化时被强制成 128，见 `indexsettings.cpp` 里 `if ( uVersion<56 ) tSettings.m_iSkiplistBlockSize = 128;`——这是格式演进留下的化石，读写两侧都必须认。

## 怎么实现的

**写入侧只有一个类：`CSphHitBuilder`。** 它构造时收 index settings、hitless 词表、是否 merging、缓冲大小、词典、错误槽与已建文件清单；构造体里做三件事——`m_dLastKeyword[0]='\0'`、`HitReset()`、`m_dLastDocFields.UnsetAll()`，再把 `m_iSkiplistBlockSize` 灌给词典（`SetSkiplistBlockSize`）。**词典与 doclist 写入器必须共享同一个块大小，否则采样点与解码会对不上**。

**`CreateIndexFiles` 打开三个 `CSphWriter`，并且每人都先写一个哑字节 `1`。** 源码注释解释了原因：偏移从 0 开始会让第一个 delta 也是 0，而「变长编码的偏移」受不了 0 增量。**这是一行只花 1 字节就把整套 delta 编码的地基补平的做法。**

**逐条目的写入分三段。** `DoclistBeginEntry( tRowid )` 先做采样判断，命中就往 `m_dSkiplist` 追加一个 `SkiplistEntry_t`（记录 rowid+1、当前 doclist 位置、当前 hitlist 基址），然后 `ZipInt( tRowid - m_tLastHit.m_tRowID )` 写 docid 增量。`DoclistEndEntry( uLastPos )` 按 `m_eHitFormat` 分两支：INLINE 形态下先判 hitless（`SPH_HITLESS_ALL`，或 SOME 且词项文档数带 `HITLESS_DOC_FLAG` 高位），再决定是 `ZipInt( hits )` 后跟内联位置，还是写掩码加 hitlist 增量；PLAIN 形态则固定写「hitlist 增量 + 掩码 + 命中数」三个值。**两种形态的字段顺序是反的**——INLINE 是「增量、命中数、然后二选一」，PLAIN 是「增量、增量、掩码、命中数」，读端必须按格式分派。

**`DoclistEndList` 收尾时写两个东西。** 先 `ZipInt( 0 )` 作 EOF 标记（因为 rowid 增量恒为正，0 不会与任何合法条目冲突），再按需写 skiplist：只有当 `( m_tWord.m_iDocs & HITLESS_DOC_MASK ) > m_iSkiplistBlockSize` 才写，且第一条断言其 `m_iOffset==m_tWord.m_iDoclistOffset`、两个基值都为零。**这里用 `HITLESS_DOC_MASK = 0x7FFFFFFF` 剥掉 hitless 标志位再比大小，否则带标志位的计数会算术错误。**

**读取侧的关键设计是「策略模板」而不是「虚函数」。** `src/diskqword.h` 里两个策略结构体：`BlockReader_t` 持一个 `FileBlockReader_i*`，每个 `UnzipInt()` 都是一次虚调用；`RawReader_t` 持三个裸指针 `m_pBase/m_pCur/m_pEnd`，`SeekTo` 只做指针加法，`UnzipInt` 走 `UnzipIntBE` 快路径，只有在剩余不足 5 字节时才退到逐字节的 `UnzipValueBE`（注释点明 32 位 varint 最多 5 字节）。两者都带 `static constexpr bool IS_RAW` 供编译期分派，`DiskIndexQword_c` 以 `template < bool INLINE_HITS, bool DISABLE_HITLIST_SEEK, typename READER >` 三个参数实例化出四种组合。

**`QwordSpawn` 是这套组合的调度中心。** 它先看 `m_eHitFormat==SPH_HIT_FORMAT_INLINE` 决定 `bInline`，再看 `m_pDoclist->IsMapped() && m_pHitlist->IsMapped()` 决定 `bRaw`，然后按「有无 payload」分两支各四种组合 new 出对象。**「有没有 payload」是前缀/中缀展开词项专用的路径**（`DiskPayloadQword_c`），它持有一份 `DiskSubstringPayload_t`（`Slice64_t` 数组：偏移 + 长度），因为一个通配词项对应的是 doclist 里若干不相邻的切片。

**预读有一道「门」。** `PrefetchGate_t` 只有一个 `DWORD m_uCounter`，`ShouldProbe()` 返回 `( u & ( u-1 ) )==0`，即只在计数为 0 或 2 的幂时探测；`OnMiss()` 把计数清零。**效果是冷查询每次词项都预读（因为一直 miss 一直清零），热查询探几次就自觉停手。** 预读字节数由 `PrefetchBytes( iHint )` 决定：hint 在 `(0, 256KB]` 内就整段预读，否则只读头 64KB，让内核的顺序预读接管。

**hint 本身是一个 8 位压缩量。** 写侧 `sphDoclistHintPack( iDocs, iLen )` 对文档数小于 `DOCLIST_HINT_THRESH = 256` 的词项直接返回 0（小表不值得存 hint）；否则把 `iLen - 4*iDocs` 夹到 `[0, 4*iDocs)` 再乘 `64/iDocs` 取 8 位，并用一个 `while` 循环把舍入误差补上。读侧 `DoclistHintUnpack` 对称还原：小表返回 `8*uDocs`，大表返回 `4*uDocs + uDocs*uHint/64`，两侧都用 `Min( ..., INT_MAX )` 防溢出。**这是一个「4 倍到 8 倍字节/文档」的两参数估计，用 1 字节存下了本来要 8 字节的偏移差。**

## 关键取舍

**源码事实：** `src/sphinx.cpp` 中 `CSphHitBuilder` 私有区持有 `m_wrDoclist` / `m_wrHitlist` / `m_wrSkiplist` 三个 `CSphWriter`、`SkiplistEntry_t` 向量、以及 `m_iLastHitlistPos`、`m_iLastHitlistDelta`、`m_dLastDocFields`、`m_uLastDocHits` 四个「上一状态」字段。`DoclistEndEntry` 里 INLINE 分支的判据是 `m_eHitless==SPH_HITLESS_ALL || ( m_eHitless==SPH_HITLESS_SOME && ( m_tWord.m_iDocs & HITLESS_DOC_FLAG ) )`；内联位置写作 `ZipInt( uLastPos & 0x7FFFFF )` 与 `ZipInt( uLastPos >> 23 )`。`DoclistEndList` 的 skiplist 写出条件是 `( m_tWord.m_iDocs & HITLESS_DOC_MASK ) > m_iSkiplistBlockSize`。`src/indexformat.h` 定义 `DOCLIST_HINT_THRESH = 256`、`HITLESS_DOC_MASK = 0x7FFFFFFF`、`HITLESS_DOC_FLAG = 0x80000000`。`src/diskqword.h` 的 `PrefetchGate_t::ShouldProbe()` 是 `( u & ( u-1 ) )==0`。`CSphIndexSettings::m_iSkiplistBlockSize {32}`。

**架构推论：** 「单命中内联」把最热的形态压到最短，**但代价是 doclist 条目长度不再由 docid 单独决定**——解码必须先把命中数读出来才知道后面几个字段。这使得「跳到第 N 条」不可能靠固定宽度乘法完成，只能用采样点。

**架构推论：** 「字段掩码 32 位」换来的是每个非内联文档只花 1 个 zint 就能表达「命中在哪几个字段」，**但把可搜索字段数钉死在 32**。要突破只能加一档新格式，而格式版本号 `INDEX_FORMAT_VERSION` 已经涨到 74，说明这种「加法」的历史成本不小。

**架构推论：** 「策略模板替虚函数」把 per-value 的间接跳转换成了编译期特化，`RawReader_t` 走 mmap 时一次 `UnzipInt` 可能只有几条指令；代价是**四种模板实例的代码体积翻倍**，且任何解码 bug 要在四种组合上分别复现。

**架构推论：** 「预读门用 2 的幂判断」是一条廉价自适应：不需要统计命中率，也不需要滑动窗口，一个 `DWORD` 就够。**它假设热度是单调的**（一旦热就一直热），冷热交替的查询模式会让它反复清零，退化为全预读。

**架构推论：** 「hint 塞进 8 位」本质是把「这个 doclist 有多长」做成了 4 倍到 8 倍之间的粗估。它足够指导预读，但**不足以用于任何需要精确长度的场合**——所以 `DiskSubstringPayload_t` 另存一份精确的 `Slice64_t`（偏移 + 长度）。

**而有一处主核明显更强：「倒排与辅助结构共用页级缓存与统计」。** 主核 `engine/db/src/modalities/ft/ft_index.c` 与 `ft_am_cache.c` 里的倒排页走统一的 buffer pool，命中率、脏页与 I/O 次数都在 `common/lockstat.c` 一类统计里可见；Manticore 的 doclist 是独立 mmap 文件，**预读是否有效只能靠 `PrefetchGate_t` 的内部计数自己判断，外部无法查询「这个词项的表有多大、读了几次、命中几次」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sphinx.cpp` | `CSphHitBuilder` | doclist / hitlist / skiplist 三文件的写入器 |
| `src/sphinx.cpp` | `DoclistBeginEntry` | 采样判断与 docid 增量写入 |
| `src/sphinx.cpp` | `DoclistEndEntry` | INLINE / PLAIN 两种条目形态的收尾 |
| `src/sphinx.cpp` | `DoclistEndList` | EOF 标记与 skiplist 差分写出 |
| `src/sphinx.cpp` | `sphDoclistHintPack` | 把长度信息压成 8 位 |
| `src/indexformat.h` | `DoclistHintUnpack` | 8 位 hint 还原成字节估计 |
| `src/indexformat.h` | `DOCLIST_HINT_THRESH` | 256，以下不存 hint |
| `src/indexformat.h` | `HITLESS_DOC_FLAG` | 0x80000000，hitless 文档数的标志位 |
| `src/diskqword.h` | `DiskIndexQword_c` | 三参数模板的查询词解码器 |
| `src/diskqword.h` | `RawReader_t` | mmap 裸指针读取策略 |
| `src/diskqword.h` | `BlockReader_t` | 块缓冲读取策略 |
| `src/diskqword.h` | `PrefetchGate_t` | 2 的幂自适应预读门 |
| `src/diskqword.h` | `DiskPayloadQword_c` | 展开词项的多切片读取器 |
| `src/diskqword.cpp` | `QwordSpawn` | 四种模板组合的工厂 |
| `src/diskqword.cpp` | `PrefetchDoclist` | 按 hint 预读单个 doclist |
| `src/diskqword.cpp` | `PrefetchPayload` | 一次请求预读全部切片 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：全文索引设置](https://manual.manticoresearch.com/Creating_a_table/NLP_and_tokenization/Data_tokenization)
- [Sphinx 索引器与搜索器架构说明](https://www.sphinxsearch.com/docs/current.html)
- [VByte 变长整数编码（论文）](https://nlp.stanford.edu/IR-book/html/htmledition/variable-byte-codes-1.html)

## 与主核 / AI 的关系

Manticore 的 doclist 编码与主核（`engine/db/`，PostgreSQL 风格）的倒排页是两种不同的**「压缩 vs 统一」**取舍。

**其一，压缩策略。** Manticore 对每文档做 delta + 变长整数，单命中还内联，把平均体积压到 4 到 6 字节；主核的 `modalities/ft/ft_segment.c` 与 `ft_index.c` 把倒排组织成定长页内的 posting 数组，靠页级压缩与共享页池摊销。**前者是「字节级极限压缩」，后者是「页级统一管理」**。

**其二，跳表位置。** Manticore 把采样点写进独立的 `.spe` 文件，用三条差分技巧压到每点 4 到 6 字节；主核把跳转信息留在 B+ 树内部节点里（`index/btree_page.c`），**跳转是结构的一部分而不是旁挂文件**。

**其三，预读。** Manticore 用 `PrefetchGate_t` 的 2 的幂计数做自适应，靠 `madvise` 风格的批量预读跟内核协商；主核的 `storage/pager.c` 有显式的 buffer pool 与 `pager_frame.c` 的取帧逻辑，预读靠 pin/unpin 计数驱动。**前者的自适应是启发式的，后者的预读可被 `EXPLAIN` 观测。**

**其四，字段表达。** Manticore 用 32 位掩码表达「命中在哪些字段」，硬上限 32 个可搜索字段；主核的 `modalities/ft/ft_index.c` 用列 ID 数组表达，字段数受列数上限约束而非位宽。**位图的紧凑换来了硬约束**。

**其五，删除表达。** Manticore 的 hitless 标志挂在词项文档数的最高位（`HITLESS_DOC_FLAG`），用「同一个整数的高位」编码两种语义；主核用 `ft_tomb.c` 独立的墓碑结构，**语义分离但多一次查找**。

**而有一处主核明显更强：「倒排的读放大可被解释」。** 主核能回答「这次查询在倒排上花了多少页读、命中了多少 posting、跳表effort 多少」，因为 `query/exec_explain.c` 与 `query/exec_cost.c` 把代价估到了算子级；Manticore 的解码器是纯拉取式（`UnzipDoc` 一次一条），**没有任何一处记录「这个词项实际被解码了多少条、跳过多少条」**，只能靠日志里的总耗时反推。

**对 agent 工程的 5 条启示：**

1. **最高频的形态值得专门一条快路径。** 内联单命中省掉一次完整的随机读，收益远超它增加的代码复杂度；agent 的工具调用也该为「最常见的一参数调用」留直通路径。
2. **压缩要留「粗估 + 精确」两档。** hint 用于预取、payload 用于定位，两种精度服务两种用途，不要用一个精度硬撑两种场景。
3. **自适应要有明确的退出条件。** `PrefetchGate_t` 的 2 的幂判断让热路径自动降级，比统计命中率便宜得多；agent 的重试、缓存、预取都需要这种「越用越省」的退出门。
4. **采样间隔必须是 2 的幂。** 用位与代替取模，是热路径上最划算的一条纪律。
5. **状态共享的位置要显式。** doclist 写入器与词典必须共享 `m_iSkiplistBlockSize`，一旦两边不同步，数据能写出来但读不对——agent 的多组件协同时，共享配置项应该在构造期一次性注入而不是各自读取。
