---
project: redis
feature: skiplist
page_type: feature
schema_version: 2
refs:
  - path: src/t_zset.c
    symbols: [zslInsert]
---

# 跳表

<figure class="wiki-viz" data-viz="redis-f06-skiplist" data-kind="flow-chart" data-title="# 跳表"></figure>

## 一句话职责

`zslInsert` 往跳表里插入一个新成员：随机决定这个节点占几层、按分值找到该落的位置、把节点接进各层并维护每层的跨度计数（span）。整个跳表层负责有序集合的「按 (分值, 成员) 排序」这一半，另一半「按成员名 O(1) 查找」由同一个 `zset` 里的哈希表完成。

## 先讲个场景

老版本的键里存着一个 10 万成员的有序集合，编码是 SKIPLIST：`robj->ptr` 指向 `zset{dict, zsl}`。`ZSCORE key member` 走 `dictFind` 直接拿到 `zskiplistNode *` 读 `score`——跳表本身根本不参与这次查找；`ZRANK key member` 则用 `zslGetRankByNode`：从该节点起，沿它自己的最高层 span 向尾跳，累加出一段距离，再拿 `zsl->length` 减一下。写一条 `ZADD key 3.5 m` 时，`zsetAdd` 先 `dictFindLink` 查重（成员不在）→ `zslInsert`：随机定层（p = 1/4）、一次分配「节点 + level[] + 内嵌 sds」、`zslInsertNode` 从 32 层的 header 往下找前驱、改 forward、维护 span、补 backward、`length++`、再把节点指给哈希表。改分 `ZADD key 2 m` 时，若新分值仍在前后邻居之间，`zslUpdateScore` 只改一个 double——节点指针不变，所以 `dict` 里存的 `zskiplistNode *` 依然有效，不用动哈希表。范围查询也一样走这条有序链：`ZRANGEBYSCORE key 2 5 LIMIT 0 10` 由 `zslNthInRange` 在顶层跳过下界之前的节点、再决定是沿底层逐个走还是按 `rank_diff` 从最高层节点按名次跳；`ZCOUNT` 取首尾两个节点的 rank 相减；`ZREMRANGEBYSCORE` 从起点前驱开始沿 `level[0]` 逐个摘除，同时从哈希表删掉对应成员。
 新代码写有序集合时早已不会走到这条路径：`zsetTypeMaybeConvert` 只把 listpack 升级成 BTREE，`zsetTypeCreate` 也只在两个提示都小时才建 listpack、否则直接建 BTREE；`SKIPLIST` 只在读旧 RDB / 旧键、或 ZUNION/ZINTER/ZDIFF 的临时结果与回复路径上出现。所以这一页讲的是「旧数据为什么会继续按这种方式工作」，而不是「新数据会怎么被存」。

## 数据结构长什么样

### 节点布局：一个分配块

```
sizeof(zskiplistNode)          // score(8) + backward(8) + level[] 开始
+ level * sizeof(zskiplistLevel)   // 每层 {forward, span}
+ sdsHdrSize(sdsReqType(len)) + len + 1   // 内嵌 sds：头 + 成员字节 + 结尾 0
```

`zslCreateNode(zsl, level, score, ele)` 先 `sdsReqType(ele_len)` 与 `sdsHdrSize` 算出 sds 头长度，再 `zmalloc_usable(total_size)` **一次**分配整块；`sds_offset = node_size + sds_hdr_len`，成员用 `sdsnewplacement` 写进这块内存，最后 `zslSetNodeInfo(zn, level, sds_offset)` 把「层数」与「成员偏移」记到 `level[0].span`。`zslGetNodeElement(node)` 就是 `(char *)node + info->sdsoffset`。分配时 `zsl->alloc_size += usable`，`zslFreeNode` 用 `zfree_usable` 扣回并整块释放——**内嵌的 sds 不需要单独 free**。header 节点由 `zslCreateHeaderNode` 建，固定 32 层，`sdsoffset` 为 `ZSL_OFFSET_NO_ELE = UINT16_MAX`（哨兵，表示没有成员），`zslDebugVerifyStruct` 会检查它。

`zskiplistNodeInfo` 是 `{uint16_t sdsoffset; uint8_t levels; uint8_t reserved;}`（8 字节里用了 4 字节），被 cast 到 `level[0].span` 上（`zslGetNodeInfo` 返回 `(zskiplistNodeInfo*)&node->level[0].span`）。相应地，所有「读写第 i 层 span」的辅助函数都写 `if (level > 0)`：`zslGetNodeSpanAtLevel` 对第 0 层返回「有后继就 1、没有就 0」（即真实距离），`zslSetNodeSpanAtLevel` / `zslIncrNodeSpanAtLevel` / `zslDecrNodeSpanAtLevel` 对第 0 层直接不动。`zskiplist` 结构只有五个字段：`header`、`tail`、`length`、`level`（当前最高层，1 起）、`alloc_size`。

### 语义约定：排序键、比较、空节点

排序键是 `(score, member)`：`zslCompareWithNode(score, ele, n)` 先比 score，相等再用 `sdscmp(ele, zslGetNodeElement(n))`；`n == NULL` 被当作 +∞（任何真实节点都比它小），这样下降循环 `while (zslCompareWithNode(score, ele, x->level[i].forward) > 0)` 不需要单独判空。`zslLexValueGteMin` / `zslLexValueLteMax` 用 `sdscmplex` 处理 `shared.minstring` / `shared.maxstring` 哨兵。`ZSKIPLIST_MAXLEVEL = 32`、`ZSKIPLIST_P = 0.25`、`ZSKIPLIST_MAX_SEARCH = 10` 都在 `src/server.h`。


### 节点信息为什么能塞进 level[0].span

`zskiplistNodeInfo` 是 8 字节里的 4 个有效字节（`sdsoffset` 16 位、`levels` 8 位、`reserved` 8 位），而 `zskiplistNode.level[0].span` 在 64 位机上是一个 `unsigned long`。`src/t_zset.c` 用 `static_assert(sizeof(zskiplistNodeInfo) <= sizeof(...level[0].span))` 在编译期保证它放得下，`zslSetNodeInfo` 用一个 union 把 `{info}` 写进 `span`，`zslGetNodeInfo` 反过来把地址 cast 成 `zskiplistNodeInfo *`。为什么可以占用第 0 层：第 0 层的 forward 就是底层链表的下一节点，**层内距离恒为 1**（有后继时），根本不需要存跨度；所有 `zslGetNodeSpanAtLevel / Set / Incr / Decr` 都写 `if (level > 0)`，第 0 层走一个特判（`x->level[0].forward ? 1 : 0`）。header 节点的 `levels` 存 32，普通节点的 `levels` 存它自己的层数——插入、删除时 `zslInsertNode` 与 `zslUnlinkNode` 都按这个字段决定接几层。

### zsetDictType：dict 的键是节点指针，哈希的是内嵌成员

`zsetDictType` 的 `no_value = 1`、`keyDestructor = NULL`（注释：skiplist owns the node memory），`keyFromStoredKey = zslGetNodeElementForDict`——dict 里存的键是 `zskiplistNode *`，而算哈希/比较时用 `zslGetNodeElement` 把节点里的内嵌 sds 取出来（`dictSdsHash` / `dictSdsKeyCompare` 见 dict 公共层）。因此 `dictFind(zs->dict, member)` 的入参是成员的 sds，返回的 `dictEntry` 的键是 `zskiplistNode *` 可以直接转回节点（`zsetScore` 里 `dictGetKey(de)` 就是这个）。`dict` 不用知道节点长什么样，只需要一个「从存储键提取出被哈希内容」的回调。


### 从常量到内存布局

`ZSKIPLIST_MAXLEVEL = 32` 同时决定 header 的层数（`zslCreateHeaderNode` 按 32 个 `zskiplistLevel` 分配，并把 header 的 `levels` 记成 32）与随机层数的上限。`zsl->level` 是当前实际最高层，`zsl->length` 是节点数（不含 header）。`zsl->header->level[i].span` 是 header 到该层第一个节点的跨度，也就是该节点的 1 基名次——这正是 `zslGetRank` 从 header 起累加 span 得到 1 基名次的原因。`zsl->alloc_size` 记录 `zslCreate`、每次 `zslCreateNode` / `zslCreateHeaderNode` 加上的 `usable` 大小，`zslFreeNode` 与 `zslFree` 各自扣回，`zslAllocSize` 直接返回它（`zsetMemOverhead` 用它算内存占用）。

### 节点的三种「层」语义

一个普通节点 `x` 有 `levels = zslGetNodeInfo(x)->levels` 层。对 `i ∈ [1, levels)`：`x->level[i].forward` 指向该层下一个节点（可能是 NULL），`span` 是从 x 到 forward 跨过的底层元素数；`x->level[i].forward == NULL` 时 span 等于「x 之后还剩下多少个节点」——这不是作者手工维护的，而是删除时「未指向 x 的层 span 减 1」与插入时「未触及层 span 加 1」这些增量规则自然保持的结果，`zslDebugVerifyStruct` 会把每个节点的这个值重新数一遍用断言校验。对 `i == 0`：`forward` 是底层下一个节点，`backward` 指向前一个节点，`span` 存 `zskiplistNodeInfo`（层数与内嵌 sds 的偏移）。header 没有 `backward`、没有成员，它的每一层 `forward` 是「该层的第一个节点」，`span` 是该节点在底层序列里的名次（1 起）。


## 机制是什么


跳表是一个**多层单向链表**：最底层（level 0）串起全部节点，上层是稀疏的「快速通道」，每个节点以一定概率出现在上层。查找时从最高层往下走，能一次跳过一整段底层节点。

Redis 的跳表为有序集合提供**按分值排序**的能力：节点的排序键是 `(score, member)`——分值相同时按成员字符串的字典序排。节点还额外维护一个 `span` 字段，记录「从本节点到本层下一个节点之间，底层一共有多少个元素被跨过」，这个计数让「名次」变成可累加的量，从而支持 O(log N) 的排名查询。

**本分支的位置。** 有序集合的大集合在本分支已经改用打包 B+ 树，跳表成了兼容旧数据与旧 RDB 的**遗留编码**——但它仍然被完整支持：`zsetAdd`、`zsetScore`、`zsetDel`、`zsetRank` 都有专门的 skip list 分支，`zsetConvertAndExpand` 也保留着 listpack↔skip list 与 B+ 树↔skip list 的双向转换。此外，ZUNION/ZINTER 的无 STORE 变体仍需要一条真实链接的跳表来产出回复。跳表自身的插入与层级维护在本页；有序集合的命令语义与编码切换在 f05 页。

两个常量定义在 `src/server.h`：`ZSKIPLIST_MAXLEVEL` 为 **32**（注释写「Should be enough for 2^64 elements」），`ZSKIPLIST_P` 为 **0.25**（注释写「Skiplist P = 1/4」）。

### 为什么要跳表、span 是什么

跳表把「有序数组的二分查找」换成「链表上叠加稀疏索引」：第 0 层是完整的有序链表（这里按 `(score, member)` 排序），每往上一层，节点以 1/4 的概率晋升，于是上层节点数约为下层的四分之一。查找从最高层开始：能往前走就走，不能就走下一层——期望比较次数 O(log N)，且不要求任何再平衡操作（不像红黑树 / AVL 要旋转）。

`span` 是 Redis 在经典跳表上加的字段：记录「从本节点到本层下一个节点之间跨过了多少个**底层元素**」。有了它，从上往下查找时每前进一跳就把该层 span 加到累计名次里，就能直接得到目标节点的 1 基名次（`zslGetRank`），以及按名次取第 k 个（`zslGetElementByRank`）。`backward` 指针让跳表还能从尾向前遍历，`zslNthInRange` 的负偏移与 `ZREVRANGE` 都靠它。

### 本分支里的位置：遗留编码

大集合的默认编码已经是打包 B+ 树（f05 页），跳表是**兼容旧数据与旧 RDB 的遗留编码**，但仍然被完整支持：`zsetAdd`/`zsetScore`/`zsetDel`/`zsetRank` 都有 SKIPLIST 分支，`zsetConvertAndExpand` 保留了 listpack↔skip list、B+ 树↔skip list、skip list→B+ 树的双向转换（跳表转 B+ 树走 `zbtreeAppendBatchCreate/Add/Finish` 的无下降 append，因为跳表顺序与无重复由构造保证）。另外 ZUNION/ZINTER/ZDIFF 的无 STORE 变体的临时结果仍是真实链接的跳表，以便按序直接回复。

### 跳表与哈希表的分工

SKIPLIST 编码的 `zset` 由 `dict` 与 `zskiplist` 两份索引组成：`dict` 的键是 `zskiplistNode *`（`zsetDictType` 的 `keyFromStoredKey = zslGetNodeElementForDict` 取出节点内的成员 SDS 做哈希与比较），哈希表负责「成员名 → 节点」的 O(1) 查找；跳表负责「按 (score, member) 排序」与范围、名次、首尾（`ZPOPMIN/ZPOPMAX` 取 `zsl->tail` 或 `header->level[0].forward`）。两者共享同一个节点指针，所以改分、改邻接都只需要跳表内部动作，`dict` 的条目不用动。

## 怎么实现的


**`zslInsert(zsl, score, ele)`** 只有三步，但它的两条前置约定很重要：

- 开头 `serverAssert(!isnan(score))`——分值不能是 NaN。
- 注释明确写着：函数**假定元素不在表里**，「we allow duplicated scores, reinserting the same element should never happen since the caller of zslInsert() should test in the hash table if the element is already inside or not」。也就是说「元素是否已存在」的判定责任在调用方（有序集合编码里就是那个哈希表），跳表自己不查重。
- 注释还写明：成员字符串 `ele` 会被**拷贝**进新节点，调用方保留所有权、可以自行释放。实际由 `zslCreateNode` 完成：它一次性分配「节点固定部分 + level 数组 + 内嵌 sds 缓冲」这一整块内存（注释写明这是「a single allocation containing: node + level[] + embedded sds」），并把内嵌 sds 的偏移量记在节点信息里。

**随机定层：`zslRandomLevel`。** 阈值是 `static const int threshold = ZSKIPLIST_P * RAND_MAX`，level 从 1 开始，`while (random() < threshold) level += 1;` 一直加，最后 `(level < ZSKIPLIST_MAXLEVEL) ? level : ZSKIPLIST_MAXLEVEL` 钳位。因此层级服从 p = 1/4 的幂律分布：约 3/4 的节点只有一层，约 3/16 有两层，依此类推。最低是 1（此时跳表退化成普通链表，查找变成 O(n)），最高是 32。

**接线：`zslInsertNode(zsl, node)`。** 这是跳表插入的核心，分几步：

1. **准备两组辅助数组**：`update[ZSKIPLIST_MAXLEVEL]` 记录每一层上「新节点应当插入到谁之后」，`rank[ZSKIPLIST_MAXLEVEL]` 记录到达该位置时在底层跨过了多少个元素。
2. **自顶向下定位**。从 `x = zsl->header` 出发，`for (i = zsl->level-1; i >= 0; i--)` 逐层下降。每层的 rank 初值是 `i == (zsl->level-1) ? 0 : rank[i+1]`（最高层从 0 开始，其余层承接下一层的计数）；内层用 `while (zslCompareWithNode(score, ele, x->level[i].forward) > 0)` 继续前进，前进时累加 `zslGetNodeSpanAtLevel(x, i)`。循环结束后 `update[i] = x`。
3. **抬高层级**（若新节点的 level 超过当前 `zsl->level`）：对新增的那些层把 `rank[i]` 置 0、`update[i]` 指向 header、并把该层 header 的 span 设为 `zsl->length`（因为此时 header 到末尾跨过了全部元素）；然后 `zsl->level = level`，同时把 header 自身的层数也更新为 level。
4. **接线并维护 span**。对 `i < level` 的每一层：新节点的后继取 `update[i]` 的原后继，`update[i]` 的后继改成新节点；span 更新为 `zslSetNodeSpanAtLevel(node, i, zslGetNodeSpanAtLevel(update[i], i) - (rank[0] - rank[i]))` 与 `zslSetNodeSpanAtLevel(update[i], i, (rank[0] - rank[i]) + 1)`——即新节点继承前驱剩余的跨度，前驱的跨度则缩短为「到新节点为止跨过的元素数 + 1」。
5. **未触及的层**（`i` 从 `level` 到 `zsl->level-1`）：这些层不插入新节点，但它们的跨度计数要加一，`zslIncrNodeSpanAtLevel(update[i], i, 1)`。
6. **回指针**：`node->backward = (update[0] == zsl->header) ? NULL : update[0]`；若新节点有底层后继，就把后继的 backward 指向它，否则 `zsl->tail = node`。
7. `zsl->length++`。

**span 为什么重要。** `zslGetRank` 在下降时直接把每一跳的 span 累加进 rank，得到名次——这正是 span 存在的理由。它是 **1 基**的，源码注释写明「due to the span of zsl->header to the first element」。反过来 `zslGetRankByNode` 从目标节点**向后**走累加 span，再用 `zsl->length - distance_to_end` 反推名次，注释说这样「avoids expensive string comparisons during traversal」。

**改分值的快路径。** `zslUpdateScore` 先判断「改完分值后位置是否不变」——条件是前驱分值小于新分值、且底层后继分值大于新分值。满足就直接改 `node->score` 返回，节点指针不动，因此哈希表里存的指针依然有效，**不需要更新哈希表**；不满足才走慢路径（先按旧分值定位并摘除节点，改分值，再重新插回）。

**删除时的降层。** `zslUnlinkNode` 在摘除节点后有一个 `while (zsl->level > 1 && zsl->header->level[zsl->level-1].forward == NULL)` 循环：最高层空了就把它降掉，并把该层 header 的 span 清零。

### 插入的完整步骤（zslInsert → zslInsertNode）

`zslInsert(zsl, score, ele)`：`serverAssert(!isnan(score))` → `level = zslRandomLevel()` → `node = zslCreateNode(zsl, level, score, ele)` → `zslInsertNode(zsl, node)` → 返回 node。前置约定：成员不在表里（调用方查过哈希表），分值可以重复。`zslInsertNode`：
1. 取 `score`、`ele = zslGetNodeElement(node)`、`level = zslGetNodeInfo(node)->levels`，断言 `!isnan(score)`。
2. `x = zsl->header`，`for (i = zsl->level-1; i >= 0; i--)`：`rank[i] = (i == zsl->level-1) ? 0 : rank[i+1]`；`while (zslCompareWithNode(score, ele, x->level[i].forward) > 0) { rank[i] += zslGetNodeSpanAtLevel(x, i); x = x->level[i].forward; }`；`update[i] = x`。
3. 若 `level > zsl->level`：对 `i ∈ [zsl->level, level)` 置 `rank[i] = 0`、`update[i] = header`、`zslSetNodeSpanAtLevel(header, i, zsl->length)`；然后 `zsl->level = level` 并 `zslGetNodeInfo(header)->levels = level`。
4. 对 `i < level`：`node->level[i].forward = update[i]->level[i].forward`；`update[i]->level[i].forward = node`；`span(node,i) = span(update[i],i) − (rank[0] − rank[i])`；`span(update[i],i) = (rank[0] − rank[i]) + 1`。
5. 对 `i ∈ [level, zsl->level)`：`zslIncrNodeSpanAtLevel(update[i], i, 1)`。
6. `node->backward = (update[0] == header) ? NULL : update[0]`；若 `node->level[0].forward` 非空就把它的 `backward` 指向 node，否则 `zsl->tail = node`；`zsl->length++`。

### 删除与降层（zslUnlinkNode / zslDelete）

`zslDelete(zsl, node)` 用 node 的 `(score, ele)` 从 header 逐层下降求 `update[]`，`serverAssert(x->level[0].forward == node)` 确认命中后调 `zslUnlinkNode` 再 `zslFreeNode`。`zslUnlinkNode(zsl, x, update)` 对每层 `i < zsl->level`：若 `update[i]->level[i].forward == x`，则 `zslIncrNodeSpanAtLevel(update[i], i, zslGetNodeSpanAtLevel(x, i) - 1)` 并把 forward 指向 x 的后继；否则 `zslDecrNodeSpanAtLevel(update[i], i, 1)`。随后修 `backward`（后继的 backward 指向 x->backward，无后继则 `zsl->tail = x->backward`），再 `while (zsl->level > 1 && zsl->header->level[zsl->level-1].forward == NULL) { header 该层 span = 0; zsl->level--; }`，最后 `zsl->length--`。注意 `zslUnlinkNode` 不释放节点——`zslDelete`、`zslDeleteRangeByScore/ByLex/ByRank` 各自决定何时 `zslFreeNode`。

### 改分：zslUpdateScore 快慢路径

快路径见 `边界`；慢路径是「按旧值定位 → `zslUnlinkNode` → `node->score = newscore` → `zslInsertNode`」，复用的是同一个节点（注释：we reuse the same node to avoid dict updates），所以 `dict` 中存的节点指针不变。

### 名次与范围导航

- **`zslGetRank(zsl, score, ele)`**：从 header 逐层下降，`while (zslCompareWithNode(score, ele, x->level[i].forward) >= 0)` 时 `rank += span` 并前进；每层结束后若 `x != header && zslCompareWithNode(score, ele, x) == 0` 返回 rank；返回 0 表示不存在。**1 基**。
- **`zslGetRankByNode(zsl, x)`**：从 x 起 `distance_to_end += span(x, x 的最高层)`，沿 `forward` 走到尾，返回 `zsl->length - distance_to_end`。注释：O(log N) 均摊，且**避免字符串比较**（不需要从 header 按 (score, member) 比较）。
- **`zslGetElementByRank(zsl, rank)`**（及 `zslGetElementByRankFromNode(start, start_level, rank)`）：1 基，逐层用 `traversed + span <= rank` 前进，命中 `traversed == rank` 返回。
- **`zslNthInRange(zsl, range, n, out_rank)`**：n 为 0 基正向偏移、负数为反向偏移（-1 = 范围内最后一个）。先 `zslIsInRange` 用 tail 与首个元素快速判空；正向时先在最顶层向前跳过所有 `score < min`（或 ≤ min 按 `minex`）的节点，记下 `edge_rank` 与「最后一个最高层节点」`last_highest_level_node`；往下逐层把 min 之后的前驱找到；然后若 `n < ZSKIPLIST_MAX_SEARCH(10)` 就从起点沿 `level[0].forward` 逐个走 `n+1` 步，否则 `rank_diff = edge_rank + 1 + n - last_highest_level_rank` 后用 `zslGetElementByRankFromNode(last_highest_level_node, zsl->level-1, rank_diff)` **按名次跳**。负向对称（沿 `backward` 走 `-n-1` 步）。最后查上界并写 `out_rank = edge_rank + n + 1`。`zslNthInLexRange` 同构，比较换成 `zslLexValueGteMin/LteMax`。
- **`zslDeleteRangeByScore / ByLex / ByRank`**：先求起点前驱 `update[]`，再从 `x = x->level[0].forward` 起，`while (x && 条件)`：`next = x->level[0].forward`；`zslUnlinkNode(zsl, x, update)`；`dictDelete(dict, zslGetNodeElement(x))`；`zslFreeNode(zsl, x)`（注释：Here is where x->ele is actually released）；`removed++`；`x = next`。三者条件分别是 `zslValueLteMax(x->score, range)`、`zslLexValueLteMax(x 的成员, range)`、`traversed <= end`（ByRank 的 start/end 是 1 基包含式）。
- **`zslIsInRange` / `zslIsInLexRange`**：先查 `min > max`（或相等且任一 exclusive）直接判空，再看 tail 能否满足下界、首节点能否满足上界——两端各一次 O(1) 的快速判定，空范围不进遍历。

### 调试校验：zslDebugVerifyStruct 检查的不变量

仅供 `zsetTest` 等调用：header 非空且 `sdsoffset == ZSL_OFFSET_NO_ELE`；`level ∈ [1, 32]`；`zsl->level` 以上的 header 层 forward 为 NULL 且 span 为 0；`length > 0` 时最高层 header 的非空；逐节点：`backward == prev`、成员非哨兵、节点层数合法、`(score, member)` 严格递增（相等分值时 `sdscmp(next, x) > 0`）、第 1 层起 forward 非空时 span > 0 且 forward 为空时 span 等于其后节点数；`length` 与实点数一致；tail 校验；各层从 header 累加 span 之和：若该层最后节点是 tail 则和为 length，否则小于 length。

## 一次操作里数据怎么变

### 一次插入：在空表里 ZADD 5 a、再插 3 b

起始：`zsl->length = 0`、`level = 1`、`header->level[i].forward = NULL`、`tail = NULL`。

1. `ZADD` → `zsetAdd` 的 SKIPLIST 分支：`dictFindLink(zs->dict, ele, &bucket)` 没找到；`zslInsert(zs->zsl, 5, "a")`。
2. `zslRandomLevel()`：假设 `random() >= threshold`，返回 1。
3. `zslCreateNode(zsl, 1, 5, "a")`：`node_size = sizeof(zskiplistNode) + 1*sizeof(level)`，`sds_buf_size = hdr+"a"+1`，一块分配；`node->score = 5`，`zslSetNodeInfo(node, 1, sdsoffset)`。
4. `zslInsertNode`：`i = zsl->level-1 = 0`，`rank[0] = 0`；`while (zslCompareWithNode(5,"a", NULL) > 0)`——NULL 是 +∞，比较返回 -1，不前进；`update[0] = header`。`level(1) > zsl->level(1)` 为假。
5. 接线：`node->level[0].forward = header->level[0].forward = NULL`；`header->level[0].forward = node`。
   span：`zslSetNodeSpanAtLevel(node,0, …)` 是空操作（第 0 层没有 span 字段）；`zslSetNodeSpanAtLevel(update[0],0, rank[0]-rank[0]+1)` 同样空操作。未触及层没有（i 从 1 到 0）。`node->backward = NULL`（update[0] 是 header）；`node->level[0].forward` 为空 → `zsl->tail = node`；`zsl->length = 1`。
6. 回到 `zsetAdd`：`dictSetKeyAtLink(zs->dict, znode, &bucket, 1)` 把节点指针挂进哈希表；`out_flags = ZADD_OUT_ADDED`。
7. 插入第二个 `3 b`，假设 `zslRandomLevel()` 返回 3：`level(3) > zsl->level(1)` → 对 i = 1、2：`rank[i] = 0`、`update[i] = header`、`header->level[i].span = zsl->length = 1`（header 到末尾跨过 1 个元素）；`zsl->level = 3`，header 的 `levels = 3`。之后 i=0 那层的接线照旧，i=1、i=2 层的 `node->forward = header->forward = NULL`、`header->forward = node`，span 算出来都是 `1 - 0 = 1`（header 到新节点 1 步）与 `0 + 1 = 1`。`backward`：新节点 `3 b` 的前驱是 header（第 0 层没有任何节点在它前面），`node->backward = NULL`，`node->level[0].forward` 是 `5 a`，于是把 `5 a` 的 backward 指向它；tail 不变（还是 `5 a`）；`length = 2`。

### 一次改分：快路径与慢路径

`ZADD key 5.5 a`（a 现在是 5 分，前后邻居是 NULL 与 b(3)）：`zsetAdd` 找到节点后调 `zslUpdateScore(zsl, nodeA, 5.5)`。快路径检查 `nodeA->backward == NULL`（真）与 `nodeA->level[0].forward == NULL`（真）→ 直接 `nodeA->score = 5.5` 返回，**不碰任何指针与 span**，哈希表条目仍然指向同一个 node。

`ZADD key 1 b`（b 现在是 3 分，backward 是 NULL、forward 是 a(5.5)）：快路径条件 `node->backward == NULL` 为真、`node->level[0].forward->score > newscore`（5.5 > 1）为真 → 也走快路径，只改 `node->score = 1`。这份代码的快路径只比较 `score`（不比较成员名字符串）：在「分值没变、只改成员」的场景不会出现（同一成员分值不变时 `zsetAdd` 根本不调用更新），所以这里不比较成员是安全的。

若 `ZADD key 9 b`：`5.5 > 9` 为假 → 慢路径：从 header 按旧 (3, "b") 逐层下降找到 update[] 并断言命中；`zslUnlinkNode` 先摘除（每层重接前驱的 forward、合并 span，a 的 backward 被改回 NULL，b 空出来的层若空掉会被降掉），`node->score = 9`，再 `zslInsertNode` 按新位置重插（重新算各层前驱与 span，a 变成 b 的后继、tail 改成 b）。node 指针始终不变。

### 一次按名次取节点与一次范围偏移（span 怎么被累加）

`ZRANGE key 100 109 WITHSCORES` 在 SKIPLIST 编码下走 `genericZrangebyrankCommand` 的 `zslGetElementByRank(zsl, llen - start)`（REV 时换算），对应到内部就是从 header 的 `level-1` 往下，每层 `while (x->level[i].forward && (rank + span) <= target)` 就 `rank += span` 并前进；到达 `rank == target` 时返回该节点作为起点，之后沿 `level[0].forward` 走 10 个。`ZRANGEBYSCORE key 10 50 LIMIT 1000 5` 走 `zslNthInRange(zsl, &range, 1000, NULL)`：先在最顶层跳过 `score < 10`（或 ≤ 按开闭）的节点并累加 `edge_rank`，在下面各层把前驱收拢到范围起点前一个节点；因为 `offset(1000) >= ZSKIPLIST_MAX_SEARCH(10)`，它不算 `edge_rank + 1 + 1000` 次下层前进，而是用 `rank_diff = edge_rank + 1 + n - last_highest_level_rank`，再 `zslGetElementByRankFromNode(last_highest_level_node, zsl->level - 1, rank_diff)` **从最高层节点按名次跳**到偏移后的节点。负偏移 `-1`（REV 等）则用 `backward` 指针走。一次范围查询于是只有一次垂直下降加有限次跳跃，不会因为 `LIMIT 1000` 变成线性扫描。


## 边界与常见误解

1. **「跳表自己会查重」——不会。** 源码注释：`zslInsert` 假定元素不在表里（可能分值重复，但同一成员不应重复插入），调用方负责先在哈希表（`dictFindLink`）里查。跳表只保证按 (score, member) 有序。
2. **「跳表节点的成员就是调用方传进来的那个 sds 指针」——不是。** `zslCreateNode` 把成员字节**拷贝**进节点内的内嵌 sds（`sdsnewplacement`），调用方保留自己的那份并可 `sdsfree`——`zsetConvertAndExpand` 里正是先 `sdsnewlen` 再在插入后 `sdsfree(ele)`。
3. **「节点和成员是两次分配」——一次。** 一个 `zmalloc_usable` 拿到 `节点结构 + level[] + sds 头 + 成员 + 结尾 0`，释放时 `zfree_usable` 整块还掉，内嵌 sds 不需要单独 free。
4. **「每层的 span 都存跨度」——第 0 层不是。** 第 0 层的 `level[0].span` 被复用成 `zskiplistNodeInfo`（`sdsoffset` 偏移与 `levels` 层数）；`zslGetNodeSpanAtLevel` 对 level 0 返回「有后继就是 1，否则 0」，所有读写 span 的辅助函数都 `if (level > 0)` 跳过第 0 层。`server.h` 里有 `static_assert` 保证 `zskiplistNodeInfo` 放得进 `level[0].span`。
5. **「header 也有成员」——没有。** header 节点的 `sdsoffset` 是哨兵 `ZSL_OFFSET_NO_ELE`（`UINT16_MAX`），`zslGetNodeElement` 用它 `debugServerAssert` 拒绝；`zslDebugVerifyStruct` 专门校验这一点。
6. **「改分时快路径也按 (score, member) 比较」——不是。** `zslUpdateScore` 的快路径只判 `backward == NULL || backward->score < newscore` 与 `forward == NULL || forward->score > newscore`：新分值严格夹在前后邻居的**分值**之间就直接改 `node->score`。成员没变（改的是分值），且分值严格落在邻居之间时顺序保证成立。
7. **「改分后哈希表要跟着改」——不用。** 慢路径 `zslUnlinkNode` → 改 `score` → `zslInsertNode` 复用的是**同一个节点**（注释：we reuse the same node to avoid dict updates），所以 `dict` 里存的 `zskiplistNode *` 依然有效。
8. **「删除要把层数降回 1」——只降空掉的最高层。** `zslUnlinkNode` 的 `while (zsl->level > 1 && header->level[zsl->level-1].forward == NULL)` 循环把空的顶层逐个降掉并清零该层 span；非空的层不合并、不重排。
9. **「span 是节点数」——是「跨到的下一个节点距离减一」逻辑上的跨度：** 插入时 `新节点 span = 前驱原 span − (rank[0] − rank[i])`、`前驱 span = (rank[0] − rank[i]) + 1`；删除时若该层指向被删节点则 `前驱 span += x 的 span − 1`，否则 `前驱 span −= 1`。`zslDebugVerifyStruct` 的注释给出不变量：某层 forward 非空时 span > 0；forward 为空时 span 等于该节点之后的底层节点数（供 `zslGetRankByNode` 优化用）。
10. **「名次是 0 基」——`zslGetRank` 是 1 基。** 注释写明 `due to the span of zsl->header to the first element`：第一个元素名次为 1，找不到返回 0。`zsetRank` 返回给命令层的 0 基名次是它在 `zslGetRankByNode` 的结果上减出来的。
11. **「zslGetRankByNode 从头遍历」——不是。** 它从给定节点起用它**自己最高层**的 span 向尾跳，累加 `distance_to_end`，返回 `zsl->length - distance_to_end`；注释说这样「避免昂贵的字符串比较」（不需要从 header 重新按 (score, member) 比较）。
12. **「ZSKIPLIST_MAX_SEARCH 这个名字说明搜索最多 10 步」——不是。** 它是 `zslNthInRange` / `zslNthInLexRange` 里「偏移量小就沿底层逐节点走」与「偏移量大就按 rank 从最高层节点跳」的分界常量（`n < 10` 走逐节点）。
13. **「跳表在 32 层就一定够用」——注释写着 Should be enough for 2^64 elements。** 实际层数由 `zslRandomLevel` 的 `while (random() < threshold)` 决定，上限钳到 32。


### 一次 ZREMRANGEBYSCORE 与一次 ZPOPMAX

`ZREMRANGEBYSCORE key 2 5`：`zremrangeGenericCommand(c, ZRANGE_SCORE)` 解析范围（`zslParseRange`），`lookupKeyWrite` 拿到 SKIPLIST 编码的 `zset` → `dictPauseAutoResize(zs->dict)` → `zslDeleteRangeByScore(zs->zsl, &range, zs->dict)`：从 header 逐层下降，`while (x->level[i].forward && !zslValueGteMin(x->level[i].forward->score, range)) x = x->level[i].forward;` 记下 `update[i]`；然后 `x = x->level[0].forward`，只要 `zslValueLteMax(x->score, &range)` 就 `zslUnlinkNode(zsl, x, update)` → `dictDelete(dict, zslGetNodeElement(x))` → `zslFreeNode(zsl, x)`（注释：Here is where x->ele is actually released）→ `removed++` → `x = next`。回到命令层 `dictResumeAutoResize`，若 `dictSize == 0` 就 `dbDelete` 并额外发 `del` 通知，否则 `dictShrinkIfNeeded`；`dirty += deleted`；回删除个数。

`ZPOPMAX key`：`genericZpopCommand` 在 SKIPLIST 分支里取 `zsl->tail`（MAX）或 `zsl->header->level[0].forward`（MIN）；把成员 sds 复制到回复里之后再 `zsetDel` → `zsetRemoveFromSkiplist`：`dictUnlink` → `dictFreeUnlinkedEntry` → `zslDelete(zs->zsl, znode)`——注释说明成员 SDS 共享在跳表里、**必须最后删跳表**才会真正释放；最后 `zsl->length--` 由 `zslUnlinkNode` 完成，空了就把键删掉并发 `del`。批量 `ZPOPMAX key 3` 在 SKIPLIST 编码下是逐条重复这三步。


### 一次 SORT / ZUNION 的 UNIONSTORE 快路径

`ZUNIONSTORE dst 2 a b` 的并集路径先用临时 `zset`（`zslCreate`）按源逐个 `zslInsertNode` 或改分累积，最后若结果不满足 listpack 条件就 qsort 成 `zsetUnionMember{node, hash}` 数组并 `zbtreeAppendBatchCreate/AddWithHash/Finish` 建 B+ 树——跳表节点被释放、`dstobj->encoding = OBJ_ENCODING_BTREE`；若结果小到能装 listpack，则保留跳表链接（`zslInsertNode` 逐条接好），收尾 `zsetConvertAfterBulkInsert` 再把它降成 listpack。这条路径里跳表是并集的**临时累加器**，只有「无 dstkey 的 ZUNION/ZINTER/ZDIFF 回复」才必须保留跳表结构让 `zuiInitIterator` 从 `zsl->tail` 反向遍历。


## 关键取舍


**源码事实：** 层级按 p = 1/4 的幂律分布随机生成，上限 32 层（`src/server.h` 注释说 32 层够 2^64 个元素）。**源码事实：** `span` 计数让名次查询变成可累加的量，是 O(log N) 的来源。**源码事实：** `zslInsert` 拷贝成员字符串进节点内嵌的 sds，调用方仍持有自己的那一份。**源码事实：** `zslUpdateScore` 有「位置不变就原地改分」的快路径，此时不需要动哈希表。**源码事实：** 摘除节点时若最高层空了就降层。**源码事实：** 本分支大集合的默认编码是打包 B+ 树，跳表是遗留编码，但 ZUNION/ZINTER 的无 STORE 变体仍需真实链接的跳表。

**架构推论：** 用随机层级而不是确定性分层，避免了「所有节点挤在一层」或「某几层过密」造成的退化，把查找的期望复杂度稳定在 O(log N)；代价是每次插入都要取随机数，且结构不可预测——这与 B+ 树那种「顺序写、可批量追加」的特性正好相反。**架构推论：** `span` 是把「排名」这一额外查询维度塞进链表结构的代价；没有它，跳表只能沿底层链表逐个数元素，名次查询会退化成 O(n)。**架构推论：** 节点内嵌 sds 的一次性分配，减少了「节点结构 + 字符串」两次分配带来的碎片与指针追逐；代价是节点大小随成员长度变化，删除时不能像分离式结构那样把字符串块还给分配器的通用池。**架构推论：** 跳表的指针追逐对 CPU 缓存不友好，本分支把大集合换成打包 B+ 树正是往「顺序访问 + 缓存友好」的方向走；主核若自研有序索引，应当先按访问模式（范围扫描 vs 随机点查）选结构，而不是照抄 Redis 的历史选择。

### 随机层数 vs 确定性平衡

跳表的选择性分层靠随机数：层数服从 p = 1/4 的几何分布，期望层数 4/3，最大 32。好处是插入/删除只改局部指针与 span，没有任何再平衡的分支；代价是复杂度是「期望」意义下的，且随机源是 `random()`（不是密码学随机）。32 层的上限在工程上足够（注释：Should be enough for 2^64 elements）。

### 单次分配与内嵌 sds

节点、level[] 与成员 sds 做成一个 `zmalloc_usable` 块：减少一次分配与一次指针追逐，且 `zslGetNodeElement` 用 `sdsoffset` 直接算偏移。这条设计被保留在遗留编码里 —— 但它也意味着「成员长度变化」不能原地改，`zslUpdateScore` 只改分值（成员没变），要换成员就必须删节点重插。对比之下 BTREE 把长成员外置（≥320 字节单独分配），短成员内联在叶子记录里。

### 与哈希表共享节点：改分不碰 dict

`zset` 的 `dict` 存的是 `zskiplistNode *`，节点指针不变就意味着字典条目仍然正确。`zslUpdateScore` 因此能原地改分（快路径）或摘了重插（慢路径）而复用节点；删除时则要先从 dict 摘、最后才 `zslDelete`（因为内嵌 sds 在 `zslFreeNode` 时才释放）。这是「两套索引共享一份数据」带来的约定：谁释放成员、谁负责顺序。

### 遗留编码的成本

本分支仍要在 `zsetAdd`/`zsetScore`/`zsetDel`/`zsetRank`/范围/计数/集合运算/扫描里保留 SKIPLIST 分支，每次改语义都要三处对齐（listpack、skiplist、btree）；跳表的指针追逐对缓存不友好，打包 B+ 树用按页分配、位压缩分值与叶子链表回应这一点。源码选择保留而不是删除，是因为旧 RDB 与运行中的旧键仍要读写——这是「兼容性 vs 维护面」的取舍。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_zset.c` | `zslInsert` | 跳表插入入口：断言分值非 NaN、随机定层、建节点（内嵌拷贝成员）、交给 `zslInsertNode` 接线 |
| `src/t_zset.c` | `zslInsertNode` | 自顶向下定位前驱 update[]、抬高层、改 forward、算 span、补 backward、length++ |
| `src/t_zset.c` | `zslUnlinkNode` / `zslDelete` | 每层重接 forward 与 span、修 backward、空掉的最高层降掉；`zslDelete` 额外按旧值定位并整块释放节点 |
| `src/t_zset.c` | `zslUpdateScore` | 快路径只改 `node->score`；慢路径摘除重插并复用同一节点（dict 不必更新） |
| `src/t_zset.c` | `zslGetRankByNode` / `zslGetRank` / `zslGetElementByRank` | 名次：按节点最高层 span 反推、从 header 累加 span（1 基）、按 1 基名次取节点 |
| `src/t_zset.c` | `zslNthInRange` / `zslNthInLexRange` | 范围内第 n 个节点：小偏移逐节点走、大偏移按 rank 从最高层节点跳 |

### 符号与文件对应

- `src/t_zset.c`：`zslCompareWithNode`、`zslGetNodeElement`、`zslGetNodeElementForDict`、`zslCreateHeaderNode`、`zslCreateNode`、`zslCreate`、`zslFreeNode`、`zslFree`、`zslAllocSize`、`zslRandomLevel`、`zslInsertNode`、`zslInsert`、`zslUnlinkNode`、`zslDelete`、`zslUpdateScore`、`zslValueGteMin`、`zslValueLteMax`、`zslIsInRange`、`zslNthInRange`、`zslDeleteRangeByScore`、`zslDeleteRangeByLex`、`zslDeleteRangeByRank`、`zslGetRank`、`zslGetRankByNode`、`zslGetElementByRankFromNode`、`zslGetElementByRank`、`zslParseRange`、`zslParseLexRange`、`zslLexValueGteMin`、`zslLexValueLteMax`、`zslIsInLexRange`、`zslNthInLexRange`、`zslDebugVerifyStruct`；span 辅助 `zslGetNodeSpanAtLevel` / `zslSetNodeSpanAtLevel` / `zslIncrNodeSpanAtLevel` / `zslDecrNodeSpanAtLevel`、`zslGetNodeInfo` / `zslSetNodeInfo`。
- `src/server.h`：`ZSKIPLIST_MAXLEVEL`（32）、`ZSKIPLIST_P`（0.25）、`ZSKIPLIST_MAX_SEARCH`（10）；结构 `zskiplistNodeInfo`、`zskiplistNode`、`zskiplist`、`zset`。
- 调用方：`src/t_zset.c` 的 `zsetAdd`（`dictFindLink` + `zslInsert` / `zslUpdateScore`）、`zsetRemoveFromSkiplist`（`dictUnlink` → `dictFreeUnlinkedEntry` → `zslDelete`，注释说 SDS 在跳表里才真正释放）、`zsetConvertAndExpand`（listpack↔skip list、skip list→btree 的批量 append、btree→skip list 逐条 `zslInsert`）、`zrangeGenericCommand` 系列（`zslNthInRange` / `zslNthInLexRange`）、`zunionInterDiffGenericCommand`（UNIONSTORE 的跳表快路径 `zslInsertNode` / `zslCreateNode` / `dictSetKeyAtLink`）。
- `src/config.c`：`zset-max-listpack-entries`（128）、`zset-max-listpack-value`（64）——决定 listpack 与跳表/B+ 树之间的阈值。

## 参考


- [Redis 源码：t_zset.c](https://github.com/redis/redis/blob/unstable/src/t_zset.c)
- [Redis 文档：有序集合数据类型](https://redis.io/docs/latest/develop/data-types/sorted-sets/)
- [Redis 源码：zset_btree.c](https://github.com/redis/redis/blob/unstable/src/zset_btree.c)

- [Redis 源码：src/t_zset.c（跳表实现与有序集合命令）](https://github.com/redis/redis/blob/unstable/src/t_zset.c)
- [Redis 源码：src/server.h（zskiplistNode / zskiplist 定义与常量）](https://github.com/redis/redis/blob/unstable/src/server.h)
- [Redis 文档：有序集合数据类型](https://redis.io/docs/latest/develop/data-types/sorted-sets/)
- [Redis 命令文档：ZADD / ZRANK / ZRANGE](https://redis.io/docs/latest/commands/zrank/)
- [Redis 源码：src/zset_btree.c（本分支的大集合默认编码）](https://github.com/redis/redis/blob/unstable/src/zset_btree.c)

## 与主核 / AI 的关系

跳表最值得主核借鉴的不是结构本身，而是**span 计数**这个设计：在有序结构里额外挂一个「跨过了多少个元素」的计数器，排名查询就从 O(n) 变成 O(log n)。主核的向量 TopK 如果用平衡树或跳表实现排序，排名（以及按排名取第 k 个）往往是额外需求，span（或树里的子树大小）是把这类需求做进结构的低成本手段。

Redis 自己的演进给主核的启示更直接：**同一个语义要同时支持三种编码，就会出现三份实现、三条退化路径**。本分支的 zset 同时存在 listpack、skip list、B+ tree 三套实现，`zsetAdd`/`zsetScore`/`zsetDel`/`zsetRank` 四个函数都要写三遍——这正是本分支把跳表降级为兼容编码、最终必然要删掉它的原因。主核的多模态存储若一开始就有多种物理布局（行存/列存/向量索引），要预先想清楚「布局是命令的实现细节」还是「布局是数据类型的属性」：前者会像 zset 一样积压三份实现，后者则能让新增布局只影响该类型。

AI 侧若用有序集合承载「向量相似度排序」，Redis 的跳表排序键是 `(score, member)`——分值相同时按成员名排。这意味着**相同相似度的向量顺序是确定的**，但也意味着每次插入都要比较成员字符串，成员名越长比较越贵；若用文档 id 做成员名，长 id 会直接抬高插入成本。
