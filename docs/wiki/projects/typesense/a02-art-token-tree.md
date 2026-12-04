---
project: typesense
feature: art-token-tree
title: 自适应基数树与词项索引
page_type: feature
schema_version: 1
refs:
  - path: include/art.h
    symbols: [art_node, art_node4, art_node16, art_node48, art_node256, art_leaf, art_values, art_tree, MAX_PREFIX_LEN, token_leaf]
  - path: src/art.cpp
    symbols: [art_inserts, art_insert, art_search, find_child, recursive_insert, alloc_node, add_child, art_topk_iter, art_iter_prefix]
---
## 一句话职责

把「词项 → 文档集合」这张映射表做成一棵按字节分叉的自适应基数树，让精确查找、前缀遍历和模糊遍历共用同一份内存布局。

## 机制是什么

每个需要检索的字段在内存里都挂一棵 `art_tree`：`Index` 的 `search_index` 是 `字段名 → art_tree*` 的稀疏哈希表。树的键是**以 `\0` 结尾的词项字节串**（调用点统一传 `token.length() + 1` 作为 `key_len`），值是一个变长 `art_leaf`，叶子里挂着该词项的倒排容器。这就是 Typesense 的「倒排索引」本体 —— 没有词典文件、没有段、没有 FST，只有这棵树。

**节点是四种固定布局。** `art_node` 是所有节点头部：`type`（`NODE4/16/48/256` 之一）、`num_children`、`partial_len`、`partial[MAX_PREFIX_LEN]`（8 字节内联前缀）、`max_score`。四个具体节点依次是：`art_node4` 存 4 个字节键 + 4 个指针；`art_node16` 存 16 个键 + 16 个指针；`art_node48` 存**一张 256 字节的键表**加 48 个指针（键表里存的是 `下标+1`，0 表示不存在）；`art_node256` 直接 256 个指针。完全按 ART 论文的经典设计，只是把节点内前缀截断到 8 字节。

**叶子是变长分配。** `art_leaf` 声明为 `key_len`、`max_score`、`values` 加一个柔性数组 `key[]`；`make_leaf` 用一次 `malloc(sizeof(art_leaf) + key_len)` 把整片内存要下来，键就地拷进去。叶子用**指针最低位当 tag**：`IS_LEAF(x) = (uintptr_t)x & 1`、`LEAF_RAW(x)` 抹掉最低位 —— 这样「子节点指针」这一格里既能放内部节点也能放叶子，不需要额外的判别字段。

**叶子里的值有两种形态。** `values` 要么是打了 tag 的紧凑倒排 `compact_posting_list_t`，要么是裸指针的完整 `posting_list_t`。`make_leaf` 用 `(2 + offsets.size()) <= posting_t::COMPACT_LIST_THRESHOLD_LENGTH` 判断：新词的倒排只有一个文档号，条目数就是 1 个 ID 加它的位置数，加上 2 字节的块头，不超过 64 就压进紧凑格式。所以**绝大多数罕见词一生都停在紧凑格式**，只有真正变成高频词的叶子才在后续 `upsert` 里升级成块链。文件里还声明了 `art_values`（`sorted_array ids` / `sorted_array offset_index` / `array offsets` 三件套），但全仓只有声明处一次出现，实际未被使用 —— 它是早期版本留下的结构，现在的倒排容器已经搬到 `posting_list_t::block_t`。

**每个节点额外维护 `max_score`。** 这不是排序用的，是**剪枝用的上界**：插入时沿路径把 `max_score` 取 `max`，`art_topk_iter` 就以它为优先级在子树之间排队，先展开上界大的子树。所以树的遍历顺序按分数而不是按字典序，这让「只取前 N 个候选词」不必扫完整棵树。

## 怎么实现的

**查找 `art_search` 是纯迭代。** 从根开始，遇到叶子就 `leaf_matches` 比对整串；遇到内部节点先用 `check_prefix` 比较内联前缀，`prefix_len != min(MAX_PREFIX_LEN, partial_len)` 直接返回 `NULL`（前缀不符就是不存在），否则 `depth += partial_len`，再 `find_child(n, key[depth])` 取下一层，`depth++`。整个循环没有递归、没有栈分配。

**`find_child` 按节点类型分四种打法。** `node4` 线性扫 4 个键；`node16` 用 SSE2 一条 `_mm_cmpeq_epi8` 比较 16 个键，`_mm_movemask_epi8` 得位图、`(1 << num_children) - 1` 掩掉不存在的槽、`__builtin_ctz` 取出下标 —— 源码里用了 `#if defined(__x86_64__)` / `#elif defined(__aarch64__)` 引 `sse2neon.h` 做 ARM 适配；`node48` 直接查 256 字节键表；`node256` 直接下标。

**插入 `recursive_insert` 处理四种情形。** 空位就 `make_leaf` 并挂上；遇到叶子先判断是不是同一个键（`leaf_matches`）—— 是就把它索引的全部文档 `add_document_to_leaf` 进这个已有叶子并返回旧值，不是就把叶子裂成一个 `node4`，用 `longest_common_prefix` 算出公共前缀写进新节点的 `partial`，两条键各占一个子槽；遇到带前缀的内部节点，若 `prefix_mismatch` 小于 `partial_len` 就再裂一个 `node4` 把前缀切开（旧节点的 `partial_len` 减去 `prefix_diff+1` 并用 `memmove` 前移剩余前缀）；最后按 `key[depth]` 找子节点递归，找不到就 `add_child`。

**节点扩容有四个阈值。** `add_child4` 在 `num_children < 4` 时就地插入（`memmove` 挪位保持有序），满 4 转 `node16`；`add_child16` 用 `_mm_cmplt_epi8` 一次算出「哪些键比新键大」得到插入位置，满 16 转 `node48`；`add_child48` 找第一个空指针槽，满 48 转 `node256`。收缩侧不对称：`remove_child256` 在降到 **37** 才缩回 `node48`、`remove_child48` 在降到 **12** 缩回 `node16`、`remove_child16` 在降到 **3** 缩回 `node4` —— 留出滞回区，避免在边界值上反复重建节点。`alloc_node` 用 `calloc` 保证新节点的键表与指针全零，`abort()` 处理未知类型。

**批量插入是为了少走几遍树。** `art_inserts` 接一个 `std::vector<art_document>`，`recursive_insert` 在造出新叶子的那一刻，把 `documents[0]` 之后的所有文档一次性 `add_document_to_leaf` 进去。`art_insert` 只是把单文档包成单元素 vector 再调它。这样一批文档同一个词项的插入只遍历一次树。

**`max_score` 有两条更新路径。** 常规插入时 `add_document_to_leaf` 做 `leaf->max_score = MAX(leaf->max_score, document->score)`，`add_child4/16/48` 也在新增子节点时把父节点 `max_score` 抬到子叶子的值；`recursive_insert` 在本层再做一次 `n->max_score = MAX(...)`。特例是 `docs_max_score == USE_FREQUENCY_SCORE`（`INT64_MIN` 哨兵）：此时改用「倒排长度」当分数，`add_document_to_leaf` 直接把 `max_score` 赋成 `posting_t::num_ids(leaf->values)`，`art_inserts` 在返回后沿 `path` 链表把路径上所有节点的 `max_score` 抬一遍。

**前缀遍历与模糊遍历复用同一棵树。** `art_iter_prefix` 先走 `art_search` 到前缀末尾，再用 `leaf_prefix_matches` 校验后递归下降；`art_fuzzy_search`（见 e01 页）在同一批节点上跑 Levenshtein 行。三个入口共享 `find_child` 与叶子布局，这是「一份内存三种访问」的具体含义。

## 关键取舍

**源码事实：** 节点内只内联 8 字节前缀（`MAX_PREFIX_LEN = 8`），`partial_len` 是 `uint8_t`（最大 255），所以公共前缀超过 255 字节时真实长度会被截断，`check_prefix` 只比较前 `min(MAX_PREFIX_LEN, partial_len)` 字节。**源码事实：** `art_values` 结构声明在头文件里但全仓无任何引用，是已被 `posting_list_t::block_t` 取代的死结构。**源码事实：** 键一律以 `\0` 结尾并被计入 `key_len`，因此以词项为前缀的键在字典序上排在它前面，`leaf_prefix_matches` 才能靠 `memcmp` 判前缀。**源码事实：** `max_score` 的语义随 `USE_FREQUENCY_SCORE` 哨兵切换 —— 同一个字段在 `token_ordering` 为 `FREQUENCY` 时树上存的是倒排长度，为 `MAX_SCORE` 时存的是文档静态分数。**源码事实：** 收缩阈值（37/12/3）与扩张阈值（4/16/48）之间留了滞回，但 `remove_child16` 缩回 `node4` 时直接 `memcpy(new_n->keys, n->keys, 4)`，把 `node16` 的前 4 个键原样搬过去，依赖「`node4` 与 `node16` 的 keys 数组前缀布局一致」这个隐式约定。

**架构推论：** 用指针 tag 区分叶子与内部节点，省下了每个子槽一个字节，代价是**任何持有子节点指针的代码都必须用 `IS_LEAF`/`LEAF_RAW` 成对处理**，忘一处就是对不齐的内存访问。这与 `posting.h` 里 `IS_COMPACT_POSTING`/`SET_COMPACT_POSTING` 是同一套手法 —— 全库统一用最低位做 tag，是这个代码库的一条贯穿性约定。

**架构推论：** 树不存「词项总数」之外的任何元数据，也没有序列化入口。索引重启时不读树，而是从 RocksDB 里的原始文档重新建 —— 这就是为什么 `DESIGN.md` 敢说「所有主结构在内存」。代价是启动时间与内存占用量级正相关，也意味着**树格式可以随时改而不需要考虑向后兼容**。

**架构推论：** `max_score` 这条「内部节点存子树上界」的设计让模糊搜索能做最好优先遍历，但也把「分数」这个概念渗进了索引结构：一次静态分数更新（比如某个文档的评分字段改了）必须沿路径刷新所有祖先节点。Typesense 的规避办法是把静态分数在写入时算定、之后不再变 —— 索引期的一次性成本换取查询期的剪枝能力。

**而有一处主核明显更强：键的编码与比较契约。** 主核 `engine/db/` 的 B-tree 通过 `index_key.c` 把任意类型的键编码成可比较字节串，比较语义（collation、NULL 排序、数值 vs 字面）集中在一处并有测试；这里的 ART 直接拿原始字节做键，比较语义隐含在 `\0` 结尾与 `memcmp` 里，词项里一旦出现 `\0` 就会破坏前缀判断，也没有任何编码层可以插入规范化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/art.h` | `art_node` | 所有节点头部：类型、子数、内联前缀、子树分数上界 |
| `include/art.h` | `art_node4` / `art_node16` / `art_node48` / `art_node256` | 四种节点布局，48 号用 256 字节键表存「下标+1」 |
| `include/art.h` | `art_leaf` | 变长叶子：`key_len` + `max_score` + `values` + 柔性键数组 |
| `include/art.h` | `art_tree` | 只有 `root` 与 `size` 两个字段 |
| `include/art.h` | `MAX_PREFIX_LEN` | 节点内联前缀上限 8 字节 |
| `include/art.h` | `art_values` | 已被 `posting_list_t::block_t` 取代的死结构，全仓无引用 |
| `include/art.h` | `token_leaf` | 查询期把「叶子 + 是否前缀 + 纠错代价」打包给高亮用 |
| `src/art.cpp` | `art_inserts` | 批量插入：一次遍历把同词项的多个文档全部挂上 |
| `src/art.cpp` | `art_insert` | 单文档插入，包一层调用 `art_inserts` |
| `src/art.cpp` | `art_search` | 纯迭代查找：比对内联前缀后逐字节下降 |
| `src/art.cpp` | `find_child` | 按节点类型四种打法，`node16` 走 SSE2 批量比较 |
| `src/art.cpp` | `recursive_insert` | 空位/同键/叶子分裂/前缀分裂/递归下降五条分支 |
| `src/art.cpp` | `alloc_node` | `calloc` 出全零节点，未知类型 `abort()` |
| `src/art.cpp` | `add_child` | 按类型分发，满 4/16/48 时升级节点 |
| `src/art.cpp` | `art_topk_iter` | 按 `max_score` 做优先队列遍历，只取前若干候选词 |
| `src/art.cpp` | `art_iter_prefix` | 前缀遍历：先定位再递归下降 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [ART 原始论文：The Adaptive Radix Tree](https://db.in.tum.de/~leis/papers/ART.pdf)
- [ART 参考实现 arttree](https://github.com/arunprasad/arttree)
- [sse2neon：把 SSE intrinsic 映射到 ARM NEON](https://github.com/DLTcollab/sse2neon)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的键空间走 B-tree（`index/btree*.c`），键是定长编码字节串、节点是磁盘页；Typesense 的词项树走 ART，键是变长字节串、节点是堆内存。同为「有序键」，两者对「键长」这个维度做了相反的假设，这对 agent 的检索层选型是直接的参考。

**其一，变长键该用什么结构。** ART 的内联前缀让「长公共前缀的词」不必每个字节一个节点（`illustration` 与 `illustrations` 共享一段），B-tree 则对定长键最友好。对 agent 的启示：**词项、URL、路径这类天然带公共前缀的键，前缀压缩树比 B-tree 省一个量级的内存**；而 ID、时间戳这类定长键，B-tree 的页内二分更稳。

**其二，把上界存进索引节点。** `max_score` 让「取前 N 个候选词」可以按上界排队、提前收工。这是一个通用手法：**任何「从大量候选中取前 K」的检索，只要能在内部节点维护一个合法上界，就能把全扫变成最好优先搜索**。对 agent 的启示：向量检索的 HNSW 层、倒排的 top-k 收集器都在用同一招，代价是上界更新必须跟着写入走。

**其三，指针 tag 的成本。** 最低位当 tag 省内存，但每个解引用点都得成对处理。对 agent 的启示：**这种「载荷里塞元信息」的优化只在「读写点集中」时安全**；一旦有第三方代码或跨语言边界要碰这些指针，就必须换成显式 tagged union。

**其四，重建式恢复。** 树没有序列化入口，重启靠重放原始文档重建。对 agent 的启示：**当索引可以廉价重建时，「不持久化索引」是最省事的一致性方案**；但必须同时保证原始数据（这里是 RocksDB 里的 JSON）是完备的，否则重建就是不可能。

**其五，阈值的滞回设计。** 扩张是 4/16/48，收缩是 3/12/37 —— 中间留了空档。对 agent 的启示：**凡是「按容量切换实现」的地方都要留滞回区**，否则在阈值附近抖动会导致反复分配与拷贝，这类抖动在性能剖析里极难定位。
