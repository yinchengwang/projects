---
project: manticoresearch
feature: zone-field-limit
title: zone 与字段限定：查询节点上的 zone 列表、ranker 的 span 命中判定与 ZONESPAN 约束
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxint.h
    symbols: [ZoneHits_t, SphZoneHit_e, ISphZoneCheck, ExtHit_t, ExtDoc_t, MAGIC_CODE_ZONE]
  - path: src/sphinxquery/sphinxquery.h
    symbols: [XQLimitSpec_t, m_dZones, m_bZoneSpan]
  - path: src/sphinxquery/sphinxquery.cpp
    symbols: [SetZoneSpec, Hash]
  - path: src/sphinxsearch.cpp
    symbols: [ExtRanker_c, ZoneInfo_t, ZoneCacheFind, IsInZone, ZoneVVector_t, RankerSettings_t]
  - path: src/searchnode.cpp
    symbols: [TermAcceptor_T, IsAcceptableHit, m_pZoneChecker, m_dZones]
  - path: src/stripper/html_stripper.cpp
    symbols: [SetZones]
---

# zone 与字段限定：查询节点上的 zone 列表、ranker 的 span 命中判定与 ZONESPAN 约束

## 先讲个场景

一篇文档有 `title` 和 `body` 两段，都用 HTML 标签 `<h1>` 和 `<div class="body">` 标了出来。用户搜 `database`，如果他写的是「只要标题里出现过 database 就行」，引擎必须知道哪些命中位置落在标题这段里、哪些落在正文里。这就是 zone 的用处：**在建索引阶段，HTML 剥离器把 zone 边界写成特殊的 `MAGIC_CODE_ZONE` 标记随词一起存进索引；在查询阶段，`ZONE:(h1)` 或 `ZONESPAN:(h1)` 把词节点限定到某个 zone，ranker 为每个 zone 单独维护一份「span 起点/终点」列表，再逐个判定命中是否落在其中。** 常见的误解是把这件事当成「给标题加权」——其实 zone 是一个**命中小心判定**机制（词必须出现在指定区域才算命中），而「标题命中排得更靠前」是由字段权重 `m_dFieldWeights` 另行负责的。这一页先把这两件事分开，再讲清 zone 列表怎样从查询树走到 ranker、span 表怎样按 RowID 惰性缓存、以及 `ZONESPAN` 为什么要求起止标记落在同一个 span 内。先立一个源码事实：**`IsInZone` 不是遍历所有命中去比对 zone 名，而是把 zone 当作一对伪词查询（`<MAGIC_CODE_ZONE>zone` 与 `<MAGIC_CODE_ZONE>/zone`）取回 span，再对每条命中做二分加区间检查。**

## 一句话职责

`XQLimitSpec_t` 在每个查询节点上记录 zone 索引列表 `m_dZones` 与 `m_bZoneSpan`；`ExtRanker_c` 把 zone 转成一对起止词的命中流，按文档惰性缓存成 `ZoneHits_t` 的 `m_dStarts`/`m_dEnds`；`TermAcceptor_T<TERM_POS_ZONES>::IsAcceptableHit` 在词层调用 `ISphZoneCheck 的 IsInZone`，只让落在指定 zone 里的命中进入打分。

## 机制是什么

### zone 是索引里的标记，不是查询时现算的字段

zone 的来源在索引侧。`CSphHTMLStripper::SetZones` 接收一个 zone 名列表（例如 `h1,body`），告诉剥离器哪些 HTML 标签要产出 zone 边界。真正写索引时，遇到 zone 起止就往词流里插入 `MAGIC_CODE_ZONE` 标记（`src/sphinxint.h` 里定义为 `'\x04'`），后跟零结尾的 zone 名；结束标记写成 `MAGIC_CODE_ZONE` 加 `/` 加 zone 名（ranker 构造伪词查询时正是用 `SetSprintf("%c%s", MAGIC_CODE_ZONE, ...)` 与 `SetSprintf("%c/%s", MAGIC_CODE_ZONE, ...)` 两种形态）。**因此 zone 信息是和词一起按位置存进倒排里的**——查询时不需要回原文重新解析 HTML，只要把这对标记词查出来即可。

### 查询侧的 zone 列表挂在节点限制上

查询解析把 `ZONE:(h1)` 翻译成一个 zone 索引，存进 `XQQuery_t 的 m_dZones`（一个字符串向量），并写到对应 `XQNode_t` 的 `XQLimitSpec_t`。`XQLimitSpec_t` 只有五个字段：`m_bFieldSpec`、`m_dFieldMask`、`m_iFieldMaxPos`、`m_dZones`（zone 索引列表）和 `m_bZoneSpan`。`GetZoneIndex` 负责「找不到就追加」：线性扫 `m_dZones`，名字相同返回已有下标，否则 `Add` 后返回新下标——**zone 列表是全查询共用的，节点里只存下标**。复制节点时 `SetZoneSpec` 把列表与 span 标志一起带上；`XQLimitSpec_t::Hash` 把 zone 列表的字节也喂进 FNV，保证带不同 zone 限制的子树哈希不同，不会被误合并。

<figure class="wiki-viz" data-viz="manticoresearch-zone-hits-layout" data-kind="struct-layout" data-title="ZoneHits_t 与 SphZoneHit_e 的字段布局" data-steps="4"></figure>

### ranker 把 zone 变成两条伪词命中流

`ExtRanker_c` 同时实现 `ISphRanker` 与 `ISphZoneCheck`。构造时它遍历 `tXQ.m_dZones`，为每个 zone 造两个 `ExtNode_i`：一个查开始标记词，一个查结束标记词；并给每个 zone 备好 `m_dZoneStartTerm`、`m_dZoneEndTerm`、`m_dZoneStart`、`m_dZoneEnd`、`m_dZoneMax`、`m_dZoneMin` 六组状态（都按 zone 数 `Resize`）。`m_pZoneChecker = this` 把 zone 检查器指向 ranker 自己，随后 `TermAcceptor_T` 从 `tSetup.m_pZoneChecker` 拿到它。**这一步把「zone 判定」插在打分之前**：词节点先经 `IsAcceptableHit` 过滤，未命中 zone 的命中根本不会进入后续打分。

### IsInZone 的两条路径：快路径与惰性缓存路径

`IsInZone(iZone, pHit, pLastSpan)` 先走快路径 `ZoneCacheFind`：若该 zone 的 `ZoneInfo_t` 数组为空返回 `SPH_ZONE_NO_DOCUMENT`；否则按 `pHit->m_tRowID` 二分找 `ZoneInfo_t`，找到后用 `FindSpan` 在 `m_dStarts` 里定位 span，命中位置落在 `m_dEnds[iSpan]` 之内返回 `SPH_ZONE_FOUND`，否则 `SPH_ZONE_NO_SPAN`。快路径没命中且当前 RowID 已经小于 `m_dZoneMax[iZone]` 时直接判 `SPH_ZONE_NO_DOCUMENT`。否则走长路径：从 `m_dZoneStart`/`m_dZoneEnd` 指向的当前块继续往下读，把开始/结束标记的命中按 RowID 配对，用一组 `begin/inspan/outspan/finish` 状态机把它们收敛成 `(start, end)` 区间，写进 `ZoneHits_t`，再回过头重跑一次 `ZoneCacheFind`。注释明确说这是「because we might be queried out of order」——**查询命中未必按 RowID 有序到达，所以 span 表按需要惰性向前缓存，不能假定一次扫描就够**。

### ZONE 与 ZONESPAN 的差别

`m_bZoneSpan` 决定语义。普通 `ZONE` 只要求命中位置落在 zone 的某个 span 内；`ZONESPAN` 额外要求开始与结束标记属于**同一个** span。在收集 zonespanlist 的代码里，对每个 zone 分别取 `pLastSpan`，两次 `IsInZone` 都返回 `SPH_ZONE_FOUND` 且 `iSpan1 == iSpan2` 才算合格，然后把 zone 下标与 span 下标成对写进 `m_dZonespans`。这解释了为什么 `ZONESPAN:(h1) "aaa bbb"` 要求两个词都在同一个 `<h1>` 里，而不是一个在第一个 `<h1>`、一个在第二个。

## 数据结构长什么样

### ZoneHits_t：一对平行的位置数组

`ZoneHits_t`（`src/sphinxint.h`）只有两个字段：`CSphVector<Hitpos_t> m_dStarts` 与 `CSphVector<Hitpos_t> m_dEnds`。它不存 zone 名，也不存文档号——这两样由外层携带。每个 span 占两个数组里相同下标的一对位置。开始/结束标记成对出现，`ZoneHits_t` 保持 `m_dStarts.GetLength() == m_dEnds.GetLength()` 的不变量（代码里用 `assert` 守着）。`ZoneInfo_t`（`src/sphinxsearch.cpp`）把 RowID 与 `ZoneHits_t*` 绑在一起：`RowID_t m_tRowID` 加 `ZoneHits_t* m_pHits`，并按 `m_tRowID` 定义了比较运算符，方便在 `ZoneVVector_t`（`CSphFixedVector<CSphVector<ZoneInfo_t>>`，外层下标就是 zone 索引）里二分。

### SphZoneHit_e 三态：区分「没这个文档」与「有文档但不在 span 里」

`SphZoneHit_e` 是三值枚举：`SPH_ZONE_FOUND`、`SPH_ZONE_NO_SPAN`、`SPH_ZONE_NO_DOCUMENT`。三态不是冗余——`TermAcceptor_T` 对它们区别处理：`FOUND` 立即接受该命中；`NO_DOCUMENT` 说明「这篇文档根本没有这个 zone」，于是把该 zone 从待检列表里换出（`Swap(m_dZones[i], m_dZones[m_iCheckFrom])` 并 `m_iCheckFrom++`），后续命中不再重复查它；`NO_SPAN` 则是「有 zone，但这个命中位置不在 span 里」，只跳过这条命中，zone 仍留在列表里。**这个交换技巧让每个文档的 zone 检查次数随实际存在的 zone 数收敛，而不是随 zone 列表长度线性增长。**

### ExtHit_t 的字段：命中里本来就带位置

`ExtHit_t` 有 `m_tRowID`、`m_uHitpos`、`m_uQuerypos`、`m_uNodepos`、`m_uSpanlen`、`m_uMatchlen`、`m_uWeight`、`m_uQposMask`。zone 判定主要用 `m_tRowID`（定位文档）与 `m_uHitpos`（定位词在文档里的位置）；`ZoneCacheFind` 里先 `HITMAN::GetPosWithField(pHit->m_uHitpos)` 取带字段的位置，再拿它去 `FindSpan`。**zone 信息不需要往 `ExtHit_t` 里加字段**——标记词本身就已经在倒排里，span 是从标记词的命中流还原出来的。

<figure class="wiki-viz" data-viz="manticoresearch-zone-hit-matrix" data-kind="matrix-grid" data-title="词 × zone 的命中矩阵与三态判定" data-steps="4"></figure>

### 状态数组：每个 zone 六个游标

ranker 为每个 zone 维护 `m_dZoneStart[iZone]`、`m_dZoneEnd[iZone]`（当前读取块里的位置）、`m_dZoneStartTerm[iZone]`、`m_dZoneEndTerm[iZone]`（起止词的查询节点）、`m_dZoneMax[iZone]`（已缓存到的最大 RowID）与 `m_dZoneMin[iZone]`。构造时 `m_dZoneMax` 填 0、`m_dZoneMin` 填 `INVALID_ROWID`。`m_dZoneInfo` 按 zone 重置成空。这些数组一起构成「zone span 的惰性缓存游标」：**读过的区间留在缓存里，未读的从当前块继续，乱序命中也不会丢 span。**

### m_dZonespans：span 结果的扁平成对数组

当查询需要 zonespanlist（例如表达式里调用 `zonespanlist`，或结果里要回传 span 信息）时，ranker 用 `m_dZonespans` 收集结果。它不是嵌套结构，而是一维 `CSphVector<int>`：按 `(zone 下标, span 下标)` 成对追加，最后一项用 0 收尾，并用 `iLastZoneData` 记录该段的起止偏移，让下游能按段切分。构造期 `Reserve(MAX_BLOCK_DOCS * zone 数)`、`Resize(1)` 先放哨兵。这个布局再次体现 Manticore 的偏好：**热路径上用扁平数组加偏移，而不是为每个文档建小对象**。与 `ZoneHits_t` 的「起点/终点平行数组」放在一起看，两处都在避免指针密集的结构。

### XQQuery_t 的 zone 字符串表与节点下标表是两层

`XQQuery_t 的 m_dZones` 是 `StrVec_t`（字符串向量），存的是 zone 名；`XQLimitSpec_t 的 m_dZones` 是 `CSphVector<int>`，存的是下标。`GetZoneIndex` 是两层之间的桥：查名字返回下标，不存在就追加。这样设计的好处是查询树里每个节点只携带一组整数，复制、哈希与比较都很便宜——`XQLimitSpec_t::Hash` 直接把下标数组的字节喂进 FNV，不需要逐字符串比较；`XQNode_t::SetZoneSpec` 递归下发时也只复制整数向量。**zone 名的解析只在解析期发生一次，执行期只跟整数打交道。**

## 怎么实现的

### 第一步：解析期记录 zone 索引

`XQParser_t` 遇到 `ZONE:` / `ZONESPAN:` 前缀时，把 zone 名交给 `GetZoneIndex` 换成下标，写进 `XQQuery_t 的 m_dZones`，同时在词节点的 `XQLimitSpec_t` 上调 `SetZoneSpec(dZones, bZoneSpan)`。`SetZoneSpec`（`src/sphinxquery/sphinxquery.cpp`）只是把向量和布尔标志分别赋给 `m_dZones` 与 `m_bZoneSpan`。非词干的 `XQNode_t::SetZoneSpec` 还会递归推给所有子节点——**父节点上的 zone 限制会下发到整棵子树**，这正是 `ZONE:(h1) aaa bbb` 能同时约束两个词的原因。节点哈希 `XQLimitSpec_t::Hash` 把 zone 字节也并入 FNV，带不同 zone 限制的节点不会被当成同一子树去重。

### 第二步：ranker 构造期造两条伪词查询

`ExtRanker_c` 构造时 `m_dZones = tXQ.m_dZones`，按长度 `Resize` 六组状态数组，`m_dZoneMax` 填 0、`m_dZoneMin` 填 `INVALID_ROWID`。随后每个 zone 造两个 `ExtNode_i`：开始词用 `MAGIC_CODE_ZONE` 加 zone 名，结束词用 `MAGIC_CODE_ZONE` 加斜杠加 zone 名；两者都 `SetCollectHits()`，指针当前位置置空。若索引用的不是 word 词典，还会先 `Clone` 一份词典给这两个伪词查询用——**zone 标记词带 magic 前缀，普通 CRC 词典会把它折叠掉，所以需要 word 词典语义**。这一步把 zone 限定从「查询树上的注解」变成「两条真实存在的倒排查询」。

### 第三步：词节点接受命中时查 zone

`TermAcceptor_T<TERM_POS_ZONES>` 的构造函数接住 `tSetup.m_pZoneChecker` 与 `pNode->m_dSpec.m_dZones`。`IsAcceptableHit` 先按 RowID 重置游标（换文档了就从第 0 个 zone 重新查），然后遍历待检 zone：调 `IsInZone(m_dZones[i], pHit, NULL)`，按三态分派。`SPH_ZONE_FOUND` 直接返回 `true`；`SPH_ZONE_NO_DOCUMENT` 把该 zone 与 `m_iCheckFrom` 位置的 zone 交换并把游标前移；其它情况继续下一个 zone。全部不满足返回 `false`——**这条命中被丢弃，不会进入打分与排序**。

### 第四步：快路径的二分与区间检查

`ZoneCacheFind` 是 `IsInZone` 的快路径。它先查 `dZones[iZone]` 是否为空；空则 `SPH_ZONE_NO_DOCUMENT`。否则按 `pHit->m_tRowID` 在 `CSphVector<ZoneInfo_t>` 里 `BinarySearch`，找到 `ZoneInfo_t` 就取 `uPosWithField = HITMAN::GetPosWithField(pHit->m_uHitpos)`，在 `m_pHits->m_dStarts` 里 `FindSpan` 定位区间；`iSpan < 0` 或位置超过 `m_dEnds[iSpan]` 都返回 `SPH_ZONE_NO_SPAN`；否则可选地把 span 下标写回 `pLastSpan` 并返回 `SPH_ZONE_FOUND`。调用者传入 `pLastSpan` 只为 `ZONESPAN` 服务，普通 zone 查询传 `NULL`。

### 第五步：长路径按 RowID 惰性缓存 span

快路径没找到、且当前 RowID 不小于已缓存上界时，`IsInZone` 走长路径。它从 `m_dZoneStart[iZone]` / `m_dZoneEnd[iZone]` 继续读块，必要时 `GetDocsChunk()` 取新块；跳过已经缓存过的 RowID，把开始与结束标记的游标对齐到同一文档；然后用 `dCache[MAX_BLOCK_DOCS]` 收集对齐的文档号，调 `GetHits(dCache)` 取两边的命中，按 `begin/inspan/outspan/finish` 状态机把它们收敛成若干 `(start, end)` 对，写进对应 `ZoneInfo_t` 的 `ZoneHits_t`。注释里特意记了两处兼容：「`<b>...<b>..<b>..</b>` 忽略内部的 `<b>`」与「`</b>...</b>..</b>` 忽略内部的 `</b>`」——**嵌套的同名标记被状态机折叠成最外层一个 span**。缓存完把 `m_dZoneMax[iZone]` 推进到 `tCurRowID + 1`，最后重跑 `ZoneCacheFind`。

### 第六步：ZONESPAN 的同 span 约束

收集 zonespanlist 的路径里，对每个 zone 分别用同一命中调两次 `IsInZone(i, pHit1, &iSpan1)` 与 `IsInZone(i, pHit2, &iSpan2)`，只有两次都 `SPH_ZONE_FOUND` 且区间下标相等时，才把 `(zone 下标, span 下标)` 成对追加进 `m_dZonespans`。这是 `ZONESPAN` 与 `ZONE` 的唯一实质差别：**前者多了一层「起止标记属于同一区间」的判断，后者只关心是否落在区间里**。

### 第七步：字段权重是另一条线

<figure class="wiki-viz" data-viz="manticoresearch-zone-onoff-diff" data-kind="state-diff" data-title="同一查询在 zone 开关前后的结果变化"></figure>

`CSphQuery 的 m_dFieldWeights`（`src/sphinx.h`）存每个字段的名字与权重，影响的是相关度打分，不是命中过滤。zone 的 `m_dZones` 与字段权重在数据结构上完全分离：前者在 `XQLimitSpec_t` 里、后者在查询请求里。**「标题命中排得更靠前」通常是「字段权重」或「`ZONE:(h1)` 让非标题命中被过滤掉」两种手段之一，而不是 zone 本身给分**。把这条分清，才能解释为什么只加 `ZONE:(h1)` 时结果集会变小而不是原地重排。

## 一次操作里数据怎么变

以索引里一篇文档 `title=<h1>database systems</h1>`、`body=<div class="body">a database book</div>`，查询 `ZONE:(h1) database` 为例：

1. **建索引**：HTML 剥离器遇到 `<h1>` 与 `</h1>` 写出 `MAGIC_CODE_ZONE` 加 `h1` 和加 `/h1` 两个标记词，`database` 词项的位置分别落在 title 与 body 两段。
2. **解析**：`ZONE:(h1)` 经 `GetZoneIndex` 得到 zone 下标 0，写进 `m_dZones`；词节点的 `XQLimitSpec_t` 记下 `m_dZones=[0]`、`m_bZoneSpan=false`。
3. **ranker 构造**：`ExtRanker_c` 为 zone 0 造两条伪词查询，分别查 `\x04h1` 与 `\x04/h1` 的位置；`m_dZoneInfo[0]` 初始为空。
4. **词命中受理**：第一条命中（位置在 body）进入 `TermAcceptor_T`，`IsInZone(0, hit, NULL)` 走长路径读出 title 的 span `[2,4]`，位置落在 span 外返回 `SPH_ZONE_NO_SPAN`，命中被丢弃。
5. **第二条命中**：位置在 title 的 span `[2,4]` 内，`ZoneCacheFind` 快路径二分命中，返回 `SPH_ZONE_FOUND`，命中被接受并进入打分。
6. **收尾**：`ISphZoneCheck` 的状态留在 ranker 内，供同一批命中的后续词复用；若查询带 `ZONESPAN`，还会额外比较 `iSpan1 == iSpan2`。

这里最容易混淆的是「改了什么」与「没改什么」。六步里真正被写入的只有一个地方——ranker 内部的 `m_dZoneInfo[z]` 缓存（新增或更新若干 `ZoneInfo_t`，每个带一组 span 起止位置）以及六个游标的推进；查询树 `XQNode_t` 在解析后就不变了，倒排索引与 `ExtHit_t` 命中流也只读不改。**zone 限定不是一次「改写结果集」的操作，而是一次「在命中流上做过滤、在 ranker 里攒缓存」的操作**：不命中 zone 的词只是被 `IsAcceptableHit` 返回 false 丢弃，命中流本身原封不动地继续往后流。

把换文档的情形单独看一遍也很重要。`m_tLastZoneRowID` 记录上次检查的 RowID，一旦 `pHit->m_tRowID` 变了，`m_iCheckFrom` 就归零——因为上一文档里被换出的「不存在 zone」对当前文档不一定成立。于是新文档的第一个命中会重新从第 0 个 zone 查起，必要时触发 `IsInZone` 的长路径，把这篇文档的 span 补进缓存。**这套「按文档重置 + 按命中推进」的节奏，是三态返回值能正确工作的前提**：如果忘了在换文档时归零，被换出的 zone 会在后续文档里被永久跳过，造成漏召回。

把两条线并排看会更清楚：字段限定线是「字段掩码 → doclist 的 field mask → 命中过滤」，zone 线是「zone 名 → zone 下标 → 伪词查询 → span 还原 → IsInZone 三态 → 命中过滤」。两者都发生在打分之前，但用的是完全不同的数据结构：前者靠位掩码，后者靠 `ZoneHits_t` 的起止位置对。**不要因为都叫「限定」就把它们当成一套机制。**

## 关键取舍

**惰性缓存 vs 预加载全部 span。** `IsInZone` 只在命中落到未缓存区间时才向前读块，代价是乱序命中会多次触发长路径；收益是不用为整张表的所有 zone span 建索引，查询只关心实际命中的那些文档。

**三态返回值 vs 布尔。** `SPH_ZONE_NO_DOCUMENT` 让 `TermAcceptor_T` 把该 zone 从待检列表里换出，代价是多一个枚举与一个交换动作；收益是「这篇文档没有这个 zone」只需判一次，后续命中不再白查。

**mark 词还原 vs 额外位置字段。** zone 用倒排里的 `MAGIC_CODE_ZONE` 标记词还原 span，不往 `ExtHit_t` 加字段，代价是构造期要多造两条伪词查询、读取时要跑状态机；收益是 zone 与词共用同一套倒排编码，不需要新的文件格式。

**ZONE 与 ZONESPAN 共用一套缓存。** 两者都走 `IsInZone`、`ZONESPAN` 只是多比对 span 下标，代价是语义要靠一个布尔标志区分；收益是 span 缓存只有一份实现。

## 边界与常见误解

- **以为 zone 就是给标题加权，其实它是命中过滤**：权重在 `CSphQuery 的 m_dFieldWeights`，zone 只决定命中算不算数；单独加 `ZONE:(h1)` 通常让结果集变小，而不是原地重排。
- **以为 `IsInZone` 遍历所有命中比对 zone 名，其实它把 zone 变成两条伪词查询再二分查 span**：zone 名在建索引时就写进了 `MAGIC_CODE_ZONE` 标记词。
- **以为 zone 判定会拖慢打分，其实它插在打分之前**：未命中 zone 的命中被 `IsAcceptableHit` 丢弃，根本不进 sorter。
- **以为 `ZONE` 与 `ZONESPAN` 是一回事，其实后者要求起止标记落在同一个 span**：靠 `iSpan1 == iSpan2` 判断。
- **以为 span 表一次扫完就全有，其实它按 RowID 惰性向前缓存**：注释明确说查询命中可能乱序到达。
- **以为 `SPH_ZONE_NO_SPAN` 与 `SPH_ZONE_NO_DOCUMENT` 可以合并，其实前者只跳当前命中、后者会把 zone 换出待检列表**。
- **以为 zone 限制只作用在单个词上，其实 `XQNode_t::SetZoneSpec` 会递归下发到整棵子树**。
- **以为 zone 标记能用普通 CRC 词典查，其实带 magic 前缀的标记词需要 word 词典语义，非 word 词典时 ranker 会克隆词典**。
- **以为换文档后 zone 检查游标继续沿用，其实 `m_tLastZoneRowID` 变了就把 `m_iCheckFrom` 归零**：否则被换出的 zone 会在后续文档里被永久跳过而漏召回。
- **以为 zonespanlist 是一棵按文档嵌套的树，其实 `m_dZonespans` 是一维数组按 `(zone, span)` 成对追加并用 0 收尾**。
- **以为 `ZONE:(h1)` 会把正文里的命中「挪」到标题，其实它只是丢弃不在 span 里的命中**：命中流本身不被改写。

## 源码落点

结构与枚举在 `src/sphinxint.h`：`ZoneHits_t`、`SphZoneHit_e`、`ISphZoneCheck`、`ExtHit_t`、`ExtDoc_t`、`MAGIC_CODE_ZONE`。查询侧限制在 `src/sphinxquery/sphinxquery.h` 的 `XQLimitSpec_t`（`m_dZones` / `m_bZoneSpan`）、`src/sphinxquery/sphinxquery.cpp` 的 `SetZoneSpec` / `Hash`、以及 `src/sphinxquery/xqparser.cpp` 的 `GetZoneIndex`。ranker 与 span 缓存在 `src/sphinxsearch.cpp`：`ExtRanker_c`（同时实现 `ISphZoneCheck`）、`ZoneInfo_t`、`ZoneVVector_t`、`ZoneCacheFind`、`IsInZone`、`RankerSettings_t`。词层过滤在 `src/searchnode.cpp` 的 `TermAcceptor_T<TERM_POS_ZONES>::IsAcceptableHit`。索引侧 zone 边界在 `src/stripper/html_stripper.cpp` 的 `SetZones`。字段权重在 `src/sphinx.h` 的 `CSphQuery 的 m_dFieldWeights`。

## 参考

- [Manticore 官方手册：ZONE 与 ZONESPAN 语法](https://manual.manticoresearch.com/Searching/Options#zone)
- [Manticore 官方手册：搜索字段与字段权重](https://manual.manticoresearch.com/Searching/Options#field_weights)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)

## 与主核 / AI 的关系

zone 这一页对应「把区域信息编码进主数据流、查询时按区域过滤」这个通用模式：Manticore 没有为 zone 另建一套位置索引，而是把边界标记当成普通词写进倒排，查询时再用一对伪词查询还原 span。**代价是构造期多造两条查询、读取时多跑一遍状态机；收益是 zone 与词共用一套编码，不用改文件格式。** 对 agent 系统来说，这很像「在文档切块时把章节边界写进 token 流、检索时按章节过滤」：边界信息随内容一起走，比单独维护一份元数据表更不容易漂移。要记住它的边界：**zone 是过滤器，不是打分器**——把「标题更重要」这种需求错误地实现成zone限定，会让召回率无声下降；正确做法是字段权重负责提权、zone 负责限定范围，两者各司其职。与主核 `engine/db/` 相比，后者没有这种「区域」概念，范围过滤靠普通列条件与索引；Manticore 把区域做成倒排内的标记词，是专用搜索引擎为文本场景做的专门优化。
