---
project: manticoresearch
feature: global-idf-background-task
title: 全局 IDF 后台任务：按事件触发的串行刷新，让各节点查询共用一份词频统计
page_type: feature
schema_version: 2
refs:
  - path: src/taskglobalidf.cpp
    symbols: [RotateGlobalIdf, Threads::StartJob, PublishSystemInfo, UpdateGlobalIDFs]
  - path: src/taskglobalidf.h
    symbols: [RotateGlobalIdf]
  - path: src/global_idf.cpp
    symbols: [CSphGlobalIDF, TouchCheckModified, Preread, GetDocs, GetIDF, cGlobalIDF, LoadGlobalIDF, ReloadGlobalIDF, PrereadGlobalIDF, UpdateGlobalIDFs, GetIDFer, IDFWord_t, HASH_BITS]
  - path: src/global_idf.h
    symbols: [IDFer_c, IDFerRefPtr_c, PrereadGlobalIDF, UpdateGlobalIDFs, GetIDFer]
  - path: src/searchd.cpp
    symbols: [RotateGlobalIdf, HandleMysqlReconfigure, m_sGlobalIDFPath]
  - path: src/sphinxsearch.cpp
    symbols: [GetGlobalIDF, HasGlobalIDF, m_bGlobalIDF, m_sDictWord]
  - path: src/indextool.cpp
    symbols: [BuildIDF, IDFWord_t]
---

# 全局 IDF 后台任务：按事件触发的串行刷新，让各节点查询共用一份词频统计

## 先讲个场景

分布式搜索里有个经典问题：同一条查询打到不同节点，如果每个节点只用「本节点有多少文档含这个词」算 IDF，那么各节点给出的排序分就会不一致——用户翻页时会看到同一批文档顺序在不同副本间跳动。Manticore 的解法是允许给表配一份全局 IDF 文件（`global_idf = /path/to/stats.idf`），所有节点共用它来算词频，从而让打分口径统一。但这份文件不是运行时实时统计出来的：它是离线用 `indextool --buildidf` 把各分片的词表汇总好、写成一个二进制文件，daemon 只负责在合适的时机把它加载进内存、并在文件变动时重新加载。触发加载的时机有三类——启动时、配置里 `global_idf` 路径变更时、表轮转完成时——每次都通过 `RotateGlobalIdf()` 丢进后台线程执行。这篇讲清楚三件事：后台任务怎样被调度、IDF 文件怎样被读成可查询的内存结构、以及全局 IDF 怎样进入打分公式改变排序。**先说一个重要的源码事实：调度不是固定周期的定时器，而是事件触发的后台作业；「全局词频汇总」发生在离线的 indextool 里，运行时任务只做加载与刷新。** 选题里「周期性统计」的说法需要按源码修正，下面按真实链路展开。

## 一句话职责

`RotateGlobalIdf()` 用 `Threads::StartJob` 把「收集所有表的 `m_sGlobalIDFPath` → `UpdateGlobalIDFs` → `PrereadGlobalIDF` 按 mtime 判断是否 `ReloadGlobalIDF`」放进串行后台作业，把离线生成的 `.idf` 文件读成按 word ID 排序的 `IDFWord_t` 数组并建哈希索引，供查询期 `CSphGlobalIDF::GetIDF` 用全局文档数统一打分。

## 机制是什么

### 它解决什么

**第一，把打分口径从「本节点」抬到「全局」。** 查询默认用本地 `iTermDocs` 与本地 `iTotalDocuments` 算 BM25 风格的 IDF（`log((N-n+1)/n)`）；开启 `global_idf` 后，`sphinxsearch.cpp` 里 `tQuery.m_bGlobalIDF` 为真就改调 `pIndex->GetGlobalIDF(sIDFWord, iTermDocs, tQuery.m_bPlainIDF)`。`CSphGlobalIDF::GetIDF` 取 `iDocs = Max(iDocsLocal, GetDocs(sWord))`，`iTotalClamped = Max(m_iTotalDocuments, iDocs)`，于是每个节点用的是同一份词频与同一个文档总数——**这正是跨节点排序一致性的来源**。若表声明了 global_idf 但文件没加载，`HasGlobalIDF()` 为假，查询只会记一条 warning「query sets global_idf, but global_idf is missing from the index」，不会崩。

**第二，把刷新放进串行后台作业，不阻塞请求路径。** `RotateGlobalIdf` 的实现只有一件事：`Threads::StartJob([]{...})`。作业体开头是 `static Threads::Coro::Mutex_c tSerializer` 加 `ScopedMutex_t tLock{tSerializer}`——**同一时刻只有一个 IDF 刷新作业在跑**，无论它被触发多少次。接着在 `GetHash()` 的作用域里遍历 `g_pLocalIndexes->GetHash()`，把所有非空 `m_sGlobalIDFPath` 收进 `dFiles`；离开作用域后 `PublishSystemInfo("ROTATE global IDF")` 打点，再 `sph::UpdateGlobalIDFs(dFiles)`。**收集路径在锁内、文件读取在打点与后续调用里，锁的作用是把并发触发压成串行。**

**第三，用 mtime 判断是否需要重载。** `PrereadGlobalIDF(sPath, sError)` 先按路径查全局哈希表 `m_hIDFs`：没有就 `LoadGlobalIDF`；有了就 `TouchCheckModified(sPath)` 比较 `stat.st_mtime` 与缓存的 `m_uMTime`，变了才 `ReloadGlobalIDF`。`ReloadGlobalIDF` 先把新对象完整读好，再在写锁下 `*ppGlobalIDF = std::exchange(pGlobalIDF, nullptr)` 一次性替换。**读文件与建索引都在锁外完成，锁内只做指针交换**，所以查询侧拿到的永远是一个完整版本的 `IDFerRefPtr_c`。

<figure class="wiki-viz" data-viz="manticoresearch-globalidf-trigger-gantt" data-kind="timeline-gantt" data-title="RotateGlobalIdf 的事件触发与串行后台刷新" data-steps="4"></figure>

### 它不解决什么

- **不做周期定时统计。** 没有「每 N 秒重算一次」的调度器；刷新由启动、配置变更、表轮转三类事件触发。
- **不在运行时汇总词频。** 各分片词表的汇总发生在离线的 `indextool --buildidf` / `--mergeidf`，运行时只读取结果文件。
- **不保证每次触发都重载文件。** mtime 没变就直接用缓存，`PrereadGlobalIDF` 返回 true 但不做任何磁盘读取。
- **不跨节点同步文件本身。** 各节点要指向同一份 IDF 文件（或用外部分发机制保证内容一致），daemon 不做文件复制。
- **不改写排序公式。** 它只提供 `GetIDF` 的数值来源；BM25 归一化等逻辑仍在 `sphinxsearch.cpp`。
- **不统计短语、位置或字段级权重。** IDF 文件只有词频与文档数，粒度是词。

### 上下游是谁

- **上游**：`searchd.cpp` 里三处调用——配置重配 `HandleMysqlReconfigure` 检测到 `global_idf` 路径变化（`tServed.m_sGlobalIDFPath = sNewIDF` 后 `RotateGlobalIdf()`）、表轮转完成后（`RotateIndexMT` / 延迟轮转收尾各一处）；启动时 `searchdconfig.cpp` 用 `PrereadGlobalIDF` 直接加载。
- **下游**：查询期 `CSphIndex::GetGlobalIDF` → `sph::GetIDFer(m_sGlobalIDFPath)` → `CSphGlobalIDF::GetIDF`，结果进入 ranker 的 TF-IDF 权重。
- **协作方**：离线的 `indextool.cpp` `BuildIDF` 负责把多个字典文件按词汇总成 `.idf`；`PublishSystemInfo` / `task_info` 提供后台作业的可观测打点。

## 数据结构长什么样

IDF 文件很小也很规整：最前面 8 字节是一个 `SphOffset_t` 的 `m_iTotalDocuments`（全局文档总数），后面是连续的 `IDFWord_t` 条目，每条 12 字节，含 `uint64_t m_uWordID`（词的 FNV64 哈希）与 `DWORD m_iDocs`（多少文档含这个词）。`STATIC_SIZE_ASSERT(IDFWord_t, 12)` 把这个布局钉死。`CSphGlobalIDF::Preread` 读文件：`iSize = 文件大小 - sizeof(SphOffset_t)`，读出总数后 `m_iTotalWords = iSize / sizeof(IDFWord_t)`，把整段读进 `CSphLargeBuffer<IDFWord_t> m_dWords`。**条目按 word ID 排序，所以查询时用二分查找。**

为了把二分范围再缩小，文件词数超过 `HASH_BITS=16` 建的哈希桶数的 8 倍时（即超过五十万词），`Preread` 额外建一张 `m_dHash` 桶表：`pHash[0]` 存位移量 iShift，`pHash[i+1]` / `pHash[i+2]` 存该桶在 `m_dWords` 里的起止下标。查找时 `uHash = (uWordID - uFirst) >> m_dHash[0]`，把二分范围限定在一个桶里，桶内再 `sphBinarySearch`。这是一层**稀疏哈希索引 + 桶内二分**，不是全表哈希。

缓存侧 `cGlobalIDF` 持有 `SmallStringHash_T<CSphGlobalIDFRefPtr_c> m_hIDFs`（按路径索引）与 `RwLock_t m_tLock`：`GetIDF` 读锁、`LoadGlobalIDF` / `ReloadGlobalIDF` 写锁、`Collect` 收集所有路径、`DeleteMany` 删除不再列出的路径。`CSphGlobalIDFRefPtr_c` 是引用计数指针，查询线程拿到后即使后台替换了条目，老版本也还活着——**这是读路径无锁的关键**。`IDFer_c` 是抽象接口，只暴露 `GetIDF(word, iDocsLocal, bPlainIDF)`，让索引层不依赖具体 IDF 实现。

把内存里的对象按职责拆开看会更清楚。`CSphGlobalIDF` 里有四个状态：全局文档总数 `m_iTotalDocuments`、词条目数 `m_iTotalWords`、文件修改时间 `m_uMTime`、以及两块大缓冲 `m_dWords`（`IDFWord_t` 数组）与 `m_dHash`（`int64_t` 桶表）。前两个决定打分公式的分母与查找边界，`m_uMTime` 只服务「要不要重载」这一判断，两块缓冲则一个存数据、一个存加速索引。**它们都由 `Preread` 一次填好，之后对用户只读**，所以后台替换可以整体换指针而不必逐字段同步。

文件本身还有两处细节值得记。其一，`IDFWord_t` 被 `#pragma pack(push, 4)` 包住，12 字节布局由 `STATIC_SIZE_ASSERT` 在编译期钉死——离线 `BuildIDF` 与运行时 `Preread` 必须对这个尺寸达成一致，否则 `m_iTotalWords = iSize / 12` 会把所有后续条目读错。其二，桶表 `m_dHash` 只在词数超过阈值时才分配，`Preread` 结尾会检查 `m_dHash.IsEmpty()` 直接返回 true 跳过建桶——**小文件不付这份内存开销**。查 `GetDocs` 时先算 `uWordID - uFirst` 再右移 `m_dHash[0]`，由此把稀疏的词 ID 空间压缩到 2^16 个桶里；`pHash[uHash+1]` 与 `pHash[uHash+2]` 给出该桶的下标区间，桶内依旧用 `sphBinarySearch` 按 `IDFWord_t::m_uWordID` 查找。还有一个精确词的兼容细节：以等号开头的词（如 `=exact`）会被改写成一个保留的 magic 前缀再算 FNV64，这样「不做词干化」的精确词与普通词在 IDF 文件里占据不同的 key，不会互相污染。

<figure class="wiki-viz" data-viz="manticoresearch-globalidf-refresh-steps" data-kind="step-machine" data-title="全局 IDF 刷新作业的逐步推进" data-steps="5"></figure>

## 怎么实现的

### 第一步：事件触发

`RotateGlobalIdf` 被三处调用：配置重配时（`sphinxql ALTER` 改了 `global_idf` 路径）、`RotateIndexMT` 表轮转收尾、延迟轮转收尾。每次调用都只是 `Threads::StartJob` 一个 lambda，函数立刻返回——**触发方不等待刷新完成**。这也是为什么配置里改了路径后，新 IDF 的生效是异步的。

### 第二步：串行化与路径收集

作业体第一句 `static Threads::Coro::Mutex_c tSerializer` 与 `ScopedMutex_t tLock{tSerializer}` 保证串行。随后在独立作用域里拿 `ServedSnap_t hLocals = g_pLocalIndexes->GetHash()`，遍历每张本地表，`if (pIndex && !pIndex->m_sGlobalIDFPath.IsEmpty()) dFiles.Add(...)`。**注意 collected 的是路径字符串，不是文件内容**；同一个路径被多张表引用会重复进列表，`UpdateGlobalIDFs` 里逐个 `PrereadGlobalIDF` 时第二次会因为 mtime 未变而跳过。

### 第三步：打点与批量更新

离开路径收集的作用域后 `auto pDesc = PublishSystemInfo("ROTATE global IDF")`，把这次后台作业登记为系统信息项，运维可以观察到它；然后 `sph::UpdateGlobalIDFs(dFiles)`。这个函数先 `DeleteUnlistedIn(dFiles)`——`CollectUnlistedIn` 拿当前缓存的所有路径，减去本次列表，剩下的 `DeleteMany` 卸载（比如某张表删掉了 global_idf 配置）。**「不再被引用的 IDF 会被清理」是这道题里容易被忽略的一半。**

### 第四步：按 mtime 加载或重载

对列表里每个路径调 `PrereadGlobalIDF`：缓存里没有就 `LoadGlobalIDF`，有就 `TouchCheckModified` 比较 mtime，变了才 `ReloadGlobalIDF`。加载失败只记一条 debug 日志「Could not load global IDF (%s): %s」，不抛出、不影响其他路径。**一个损坏的 IDF 文件不会让 daemon 崩，也不会让其他表的 IDF 失效。**

### 第五步：建内存索引

`DoPrereadIDF` 造出 `CSphGlobalIDF` 并调 `Preread` 读文件、按需建 `m_dHash` 桶表。`GetDocs(sWord)` 先把 `=word` 形式的前导 `=` 换成 `MAGIC_WORD_HEAD_NONSTEMMED`（精确词约定），再 `sphFNV64` 得到 word ID，若有桶表就用它缩小二分范围，`sphBinarySearch` 命中后返回 `m_iDocs`。`GetIDF` 用 `Max(iDocsLocal, GetDocs(sWord))` 与 `Max(m_iTotalDocuments, iDocs)` 算公式，`bPlainIDF` 为真走 `log(N/n)`，否则走归一化 BM25 变体。

### 第六步：查询侧接入

`sphinxsearch.cpp` 在给每个查询词算 IDF 时：若 `tQuery.m_bGlobalIDF` 为真就 `pIndex->GetGlobalIDF(sIDFWord, iTermDocs, tQuery.m_bPlainIDF)`；`sIDFWord` 优先取 `tWord.m_sDictWord`（词典处理后的词，比如词干化结果），为空才取原词。**用词典词而非原词做 key，是 IDF 文件与索引词表能对上的前提**——离线 `BuildIDF` 读的是字典文件里的词，也是词典处理后的形态。

### 第七步：离线汇总的那一半

真正把各分片词频加起来的是 `indextool.cpp` 的 `BuildIDF`：它同时打开多个按字母序排列的字典文本（`keyword,docs,...` 行，外加 `total-documents:` 头），用归并扫描找相同词并把 docs 累加，`bSkipUnique` 为真时跳过只出现一次的词，最后按 `sphFNV64` 排序成 `IDFWord_t` 数组，先写 8 字节 `iTotalDocuments`，再写全部条目。**这一步不在 daemon 里，也不是后台任务做的**——把它分清，才能理解「全局 IDF 从哪来」的完整答案：离线汇总出文件，运行时只加载与刷新。

<figure class="wiki-viz" data-viz="manticoresearch-globalidf-rank-state" data-kind="state-diff" data-title="全局 IDF 刷新前后的排序结果" data-steps="3"></figure>

## 一次操作里数据怎么变

以一张配了 `global_idf = /shared/stats.idf` 的表在轮转后刷新为例：

1. **触发**：`RotateIndexMT` 完成，收尾处调 `RotateGlobalIdf()`，只投递作业、不等待。
2. **串行**：后台作业拿 `tSerializer` 协程锁，若已有刷新在跑就排队等待。
3. **收集**：遍历 `g_pLocalIndexes->GetHash()`，把这张表的 `/shared/stats.idf` 加进 `dFiles`；`PublishSystemInfo("ROTATE global IDF")` 打点。
4. **清理与加载**：`UpdateGlobalIDFs` 先把不在列表里的旧路径卸载；对 `/shared/stats.idf` 调 `PrereadGlobalIDF`，`TouchCheckModified` 发现 mtime 变了，`ReloadGlobalIDF` 完整读出新文件并建桶表，写锁下替换哈希表条目。
5. **查询生效**：下一条查询带着 `global_idf=1` 进来，`GetGlobalIDF` 用新的全局词频算 IDF，排序分随之改变。

贯穿这五步的不变量是：**查询线程看到的永远是一个完整版本的 IDF 对象，刷新对它是透明的**。变体也清楚：若文件 mtime 未变，第 4 步只读一次 stat 就返回，替换不会发生；若文件损坏，加载失败只记 debug 日志，旧版本继续服务；若某表的 global_idf 配置被删掉，它就从 `dFiles` 消失，旧缓存条目会被 `DeleteMany` 卸载。再看配置重配场景：`HandleMysqlReconfigure` 先把新路径 `PrereadGlobalIDF` 一遍，确认能加载，再更新 `tServed.m_sGlobalIDFPath` 并触发 `RotateGlobalIdf`——**先验证新文件可读，再切换声明，最后异步刷新缓存**，三步顺序避免了「路径切了但文件还没准备好」的窗口。

把「加载」与「打分」两条时间线叠起来看，边界会更清楚：加载线只在事件发生时走，做的是「收集路径 → mtime 判变 → 读文件 → 建桶表 → 写锁交换」，全程不接触任何查询；打分线在每条查询、每个查询词上走，做的是「取词典词 → sphFNV64 → 桶内二分 → GetIDF 公式」，全程不拿锁、不读盘。两条线唯一的交点是 `GetIDFer(m_sGlobalIDFPath)` 这一次引用计数指针的获取——**这正是「低频刷新不阻塞高频查询」能成立的全部原因**。一个操作上的推论也值得写下来：由于刷新只在轮转/重配时发生，运维更新了 `.idf` 文件后必须主动触发一次轮转（或 `ALTER` 改一下路径）才会生效；这与「改了字典文件立即重读」的直觉不同，是事件触发模型的直接代价。

## 关键取舍

**事件触发 vs 周期定时。** 选事件触发，代价是 IDF 文件被外部更新后 daemon 不会立刻知道（要等下一次轮转或重配）；收益是没有一个永远在跑的定时器，刷新与「表集合可能变化」的时刻对齐。运维要注意：**改了 IDF 文件后需要触发一次轮转或重配才会生效**。

**mtime 判变 vs 无条件重载。** 只比 mtime，代价是 mtime 分辨率内的修改可能被漏掉、内容变了但 mtime 没变不会重载；收益是绝大多数触发不读磁盘。

**引用计数指针 + 写锁替换 vs 读写都加锁。** 查询侧拿 `IDFerRefPtr_c` 后无锁使用，代价是多一层引用计数；收益是高频查询路径不抢锁，锁只出现在低频的加载与卸载。

**离线汇总 vs 运行时统计。** 把词频汇总交给 `indextool`，代价是运维要多跑一步构建 IDF；收益是运行时零统计开销，且所有节点共用同一份确定性结果。

## 边界与常见误解

- **以为后台任务是周期定时统计，其实它由启动 / 重配 / 轮转事件触发**：源码里没有固定间隔的调度器。
- **以为刷新时 daemon 会重新汇总各分片词频，其实汇总在离线 `indextool --buildidf` 完成**：运行时只加载与刷新文件。
- **以为每次触发都会重载文件，其实 mtime 没变就跳过**：`TouchCheckModified` 是唯一的判变依据。
- **以为一个坏文件会让服务出问题，其实加载失败只记 debug 日志，旧版本继续用**：`PrereadGlobalIDF` 返回 false 不影响其他路径。
- **以为多张表引用同一路径会加载多次，其实第二次 mtime 未变直接跳过**：`dFiles` 里可能有重复路径，但缓存按路径去重。
- **以为排序 key 是查询原词，其实优先用 `m_sDictWord`（词典处理后的词）**：离线 IDF 文件里的词也是词典形态。
- **以为删除 global_idf 配置后旧缓存会一直留着，其实 `UpdateGlobalIDFs` 会 `DeleteMany` 卸载不在列表里的路径**。
- **以为 IDF 打分只用全局词频，其实 `Max(iDocsLocal, GetDocs(sWord))` 取本地与全局的较大者**：全局文件不会把高频词的分值压得比本地更低。
- **以为 `m_dHash` 是完整哈希表，其实它是稀疏桶索引，桶内仍用二分查找**：只有词数超过阈值才建。

## 源码落点

调度入口在 `src/taskglobalidf.cpp` 的 `RotateGlobalIdf`（`Threads::StartJob` / `PublishSystemInfo` / `UpdateGlobalIDFs`），声明在 `src/taskglobalidf.h`。加载与缓存在 `src/global_idf.cpp` 的 `CSphGlobalIDF` / `TouchCheckModified` / `Preread` / `GetDocs` / `GetIDF` / `cGlobalIDF` / `LoadGlobalIDF` / `ReloadGlobalIDF` / `PrereadGlobalIDF` / `UpdateGlobalIDFs` / `GetIDFer` / `IDFWord_t` / `HASH_BITS`，接口在 `src/global_idf.h` 的 `IDFer_c` / `IDFerRefPtr_c`。触发点在 `src/searchd.cpp` 的 `HandleMysqlReconfigure` / `m_sGlobalIDFPath` 与表轮转收尾。查询侧接入在 `src/sphinxsearch.cpp` 的 `GetGlobalIDF` / `HasGlobalIDF` / `m_bGlobalIDF` / `m_sDictWord`。离线汇总在 `src/indextool.cpp` 的 `BuildIDF` / `IDFWord_t`。

## 参考

- [Manticore 官方手册：global_idf](https://manual.manticoresearch.com/Searching/Options#global_idf)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方工具：indextool --buildidf](https://manual.manticoresearch.com/Tools/indextool)

## 与主核 / AI 的关系

这一页对应「把一致性建立在共享统计之上」这一通用模式：分布式检索要让各节点的打分可比，最省事的办法不是同步计算过程，而是让他们读同一份离线产物。对 agent 系统来说，多实例检索服务共用一份词频/归一化统计、模型服务共用一份 tokenizer 配置，都是同一思路。Manticore 给出三条可借鉴的纪律：**事件触发而非盲目定时**（刷新与可能改变表集合的时刻对齐）、**mtime 判变 + 引用计数指针替换**（低频刷新不阻塞高频查询）、**把重活放到离线工具**（运行时只读结果）。同时要记住它的边界：外部更新 IDF 文件后不会自动生效，需要一次轮转或重配；这也提醒我们，「共享统计」方案必须把「何时刷新」这件事显式暴露给运维，否则一致性会悄悄退化成各节点用旧数据。
