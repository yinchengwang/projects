---
project: typesense
feature: or-iterator-union
title: or_iterator 的多词并集：最小 ID 的归并去重与惰性推进
page_type: feature
schema_version: 2
refs:
  - path: include/or_iterator.h
    symbols: [or_iterator_t, advance_smallest, curr_index, take_id, intersect, get_its]
  - path: src/or_iterator.cpp
    symbols: [or_iterator_t, advance_smallest, next, skip_to, id, valid, take_id, advance_non_largest]
  - path: include/posting_list.h
    symbols: [posting_list_t, iterator_t, advance_smallest, all_ended, result_iter_state_t]
  - path: src/posting_list.cpp
    symbols: [advance_smallest, all_ended, skip_to]
---

# or_iterator 的多词并集：最小 ID 的归并去重与惰性推进

## 先讲个场景

用户搜 `"iPhone OR 苹果"`（同义词展开成两组倒排），你想把两组文档 id 合成一份去重的候选集。最直觉的实现是把两条列表各自遍历一遍、把 id 塞进一个 `vector`，再排序去重——但当每组都有几十万个 id 时，这份临时数组要占几 MB，而且必须等全部遍历完才能用。更糟的是，上层求交往往只要「当前最小的候选 id」，根本用不着一次性拿到全部。

`or_iterator_t` 把这层并集做成惰性的：它持有一个子迭代器数组 `its`，构造时把 `curr_index` 指向当前 id 最小的那个子迭代器；每次 `id()` 返回这个最小值；`next()` 调 `advance_smallest()` 把所有「当前 id 等于这个最小值」的子迭代器都往前推一步（可能多行同时命中同一个 id，一次推进就把重复消掉），然后重新扫描出新的最小值。整个并集过程中，同一个 id 只会被吐出一次，且不需要额外的排序或去重数组——去重是归并的副产品。

这一页把 or_iterator 从构造、advance_smallest、skip_to 到 take_id 逐层拆开，回答三个问题：为什么并集要先找最小、重复 id 怎么被天然消掉、以及它与 posting_list_t 的 merge 有什么分工。

## 一句话职责

`or_iterator_t` 把一组 `posting_list_t::iterator_t` 包成一条惰性的、去重的有序序列：构造时 `curr_index` 指向最小 id，`advance_smallest()` 推进所有持有该最小值的子迭代器并重新定位下一位，`id()`/`next()`/`skip_to()` 提供标准迭代器接口，`take_id()` 复用排除/过滤判定。

## 机制是什么

### 并集 = 归并去重，不是拼接

两条有序序列的并集之所以能在线性时间内做出且天然去重，靠的是「每次只推进最小的一侧」。若两个子迭代器当前 id 都是 5，`advance_smallest` 会把两者都推进——5 只被返回一次。若一个是 5、一个是 9，只推进持有 5 的那个，直到它追上或超过 9。这个过程既保持结果有序，又消掉重复，不需要 `unordered_set`。or_iterator 正是这套归并算法的迭代器封装。

### 构造时的最小值定位

`or_iterator_t(vector<iterator_t>& its)` 用 `std::move(its)` 接管传入的迭代器数组，把 `curr_index` 初始化为 0，然后从下标 1 开始扫：若 `its[i].id() < its[curr_index].id()` 就更新 `curr_index`。构造完成时，`curr_index` 已经指向 id 最小的子迭代器。注意它只比较 `id()`，不检查 `valid()`——前提是所有传入的子迭代器都有效。

### advance_smallest 的两阶段推进

`advance_smallest()` 是核心。第一阶段：记下 `smallest_value = its[curr_index].id()`，把 `curr_index` 重置为 0，然后遍历所有子迭代器——凡 `its[i].id() == smallest_value` 的都调 `next()`；凡推进后 `!valid()` 的调 `destroy()` 并从数组里 erase，同时 `i--` 补偿下标前移。这一阶段把所有重复的最小 id 一次性消掉。第二阶段：重新扫描剩余子迭代器，找新的全局最小值，把 `curr_index` 指向它。两阶段合起来保证「推进→重定位」的完整性。

### next 与 valid 的边界

`next()` 先看 `its.size()`：0 个直接跳过；2 个时用 `posting_list_t::all_ended2(its)` 判断（`!its[0].valid() || !its[1].valid()`），默认分支用 `all_ended`（所有都无效才停）。只要还有未结束的子迭代器就调 `advance_smallest()`。`next()` 返回 `!its.empty()`，即并集是否还有下一个。注意这里的终止判定是「任一个还有」——这正是 OR 语义（并集只要有一条列表还有元素就继续）。它与求交的 `at_end`（任一个结束就停）正好相反。

### id() 直接取 curr_index

`id()` 返回 `its[curr_index].id()`，不做任何搜索——最小值定位在构造与每次 advance_smallest 的第二阶段已完成，`id()` 是 O(1)。`valid()` 返回 `!its.empty()`。`skip_to(id)` 把所有子迭代器都 `skip_to(id)`，推进后无效的同样 destroy + erase，再重新找最小 curr_index。这让 or_iterator 能参与上层求交里的追赶。

### take_id 的过滤语义

`or_iterator_t::take_id(istate, id)` 与 posting_list_t 的同名函数逻辑一样：排除集命中返回 false，过滤集存在时用 binary_search 判定，否则 true。它在 `or_iterator_t::intersect` 里被调用——or_iterator 之间还能再求交（多组同义词展开结果之间的 AND），此时每组是一个去重后的并集序列。

<figure class="wiki-viz" data-viz="typesense-or-iterator-structure" data-kind="graph-relate" data-title="多个 posting_list iterator 汇入 or_iterator_t：持有子迭代器数组，并集为什么要先排序再归并"></figure>

### 与 posting_list_t::merge 的分工

`posting_list_t::merge` 也做并集，但它是一次性把结果写进 `vector<uint32_t>`——它用 `advance_smallest` 找最小值后 push_back，最后把所有剩余 id 全倒进结果。or_iterator_t 则不物化结果，而是把归并过程做成可惰性消费的迭代器。前者适合「最终要完整结果集」的场景（如最终候选列表），后者适合「要边生成边参与下一步求交」的场景（如同义词展开后立刻与第三个词求交）。两者共享 `advance_smallest` 这个原语，但一个输出 vector，一个输出迭代器。

<figure class="wiki-viz" data-viz="typesense-or-union-vs-intersect" data-kind="state-diff" data-title="intersect 与 or_iterator 对同一组列表的结果差异：交集取共同 ID、并集取所有 ID，词组查询里 AND/OR 的实现分界"></figure>

### 一条查询里的组合路径

在真实的词组查询里，这两类算子会串联：每个同义词组内部用 or_iterator 做并集展开，产出的各条 or_iterator 再送进 `or_iterator_t::intersect` 做组间求交，最终得到「每个同义词组至少命中一个词」的文档集合。这条流水线的每一级都是惰性的——并集边生成边喂给求交，求交边判定边回调给打分。若把任一级换成物化数组，就会在中间结果上付出不必要的内存与拷贝。这正是 or_iterator 存在的理由：它不是独立的查询功能，而是让同义词展开能嵌进求交流水线的适配器。

值得注意的是，这条流水线里「并集」与「交集」用的是两套不同的终止逻辑：组内 or_iterator 用 all_ended（所有子迭代器耗尽才停），组间 intersect 用 at_end（任一组耗尽就停）。两套逻辑叠加，恰好实现「每个同义词组至少命中一个、且所有词组都要命中」的语义。理解这一点，就能明白为什么 or_iterator 不复用 posting_list_t 的 merge 而另写一套——它要的不是一份结果，而是一个能参与后续 AND 判定的流式序列。

## 数据结构长什么样

### or_iterator_t 的字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `its` | `vector<posting_list_t::iterator_t>` | 子迭代器数组，move 接管 |
| `curr_index` | `int` | 当前最小 id 所在的子迭代器下标 |

只有两个字段，没有结果缓冲——去重与有序完全靠其下标维护，这是「惰性并集」能零额外内存的原因。

### 与 result_iter_state_t 的关系

`take_id` 用外部的 `result_iter_state_t`，它携带排除集与过滤集。`or_iterator_t::intersect(vector<or_iterator_t>&, istate, func)` 把多个 or_iterator 当作待求交的序列，复用 posting_list_t 那套 equals/advance_non_largest 归并框架——只是元素类型是 or_iterator_t 而不是原始 iterator_t。

### 子迭代器的来源

子迭代器由 `posting_list_t::new_iterator(start, end, field_id)` 构造，可带块区间（用于并行切窗）与 field_id。or_iterator_t 接管后负责它们的生命周期：析构时对每个 `its[i]` 调 `destroy()` 释放 uncompress 出的裸数组。advance_smallest 里 erase 某个子迭代器前也先 destroy。

### 两个字段为何足够表达并集

or_iterator 不保存「已经输出过哪些 id」——那是显式去重的做法，需要 set 或 bitmap。它只靠 `its` 数组与 `curr_index` 两个字段。原因在于归并去重的状态完全隐含在子迭代器的当前位置里：所有子迭代器都已推进到「大于上一次输出值」的位置，所以任何时刻 `curr_index` 指向的 id 必然是尚未输出的最小候选。上一次输出的 id 之所以不会重现，是因为所有持有它的子迭代器在上一轮都被 next() 过了。这份「无状态」特性让 or_iterator 的内存占用与结果规模无关，只与参与归并的列表个数有关。

### 与 posting_list_t::iterator_t 的字段对照

`posting_list_t::iterator_t` 有 `curr_block`、`curr_index`、`end_block`、`field_id` 与三个裸数组指针 `ids`/`offset_index`/`offsets`，它遍历的是单条列表内部；or_iterator_t 的 `its` 装的是多条列表的 iterator，`curr_index` 是「在数组里选哪一个 iterator」，而非 iterator 内部的位置。两层 index 名字相同、语义不同：读代码时 `its[curr_index].id()` 里外层 curr_index 选列表，内层 iterator 的 curr_index 选块内位置。理解这个嵌套，才能读懂 advance_smallest 为什么要同时操作两层游标。

### 有效期的隐式前提

构造函数不检查 `its` 是否为空，也不检查每个 iterator 是否有效，`id()` 直接访问 `its[curr_index].id()`。因此调用方必须保证：传入至少一条有效迭代器。这与 `posting_list_t::new_iterator` 不同——后者允许 start 与 end 相同表示空区间。or_iterator 把这个前提写在设计约定里而非代码检查里，属于性能优先的 C++ 风格；传空数组会在第一次 id() 时越界，而不是返回「无效」。实际调用路径里，子迭代器来自 `new_iterator`，而它保证每条有效列表至少返回 root_block 的迭代器，所以这个前提在正常流程中成立——但自定义调用方若传入空 vector，就绕过了这层保证。

<figure class="wiki-viz" data-viz="typesense-or-advance-smallest" data-kind="step-machine" data-title="advance_smallest 选出最小 ID 的一轮：只有最小 ID 的子迭代器被推进，重复是怎么被消掉的"></figure>

## 怎么实现的

### 第一步：move 接管而非复制

构造函数 `or_iterator_t(vector<iterator_t>& its): its(std::move(its))` 用移动语义接管迭代器数组。原因：`posting_list_t::iterator_t` 持有 uncompress 出的裸指针，复制会导致双重释放；它也定义了 move 构造与 move 赋值（把 rhs 的指针置空）。or_iterator_t 自身也有 move 构造/赋值，方便放进 vector 里传递。

### 第二步：构造期的扫描

`for (size_t i = 1; i < this->its.size(); i++) if (its[i].id() < its[curr_index].id()) curr_index = i;`——线性扫一遍找最小。这一步假设 its 非空且全部有效；空数组会在 id() 里越界，所以调用方需保证至少一条列表。

### 第三步：advance_smallest 的重复消除

遍历时 `if (its[i].id() == smallest_value) its[i].next();`——关键是「所有等于最小值的都推进」。若三个子迭代器当前都是 5，三个都 next()，5 只对外吐一次。若只有一个是 5，只推进它。这就是 OR 并集去重的全部机制：不需要 set，靠「同一值一次性全推进」实现。

### 第四步：无效迭代器的清理

推进后 `if (!its[i].valid()) { its[i].destroy(); its.erase(its.cbegin()+i); i--; }`。erase 会让后面的元素前移，所以 `i--` 补偿，保证不跳过下一个。`destroy()` 释放 uncompress 出的裸数组——这是必须的，因为 iterator_t 的析构函数虽也会 destroy（auto_destroy 默认 true），但这里显式 erase 前先 destroy 更清晰，且 and 场景 clone 出来的迭代器 auto_destroy 为 false 时也要手动清。

### 第五步：重新定位 curr_index

第二阶段 `new_smallest_value = UINT32_MAX`，遍历剩余 its，凡 `id() < new_smallest_value` 就更新 curr_index 与 new_smallest_value。`curr_index` 在此前已重置为 0，所以若之后没找到更小（理论上不会，因为数组非空），它仍指向 0。这一步把「下一轮的最小值」准备好，让 id() 可以 O(1) 返回。

### 第六步：skip_to 的批量追赶

`skip_to(id)` 把所有子迭代器都 skip_to 目标，推进后无效的清理，然后重新找最小 curr_index。与 advance_smallest 的区别：它是「跳到指定 id」而非「前进一步」，用于上层求交里追赶某个较大的 id。返回 `!its.empty()` 表示并集是否还有元素。

### 第七步：or_iterator_t::intersect 的复用

多组并集之间求交时，`intersect` 按 or_iterator 数量分三路：0 返回、1 遍历、2 与默认用 equals/advance_non_largest。这与 posting_list_t::block_intersect 结构相同，只是 `func(id, its)` 不传 index（or_iterator 层没有并行窗口）。`advance_all` 在 or_iterator 层调用 `it.next()`，若返回 false（并集耗尽）就把该 or_iterator 从 vector 里 erase——这与 posting_list_t 的 advance_all 不同（后者不 erase，因为底层 iterator 有 end_block 边界）。

### 第八步：析构的资源闭环

`~or_iterator_t()` 遍历 its 逐个 `destroy()`，释放每个子迭代器 uncompress 出的裸数组。配合 advance_smallest/skip_to 里 erase 前的 destroy，以及 move 语义里把 rhs 指针置空，整条所有权链条闭环：每块裸数组恰好被释放一次。

## 一次操作里数据怎么变

以两条倒排求并为例：A=[3,9,12]（词 "iPhone"），B=[5,9,20]（词 "苹果"），构造 or_iterator 后连续取四次：

| 轮次 | A 当前 | B 当前 | curr_index→id | 动作 |
|---|---|---|---|---|
| 构造 | 3 | 5 | 0 → 3 | 扫一遍，最小是 A 的 3 |
| next 1 | 9 | 5 | 1 → 5 | 3 推进到 9；新最小是 B 的 5 |
| next 2 | 9 | 9 | 0 → 9 | 5 推进到 20；新最小是 A 的 9（A、B 都是 9？见下） |
| — | — | — | — | 9 被 A、B 同时持有，一次推进两边都动 |

实际上第 2 轮后 A=9、B=9 同时命中，下一轮 advance_smallest 会把两者都 next()，9 只吐一次。这里为展示去重，把重复场景单独列出：

| 轮次 | A 当前 | B 当前 | 输出 id | 推进对象 |
|---|---|---|---|---|
| 1 | 3 | 5 | 3 | 只有 A |
| 2 | 9 | 5 | 5 | 只有 B |
| 3 | 9 | 9 | 9 | A 和 B 一起（去重） |
| 4 | 12 | 20 | 12 | 只有 A |
| 5 | 无效 | 20 | 20 | A 已耗尽被 erase |

### 并集 vs 拼接 vs 交集

| 操作 | 机制 | 是否去重 | 是否保序 |
|---|---|---|---|
| or_iterator 并集 | 推进最小、同值全推 | 是 | 是 |
| 简单拼接 | 两列表顺序连接 | 否 | 否 |
| 集合交集 | 相等才输出、推进较小 | 天然无重复 | 是 |

同一个 id 在两条列表都出现时，只有并集会把它归为一处——这是同义词查询的关键：用户不会因为 "iPhone" 和 "苹果" 都命中同一文档就看到两次。

### 与 take_id 过滤的组合

若上层还带了过滤集（如只看某个分类的文档），take_id 会在 func 回调前拦下不在过滤集里的 id。注意 take_id 只影响「是否输出」，不影响推进——即使 id 被过滤掉，advance_smallest 仍会推进子迭代器。这意味着过滤不会卡住归并流程，只是减少输出。

### skip_to 与 next 的状态差异

`next()` 是「前进一步并把同值全推」，`skip_to(id)` 是「所有子迭代器都跳到指定 id 并重新定位 curr_index」。在求交流水线里，当并集组需要追赶另一个词列表的较大 id 时，走的是 skip_to 路径：它先让每条子迭代器各自 `skip_to(target)`，无效者清理，再重新扫描出剩余中的最小值。两者的共同点是「推进后必重定位 curr_index」——这是 or_iterator 的不变量，任何改变子迭代器位置的动作都必须以重定位收尾，否则 id() 会返回过期的最小值。差别在于推进的跨度：next 跨一步，skip_to 跨到任意目标。这解释了为什么 or_iterator 能同时支持「作为并集被消费」与「作为求交的一方被追赶」两种角色。

## 关键取舍

### 取舍一：惰性迭代器 vs 物化 vector

惰性省内存、能与后续求交流水线化，代价是不能随机访问、不能回头。posting_list_t::merge 选择物化，适合最终结果的场景；or_iterator 选择惰性，适合中间步骤。两者互补而非替代。

### 取舍二：同值全推进去重 vs 显式 set

用「推进所有最小值」消重，零额外内存、O(1) 空间；代价是正确性依赖「所有子列表各自有序且内部无重复」这个前提。若输入列表本身有重复 id，这个方法仍会去重（同值全推），但若列表无序就会漏。

### 取舍三：curr_index 缓存 vs 每轮扫描

缓存当前最小值下标让 id() 是 O(1)，代价是每次 advance_smallest 都要做两轮扫描（推进一轮、重定位一轮）。对子迭代器数量不多的场景（同义词展开通常几个词），两轮扫描很便宜。

### 取舍四：erase 清理耗尽迭代器 vs 保留空壳

erase 让数组保持紧凑，valid() 只需判断非空；代价是 erase 时 std::vector 的元素搬移。保留空壳会简化代码但每轮都要跳过无效项。or_iterator 选择紧凑，因为子迭代器数量小、erase 成本可接受。

### 取舍五：or_iterator 层不做并行

posting_list_t 的求交有 block_intersector 做并行，or_iterator 的 intersect 没有窗口切分。原因是并集通常作用在少量同义词列表上，且它常作为求交的输入而非顶层操作——并行化收益低、复杂度高。

## 边界与常见误解

**误解一：以为 or_iterator 会物化一份去重结果数组。** 它只在 `its` 里维护子迭代器与 curr_index，没有结果缓冲；去重靠推进所有同值子迭代器实现。

**误解二：以为并集的终止条件是「所有子迭代器都结束」。** 恰好相反：`next()` 用 `all_ended`（所有无效才停）——只要有一条还有元素就继续，这是 OR 语义，与求交的 `at_end`（任一结束就停）相反。

**误解三：以为 `id()` 每次都扫描找最小。** 最小值在构造与每次 advance_smallest 第二阶段已定位到 curr_index，`id()` 只是 O(1) 取值。

**误解四：以为重复 id 需要额外的 set 去重。** 不需要；advance_smallest 把所有持有最小值的子迭代器一起推进，同一个 id 只对外吐一次。

**误解五：以为 erase 子迭代器时不用 destroy。** 必须 destroy——每个 iterator 持有 uncompress 出的裸数组，erase 前不释放会泄漏；代码里 destroy 与 erase 成对出现。

**误解六：以为 or_iterator::intersect 会并行。** 它复用了求交的三路归并框架，但没有 block_intersector 那样的窗口切分，是纯串行的。

**误解七：以为 take_id 过滤会推进游标。** take_id 只决定「是否输出当前 id」，不推进；即使 id 被过滤，advance_smallest 仍照常推进所有最小值迭代器。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/or_iterator.h` | `or_iterator_t` | 两个字段：its 数组与 curr_index |
| `src/or_iterator.cpp` | `or_iterator_t` 构造函数 | move 接管、扫描定位最小 curr_index |
| `src/or_iterator.cpp` | `advance_smallest` | 推进所有最小值迭代器、清理无效、重定位 |
| `src/or_iterator.cpp` | `next` | all_ended 终止判定与推进 |
| `src/or_iterator.cpp` | `skip_to` | 批量追赶指定 id |
| `src/or_iterator.cpp` | `take_id` | 排除集与过滤集判定 |
| `include/or_iterator.h` | `intersect` | 多组并集之间的串行求交 |
| `src/posting_list.cpp` | `advance_smallest` | posting_list_t 层同名原语，merge 与 or_iterator 共用 |
| `include/posting_list.h` | `result_iter_state_t` | 过滤/排除状态 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`or_iterator_t` 全部符号出处。
- [归并算法（k-way merge）](https://en.wikipedia.org/wiki/K-way_merge_algorithm)：多路有序序列归并去重的经典背景。
- [C++ std::vector::erase](https://en.cppreference.com/w/cpp/container/vector/erase)：erase 后的下标前移，对应 advance_smallest 里的 `i--`。
- [C++ 移动语义](https://en.cppreference.com/w/cpp/utility/move)：`std::move(its)` 与 iterator_t 的 move 构造，避免裸数组双重释放。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：同义词与多词查询的设计背景。

## 与主核 / AI 的关系

主核（`engine/db/`）把查询算子做成有明确输入输出的阶段；Typesense 把并集做成可惰性消费的迭代器，直接嵌进求交流水线。五条工程启示：

1. **惰性中间表示省内存且可组合。** or_iterator 不物化结果，能与后续求交流水线化；给 agent 设计查询算子时，优先把中间步骤做成迭代器而非数组。
2. **去重可以是归并的副产品。** 「推进所有同值子迭代器」零额外内存就实现去重，比事后 set 去重更省；但前提是输入各自有序无重复，这个不变量要写清楚。
3. **终止条件体现语义。** 并集用「任一有元素就继续」、交集用「任一结束就停」，一字之差是 OR 与 AND 的本质；给 agent 写归并代码时要先明确是哪一种。
4. **裸指针所有权要在所有路径闭环。** destroy 出现在 advance_smallest、skip_to、析构三处，move 时把 rhs 置空；任何一条路径漏掉都是泄漏或双重释放。
5. **缓存下标换来 O(1) 访问。** curr_index 让 id() 免扫描，代价是每次推进多一轮扫描；小数量子迭代器场景下这是划算的，但数量大时要重新评估。
