---
project: postgres
feature: spgist-access-maintenance
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/spgist/spgdoinsert.c
    symbols: [spgdoinsert, spgUpdateNodeLink]
  - path: src/backend/access/spgist/spgutils.c
    symbols: [spgGetCache, initSpGistState]
  - path: src/backend/access/spgist/spgscan.c
    symbols: [spgbeginscan, spgrescan]
  - path: src/backend/access/spgist/spgvacuum.c
    symbols: [spgbulkdelete, spgvacuumcleanup]
---

# SP-GiST 访问与维护

<figure class="wiki-viz" data-viz="postgres-d16-spgist-access-maintenance" data-kind="flow-chart" data-title="SP-GiST：空间分区树、占位元组与维护"></figure>

## 一句话职责


SP-GiST 以可扩展的分区树组织索引值，并维护内部节点到叶页链的链接、扫描状态及可回收空间。

SP-GiST 是一个空间分区树访问方法：`spgdoinsert` 在 inner tuple 上调 opclass 的 `choose` 选择分区并下行，叶层用 `picksplit` 在满时形成新的分区；父节点的 downlink 是绝对位置，因此搬移/删除元组时用 redirect、dead、placeholder 维持位置稳定；扫描（`spgWalk`）以队列/配对堆驱动，inner/leaf consistent 决定分支与候选 TID；VACUUM 把已死的叶项就地标为 dead、必要时把链搬到新页并留下重定向。

## 先讲个场景


SP-GiST 的名字里「SP」是空间分区（Space-Partitioned）的意思。它和 GiST 一样是平衡树框架的可扩展索引，但结构理念不同：GiST 的每个节点是一棵子树的摘要（「这个子树覆盖的矩形」），而 SP-GiST 的每个节点是一次**分区** —— 把键空间划成几块，每块带一个 label（比如四叉树的四个象限、文本前缀树的一个字符、基数树的一位数）。查询从一个根开始，根据分区规则判断应该进哪一块；这棵「树」不是二叉树，也不保证平衡。
SP-GiST 最常见的用途是：点（四叉树 / k-d 树的分区）、文本（前缀树）、范围或数组（按某个维度的划分）。它也支持用距离排序的 KNN 查询（ordered scan）。
与它「不重排数据」的特点相关的，是一套占位元组：**redirect**（重定向）、**dead**（已死）、**placeholder**（占位）。原因是父节点的 downlink 是页内的一个「位置」（块号 + 偏移），而叶元组在同一页里串成一条链。如果 VACUUM 或插入需要搬动/删除某个元组，不能简单地把偏移压紧 —— 那会让父项的 downlink 指到别的东西。所以 SP-GiST 的做法是：不动位置，删掉的变 dead，搬走的留一个 redirect 指向新位置，空出来的位置以后可复用为 placeholder。
这一页讲 SP-GiST 的访问路径：inner/leaf 元组与三种特殊元组、初始化与缓存、插入的状态机（choose/picksplit/SplitNode）、扫描的队列遍历与优先队列、VACUUM 的删除策略、以及页分配的最后使用页缓存。

## 数据结构长什么样



### 元组的三种基本形态

SP-GiST 的页里放的是它自己的元组，不是通用的索引元组：
- **Inner tuple**（`SpGistInnerTupleData`）：一个可选的前缀（prefix，类型由 opclass 的配置决定，比如文本前缀树的公共前缀）、节点数组（每个节点：label 值 + downlink `ItemPointer`）、以及节点数。节点数组后面紧跟着各 label 的数据。`SpGistInnerTuple` 是变长的：它是「定长头 + node 数组 + prefix + label 数据」拼起来的。
- **Leaf tuple**（`SpGistLeafTupleData`）：`nextOffset`（同一页里下一条叶元组的偏移，串成链）、`t_tid`（被索引的堆行位置）、以及按 key 类型写的值。
- **特殊元组**：`SpGistDeadTupleData`（redirect、dead、placeholder 三类），每个只有几个字节：类型字段（`tupstate`）、指向目标的 `t_tid`（仅 redirect 用）、`nextOffset`。

### 页的布局

SP-GiST 的页有多种类型：元数据页（第一页，放 opclass 的基本参数、last-used page 等）、inner 页、leaf 页、以及同一页里混合 each 类型的页（一个页可以是内层也可以是外层，由页的 opaque 标志 `SPGIST_LEAF` 等区分）。页的 opaque（`SpGistPageOpaqueData`）里记录 `flags`（`SPGIST_LEAF` 等）、链头（root path 的入口）、`nRedirection`、`nPlaceholder` 等。每个页的 `pd_special` 后面是 opaque。

在叶页里，活跃的叶元组通过 `nextOffset` 串成一条链。downlink 通常指向链头（第一条）；于是「增加一个新叶项」可以放在链头、而删除只改链头的标记或指针 —— 链中条目的偏移不需要移动。这一点正是「为什么用链」的原因：父项的 downlink 是一个位置，如果叶元组散布在页上独立存在，把中间某个删掉而无从移动，链能保证位置与顺序的稳定。

### `SpGistCache` 与 `SpGistState`

`spgGetCache(Relation index)` 解析索引的 opclass，调它的 `config` 函数（取得 `SpGistConfigData`：类型、是否允许 null、函数集），保存在 relcache 的 `rd_amcache` 里。此外还有 `lastUsedPage`（metapage 里记录的提示页）。`initSpGistState` 把 `SpGistCache` 拷进本次操作的 `SpGistState`，再初始化临时内存上下文、`redirectXid`（当前事务事务号，用于写 redirect 时记账）。`SpGistState` 在插入与 vacuum 里都用，扫描另有自己的状态。

### 元组头里的几个字段与它们的作用

`SpGistInnerTupleData` 的字段值得逐个看：`tupstate`（元组的状态：normal、redirect、dead、placeholder —— 同一个枚举用于所有 SP-GiST 元组，所以读一个元组先看它是什么）、`allTheSame`（所有叶项是否完全相同，供 `allTheSame` 模式用：某些 opclass 面对大量重复键时，允许把它们都塞进一个「all the same」的叶链而不分区）、`hasPrefix`（有没有 prefix）、`nNodes`（node 数）与前缀的长度/值。每个 node 在数组里占一个 `SpGistNodeTupleData`：`t_tid`（downlink）加上 label 的长度与内容。node 数组之后紧跟着 prefix 数据，再之后是各 label 的字节 —— 这些都是变长数据，布局由 `spgFormInnerTuple` 一次性拼好。

`SpGistLeafTupleData` 里除了 `tupstate`、`nextOffset`、`t_tid`，后面就是被索引的键值（对某个类型，可能是传进来的原始 Datum 或者 opclass 压缩后的一个值）。`SpGistDeadTupleData` 极短：只要 `tupstate` 指出是 redirect/dead/placeholder，一个 `t_tid`（redirect 的目标），一个 `nextOffset`（它也在链里占一格）。

### 页的 opaque 与两个计数

`SpGistPageOpaqueData` 里有 `flags`（`SPGIST_LEAF`、`SPGIST_META`、`SPGIST_LAST` 等）、`nRedirection` 与 `nPlaceholder`（本页上重定向元组/占位元组各有多少 —— vacuum 与统计要用它判断页是否可以压缩）、`nextPage`（同层页的链表，用于 root 下的页链）。对于「根路径」（`SpGistRootPage` 概念）：如果索引的根是多个页组成的链（例如四叉树最外层有很多分区，根页是一个指向各内层页的链），页的 opaque 里记有 `nextPage`，其第一项的内容指向下一个根页。

### 元组的三种基本形态

SP-GiST 的页里放的是它自己的元组，不是通用的索引元组：
- **Inner tuple**（`SpGistInnerTupleData`）：一个可选的前缀（prefix，类型由 opclass 的配置决定，比如文本前缀树的公共前缀）、节点数组（每个节点：label 值 + downlink `ItemPointer`）、以及节点数。节点数组后面紧跟着各 label 的数据。`SpGistInnerTuple` 是变长的：它是「定长头 + node 数组 + prefix + label 数据」拼起来的。
- **Leaf tuple**（`SpGistLeafTupleData`）：`nextOffset`（同一页里下一条叶元组的偏移，串成链）、`t_tid`（被索引的堆行位置）、以及按 key 类型写的值。
- **特殊元组**：`SpGistDeadTupleData`（redirect、dead、placeholder 三类），每个只有几个字节：类型字段（`tupstate`）、指向目标的 `t_tid`（仅 redirect 用）、`nextOffset`。

### 页的布局

SP-GiST 的页有多种类型：元数据页（第一页，放 opclass 的基本参数、last-used page 等）、inner 页、leaf 页、以及同一页里混合 each 类型的页（一个页可以是内层也可以是外层，由页的 opaque 标志 `SPGIST_LEAF` 等区分）。页的 opaque（`SpGistPageOpaqueData`）里记录 `flags`（`SPGIST_LEAF` 等）、链头（root path 的入口）、`nRedirection`、`nPlaceholder` 等。每个页的 `pd_special` 后面是 opaque。

在叶页里，活跃的叶元组通过 `nextOffset` 串成一条链。downlink 通常指向链头（第一条）；于是「增加一个新叶项」可以放在链头、而删除只改链头的标记或指针 —— 链中条目的偏移不需要移动。这一点正是「为什么用链」的原因：父项的 downlink 是一个位置，如果叶元组散布在页上独立存在，把中间某个删掉而无从移动，链能保证位置与顺序的稳定。

### `SpGistCache` 与 `SpGistState`

`spgGetCache(Relation index)` 解析索引的 opclass，调它的 `config` 函数（取得 `SpGistConfigData`：类型、是否允许 null、函数集），保存在 relcache 的 `rd_amcache` 里。此外还有 `lastUsedPage`（metapage 里记录的提示页）。`initSpGistState` 把 `SpGistCache` 拷进本次操作的 `SpGistState`，再初始化临时内存上下文、`redirectXid`（当前事务事务号，用于写 redirect 时记账）。`SpGistState` 在插入与 vacuum 里都用，扫描另有自己的状态。

### 元组头里的几个字段与它们的作用

`SpGistInnerTupleData` 的字段值得逐个看：`tupstate`（元组的状态：normal、redirect、dead、placeholder —— 同一个枚举用于所有 SP-GiST 元组，所以读一个元组先看它是什么）、`allTheSame`（所有叶项是否完全相同，供 `allTheSame` 模式用：某些 opclass 面对大量重复键时，允许把它们都塞进一个「all the same」的叶链而不分区）、`hasPrefix`（有没有 prefix）、`nNodes`（node 数）与前缀的长度/值。每个 node 在数组里占一个 `SpGistNodeTupleData`：`t_tid`（downlink）加上 label 的长度与内容。node 数组之后紧跟着 prefix 数据，再之后是各 label 的字节 —— 这些都是变长数据，布局由 `spgFormInnerTuple` 一次性拼好。

`SpGistLeafTupleData` 里除了 `tupstate`、`nextOffset`、`t_tid`，后面就是被索引的键值（对某个类型，可能是传进来的原始 Datum 或者 opclass 压缩后的一个值）。`SpGistDeadTupleData` 极短：只要 `tupstate` 指出是 redirect/dead/placeholder，一个 `t_tid`（redirect 的目标），一个 `nextOffset`（它也在链里占一格）。

### 页的 opaque 与两个计数

`SpGistPageOpaqueData` 里有 `flags`（`SPGIST_LEAF`、`SPGIST_META`、`SPGIST_LAST` 等）、`nRedirection` 与 `nPlaceholder`（本页上重定向元组/占位元组各有多少 —— vacuum 与统计要用它判断页是否可以压缩）、`nextPage`（同层页的链表，用于 root 下的页链）。对于「根路径」（`SpGistRootPage` 概念）：如果索引的根是多个页组成的链（例如四叉树最外层有很多分区，根页是一个指向各内层页的链），页的 opaque 里记有 `nextPage`，其第一项的内容指向下一个根页。

## 机制是什么



SP-GiST 将结构策略交给 opclass：inner tuple 可有 prefix 和多个带 label 的 node，每个 node downlink 指向后续 tuple 或叶链。插入调用 choose、picksplit 等 support procedure 决定如何下降、分组和分裂；重复或冲突键可由 allTheSame 模式把旧项分散到多个子链。

扫描依据 opclass 的 inner/leaf consistent 函数遍历节点并返回候选 TID；ordered scan 用优先队列按距离组织搜索项。VACUUM 删除 dead heap TID 时必须保留外部 downlink 与扫描可见性语义，因而使用 redirect、dead 和 placeholder tuple 状态，而不是随意压紧 offset。它不负责通用 B-tree 排序、不替代 heap 可见性检查，也不负责 opclass 自身的值分区正确性。

SP-GiST 可以理解成「一棵由 opclass 定义分区方式的树」。树的核心动作只有三个：**向下选择**（choose：给定一个键和本层的分区，该进哪一支）、**分组**（picksplit：一批键该怎样划成若干支、每支带什么 label）、**一致性**（inner_consistent / leaf_consistent：这个查询条件可能落在哪些支里、这个叶子是否满足条件）。它不负责「键怎么排序」——什么算「一个分区」完全由 opclass 的数据类型语义决定（文本的字符、点的象限、整数的第 i 位）。

实现上的另一个主题是「位置稳定」：因为 downlink 是一个固定元组位置，任何移动都必须留下可追踪的痕迹。这就是 redirect（旧位置指向新位置）、dead（旧位置已死）、placeholder（旧位置暂空）三种占位元组的来由。

SP-GiST 可以理解成「一棵由 opclass 定义分区方式的树」。树的核心动作只有三个：**向下选择**（choose：给定一个键和本层的分区，该进哪一支）、**分组**（picksplit：一批键该怎样划成若干支、每支带什么 label）、**一致性**（inner_consistent / leaf_consistent：这个查询条件可能落在哪些支里、这个叶子是否满足条件）。它不负责「键怎么排序」——什么算「一个分区」完全由 opclass 的数据类型语义决定（文本的字符、点的象限、整数的第 i 位）。

实现上的另一个主题是「位置稳定」：因为 downlink 是一个固定元组位置，任何移动都必须留下可追踪的痕迹。这就是 redirect（旧位置指向新位置）、dead（旧位置已死）、placeholder（旧位置暂空）三种占位元组的来由。

SP-GiST 与 GiST 的分工可以这样记：GiST 的节点代表「一组项的摘要」（union），它是一棵平衡树；SP-GiST 的节点代表「一个空间分区」（label），它不保证平衡。两者都在内部节点上使用 opclass 提供的函数，但 GiST 的 consistent 是「这个摘要与查询是否相交」，SP-GiST 的 inner consistent 是「这个分区下是否可能有匹配的项」—— 后者通常更简单、更早排除分支。

## 怎么实现的



1. `spgGetCache` 首次访问时从 catalog 解析 key 类型并调用 opclass config，缓存 `SpGistCache.config`、输入/leaf/prefix/label 类型描述及 metapage last-used page 信息；`initSpGistState` 将其复制到操作态，并预备 redirect tuple 工作区与当前事务 redirect xid。
2. `spgdoinsert` 从 root/null root 取页，持 exclusive buffer lock 执行操作状态机。遇到 leaf chain 空间不足时，按轻量搬移或 `picksplit` 形成 inner tuple、node labels 和新的 leaf chains；必要时分配 leaf/inner 页，最后更新父 node 的 downlink。
3. `spgUpdateNodeLink` 按 node index 找到 inner tuple 中对应 node，并重写其 `t_tid` 为新 block/offset。若旧 tuple 不能原位扩展，插入路径保留 redirect（建索引时可用 placeholder），使并发扫描从旧位置继续到新位置。
4. `spgbeginscan` 初始化扫描描述符、临时与 traversal memory context，加载 inner/leaf consistent support procedure；`spgrescan` 复制并预处理 scan keys，区分 null 与非 null 搜索并重建起始工作队列。
5. scan walk 对 inner tuple 调用一致性函数决定要入队的 child downlink，对 live leaf 调用 leaf consistent；redirect 会把搜索转到目标 tuple，dead chain 终止。非 ordered 扫描按需收集页结果，ordered scan 以 pairing heap 按距离优先推进。
6. `spgbulkdelete` 通过 `spgvacuumscan` 扫描页面，用 callback 判定 heap TID 是否删除。链内被删项转 dead/placeholder，必要时把存活首项移到链头并重接 next offset；新建 redirect 目标进入 pending list 递归检查。
7. `spgvacuumcleanup` 若没有前序 bulkdelete，则执行不删除 live item 的清理扫描，仍可使过期 redirect 变 placeholder、尾部 placeholder 释放 offset/page，并更新 FSM 和 last-used page cache。

还有一个贯穿插入与扫描的细节是「null 搜索」：SP-GiST 的 null 键在树里不是普通的叶项，而是有一个特殊的 null 叶/空根路径（`nulls` 相关标志），扫描时 `spgrescan` 根据查询是否可能匹配 NULL 来建初始队列。opclass 的 config 决定一个类型是否允许 NULL 值作为索引项（有些 opclass 的 null 是特殊 label）。

此外，opclass 的 choose 与 picksplit 是「用户写的 C 函数」，SP-GiST 核心会用它们提供的 `spgConfigIn/Out`、`spgChooseIn/Out`、`spgPickSplitIn/Out` 等结构交互。这些结构比 GiST 的 GISTENTRY 要复杂：choose 的结果可以是一串「需要先做什么动作」（加节点、分裂节点、继续下行），于是 spgdoinsert 成为一个状态机而不是简单的循环 —— 这是 SP-GiST 插入代码看起来比 B 树复杂得多的原因。

还有一个贯穿插入与扫描的细节是「null 搜索」：SP-GiST 的 null 键在树里不是普通的叶项，而是有一个特殊的 null 叶/空根路径（`nulls` 相关标志），扫描时 `spgrescan` 根据查询是否可能匹配 NULL 来建初始队列。opclass 的 config 决定一个类型是否允许 NULL 值作为索引项（有些 opclass 的 null 是特殊 label）。

此外，opclass 的 choose 与 picksplit 是「用户写的 C 函数」，SP-GiST 核心会用它们提供的 `spgConfigIn/Out`、`spgChooseIn/Out`、`spgPickSplitIn/Out` 等结构交互。这些结构比 GiST 的 GISTENTRY 要复杂：choose 的结果可以是一串「需要先做什么动作」（加节点、分裂节点、继续下行），于是 spgdoinsert 成为一个状态机而不是简单的循环 —— 这是 SP-GiST 插入代码看起来比 B 树复杂得多的原因。

另外一个贯穿实现的要点是「空间分区的正确性」由 opclass 保证：SP-GiST 核心只负责按 choose 返回的指示走、按 picksplit 返回的分组建 node、按 consistent 的判定收集候选。如果 opclass 的 picksplit 把某个键分到了错误的 label，或者 inner consistent 错误地排除了一个分支，核心不会发现。源码里有一组检查（断言与运行时校验）验证 inner tuple 的形态（node 数、prefix 长度、label 类型），但不能验证分区语义本身。

关于「null 搜索」补充一句：`spgrescan` 会看扫描键是否可能匹配 NULL 来决定初始队列是否包含 null 路径；在 SP-GiST 里 NULL 值是一种特殊的「label」（null label），不同 opclass 对它的位置可以不同。对 null 的处理是扫描状态里单独的一类搜索项（搜索项带 `isNull` 标记），与普通距离项分开排队。

## 一次操作里数据怎么变


### 插入：`spgdoinsert`

`spgdoinsert(index, state, heapPtr, values...)` 从根页开始（没有根页就用 null root，即一个虚拟根）。它持当前页的排他锁，进入循环：

1. 在 inner tuple 上调用 opclass 的 `choose`（`spgChooseIn`/`spgChooseOut`）：输入键值与节点 label、prefix；输出「应该去哪个 node」，或者三种特殊情况 —— 新键与本层的分区不匹配（`spgChooseOut` 指示需要加一个新 node，或者 split this node 建一层新的内部分区）。
2. 若 choose 给出一个 node：沿它的 downlink 去子页，继续下降。
3. 若需要加 node：调 `spgAddNodeAction` —— 为当前 inner tuple 增加一个 node，空间不够时 inner tuple 得被重写或分裂。
4. 若需要把某个 node 变成新的内部分区（例如前缀树里两个键共享了更长的公共前缀）：调 `spgSplitNodeAction` —— 把一个 node 替换成一个新的 inner tuple（带更长的 prefix），把原 node 下挂到新 inner 的对应 label 上。
5. 到底层叶子：把新的叶元组加到叶链头（`addLeafTuple`）。若页空间不足：`checkSplitConditions` 判断能否用 `moveLeafs`（把部分叶子搬到新页），或者调 `doPickSplit`（用 opclass 的 `picksplit` 形成新的 inner tuple 与多条子链）。
6. 每层结构发生变化后，向上更新父项的 downlink：`spgUpdateNodeLink` 在父 inner tuple 的对应 node 上写入新的位置；若父项要放新 tuple（例如 inner 增大），可能需要重写它自己的页，甚至分裂到更高层。

如果此过程中遇到「已有 redirect」的页，插入会跟过去（存活的 redirect 目标）。

### 更新父链接与重定向

`spgUpdateNodeLink(innerTuple, nodeN, newPtr)`：在 inner tuple 的 node 数组的第 `nodeN` 个元素上写新的 `ItemPointer`。当要更新的 inner tuple 已经放不进当前页（要变的更大或要挪位置）：路径是——把新的 inner tuple 写到别处（新页或同页有空处），然后在原位置放一个 **redirect** 元组（`setRedirectionTuple`），它指向新位置。这样父项（别的页或同页上）的 downlink 不必改；扫描沿 redirect 跟进即可。redirect 元组带一个 xid（创建它的事务），用来判断对某个快照它是否可见 —— 旧事务创建的 redirect 可能对更新的快照不再「在途」。

### 扫描：`spgbeginscan`、`spgrescan`、`spgWalk`

`spgbeginscan` 建扫描描述符与内存上下文；`spgrescan`（每次扫描开始）预处理扫描键：把 NULL 相关的条件与普通条件分开，确定是「查 null」还是「查非 null」，构造起始的搜索项（从根或 null root 出发）。

`spgWalk(index, so, scanWholeIndex, ...)`：以队列（有序扫描时是配对堆）驱动，循环取出一个待查项（一个页 + 偏移 + 沿途累计的元信息）：
- 若它指向 inner tuple：调 `spgInnerTest` → 内部调用 opclass 的 `inner_consistent`：输入 scan keys、prefix、各 node label 值；返回哪些 node 匹配。对每个匹配 node，把它的 downlink 与累计信息做成新的搜索项入队。
- 若是指向叶链（`SPGIST_LEAF`）：沿叶链遍历，调 `spgLeafTest` → `leaf_consistent` 判定每个叶元组；匹配时把堆 TID 收集（或调用 storeGettuple / storeBitmap 输出）。
- 若遇到 redirect：读它的目标位置并把搜索项改指过去（重新入队或直接继续）。
- 若遇到 dead：这条链终止，不再处理。
- 若遇到 placeholder：跳过。

对于非 ordered 扫描（普通的 `spggetbitmap` / `spggettuple`），搜索项可以用一个普通链表/队列；对于 ordered（KNN 距离）扫描，搜索项带距离，配对堆按距离排序 —— 于是最近的可能先输出。`spggettuple` 每次从队列取一个叶元组输出一个 TID。`spggetbitmap` 把整个索引走完，把所有匹配 TID 加进 TIDBitmap。

### VACUUM：`spgbulkdelete` / `spgvacuumcleanup`

`spgbulkdelete`：`spgvacuumscan` 扫描索引的所有页；对每个叶链，逐项调 `vacuumLeafPage`。它收到一个 callback（由 vacuum 框架提供）：输入一个堆 TID，返回它是否已死。死亡的叶项 → 把它的 `tupstate` 改为 dead（位置保留）。若死的是链的第一项且链上还有活项：把那条活项（或其内容）挪到链头位置并把它的 `nextOffset` 接上原来的第二条 —— 保证链头（父 downlink 所指的位置）仍有内容。若一整条链都死了：链头变 dead，链终止。若链要被搬到新页：旧链头放 redirect，新页放搬过去的链（`moveLeafs`）。每个新产生的 redirect 目标都要被加入 pending 列表递归地处理（以免还有已死的项藏在里面）。

`spgvacuumcleanup`：若本次 vacuum 没有先跑 `spgbulkdelete`，也得扫一遍页，但它不做删除 —— 它把现在对当前快照已无效的 redirect 改成 placeholder（因为指向的目标已不在需要），把链尾的 placeholder 的偏移（或整页）回收，更新 FSM 与 metapage 的 last-used page 缓存。它也会在每次 vacuum 结束后报告统计。

### 取页：`SpGistGetBuffer`

每次要往某页写时：先用 metapage 里记的 last-used page；`SpGistGetBuffer(index, flags, needSpace, &isNew)` 对它取条件锁（`ConditionalLockBuffer`），若成功且页类型与可用空间合适就返回它；否则走 `allocNewBuffer` —— 用 FSM（若有空间推荐）或从文件尾扩展。metapage 的 last-used page 在写页成功之后更新。设计上的代价：偶尔不必要地分配新页（因为缓存页被别的会话暂时占着），但换来的是不阻塞在那个「热门页」上。

## 边界与常见误解


- 以为 SP-GiST 是平衡树：不是。路径长度取决于数据分布与 opclass 的分区；它不保证所有叶在同一层。
- 以为 SP-GiST 的 inner/leaf 结构与 B 树类似、叶页按键排序：不，叶子没有有序数组，只是通过 `nextOffset` 串成链；键的区域语义由 inner tuple 的 label 表达。
- 以为删掉的元组会从页里移除、偏移会重排：不会；被删的叶项变 dead、位置保留，因为 downlink 是绝对位置（块号 + 偏移）。
- 以为重排偏移无害：有害 —— 会让父项的 downlink 指向别的元组；因此需要 redirect/placeholder。
- 以为 redirect 只是优化：不是，它承载了「搬移后旧位置仍可被找到」的正确性，并与创建它的事务（xid）和快照有关。
- 以为 vacuum 不会移动活着的数据：它可能把活的叶项搬到链头或另一页（`vacuumLeafPage` 的 compaction），但那个「位置」的链头（或 redirect）依然有效。
- 以为 `SpGistGetBuffer` 一定会等缓存页可用：不，它以条件锁尝试，失败就分配新页。
- 以为 spgGetCache 每次都读 catalog：不，它缓存在 relcache 的 amcache 里，首次后复用。
- 以为 SP-GiST 支持所有数据类型：适用范围由可用的 opclass 决定（点、文本、范围、inet、数组等）；没有对应 opclass 的类型不能用。
- 以为 ordered scan 的优先队列是逐个 TID 排序：它是按「搜索项（子树的距离下界）」排序，出队时再展开测试 —— 属于最佳优先搜索。

## 关键取舍



- 源码事实：扩展 leaf chain 时不能改变链首 downlink，插入可把新项放在首项之后；搬迁整条小链时将旧头替换成 redirect。直接删除并重排 offset 会让尚未更新的 parent downlink 指错位置，也可能让并发扫描遗漏或重复。
- 源码事实：VACUUM 只删除链中已判定 dead 的项，保留内部 offset 稳定性；尾部 placeholder 可安全删除，中间 placeholder 则保留到未来复用。这样以少量空间暂存换取 downlink 稳定，完全压紧需要修改外部链接并增加维护复杂度。
- 源码事实：`SpGistGetBuffer` 的 last-used cache 命中需条件锁并再次核验页类型和空闲空间；锁被占或缓存过时则分配新页。比等待热门缓存页更偏向并发进度，但偶尔多分配页面，后续由 VACUUM/FSM 帮助回收。

- **分区而不是摘要**：inner tuple 的每个 label 是一个互斥的区域，查询按区域推进；代价是 opclass 要定义一套分区规则（不如 GiST 的 union 直观）。
- **绝对 downlink + 占位元组**：改动不必重排页、并发读者不会看错位置；代价是页里永久保留 dead/redirect 占位直到 vacuum 处理。
- **整条叶链搬移而不是压紧**：搬移时只在旧头留一个 redirect；代价是 redirect 链可能变长（但 vacuum 会收集它）。
- **last-used page 的条件锁**：并发插入时避免在一个热门页上串行等待；代价是可能多分配页。
- **ordered scan 用优先队列**：支持 KNN 距离排序；代价是搜索状态带距离与临时内存，实现比普通索引扫描重。
- **opclass 的自由度极大**：同一套核心支持四叉树、前缀树、基数树、范围树；代价是每个 opclass 要正确实现 choose/picksplit/consistent，否则会破坏分区不变式。

- **分区而不是摘要**：inner tuple 的每个 label 是一个互斥的区域，查询按区域推进；代价是 opclass 要定义一套分区规则（不如 GiST 的 union 直观）。
- **绝对 downlink + 占位元组**：改动不必重排页、并发读者不会看错位置；代价是页里永久保留 dead/redirect 占位直到 vacuum 处理。
- **整条叶链搬移而不是压紧**：搬移时只在旧头留一个 redirect；代价是 redirect 链可能变长（但 vacuum 会收集它）。
- **last-used page 的条件锁**：并发插入时避免在一个热门页上串行等待；代价是可能多分配页。
- **ordered scan 用优先队列**：支持 KNN 距离排序；代价是搜索状态带距离与临时内存，实现比普通索引扫描重。
- **opclass 的自由度极大**：同一套核心支持四叉树、前缀树、基数树、范围树；代价是每个 opclass 要正确实现 choose/picksplit/consistent，否则会破坏分区不变式。

- **不要求平衡**：结构更贴合数据类型（前缀树、四叉树天然不平衡）；代价是极端数据下路径可能很长，需要 opclass 保证分区足够拆散键。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/spgist/spgdoinsert.c` | `spgdoinsert` | 驱动按 opclass 决策下降、添加节点、搬移或分裂的插入状态机 |
| `src/backend/access/spgist/spgdoinsert.c` | `spgUpdateNodeLink` | 更新 inner tuple 某个 node 的 block/offset downlink |
| `src/backend/access/spgist/spgutils.c` | `spgGetCache` | 初始化并缓存 opclass 配置与类型信息 |
| `src/backend/access/spgist/spgutils.c` | `initSpGistState` | 从 relation cache 形成一次操作所需状态 |
| `src/backend/access/spgist/spgscan.c` | `spgbeginscan` | 建立 scan opaque、上下文及一致性函数状态 |
| `src/backend/access/spgist/spgscan.c` | `spgrescan` | 预处理 quals 和 order-by 状态并重置遍历队列 |
| `src/backend/access/spgist/spgvacuum.c` | `spgbulkdelete` | 执行按 heap TID callback 清理的全页扫描 |
| `src/backend/access/spgist/spgvacuum.c` | `spgvacuumcleanup` | 清理 redirect/placeholder、FSM 并返回维护统计 |

- `src/backend/access/spgist/spginsert.c`：`spginsert`、`spgbuild`、`spgbuildempty`。
- `src/backend/access/spgist/spgdoinsert.c`：`spgdoinsert`、`spgUpdateNodeLink`、`doPickSplit`、`moveLeafs`、`addLeafTuple`、`checkSplitConditions`。
- `src/backend/access/spgist/spgscan.c`：`spgbeginscan`、`spgrescan`、`spgWalk`、`spgInnerTest`、`spgLeafTest`。
- `src/backend/access/spgist/spgvacuum.c`：`vacuumLeafPage`、`spgbulkdelete`、`spgvacuumcleanup`。
- `src/backend/access/spgist/spgutils.c`：`spgGetCache`、`initSpGistState`、`spgFormInnerTuple`、`SpGistGetBuffer`、`SpGistNewBuffer`、`spgFormDeadTuple`。
- `src/include/access/spgist_private.h`：`SpGistInnerTupleData`、`SpGistLeafTupleData`、`SpGistDeadTupleData`、`SpGistPageOpaqueData`、`SpGistState`。

## 参考


- [PostgreSQL 文档：SP-GiST 索引](https://www.postgresql.org/docs/current/spgist.html) —— 说明分区树访问方法与 opclass 支持接口。
- [PostgreSQL 官方源码：SP-GiST 插入](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgdoinsert.c) —— 支撑节点链接、搬移和 picksplit 过程。
- [PostgreSQL 官方源码：SP-GiST VACUUM](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgvacuum.c) —— 支撑 dead/redirect/placeholder 生命周期及清理。

- [PostgreSQL 官方文档：SP-GiST 索引](https://www.postgresql.org/docs/current/spgist.html)
- [PostgreSQL 源码：spgist 目录](https://github.com/postgres/postgres/tree/master/src/backend/access/spgist)
- [PostgreSQL 源码：spgdoinsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgdoinsert.c)
- [PostgreSQL 源码：spgvacuum.c](https://github.com/postgres/postgres/blob/master/src/backend/access/spgist/spgvacuum.c)

## 与主核 / AI 的关系


暂无直接对应。SP-GiST 的分区策略和 redirect 生命周期可作为主核索引节点演进参考，但应按主核页格式、锁和恢复协议重新实现。

SP-GiST 展示的是「空间划分」类索引的一个通用框架：分区由 opclass 定义，核心只负责稳定地维护指针与并发可见性。它对向量索引尤其有借鉴意义：四叉树/前缀树的划分对应到高维空间的树（k-d 树、VP 树、LSH 的桶）时，同样面临「downlink 是位置」「删除后用占位与重定向」「KNN 用最佳优先队列」这几个问题。

