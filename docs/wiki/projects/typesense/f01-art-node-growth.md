---
project: typesense
feature: art-node-growth
title: 自适应基数树的四档节点升级：从四个孩子平滑长到 256 个
page_type: feature
schema_version: 2
refs:
  - path: include/art.h
    symbols: [art_node, art_node4, art_node16, art_node48, art_node256, art_leaf, art_values, art_tree, token_leaf, MAX_PREFIX_LEN]
  - path: src/art.cpp
    symbols: [alloc_node, copy_header, add_child4, add_child16, add_child48, add_child256, recursive_insert, longest_common_prefix, prefix_mismatch, check_prefix, make_leaf]
  - path: include/posting.h
    symbols: [compact_posting_list_t, posting_t, COMPACT_LIST_THRESHOLD_LENGTH, MAX_BLOCK_ELEMENTS]
  - path: include/sorted_array.h
    symbols: [sorted_array, lower_bound_search]
  - path: include/array.h
    symbols: [array, append]
---

# 自适应基数树的四档节点升级：从四个孩子平滑长到 256 个

## 先讲个场景

你在给一个字段建词项索引。这个字段可能只有十几个不同的词，也可能有几百万个——取决于用户往里塞什么数据。你需要一种结构，既能在词很少时几乎不浪费内存，又能在词很多时保持查找是 O(键长) 而不是 O(词数)。

最容易想到的方案是一棵普通的字典树：每个节点开一个 256 元素的孩子指针数组，键的每个字节选一个槽位。查找快，但一个只有两个孩子的节点也要占 256 个指针——2000 字节左右。如果你的集合里绝大多数词都只共享很短的前缀、孩子很少，这个浪费会把内存撑爆。

另一个极端是二叉搜索树或排序数组：省内存，但查找要比较若干次，键越长、词越多，比较次数越不可控。

Typesense 的答案是自适应基数树（ART）：同一个逻辑节点，根据当前孩子数在四种物理布局之间切换——4 个、16 个、48 个、256 个。词少时用紧凑的数组扫描，词多时用直接索引跳转。于是「token => 文档」的索引能随词条数量从四个孩子平滑长到 256 个孩子，而内存不按最大扇出预先浪费。这一页讲的就是这四档节点长什么样、怎么互相升级、以及升级过程中那些容易被忽略的不变量。

## 一句话职责

`art_node` 是所有节点共用的头部（类型、孩子数、压缩前缀、max_score）；`art_node4/16/48/256` 是四种物理布局，分别用 4/16/48 个稀疏键加指针数组、以及 256 个直接索引的指针数组承载孩子；`art.cpp` 的 `add_child4/16/48` 在孩子满时分配更大的节点、`copy_header` 复制公共头部、再递归调用下一档的 add_child 插入新孩子。

## 机制是什么

### 四种布局解决同一个问题的四种规模

四档节点的外层是一个 `art_node4` 到 `art_node256` 的 typedef 结构，第一项都是 `art_node n`。这个头部有四个字段：`type`（NODE4/16/48/256 之一）、`num_children`、`partial_len`、`partial[8]`，外加 Typesense 为排序扩展的 `int64_t max_score`。`partial` 是路径压缩存下来的公共前缀字节，最多缓存 8 个（`MAX_PREFIX_LEN`）。

四档的区别只在「怎么找孩子」：

- `art_node4`：`keys[4]` 是有序的字节键，`children[4]` 是对应指针。插入时线性扫描找位置，`memmove` 挪开空位。
- `art_node16`：`keys[16]` 加 `children[16]`，插入用 SSE2 的 `_mm_cmplt_epi8` 一次性比较 16 个键，`_mm_movemask_epi8` 生成掩码，`__builtin_ctz` 找第一个更大的位置。
- `art_node48`：`keys[256]` 是一个字节到槽位的索引表，`children[48]` 只有 48 个指针。`keys[c]` 存 `pos + 1`（0 表示不存在），于是查找是一次间接寻址，插入是找第一个空槽。这是「稀疏键 + 稠密指针」的折中：用 256 字节的索引表换掉 256 个指针。
- `art_node256`：没有 keys 数组，`children[256]` 直接按字节索引，孩子数就是全部可能的字节值。查找和插入都是 O(1)。

注意 `art_node48` 的注释写得很直白：「48 children, but a full 256 byte field」。这正是设计意图——在 16 到 256 之间插一档，用一张 256 字节的 map 避免直接跳到 256 个指针的内存开销。

### 为什么小节点扫描、大节点跳

这个取舍的原则是：当孩子数小于阈值时，线性或 SIMD 扫描几个键比维护一张大索引表更划算；当孩子数接近满时，扫描的常数成本上升，直接索引反而更省。四档的阈值是 4、16、48、256，每档的「满」触发下一档的分配。

`art_node4` 的插入先扫描现有 `keys` 找到第一个 `c < keys[idx]` 的位置，再 `memmove` 把后面的键和指针各挪一格；`art_node16` 用 SIMD 掩码一次算完插入位置，同样 `memmove`；`art_node48` 找空槽、写 `keys[c] = pos + 1`；`art_node256` 直接 `children[c] = child`。四种写法按规模从「搬动少量元素」过渡到「一次寻址」，这就是「小节点按数组扫、大节点按索引跳」的含义。

### 升级的触发与顺序

升级发生在 add 系列函数里。`add_child4` 发现 `num_children == 4` 时，分配一个 NODE16，把旧的 4 个孩子指针与键 `memcpy` 过去，`copy_header` 复制头部，把 `*ref` 指向新节点，`free(n)`，然后调用 `add_child16` 插入第 5 个孩子。`add_child16` 满 16 时升 NODE48，`add_child48` 满 48 时升 NODE256。`add_child256` 没有升级分支，因为它已经到顶。

`copy_header` 只复制四个字段：`num_children`、`partial_len`、`max_score`，以及 `memcpy(dest->partial, src->partial, min(MAX_PREFIX_LEN, src->partial_len))`——只复制实际有效的字节。这就是为什么升级时必须保留 `max_score` 等聚合字段：它们原本挂在旧节点的头部上，新节点若不复制，之前累加的分数就丢了，而分数是 Typesense 排序的依据（它不用 BM25，靠这些整数分比较）。

### 路径压缩把单孩子链压成一个前缀

基数树最怕「每个节点只有一个孩子」的长链——那就退化成链表。ART 用 `partial` 字段把单孩子链压掉：`recursive_insert` 在两个叶子分裂或两个节点前缀不一致时，新建 NODE4，把公共前缀长度写进 `partial_len`，把前 8 字节写进 `partial` 数组。查找时 `check_prefix`/`prefix_mismatch` 先比对这段前缀，不一致就直接返回 NULL，一致才 `depth += partial_len` 跳过整段。

`prefix_mismatch` 还有一段专门处理 `partial_len > MAX_PREFIX_LEN` 的逻辑：超过 8 字节的前缀不会全存在 `partial` 里，此时它调 `minimum(n)` 找到子树里最小的叶子，从叶子的完整 key 里继续比对。这是路径压缩只缓存前 8 字节带来的必然补充——不能把长前缀全塞进固定数组，就得有个「回叶子取真值」的出口。

### 叶子挂的不是文档，而是倒排容器

`art_leaf` 的字段是 `key_len`、`max_score`、`void* values`、变长的 `key[]`。`values` 指向 `art_values`，它持有三个数组：`sorted_array ids`（文档 id 有序集）、`sorted_array offset_index`（偏移索引）、`array offsets`（词在文档里的位置）。`make_leaf` 根据文档数量决定用紧凑容器还是分块倒排：若 `2 + offsets.size() <= COMPACT_LIST_THRESHOLD_LENGTH`，用 `compact_posting_list_t::create` 造柔性数组，否则 new 一个 `posting_list_t(MAX_BLOCK_ELEMENTS)`。

`token_leaf` 是查询期用的轻量包装：一个 `art_leaf*`，加 `is_prefix`、`root_len`、`num_typos` 三个字段。它把「这叶子对应哪个词」「是不是前缀命中」「前缀走了多长」「允许几个错别字」打包在一起，交给模糊搜索的结果集——这就是 ART 既能查词又能带到倒排列表的原因：叶子本身就是词项到 posting 的入口。

<figure class="wiki-viz" data-viz="typesense-art-node-layout" data-kind="struct-layout" data-title="art_node4/16/48/256 四种节点的字段排布与 keys/children 数组差异"></figure>

## 数据结构长什么样

### 公共头部 art_node

下面这段代码只用来说明字段顺序与类型，字数统计会把代码围栏剔除，所以紧跟在代码后面用文字把每个字段的真实含义讲清楚。

```cpp
typedef struct {
    uint8_t type;          // NODE4/16/48/256
    uint8_t num_children;  // 当前孩子数
    uint8_t partial_len;   // 压缩前缀长度
    unsigned char partial[8];
    int64_t max_score;     // 子树最大分，用于 top-k 剪枝
} art_node;
```

头部大小由这五个字段决定：`partial` 固定 8 字节，其余是指针宽对齐前的整数。每个具体节点把 `art_node n` 放在最前面，因此可以把任意节点指针强转成 `art_node*` 读头部——`alloc_node` 正是按类型 `calloc` 不同大小后统一设 `type` 与 `max_score = 0`。`type` 字段除了标识布局，还直接决定 `add_child`、`destroy_node`、遍历等函数里 switch 走哪个分支，是整棵树最重要的判别位。`num_children` 在四档里的语义略有差异：NODE4/16/48 表示实际用的槽位数，用来控制插入位置与升级阈值；NODE256 不用它索引，但仍随孩子增减维护，供统计与遍历参考。`partial_len` 可以超过 8，此时 `partial` 只存前 8 字节，超长部分靠叶子补全。

### 四档布局逐项对照

这份对照表把四档节点的 keys、children、查找方式与满时动作放在一起。表里的「满」不是理论容量，而是触发换型的实际阈值——每档一满就分配下一档，旧的随即释放。

| 布局 | keys | children | 查找方式 | 满时动作 |
|---|---|---|---|---|
| `art_node4` | `keys[4]` 有序字节 | `children[4]` 指针 | 线性扫描 + memmove | 升 NODE16 |
| `art_node16` | `keys[16]` 有序字节 | `children[16]` 指针 | SSE2 比较 + 掩码 | 升 NODE48 |
| `art_node48` | `keys[256]` 槽位表 | `children[48]` 指针 | `keys[c]-1` 间接寻址 | 升 NODE256 |
| `art_node256` | 无 | `children[256]` 指针 | `children[c]` 直接索引 | 到顶，无升级 |

`art_node48` 的 keys 表存的是 `pos + 1`，这是因为 0 被保留为「该字节没有孩子」。升级到 NODE256 时遍历 256 个 key，凡是 `keys[i]` 非零就把 `children[keys[i]-1]` 搬到 `new_n->children[i]`，一步把间接寻址还原成直接索引。四档的排列顺序不是随意的：4 与 16 用有序数组加线性或 SIMD 扫描，适合孩子很少的场景，内存占用压到最低；48 引入一张索引表作为过渡，避免直接跳到 256 个指针；256 则彻底摊平成直接索引，用最大内存换 O(1) 访问。读者可以把它理解为「随扇出连续滑动的性价比曲线」——每一档都是某个规模区间里最省的那个选择。

### 叶子与候选 token

`art_leaf` 的 `key[]` 是柔性数组，实际分配 `sizeof(art_leaf) + key_len`，词项字节紧跟在结构后面。`values` 是个带标记的指针，低位区分紧凑倒排和分块倒排（`SET_COMPACT_POSTING`/`LEAF_RAW` 系列宏）。`token_leaf` 在查询期把叶子与三个查询上下文字段绑在一起，是 top-k 遍历的候选单元。

叶子的 `max_score` 与节点的 `max_score` 是两套相关但不同的聚合：叶子侧记录「这个词的最大文档分」，节点侧记录「整棵子树的最大分」。在词频分数模式下，节点侧干脆跳过更新，叶子侧改用 `posting_t::num_ids` 得到文档数——两条分支必须配套，否则排序会前后不一致。这一层细节说明四档节点的换型并不只是内存布局问题，它和整棵树的打分链条紧紧咬合。

<figure class="wiki-viz" data-viz="typesense-art-node-grow" data-kind="state-diff" data-title="第 4 个孩子涨到第 5 个：NODE4 分配 NODE16、复制头部、递归插入"></figure>

## 怎么实现的

### 第一步：分配按类型走 calloc，头部统一初始化

`alloc_node(type)` 是一个 switch：NODE4 分配 `sizeof(art_node4)`，NODE16 分配 `sizeof(art_node16)`，NODE48 分配 `sizeof(art_node48)`，NODE256 分配 `sizeof(art_node256)`，未知类型直接 `abort()`。分配完统一设 `n->type = type` 与 `n->max_score = 0`。注意其他头部字段没有显式赋值——因为 `calloc` 已经清零，`num_children`、`partial_len`、`partial[]` 的初值都是 0。这一点很关键：升级路径里 `copy_header` 会覆写这些字段，而新建路径依赖零初值，两条路径对头部的处理完全不同。

`art_tree_init` 只做两件事：`root = NULL`、`size = 0`。第一插入时 `recursive_insert` 遇到 NULL 节点，直接 `make_leaf` 造叶子并用 `SET_LEAF` 标记后挂到 `*ref`。所以根节点一开始不是某种 NODE 类型，而是一个叶子——直到第二个词进来才触发第一次分裂。

### 第二步：叶子分裂用最长公共前缀建 NODE4

`recursive_insert` 走到一个叶子节点时，先调 `leaf_matches` 判断是不是同一个词（key_len 相等且 memcmp 为 0）。是同一词就把新文档 `add_document_to_leaf` 加进去，返回旧 values；不是，就进入分裂：分配 NODE4，用 `longest_common_prefix(l, l2, depth)` 算出两段 key 从 depth 开始共享多少字节，写进 `new_n->n.partial_len`，并用 `memcpy` 把前 `min(MAX_PREFIX_LEN, longest_prefix)` 字节存进 `partial`。然后把新旧两个叶子按各自在 `depth+longest_prefix` 处的字节当键，`add_child4` 挂到新节点上。

这段逻辑意味着：如果两个词完全共享前缀但长度不同（例如 cat 与 catalog 这样的例子），其中一个会先成为叶子、另一个分裂时产生 NODE4，而它们之间的路径压缩只存 8 字节——剩下的差异靠叶子自己的完整 key 在 `leaf_matches` 里比对。

### 第三步：走到已有节点时先修前缀，再下降

如果当前节点不是叶子，`recursive_insert` 先按 `docs_max_score` 更新 `n->max_score`（用 `MAX` 取较大值；若分数模式是 `USE_FREQUENCY_SCORE` 则跳过，因为词频模式下分数就是倒排里的文档数，由叶子侧算）。接着若 `n->partial_len` 非零，调 `prefix_mismatch` 比较压缩前缀与当前 key：若整段前缀都匹配（`prefix_diff >= partial_len`），就 `depth += partial_len` 然后 goto 到递归搜索；否则要分裂这个节点——新建 NODE4，把公共部分留在新节点的 partial，把旧节点的 partial 去掉已匹配部分后挂成一个孩子，再把新叶子挂成另一个孩子。

这个「前缀不匹配就分裂」的路径是 ART 保持紧凑的关键：它不允许一个节点自己长出第二个孩子还保留原来的长前缀，而是拆出一个新的父节点承载公共前缀。节点数因此只随真正分叉的地方增长，单孩子链永远被压掉。

### 第四步：孩子满时逐档升级，头部必须复制

`find_child(n, key[depth])` 在当前节点里找字节对应的孩子；找到就递归下降一层。没找到就 `make_leaf` 造新叶子，`add_child(n, ref, key[depth], SET_LEAF(l))` 挂到当前节点。

`add_child` 是一次 switch 分派，把实际工作交给四档函数。升级链条就藏在这四个函数里：

`add_child4` 在 `num_children < 4` 时线性找插入位置、`memmove` 腾挪、写 keys 与 children、`num_children++` 并更新 max_score。满 4 时分配 NODE16，`memcpy` 旧的孩子指针与 keys，`copy_header` 复制头部，`*ref` 指向新节点，`free` 旧节点，再 `add_child16` 插入新孩子。

`add_child16` 在 `num_children < 16` 时用 `_mm_loadu_si128` 载入 16 个 key 字节，`_mm_cmplt_epi8` 与待插入字节比较，`_mm_movemask_epi8` 得到掩码，和 `(1 << num_children) - 1` 相与屏蔽掉不存在的槽位，`__builtin_ctz` 找到第一个比待插入字节大的位置，然后 `memmove` 腾挪。满 16 时分配 NODE48，把 16 个孩子指针 `memcpy` 过去，遍历 16 个 key 写 `new_n->keys[n->keys[i]] = i + 1` 建立槽位表，`copy_header`，`free`，再 `add_child48`。

`add_child48` 在 `num_children < 48` 时从 0 开始找第一个空 `children[pos]`，写入孩子并把 `keys[c] = pos + 1`。满 48 时分配 NODE256，遍历全部 256 个可能的字节，凡 `keys[i]` 非零就把对应槽位的孩子搬到 `new_n->children[i]`，`copy_header`，`free`，再 `add_child256` 直接写 `children[c]`。

四档升级有一条共同纪律：每一档在换型后都重新进入下一档的 add 函数，让「插入」这个动作真正发生在已经变大的节点上，而不是在旧节点上做完再换型。这样每次升级只做一件事，递归链条清晰。

### 第五步：copy_header 为什么必须带 max_score

`copy_header` 复制 `num_children`、`partial_len`、`max_score`，再按 `min(MAX_PREFIX_LEN, partial_len)` 复制 partial 字节。`max_score` 这一项在 Typesense 里不是装饰——它记录子树里最大的文档分数，`art_topk_iter` 遍历时靠它决定哪些子树值得优先探索、哪些可以剪掉。如果升级时漏掉它，新节点的 max_score 会是 `alloc_node` 设的 0，于是整棵子树的顶部分数被抹掉，top-k 结果会错。

这条依赖把「节点换型」和「打分排序」绑在了一起：一次看似纯内存的布局调整，实际上必须保住排序语义。这也是为什么 brief 里特别强调「升级为什么要保留 max_score 等聚合字段」——它是升级路径上最容易漏、又最不容易在测试里暴露的一项。

### 第六步：add_document_to_leaf 维护叶子分数与 posting

新叶子造好后，`add_document_to_leaf` 做三件事：`leaf->max_score = MAX(leaf->max_score, document->score)`，`posting_t::upsert(leaf->values, document->id, document->offsets)` 把文档号与词位置写进倒排容器；若分数模式是 `USE_FREQUENCY_SCORE`，把 `leaf->max_score` 改成 `posting_t::num_ids(leaf->values)`——即用倒排里的文档数当分数。这与第四步里节点侧跳过 max_score 更新的分支正好对上：词频模式的分数完全由叶子侧派生。

`make_leaf` 里还有一处规模自适应：`(2 + offsets.size()) <= COMPACT_LIST_THRESHOLD_LENGTH` 时用 `compact_posting_list_t::create` 造紧凑柔性数组，否则用 `posting_list_t(MAX_BLOCK_ELEMENTS)` 分块。这是 ART 之外第二层「小用小结构、大用大结构」的自适应——节点层面的四档服务于扇出，叶子层面的两档服务于 posting 长度。

### 第七步：查找沿前缀比较与孩子跳转交替推进

`art_search` 是一个 while 循环：遇到叶子就 `leaf_matches` 比对完整 key；遇到带 partial 的节点就 `check_prefix`，比对长度是 `min(partial_len, MAX_PREFIX_LEN, key_len - depth)`，不一致立即返回 NULL，一致就 `depth += partial_len`；然后 `find_child(n, key[depth])` 取孩子、`depth++` 继续。整条路径上，「比较压缩前缀」与「按字节找孩子」交替推进，直到到叶子或走空。

`check_prefix` 只比最多 8 字节，所以若一个节点的 partial_len 超过 8，查找只验前 8 个字节就往下走，剩下的由叶子处的 `memcmp` 兜底。这是路径压缩与固定前缀数组之间的折中：不无限缓存前缀，但保证最终一定能验证正确性。

### 第八步：四档节点与查询期的 token_leaf 如何衔接

`token_leaf` 把 `art_leaf*` 与 `is_prefix`、`root_len`、`num_typos` 绑在一起，交给模糊搜索与 top-k 遍历。前缀搜索先按前缀走 ART 到某个节点，再迭代子树收集叶子；每个叶子被包成 token_leaf，带着「这个词是怎么命中的」元信息进入打分。四档节点在这里的作用体现在遍历效率上：NODE4/16 的 `keys` 有序，迭代时按序取孩子；NODE48/256 靠字节索引，迭代时要扫描 key 表或 children 数组找非空槽。

因此这页讲的虽然是「写入时节点怎么长大」，但它直接决定了查询时能多快把候选叶子枚举出来——四档布局既是内存取舍，也是遍历代价的取舍。下面这张步进图把整条 insert 路径摊成六步：从空树、首叶子、叶子分裂、沿前缀下降，到 NODE4 满时换型 NODE16，最后在换型后的节点上插入第 5 个孩子。每一步都对应源码里 recursive_insert / add_child4 / add_child16 的一次推进。

<figure class="wiki-viz" data-viz="typesense-art-insert-path" data-kind="step-machine" data-title="一次 insert 沿最长公共前缀下降、分裂叶子、逐档升级的路径"></figure>

## 一次操作里数据怎么变

以往空 ART 里依次插入 cat、car、catalog 三个词为例，只盯节点类型、num_children、partial_len 与叶子数。

| 步 | 动作 | 根类型 | 孩子/叶子 | partial_len 变化 |
|---|---|---|---|---|
| 0 | 初始化 | NULL | 0 | — |
| 1 | 插 `cat` | 叶子 | 1 个叶子 | — |
| 2 | 插 `car` | NODE4 | 2 个叶子，`ca` 被压缩 | `partial_len = 2` |
| 3 | 插 catalog | NODE4（沿 t 孩子降） | 3 个叶子 | 视分叉位置再拆 |
| 4 | 继续插到第 5 个孩子 | NODE16 | 5 个叶子 | `copy_header` 保留旧 partial 与 max_score |

第 2 步是第一个关键：`cat` 与 `car` 共享 `ca`，`longest_common_prefix` 得 2，新建 NODE4 的 partial 存 `ca`，两个叶子按 `'t'`、`'r'` 挂在孩子槽位上。单孩子链 `c → a` 被压掉了，这就是路径压缩的可见效果。

第 4 步是第二个关键：当某个 NODE4 收到第 5 个孩子，`add_child4` 升 NODE16。升级前旧节点的 `num_children=4`、`partial_len`、`max_score` 与 partial 字节，经 `copy_header` 原样进新节点；旧的 4 个孩子指针和 keys 被 `memcpy`；新节点再接收第 5 个孩子。读者最容易漏的是「max_score 被复制」这一步——它不是布局字段，却是排序语义的一部分。

### 换型窗口里的指针操作

整个升级发生在一次函数调用里，没有并发安全的额外同步：先分配新节点、复制内容、`*ref` 改指向新节点、free 旧节点，再递归插入。这意味着 `ART` 本身不带锁，调用方（`Index` 的写路径）要在更外层保证同一棵树不被并发写。这一点和 Typesense 的整体设计一致——索引是内存中的纯结构，并发控制放在写入管线上。

### 从 NODE16 到 NODE256 的连续升级

若继续往同一个节点灌入以不同字节开头的词，孩子数到 16 时 `add_child16` 升 NODE48，用 256 字节的 keys 表建立字节到槽位的映射；到 48 时 `add_child48` 升 NODE256，把间接寻址摊平成 `children[256]`。每一步都只多分配一档，且旧节点随即 `free`——内存占用随实际扇出增长，不按 256 个指针预先浪费。

需要强调的是，NODE48 与 NODE256 的 children 数组都不再按插入顺序排列：NODE48 的槽位由 `keys[c]` 动态指认，NODE256 的槽位直接等于字节值。这意味着升级后「第几个孩子」不再有稳定含义，遍历时必须按字节顺序扫描 keys 表或 children 数组来找非空槽。对插入路径没影响（插入按字节定位），对迭代路径则意味着每次遍历都要付一次扫描成本——这也是四档取舍里隐藏在「按索引跳」背后的另一面。

### max_score 在整条插入路径上的维护

沿着 recursive_insert 的每一层，只要不是 `USE_FREQUENCY_SCORE` 模式，节点都会用 `MAX(n->max_score, docs_max_score)` 把新文档的分数吸收进来。换型时这个已经累加的值经 copy_header 带到新节点，叶子侧则用 `add_document_to_leaf` 维护自己的 max_score。于是「节点头部的一个 64 位整数」同时被写入路径的每一层和换型路径的每一次复制照顾着——任何一处遗漏都会让 top-k 的剪枝依据失真。

## 关键取舍

### 四档而不是一档：省内存换代码复杂度

如果所有节点都用 NODE256，查找和插入都是一次索引，代码极简，但每个节点固定占 256 个指针。四档把常见的小节点压到 4 个键加 4 个指针，代价是四套 add_child、四套遍历、四套 destroy 分支（`destroy_node` 的 switch 也按四档分别遍历）。`art.cpp` 里这些 switch 出现了很多次——这是用代码体量换内存效率。

### NODE48 用索引表而不是指针数组

16 到 256 之间如果直接跳，中间规模的节点就得吃 256 个指针。NODE48 用 256 字节的 `keys` 表映射 48 个指针，把这块中间地带的内存压下来，代价是查找多一次间接寻址（`keys[c] - 1` 再取 children）。这是一次典型的「空间换一次跳转」，在孩子数中等时收益最大。

### 路径压缩只缓存 8 字节

`partial[8]` 让头部定长，节点大小可预测；但长前缀必须靠 `prefix_mismatch` 回叶子取真实 key 来补验。这省掉了变长前缀带来的分配与对齐问题，代价是超过 8 字节的前缀要付一次额外的叶子访问。

### 分数聚合放在节点头部

把 `max_score` 放进 `art_node` 让 top-k 遍历能剪枝，代价是每次插入都要沿路径 `MAX` 更新，且每次换型都要 `copy_header` 保住它。这是「查询期收益换写入期维护」的取舍——对读多写少的检索服务完全划算，但它把排序语义悄悄绑进了底层数据结构。

## 边界与常见误解

**误解一：以为所有节点一开始就是某一档 NODE 类型。** 根节点初始是 NULL，第一次插入直接变成一个叶子；NODE4 要等第二个不同词进来、叶子分裂时才出现。树里同时存在「叶子」和「四档节点」五种形态。

**误解二：以为升级是在旧节点上插完孩子再换型。** 实际是 `add_child4` 发现满 4 后先分配 NODE16、复制内容与头部、把 `*ref` 指向新节点、free 旧节点，再调 `add_child16` 插入新孩子。插入总发生在换型后的节点上。

**误解三：以为 `copy_header` 只复制布局字段。** 它还复制 `max_score`——那是子树排序分数的聚合。漏掉它不会让树结构出错，却会让 top-k 结果错误，是最隐蔽的一类 bug。

**误解四：以为 `partial` 存了完整公共前缀。** 它最多存 `MAX_PREFIX_LEN = 8` 字节。`partial_len` 可以大于 8，超出的部分要靠 `prefix_mismatch` 里回退到 `minimum(n)` 叶子的逻辑来比对。

**误解五：以为叶子直接挂文档 id 数组。** `art_leaf.values` 指向 `art_values`，里面是 `sorted_array ids`、`sorted_array offset_index`、`array offsets` 三个容器；且小 posting 用 `compact_posting_list_t`、大 posting 才用 `posting_list_t`，这是另一层自适应。

**误解六：以为 ART 自己处理并发。** 换型过程里没有锁，指针改写与 free 都在一次调用内完成。并发安全由更外层的写入管线负责，ART 本身假设单写者。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/art.h` | `art_node` | 公共头部：type、num_children、partial_len、partial[8]、max_score |
| `include/art.h` | `art_node4` / `art_node16` / `art_node48` / `art_node256` | 四档物理布局的 keys/children 数组 |
| `include/art.h` | `art_leaf` / `art_values` | 变长叶子及倒排容器（ids、offset_index、offsets） |
| `include/art.h` | `token_leaf` | 查询期候选：叶子 + is_prefix/root_len/num_typos |
| `src/art.cpp` | `alloc_node` | 按类型 calloc 四档节点并初始化头部 |
| `src/art.cpp` | `copy_header` | 换型时复制 num_children/partial_len/max_score/partial |
| `src/art.cpp` | `add_child4` / `add_child16` / `add_child48` / `add_child256` | 四档插入与逐级升级 |
| `src/art.cpp` | `recursive_insert` | 沿最长公共前缀下降、分裂叶子、发起升级 |
| `src/art.cpp` | `longest_common_prefix` / `prefix_mismatch` / `check_prefix` | 路径压缩的建立、补验与查找比对 |
| `src/art.cpp` | `make_leaf` / `add_document_to_leaf` | 造叶子、维护分数与 posting |
| `include/posting.h` | `compact_posting_list_t` / `posting_t` | 叶子 posting 的紧凑与分块两种容器 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/art.h` 与 `src/art.cpp`，本页所有符号的出处。
- [ART 论文：The Adaptive Radix Tree](https://db.in.tum.de/~leis/papers/ART.pdf)：四档节点、路径压缩与 SIMD 查找的原始设计。
- [Typesense 设计说明 DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：为什么全内存索引与自研相关性模型需要一棵紧凑的 ART。
- [SIMD intra-node search（ART 实现笔记）](https://db.in.tum.de/~leis/papers/ART.pdf)：`art_node16` 用 SSE2 比较 16 个键的原理与掩码技巧。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态用固定结构的 B-tree/段字典承载词项，Typesense 用一棵会随扇出换型的 ART。对照这一页，五条工程启示：

1. **让数据结构随规模变形，比预先按最大值分配更省。** ART 的四档把「词少省内存、词多快查找」同时拿到。给 agent 设计索引时，先估算规模分布，再决定要不要做多档布局——如果规模不可预测，单档的确定性可能更值钱。

2. **换型路径上的每个字段都要有归属。** `copy_header` 复制 `max_score` 这件事说明：只要结构里混了「布局字段」和「语义字段」，换型代码就必须显式处理后者，否则结构对了、结果错了。让 agent 生成这类代码时，应把两类字段分开标注。

3. **路径压缩的缓存要有回退出口。** `partial[8]` 是快路径，`prefix_mismatch` 回叶子取真 key 是慢路径。凡是用固定缓存存变长信息，都要有一个「缓存不够时去哪取真值」的明确出口。

4. **分数放哪一层决定了维护成本。** `max_score` 放节点头部让 top-k 能剪枝，代价是每次插入沿路径更新、每次换型复制。给 agent 设计聚合字段时，先问「读时收益是否大于写时维护」。

5. **无锁结构要求外层声明写者边界。** ART 的换型是一串裸指针操作，把并发安全推给了写入管线。让 agent 复用这类结构时，必须在接口层写清「单写者」假设，否则一旦被多线程调用，损坏的是内存而不是返回一个错误。
