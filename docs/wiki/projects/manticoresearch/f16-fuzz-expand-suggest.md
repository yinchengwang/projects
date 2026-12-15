---
project: manticoresearch
feature: fuzz-expand-suggest
title: 查询词的模糊扩展与建议：前缀/中缀遍历、逐轮候选积累与 suggest 缓冲
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxint.h
    symbols: [ISphWordlist, ExpansionContext_t, DictTerm2Expanded_i, ExpansionTrait_t, SuggestResultSet_t, SuggestResult_t]
  - path: src/indexformat.cpp
    symbols: [CWordlist, GetPrefixedWords, GetInfixedWords, FindCheckpointWrd, ScanRegexWords]
  - path: src/sphinx.cpp
    symbols: [sphExpandXQNode, ExpandXQNode, BuildExpandedTree, sphExpandGetWords, ExpandRegex, sphHasExpandableWildcards]
  - path: src/sphinx.cpp
    symbols: [sphGetSuggest, SuggestGetChekpoints, SuggestMatchWords, SuggestMergeDocs, CmpSuggestOrder_fn]
  - path: src/sphinx.cpp
    symbols: [AddExpanded, GetWordExpanded, AggregateStats]
  - path: src/queryfilter.cpp
    symbols: [ISphQueryFilter, GetKeywords, CollectKeywords]
  - path: src/searchd.cpp
    symbols: [SuggestLocalIndexGet, SuggestSearch, SuggestSendResult]
---

# 查询词的模糊扩展与建议：前缀/中缀遍历、逐轮候选积累与 suggest 缓冲

## 先讲个场景

搜索框里输入 `datab`，用户期望立刻补出 `database`、`databases`；输入 `*base*`，期望引擎在中缀索引里找出所有含 `base` 的词；输入近似拼写的 `databse`，期望得到 `database` 这条建议。这三件事看起来像同一个「模糊搜索」，在 Manticore 里却分成两条互不干扰的路径：**通配符扩展（prefix/infix）发生在查询树解析之后，把 `XQNode_t` 的词节点改写成一组 OR 词节点，直接进入主排序；suggest 建议走的是 `ISphWordlistSuggest` 的独立接口，靠 trigram 检查点定位候选、按编辑距离与词频排序，最后 `Flattern` 截断成前 N 条返回。** 前者改变召回，后者只产出建议列表，不参与文档打分。理解这个分界，才能解释「为什么 suggest 不影响排序」与「为什么带通配符的查询会变慢」这两个现象。这一页讲清三件事：词表遍历怎样靠检查点避免全词典扫描、`ExpansionContext_t` 怎样逐轮把新词积累进上下文、suggest 结果缓冲怎样排序与截断。**先立一个源码事实：`GetPrefixedWords` 不是全表扫描——它先用 `FindCheckpointWrd` 跳到检查点，再在有序块里扫到前缀不匹配就 break；建议路径也不是全表扫描——它把 trigram 映射成检查点集合后只走这些位置。**

## 一句话职责

`sphExpandXQNode` 把带通配符的词节点交给 `sphExpandGetWords`，后者经 `ISphWordlist::GetPrefixedWords` / `GetInfixedWords` 只遍历匹配前缀或中缀的词表区间，用 `Args_t::AddExpanded` 把新词积累进 `ExpansionContext_t`，再由 `BuildExpandedTree` 把候选编成 OR 子树；独立的 `sphGetSuggest` 则把输入切成 trigram、经 `SuggestGetChekpoints` 定位检查点、`SuggestMatchWords` 用编辑距离筛选、`CmpSuggestOrder_fn` 按距离与词频排序后 `Flattern` 截断，产出建议列表。

## 机制是什么

### 两条路径，一个词表

**扩展路径**的入口是 `sphExpandXQNode(ExpansionContext_t&)`。它先递归处理复合节点的子节点；遇到 PHRASE / PROXIMITY / QUORUM 节点时，把每个词拆成独立词节点分别扩展再挂回去，并 `CopySpecs` 把字段/zone 限制推下去；空词节点与 `m_bOnlyTreeFix` 模式直接跳过；只有词节点且带通配符时才真正扩展——`sphHasExpandableWildcards` 要求至少一个通配符且通配符数小于词长，纯 `*` 不算。无通配符直接返回原节点，正则词先记进 `m_dRegexTerms` 留给批处理的 `ExpandRegex`。

**建议路径**的入口在 `searchd.cpp` 的 `SuggestLocalIndexGet`：它先校验 `dict=keywords` 且 `m_iMinInfixLen > 0`（`keywords_32k` 明确不支持），再 `tRes.SetWord(...)` 把输入交给查询分词器切成 trigram，最后 `pIdx->GetSuggest(tArgs, tRes)` → `sphGetSuggest`。**它不碰 `XQNode_t`，也不调用 ranker**，只是从词表里挑词返回给协议层 `SuggestSendResult`。

<figure class="wiki-viz" data-viz="manticoresearch-expand-wordlist-tree" data-kind="tree-ops" data-title="ISphWordlist 上的前缀遍历路径" data-steps="4"></figure>

### 前缀遍历为什么不扫全词典

`CWordlist::GetPrefixedWords(sSubstring, iSubLen, sWildcard, tArgs)` 是磁盘词表的实现。它先处理空索引与通配符模式解码，然后关键一步：`const CSphWordlistCheckpoint* pCheckpoint = m_bWordDict ? FindCheckpointWrd(sSubstring, iSubLen, true) : nullptr`——**对 word 词典，直接用前缀在检查点表里定位起始块**；CRC 词典没有词形检查点，走另一条路。`iSkipMagic` 判断前缀首字节是否小于 0x20（比如 NONSTEMMED magic 标记），后续匹配时跳过这个头字节。接着它从检查点开始逐块 `UnpackWord`：块内有序，一旦 `sphDictCmp(prefix, word) < 0`（词已大于前缀）就 `break`——**这是「只走匹配前缀的子树」的确切实现**。词既匹配前缀又匹配完整 wildcard 模式时，才 `tDict2Payload.Add(*pDictReader, len)` 收进候选。每块结束 `pCheckpoint++`，若超过最后检查点、或下一个检查点的词已大于前缀，同样 break。最后 `tDict2Payload.Convert(tArgs)` 把收集到的词条转成扩展候选。

中缀路径 `GetInfixedWords` 更曲折：要求词表全缓存、`m_bWordDict` 为真且有检查点；先 `sphGetInfixLength` 取最长非通配子串的前若干字符，用 `sphLookupInfixCheckpoints` 在 infix 块表里查到候选检查点集合 `dPoints`，再逐个走这些块。**两条路径的共同点是：都靠检查点把扫描范围缩到候选块，而不是逐词遍历整个词表**——这正是「扩展为什么不是全词典扫描」的答案。

### ExpansionContext_t 怎么逐轮积累候选

`ExpansionContext_t`（`src/sphinxint.h`）持有 `m_pWordlist`、`m_iMinPrefixLen` / `m_iMinInfixLen`、`m_bHasExactForms`、`m_bAllowExpansion`、`m_dRegexTerms`、`m_bHasWildcards`、`m_iCutoff`、`m_tExpansionStats` 与继承来的 `m_iExpansionLimit`。`ISphWordlist::Args_t` 是每次扩展的临时缓冲：`m_dExpanded` 存候选词、`m_sBuf` 存词字节、`m_pPayload` 存子串 payload、`m_iTotalDocs` / `m_iTotalHits` 累计统计。`Args_t` 构造时预留 `2048 * SPH_MAX_WORD_LEN * 3` 字节与 2048 个候选位——**一次扩展的规模上限从构造期就定好**。`AddExpanded(word, len, docs, hits)` 把词的字节追加进 `m_sBuf`、在 `m_dExpanded` 记下偏移与词频；`GetWordExpanded(i)` 按偏移取回词。每轮扩展新建一个 `Args_t`，收集完就交给 `ExpandXQNode` 消费，所以「逐轮积累」是**上下文级的统计累积 + 每轮独立的候选缓冲**——`AggregateStats()` 在查询结束时把 `m_tExpansionStats` 一次性并进查询结果。

<figure class="wiki-viz" data-viz="manticoresearch-expand-context-steps" data-kind="step-machine" data-title="ExpansionContext_t 逐轮积累候选词" data-steps="5"></figure>

### BuildExpandedTree 把候选编成 OR 子树

候选收齐后，`ExpandXQNode` 先把原词记入统计（`AddStat`），若 `m_dExpanded` 非空就调 `BuildExpandedTree`：它用一个待处理栈把候选区间二分，每次取中点造一个带 `m_bExpanded = true` 的词节点，父节点设为 `SPH_QUERY_OR`，再把左右半区间压栈继续。**结果是所有扩展词与原词构成一棵平衡的 OR 树**，而不是一条长链——这保证了后续求值时 OR 的短路行为与深度可控。若无真实扩展但存在 payload，就把原词标成已展开并把 payload 挂上；若两者都没有，也把原词标记 expanded 以避免统计里出现「词不匹配」的误警告。正则词是例外：`ExpandRegex` 收集所有 `m_dRegexTerms` 后一次性 `ScanRegexWords`，为每个正则词造一个 `DictTerm2Expanded_i` 转换器，再逐个 `Convert(tArgs)` → `ExpandXQNode`——**正则走的是单独接口，不在普通词遍历里混着做**。

### 它不解决什么

- **不做拼写纠错模型。** suggest 用编辑距离（Levenshtein）与 trigram 交集筛候选，没有语言模型；`m_iMaxEdits` 之外的一律丢弃。
- **不改变主排序。** 扩展后的 OR 词节点进入正常召回与打分，suggest 结果只在协议层返回，不进入 ranker。
- **不在 CRC 词表上做前缀遍历。** `GetPrefixedWords` 对非 word 词典没有检查点可跳，行为不同；中缀扩展明确要求 `dict=keywords`。
- **不在 `keywords_32k` 上做 suggest。** `SuggestLocalIndexGet` 明确返回错误。
- **不保证返回全部候选。** `Args_t` 有 2048 预算、`m_iCutoff` 可提前截断；suggest 有 k-buffer 与 reject 阈值，超出就淘汰。
- **不替代查询解析。** `sphExpandXQNode` 只在解析后的树上工作，通配符语法本身由查询解析器处理。

### 上下游是谁

- **上游**：查询解析后 `sphinx.cpp` 用 `ExpandKeywords(...)` 决定 `KWE_*` 扩展选项；`sphQueryExpandKeywords` 做形态扩展，之后 `sphExpandXQNode` 做通配符扩展；suggest 由 SQL `SUGGEST` 入口经 `SuggestLocalIndexGet` 进入。
- **下游**：扩展后的 OR 树进入 `CSphQuery` 执行；suggest 的 `SuggestResultSet_t` 由 `SuggestSendResult` 写成协议行。
- **协作方**：`ISphQueryFilter::GetKeywords` / `CollectKeywords` 也用 `ExpansionContext_t` 收集关键词统计；`DictTerm2Expanded_i` 的两个实现（`DictEntryDiskPayload_t` / `DictEntryRtPayload_t`）把磁盘与 RT 词表条目转成扩展候选。

## 数据结构长什么样

### 扩展上下文与每次扩展的缓冲

把 `ExpansionContext_t` 与 `ISphWordlist::Args_t` 分开看会更清楚。前者是**查询级**状态：词表指针、最小前缀/中缀长度、exact 形式标志、正则词列表、cutoff、统计累加器；后者是**单次遍历级**缓冲：候选数组、词字节池、payload、本轮 doc/hit 统计。`Args_t` 继承 `ExpansionTrait_t`（含 `m_iExpansionLimit` / `m_bHasExactForms` / `m_eHitless` / `m_pIndexData`），构造时把上下文的这些值复制过来——所以每次遍历用的是同一组限制，但候选互不污染。`m_sBuf` 用连续字节池存词、`m_dExpanded` 只记偏移与长度，这是一种「数据集中、索引轻量」的布局，`GetWordExpanded` 靠偏移 O(1) 取词。

### SuggestResultSet_t 的候选缓冲

`SuggestResultSet_t` 只有两个字段：`m_dBuf`（词字节连续池）与 `m_dMatched`（`SuggestWord_t` 数组）。`SuggestResult_t` 继承它并加上状态：trigram 列表 `m_dTrigrams`、`m_iNGramLen`（默认 3）、`m_sWord` / `m_iCodepoints` / `m_bUtf8`、精确词典标志 `m_bHasExactDict`、`m_sSentence`、word reader 与 segments 引用。构造时 `m_dBuf.Reserve(8096)`、`m_dMatched.Reserve(512)`——**缓冲从一开始就是有限的**，配合 `SuggestMatchWords` 里的 k-buffer（最多 `2 * max(queueLen, limit)`）与 `m_iRejectThr` 拒绝阈值，避免大词表撑爆响应。`SuggestWord_t` 每项记录 `m_iNameOff`（在 `m_dBuf` 中的偏移）、`m_iLen`、`m_iDistance`（编辑距离）、`m_iDocs`（词频）、`m_iNameHash`（合并词形时用）。`CmpSuggestOrder_fn::IsLess` 先比距离、距离相同再比词频降序——**这就是「按频率或距离排序」的确切规则**。

<figure class="wiki-viz" data-viz="manticoresearch-expand-suggest-buffer" data-kind="collection-state" data-title="SuggestResultSet_t 的候选缓冲" data-steps="4"></figure>

### 词形归并的转换器接口

`DictTerm2Expanded_i` 是一个只有 `Convert(ISphWordlist::Args_t&)` 的虚接口，`VecExpandConv_t` 是它的 unique_ptr 向量别名。磁盘词表的 `DictEntryDiskPayload_t`（`src/indexformat.cpp`）与 RT 词表的 `DictEntryRtPayload_t`（`src/sphinxrt.cpp`）各自实现它，把词条连同 payload（doc/hit 信息、hitless 标志）转成 `Args_t` 里的扩展候选。**这层抽象让扩展逻辑不必关心词表来自磁盘还是 RT 段**——与压缩页里看到的「同一概念多处实现」不同，这里刻意用接口统一了两条路径。

`DictEntryDiskPayload_t` 继承 `DictTerm2Expanded_i` 的同时还实现了 `Convert(ISphWordlist::Args_t&)`：它从 `CSphDictReader` 读出的词条里取 word、doc、hit，按 `m_bPayload` 与 `m_eHitless` 决定是否把命中位置信息也打包进 payload。RT 侧的 `DictEntryRtPayload_t` 面对的是内存段的 `RtWord_t` / 命中列表，转换时走的是另一套读取路径，但产出一模一样的 `SphExpanded_t` 条目。扩展查询在 `sphExpandXQNode` 里只持有 `ISphWordlist` 接口指针，因此可以同时在磁盘表、RT 表、甚至分布式的远端分片上复用同一段扩展逻辑——**接口边界画在「词表怎么读」与「候选怎么组织」之间，而不是画在每种索引类型上**。

`SphExpanded_t` 本身很轻：一个 `m_iNameOff`（在 `m_sBuf` 里的字节偏移）、`m_iDocs` 与 `m_iHits`。词文本不放在结构体里，而是集中追加到 `Args_t::m_sBuf` 的连续字节池——`AddExpanded` 先 `Resize(iOff + iLen + 1)`、再 `memcpy`、最后补 `\0`。这样的布局有两个好处：`m_dExpanded` 的每个元素定长，二分与遍历都便宜；词的字节只存一份，`GetWordExpanded(i)` 用 `m_sBuf.Begin() + m_iNameOff` O(1) 取回。构造期预留的 `2048 * SPH_MAX_WORD_LEN * 3` 字节，是按「2048 个最长词、每词最多 3 字节一个码点」估的上界——它既决定了扩展规模，也决定了内存峰值。suggest 侧 `SuggestResultSet_t` 用的是同样的「偏移 + 连续字节池」思路（`m_iNameOff` 指向 `m_dBuf`），两处独立实现同一个直觉：**候选数量可以很大，但每个候选本身必须很轻**。

### 分叉点：扩展词走单独接口

`sphExpandXQNode` 处理的是查询树里的普通词，产物是 OR 子树；`ExpandRegex` 处理的是正则词，产物经 `DictTerm2Expanded_i::Convert` 再进同一棵树的构造；`sphGetSuggest` 处理的是 suggest 请求，产物是 `SuggestResultSet_t`。**三条路径共用词表遍历接口，却通往三个不同终点**：主召回、正则召回、建议列表。把这条分叉画出来，就能理解「建议路径为什么不参与主排序」——它根本不构造 `XQNode_t`，只在协议层产出词。

## 怎么实现的

### 第一步：判断要不要扩展

`sphExpandXQNode` 递归处理查询树。复合节点先把子节点全部扩展一遍并重设父指针；PHRASE / PROXIMITY / QUORUM 节点特殊处理——把每个词拆成独立 `XQNode_t`、逐个扩展、`CopySpecs` 推下字段与 zone 限制、然后 `ResetWords` 并标记 `m_bVirtuallyPlain`。普通节点先检查 `m_bOnlyTreeFix`（只修树不扩展）、空词、再取 `sFull = dWord(0).m_sWord.cstr()` 与 `bRegex = m_bRegex`。`sphHasExpandableWildcards(sFull)` 统计通配符个数，要求 `iWilds && iWilds < iLen`——纯通配符不会触发扩展。无通配符且非正则，直接返回原节点。

### 第二步：前缀与中缀的分流

`sphExpandGetWords(sWord, tCtx, tWordlist)` 先修 `=*term` 这种「等号开头 + 星号」的特例（`sWord++` 让它算 infix）。若 `*sWord` 不是通配符，或 `m_iMinInfixLen == 0`（没开中缀索引），走前缀路径：剥掉前导 `=` 精确标记、跳过前导通配符、计算非通配前缀的代码点长度 `iPrefix`，小于 `m_iMinPrefixLen` 就返回 false（查询会被加一条「word length is less than min prefix length」警告）；若 `m_bHasExactForms` 为真，把前缀加上 `MAGIC_WORD_HEAD_NONSTEMMED` magic 头——**前缀扩展只作用于非词干词**，否则词干化后的词形会与前缀对不上。最后 `GetPrefixedWords(sPrefix, iBytes, sWildcard, tWordlist)`。否则走中缀路径，在 infix 索引里找最长非通配子串并按检查点定位。

### 第三步：词表遍历与候选积累

以 `GetPrefixedWords` 为例：`FindCheckpointWrd` 定位起始检查点后，`CreateKeywordsBlockReader` 建块读取器，逐块 `Reset` + `UnpackWord`。块内有序，`sphDictCmp` 比较前缀与当前词：小于零（词已超过前缀）立即 break；等于零且 `sphWildcardMatch` 匹配整个 wildcard 模式时，`tDict2Payload.Add` 收进候选。`sphInterrupted()` 在块内与块间都检查——长词表扩展可以被中断。每个候选经 `AddExpanded` 写进 `Args_t`：词字节追加到 `m_sBuf`，`SphExpanded_t` 记下 `m_iNameOff` / `m_iDocs` / `m_iHits`。遍历结束 `Convert(tArgs)` 把 payload 类候选也补进来。RT 路径的 `RtIndex_c::GetPrefixedWords` 是同类接口的不同实现，对上层透明。

### 第四步：构造扩展树

回到 `ExpandXQNode(tCtx, tArgs, pNode)`：无候选且无 payload 时，把原词标 expanded 并记零统计返回；有候选时先 `AddStat(rootWord, totalDocs, totalHits)`，再 `BuildExpandedTree`。后者用栈做二分：区间 `[lo, hi]` 取中点 `mid`，造一个克隆原词节点、把 `m_sWord` 换成 `GetWordExpanded(mid)`、标 `m_bExpanded`，父节点设 `SPH_QUERY_OR`；若父节点原来还带着原词，就先把原词变成一个子节点再清空父词的 words。**最终得到一棵平衡 OR 树，原词与所有扩展词是平级子节点**。payload 若存在，单独造一个 OR 子树挂上去，词节点的 `m_pPayload` 指向 payload——这是 hitless 词或子串命中的承载方式。

### 第五步：正则与统计收尾

正则词在 `sphExpandXQNode` 里只被记进 `m_dRegexTerms`，最后 `ExpandRegex` 统一处理：先查 `WITH_RE2` 编译开关（没编就报错），造 `VecExpandConv_t`，调 `ScanRegexWords` 让词表为每个正则项填一个转换器，再逐个 `Convert` + `ExpandXQNode`。`sphExpandXQNode` 遍历结束后 `ExpansionContext_t::AggregateStats()` 把 `m_tExpansionStats` 并进查询结果——**关键词统计与扩展统计走同一份累加器**，所以 explain 里能看到每个扩展词的 doc/hit 数。

### 第六步：suggest 的 trigram 检查点路径

`SuggestLocalIndexGet` 校验通过后 `tRes.SetWord(...)` 把输入切成 trigram 与码点数组。`sphGetSuggest` 先 `SuggestGetChekpoints`：对每个 trigram 调 `SuffixGetChekpoints` 拿到词表检查点，把所有 trigram 的检查点序列做归并排序去重（`dCheckpoints.GetLength()==0 || iMinCP != last` 才追加，`m_uLen` 记命中次数），再按 `CmpHistogram_fn` 排序——**命中 trigram 多的检查点排前面**。没有检查点就直接返回。这一步把「模糊匹配」从全词表缩小到「至少包含一个 trigram 的词块」。

### 第七步：候选筛选与收敛

`SuggestMatchWords` 分单字节与 UTF-8 两个模板实例。对每个检查点 `SetCheckpoint` 后反复 `ReadNextWord` 拿词：跳过带 exact magic 头的非精确词、按 `m_iDeltaLen` 限制词长、`bNonCharAllowed=false` 时跳过含数字或特殊字符的词、用 `sphCRC32` 哈希表检查词的 trigram 是否与查询有交集（无交集直接跳）、再算 `sphLevenshtein` 编辑距离，`iDist > m_iMaxEdits` 丢弃。通过的候选 `Add` 进 `m_dMatched`，词字节拷进 `m_dBuf`。缓冲超过 `iQLen*2` 时按 `CmpSuggestOrder_fn` 排序、按需 `SuggestMergeDocs` 合并同名词频、截断到 `iQLen` 并更新 `iLastBad`——**这是 k-buffer 式的有界收敛**。若拒绝数 `iQueueRejected > iQLen * iRejectThr`，提前停止词典展开。最后再排一次序并 `Flattern(tArgs.m_iLimit)` 截成最终结果。

### 第八步：suggest 与主查询的分界

`SuggestLocalIndexGet` 拿到 suggest 结果后还会调 `SuggestSearch`：对每条建议词，用 `SearchHandler_c` 造一个 `limit=1` 的普通查询，检查该建议词在表里有没有真实命中文档（`PHRASE` 模式查 `"sentence suggested"`、`WORDS` 模式查词集），`HasSuggestFoundDocs` 决定是否保留。**这是一次独立的、受限的验证查询，与用户的原始查询树无关**——它只回答「这个建议词能不能搜到东西」，不参与任何排序。结果由 `SuggestSendResult` 写成协议行返回。这条分界解释了「suggest 不影响排序」：它既不构造主查询的 OR 树，也不进入 ranker；它只是词表层面的候选生成加一次 Optional 的命中验证。

## 一次操作里数据怎么变

以查询 `*base*` 加一条 suggest 请求 `databse` 为例：

1. **解析**：查询解析器把 `*base*` 标成带通配符的词节点，suggest 入口把 `databse` 交给 `SetWord` 切成 trigram。
2. **扩展入口**：`sphExpandXQNode` 看到 `sphHasExpandableWildcards` 为真，且 `m_iMinInfixLen > 0`，走中缀扩展；`sphExpandGetWords` 选出最长非通配子串 `base`。
3. **词表遍历**：`GetInfixedWords` 用 `sphLookupInfixCheckpoints` 定位检查点，逐块读词、`sphWildcardMatch` 匹配模式、`AddExpanded` 把 `database` / `databases` 等收进 `Args_t`。
4. **构造树**：`BuildExpandedTree` 把候选编成 `SPH_QUERY_OR` 子树，原词与扩展词平级；查询进入正常召回与打分。
5. **suggest 独立路径**：`SuggestGetChekpoints` 把 `databse` 的 trigram 映成检查点集合，`SuggestMatchWords` 逐词算 Levenshtein 距离，`CmpSuggestOrder_fn` 排序、`Flattern` 截断，得到 `database` 建议。
6. **验证与返回**：`SuggestSearch` 用 limit=1 的查询确认建议词有命中，`SuggestSendResult` 写出结果；主查询的排序完全不受 suggest 影响。

贯穿六步的不变量是：**扩展与 suggest 只共享词表访问接口，不共享查询树或打分状态**。变体也很清楚：无通配符的词不进扩展；`m_iMinPrefixLen` 不够的词被拒并给出警告；`keywords_32k` 字典直接拒绝 suggest；`bMergeWords` 开启时 suggest 用 CRC32 词形哈希合并同名词频；`m_bAllowExpansion=false` 时只修树不扩词。

把「扩展线」与「建议线」并排看会更清楚：扩展线是「词节点 → 通配符判定 → 词表检查点遍历 → AddExpanded → OR 树 → 主召回打分」；建议线是「输入词 → trigram → 检查点归并 → 编辑距离/k-buffer → Flattern → 独立验证查询 → 协议行」。两条线唯一的交点是它们都读 `ISphWordlist` / `ISphWordlistSuggest` 暴露的词表，但一个改查询树、一个只产词表候选。**这个分界是「建议不参与排序」的全部机制依据。**

再往细处走一遍两条线在内存里各自改了什么，会更踏实。扩展线从第 2 步的 `Args_t` 构造开始，`m_sBuf` 预留出上万字节、`m_dExpanded` 预留 2048 项，此时统计计数为零；第 3 步每读到一个匹配词，`AddExpanded` 就把词的原始字节追加到 `m_sBuf` 末尾、在 `m_dExpanded` 里追加一条只含偏移与 doc/hit 的轻量记录——**词文本在字节池里只有一份，候选数组里存的是「指针式的偏移」，这是它能在几万个扩展词下仍保持紧凑的原因**。第 4 步 `BuildExpandedTree` 并不搬动这些字节，它只是反复二分、用 `GetWordExpanded(mid)` 按偏移取词填进新造的 `XQNode_t`；原词节点被改造成 `SPH_QUERY_OR` 的父节点，扩展词成为它的子节点。到这一步，查询树从「一个带星号的词」变成「一棵平铺的 OR 子树」，下游 sorter 与 ranker 看到的已经是普通的多词 OR 查询，完全不知道星号曾经存在。

建议线在第 5 步走的是另一套容器：`SetWord` 先把 `databse` 按查询分词器切成 trigram 序列存进 `m_dTrigrams`，`SuggestGetChekpoints` 把每个 trigram 的命中检查点做归并、按命中次数排序；`SuggestMatchWords` 每读一个词典词就现算编辑距离，通过的候选写成 `SuggestWord_t` 放进 `m_dMatched`、词字节拷进 `m_dBuf`。第 6 步的 `Flattern(limit)` 只做最后一次截断，把 k-buffer 收敛后的前几条变成协议行。**注意这两条线自始至终没有共享任何可变状态**：扩展线改的是 `XQNode_t` 树，建议线改的是 `SuggestResult_t` 缓冲；`SuggestSearch` 那次 limit=1 的验证查询甚至会在扩展树之外另造一套 `CSphQuery`。这正是「suggest 请求可以并发发出、不影响主查询结果」的结构性保证——不是靠加锁隔离，而是靠根本不共享状态。

## 关键取舍

**检查点定位 vs 全表扫描。** 扩展用 `FindCheckpointWrd` / `sphLookupInfixCheckpoints` 缩小范围，suggest 用 trigram→检查点映射，代价是要维护额外的检查点与 infix 块结构；收益是模糊操作在百万词表上仍可用，不必逐词比对。

**OR 平衡树 vs 长链。** `BuildExpandedTree` 用二分构造平衡 OR 树，代价是多一层节点构造；收益是 OR 短路与求值深度可控，扩展词多时不会退化成线性链。

**有界 k-buffer vs 全量收集。** suggest 用 `2*limit` 缓冲加 reject 阈值提前收敛，代价是极端情况下可能漏掉排在后面的更优候选；收益是大词表下响应大小与耗时都有上界。

**suggest 独立验证 vs 共用主查询。** 建议词用 limit=1 的独立查询验证命中，代价是多一次查询构造；收益是建议结果不会污染主查询的排序与统计，分页与排序行为保持稳定。

**编译期 RE2 开关 vs 强制依赖。** `ExpandRegex` 在没编译 RE2 时直接报错，代价是正则扩展能力依赖编译选项；收益是没有可选的静默降级——用户明确知道正则没被支持。

## 边界与常见误解

- **以为 suggest 会影响文档排序，其实它只产词表候选加一次独立验证查询**：不构造 OR 树、不进 ranker。
- **以为前缀扩展会扫整个词表，其实 `FindCheckpointWrd` 先跳到检查点、块内有序遇大即 break**：只走匹配前缀的区间。
- **以为纯 `*` 会触发扩展，其实 `sphHasExpandableWildcards` 要求通配符数小于词长**：纯通配符被忽略。
- **以为前缀扩展也能作用到词干词，其实 `m_bHasExactForms` 时会加 `MAGIC_WORD_HEAD_NONSTEMMED` 头**：只匹配非词干形式。
- **以为 suggest 能用于所有字典，其实 `keywords_32k` 明确不支持、且要求 `m_iMinInfixLen > 0` 的 word 词典**。
- **以为 suggest 返回所有编辑距离内的词，其实 k-buffer 上限与 reject 阈值会提前收敛并截断**：`Flattern(limit)` 给最终条数。
- **以为正则词走普通词遍历，其实它先记进 `m_dRegexTerms`、由 `ExpandRegex` 用 `DictTerm2Expanded_i` 单独处理**。
- **以为扩展候选是扁平数组直接喂给排序，其实 `BuildExpandedTree` 把它们编成平衡 `SPH_QUERY_OR` 子树**。
- **以为 suggest 排序只看词频，其实 `CmpSuggestOrder_fn` 先比编辑距离、相同才按词频降序**。
- **以为扩展统计要逐词累加进结果，其实 `m_tExpansionStats` 在结束时由 `AggregateStats()` 一次性并入**。
- **以为每次扩展共用同一个候选缓冲，其实每轮新建 `Args_t`，只有上下文级统计是累积的**。

## 源码落点

接口与结构在 `src/sphinxint.h`：`ISphWordlist`（`GetPrefixedWords` / `GetInfixedWords` / `ScanRegexWords`）、`ExpansionContext_t`、`DictTerm2Expanded_i`、`ExpansionTrait_t`、`SuggestResultSet_t` / `SuggestResult_t`。磁盘词表遍历在 `src/indexformat.cpp` 的 `CWordlist::GetPrefixedWords` / `GetInfixedWords` / `FindCheckpointWrd` / `ScanRegexWords`。扩展构造在 `src/sphinx.cpp` 的 `sphExpandXQNode` / `ExpandXQNode` / `BuildExpandedTree` / `sphExpandGetWords` / `ExpandRegex` / `sphHasExpandableWildcards`，缓冲方法 `ISphWordlist::Args_t::AddExpanded` / `GetWordExpanded` / `ExpansionContext_t::AggregateStats`。建议在 `src/sphinx.cpp` 的 `sphGetSuggest` / `SuggestGetChekpoints` / `SuggestMatchWords` / `SuggestMergeDocs` / `CmpSuggestOrder_fn`。关键词统计的上下文用法在 `src/queryfilter.cpp` 的 `ISphQueryFilter::GetKeywords` / `CollectKeywords`。协议入口在 `src/searchd.cpp` 的 `SuggestLocalIndexGet` / `SuggestSearch` / `SuggestSendResult`。

## 参考

- [Manticore 官方手册：通配符与前缀/中缀扩展](https://manual.manticoresearch.com/Searching/Options#prefix_fields)
- [Manticore 官方手册：SUGGEST 建议查询](https://manual.manticoresearch.com/Searching/Suggests)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)

## 与主核 / AI 的关系

这一页对应「有界候选生成」这一通用模式：面对巨大的候选空间（词表、向量库、文档集合），先用索引结构把范围缩到一小块，再用有界缓冲收敛，最后把结果交给下游，且明确哪些结果会污染主流程、哪些不会。Manticore 给出三条可借鉴的纪律：**用检查点/倒排块把扫描变成跳转**（`FindCheckpointWrd`、trigram→检查点）、**候选缓冲有硬上界**（`Args_t` 的 2048 预算、suggest 的 k-buffer 与 reject 阈值）、**把建议这种辅助结果与主排序隔离**（独立 `SuggestResultSet_t` 加 limit=1 验证查询）。对 agent 系统来说，自动补全、近似检索、query rewrite 都是同一形状：生成候选要快且 bounded，注入主链路前要明确边界。要记住它的边界：**有界收敛意味着可能漏候选**，`m_iCutoff` / reject 阈值调小会牺牲召回换延迟；而扩展词一旦进了 OR 树就会真实影响打分，这与「建议只是建议」必须分清楚。与主核 `engine/db/` 相比，后者没有词表扩展这一层，模糊匹配更依赖索引与过滤；Manticore 把这条链路做到词表级，代价是配置面（min_prefix_len / min_infix_len / expand_keywords / dict 类型）彼此耦合，需要按组合去理解。
