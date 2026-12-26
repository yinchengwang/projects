---
project: manticoresearch
feature: pseudo-sharding-threads-and-chunk-ctx
title: "把线程按负载摊到各索引：先各给一条、再按权重比例分剩下的、封顶为负的那些另算一轮；另一件是分块搜索的上下文——把各子查询的排序器搬到一起，合并元数据的词频与警告，以及它可不可克隆的判断"
page_type: feature
schema_version: 2
refs:
  - path: src/pseudosharding.cpp
    symbols: [DistributeThreadsOverIndexes, IntVec_t, SplitData_t, iConcurrency, m_iMetric, m_iThreadCap, CalcMaxThreadsPerIndex]
  - path: src/chunksearchctx.cpp
    symbols: [DiskChunkSearcherCtx_t, MergeChild, IsClonable, DiskChunkSearcherCloneCtx_t, Sorters_t, CSphQueryResultMeta, MergeWordStats, AddMetric, Merge, m_dSorters, m_tMeta, m_bTotalMatchesApprox, m_tIteratorStats, m_pProfile]
---

# 把线程按负载摊到各索引：先各给一条、再按权重比例分剩下的、封顶为负的那些另算一轮；另一件是分块搜索的上下文——把各子查询的排序器搬到一起，合并元数据的词频与警告，以及它可不可克隆的判断

## 先讲个场景

一个查询打到多个索引上，**一共要分 `iConcurrency` 条线程**。**怎么分？** **一个索引有它自己的「权重」与「封顶」。** **这条路叫「伪分片」——不分数据、只分线程。**

另一件：分块搜完、**各块的上下文要并回一个**——**排序器要搬过来、元数据要合并、还得知道「这个上下文能不能被克隆」（并行时才用得上）。**


第二层麻烦是**「各块的搜索结果怎么并」**：排序器要搬、元数据要合。

**一句结束：两件都是把多份东西并成一份，一份是线程的条数、一份是分块的上下文。**

**下面按线程分配与上下文合并两个文件逐个看。**

**两个文件合起来一百一十行上下，各自都在六十五行以内，都不算长的一小段，下面可以一次看完。**


**两者各只有几十行，前面已经说过它们各自的用途，后面按实现细节逐个看。**

**下面看细节。**

**下面是结构。**
## 一句话职责

`DistributeThreadsOverIndexes` 按「第一轮各给 1 条、第二轮按权重比例分剩下的、第三轮把封顶为负的那些再调一次」三步写出每个索引的线程数。`CalcMaxThreadsPerIndex` 是一个单行公式。`DiskChunkSearcherCtx_t` 是「排序器数组 + 元数据」两个引用；`MergeChild` 把子上下文的排序器 `MoveTo` 过来并合并元数据；`IsClonable` 要求每个排序器都 `CanBeCloned`；`DiskChunkSearcherCloneCtx_t` 是一个「克隆出来的拷贝」，析构时会删排序器与 profile。

## 机制是什么

### 第一步：先各给一条、加总权重、数出封顶为一的

```
dThreads.Resize(dSplitData.GetLength()); dThreads.Fill(1);
int64_t iTotalMetric = 0; for (auto & i : dSplitData) iTotalMetric += i.m_iMetric;
int iThreadsUsed = dSplitData.count_of([](auto & i){ return i.m_iThreadCap==1; });
```

**三条**：**线程数组先全部填 1**；**权重求和成一个 `int64_t`**；**数出「封顶为一」的那些索引（它们只拿这一条）。**

**`dThreads.Fill(1)` 让「初始值是 1」**——**于是第二轮要乘比例的那些、它们的起点也是一个。**

**`iThreadsUsed` 那个 `count_of`**——**它数的是「上限为一的条数」**、**不是「上限为一的索引的权重」**。**于是「已经用掉的条数」就是那几个 1。**

### 第二步：按权重比例分剩下的

```
int iThreadsLeft = iConcurrency - iThreadsUsed;
ARRAY_FOREACH (i, dSplitData) {
    ...
    if ( tSD.m_iThreadCap==1 ) continue;
    assert ( tSD.m_iMetric>=0 );
    iThreads = Max ( (int)round ( float(tSD.m_iMetric) / iTotalMetric * iThreadsLeft ), 1 );
    if ( tSD.m_iThreadCap > 1 ) iThreads = Min ( iThreads, tSD.m_iThreadCap );
}
```

**对一个封顶不为 1 的索引**：**先断言权重非负**、**再算 `权重 / 总权重 * 剩下的条数`（浮点）、四舍五入成整数、与 1 取大**——**最后若它封顶大于 1，再与那个封顶取小。**

**那条 `assert(tSD.m_iMetric>=0)`**——**于是权重为负是「不该发生」的。** **而 `iTotalMetric` 是个 `int64_t`、`float(...)` 那次转换把精度变成了浮点。**

**「`Max(..., 1)`」**——**四舍五入可能得 0**——**于是每个索引在这一轮至少拿 1（除封顶为一的、它们跳过这轮）。**

<figure class="wiki-viz" data-viz="manticore-f34-distribute-threads" data-kind="flow-chart" data-title="把线程数按负载摊到各索引"></figure>

<figure class="wiki-viz" data-viz="manticore-f34-merge-child-rules" data-kind="matrix-grid" data-title="合并一个子上下文：搬排序器、并元数据"></figure>

### 第三步：封顶为负的另算

```
int iCappedThreads=0, iNonCappedThreads=0;
ARRAY_FOREACH (i, dSplitData) if ( dSplitData[i].m_iThreadCap>=1 ) iCappedThreads += dThreads[i]; else iNonCappedThreads += dThreads[i];
iThreadsLeft = Max ( iConcurrency - iCappedThreads, 0 );
ARRAY_FOREACH (i, dSplitData) if ( dSplitData[i].m_iThreadCap<1 ) dThreads[i] = Max ( (int)round ( iThreadsLeft * dThreads[i]/iNonCappedThreads ), 1 );
```

**先把已经分出去的条数按「封顶是否大于等于 1」分成两组累加**：**`iCappedThreads`** 是「有封顶的那组拿走的」、**`iNonCappedThreads`** 是「没封顶（封顶小于 1、即负或零）的这组拿走的」。

**然后 `iConcurrency - iCappedThreads` 再与 0 取大**——**注释说「可能因四舍五入变成负」。** **于是那个 Max 是兜底。**

**最后只对「封顶小于 1」的那组重算**：**`剩余的 * 这个索引上一轮拿到的 / 那组的总数`、四舍五入、与 1 取大。** **这条把这一轮给它们的条数当成「新的权重」。**

**注意那个除法 `dThreads[i] / iNonCappedThreads`**——**若那一组的总数为零、这是除零。** **本页只指出它、不推断会不会发生。**

### `CalcMaxThreadsPerIndex`

```
return iNumIndexes < iConcurrency ? ( iConcurrency - iNumIndexes ) + 1 : 1;
```
**若索引数少于并发数 → 并发减索引数、再加一；否则为一。** **于是「索引多了就每个一条。**

**这个公式与 `DistributeThreadsOverIndexes` 的「第一轮各给一条」对得上**——**它算的就是「每个索引最多能有多少线程」。**

### `DiskChunkSearcherCtx_t` 的两个成员都是引用

```
DiskChunkSearcherCtx_t::DiskChunkSearcherCtx_t ( Sorters_t & dSorters, CSphQueryResultMeta & tMeta )
    : m_dSorters ( dSorters ), m_tMeta ( tMeta ) {}
```

**一个排序器数组、一个元数据**——**都按引用存。** **于是这个上下文不拥有它们、只是「指着」。**

### `MergeChild`：搬排序器、并元数据

**三件**：

| 做什么 | 怎么做 |
|---|---|
| 搬排序器 | 对每个 `i`：若子上下文那个槽非空、`tChild.m_dSorters[i]->MoveTo(m_dSorters[i], false)` |
| 并词统计 | `m_tMeta.MergeWordStats(tChildRes)` |
| 别的 | 错误、警告、profile、精确度标记、迭代器统计 |

**那个 `MoveTo(..., false)`**——**「搬」而不是「拷」**——**于是子上下文的比例排器被移走。**

**元数据里几条并列**：**错误若子非空就覆盖**；**警告若子非空就覆盖**；**profile 若子有就 `AddMetric`**；**`m_bTotalMatchesApprox` 用「或」并起来**；**迭代器统计用 `Merge` 并按。** **于是 `m_tMeta` 是「把子的合并进父的」。**

### `IsClonable`

**「排序器数组里每一个都 `CanBeCloned()`」**——**那个 `all_of`。** **于是只要有一个不能克隆、整个上下文就不能克隆。**

### `DiskChunkSearcherCloneCtx_t`

**一个「克隆出来的拷贝」**——**构造时对每个排序器调 `Clone()`、若父有 profile 就新建一个；析构时 `SafeDelete` 每个排序器、删那个 profile；有一个转换运算符把它变回 `DiskChunkSearcherCtx_t`。**

**为什么析构要删排序器**：**因为构造时是「克隆」出来的新对象**——**于是这个上下文自己拥有它们。** **而 `DiskChunkSearcherCtx_t` 是「引用」、不拥有。** **两个类型一个借用、一个拥有——**注释与代码都表明这一点。


把这两层放在一起看，这一页的主题是**「把多份结果并成一份」**：并线程、并排序器。

**那个 `DiskChunkSearcherCtx_t::MergeChild` 收的 `tChild` 是**按值**的。**

**那个 `tChild` 在 `MergeChild` 里是 `const` 方法收的**——**于是 `MergeChild` 不改父对象之外的东西。**
## 数据结构长什么样

### `SplitData_t` 的两个字段

**按代码，它至少有 `m_iMetric` 与 `m_iThreadCap`**——**权重与线程上限。** **本页只按这两处的用法确认。**

**`m_iThreadCap == 1` 表示「封死一条」**、**`> 1` 表示有上限**、**`< 1`（负或零）表示没封。** **三种语义靠数的大小区分。**

### 那条 `IntVec_t & dThreads` 是出参

**它被 `Resize` 到与 `dSplitData` 同长**——**于是「每个索引一个数」。** **调用方传一个空的、函数填上。**

### 元数据的那些字段名

| 字段 | 用法 |
|---|---|
| `m_sError` | 错误串、非空就覆盖 |
| `m_sWarning` | 警告串、非空就覆盖 |
| `m_pProfile` | 性能剖析、存在就合并 |
| `m_bTotalMatchesApprox` | 近似标记、用「或」 |
| `m_tIteratorStats` | 迭代器统计、用 Merge |

**五条里两条是「覆盖」、一条是「合并」、一条是「或」。** **于是「合并」对不同字段是不同语义。**


### `SplitData_t` 的三个「封顶」区间

**`==1` 封死一条、`>1` 有上限、`<1` 无封顶。** **而「<1」里零与负数被同样对待**——**于是「没给上限」与「给了零」在第二、三轮里同形。**

### `CSphQueryResultMeta` 的那些字段

**`m_sError` 与 `m_sWarning` 是字符串、`m_pProfile` 是指针、`m_tIteratorStats` 是一个带 `Merge` 方法的对象。** **本页按用法逐条列出，未展开它们各自的定义。**

### 那个 `DiskChunkSearcherCloneCtx_t` 的层次

**它内部又是同一对：`m_dSorters` 与 `m_tMeta`。** **于是「借用版」与「拥有版」是同一个形状、只是所有权不同。**

**一段引用、一段拷贝。**

**一个出参向量、两个结构。**

**一个借用版、一个拥有版：前者两个成员是指针或引用、后者两个成员是它自己造出来的副本。**

### 第三个结构：那个「出参」

**`IntVec_t & dThreads` 是 `DistributeThreadsOverIndexes` 的第一个参数、由调用方给。** **本页只说它被 `Resize` 与 `Fill` 改过——**它是「一个数一个索引」。**

### 还有两样：`dSplitData` 与 `iConcurrency`

**前者是一个 `CSphVector<SplitData_t>`（每个索引一份数据）、后者是那个总线程数。** **两者都是输入、不改，前者按索引一项，后者是一条整数。**

### 那个 `Sorters_t`

**按用法，它是一个「排序器指针的数组」**——**于是 `m_dSorters[i]` 可能是空的、要判。**

### 三层嵌套的「引用」与「拥有」

**`DiskChunkSearcherCtx_t` 借 `dSorters` 与 `tMeta`；`DiskChunkSearcherCloneCtx_t` 造它们。** **两种形状叠起来、才把「借用」与「拥有」分开；正文与代码里都得按这个区分看。**

### 一个「各索引同长」的不变量

**线程数组的长度与索引数据数组的长度相同**——**于是「第几个索引拿几条」靠下标对上。** **这条让「对每个索引循环」与「对每个线程数循环」是同一个 `ARRAY_FOREACH`。**

### 那个 `CSphQueryResultMeta` 的规模

**它是「一次查询的全部元信息」**——**本页只列了被 `MergeChild` 用到的五样，其余没看。** **于是这一节不是它的完整字段表。**
## 怎么实现的

### 那个 `float(tSD.m_iMetric)` 的精度

**权重与大总数都被转成浮点做那个比例**——**于是「很大且相近的两个权重」可能在这里差不出比例。** **本页只指出类型、不说情形。**

### 那个 `count_of` 数的是「封顶为一」

**注释说「忽略封顶为一的索引、它们不会拿到超过一条线程」**——**这与代码一致：`iThreadsUsed` 就是它们已拿走的那几条。**

### `MoveTo` 的第二个参数是 `false`

**本页只见这一处调用、那个 `false` 是什么含义看不到**——**只按「搬」这个动作说。**


**`chunksearchctx.cpp` 那两个类型：一个只存引用、一个存副本。**

**那个 `IsClonable` 是个 `const` 方法**——**于是可以在常上下文上调它。**

**`chunksearchctx.cpp` 里那个 `IsClonable` 的 lambda 收的是 `const ISphMatchSorter *p`**——**于是不修改排序器。**
## 一次操作里数据怎么变

**两个索引、并发 8、权重 1 与 3、封顶分别 0（无封顶）与 4**：

第一轮：各 1 → `[1, 1]`。总权重 = 4。封顶为一的：无（0 与 4 都不是 1）→ `iThreadsUsed = 0`。
第二轮：`iThreadsLeft = 8`。索引 0：`1/4*8 = 2` → `Max(2,1)=2`、封顶 0（不大于 1）→ 留 2。索引 1：`3/4*8 = 6` → `Max(6,1)=6` → 封顶 4 → 取小得 4。→ `[2, 4]`。
第三轮：`iCappedThreads`（封顶≥1）= 索引 1 的 4；`iNonCappedThreads` = 索引 0 的 2。`iThreadsLeft = Max(8-4, 0) = 4`。索引 0：`4 * 2 / 2 = 4` → `Max(4,1)=4`。**最终 `[4, 4]`。**

**一个索引、并发 4、权重 1、封顶 2**：第一轮 1；第二轮 `1/1*4=4` → 封顶 2 → 得 2。**最终得 2、不是 4。**


第六条是「一个查询只有一个索引、并发 4」：**第二轮算出一个数、封顶可能压它**——**于是「一个索引也未必拿到全部并发」。**

第七条是「两个权重为零的索引、并发 4」：**总权重为零**——**于是那个除法会是什么样，本页不展开。**

第八条是「`MergeChild` 的子排序器为空」：**那个 `if (tChild.m_dSorters[i])` 跳过它**——**于是空槽不搬。**

第九条是「子上下文的错误串为空」：**不覆盖父的那个**——**于是「父已经有错」时保留父的。**

第十条是「子有 profile、父也有」：**`AddMetric` 把子的并进去**——**于是两份剖析合在一起。**

第十一条是「`m_bTotalMatchesApprox` 子是真、父是假」：**用「或」→ 父变真**——**于是只要有一个子近似、整体就近似。**

第十二条是「子警告非空」：**覆盖父的警告**——**于是「最后一个非空的子警告」留下。**

第十三条是「一个 `DiskChunkSearcherCloneCtx_t` 被销毁」：**析构删掉每个排序器与那个 profile**——**于是它拥有的东西全被释放。**

第十四条是「克隆上下文被转回借用版」：**那个转换运算符返回一个 `DiskChunkSearcherCtx_t`**——**于是能当普通上下文用。**

第十五条是「迭代器统计的两份被 `Merge`」：**得到一份合并后的统计**——**于是两份子上下文的统计并到父的那一份里。**

第十六条是「一个封顶为 1 的索引、前三轮都不动它」：**它一直是 1**——**于是「封顶为一」这一档始终是那一条。**

第十七条是「`CalcMaxThreadsPerIndex(4, 2)`」：**4-2+1 = 3**——**于是「两个索引、四并发，每个最多三条」。**

第十八条是「`IsClonable` 在一个有空排序器槽的上下文上」」：**那个 lambda 对空指针会怎样，本页不推断。**

第十九条是「两个索引的权重分别为 1 与 3、并发 8、封顶分别 0 与 4」：**这是「一次操作里数据怎么变」里给的那一段**——**最终 `[4, 4]`、恰好等于并发。**
## 关键取舍

- **先各给一条。** 每个索引总有线程；代价是「只有一两个索引时」那几条是浪费的。
- **按权重比例分。** 负载与资源成正比；代价是一次浮点比例。
- **四舍五入。** 大概对；代价是总数未必正好。
- **每轮都与一取大。** 不会分到零；代价是总和可能超。
- **封顶为一的跳过第二轮。** 省事；代价是它们完全拿不到多出来的。
- **封顶为负的另算一轮。** 给它们「第二次机会」；代价是复杂度与那个除零可能。
- **剩余条数与零取大。** 防负；代价是「夹零之后总和不守恒」。
- **上下文的两个成员按引用。** 「借用」；代价是它的生命周期要由调用方保证。
- **克隆上下文自己拥有排序器。** 析构时删；代价是「借用」与「拥有」两套要分清。
- **`IsClonable` 要求全部可克隆。** 简单；代价是一个不行就全不行。


十条取舍的共同背景是**这一页两个文件都在「把多块结果并成一块」这条线上**。
## 边界与常见误解

- **封顶为一的索引只拿一条线程。** 第二轮跳过它们。
- **每一轮都与一取大。** 不会分到零。
- **剩余条数与零取大。** 注释说前面可能因四舍五入变负。
- **第三轮只对「封顶小于一（负或零）」的索引重算。** 有封顶的不动。
- **那个除法可能除零。** 那一组总数若为零。
- **`DiskChunkSearcherCtx_t` 的成员是引用。** 不拥有排序器。
- **克隆上下文才拥有排序器、析构时删它们。** 两套类型不同。
- **`IsClonable` 要每个排序器都能克隆。** 一个不行就整体不行。

- **一个索引也未必拿到全部并发。** 封顶会压它。
- **子排序器为空时跳过。** 不搬空槽。
- **子的错误为空就不动父的。** 只有非空才覆盖。
- **近似标记用「或」。** 有一个子近似、整体近似。
- **子警告非空时覆盖父的。** 最后那个留下。
- **克隆上下文的析构删排序器与 profile。** 它拥有它们。
- **迭代器统计是 `Merge` 不是覆盖。** 两份并成一份。
- **封顶为一的索引三轮都停在 1。** 没有被重新算。
- **那个出参向量由调用方给。** 函数只改它的长度与内容。
- **`CalcMaxThreadsPerIndex(4,2)` 得 3。** 不是 2。
## 源码落点

- [`DistributeThreadsOverIndexes` 开头的那几步](/D:/opensource-repos/search/manticoresearch/src/pseudosharding.cpp#L21-L30)：`Resize`、`Fill(1)`、`iTotalMetric` 的 `int64_t`、`count_of( m_iThreadCap==1 )`、`iThreadsUsed`。
- [第二轮：按权重比例、四舍五入、与一取大、与封顶取小](/D:/opensource-repos/search/manticoresearch/src/pseudosharding.cpp#L32-L46)：`assert(tSD.m_iMetric>=0)`、`float(tSD.m_iMetric)/iTotalMetric*iThreadsLeft`、`Max(...,1)`、`Min(iThreads,tSD.m_iThreadCap)`。
- [第三轮：封顶为负的另算](/D:/opensource-repos/search/manticoresearch/src/pseudosharding.cpp#L48-L60)：`iCappedThreads`/`iNonCappedThreads`、`Max(iConcurrency-iCappedThreads,0)`、`iThreadsLeft*dThreads[i]/iNonCappedThreads`。
- [`CalcMaxThreadsPerIndex` 那个单行公式](/D:/opensource-repos/search/manticoresearch/src/pseudosharding.cpp#L63-L66)：`iNumIndexes<iConcurrency ? (iConcurrency-iNumIndexes)+1 : 1`。
- [`DiskChunkSearcherCtx_t` 的两个引用成员](/D:/opensource-repos/search/manticoresearch/src/chunksearchctx.cpp#L22-L25)：`m_dSorters(dSorters)`、`m_tMeta(tMeta)`。
- [`MergeChild` 搬排序器与并元数据](/D:/opensource-repos/search/manticoresearch/src/chunksearchctx.cpp#L28-L52)：`MoveTo(m_dSorters[i], false)`、`MergeWordStats`、`m_sError`/`m_sWarning` 的覆盖、`m_pProfile->AddMetric`、`m_bTotalMatchesApprox |=`、`m_tIteratorStats.Merge`。
- [`IsClonable` 的 `all_of`](/D:/opensource-repos/search/manticoresearch/src/chunksearchctx.cpp#L55-L58)：`m_dSorters.all_of([](const ISphMatchSorter *p){ return p->CanBeCloned(); })`。
- [`DiskChunkSearcherCloneCtx_t` 的构造、析构与转换](/D:/opensource-repos/search/manticoresearch/src/chunksearchctx.cpp#L62-L77)：`Clone()`、`new QueryProfile_c`、析构里的 `SafeDelete`、`operator DiskChunkSearcherCtx_t()`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/pseudosharding.cpp` 与 `src/chunksearchctx.cpp`，本页所有符号的出处。
- [`std::round` 参考](https://en.cppreference.com/w/cpp/numeric/math/round)：本页只用它确认「四舍五入到整数、可能把小数进上去」这条语义。

## 与主核 / AI 的关系

这一页有两处「多块结果往一块并」的做法：线程分配按权重比例、每轮兜底为一、还把封顶为负的那些再算一轮；上下文合并把排序器搬过来、元数据按不同语义并。需要记住的三条边界是——剩余条数是夹到零之后再做第三轮、克隆上下文（拥有排序器、析构时删）与借用上下文（引用成员）是两种类型、以及 `IsClonable` 要求每个排序器都能克隆。把第一条当成「总数一定守恒」，会在权重与封顶不匹配时发现分出去的线程比并发数还多。
