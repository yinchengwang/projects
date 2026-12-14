---
project: typesense
feature: art-exact-range-search
title: ART 上的精确查找与四路范围搜索：数字编码成有序字节串
page_type: feature
schema_version: 2
refs:
  - path: src/art.cpp
    symbols: [art_search, leaf_matches, art_int_fuzzy_recurse, art_int_fuzzy_children, matches, compare_and_match_leaf, recurse_progress, RECURSE, ITERATE, ABORT, encode_int32, encode_int64, encode_float]
  - path: include/art.h
    symbols: [art_tree, art_leaf, NUM_COMPARATOR, LESS_THAN, LESS_THAN_EQUALS, EQUALS, GREATER_THAN, GREATER_THAN_EQUALS, art_int32_search, art_int64_search, art_float_search]
  - path: src/num_tree.cpp
    symbols: [range_inclusive_search, lower_bound]
  - path: src/index.cpp
    symbols: [range_inclusive_search, float_to_in64_t]
---

# ART 上的精确查找与四路范围搜索：数字编码成有序字节串

## 先讲个场景

你在 Typesense 里建了一个商品集合，有 `price`（float）、`created_at`（int64 时间戳）、`stock`（int32）三个数值字段。用户想搜「价格大于 100 且小于 500 的商品」，或者「上周上架的货」。如果引擎把每个数字转成字符串再按字典序比对，`100`、`20`、`9` 三个数的字典序是 `100 < 20 < 9`——范围过滤直接错乱。Typesense 的做法是**把数字编码成保持数值序的字节串，然后在同一棵 ART 树上用四路比较器走范围扫描**。

这里有四个问题需要回答。第一，int32、int64、float 三种类型怎么编码才能保证「数值序 = 字典序」，其中 float 的 IEEE 754 位模式还要处理负数。第二，`art_search` 的精确查找与 `art_int64_search` 的范围查找返回同样的 `art_leaf*`，但比较语义完全不同——精确匹配要整字节相等，范围匹配要逐字节比较并按三态决定递归、迭代还是放弃。第三，`matches` 返回 `RECURSE` / `ITERATE` / `ABORT` 三态：什么时候继续沿当前路径下降，什么时候转去遍历整棵子树，什么时候整枝砍掉。第四，所谓「四路范围搜索」其实是 `LESS_THAN` / `LESS_THAN_EQUALS` / `GREATER_THAN` / `GREATER_THAN_EQUALS` 四种比较器，`EQUALS` 是第五种但走精确路径。

这一页把这四条路径从编码函数一路拆到叶子收集：先看数值如何变成字节，再看 `matches` 三态如何在树遍历中推进，最后看 `num_tree_t::range_inclusive_search` 这条「不走 ART、直接走有序 map」的旁路——它是另一条完全不同的范围实现，别和 ART 范围搜索混为一谈。

## 一句话职责

数字字段通过 `encode_int32` / `encode_int64` / `encode_float` 变成保持数值序的字节串后存进每字段一棵的 ART；精确查找走 `art_search` + `leaf_matches`（整键相等），范围查找走 `art_int*_search` + `art_int_fuzzy_recurse`，用 `matches(a, b, comparator)` 逐字节返回 `RECURSE/ITERATE/ABORT` 三态来沿边界走树，遇到 `ITERATE` 就切到 `art_iter` 把整棵子树的所有叶子纳入结果。

## 机制是什么

### 数字编码：为什么字节序能对上数值序

`encode_int32(n, chars)` 先把 `n` 按大端拆成四个字节 `bytes[0..3]`（`(n >> 24) & 0xFF` 到 `n & 0xFF`），然后对每个字节做半字节展开：`chars[2*i] = (bytes[i] >> 4) & 0x0F`，`chars[2*i+1] = bytes[i] & 0x0F`——即每个字节拆成两个 0..15 的值，占两个字节。注释指向 HBase 的 OrderedBytes 实现。这个展开的目的很实际：ART 的孩子键是单字节，把 4 字节整数展开成 8 个 0..15 的字节后，每个位置都能作为 ART 的一个分支字符，而且大端排列让高位字节先比较——数值大小与字典序一致。

`encode_int64(n, chars)` 更直接：把 8 个字节原样写进 `chars[0..7]`，不做半字节展开。因为 int64 的有符号范围经过大端排列后，字节字典序与数值序的关系要靠 ART 的 `matches` 比较器配合——注意这里用的是 `unsigned char`，有符号 int64 的最高位字节在 0..255 范围内比较。

<figure class="wiki-viz" data-viz="typesense-num-encoding" data-kind="struct-layout" data-title="数字编码成有序字节串：int32 半字节展开、int64 大端、float 符号翻转"></figure>

`encode_float(n, chars)` 是三者中最讲究的：先用 `memcpy` 把 float 的位模式复制到 int32 `i`，再做 `i ^= ((i >> 31) | INT32_MIN)`，最后 `encode_int32(i, chars)`。这是经典的 IEEE 754 符号翻转技巧——负数的位模式按无符号比较会逆序，翻符号位后所有浮点数的无符号位序与数值序一致；正数则翻转最高位把符号位变成 1，让正数排在负数之后。加上 `-0.0` 与 `+0.0` 的位模式差异，这个变换让整个 float 域有序。

### `art_search`：精确查找的整键匹配

`art_search(t, key, key_len)` 从根开始：若当前节点是叶子，`leaf_matches(n, key, key_len, depth)` 判整键相等——它比较 `n->key_len` 与 `key_len`，再逐字节比。内部节点用 `check_prefix` 检查压缩前缀是否匹配，失配返回 null；匹配则通过 `find_child` 找下一字节对应的孩子，沿路径下降。这里没有任何比较器，只有「相等 / 不等」——`art_search` 用于「这个词在不在」的精确判定，比如 `art_fuzzy_search` 入口对精确叶子的单独查找。

### 四路比较器：`matches` 的三态语义

`matches(a, b, comparator)` 是全仓范围比较的核心，注释写着 `Implements ==, <= and >=`，但实现覆盖五种 `NUM_COMPARATOR`：

| 比较器 | `a == b` | `a < b` | `a > b` | 语义 |
|---|---|---|---|---|
| `LESS_THAN` / `LESS_THAN_EQUALS` | `RECURSE` | `ITERATE` | `ABORT` | 找小于边界的词：相等继续走，字节更小说明整棵子树都满足，转向遍历 |
| `EQUALS` | `RECURSE` | `ABORT` | `ABORT` | 精确：只有相等才继续 |
| `GREATER_THAN` / `GREATER_THAN_EQUALS` | `RECURSE` | `ABORT` | `ITERATE` | 找大于边界的词：字节更大说明整棵子树都满足 |

注意 `LESS_THAN` 与 `LESS_THAN_EQUALS` 在 `matches` 里完全同构——区别不在这一层，而在 `compare_and_match_leaf` 的收尾判定。`RECURSE` 表示「当前字节相等，继续沿这条路径下降」；`ITERATE` 表示「当前字节已经满足严格不等式，当前节点整棵子树的所有叶子都合格，转去 `art_iter` 全量收集」；`ABORT` 表示「方向错了，这个分支不可能有合格叶子，砍掉」。

### `art_int_fuzzy_recurse`：沿边界走树的递归

`art_int32_search` / `art_int64_search` / `art_float_search` 三条入口结构相同：先把值编码成字节数组（`encode_int32(value, chars)` 等），然后调 `art_int_fuzzy_recurse(t->root, 0, chars, 8 or 8, comparator, results)`。注意 int32 展开后是 8 字节，int64 与 float（经 encode_int32）也是 8 字节——三条入口统一用 8 字节的编码串。

递归函数有两个分支：

- **叶子**：`while (depth < int_str_len)` 逐字节 `matches(c = l->key[depth], int_str[depth], comparator)`——`ABORT` 直接 return，`ITERATE` 跳出循环，`RECURSE` 继续 depth++。循环结束调 `compare_and_match_leaf(int_str, int_str_len, comparator, results, l)` 决定收不收这个叶子。
- **内部节点**：`partial_len = min(MAX_PREFIX_LEN, n->partial_len)`，`end_index = min(partial_len, int_str_len)`，对压缩前缀 `n->partial[idx]` 逐字节 `matches(c, int_str[depth+idx], comparator)`——`ABORT` 返回，`ITERATE` 转 `art_iter(n, ...)` 全量收集，`RECURSE` 继续。前缀走完 `depth += n->partial_len`，再 `art_int_fuzzy_children` 遍历孩子。

<figure class="wiki-viz" data-viz="typesense-art-range-path" data-kind="tree-ops" data-title="范围搜索沿边界走树：RECURSE 下降、ITERATE 转整枝遍历、ABORT 砍枝"></figure>

`art_int_fuzzy_children` 对四档节点分别遍历孩子，每个孩子先 `matches(child_char, int_str[depth], comparator)`：`RECURSE` → 递归 `art_int_fuzzy_recurse`，`ITERATE` → `art_iter(child, ...)` 整枝收集，`ABORT` → 跳过。这里也有残留的 `printf` 调试语句（同模糊搜索那条路径）。

### `compare_and_match_leaf`：严格不等号才排除精确叶子

叶子是否收集由这个函数定：若 `comparator == LESS_THAN || comparator == GREATER_THAN`（**严格**不等），则逐字节比较 `int_str[i]` 与 `l->key[i]`，只要发现任一字节不同就把叶子加入结果并 return；如果所有字节都相同（即叶子恰好等于边界值），不加入——这正是严格大于/小于排除等值的原因。其余比较器（`LESS_THAN_EQUALS`、`GREATER_THAN_EQUALS`、`EQUALS`）直接 `results.push_back(l)`。

这个实现有个值得记下的细节：严格比较器下，叶子只要在一个字节上与边界不同就收集，不再管是大于还是小于——因为走树路径已经通过 `matches` 的三态保证了方向正确，到这里只需排除「完全相同」这一个特例。

### `num_tree_t::range_inclusive_search`：不走 ART 的旁路

`src/num_tree.cpp` 里的 `range_inclusive_search(start, end, ids, ids_len)` 是另一条实现：它用 `std::map<int64_t, ids_t> int64map` 的 `lower_bound(start)` 找起点，然后 `while (it != end && it->first <= end)` 顺序遍历，把每个键的 ID 列表解压、合并进 `consolidated_ids`，`timsort` 排序后用 `ArrayUtils::or_scalar` 与已有结果做并集。这是一条「有序 map + 顺序扫描」的范围实现，与 ART 字节树毫无关系——它服务于数值过滤路径（`filter` 里的范围条件），而 `art_int64_search` 服务于在 ART 上按数值比较找词项。两者都在仓里，别混。

<figure class="wiki-viz" data-viz="typesense-art-search-vs-range" data-kind="state-diff" data-title="同一 int64 值走 art_search 与 art_int64_search：整键相等 vs 逐字节比较语义"></figure>

## 数据结构长什么样

### 五种比较器与三态枚举

`include/art.h` 定义 `enum NUM_COMPARATOR { LESS_THAN, LESS_THAN_EQUALS, EQUALS, GREATER_THAN, GREATER_THAN_EQUALS }` 与 `enum recurse_progress { RECURSE, ITERATE, ABORT }`。`matches` 的 switch 覆盖五种，`default: abort()`。两套枚举把「比较语义」与「树遍历动作」解耦——同一个三态被四档节点的遍历代码共用，这正是「四种比较器共用一棵字节树」的结构性原因。

### 编码串的固定长度

三条 `art_int*_search` 入口都用长度 8 的编码串：`encode_int32` 虽把 4 字节展开成 8 字节，`encode_int64` 写 8 字节，`encode_float` 经 `encode_int32` 也是 8 字节。固定 8 让 `art_int_fuzzy_recurse` 的 `int_str_len` 参数在三条路径上一致，递归里 `depth < int_str_len` 的边界也统一。`MAX_PREFIX_LEN = 8` 恰好等于编码串长度，意味着一个压缩前缀节点可能把整个编码串都吞进 partial——这就是 `partial_len = min(MAX_PREFIX_LEN, n->partial_len)` 与 `end_index = min(partial_len, int_str_len)` 两处钳制的来由。

### `art_leaf` 的键与比较

`art_leaf` 的 `key` 是变长字节串，`key_len` 含结尾 `\0`。数值索引里存的是编码后的字节串，`compare_and_match_leaf` 遍历 `i < l->key_len` 逐字节比。注意 `int_str` 长度传的是 8，而 `l->key_len` 可能是 9（8 字节编码 + `\0`）——严格比较时遍历到 `\0` 位，`int_str` 没有第 9 位，`int_str[i]` 会越界读。这是这段实现里一处真实的边界隐患，阅读时要意识到 `compare_and_match_leaf` 的循环上界用的是叶子的 key_len 而非编码串长度。

### 三条编码路径的对照

| 入口 | 编码函数 | 编码串 | 关键点 |
|---|---|---|---|
| `art_int32_search` | `encode_int32` | 8 字节（4 字节 × 半字节展开） | 大端拆字节后每字节拆成两个 0..15 的值 |
| `art_int64_search` | `encode_int64` | 8 字节（原样大端） | 8 个字节直接写，`unsigned char` 比较 |
| `art_float_search` | `encode_float` → `encode_int32` | 8 字节 | 位模式符号翻转后再半字节展开 |

三条路径最终都把值变成 8 字节，交给同一个 `art_int_fuzzy_recurse`。差别只在编码阶段：int32 为了配合 ART 的字节分支做了半字节展开，int64 直接用 8 字节，float 先把 IEEE 754 位模式翻转到有序域再复用 int32 的展开。这解释了为什么递归函数的 `int_str_len` 参数对三条路径都能写死成 8——它是编码串长度，不是原始类型的字节数。

### 精确查找与范围查找的输入对照

`art_search(t, key, key_len)` 收的是**原始字节串**（字符串词项或已编码的数值串），`key_len` 由调用方给；`art_int*_search(t, value, comparator, results)` 收的是**数值**，编码在函数内部完成，串长固定 8。前者的 `leaf_matches` 用 `n->key_len` 与传入 `key_len` 比整键，后者的 `compare_and_match_leaf` 用 `int_str` 与叶子键逐字节比。两者返回的都是 `art_leaf*`，但「相等」的定义一个是整键一致、一个是比较器语义下的合格——这是同一数据结构上两种正交的查询契约。

### `art_iter`：ITERATE 触发的整枝收集器

`art_iter(n, int_str, int_str_len, comparator, results)` 是 `ITERATE` 分支的落点。它不接收 `depth`，也不做 `matches` 判定——一旦切进来，就把当前节点当作「整棵合格子树」处理：若是叶子直接 `compare_and_match_leaf`，若是内部节点则按 NODE4/16/48/256 递归遍历所有孩子，直到把所有叶子收完。这与 `art_int_fuzzy_recurse` 的「沿边界精确定位」形成对照：前者是完全遍历，后者是路径搜索。`ITERATE` 的本质是一次模式切换——从「比较字节找方向」切换到「不再比较，整枝全收」，这也是为什么 `matches` 的三态里 `ITERATE` 之后不再回头。

## 怎么实现的

### 第一步：编码阶段决定后续所有比较

`encode_int32` 的半字节展开让每个字节值落在 0..15，ART 的 NODE16 恰好能按字节直接索引；`encode_int64` 直接大端写 8 字节，NODE256 覆盖 0..255；`encode_float` 的符号翻转让负数也进入有序域。编码一旦定下，`matches` 的字节比较就能直接反映数值比较——这是整条机制的地基。

### 第二步：精确查找走 `art_search`

`art_search` 不接收比较器，只用 `leaf_matches` 判整键相等。它在 `art_fuzzy_search` 入口被用来找精确叶子置顶，在普通字符串查询里被用来定位词项。范围搜索不会走这条路——它需要比较器来决定方向。

### 第三步：范围查找把值编码后交给递归

`art_int32_search(value, comparator, results)` 先 `encode_int32(value, chars)`，再 `art_int_fuzzy_recurse(t->root, 0, chars, 8, comparator, results)`。比较器原样往下传，沿途每个孩子、每个压缩前缀字节、每个叶子字节都用同一个 `matches` 判定。

### 第四步：三态驱动遍历

`RECURSE` 沿当前路径下降；`ITERATE` 切到 `art_iter` 把整棵子树的所有叶子收进结果（因为当前字节已经严格满足不等式，后续字节无论是什么都不影响「满足」这个结论）；`ABORT` 砍掉不可能有结果的分支。这套三态让范围搜索的访问量正比于「边界路径长度 + 满足条件的子树大小」，而不是整棵树。

### 第五步：叶子收尾排除等值

`compare_and_match_leaf` 对严格比较器逐字节找差异：有差异就收，全等就不收；对非严格比较器直接收。`LESS_THAN` 与 `LESS_THAN_EQUALS` 在 `matches` 里同构，差别全在这个收尾函数——这是理解「四路」的关键：比较器的语义分散在遍历与收尾两处。

### 第六步：`num_tree` 旁路服务于过滤

`range_inclusive_search` 用有序 map 的 `lower_bound` + 顺序遍历 + `or_scalar` 并集实现闭区间，走的是完全不同的数据结构。它服务于 `filter` 条件的数值范围过滤，返回的是文档 ID 列表；ART 的 `art_int*_search` 返回的是词项叶子，供后续倒排查询用。两条路径的输入输出都不同，只是共享「范围」这个概念。

## 一次操作里数据怎么变

假设索引里存了 int64 值 10、20、30、40 的编码叶子，查询「大于 20」（`GREATER_THAN`）。

1. **编码**：`encode_int64(20, chars)` 写出 8 字节大端串。
2. **根递归**：根节点 partial 与编码串前几位相等 → `RECURSE`，沿路径下降。
3. **分叉点**：某个节点的孩子字节是 `30` 的编码高位，与边界字节比较为「大于」 → `ITERATE`，切到 `art_iter` 把这棵子树所有叶子收进结果（30、40 都进）。
4. **另一分叉**：孩子字节是 `10` 的编码高位，比较为「小于」 → `ABORT`，整枝砍掉，10 不会被访问。
5. **叶子**：走到恰好等于 20 的叶子时，`compare_and_match_leaf` 发现所有字节相同，严格比较器不收它——20 被排除。
6. **返回**：`results` 含 30、40 两片叶子，各自带着 posting 指针进入后续检索。

若比较器换成 `GREATER_THAN_EQUALS`，第 5 步直接 `push_back`，20 也进结果——`matches` 的遍历行为完全不变，只有收尾判定不同。

同场景换成字符串精确查找 `art_search(t, "20", 2)`：不编码、不比较器，直接按字节相等找叶子并返回——路径更短，语义更窄。

再走一次闭区间场景 `[20, 40]`（比较器拆成「>= 20」与「<= 40」两路，各跑一次 `art_int64_search` 再取交集），看边界怎么处理。第一路 `GREATER_THAN_EQUALS` 沿 20 的编码走：分叉点孩子字节比边界小 → `ABORT` 砍掉 10；字节相等 → `RECURSE` 继续；字节更大 → `ITERATE` 收整枝（30、40）。走到恰好 20 的叶子时，非严格比较器直接 `push_back`，20 被收进结果。第二路 `LESS_THAN_EQUALS` 沿 40 的编码走：孩子字节比 40 大 → `ABORT`；相等 → `RECURSE`；更小 → `ITERATE` 收整枝（10、20、30）；40 的叶子因非严格比较器被直接收。两路结果按文档 ID 求交，得到 20、30、40。`matches` 的遍历行为在两路里完全对称，只是 `ITERATE` 的方向相反——这正是「四路比较器共用一棵字节树」的具体形态。

最后看 float 的边界。查「价格 < 0」时，`encode_float(-1.5f, chars)` 先把位模式符号翻转，使 -1.5 的无符号位序落在 0 之前；查「价格 > 100.0」时，`encode_float(100.0f, chars)` 翻转最高位让正数排在负数之后。两路 `matches` 用同一个 `LESS_THAN` / `GREATER_THAN` 比较器，无需知道输入是 float——符号翻转已经在编码阶段把所有浮点值映射到有序域。这就是为什么 encode 阶段值得单独写一节：它把类型的复杂性一次性消化掉，让后续的树遍历保持类型无关。

## 关键取舍

**有序编码 vs 转字符串。** 编码保持数值序，让范围扫描能直接走树；代价是数字字段要额外存一份编码字节串，且 float 的符号翻转技巧需要对 IEEE 754 有精确理解。

**三态遍历 vs 全树比较。** `RECURSE/ITERATE/ABORT` 让范围搜索只访问边界路径与满足条件的子树，代价是 `matches` 的语义要逐个比较器验证，且严格/非严格差别被拆到两个函数里。

**固定 8 字节编码串 vs 变长。** 三条入口统一 8 字节，递归边界简单；代价是 int32 要半字节展开（空间翻倍），float 经 int32 展开也是 8 字节。

**ART 范围搜索 vs num_tree 有序 map。** 两者都在仓里但服务不同场景：前者从词项树找叶子，后者从有序 map 找文档 ID。并存让各自简单，代价是概念上容易混淆。

## 边界与常见误解

**误解一：以为 `LESS_THAN` 与 `LESS_THAN_EQUALS` 在遍历时就分叉。** 不是。`matches` 里两者完全同构，差别只在 `compare_and_match_leaf` 的收尾——严格比较器排除等值叶子。

**误解二：以为 `encode_float` 直接存 IEEE 754 位。** 它先 `memcpy` 到位模式，再做 `i ^= ((i >> 31) | INT32_MIN)` 的符号翻转，最后经 `encode_int32` 半字节展开。直接存位模式会让负数逆序。

**误解三：以为 `art_int64_search` 与 `art_search` 可以混用。** 前者编码值 + 比较器 + 三态遍历，后者整键相等查找。同一份编码字节串走两条路，返回叶子集合可能相同但语义完全不同。

**误解四：以为 `range_inclusive_search` 也走 ART。** 不走。它在 `num_tree.cpp` 里用 `std::map::lower_bound` + 顺序遍历 + `or_scalar` 并集，是数值过滤路径的独立实现。

**误解五：以为 `ITERATE` 只是「继续走」。** 它意味着当前字节已严格满足不等式，当前节点整棵子树都合格，因此切到 `art_iter` 全量收集——这是一个从「沿边界走」到「整枝扫描」的模式切换。

**误解六：以为 `compare_and_match_leaf` 遍历编码串长度。** 它遍历 `l->key_len`（叶子键长，含 `\0`），而 `int_str` 传的是 8。严格比较器下若叶子键长超过编码串，会越界读——这是这段实现里一处真实的边界隐患。

**误解七：以为范围搜索路径没有调试输出。** `art_int_fuzzy_children` 里同样残留 `printf("\nNODE4\n")` 等语句，与模糊搜索路径一样会在生产查询时写标准输出。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/art.cpp` | `encode_int32` / `encode_int64` / `encode_float` | 数字编码成有序字节串 |
| `src/art.cpp` | `art_search` / `leaf_matches` | 精确整键查找 |
| `src/art.cpp` | `matches` | 五比较器到三态的映射 |
| `src/art.cpp` | `art_int_fuzzy_recurse` / `art_int_fuzzy_children` | 沿边界走树与孩子遍历 |
| `src/art.cpp` | `compare_and_match_leaf` | 叶子收尾与严格不等排除等值 |
| `src/art.cpp` | `art_int32_search` / `art_int64_search` / `art_float_search` | 三条范围入口 |
| `include/art.h` | `NUM_COMPARATOR` / `recurse_progress` | 比较器与三态枚举 |
| `src/num_tree.cpp` | `range_inclusive_search` | 有序 map 旁路的范围过滤 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/art.cpp`、`include/art.h` 与 `src/num_tree.cpp`，本页所有符号出处。
- [HBase OrderedBytes（GitHub）](https://github.com/apache/hbase/blob/master/hbase-common/src/main/java/org/apache/hadoop/hbase/util/OrderedBytes.java)：`encode_int32` 注释引用的有序编码来源。
- [IEEE 754 浮点数位模式（Wikipedia）](https://en.wikipedia.org/wiki/IEEE_754)：`encode_float` 符号翻转技巧的背景。
- [Adaptive Radix Tree 论文](https://db.in.tum.de/~leis/papers/ART.pdf)：ART 四档节点与前缀压缩的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 的数值索引走 B-tree 与有序比较器，比较语义直接定义在键类型上；Typesense 把数字编码成字节串后复用字符串 ART。五条启示：

1. **有序编码能让一种索引结构服务多种类型。** float 符号翻转 + 大端展开让 ART 无需感知数值类型就能做范围查询。给 agent 设计多类型索引时，优先考虑「编码到有序域」而不是为每种类型建一套树。
2. **比较语义要分散在遍历与收尾两处验证。** `LESS_THAN` 与 `LESS_THAN_EQUALS` 在 `matches` 里相同、在 `compare_and_match_leaf` 里不同。只测其中一处会漏掉等值边界的 bug。
3. **三态遍历是范围查询的高效骨架。** `RECURSE/ITERATE/ABORT` 把「沿边界走」与「整枝扫描」统一在一个递归里。给 agent 写范围查询时，这个骨架比「先定位再扫描」更紧凑。
4. **并存的相似实现要在文档里划清边界。** ART 范围搜索返回词项叶子，`num_tree` 范围过滤返回文档 ID；两者同名「范围」但输入输出不同。给 agent 写工具时，相似概念要明确标注适用场景。
5. **边界越界是真实风险。** `compare_and_match_leaf` 用叶子键长而非编码串长遍历，存在越界读隐患。代码自审时要特别关注「两个长度不等的缓冲在同一循环里」的场景。
