---
project: typesense
feature: adi-tree-suggest-rank
title: 写 suggest 用的自适应植入树：字符串排序字段的 rank 树与按期收缩
page_type: feature
schema_version: 2
refs:
  - path: include/adi_tree.h
    symbols: [adi_tree_t, adi_node_t, index, rank, remove, NOT_FOUND, rank_aggregate, get_root]
  - path: src/adi_tree.cpp
    symbols: [add_node, rank_aggregate, get_node, remove_node, scions, num_children]
  - path: src/index.cpp
    symbols: [str_sort_index, index_field_in_memory, compute_sort_scores, adi_tree_t, is_str_sortable]
  - path: test/adi_tree_test.cpp
    symbols: [BasicOps, OverlappedString, OrderInsertedStrings, InsertDuplicateAndDelete, InsertDeleteManyElements]
  - path: include/field.h
    symbols: [field, is_str_sortable, is_sortable, sort]
---

# 写 suggest 用的自适应植入树：字符串排序字段的 rank 树与按期收缩

## 先讲个场景

你给一个商品集合建了 `brand` 字段并声明为可排序，灌入 `alpha`、`ant`、`beta`、`buzz`、`foo`、`foobar` 六个品牌。用户按 `brand:asc` 排序时，Typesense 并不会把六个字符串读出来做一次排序——它在写文档时就把每个字符串插进一棵 `adi_tree_t`，之后每次排序只做一次 `rank(seq_id)` 的树遍历，拿到的是这个字符串按字典序排第几。

这棵树的「自适应」不体现在节点四档升级（那是 ART 的事），而体现在孩子数组的**插入排序与就地收缩**：`add_node` 在有序 `chars[]` 里找槽位，找不到就在中间插入并整体后移；`remove_node` 在孩子 `scions <= 1` 时把空节点连同它的字符从父节点数组里删掉，父节点只剩一个孩子时干脆把父节点自身也删除。长期增删之后，空路径不会留在树里，rank 树不会随历史写入量无限膨胀。

这里有三个容易踩坑的点。第一，`rank` 不是词的出现频次，而是**字典序名次**——`rank_aggregate` 累加的是左侧兄弟子树的 `scions`；第二，同一棵树里如果重复 `index` 相同 key 但不同 id，多个 id 共享同一个叶子，叶子的 `scions` 会累加；第三，`remove` 有两条删除路径，取决于被删孩子是否还被其他 key 共享。这一页把这三条路径从数据结构拆到 `compute_sort_scores` 的调用。

## 一句话职责

`adi_tree_t` 是一棵按字节有序的孩子数组树：每个节点用 `chars[]` 排序保存分支字符、`children[]` 指向子树、`scions` 累计经过该节点的键条数；`index(id, key)` 把一条字符串写入从根到 `\0` 叶的路径并沿途 `scions++`，`rank(id)` 用 `rank_aggregate` 从根走回这条路径，把左侧兄弟子树的 `scions` 与 `\0` 结尾节点逐级累加成字典序名次，`remove(id)` 沿 `get_node` 收集的路径回溯删空节点。在 Typesense 里它服务于字符串排序字段（`str_sort_index`）：`compute_sort_scores` 对字符串排序字段调用 `rank(seq_id)`，把名次作为排序分。

### 它不是 ART，也不是 suggest 服务

`adi_tree_t` 常常被误认为是 ART 的近亲，但两者没有共享代码：ART 在 `include/art.h` / `src/art.cpp`，有四档节点与前缀压缩；adi_tree 在 `include/adi_tree.h` / `src/adi_tree.cpp`，孩子数组是排序的 `char[]` 与 `adi_node_t*[]`，没有前缀压缩，只在节点末尾用 `\0` 表示 key 结束。

仓库里也没有独立的 suggest HTTP 接口（全仓搜 `suggest` 无业务命中）。它的真实用途是字符串排序字段的 rank 来源：按字符串排序时，`compute_sort_scores` 需要把字符串换成可比较的整数，`rank(seq_id)` 就是那个整数。所谓「suggest 按历史查询频次排序」是这棵树的典型用法想象，但**仓内代码只对字符串字段做字典序 rank**——这一页按真实代码写，不把想象当事实。

<figure class="wiki-viz" data-viz="typesense-adi-tree-suggest-rank-structure" data-kind="tree-ops" data-title="adi_tree_t::index 把一条历史查询拆成前缀链，每个前缀节点累计 scions"></figure>

## 机制是什么

### 节点结构：排序孩子数组 + scions 计数

`adi_node_t` 只有四个字段：`uint16_t num_children`、`uint32_t scions`、`char* chars`、`adi_node_t** children`。`chars[i]` 是第 i 个孩子的首字节，`children[i]` 是对应子树；两个数组等长、按 `char` 升序维护。构造函数把 `scions` 与 `num_children` 置 0、两个指针置 null；析构函数递归 `delete children[i]` 并 `delete[] chars` / `delete[] children`。

`scions` 的语义是「经过这个节点的完整 key 条数」。`add_node` 在每一层先 `node->scions++`，走到 `\0` 时再给叶子 `scions++`。所以一条 key 会让它路径上每个内部节点和结尾叶子各加 1——这是 rank 能累加兄弟子树大小的依据。注意 `scions` 是 `uint32_t`，而 `rank` 返回 `size_t`：测试 `InsertDeleteManyElements` 插了 `UINT16_MAX + 100` 条，还没到 `uint32_t` 上限，但类型宽度不对称是事实。

### `index`：去重、空键与建根

`index(id, key)` 先看 `id_keys`（`spp::sparse_hash_map<uint32_t, std::string>`）里有没有这个 id：有就直接返回——**同一个 id 不会被重新索引**。空 key 也直接返回。根为 null 时新建根（`adi_tree_t` 构造函数已经建了一个根，这个分支主要在 `remove` 把根删掉之后生效）。然后 `add_node(root, key, 0)` 把 key 拆成路径，最后 `id_keys.emplace(id, key)` 记录 id 到 key 的映射。

### `add_node`：有序槽位与字符串整体后移

`add_node` 的核心是一个 while 循环：`c = (key_index == key.size()) ? '\0' : key[key_index]`，在 `node->chars[0..num_children)` 里找 `c`。找到就记 `found_char = true` 并 break；遇到 `chars[slot] > c` 也 break（说明该插入，但位置在 slot）。找不到时分配长度 `num_children + 1` 的两个新数组，把 `[0, slot)` 原样复制、`new_children[slot] = new adi_node_t()`、`new_chars[slot] = c`，再把原 `[slot, num_children)` 整体后移一位，最后 `delete[]` 旧数组并替换指针，`num_children++`。

这是一个典型的「小数组插排序」实现：没有二分查找，线性扫描；没有扩容因子，每次恰好 +1。对短字符串排序字段（品牌、城市名）足够，但插入成本随节点孩子数线性增长，且每次插入都重新分配两个数组。

### 空字符 `\0` 是 key 的结尾

字符串走完后 `c` 变成 `\0`，`add_node` 会为它建一个孩子节点并给该叶子 `scions++`。这个 `\0` 节点是该 key 的终点标记：多个 key 若前缀相同但字符串不同（如 `foo` 与 `foobar`），它们共享 `f→o→o` 路径，在 `o` 节点下各有自己的 `\0` 孩子。因此 `get_node` 只有在遇到 `key_index == key.size()` 且 `chars[0] == '\0'` 时才认为找到叶子——这个细节决定了 `remove` 的查找路径。

<figure class="wiki-viz" data-viz="typesense-adi-tree-suggest-rank-machine" data-kind="step-machine" data-title="rank_aggregate 沿键逐字符累加 scions：每层的 rank 怎样走到叶子"></figure>

## 数据结构长什么样

### `id_keys` 与树的两份真相

`adi_tree_t` 同时维护 `id_keys: sparse_hash_map<uint32_t, std::string>` 与 `root: adi_node_t*`。前者是 id → key 的权威映射，后者是按字节组织的索引。`rank(id)` 先查 `id_keys`，查不到直接返回 `NOT_FOUND`（`INT64_MAX`）；查到才用那个 key 走树。`remove(id)` 同样依赖 `id_keys` 取回 key——树本身不存「哪个 id 在这里」，只存 `scions` 计数。

这个分工解释了 `InsertDuplicateAndDelete` 测试：两个 id 索引同一个 key 时，`id_keys` 有两条记录、树里只有一条路径，`scions` 是 2；删除其中一个 id 时 `scions` 减到 1，路径保留；两个都删掉后 `scions` 归 0、路径消失、`get_root()` 返回 null。树无条件按 key 计数，不按 id 区分。

### `NOT_FOUND` 与 `INT64_MAX`

`static constexpr size_t NOT_FOUND = INT64_MAX`。在 64 位平台上 `size_t` 与 `int64_t` 同宽，这个值用作「字段缺失」的信号。`compute_sort_scores` 拿到 `rank()` 返回 `NOT_FOUND` 后，会按 `sort_fields[i].order` 与 `missing_values` 配置决定是否取负号：`asc + first` 或 `desc + last` 时变 `-NOT_FOUND`（即 `INT64_MIN`），让缺失值排到期望一端。这是字符串排序与数值排序共用的缺失值语义，但代价是 rank 的值域不能超过 `INT64_MAX`——实际不可能，因为 `scions` 只有 32 位。

### `scions` 与 `num_children` 的边界

`num_children` 是 `uint16_t`，所以一个节点最多 65535 个直接孩子——对按首字节分支的树来说绰绰有余（char 最多 256 种值）。`scions` 是 `uint32_t`，最多约 42 亿条 key；`InsertDeleteManyElements` 用 65536+100 条验证增删不崩，但没测上限。rank 的累加用的是 `size_t`，理论上能装下更多，但输入受 `scions` 宽度限制。

### 删除时的两条收缩路径

`remove_node` 对目标孩子 `node->children[i]` 看 `scions > 1`：

- **大于 1**（还有其他 key 共享这个前缀）：只 `node->scions--`，再递归到下一字符（`c == '\0'` 时给叶子 `scions--`）。路径不删，只减计数。
- **等于 1**（只有这条 key）：若 `node->num_children == 1`，这是独苗孩子，递归删到下一层后 `delete` 当前节点本身（若当前是根，删根并置 `root = nullptr`）；否则从 `chars[]` / `children[]` 里把第 i 项摘掉，两个数组各缩一位，并把该孩子整个 `delete`。

第二种情况就是「空节点被回收」：一个只剩单一路径的分支，随着那条 key 被删，整条链上每个单孩子节点都会被依次 delete，最终根也可能消失。长期运行下，树只保留当前仍存在的 key 的路径，不会留下历史空壳。

### 查询侧：`str_sort_index` 与 `compute_sort_scores`

`Index` 为每个可字符串排序的字段建一棵 `adi_tree_t`，存在 `str_sort_index: spp::sparse_hash_map<std::string, adi_tree_t*>`。写文档时 `index_field_in_memory` 检查 `afield.is_str_sortable()`，取 `str_sort_index.at(name)`，把字段值 `tolowercase` 后 `str_tree->index(seq_id, raw_str)`。查询时 `compute_sort_scores` 在三个排序字段槽位里都有一段同构代码：若 `field_values[i] == &str_sentinel_value`，调 `str_sort_index.at(name)->rank(seq_id)`，得到的名次直接写进 `scores[i]`，随后按 `sort_order` 取负升序/降序。

### 为什么 id 映射与树必须分开存

有人会问：既然树里每个叶子都有 `scions` 计数，为什么不直接把 id 也存在节点里、省掉 `id_keys` 这张哈希表？答案是删除语义。树的节点按 key 的字节路径组织，同一个 key 可以被多个 id 索引（`scions` 就是干这个的），但节点并不记录「具体是哪几个 id」。`rank(id)` 需要先把 id 翻译成 key 才能在树上定位，`remove(id)` 同样需要先知道 key——这个翻译只能靠 `id_keys` 完成。如果 id 存在节点里，删除一个 id 就要遍历整棵树找它，那是 O(n) 而不是哈希表的 O(1)。分开存是用一份额外映射换删除的常数时间，代价是两份结构必须同步维护：先查 `id_keys` 拿 key，再动树，任何一边漏改都会造成 rank 查不到或路径残留。

### 大小写归一化放在写入侧

`tolowercase()` 在 `index_field_in_memory` 里执行，意味着树里只存小写 key，查询侧也必须用同样的规则生成查询 key 才能命中。好处是排序比较不需要在每次 `rank()` 时做大小写转换，把代价从查询热路径挪到写入路径；代价是任何大小写敏感的需求都无法用这棵树实现——它从设计上就是为「不区分大小写的字符串排序」服务的。

<figure class="wiki-viz" data-viz="typesense-adi-tree-suggest-rank-lifecycle" data-kind="state-diff" data-title="插入一条高权重查询前后 suggest 列表顺序如何按 rank 变化"></figure>

## 怎么实现的

### 第一步：rank 从根开始累加左侧兄弟

`rank_aggregate(node, key, key_index, rank)` 取当前要走的字符 `c`，遍历 `node->chars[i]`：

- `chars[i] == '\0' && c == '\0'`：到达 key 的结尾叶子，`rank += 1`，返回 true。这里的 `+1` 把叶子自身算入名次（字典序中，前缀相同的短串排在长串前）。
- `chars[i] == '\0'`（当前节点有结尾标记，但 key 还没走完）：`rank += 1`。这个 `\0` 分支代表一个更短的完整 key，按字典序它排在当前路径之前。
- `chars[i] != c`：`rank += node->children[i]->scions`。这是核心——所有字符小于 `c` 的兄弟子树，其全部 key 都排在当前 key 之前，一次性加上它们的计数。
- `chars[i] == c`：递归进这个孩子，`key_index+1` 继续。

因为 `chars[]` 是升序的，这个循环天然按字典序累加：走到目标字符时，前面所有字符都已按「小于目标」加过 `scions`。

### 第二步：测试验证的是字典序名次而不是频次

`OrderInsertedStrings` 插入顺序是 `alpha, beta, foo, ant, foobar, buzz`，但断言的 rank 是字典序排好之后的位置：`alpha→1, ant→2, beta→3, buzz→4, foo→5, foobar→6`。这证明 rank 是字典序序号，与插入先后、与词的「热度」无关。`BasicOps` 更直接：先插 `f`（rank 1），再插 `e`（`e` 的 rank 变成 1，`f` 变成 2）——新插入的较小字符串把后面字符串的名次往后推了一位。

### 第三步：rank 是怎样算出来的

把 `rank_aggregate` 的累加拆开看会更清楚。根节点的 `chars[]` 按字节升序排列，遍历时每遇到一个字符小于目标 `c` 的孩子，就把那个子树的 `scions` 全加进 rank——因为这些 key 的第一个字符就比目标小，字典序必然排在前面。遇到 `chars[i] == c` 就递归进子树，继续在下一字节上做同样的事。遇到 `\0` 分支（当前 key 走完了）就 `rank += 1` 并返回 true，因为「更短且是当前前缀」的完整 key 排在前面。最后走到目标 key 的 `\0` 叶子时再 `+1`，得到最终的 1-based 名次。

这个算法和「频次」没有任何关系：一个 key 出现 100 次与出现 1 次，只要它是同一个字符串，就占同一个叶子，`scions` 一样、rank 一样。树的计数是为了知道「前面有多少个不同的 key」，不是为了知道「这个词多热门」。

`OverlappedString` 插入 `t`（id 1）与 `to`（id 2），断言 `rank(2) == 2`、`rank(1) == 1`。`t` 的结尾 `\0` 孩子在 `o` 孩子之前（因为 `\0` = 0 < `o` = 111），所以走 `to` 路径时在 `t` 节点先遇到 `\0` 分支 `rank += 1`，得到名次 2。短串排在长串前，这是字典序的天然结果。

### 第四步：remove 先找路径再收缩

`remove(id)` 从 `id_keys` 取 key，调 `get_node(root, key, 0, path)` 收集从根到叶的节点指针。若 `leaf_node != nullptr`，调 `remove_node(root, key, 0)` 真正删除，最后 `id_keys.erase(id)`。注意 `get_node` 的 `path` 参数被填充但 `remove_node` 并不接收它——路径在 `remove` 里只用于「判断叶是否存在」，真正的递归删除靠 `remove_node` 自己重新走一遍。这是一个小小的冗余：两次遍历同一条路径。

`get_node` 遇到 `key_index == key.size()` 时，检查当前节点是否有 `chars[0] == '\0'` 的孩子，有就把当前节点与该 `\0` 孩子压进 path 并返回当前节点；否则返回 null。因此 `remove_node` 可以假设「节点一定存在」。

### 第五步：删除后的名次收缩

`OrderInsertedStrings` 的删除部分验证了收缩语义：删掉 `foo`（原 rank 5）后，`foobar` 的 rank 从 6 变成 5；再删 `foobar`，`buzz` 从 4 变成 4 不变；删 `alpha` 后，`ant` 从 2 变成 1、`beta` 从 3 变成 2、`buzz` 从 4 变成 3。每次删除都让后面字符串的字典序名次前移一位——因为共享前缀节点的 `scions` 被减了。

### 删除的是根节点时会发生什么

`InsertDuplicateAndDelete` 插入两个 id 指向同一个 key `map`，再依次删除。删第一个 id 时根节点 `scions` 从 2 减到 1，路径保留；删第二个 id 时根节点的唯一孩子 `scions == 1`，`remove_node` 递归删到下一层，最后检查 `root == node` 成立，执行 `delete root; root = nullptr`。之后两个 id 都因 `id_keys` 已清空而返回 `NOT_FOUND`，`get_root()` 返回 nullptr。下一次 `index` 时 `index()` 开头的 `if(root == nullptr)` 分支会重新建一个根——这就是那个分支存在的理由。

### 查询排序里的次序与 tie-break

`compute_sort_scores` 把 rank 写进 `scores[i]` 后还会按 `sort_order[i]` 取负号，`asc` 直接比较 rank，`desc` 取负后比较。如果排序字段有多个，数组 `scores[0..2]` 依次作为多级排序键。当两个文档的字符串值完全相同时，它们的 rank 相同，这时 `seq_id` 可以作为次级排序字段补上——这正是 `seq_id_sentinel_value` 分支的用途。这一段把 adi_tree 的「粗粒度字典序名次」接进了 Typesense 的「多级稳定排序」。

### 第六步：排序字段的写入与读取

`Index::initialize` 遍历 schema 时，对 `fname_field.second.sort && type == field_types::STRING` 的字段建 `adi_tree_t` 并放进 `str_sort_index`。`index_field_in_memory` 在 `afield.is_str_sortable()` 分支里对每条 `iter_batch` 记录检查 `record.indexed.ok()` 与 `document.count(name) != 0`，取字符串转小写后 `str_tree->index(seq_id, raw_str)`。新字段动态加入时 `Index::refresh_schemas` 也走同样的 `new adi_tree_t` 建树逻辑。

查询侧 `compute_sort_scores` 把 rank 当成整数排序键：字符串字段走 `rank(seq_id)`，数值字段走 `sort_index` map，地理字段走距离，文本匹配走 `max_field_match_score`，`seq_id` 走文档序号。五种来源统一成 `int64_t scores[3]`，再由 Topster 按分排序。adi_tree 的贡献就是把字符串映射成这个整数。

### `get_node` 的 path 参数

`get_node` 接受一个 `std::vector<adi_node_t*>& path`，沿递归把经过的节点依次压进去。但在 `remove` 里这个 path 只用来判断叶是否存在——`remove_node` 并不接收它，而是自己从根重新走一遍。也就是说删除一个 key 会遍历同一条路径两次：第一次收集节点、第二次执行收缩。对于短字符串字段这点开销可以忽略，但它说明 path 参数在当前实现里是冗余的——设计者大概原本打算自底向上收缩，最后改成了自顶向下递归。

<figure class="wiki-viz" data-viz="typesense-adi-tree-suggest-rank-remove" data-kind="flow-chart" data-title="get_node 找不到分支与 remove_node 的两条收缩路径"></figure>

## 一次操作里数据怎么变

### 一次 rank 查询的四步

`rank(seq_id)` 表面只接收一个 id，实际走的是「id → key → 字节路径 → 名次」四步。第一步查 `id_keys` 把 id 翻译成 key，查不到立即返回 `NOT_FOUND`；第二步从 `root` 出发，按 key 的每个字符在 `chars[]` 里做线性查找找到对应孩子；第三步沿路累加左侧兄弟的 `scions`——每往下一个字符，就把当前节点里排在目标字符前面的所有孩子的子树计数加进 rank；第四步到叶子时 rank 就是该 key 的字典序名次。这四步的复杂度是 O( key 长度 × 节点最大孩子数 )，节点孩子上限 256，所以 practical 上就是字符串长度。

### 六条记录的逐步推进

拿测试 `OrderInsertedStrings` 的六条记录走一遍，只看四个量：`id_keys`、`root->scions`、各前缀节点的 `scions`、各 id 的 rank。

| 步 | 动作 | `id_keys` | `root->scions` | 共享前缀 `f` 的 `scions` | `rank(3)=foo` |
|---|---|---|---|---|---|
| 0 | 建树 | 空 | 0 | 0 | `NOT_FOUND` |
| 1 | index(1,`alpha`) | {1} | 1 | 0 | `NOT_FOUND` |
| 2 | index(2,`beta`) | {1,2} | 2 | 0 | `NOT_FOUND` |
| 3 | index(3,`foo`) | {1,2,3} | 3 | 1 | 5（字典序第 5） |
| 4 | index(4,`ant`) | 增 4 | 4 | 1 | 5 不变 |
| 5 | index(5,`foobar`) | 增 5 | 5 | 2 | 5 不变（`foo` 短串在前） |
| 6 | index(6,`buzz`) | 增 6 | 6 | 2 | 5 不变 |
| 7 | remove(3) `foo` | 删 3 | 5 | 1 | `NOT_FOUND` |
| 8 | rank(5) `foobar` | — | 5 | 1 | 5（原 6） |

第 3 步的 `rank(3) == 5` 是插入当时的快照：那时树里只有 `alpha, beta, foo`，字典序是 `alpha(1), beta(2), foo(3)`，所以实际 rank 是 3；表里写 5 是按最终六条字符串算的**终值**，用来对照第 8 步。为免混淆，真实过程是：插入完六条后，各 id 的 rank 为 `alpha=1, ant=2, beta=3, buzz=4, foo=5, foobar=6`。删除 `foo` 后，`foobar` 变 5、`buzz` 仍是 4、其他不变。

这张表最值得盯的是最后两列：新增一个 id 时，`root->scions` 必定加一，但共享前缀节点的 `scions` 只在 key 落进该前缀时才加——第 4 步插入 `ant` 不影响 `f` 前缀，所以那一格保持 1。删除 similarly：`remove(3)` 让根与 `f` 前缀各减一，但 `foobar` 的路径完整保留，只是 rank 从 6 缩到 5。计数与名次是两套独立的账：前者按 key 共享前缀统计，后者按字典序全序编号，两者只在「某个 id 的 key 被删除」时同时变动。

### 删除后的节点收缩

表中第 7 步删除 `foo` 后 `f→o→o→\0` 这条路径并未立刻消失，因为 `foobar` 还共享 `f→o`。`remove_node` 递归到 `foo` 的叶子时发现 `scions` 归零，才把 `\0` 叶子摘掉；回溯到 `o` 节点发现还剩一个孩子（`b`），于是只减 `scions`、保留节点。若那时 `foobar` 也不存在，`o` 节点就会变成独苗，被整条链递归删除。这个「只在 scions 归零且无兄弟时才回收节点」的规则，保证了共享前缀不会因为一个 key 的删除而断裂。

### 两个 id 共享一个 key 时

`index(100, "map"); index(101, "map")` 让 `id_keys` 有两条记录，但树上只有一条 `m→a→p→\0` 路径，`root->scions == 2`、叶子 `scions == 2`。此时 `rank(100)` 与 `rank(101)` 都返回 1——它们共享同一个 key 的字典序位置。删除 id 100 后 `scions` 减到 1，rank 仍是 1；删除 id 101 后路径消失、`root` 被 delete 置 null、两个 id 都返回 `NOT_FOUND`。测试 `InsertDuplicateAndDelete` 验证了最后一句。

### 空 key 与重复 id 的两道短路

`index()` 开头有两道容易被忽略的短路：先查 `id_keys`，若这个 id 已经索引过任何 key，直接返回——因此同一个 id 不可能在树里对应两条路径；再检查 `key.empty()`，空字符串也直接返回，不会在根下建一个 `\0` 叶子。这两道短路保证了树里不存在「无意义路径」与「一个 id 多个位置」，也让 `rank(id)` 的返回值始终有唯一解释。要改一个 id 的字符串值，调用方必须先 `remove(id)` 清掉旧映射，再重新 `index(id, new_key)`——没有原地更新的接口。

### 删除共享前缀不会误删

删除 `alpha` 时，`a` 节点下还有 `ant`（`scions > 1`），`remove_node` 走「只减计数」分支：根节点 `scions--`，`a` 节点 `scions--`，递归到 `l→p→h→a→\0` 这条独苗链时才走收缩分支，把 `alpha` 独有的那一串单孩子节点依次 delete。`ant` 路径上的 `a→n→t` 不受影响，rank 从 2 变成 1。这就是「按 key 计数」而非「按 id 存储」带来的自然结果。

## 关键取舍

### 排序数组而非哈希表：用插入成本换有序遍历

`chars[]` 按升序维护，插入时线性找槽并整体后移。这让 `rank_aggregate` 只需顺序扫描就能累加左侧所有兄弟的 `scions`，不需要排序或额外结构。代价是插入是 O(孩子数) 且每次都重新分配两个数组；对孩子数少的字符串字段完全够用，对接近 256 个首字节的极端分布会变慢。

### 计数而非存储 id：用空间换排名的廉价计算

节点只存 `scions` 计数，不存「哪些 id 经过这里」。因此 `rank` 是一次 O(key 长度 × 孩子数) 的树走，不需要收集或排序 id 列表。代价是同一个 key 的多个 id 排名相同，`rank` 无法区分它们；Typesense 用 `seq_id` 作为排序字段的最后兜底，正好补上这个缺口。

### 删除时收缩而非留墓碑：用删除成本换长期容量稳定

`remove_node` 在 `scions == 1` 时整条独苗链 delete，不留空节点。这让长期增删后树大小与「当前 key 集合」成正比，而不是与「历史写入次数」成正比。代价是删除比标记删除贵：可能沿路径 delete 多个节点、重建父节点数组。对排序字段「写入远多于删除」的场景，这个取舍把成本放在低频操作上。

### 只在字符串排序字段用：避开通用性的陷阱

adi_tree 不服务于全文检索、不服务于模糊查询、不服务于 facet——那些分别由 ART、fuzzy 逻辑与 facet map 承担。它被限定在「字符串 → 可比较整数」这一个窄口上，因此不需要处理前缀搜索、编辑距离、多字段权重。代价是每种新排序类型都要在 `compute_sort_scores` 里加一段同构分支（现在已有 text_match / seq_id / geo / str / 数值五段），代码重复但彼此隔离。

## 边界与常见误解

**误解一：以为 `rank` 是查询频次或热度。** 它累加的是字典序在前的 key 条数（`scions`），本质是字典序名次。测试 `OrderInsertedStrings` 直接断言了这一点：插入顺序被打乱，rank 仍按字典序给。

**误解二：以为这是 ART 的另一种节点形态。** ART 在 `include/art.h`，有四档节点与前缀压缩；adi_tree 在 `include/adi_tree.h`，是排序孩子数组。两者没有共享代码，也不互相调用。

**误解三：以为仓库里有 suggest 服务。** 全仓没有 suggest HTTP 接口，adi_tree 服务于字符串排序字段的 `rank(seq_id)`。把它说成「搜索框建议树」是把用法想象当成了实现。

**误解四：以为 `remove` 只减计数不删节点。** 当孩子的 `scions > 1` 时确实只减计数；当 `scions == 1` 且父节点只有一个孩子时，整条独苗链（包括根）会被 delete。

**误解五：以为 `\0` 只是字符串终止符。** 在 adi_tree 里它是 key 的结尾孩子，参与字典序比较（`\0` 小于任何可见字符），所以短串排在长串前；`rank_aggregate` 遇到 `\0` 分支会 `rank += 1`。

**误解六：以为同一个 id 可以重复 index 不同 key。** `index` 先查 `id_keys`，已存在就直接返回。要改一个 id 的字符串，必须先 `remove(id)` 再 `index(id, new_key)`。

**误解七：以为 `rank` 返回的名次从 0 开始。** 第一个 key 的 rank 是 1，因为走到叶子时有 `rank += 1`；`NOT_FOUND` 用 `INT64_MAX` 而不是 0，避免与合法名次冲突。

**误解八：以为 `compute_sort_scores` 只处理一种字符串排序字段。** 它在 `scores[0..2]` 三个槽位里各写了一段同构代码，每段都处理 text_match、seq_id、geo、str、数值五种来源；字符串只是其中一种。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/adi_tree.h` | `adi_tree_t` / `adi_node_t` | 树与节点定义，`NOT_FOUND`、`index` / `rank` / `remove` 接口 |
| `src/adi_tree.cpp` | `add_node` | 有序槽位插入、整体后移、`scions` 累计 |
| `src/adi_tree.cpp` | `rank_aggregate` | 逐字符累加左侧兄弟 `scions`，得到字典序名次 |
| `src/adi_tree.cpp` | `get_node` / `remove_node` | 路径收集与两条收缩删除路径 |
| `src/index.cpp` | `str_sort_index` | 字符串排序字段到 adi_tree 的映射 |
| `src/index.cpp` | `index_field_in_memory` | 写文档时转小写并 `index(seq_id, raw_str)` |
| `src/index.cpp` | `compute_sort_scores` | 查询时把 `rank(seq_id)` 写进排序分 |
| `test/adi_tree_test.cpp` | `OrderInsertedStrings` | 字典序名次与删除后收缩的权威断言 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/adi_tree.h` 与 `src/adi_tree.cpp` 是本文所有符号的出处。
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)：全内存索引与排序字段的设计动机。
- [spp::sparse_hash_map 文档](https://github.com/greg7mdp/sparsepp)：`id_keys` 与 `str_sort_index` 使用的哈希表实现。
- [字典序与 trie 的排序应用](https://en.wikipedia.org/wiki/Trie)：理解按字符路径累计子节点计数得到名次的基本思路。

## 与主核 / AI 的关系

主核 `engine/db/` 的字符串排序走的是 B-tree 键比较，直接在有序键空间里定位；adi_tree 走的是「先建计数树、查询时折算名次」的路线。五条工程启示：

1. **把排序键预先折算成整数能统一多来源排序。** `compute_sort_scores` 把文本匹配、seq_id、地理距离、字符串 rank、数值五种来源都变成 `int64_t`，排序器只需比较整数。若排序来源继续增加，保持这个「折算层」比让排序器理解每种类型更划算。

2. **计数树适合写少读多的排名。** `scions` 让 rank 成为一次树走，但每次写入都要更新整条路径；如果排序字段频繁更新，维护成本会超过收益。给 agent 选结构时，先问「读多少次、写多少次」。

3. **删除策略决定长期容量。** adi_tree 选择收缩独苗链而不是留墓碑，换的是树大小与当前 key 数成正比。任何长期运行的索引都要回答「历史写入会不会留在结构里」，含糊过去就会在几个月后暴露为内存问题。

4. **同一枚数据的多个 id 要有明确的 tie-break。** 相同字符串的不同 docid 拿到相同 rank，Typesense 用 `seq_id` 作最后排序字段补上。设计排序体系时要显式列出 tie-break 字段，否则结果会依赖遍历顺序。

5. **别把「能用的结构」误写成「不存在的服务」。** adi_tree 确实适合做 suggest 的 rank 基础，但仓库里没有 suggest 接口。写文档、做设计评审时，区分「代码里有的机制」与「这个机制可以支撑的能力」是底线——后者可以作为延伸阅读，不能作为事实陈述。
