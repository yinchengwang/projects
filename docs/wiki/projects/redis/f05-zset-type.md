---
project: redis
feature: zset-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_zset.c
    symbols: [zsetAdd, zsetScore, zsetDel, zsetRank, zsetTypeMaybeConvert]
---

# 有序集合类型

<figure class="wiki-viz" data-viz="redis-f05-zset-type" data-kind="flow-chart" data-title="# 有序集合类型"></figure>

## 一句话职责

`src/t_zset.c` 负责有序集合的成员级语义：给成员打分、读分值、删成员、算名次，并决定紧凑编码装不下时该升成哪种通用编码；真正的有序索引有三种实现——listpack、遗留的跳表哈希组合、以及默认的打包 B+ 树。

## 先讲个场景

一个排行榜：运营先 `ZADD board 100 alice 200 bob 300 carol`，三对成员，Redis 建一个 listpack，成员与分值交替排在紧凑数组里，按分值有序。再加入 100 个成员时，命令里的对数（`size_hint`）让 `zsetTypeCreate` 直接建出**打包 B+ 树**（`OBJ_ENCODING_BTREE`）——不是跳表，也不是哈希：它的成员索引是一个按成员哈希定位的小型开放寻址表，有序结构是一棵按 (分值, 成员) 排序的 B+ 树，两者共享同一批成员记录。之后 `ZSCORE board bob` 先在成员索引（小型开放寻址哈希）里按 tag 找到叶子，再读该叶子里的 packed 分值；`ZRANK board bob` 沿父页的子树计数累加得到名次；`ZRANGE board 0 -1` 从树里 seek 到起点，再沿叶子链表一次读完。而 3.2 时代留下来的键仍是 `SKIPLIST` 编码：dict 按成员索引 + 跳表按 (分值,成员) 排序，两套结构共享节点，读写删都有分支。三种编码在 `src/t_zset.c` 里是三个分支，语义由 `zsetAdd` 的输入/输出标志位统一：同样一句 `ZADD board 150 bob`，在 listpack 上是一次线性扫描加删除重插，在跳表上是哈希查节点加改分，在 B+ 树上是一次哈希索引查找加树内更新。

## 数据结构长什么样

### 三个编码对应的 struct

listpack 编码：`robj->ptr` 直接就是那块 listpack，没有别的包装。里面按有序顺序放着成对的条目 `(member, score)`：成员可以是整数条目或字符串条目；分值若能被 `double2ll` 精确表示为整数就用整数条目存，否则用 `d2string` 写成字符串条目（见 `zzlInsertAt`）。`zzlLength(zl)` 就是 `lpLength(zl) / 2`，一对算一个成员。查找靠 `zzlFind`（内部 `lpFind(lp, eptr, ele, sdslen(ele), 1)`，步长 1 只比成员），插入靠 `zzlInsert` 线性扫描找到按 (分值, 成员) 应在的位置再插进去。

SKIPLIST 编码：`robj->ptr` 指向 `zset`，只有两个字段——`dict *dict` 与 `zskiplist *zsl`。`dict` 的键是 `zskiplistNode *`，`zsetDictType` 的键提取回调 `zslGetNodeElementForDict` 把节点里内嵌的成员 SDS 取出来做哈希与比较，所以成员不需要另存一份。`zskiplistNode` 头里是 `double score` 与 `backward`，后面是柔性数组 `level[]`，每层是 `forward` 指针与一个 `unsigned long span`——**第 0 层的 span 被挪用**存 `zskiplistNodeInfo`（`sdsoffset` 与 `levels`），因为第 0 层不需要 span；成员 sds 内嵌在 `level[]` 之后。`zskiplist` 存 `header`、`tail`、`length`、`level` 与 `alloc_size`。哈希表与跳表共享同一批节点，所以改分值只要节点指针不变就不用动 dict。

BTREE 编码：`robj->ptr` 指向 `zbtreeSet`（`src/zset_btree.c`）。字段包括 `zbtScoreNode *score_root`、`zbtScoreLeaf *score_first, *score_last`（叶子双向链表头尾）、`zbtIndexTable member_index`、`zbtIndexRehash *member_rehash`（增量扩容状态）、`zbtScoreLeaf **score_leaf_by_id`（叶子编号→地址）、`unsigned long length`、`size_t alloc_size`、`uint32_t member_revision` 等。`zbtScoreNode` 头里有 `parent`、`uint64_t subtree`（子树元素数，名次搜索用）、`uint8_t count`（叶子的元素数或内部页的孩子数）、`uint8_t isleaf`，以及只在叶子上用的 `score_shift`、`has_external`、`moved_out`、`index_resize`。叶子 `zbtScoreLeaf` 是单次分配的一整页：头部之后依次是 bit-packed 的分值、`uint16_t` 偏移数组、一字节的 tag（hash 高位）、空闲空间、以及从分配尾部向前增长的成员记录。内部页 `zbtScoreInner` 最多 32 个孩子，带 `max_score[]`。成员索引每个桶 8 槽，每槽一字节 tag 加一个叶子 id（先 16 位，太宽后增为 32 位）；空槽 tag 为 0，删除的槽留 tag 并用保留 id 当墓碑。

### 配置与常量

`zset-max-listpack-entries` 默认 128、`zset-max-listpack-value` 默认 64（`src/config.c`，别名 `zset-max-ziplist-*`）。常量：`ZBT_SCORE_LEAF_MAX = 96`、`ZBT_SCORE_LEAF_BYTES = 4095`、`ZBT_SCORE_INNER_MAX = 32`、`ZBT_INDEX_BUCKET_ITEMS = 8`、`ZBT_EXTERNAL_MEMBER_AT = 320`（长度 ≥ 320 字节的成员单独分配，叶子记录里存指针 + 长度 + hash）、`ZBT_SCORE_BATCH_SIZE = 16`、`ZSKIPLIST_MAXLEVEL = 32`、`ZSKIPLIST_P = 0.25`。


### 三套编码的对比与 zsetTypeOps 的位置

与集合类型的 `setTypeOps` 函数指针表不同，有序集合没有一张统一的「编码操作表」：`zsetAdd`/`zsetScore`/`zsetDel`/`zsetRank`/`zsetLength` 各自 `if (encoding == LISTPACK) ... else if (SKIPLIST) ... else if (BTREE) ...`（未知编码 `serverPanic("Unknown sorted set encoding")`）。三种编码的物理布局与职责对照如下：

| 编码 | `robj->ptr` | 成员索引 | 有序结构 | 范围扫描 | 改分 |
|---|---|---|---|---|---|
| LISTPACK | listpack | 无（线性 `lpFind`） | 数组本身按 (score, member) 排好 | `lpSeek` 定位 + `zzlNext/Prev` | 删了重插 |
| SKIPLIST | `zset{*dict, *zsl}` | `dict`（键是 `zskiplistNode *`） | 跳表 `zskiplist`，节点内嵌成员 SDS | `zslNthInRange` + `forward`/`backward` | `zslUpdateScore`，节点指针不变 |
| BTREE | `zbtreeSet` | 8 槽桶的开放寻址表，只存 1 字节 tag + 叶子 id | 按页分配的 B+ 树，叶子双向链接 | `zbtreeIteratorSeekScore/Lex/Rank` + `zbtreeIteratorNext` | `zbtreeUpdateScore`，可原位只改 packed 字段 |

`ZSKIPLIST_MAXLEVEL = 32`、`ZSKIPLIST_P = 0.25` 决定跳表的层数与晋升概率；`ZBT_SCORE_LEAF_MAX = 96` 与 `ZBT_SCORE_LEAF_BYTES = 4095` 是叶子页的元素数与字节数双阈值。

### 成员索引：小哈希表里为什么只存 tag 与叶子编号

BTREE 的成员索引（`zbtIndexTable member_index`）是开放寻址哈希：每个桶 `ZBT_INDEX_BUCKET_ITEMS = 8` 槽，每槽先是一个字节的 tag（成员哈希的高位片段），再是一个叶子 id；满 `ZBT_INDEX_WIDE_ID_AT` 个叶子后桶从 16 位 id 扩成 32 位 id（`zbtIndexBucket16` 32 字节、`zbtIndexBucket32` 48 字节）。查找时先用完整 32 位哈希算出 home 桶与 tag，比较 tag 不同的槽可以直接跳过、不必读叶子；tag 命中的才用 `zbtIndexFind` 读出叶子再 `zbtCompareElements` 比对。索引项不存成员指针、不存完整哈希、也不单独分配——它只是一个位置提示，真正的成员记录在叶子里。表以 7/8 的装载上限增量扩容：`member_rehash` 非空表示扩容进行中，一次迁移一个完整的分数叶子；叶子记录里记着 `index_resize` 序号，查表时据此知道该去旧表还是新表找。叶子分裂/合并/整理时地址可能变，所以有 `score_leaf_by_id` 数组与 `member_revision` 版本号——`position` 这类暂存指针只在版本仍匹配时可用。

## 机制是什么


有序集合是「成员 → 分值」的映射，同时按分值排序，成员唯一。与哈希不同，它多了两个维度：**分数**和**名次**。命令层对外是 ZADD/ZSCORE/ZREM/ZRANK 这一族，内部则按编码分派。

**这个分支的内部编码有三套**，这一点必须先说清楚，否则后面的判据会读不懂：

- **listpack**：成员与分值交替排在紧凑数组里，适合小集合。
- **skip list**：成员挂在跳表上、同时在一个哈希表里按成员名索引——这是 Redis 长期以来的「通用编码」。
- **B+ tree**（`OBJ_ENCODING_BTREE`）：本分支新增的打包 B 树，**它是集合变大时的默认去向**。

也就是说：`zsetTypeMaybeConvert` 把 listpack 升成的是 **B+ 树**，不是跳表。跳表在这份代码里是**兼容旧数据与旧 RDB 的遗留编码**，仍然被完整支持（读、写、删、名次都有分支），只是不再是自动升级的目标。跳表自身的插入与层级维护属于 f06 页；本页讲有序集合的命令语义与编码切换判据。

### 三个维度的访问路径

有序集合的语义可以总结成三个问题，每个问题在三种编码下都有不同实现路径：

1. **给定成员，分值是多少**（`zsetScore`）——listpack 线性 `lpFind`；SKIPLIST 走 `dictFind` 拿节点读 `score`（O(1)）；BTREE 先经成员索引（开放寻址哈希，8 槽桶）找到叶子编号与位置，再读 packed 分值。`zmscoreCommand` 对 BTREE 还支持按 `ZBT_SCORE_BATCH_SIZE = 16` 一批的 `zbtreeScores`，返回位掩码。
2. **给定 (score, member)，它在有序序列的哪里**（`zsetRank`）——BTREE 用 `zbtreeRank`：索引查叶子与位置，再沿 `parent` 累加所有左兄弟的 `child_count` 得到 0 基名次；SKIPLIST 用 `zslGetRankByNode` 从节点向后累加 span；listpack 从头数。
3. **给定分值或名次区间，范围内的成员有哪些**（`ZRANGE`/`ZCOUNT`/`ZREMRANGEBY*`）——BTREE 用 `zbtreeIteratorSeekScore`/`SeekRank`/`SeekLex` 定位起点，再沿叶子 `next`/`prev` 链表顺序读；`zbtreeCountByScore` 用两个边界 rank 相减。

**编码转换的判据只有两处**：新建对象的 `zsetTypeCreate(size_hint, val_len_hint)`（两个提示都在阈值内才建 listpack），以及 `zsetAdd` 里 listpack 插入前对成员数/成员长度/`lpSafeToAdd` 的检查（任一超限就 `zsetConvertAndExpand` 成 BTREE 再继续插）。`zsetTypeMaybeConvert` 只是 `ZADD` 命令层的提前转换提示，`zsetConvertAfterBulkInsert` 是批量插入后的显式收尾。

## 怎么实现的


**编码切换判据：`zsetTypeMaybeConvert(zobj, size_hint)`。** 规则只有一条：对象是 listpack 且 `size_hint > server.zset_max_listpack_entries`，就 `zsetConvertAndExpand(zobj, OBJ_ENCODING_BTREE, size_hint)` 并返回 1（表示发生了转换）；其余情况返回 0。**非 listpack 编码走这条函数等于什么都不做**——这是它的退化路径。

它的调用者是 `zaddGenericCommand`：键已存在时用 `elements`（本次命令里的 score-member 对数）作为 size_hint。键不存在时走另一条路 `zsetTypeCreate(size_hint, val_len_hint)`——两个提示都在阈值内（`zset_max_listpack_entries` 与 `zset_max_listpack_value`）就建 listpack 对象，否则直接建 B+ 树对象。

两个阈值来自配置项，源码默认值在 `src/config.c`：`zset-max-listpack-entries` 默认 **128**，`zset-max-listpack-value` 默认 **64**。

**写入：`zsetAdd(zobj, score, ele, in_flags, out_flags, newscore)`。** 输入标志是 `ZADD_IN_INCR`/`ZADD_IN_NX`/`ZADD_IN_XX`/`ZADD_IN_GT`/`ZADD_IN_LT`，输出标志是 `ZADD_OUT_NAN`/`ZADD_OUT_ADDED`/`ZADD_OUT_UPDATED`/`ZADD_OUT_NOP`。返回值 1 表示成功，0 表示出错（目前只可能是分值算出 NaN）。

开头第一件事是判 NaN：入参就是 NaN 时置 `ZADD_OUT_NAN` 直接返回 0——**与其它选项无关，NaN 优先报错**。之后按编码分派：

- **listpack**：用 `zzlFind` 按成员名找。找到时：NX → `ZADD_OUT_NOP` 返回；INCR 时把 `curscore` 加到 score 上并再判一次 NaN；GT/LT 条件不满足（`score >= curscore` 或 `score <= curscore`）→ NOP 返回；最后若 `score != curscore` 就 `zzlDelete` 再 `zzlInsert`（**listpack 改分值是删除重插**，置 UPDATED），否则什么都不做。没找到且不是 XX 时，先做溢出检查：`zzlLength(o->ptr)+1 > server.zset_max_listpack_entries`、`sdslen(ele) > server.zset_max_listpack_value`、或 `!lpSafeToAdd(o->ptr, sdslen(ele))`——任一成立就 `zsetConvertAndExpand(zobj, OBJ_ENCODING_BTREE, zsetLength(zobj) + 1)`，**然后落到 B+ 树分支继续**；否则 `zzlInsert` 并置 ADDED。XX 且成员不存在 → NOP。
- **skip list**：用 `dictFindLink` 一次拿到桶与链接。找到时语义与 listpack 一致，唯一区别是改分值走 `zslUpdateScore` 而不是删了重插——源码注释写明「we did not remove the original element from the hash table, so we don't need to update the dict - the node pointer stays the same」。没找到且不是 XX 时 `zslInsert(zs->zsl, score, ele)` 建跳表节点，再 `dictSetKeyAtLink(zs->dict, znode, &bucket, 1)` 挂进哈希表。
- **B+ tree**：用 `zbtreeFindForAdd` 找位置，找到则 `zbtreeUpdateScore`，没找到则 `zbtreeInsertNew`。语义与前两者一致。

**读分值：`zsetScore(zobj, member, score)`。** 三条路径：listpack 用 `zzlFind`；skip list 用 `dictFind` 拿到哈希表项、取出跳表节点的 `score` 字段；B+ 树用 `zbtreeScore`。对象或成员为 NULL、或成员不存在，一律返回 `C_ERR`。

**删成员：`zsetDel(zobj, ele)`。** listpack 走 `zzlFind` + `zzlDelete`；skip list 走 `zsetRemoveFromSkiplist`；B+ 树走 `zbtreeDelete`。`zsetRemoveFromSkiplist` 里的顺序有明确要求：先 `dictUnlink` 摘出哈希表项、`dictFreeUnlinkedEntry` 释放它，再 `zslDelete` 删跳表节点——源码注释写明「deleting from the skiplist actually releases the SDS string representing the element, which is shared between the skiplist and the hash table, so we need to delete from the skiplist as the final step」。

**算名次：`zsetRank(zobj, ele, reverse, output_score)`。** 名次是 **0 基**的（源码注释：第一元素名次 0，第二 1，直到 length-1）。三条路径的算法完全不同：

- **listpack**：`lpSeek` 从头开始线性遍历，用 `lpCompare` 逐个比对，`rank` 从 1 开始计数，找到后按 `reverse` 决定返回 `llen - rank` 还是 `rank - 1`。也就是紧凑编码下的名次是 **O(n) 线性扫描**。
- **skip list**：先 `dictFind` 拿节点，再 `zslGetRankByNode` 算名次。这个函数从节点**向后**走，累加每跳的 span，最后用 `zsl->length - distance_to_end` 反推名次，源码注释说这是 O(log N) 均摊且「避免昂贵的字符串比较」。
- **B+ 树**：`zbtreeRank`。

成员不存在时统一返回 **-1**。

**批量插入后的回调编码。** `zsetConvertAfterBulkInsert` 在 RDB 载入与 ZUNIONSTORE 批量插入后被调用：若结果集合能装进 listpack 就 `zsetConvert(zobj, OBJ_ENCODING_LISTPACK)`；否则若当前还是 skip list 就 `zsetConvert(zobj, OBJ_ENCODING_BTREE)`。

### ZADD 的 NX/XX/GT/LT 条件与 NaN

`zsetAdd(zobj, score, ele, in_flags, out_flags, newscore)` 的第一行是 `isnan(score)` → 置 `ZADD_OUT_NAN` 返回 0。之后按编码进入三个分支，但结构相同：

- **找到成员**：`nx` → 置 `ZADD_OUT_NOP` 返回；`incr` → `score += curscore`，若新分是 NaN → 置 `ZADD_OUT_NAN` 返回 0；`lt && score >= curscore` 或 `gt && score <= curscore` → NOP；若新分值等于旧分值则什么都不做（不置 ADDED/UPDATED），否则更新并置 `ZADD_OUT_UPDATED`。
- **没找到成员**：`xx` → NOP 返回；否则插入并置 `ZADD_OUT_ADDED`。listpack 在这里检查上限：`zzlLength + 1 > max_entries`、`sdslen(ele) > max_value`、`!lpSafeToAdd`，任一成立就转 BTREE 后落到 BTREE 分支继续（转换后的插入不再走 listpack 检查）。

三种编码的更新与插入函数：listpack 是 `zzlDelete` + `zzlInsert`；SKIPLIST 是 `dictFindLink` + `zslUpdateScore`（或 `zslInsert` + `dictSetKeyAtLink`）；BTREE 是 `zbtreeFindForAdd` + `zbtreeUpdateScore`（或 `zbtreeInsertNew`）。返回值：1 成功、0 仅表示 NaN——NOP 也算「成功」返回 1。

### 命令层：zaddGenericCommand

选项解析：`nx`/`xx`/`ch`/`incr`/`gt`/`lt` 不区分大小写；score-member 必须成对且非空。校验：`nx && xx`、`gt && nx`、`lt && nx`、`gt && lt` 报语法错误；`incr` 时 `elements > 1` 报错。**先把全部分值用 `getDoubleFromObjectOrReply` 解析到 `scores` 数组**（注释：either all or none of the elements are added），再 `lookupKeyWrite` + `checkType`。键不存在且带 xx 直接回 0；键不存在则 `zsetTypeCreate(elements, sdslen(argv[scoreidx+1]->ptr))` 并 `dbAdd`；存在则 `converted = zsetTypeMaybeConvert(zobj, elements)`。循环 `zsetAdd`：返回 0 → `addReplyError(c, "resulting score is not a number (NaN)")` 并 goto cleanup。结束后 `converted` 则 `zbtreeShrinkToFit`；`dirty += added + updated`；`updateKeysizesHist`；回复 `incr ? (processed ? addReplyDouble(score) : null) : (ch ? added + updated : added)`；`added || updated` 时 `keyModified` + 通知 `zadd`（`zincrbyCommand` 用 `ZADD_IN_INCR`，通知 `zincr`）。

### 查询：范围、计数、名次

- **`zsetRank(zobj, ele, reverse, output_score)`**：listpack 从 `lpSeek(zl, 0)` 起用 `lpCompare` 逐对扫描，`rank` 从 1 数，返回 `reverse ? llen - rank : rank - 1`；SKIPLIST 是 `dictFind` + `zslGetRankByNode`（从节点 top level 向尾跳，累加 span 得 `distance_to_end`，返回 `zsl->length - distance_to_end`，注释说 O(log N) 均摊且避免字符串比较）；BTREE 是 `zbtreeRank`→`zbtScoreRank(leaf, pos)`（沿 parent 累加左兄弟的 `child_count`）。都不存在返回 `-1`。`zrankGenericCommand` 接受可选的 `WITHSCORE`，带它时回 `[rank, score]` 两元素数组。
- **`ZCOUNT`**：listpack 从 `zzlFirstInRange` 逐个走到超出上界；SKIPLIST 用 `zslNthInRange(zsl, &range, 0, &rank)` 与 `-1` 两次取首尾 rank 相减；BTREE 直接 `zbtreeCountByScore`（`zbtScoreRankForBound` 算插入位次之差）。`ZLEXCOUNT` 同构（`zslNthInLexRange` / 两次 `zbtreeIteratorSeekLex` 的 rank 差 + 1）。
- **范围输出**：`zrangeGenericCommand` 统一解析 `WITHSCORES`/`LIMIT`/`REV`/`BYSCORE`/`BYLEX` 与范围参数（`zslParseRange`/`zslParseLexRange`），`REV` 时交换 min/max 位置；查询结果经 `zrange_result_handler` 发出去——CLIENT 实现直接 `addReply*`，INTERNAL（`ZRANGESTORE`）实现把结果写进新对象。`genericZrangebyrankCommand` 在 BTREE 上用 `zbtreeIteratorSeekRank` + `zbtreeIteratorNext(reverse)`；分数/字典序范围用 `zbtreeIteratorSeekScore`/`SeekLex`，有 `LIMIT offset` 时算好目标 rank 再 `zbtreeIteratorSeekRank` 重新定位。**`ZRANGESTORE` 的快路径**：当方向不反转、源与目标都是 BTREE 时，`zrangeResultEmitCBufferForStore` 走 `zbtreeAppendBatchCreate/Add`——源有序且无重复，可以无下降批量追加；源是 listpack 时仍走 `zsetAdd` 逐条检查。

### 删除与集合运算

- **`zremCommand`**：逐成员 `zsetDel`；SKIPLIST 编码先 `dictPauseAutoResize`，删完再 `dictResumeAutoResize` + `dictShrinkIfNeeded`；删到长度 0 就 `dbDeleteSkipKeysizesUpdate` 并发 `del` 通知；否则发 `zrem` 通知、更新直方图、`keyModified`；`dirty += deleted`。
- **`zremrangeGenericCommand`**：按 `ZRANGE_RANK`/`SCORE`/`LEX` 分派到各编码的批量删（listpack 的 `zzlDeleteRangeBy*`、skiplist 的 `zslDeleteRangeBy*`、btree 的 `zbtreeDeleteRangeByRank/ByScore` 与 lex 转 rank 的删除）。
- **`zunionInterDiffGenericCommand`**：源可为 SET 或 ZSET（有成员过期的 SET 被拒绝）。交集：按基数升序排源、从最小源开始 `zuiNext` 遍历、其余源 `zuiFind`；`zinterCanBatch`（其余源全为 BTREE 且 > 1 个）时每批 8 个成员一次 `zbtreeScoresRawWithHash` 取位掩码。并集：建临时跳表 `dstobj`，逐源加权合并；`ZUNIONSTORE` 若结果装不进 listpack 就把它 qsort 后直接 `zbtreeAppendBatch*` 建成 BTREE（`union_built_as_btree`），否则仍用跳表。差集：`zsetChooseDiffAlgorithm` 按两套估算工作量选 `zdiffAlgorithm1`（遍历第一源、逐个查被减源）或 `zdiffAlgorithm2`（先把第一源全放进目标、再逐源删掉命中的成员）；任一被减源与第一源同对象时结果为空。权重与聚合：`zuiWeightedScore` = `aggregate == COUNT ? weight : weight * score`（NaN 归 0），`zunionInterAggregate` 做 SUM/MIN/MAX（SUM 遇 NaN 归 0）。带 `dstkey` 收尾 `zsetConvertAfterBulkInsert` + `setKey` + 通知 `zunionstore`/`zinterstore`/`zdiffstore`；空结果回 0 并删目标键。
- **`zrandmemberWithCountCommand`**：无 count 或 count 为负时单元素的随机取样：SKIPLIST 用 `dictGetFairRandomKey`，listpack 用 `lpRandomPair`，BTREE 用 `zsetTypeRandomElement`（`zbtreeIteratorSeekRank(randomULong() % size)`）。带正 count：count ≥ size 直接返回整个集合；BTREE 在 `count * ZRANDMEMBER_SUB_STRATEGY_MUL(3) > size` 时倒序做 selection sampling（按 `needed/remaining` 概率选），否则建临时 dict 去重直到取够。
- **`zscanCommand`**：`scanGenericCommand` 对哈希编码走 `dictScan`，对 ZSET 的 BTREE 走 `zbtreeScan(zs, cursor, count, cb, &data)`——两张索引表同时推进的游标，`COUNT` 只是提示。
- **`zpopMinMaxCommand` / `ZMPOP`**：BTREE 用 `zbtreeDeleteEdge(zs, reverse)` 删首尾（不按名字查），批量时读剩余条数后用 `zbtreeDeleteRangeByRank` 一次删一段；listpack/skiplist 复制出成员后走 `zsetDel`。

## 一次操作里数据怎么变

### 一次把 listpack 撑爆的 ZADD

设 `zset-max-listpack-entries = 128`、`zset-max-listpack-value = 64`。键 `board` 现在是 listpack 编码，有 126 个成员。客户端发 `ZADD board 30 dave 40 erin`。

1. `zaddGenericCommand` 解析选项（无）与参数：`elements = 2`，`scoreidx` 指向第一个分值；先用 `getDoubleFromObjectOrReply` 把 `30`、`40` 解析进 `scores[2]`——这一步之后才动数据。
2. `lookupKeyWrite` 找到键，`checkType(... OBJ_ZSET)` 通过。键存在，于是 `converted = zsetTypeMaybeConvert(zobj, 2)`：`size_hint = 2`，`2 > 128` 为假，返回 0——**这一次不转**。
3. 循环 `zsetAdd(zobj, 30, "dave", 0, &out_flags, NULL)`：listpack 分支 `zzlFind` 没找到；不是 XX；插入前检查 `zzlLength + 1 = 127 > 128` 为假、`sdslen("dave") <= 64`、`lpSafeToAdd` 通过，于是 `zzlInsert` 按 (30, "dave") 应在的位置插进去，`out_flags = ZADD_OUT_ADDED`。
4. 第二条 `zsetAdd(zobj, 40, "erin", ...)`：`zzlFind` 没找到；插入前检查 `zzlLength + 1 = 128 > 128` 为假——**边界是「大于」**，128 个仍留在 listpack。若命令里再多一对，`129 > 128` 成立，`zsetConvertAndExpand(zobj, OBJ_ENCODING_BTREE, zsetLength + 1)` 把 128 个成员逐个读出（`zzlGetScore` + 解码成员）、按 `(score, member)` 用 `zbtreeInsertNewRaw` 插进新树，然后释放 listpack，落回 B+ 树分支继续插入。
5. 回到命令层：两个都非 NOP 所以 `added = 2`；`converted` 为 0 不调 `zbtreeShrinkToFit`；`dirty += 2`；`updateKeysizesHist` 更新长度直方图；`notifyKeyspaceEvent(NOTIFY_ZSET, "zadd", ...)`；回复整数 2。

若客户端发一条 `ZADD board 1 a 2 b 999999999999999999999 x` 这种「第三个分值解析失败」的命令，解析在循环之前就报错返回，前两对不会生效；但若是 `ZINCRBY` 让某个成员的新分值算出 NaN，则前面已经执行的对保留，命令回 `resulting score is not a number (NaN)`。

### 一次 ZADD 把已有成员的分数改成新值

`ZADD board 35 alice`（alice 现在是 30 分）：`zaddGenericCommand` 找到键，`zsetTypeMaybeConvert(zobj, 1)` 不转（已不是 listpack 时它直接返回 0）。`zsetAdd`：
- **BTREE**：`zbtreeFindForAdd` 用成员哈希在索引里找到 `score_leaf`、`score_pos` 并填 `position`；`zbtreeUpdateScore(zs, ele, 35, &position)` 先试快路径 `zbtScoreUpdateInPlace`：新 (35, "alice") 仍严格落在前后邻居之间，且叶子的 base/shift/width 能精确表示 35 → 只改一个 packed 字段，若它在叶子末尾还要沿父页更新 `max_score[]`；否则走慢路径「从旧叶删 → 按 (35, "alice") 插到新位置 → 若换了叶子则 `zbtIndexMove` 改索引项指向」，**哈希槽不动**。`out_flags = ZADD_OUT_UPDATED`。
- **SKIPLIST**：`zslUpdateScore(zsl, node, 35)`：若 `node->backward->score < 35` 且 `node->level[0].forward->score > 35` 直接改 `node->score`；否则 `zslUnlinkNode` → 改 score → `zslInsertNode`，节点指针不变，所以 `dict` 的条目不用改。
- **listpack**：`zzlDelete` 删掉 (30, "alice") 两项，再 `zzlInsert` 按新分值找位置插入。

回复：不带 CH 时回 0（新增数），带 CH 时回 1（added + updated）。

### 一次 ZINTER 与一次 ZUNIONSTORE

`ZINTER 2 a b WEIGHTS 2 3 AGGREGATE MAX WITHSCORES`：`zunionInterDiffGenericCommand` 解析 `setnum`、逐键 `lookupKeyRead`、校验类型（ZSET 或 SET；带成员过期的 SET 直接报 `operation not supported on a set with member expirations`）、解析权重与聚合；然后把源数组按 `zuiCompareByCardinality` 升序 `qsort`，从最小源用 `zuiInitIterator` 开始遍历（**ZSET 按逆序**，注释说是为了让插进新结构更高效），对每个成员在其余源里 `zuiFind`；若其余源全是 BTREE 且个数 > 1 走 `zinterCanBatch` 的批量路径（每批 `ZINTER_BATCH = 8`，哈希缓存进 `zuiMemberHash`，一次 `zbtreeScoresRawWithHash` 查完，命中位掩码）；全部命中才算交集成员，分值 `zuiWeightedScore(score, weight, agg) * weight` 后 `zunionInterAggregate` 合并。无 `dstkey` 时结果放在一个临时跳表 `dstobj` 里，最后遍历它回复（WITHSCORES 在 RESP2 展平、RESP3 嵌套二元组），然后释放。

`ZUNIONSTORE dst 2 a b`：并集先 `dictExpand(dstzset->dict, zuiLength(last))`，逐个源成员加权后 `dictFindLinkWithHash` 合并；**若结果装不进 listpack**（成员数或长度超阈值），把收集到的 `members[]` 按 `zsetUnionMemberScoreCompare`（score 再 `sdscmp`）`qsort`，再 `zbtreeAppendBatchCreate/AddWithHash/Finish` 一次性建出 B+ 树，`union_built_as_btree = 1`；否则走正常的跳表链接。收尾 `zsetConvertAfterBulkInsert` 对非 BTREE 构建的结果再判一次能否降回 listpack，`setKey` 并回结果长度。

## 边界与常见误解

1. **「大集合默认还是跳表」——不是。** 本分支把通用编码换成了打包 B+ 树（`OBJ_ENCODING_BTREE`）：`zsetTypeCreate` 的两个提示（成员数、首个成员长度）任一超阈值就直接 `createZsetBtreeObject()`；`zsetTypeMaybeConvert` 把 listpack 升级成 **BTREE**。`SKIPLIST` 只在读旧数据 / 旧 RDB、以及 ZUNION/ZINTER/ZDIFF 的临时结果和 REPL 回复路径上出现。
2. **「ZADD 超阈值就立刻转编码」——不一定。** `zsetTypeMaybeConvert` 用的 `size_hint` 是**本次命令的参数对数**，不是集合长度：往一个已有 100 个成员的 listpack 里 `ZADD` 1 个成员，`size_hint = 1`，不会触发转换；真正的转换发生在 `zsetAdd` 里，当 `zzlLength + 1 > max_entries` 或成员长度 > `max_listpack_value` 或 `lpSafeToAdd` 失败时。
3. **「阈值是 ≥」——是 `>`。** 126 个成员再加 2 个正好 128，仍留在 listpack；129 才转。
4. **「转换后 hint 用不上了，多预分配的内存会浪费」——会收回。** `zsetConvertAndExpand` 按 `cap` 预分配成员索引，`zaddGenericCommand` 在 `converted` 为真时调用 `zbtreeShrinkToFit` 把多余的槽位收掉（若正在扩容则先推完扩容）。
5. **「ZADD 中途出错会回滚」——不会。** 分值**解析**阶段失败时命令没动数据（全部解析在循环之前）；但逐条执行时若某个 `zsetAdd` 返回 0（算出 NaN），命令回 `resulting score is not a number (NaN)` 并 goto cleanup，**前面已经执行完的对保留**。
6. **「NaN 只影响 INCR」——不是。** `zsetAdd` 开头就判 `isnan(score)`，置 `ZADD_OUT_NAN` 返回 0，与 NX/XX/GT/LT 无关。
7. **「GT/LT 与 NX/XX 可以任意组合」——不行。** `nx && xx`、`gt && nx`、`lt && nx`、`gt && lt` 都报语法错误；`xx` 与 `gt`/`lt` 可以并用。
8. **「改分值要删了重插成员」——只有 listpack 编码是这样。** SKIPLIST 走 `zslUpdateScore`（节点指针不变，dict 不用动），BTREE 走 `zbtreeUpdateScore`（哈希槽不动，只在有序树上换位置，能原位时只改一个 packed 字段）。
9. **「跳表节点删哈希表项就能释放成员」——不能。** 成员 SDS 内嵌在节点里、哈希表与跳表共享它；`zsetRemoveFromSkiplist` 必须先 `dictUnlink`/`dictFreeUnlinkedEntry`、最后 `zslDelete` 才真正释放。
10. **「ZSCORE 对不存在的成员会报错」——返回 null。** `zsetScore` 返回 `C_ERR`，`zscoreCommand` 回 `addReplyNull`（RESP2 为 null bulk）。
11. **「ZRANK 不存在时是 0」——是 -1。** 名次是 0 基（第一个元素 0），不存在返回 -1；带 WITHSCORE 时回 `[rank, score]`。
12. **「B+ 树在范围查询里每个元素都从根搜一遍」——不是。** `zbtreeIteratorSeekScore` 定位到起点后，`zbtreeIteratorNext` 只沿叶子里的 `next`/`prev` 链表前进，一次树搜索后顺序读。
13. **「ZREM 删光成员后键还在」——不会。** `zremCommand` 在长度归零时 `dbDeleteSkipKeysizesUpdate` 并额外发 `del` 通知。
14. **「SKIPLIST 的查找是跳表复杂度」——成员查找是 O(1) 哈希。** 跳表只负责按 (score, member) 排序与范围；成员 → 分值的查找走 `dictFind`。
15. **「跳表的 span 每层都有」——第 0 层没有。** 第 0 层的 `span` 存的是 `zskiplistNodeInfo`（`sdsoffset`/`levels`），`zslSetNodeSpanAtLevel` 之类辅助函数明确 `if (level > 0)`。


### 补充：一个误解与一条建议

**误解：** 「ZSET 的值只能是数字」。分值必须是 double（`zsetAdd` 拒收 NaN），但成员可以是任意二进制安全字符串——把成员当「键的名字」、把分值当「权重」是唯一被强制的约束。**建议：** 把成员放进 `ZRANGESTORE` 之类的批量路径前，先确认源是否有序无重复（BTREE 的 append 批处理只接受有序输入，listpack 源会走逐条 `zsetAdd` 检查路径）。
## 关键取舍


**源码事实：** 本分支的大集合默认编码是 **B+ 树**，跳表是兼容旧数据/旧 RDB 的遗留编码，但读写删与名次在三条路径上都被完整支持。**源码事实：** 同一语义在三种编码下有三种实现：改分值在 listpack 上是「删了重插」，在 skip list 上是 `zslUpdateScore`（节点指针不变，不用动哈希表），在 B+ 树上是 `zbtreeUpdateScore`。**源码事实：** listpack 下的名次是线性扫描 O(n)，skip list 与 B+ 树是 O(log N)。**源码事实：** skip list 删除时哈希表与跳表的摘除顺序不可颠倒，因为两者共享同一份成员 SDS。**源码事实：** `zsetTypeMaybeConvert` 的 hint 是「本次命令的参数对数」，可能重复也可能被 NX/XX/GT/LT 跳过，因此转换后需要 `zbtreeShrinkToFit` 收回多预分配的槽位。

**架构推论：** 用「同语义、三实现」的方式兼容旧编码，让升级路径与降级路径都能被显式触发（RDB 载入路径上的 `zsetConvertAfterBulkInsert` 就是显式降级的例子）；代价是同一语义要在三处分别维护，改动语义时容易漏改其中一处——本分支跳表与 B+ 树并存正是这种代价的体现。**架构推论：** listpack 编码保留线性名次扫描，是因为小集合上 O(n) 与 O(log n) 差距不大，而省掉一整套索引结构更划算；这解释了为什么阈值定在 128 这个量级。**架构推论：** ZUNION/ZINTER 的无 STORE 变体仍需要一条真实链接的跳表来产出回复，源码注释写明 STORE-less 变体「must keep getting a real, linked skiplist」，因此这一分支无法简单绕过跳表——这也是跳表在本分支不能被立刻删除的原因。**架构推论：** 用「参数个数」而不是「实际新增数」作为转换提示，是拿「可能过度升级」换「插入路径上不必反复检查长度」。

### 为什么升级目标是 B+ 树而不是跳表

跳表方案的每个成员要在哈希表与跳表里各存一份引用（两份索引共享节点，但指针追逐与节点分配分散在堆上，对缓存不友好）。打包 B+ 树把有序索引做成按页分配的连续内存：叶子一次分配一整页（头部、位压缩分值、偏移、tag、记录），内部页最多 32 个孩子、由 `child_count[]` 直接支持按 rank 下降，叶子间双向链接支持范围扫描一次 seek 后顺序读。成员索引则刻意做小——每槽只存 1 字节 hash 片段加叶子 id，查找先比 tag 通常只读一次叶子，索引本身支持增量扩容（`member_rehash`，一次迁移一个叶子）。代价是实现复杂度：叶子分裂与合并同时看元素数与字节数（96 个与 4095 字节双阈值），叶子 id 有分配/释放/移动三套记账（`score_leaf_by_id` 与 `member_revision` 版本号），稀疏内部页不合并但要维护 `max_score[]` 与 `subtree`。这是「用实现复杂度换常数与缓存局部性」的取舍。

### 为什么跳表还留着

旧数据与旧 RDB 里的 SKIPLIST 键仍要能读写删与排名；另外 `ZUNION`/`ZINTER`/`ZDIFF` 这类无 STORE 的变体需要在临时结果上直接遍历回复（源码注释：STORE-less 变体必须保留真实链接的跳表），所以跳表不能立刻删掉。命令层对三种编码的语义一致（标志位与返回值统一），新编码只需实现同一组原语（`zsetAdd`/`zsetDel`/`zsetScore`/`zsetRank` 的 BTREE 分支），其余命令的 BTREE 分支再逐个补专用实现。

### 为什么 ZADD 转换用「本次命令对数」而不是集合长度

`zsetTypeMaybeConvert` 的 `size_hint = elements` 是**命令参数对数**，可能重复、可能被 NX/XX/GT/LT 跳过——因此转成 BTREE 后会多预分配成员索引的槽位，命令结尾用 `zbtreeShrinkToFit` 收回。这是「拿一次可能的过度升级换插入路径上不必反复检查集合长度」的取舍；真正决定「装不下」的是 `zsetAdd` 里按实际 `zzlLength + 1` 的检查。

### 为什么 E 改分要区分原位与换位

BTREE 里分数是位压缩存储的（以叶子的 `base` 为基准、按 `shift` 与 `width` 存差值），改分若新 (score, member) 仍在前后邻居之间、且叶子当前的 base/shift/width 能精确表示它，就只改一个字段（`zbtScoreUpdateInPlace`）；否则删掉重插（若换叶子还要 `zbtIndexMove` 改索引项，哈希槽不动）。listpack 总是删了重插。SKIPLIST 的 `zslUpdateScore` 在顺序允许时也是只改 `node->score`。三者都是同一个取舍：校验能原位就原位（快），否则付一次有序结构移动的成本。

### ZUNIONSTORE 为什么单独建 B+ 树

并集的中间结果放在临时跳表里（合并时需要稳定指针与字典），但**写出目标键**时若结果装不进 listpack，就把成员按 (score, member) 排序后直接 `zbtreeAppendBatch*` 批量建树，不必先建跳表再转换。无 dstkey 的回复路径则必须保留跳表结构——它要按跳表顺序直接遍历。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_zset.c` | `zsetAdd` | 加成员/改分值：按编码分派实现 NX/XX/INCR/GT/LT 语义，listpack 装不下时升级编码 |
| `src/t_zset.c` | `zsetScore` | 读分值：三条编码路径各走各的查找，找不到返回 C_ERR |
| `src/t_zset.c` | `zsetDel` | 删成员：listpack 删除重插、skip list 摘哈希表与跳表、B+ 树直接删 |
| `src/t_zset.c` | `zsetRank` | 算名次：listpack 线性扫描、skip list 走 span 反推、B+ 树走树索引，不存在返回 -1 |
| `src/t_zset.c` | `zsetTypeMaybeConvert` | 编码升级判据：listpack 超过条目阈值就升成 B+ 树，其余编码直接返回 |

### 符号与文件对应

- `src/t_zset.c`：`zsetTypeCreate`、`zsetTypeMaybeConvert`、`zsetConvertAndExpand`、`zsetConvertAfterBulkInsert`、`zsetAdd`、`zsetScore`、`zsetDel`、`zsetRemoveFromSkiplist`、`zsetRank`、`zsetLength`、`zsetDup`、`zsetTypeRandomElement`、`zaddGenericCommand`/`zaddCommand`/`zincrbyCommand`、`zremCommand`、`zremrangeGenericCommand`、`zscoreCommand`、`zmscoreCommand`、`zrankGenericCommand`、`zrangeGenericCommand`（及其 `zrange_result_handler` 与 `genericZrangebyrankCommand`/`byScore`/`byLex`）、`zcountCommand`、`zlexcountCommand`、`zpopMinMaxCommand`/`genericZpopCommand`、`zunionInterDiffGenericCommand` 与 `zui*` 迭代器（`zuiInitIterator`、`zuiNext`、`zuiFind`、`zuiLength`、`zuiWeightedScore`、`zunionInterAggregate`）、`zdiffAlgorithm1/2`、`zsetChooseDiffAlgorithm`、`zrandmemberWithCountCommand`/`zrandmemberCommand`、`zscanCommand`。
- 跳表原语：`zslCreate`、`zslInsert`、`zslInsertNode`、`zslDelete`、`zslUnlinkNode`、`zslUpdateScore`、`zslGetRankByNode`、`zslGetElementByRank`、`zslNthInRange`、`zslNthInLexRange`、`zslParseRange`、`zslParseLexRange`；结构 `zskiplistNode`/`zskiplistNodeInfo`/`zskiplist`/`zset` 在 `src/server.h`。
- B+ 树：`src/zset_btree.c` 的 `zbtreeCreate`、`zbtreeFree`、`zbtreeReserve`、`zbtreeTryReserve`、`zbtreeShrinkToFit`、`zbtreeDup`、`zbtreeScore`/`zbtreeScoreRaw`/`zbtreeScores`/`zbtreeScoresRawWithHash`、`zbtreeFindForAdd`、`zbtreeRank`、`zbtreeInsertNew`、`zbtreeAppendBatchCreate/Add/AddWithHash/Finish`、`zbtreeUpdateScore`（`zbtScoreUpdateInPlace`）、`zbtreeDelete`、`zbtreeDeleteEdge`、`zbtreeDeleteRangeByRank/ByScore`、`zbtreeIteratorSeekRank`/`SeekScore`/`SeekLex`/`Start`/`Next`、`zbtreeCountByScore`、`zbtreeScan`；接口在 `src/zset_btree.h`。
- 对象创建：`src/object.c` 的 `createZsetObject`（跳表版本）、`createZsetBtreeObject`、`createZsetListpackObject`。
- 其他：`src/db.c` 的 `scanGenericCommand`（`ZSCAN` 的哈希编码与 BTREE 分支）；`src/rdb.c` 加载有序集合的路径（先建 BTREE 再逐条 `zsetAdd`，结束后 `zsetConvertAfterBulkInsert`）；`src/config.c` 的 `zset-max-listpack-entries`/`zset-max-listpack-value`。

## 参考


- [Redis 源码：t_zset.c](https://github.com/redis/redis/blob/unstable/src/t_zset.c)
- [Redis 文档：有序集合数据类型](https://redis.io/docs/latest/develop/data-types/sorted-sets/)
- [Redis 命令：ZADD](https://redis.io/docs/latest/commands/zadd/)
- [Redis 命令：ZRANGE](https://redis.io/docs/latest/commands/zrange/)

- [Redis 源码：src/t_zset.c（有序集合命令与编码）](https://github.com/redis/redis/blob/unstable/src/t_zset.c)
- [Redis 源码：src/zset_btree.c（打包 B+ 树有序集合）](https://github.com/redis/redis/blob/unstable/src/zset_btree.c)
- [Redis 命令文档：ZADD / ZRANGE / ZRANK](https://redis.io/docs/latest/commands/zadd/)
- [Redis 命令文档：ZSCORE / ZMSCORE](https://redis.io/docs/latest/commands/zscore/)
- [Redis 配置：zset-max-listpack-entries / zset-max-listpack-value](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)
- [Redis 命令文档：ZRANGE / ZRANK / ZCOUNT](https://redis.io/docs/latest/commands/zrange/)
- [Redis 命令文档：ZUNION / ZINTER / ZDIFF](https://redis.io/docs/latest/commands/zunion/)

## 与主核 / AI 的关系

有序集合是 Redis 里唯一一个「既要按分值排序、又要按成员名唯一查找」的容器——跳表管排序、哈希管按名查找，两份结构指向同一个节点。这是主核做向量 TopK 时最值得借鉴的形态：按相似度排序走有序索引，按 chunk id 去重走哈希索引，两者共享同一个节点指针，避免了「排序结构里再存一份 id 列表」的双写。

但本分支的走向值得警惕：Redis 把通用编码换成了打包 B+ 树，跳表退成兼容编码。这暗示**跳表在高并发写 + 大数据量 + 范围扫描**的组合下并不是最优解（跳表的指针追逐对缓存不友好、节点分配分散）。主核若要自研有序索引，不应默认「Redis 用跳表所以我们也用跳表」，而应先想清楚自己的访问模式是「范围扫描为主」还是「随机点查为主」。

AI 侧用有序集合存「文档 → 相似度分数」时有一个具体的坑：紧凑编码（listpack）下 ZRANK 是 O(n) 线性扫描，集合一大，排名查询会直接变成延迟尖刺。要么把 `zset-max-listpack-entries` 调大让集合停在紧凑编码之外，要么干脆不用有序集合做排名——Redis 的 ZRANGE 在紧凑编码下同样是线性扫描。
