---
project: typesense
feature: sorted-array-bounds-search-bits
title: "有序压缩数组的批量查找：先二分定界、再只在界内递归，两个特殊值当保护栏"
page_type: feature
schema_version: 2
refs:
  - path: src/sorted_array.cpp
    symbols: [load, append, insert, at, contains, indexOf, lower_bound_search_bits, lower_bound_search, binary_search_indices, binary_count_indices, remove_value, remove_values, numFoundOf, last]
  - path: include/sorted_array.h
    symbols: [sorted_array, sorted_append_size_required, lower_bound_search_bits, lower_bound_search, binary_search_indices, binary_count_indices, load, at, last, contains, indexOf, numFoundOf, append, insert, remove_value, remove_values]
  - path: include/array_base.h
    symbols: [FOR_GROWTH_FACTOR, FOR_ELE_SIZE, METADATA_OVERHEAD, array_base, required_bits, uncompress, getSizeInBytes, getLength, getMin, getMax]
---

# 有序压缩数组的批量查找：先二分定界、再只在界内递归，两个特殊值当保护栏


这类结构在检索里出现得很频繁：分词后的候选文档集合、过滤条件命中的文档集合、聚合分桶的键集合，都是「有序整数集合」，都需要「一次查一批值」的能力。
## 先讲个场景

一个有序的 `uint32` 集合要同时回答「这批值各自在不在」「这批值一共命中几个」。集合本身是**位压缩**存放的（FOR 编码，`for_select` 按序号取值），因此随机访问某一项要解压计算，比直接读数组贵。

如果对每个待查值各自做一次完整的二分，代价就是「查询数 × 数组的 log」。真实的用法是批量：一次查询里有几百个值。于是实现把批量当成一次整体的区间搜索——**先用两端的最小值与最大值各做一次二分，圈出真正可能有交集的区间，再在这个窄区间里递归二分所有待查值**。

把这一批值按升序送进来，是实现能一次定界的全部前提——`indexOf` 的签名里没有任何「检查升序」的代码，`numFoundOf` 也没有。乱序输入不会报错，只会给出错误的下标。

若对每个值都单独走一次完整二分，成本会随查询规模线性堆叠；而实现选择的是「一次定界 + 界内分治」，把「位置信息」在相邻待查值之间复用起来。

## 一句话职责

`sorted_array` 继承 `array_base`，用位压缩保存一个升序 `uint32` 序列，并额外维护 `min`/`max` 两个边界值。`indexOf(values, len, indices)` 把一批待查值映射成下标（找不到填 `length`）；`numFoundOf(values, len)` 只数命中个数不写下标。两个入口都先做「定界」再用 `binary_search_indices` / `binary_count_indices` 递归。

## 机制是什么

### 两个特殊值把「严格大于」与「严格小于」当成保护栏

`indexOf` 的定界用两个 `do-while`：

头部循环从 `head = -1` 开始，先 `head++` 再对 `values[head]` 做下界二分，条件是 `head < values_len-1 && actual_value > values[head]`——也就是「取到的元素比要找的值还大」时继续往后挪。尾部循环对称：从 `tail = values_len` 开始，先 `tail--` 再对 `values[tail]` 二分，条件是 `tail > 0 && actual_value < values[tail]`——「取到的元素比要找的值还小」时继续往前挪。

这两个循环的意图是：**把落在集合范围之外的待查值全部排除**。比 `min` 还小的值，下界二分会返回第一个元素，而它大于待查值，于是条件成立、`head` 继续前进；比 `max` 还大的值对称地让 `tail` 继续后退。循环结束时 `[head, tail]` 才是真正需要递归的那一段，两端的越界值直接填 `length`（表示「不在这里」）。

这条设计让递归的规模与「实际有交集的待查值个数」相关，而不是与「待查总数」相关。若所有待查值都在集合范围内，两端循环各只走一步，定界几乎没有成本。

<figure class="wiki-viz" data-viz="typesense-f33-sorted-array-bound-then-recurse" data-kind="flow-chart" data-title="批量查找三段：定界头、定界尾、界内递归"></figure>

### 递归二分只朝一个方向收窄

五字节头里除了基准与位宽，还隐含一个前提：**位宽是按当前最大值与最小值算出来的**。`sorted_append_size_required` 里 `bnew = required_bits(M - m)` 就是用新的极值重算位宽——于是追加一个更大的值可能让位宽变大，整段数据的解压解释都随之改变。这就是「快路径 `for_append_sorted` 能就地追加」的前提：它必须自己处理位宽变化。

这条「越界值不进递归」的性质还有一个副作用：`indices` 数组里那些被跳过的位置必须显式填 `length`。源码用两个独立循环分别补头段与尾段（`for(int i = 0; i < head; i++)` 与 `for(int j = values_len-1; j > tail; j--)`），中间那段则交给递归去填。三段拼起来才覆盖整个 `indices`。

`binary_search_indices(values, low_vindex, high_vindex, low_index, high_index, ...)` 取待查区间中点 `pivot_vindex`，对 `values[pivot_vindex]` 在 `[low_index, high_index]` 内做下界二分得到 `in_index`，写进 `indices[pivot_vindex]`（命中则写下标，`actual_value != values[pivot_vindex]` 时填 `length`）。

然后两次递归：左半段 `low_vindex..pivot_vindex-1` 的索引上界变成 `in_index`，右半段 `pivot_vindex+1..high_vindex` 的下界变成 `in_index`。

**两半共用同一个 `in_index`**——这就是它能工作又足够快的原因：待查值数组是升序的（调用方保证），于是「左半段里的值全部小于 `values[pivot_vindex]`」，它们在原数组里的位置不可能超过 `in_index`；右半段同理不可能低于它。每次递归都把可能的区间缩成一半，总代价接近 `O(k log n)` 而不是 `k · log n` 的完整二分，因为两半的区间是**不重叠地递减**的。

这条前提是「待查值必须升序」。源码没有在入口处校验，注释也没写——它由调用方保证。

<figure class="wiki-viz" data-viz="typesense-f33-sorted-array-recursive-halving" data-kind="layer-graph" data-title="一次递归如何把待查区间与目标区间同时收窄"></figure>

## 数据结构长什么样

再补一层：`length_bytes` 与 `size_bytes` 两个字段命名相近但含义不同——前者是「压缩后实际占用的字节数」，后者是「分配到的字节数」。`load` 里 `size_bytes = size_required`、`length_bytes = actual_size`，而后者的值来自 `for_compress_sorted` 的返回值。两者的差值就是这次编码剩余的余量。

这三个数字还与 `for.h` 里的 API 形状配合：`for_compressed_size_bits(n, bits)` 给的是「n 个元素、每元素 bits 位」所需的位数总量，而 `sorted_append_size_required` 把这个位数加上五字节头与四字节余量再返回。于是「容量够不够」的判据是一个纯算术比较，不需要实际试压一次。

`at(index)` 走的是 `for_select(in, index)`——它先解出五字节头里的基准与位宽，再定位到第 `index` 个元素。也就是说**按序号的随机访问在压缩态下是 O(1) 但常数不小**，这也是批量入口要避免逐值调用的直接原因。

这三个宏里有一个不寻常之处：`FOR_GROWTH_FACTOR` 是浮点常量 `1.3`，而乘法结果要转回 `uint32_t`（`(uint32_t)(... * FOR_GROWTH_FACTOR)`）。于是小数组的扩容可能是「向上取整后只多几字节」，而大数组按比例增长——它避免了 2 倍策略在中等规模上的过度浪费。

值得注意的是两半的递归参数并非对称地收紧：左半段的**目标**上界变成 `in_index`，右半段的**目标**下界变成 `in_index`，而待查区间始终是各自减半。于是「目标区间」是随递归不断被切分的那一侧，而「待查区间」只是被分治。

### 五个字段与三个宏

`uncompress` 的默认参数 `len = 0` 在头文件注释里写明「0 表示输出缓冲长度等于输入长度」。于是 `remove_value` 里的 `uncompress()` 与 `insert` 里的 `uncompress(length+1)` 是两种用法：前者解出当前全部元素（删一个），后者解出「删一个时要放新元素」的容量。

| 成员 | 类型 | 语义 |
|---|---|---|
| `in` | `uint8_t *` | 位压缩数据的起始地址 |
| `size_bytes` | `uint32_t` | 已分配的字节数 |
| `length_bytes` | `uint32_t` | 实际用掉的字节数 |
| `length` | `uint32_t` | 元素个数 |
| `min` / `max` | `uint32_t` | 当前最小值与最大值 |

三个宏定义在 `array_base.h`：`FOR_GROWTH_FACTOR = 1.3`（扩容倍数，浮点而非 2 倍）、`FOR_ELE_SIZE = sizeof(uint32_t)`（单个元素按未压缩宽度计数）、`METADATA_OVERHEAD = 5`（元数据占 5 字节）。

`METADATA_OVERHEAD` 的用法遍布全文件：`append` 里 `size_required + FOR_ELE_SIZE` 预留一格、`lower_bound_search_bits` 的调用一律传 `in + METADATA_OVERHEAD`、`load` 里 `sorted_append_size_required` 返回的是 `METADATA_OVERHEAD + 4 + size_bits`。也就是说**压缩数据前面有 5 字节的头**，其中至少 4 字节存着 `base`（最小值），另 1 字节存位宽 `bits`——`indexOf` 里正是这样读的：`uint32_t base = *(uint32_t *)(in + 0); uint32_t bits = *(in + 4);`。

`min`/`max` 的初始值用的是 `numeric_limits` 的两个极端：`max` 从 `uint32_t` 的最小值起、`min` 从最大值起。

<figure class="wiki-viz" data-viz="typesense-f33-sorted-array-layout" data-kind="matrix-grid" data-title="五个字段、三个宏与五字节头的分工"></figure>

这两条路径的代价差一个数量级：中间插入要解压整个集合再重新压回去，而尾部追加只改动末尾。于是「`append` 这个函数名既是追加也是插入」这件事，会让调用方在按升序输入时得到快路径、在乱序输入时付整段重编码的代价。

## 怎么实现的

还有一个与 `sorted_append_size_required` 有关的细节：它返回的是 `METADATA_OVERHEAD + 4 + size_bits`，其中多出来的 4 就是 `append` 里 `min_expected_size = size_required + FOR_ELE_SIZE` 预留的那一格。两处「多四字节」的写法是配套的，改一处会对不上。

### 两个溢出常量为什么这么取值

另外 `length_bytes` 与 `size_bytes` 的区别在插入路径里体现得最明显：`load` 会按 `sorted_append_size_required(max, array_length) * FOR_GROWTH_FACTOR` 重新分配，于是每做一次中间插入，`size_bytes` 都可能变成新值——**它的语义是「最近一次重新编码时分配的容量」，不是「累计分配过的量」。

`max` 的初始值是 `uint32_t` 的最小值（0），`min` 的初始值是最大值（4294967295）。这不是随手取的极端，而是为了让「首次写入」的判断不需要额外的空标志：只要 `min` 还等于最大值，就说明还没写过任何元素。

`load` 里对空数组的处理也能看出同一套思路：`min = array_length != 0 ? sorted_array[0] : 0;` 与 `max = array_length > 1 ? sorted_array[array_length-1] : min;`——长度 1 时 `max` 直接取 `min`，即单元素集合的最小与最大是同一个值。

### 追加有两条完全不同的路径

`append(value)` 先比较 `value < max`：若是，说明新值要插到中间，**整段重新编码**——`uncompress(length+1)` 解出全部元素，`for_lower_bound_search` 找到插入位置，把后面的元素整体后移一格，写入新值，再 `load(arr, length+1)` 压回去，最后 `delete[] arr`。

否则走快路径：算新长度所需的字节数 `sorted_append_size_required(value, length+1)`，比 `size_bytes` 多出 `FOR_ELE_SIZE` 就按 `FOR_GROWTH_FACTOR` 扩容；然后 `for_append_sorted(in, length, value)` 就地追加并返回新的 `length_bytes`。**`for_append_sorted` 返回 0 表示失败**，此时 `append` 返回 `false`——但返回类型是 `size_t`，`false` 就是 0，而 0 也正好是合法下标，于是「失败」与「插在第 0 位」在这个返回值上不可区分。

快路径末尾还会更新边界：`if(value < min) min = value; if(value > max) max = value;`。由于这条路径只在 `value >= max` 时进入，`max` 一定会更新；`min` 的更新条件是恒假的——**除非序列首次写入（`min` 仍是初始的 `uint32_t` 最大值）**。

### 删除有两种，批量那个是双指针归并

`remove_value(value)` 单个删：下界二分找到位置，`found_val != value` 就什么都不做；否则 `uncompress()`、`memmove` 把后面的元素前移一格、以 `length-1` 重新 `load`。注意最后一行 `size_t new_length = (length == 0) ? 0 : (length - 1);`——`length` 此时不可能是 0（前面已经确认找到了元素），于是这个三元表达式恒取后一支，属于冗余保护。


另外要注意 `values_len == 1` 这种最简情形：两个 `do-while` 的续行条件里都有 `head < int(values_len - 1)` 与 `tail > 0`，于是单值查询时两个循环都只执行一次——定界等于「对这个唯一的值做一次下界二分」。此时批量入口与单值入口在代价上没有区别。
`remove_values(sorted_values, len)` 走双指针：解压当前数组到 `curr_array`，新建 `new_array`，两个游标 `curr_index` 与 `sorted_values_index` 同步推进——**相等就两边都跳过，不等就只把当前元素抄进新数组**。循环结束后以 `new_index` 重新 `load`。它假设两个输入都升序且待删值互不重复；若待删列表里有两个相同值，第二个会被漏掉。

第四个场景是全不命中：设待查值全部小于 `min`。头段循环会一路走到 `head = values_len`（或停在最后一个元素），尾段循环停在 0 附近，界内区间可能为空，于是所有下标都被填成 `length`、`num_found` 为 0。这条路径完全不触碰 `for_select`，是「快速给出全否」的最短路径。

<figure class="wiki-viz" data-viz="typesense-f33-sorted-array-append-delete" data-kind="state-diff" data-title="追加的两条路径与删除的两种形态"></figure>

第六个场景是 `remove_values` 删空整个集合：待删列表与集合完全相同，双指针每次都两边同时前进，`new_index` 保持 0，最后 `load(new_array, 0)` 把 `min`/`max` 重置为空数组的取值。此后 `last()` 返回 `UINT32_MAX`，`contains` 恒假。


最后补一个与定界有关的数值细节：`head` 与 `tail` 的初始值是 `-1` 与 `values_len`，都超出合法下标范围。它们先被自减/自增一次才用于第一次二分，因此循环体本身承担了「至少执行一次」的职责——`do-while` 在这里不是风格选择，而是必需的。
## 一次操作里数据怎么变

第五个场景是「待查值本身就是集合的子集」。此时头尾两个循环都只走一步就停，`[head, tail]` 覆盖整个待查数组，递归在几乎不收缩的目标区间里逐个命中——这退化成接近 `k` 次窄区间二分，仍然是批量入口相对「逐值完整二分」的优势所在。

最后补一个空集合的对称边界：`remove_values` 没有 `length == 0` 的早退，它直接 `uncompress()` 然后进入双指针循环——循环条件 `curr_index < length` 立即为假，于是 `load(new_array, 0)` 把集合重置为空。这与 `remove_value` 里的早退形成不一致：一个是「先建再重置」，一个是「直接返回」。

设集合是 `{10, 20, 30, 40, 50}`，`min = 10`、`max = 50`，压缩后 `base = 10`、`bits` 足够表示 `0..40`。

查一批值 `{5, 20, 35, 60}`（升序）。定界头：`values[0] = 5` 比 `min` 小，下界给回 10，`actual_value > values[0]` 成立，`head` 前进；`values[1] = 20` 命中，`actual_value == 20` 不满足 `>`，循环停，`head = 1`。定界尾：`values[3] = 60` 比 `max` 大，下界给回 50，`actual_value < values[3]` 成立，`tail` 后退；`values[2] = 35` 得 40，`actual_value(40) < 35` 不成立，循环停，`tail = 2`。

于是待查区间是下标 1..2（值 20 与 35），目标区间是 `[下限(5), 上限(60)]` 里圈出来的那一段。`5` 与 `60` 直接填 `length`——**它们从未进入递归**。

递归中点取 `pivot_vindex = 1`（值 20），在目标区间里二分命中，写 `indices[1] = 1`（它在集合里第 1 位）；左半段空（`low_vindex=1 > pivot-1=0` 不满足 `high >= low`，直接返回），右半段只有值 35，在 `[in_index, high_index]` 里二分得到「不存在」，写 `length`。

再看 `numFoundOf` 用同一个集合、同一批值：结果应为 1（只有 20 命中）。它的实现与 `indexOf` 几乎逐行对应，只是把「写下标」换成「`num_found++`」。文件里有两条长度不等的分支：`length > values_len` 时走 `bits` 版本（目标数组用 `for_select_bits` 取值），否则走 `uncompress` 出来的数组版本——**按谁的规模决定解压谁**，避免为小规模查询解压整个集合。

最后一个边界：空集合。`last()` 在 `length == 0` 时返回 `UINT32_MAX` 而不是 `max`（因为此时 `max` 还是初始的最小值）；`contains` 与 `indexOf` 在 `length == 0` 时分别返回 `false` 与 `length`。

把六个场景的代价并排看：越界值不进递归、界内值进递归、全不命中时一次 `for_select` 都不做、全命中时几乎不收缩区间。于是「查询规模」与「代价」的关系不是线性的，而取决于待查值与集合的**重叠程度**——这正是定界那两次二分换来的信息。

## 关键取舍

`numFoundOf` 与 `indexOf` 的差别看起来只是「写不写下标」，实则还有一处：`numFoundOf` 不做越界填充，它只累加命中数。于是它对「待查值是否升序」的依赖更隐蔽——定界循环写完 `head` 与 `tail` 之后，界外的值根本没有被处理，因为它们本来就不该计入命中。

- **先定界再递归，而不是逐个二分。** 越界的待查值完全不进入递归；代价是定界本身也要做两次下界二分，且它依赖待查数组升序。
- **递归两半共用同一个 `in_index`。** 每次把目标区间也切成两段，总代价接近 `k` 次二分而不是「k 个完整二分」；代价是必须保证待查值升序，否则分界会切错。
- **压缩存放 + 五字节头。** 空间省一个位宽因子；代价是每次取值都要 `for_select` 计算，随机访问比裸数组贵。
- **中间插入要整段重编码。** 实现简单、保持压缩；代价是一次 `O(n)` 的解压加重新压缩。
- **扩容用 1.3 倍。** 温和增长、浪费少；代价是扩容次数比 2 倍策略多。

## 边界与常见误解
- **`load` 每次都会重新 `malloc` 并 `free` 旧指针。** 它不尝试复用已有缓冲，于是频繁 `load` 会产生持续的分配与释放。
- **`lower_bound_search_bits` 与 `lower_bound_search` 是两份实现。** 前者用 `for_select_bits` 取值、后者直接索引裸数组；同一个 `while (imin + 1 < imax)` 循环结构在两边重复。
- **`binary_search_indices` 与 `binary_count_indices` 各有位压缩与裸数组两个版本。** 四个递归函数两两对应，差别只在取值方式与是否写下标。
- **`numFoundOf` 的两条分支按规模选解压方向。** 集合比查询长时解压查询侧的位压缩副本，反之解压集合；两侧都压缩时它不选「都解压」。
- **`required_bits` 用 `__builtin_clz` 算最高位。** 值为 0 时特判返回 0，否则 `32 - clz(v)`；这个结果直接决定压缩后的位宽与字节数。

- **`append` 返回 0 有两种含义。** `for_append_sorted` 失败也返回 0，而 0 是合法下标；调用方无法从返回值区分。
- **`append` 快路径里对 `min` 的判断恒假。** 该分支只在 `value >= max` 时进入，而 `min` 已初始化过，除非是首次写入。
- **待查数组必须升序，源码不校验。** `indexOf(values, len, indices)` 与 `numFoundOf` 都隐含这一前提。
- **`remove_values` 假设待删值互不重复。** 重复值中后一个会被漏掉。
- **`last()` 在空集合上返回 `UINT32_MAX`。** 不是 -1，也不是 `max` 的当前值。

## 源码落点

- [字段与三个宏](/D:/opensource-repos/search/typesense/include/array_base.h#L11-L32)：`FOR_GROWTH_FACTOR = 1.3`、`FOR_ELE_SIZE`、`METADATA_OVERHEAD = 5`、五个字段与 `required_bits` 的 `__builtin_clz`。
- [头文件里的私有辅助](/D:/opensource-repos/search/typesense/include/sorted_array.h#L14-L54)：`sorted_append_size_required` 的 `METADATA_OVERHEAD + 4 + size_bits`、四个递归辅助的签名。
- [装载与两段式追加](/D:/opensource-repos/search/typesense/src/sorted_array.cpp#L5-L72)：`load` 的 `size_required * FOR_GROWTH_FACTOR`、`append` 的分支与返回 0 的歧义。
- [单个查找](/D:/opensource-repos/search/typesense/src/sorted_array.cpp#L74-L110)：`at` 的 `for_select`、`contains` 与 `indexOf` 的空集处理。
- [两种下界二分](/D:/opensource-repos/search/typesense/src/sorted_array.cpp#L112-L168)：`lower_bound_search_bits` 的 `for_select_bits` 与 `lower_bound_search` 的直接索引，两者 `while (imin + 1 < imax)` 的写法一致。
- [定界与批量入口](/D:/opensource-repos/search/typesense/src/sorted_array.cpp#L170-L232)：`binary_search_indices` 的两半共用 `in_index`、`indexOf` 的两个 `do-while` 与越界填充。
- [删除与计数](/D:/opensource-repos/search/typesense/src/sorted_array.cpp#L234-L340)：`remove_value` 的冗余三元、`remove_values` 的双指针、`numFoundOf` 按规模选解压路径、`binary_count_indices` 的两个版本。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/sorted_array.cpp` 与 `include/sorted_array.h`、`include/array_base.h`，本页所有符号的出处。
- [Frame of Reference 编码（FOR）简介](https://arxiv.org/abs/1204.0338)：本页只用它确认「整数序列减去基准后按固定位宽打包」这一形式的名称与用途，不引用其结论。

## 与主核 / AI 的关系

这是「把批量查询当成一次区间搜索」的一个具体实现：两次下界二分定界、界内递归共用同一个分界点。需要记住的三条边界是——待查数组必须升序，否则分界会切错；`append` 的 0 返回值既是「失败」也是「插在第 0 位」；以及压缩数据前面的五字节头里存着基准与位宽，任何绕过它直接读 `in` 的代码都会读错。把批量查找当成「循环调用单值查找」，会让复杂度与查询数乘以完整二分，而不是接近一次定界加若干次窄区间二分。
