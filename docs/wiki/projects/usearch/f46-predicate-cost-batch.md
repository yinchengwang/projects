---
project: usearch
feature: predicate-cost-batch
title: 谓词代价分级与批量大小：按一次调用的开销决定多久问一次
page_type: feature
schema_version: 2
refs:
  - path: src/lib.hpp
    symbols: [usearch_predicate_t, usearch_predicate_cost_t, predicate_of, predicate_t, no_predicate_t, cheap_predicate_t, expensive_predicate_t, expensive_predicate, expensive_predicates, thread_allocator_t]
  - path: c/usearch/types.h
    symbols: [usearch_predicate_cost_t, usearch_predicate_cost_cheap_k, usearch_predicate_cost_expensive_k, usearch_predicate_t, usearch_predicate_callback_t, usearch_admit_k, usearch_reject_k]
  - path: src/dense_index.cuh
    symbols: [usearch_dense_search]
  - path: src/dense_specializations.cuh
    symbols: [search, search_with_expensive_predicate]
  - path: src/types.cpp
    symbols: [usearch_predicate_cost_name, usearch_predicate_cost_from_name]
  - path: cpp/usearch/types.hpp
    symbols: [predicate_t]
  - path: c/test.c
    symbols: [admits_even, expect_expensive_narrows]
---

## 先讲个场景

同一条过滤查询，谓词可能只是“节点编号是偶数吗”这种纯算术判断，也可能每次都去外部数据库或权限服务查一次键。前者的单次调用几乎免费，把几十个键攒起来一起问反而多出缓冲与转存的成本；后者是一次昂贵的往返：为四个键就打一次请求，网络开销完全压过计算，所以要把一轮内攒到的键尽可能合并成一次问完。

USearch 没有为这两种情境要求不同的谓词接口。调用方只额外填一个字段：`usearch_predicate_t.cost` 是 `cheap`（0）还是 `expensive`（1）。引擎据此把它包进两种不同的 C++ 类型之一，再走两条不同的提交路径。档位既不是精度参数，也不是算法控制参数，它只回答“调用这位回调一次有多贵”，进而决定一次带多少键。下面就看这两条路径各在何处分开、又各自怎样把判定结果交回给搜索。

<figure class="wiki-viz" data-viz="usearch-f46-predicate-cost-flow" data-kind="flow-chart" data-title="cost 经 predicate_of 分到两条不同提交路径"></figure>

<figure class="wiki-viz" data-viz="usearch-f46-predicate-cost-costs" data-kind="matrix-grid" data-title="档位、包装类型与回调携带键数的对应"></figure>

## 一句话职责

`usearch_predicate_cost_t` 是一个只有两个有效值的枚举，写在 `usearch_predicate_t` 里随回调传入。`predicate_of` 把它变成 `predicate_t` 变体：没有回调时是 `no_predicate_t`，`expensive` 时是 `expensive_predicate_t`，其余是 `cheap_predicate_t`。`cheap_predicate_t` 让引擎在每次评分四路时立即回调；`expensive_predicate_t` 让引擎改用每线程缓冲的 `expensive_predicates`，把一轮的键攒起来，在 `settle_predicate` 时调一次回调。

## 机制是什么

### 一个枚举值，三种变体

`predicate_of(usearch_predicate_t)` 的判定只有两行：`callback == nullptr` 时返回 `no_predicate_t`，也就是说 `cost` 填什么都无关，因为没有回调；其余情况下看 `cost == usearch_predicate_cost_expensive_k`，是则为 `expensive_predicate_t`，否则（包括 0 与任何未知数值）走 `cheap_predicate_t`。所以“便宜”是默认档，“昂贵”必须显式声明。C++ 头的 `predicate_t` 也有对应的构造重载：接受单个键返回布尔值的函数对象时写死 cheap，接受键数组与准入数组的函数对象时默认 expensive，并以第二个实参允许改为 cheap。

### cheap：随评分交付

`cheap_predicate_t` 的 `operator()` 是模板函数，接收 `std::span<util::uuid128_t const, extent_>` 的键与同长度的 `admissions` 输出。它在栈上开两块 `std::array`，把 16 字节的 UUID 键 `bit_cast` 成 `usearch_key_t`，把 `c_admissions` 先填成 `usearch_reject_k`，然后调用一次 C 回调，把 `c_admissions` 的值写回引擎的 `admission_t`。`extent_` 由 `ask_quad` 的 `with_static_extent<quad_lanes_k>` 选出，值为 1 到 4。它没有自己的缓冲区，也不持有分配器，因此是引擎可见的无状态包装。引擎调它是通过 `ask_quad`，同时也正是“一次评分四路”这一步。

### expensive：按轮交付

`expensive_predicate<payload_type_>` 有四个成员：一个 `usearch_predicate_t`，以及 `keys`、`payloads`、`admissions` 三个 `util::growing_buffer`，分配器是 `thread_allocator_t`。`push(items, payloads)` 只做追加：每个候选把键 `bit_cast` 成 `usearch_key_t`、把载荷原样保存、把一项 `usearch_reject_k` 追加到 `admissions`。`drain(on_admitted)` 是唯一调用回调的地方：如果 `keys` 为空直接返回；否则用整个 `keys.size()` 作为 `count` 调一次 C 回调，然后逐位查看结果，对每个 `usearch_admit_k` 调用一次回调 `on_admitted`，最后清空三个缓冲。它实现 `an_aggregating_predicate` 概念，因此在 `ask_quad` 里落到另一个重载上；由引擎在合适的时刻调 `settle_predicate` 触发 `drain`。

### 多线程下的每线程家族

`expensive_predicates<payload_type_>` 不直接继承前者，而是持有 `usearch_predicate_t` 和一个装着 `expensive_predicate` 的 `growing_buffer`。它的 `open(executor)` 在第一个线程的 arena 上重建数组，为每个线程构造一个 `expensive_predicate`，并用各自线程的 `thread_allocator_t`。`of_thread(thread)` 取回本线程的那个。于是引擎驱动线程并行时，每个线程在自己的线程上攒、在自己的轮结束时送，不同线程之间没有共享的按键缓冲。`drain` 回调里如果只有值读取，则线程安全；如果共享外部状态，仍由调用方自己同步。

### 一次调用的代价模型

假设单次 C 回调有固定开销 F（进入函数、跨语言/跨边界调用、查状态），外加每个键的处理成本 c。cheap 每批 4 个键，处理 N 个键要调用 ceil(N/4) 次，总成本是 ceil(N/4)·F + N·c。expensive 在一轮内只调一次，处理同样 N 个键的成本是 F + N·c，另加三个缓冲的追加、回读、清空的成本。这两式说明档位的影响只在 F·(调用次数−1) 这一项：当 F 相对 c 很大（比如 c 是查外部库），expensive 收益显著；当 c 很小（比如纯内存里的奇偶判断），固定成本本来就不大，额外的缓冲与转换反而可能亏。对写入 `cost` 的判断应当落到这两项上，而不是凭“批量总是更快”。

### 分派发生在最外层

C 入口 `usearch_dense_search` 读 `arguments->predicate`，经 `predicate_of` 得到 `predicate_t`，再把整个变体作为 `verbs.search` 的参数往下传，而不是在调用处做三套分支。落到 `src/dense_specializations.cuh` 的 `search` 时，`with_predicate` 把 `std::variant` 拆成三种：`no_predicate_t` 调不带过滤的 `search`；`cheap_predicate_t` 把谓词直接交给 `search_if`；`expensive_predicate_t` 则先调 `search_with_expensive_predicate`。后者按 `config.traversal` 构造 `expensive_predicates<walk_payload_t>` 或 `expensive_predicates<scan_payload_t>` 并传给 `search_if`。变体、`if constexpr` 和概念约束让三条路径各自实例化，避免运行时按回调形状分支。

### 谁替 expensive 预留内存

构造 `expensive_predicate` 时三个缓冲是空的。真正分配发生在 `open_predicate`（对 `expensive_predicates` 调 `open`）与 `reserve_predicate`（对每线程实例调 `reserve`）里。批量层 `for_each_row_` 在拿到执行器后先调 `open_predicate`，再逐个线程调 `reserve_predicate(thread_predicate(predicate, thread), candidates)`，其中 `candidates` 是一轮可能攒下的候选上限（与连接度、`expansion_factor` 有关）。`reserve_exactly` 在这三个缓冲上各预留一轮最宽情况所需的容量；如果分配失败，`reserve_predicate` 返回 `out_of_memory_k`。因为缓冲来自执行器每个线程的 arena 且每次调用开始都会重置，热路径里没有 `new`。

### 适配层如何遵守同一个 cost 字段

C++ 绑定的 `predicate_t` 构造函数为单个键的谓词写 `usearch_predicate_cost_cheap_k`，为批量谓词默认写 `usearch_predicate_cost_expensive_k`，并允许显式覆盖。Python 侧单参数可调用对象在注册时同样写 cheap，只有用 `Batch(handler, cost=...)` 才读 `cost` 字段；否则张量的 `admissions` 视图与一次性调用语义对应不上。Rust、Swift 也各自把 `cheap`/`expensive` 常量带进 `usearch_predicate_t`。命名辅助 `usearch_predicate_cost_name` 与 `usearch_predicate_cost_from_name` 只做字符串↔枚举的转换，不参与任何调度判断。

<figure class="wiki-viz" data-viz="usearch-f46-predicate-cost-timeline" data-kind="timeline-gantt" data-title="空态对比：逐路回调与成批回调的调用时间轴"></figure>

## 数据结构长什么样

先看 C ABI 层面的 `usearch_predicate_t`：三个字段 `callback`（函数指针，可为空）、`state`（原样传给回调的不透明指针）、`cost`（枚举，0 或 1）。它是纯数据，按值复制进入引擎。紧随其后的 `usearch_predicate_cost_t` 只有两个具名常量，头文件中以 `= 0` 与 `= 1` 固定取值；C ABI 的稳定性由这些固定取值保证，C++ 侧的枚举与它一一对应。

C++ 层把这一结构与回调一起装进 `std::variant<no_predicate_t, cheap_predicate_t, expensive_predicate_t>`。三个分支都是只含 `usearch_predicate_t` 字段的小对象：`no_predicate_t` 空，`cheap_predicate_t` 有一个已配置为按四路调用的回调，`expensive_predicate_t` 有一个已配置为按轮调用的回调，只差在类型标签上。它的尺寸相当于一个最大字段加一个判别索引，因此 `predicate_of` 的返回值可以作为参数按值传递，没有堆分配。

真正的缓冲在 `expensive_predicate` 内，共三个 `util::growing_buffer`，分别存 `usearch_key_t`、`payload_type_`（引擎用 `walk_payload_t` 或 `scan_payload_t`，经 `node_predicate` 转发）与 `usearch_admission_t`。它们在 `reserve` 时一次预留一轮最大容量，之后 `push` 以 `push_back_reserved` 追加，不需要再检查容量。`expensive_predicates` 再包一层 `growing_buffer<thread_predicate_t>`：外层数组由第一个线程的 arena 分配，元素本身的缓冲由各线程自己的 arena 分配，所以数组与元素的生命周期脱离；这也解释了为什么 `open` 必须在每次执行器启动后再调。`thread_predicate_t` 是 `expensive_predicate<payload_type_>` 的类型别名。

比较两份缓冲的内存形态可以看出取舍：`cheap_predicate_t` 的数组都在函数栈上，长度由模板参数 `extent_` 决定（至多四），函数返回即消失，因此完全不需要预留或释放；`expensive_predicate` 的长度要到运行时才由 `keys.size()` 决定，必须放在可增长的缓冲区里，但容量可以在每轮开始前通过 `reserve_exactly` 定好，热路径上不再扩张。第三个缓冲 `admissions` 与 `keys` 同步追加，初值 `usearch_reject_k`，因此回调若漏写某个位置，该键按拒绝处理，不需要额外清零。三个缓冲追加的 `usearch_key_t` 与外部传入的 `util::uuid128_t` 尺寸相同，逐位转换只是类型层面的 `bit_cast`，不改变字节内容。

还要注意 `payloads` 的类型：引擎按查询方式选择 `walk_payload_t` 或 `scan_payload_t` 作为模板实参，所以同一份 `expensive_predicate` 模板在行走与扫描两条路径上实例化出不同的类型。行走时载荷是一个带 `node_id` 与距离的 `scored_node_t`；扫描时载荷记录行号，让 `on_admitted` 能把通过者映回结果位置。`drain` 不解释载荷的语义，只做“通过就原样回传”，因此各条路径只需保证自己传给 `on_admitted` 的回调会解释那份载荷。缓冲清空只把长度置零，不释放分配，下一轮的 `push` 复用同一段内存。

## 怎么实现的

### 入口：从 C 结构到变体

`usearch_dense_search` 一开始调用 `predicate_of(arguments->predicate)`，结果就地成为一个局部 `predicate_t`。之后它把该变体传进 `punned.verbs.search(...)`。一步 `visit_punned` 按驻留类型分派，同时 `accepts_traversal` 会检查：当带回调且驻留不是 RAM 时返回 `unsupported_k`，因为主机谓词无法在设备游走中执行；`cost` 填成什么并不能改变这一点——一个 `cost=cheap` 的谓词在 VRAM 上同样会被拒绝。这点与网页或 SDK 文档里“代价只决定 batch”的说法并不冲突：代价只影响主机侧回调的提交节奏，不改变“能否在设备上调用”。

### 分派：variant 与 with_predicate

`with_predicate` 是 `dense_specializations.cuh` 里的一个小助手，它用 `std::visit`-式分派把一个泛型 lambda 应用到变体的三种类型之一。因此每种变体对应的分支体在编译期只对一种类型展开。`expensive_predicate_t` 分支调用 `search_with_expensive_predicate`，那里新建 `expensive_predicates<typename index_type_::walk_payload_t>`（或 scan 版）并传给 `index.search_if(...)`。`cheap_predicate_t` 分支直接把 `narrowing` 本身传给 `search_if`；由于 `cheap_predicate_t` 满足 `an_immediate_predicate`，它走 `ask_quad` 的四路即时路径。`no_predicate_t` 分支绕开过滤，直接调用 `search`。

### 为什么“一轮”与“一次调用”不同

对 `walk`，一轮的边界是 `settle_fold(fold)`：一个候选节点弹出后，它的邻居按四路分组评分、送入 `ask_quad`；所攒的候选最终由 `settle_predicate` 统一结算。`predicate_fold::settle()` 在 `search_around` 每展开一个节点后调用一次，所以同一线程内一轮的范围大致是“一个已弹出节点的全部未访问邻居”。对 `scan`，一轮的边界由扫描器对应的逻辑决定，攒下的候选长度取决于 `scan_scorer_t::step_rows_k` 一类的批大小。所以 expensive 一次携带的键数不是全局常数，它随图的连接度与扫描的步长变动；题目的“批量大小”是指这个动态量，而非某个可配置常量。从源码看没有第三个“中等档”或全局批大小设置。

### `node_predicate` 如何携带 cost

RAM 侧的引擎内部谓词以 `node_id_t` 为键，而 C 回调接收 UUID 键。`node_predicate` 把用户谓词包住并在两套签名间转换：它可以在 `operator()` 里把节点 ID 映射成键再交给立即型谓词；也可以在 `push` 里只做同样的键翻译，然后转发给用户的聚合型 `push`，`drain` 则透传。于是 `expensive_predicate` 的 `push` 收到的是已经翻译好的 `util::uuid128_t`，再 `bit_cast` 回 C 键类型并追加。这种包装保证同一段引擎代码不用知道 PREDICATE 是立即型还是聚合型。

### 多线程与重入限制

`expensive_predicates` 的每个线程实例使用 `executor.arena(thread)`。这意味着 `push` 与 `drain` 必须发生在拥有该线程 arena 的那个执行器线程上，这由引擎的任务分发保证。回调自身不应重入同一索引的搜索——头文件注释提到不要在回调里等待该调用自己的完成，因为该调用可能正等待回调返回。由于 `cost=expensive` 的回调只在 `drain` 时被调用，这一点与 cheap 相同，区别只是调用的时刻更靠后，所以耗时更长的回调对一次 `search_if` 的延迟放大更明显。

### 与谓词家族里其他成本的关系

除回调开销外，`predicate_fold` 还有一层与代价无关的预筛：`contends_` 判断候选是否“有资格进入结果堆”。它可能使谓词根本不被调用，因此“expensive 时每轮一定回调一次”也不成立：某一轮里如果没有候选进入 `contends_`，或攒下为空，`drain` 会早退，不调用回调。回调收到多少键 = 经过 `contends_` 筛选、且属于本轮的那部分候选。

## 一次操作里数据怎么变

设 `connectivity = 16`，`expansion_factor = 8`，一轮从一个候选节点展开 16 个邻居。先看 `cost=cheap` 的这次查询：`predicate_of` 得到 `cheap_predicate_t`，被传入 `search_if`；`predicate_fold::absorb` 把这一批评分结果按资格筛出至多 16 个 contenders，然后 `ask_quad` 以 `with_static_extent<4>` 每次取 4 个，把它们送进 `cheap_predicate_t::operator()`。在栈上形成 `c_keys[4]` 与 `c_admissions[4]`，`c_admissions.fill(usearch_reject_k)` 先全部置为拒绝，回调写入结果，函数把 `c_admissions` 写回引擎的 `admissions`——这一轮的 16 个候选分散在 4 次 C 回调里问完，结果随每批四路即时写回，没有中间缓冲留存。轮结束时 `settle_predicate` 对 `cheap_predicate_t` 是空操作，因为没有攒着什么。

再看同一次查询只把 `cost` 改成 `expensive`：`predicate_of` 得到 `expensive_predicate_t`，被 `search_with_expensive_predicate` 转成 `expensive_predicates<walk_payload_t>`。引擎随后在构造后、第一次查询前调 `open`，为每个线程构建 `expensive_predicate`，再调 `reserve` 为三个缓冲预留本轮最宽可能，比如该连接度下单轮上限 16 个候选。进入 `predicate_fold::absorb` 后，`ask_quad` 落到聚合型重载：只调用 `expensive_predicate::push`，对每个候选追加一个 16 字节的 `usearch_key_t` 到 `keys`、对应的载荷到 `payloads`、一个 `usearch_reject_k` 到 `admissions`。这一轮所有过筛候选都写进这三个缓冲，回调一次都没有被调。等这一轮结束，`predicate_fold::settle` 调 `settle_predicate`，进而调用 `expensive_predicate::drain`：以缓冲当前的完整长度作为 `count`，一次调 `predicate.callback(keys.data(), admissions.data(), keys.size(), predicate.state)`；返回后逐个位置检查，`usearch_admit_k` 的载荷进 `on_admitted`，也就是 `predicate_fold` 的 `admitted.insert` 路径；最后三个缓冲被清空，供下一轮重新追加。结果集与 cheap 路径一致，差别只在于这 16 个候选是一次性判定还是分四次判定。

两种路径下调用方可见的 `matches` 应当相同；真正不同的是回调被调用的次数与单次携带的键数。以这一轮为例：cheap 在四次 `ask_quad` 中各排一次栈上数组并回调，expensive 在 `push` 阶段把键、载荷与初值标记逐条追加，只在 `drain` 的时刻进入一次 C 回调。若这一轮有候选未通过 `contends_` 而被预筛掉，则两条路径都少处理这几个候选；若整轮无候选通过预筛，`keys` 为空，`drain` 首行直接返回，一次回调也不发生。结束之后，expensive 的三个缓冲都已 `clear()`，长度归零、容量保留，下一轮从零开始再攒。

## 关键取舍

首先是“用包装类型而非运行时分支分派”。`cheap_predicate_t` 与 `expensive_predicate_t` 只有一字段之差，但分别满足 `an_immediate_predicate` 与 `an_aggregating_predicate`；编译期就决定了 `ask_quad` 走哪个重载、`settle_predicate` 是否做事。好处是两条路径各自生成最优代码，不会在一轮里反复测试“是不是 expensive”；代价是每增加一种形状都要新增变体分支与概念特化，变体层变得越来越像一个需要编译期穷举的枚举。

第二是“缓冲按线程分配、按轮复用”。三个 `growing_buffer` 来自线程 arena，一次预留后热路径上没有分配；但这也意味着成本被推到了 `reserve` 阶段：一轮宽度越大，峰值内存越高。对昂贵谓词通常键数很多（因为一轮攒起来），所以峰值内存并非可以忽略；但这笔开销与省下的调用次数相比通常值得。

第三是默认取便宜档，当调用方未显式声明 `cost` 时，回调会随每次四路评分立即调用。其稳健之处在于：未做批处理准备的谓词不会被塞进聚合路径而收到大批键；代价则是真正昂贵的回调如果漏填 `expensive`，会退化成每四路一次调用，性能变差却不报错——基准里应显式声明档位，并记录每次回调实际收到的 `count`。

## 边界与常见误解

- 枚举只有两个有效值，`cheap` 与 `expensive`，没有“中等”“按动态代价自适应”之类档位。任何不是 `usearch_predicate_cost_expensive_k` 的值都会被 `predicate_of` 归入 cheap。源码里“批量大小”不是可调参数，而是引擎在 cheap 下固定为至多四路、在 expensive 下等于一轮攒下的过筛候选数。
- 档位不是精度或语义参数：它绝不改变哪些节点被接受、结果的排序或返回条数，只改变回调被调用的时机与一次看到多少键。用同一份回调分别以 cheap 与 expensive 运行，得到的过滤后节点集合应当一致（在不依赖外部可变状态的纯谓词前提下）。
- 默认是 cheap。`usearch_predicate_t` 里有 `cost` 字段，但只有显式设成 `usearch_predicate_cost_expensive_k` 才会进批量路径；C++ 侧批量函数对象默认 expensive，单键函数对象写死 cheap，这一点要看清用的是哪个构造函数。
- `expensive_predicate` 的批量上限是动态的，不是固定 64 或固定某个常数；它取决于一轮里经过 `contends_` 筛选且落在该线程的候选数，并受图连接度、`expansion_factor`、扫描器行块大小的共同影响。某轮无过筛候选时 `drain` 早退，就不会回调。
- 昂贵的收益只在“固定调用成本远大于单键处理成本”时成立；如果回调本身只是几条指令，缓冲的三个 `growing_buffer` 追加、回读与 `bit_cast` 反而可能使总耗时高于 cheap。选择档位应当以单次调用成本与单键成本之比为依据，而不是“批量总是更快”.
- 多线程下，`expensive_predicates` 为每个执行线程准备独立实例与缓冲，它们绑定各自的线程 arena；调用方要确保 `push`/`drain` 发生在对应的线程上，回调本身也不可在其中等待本次搜索的完成。

## 源码落点

1. `src/lib.hpp`：`usearch_predicate_t` 相关的 `no_predicate_t`、`cheap_predicate_t`、`expensive_predicate_t`、`predicate_t`、`predicate_of`，以及 `expensive_predicate`（`reserve`、`push`、`drain`）与 `expensive_predicates`（`open`、`of_thread`、`thread_predicate_t`）；`accepts_traversal` 对回调的支持判断。
2. `c/usearch/types.h`：`usearch_predicate_callback_t`、`usearch_predicate_cost_t`、`usearch_predicate_t` 与 `usearch_admit_k`、`usearch_reject_k`；`src/types.cpp` 的 `usearch_predicate_cost_name` / `usearch_predicate_cost_from_name`。
3. `src/dense_index.cuh` 的 `usearch_dense_search` 经 `predicate_of` 直传 `predicate_t`；`src/dense_specializations.cuh` 的 `search` 与 `search_with_expensive_predicate` 做三路分派并按驻留构造每线程族。
4. `cpp/usearch/types.hpp` 的 `predicate_t` 包装层；`c/test.c` 的 `admits_even`（记录最宽批量）与 `expect_expensive_narrows`；`python/types.c` 的 `Batch` 包装与 `usearch_py_predicate_registered`。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`src/lib.hpp` 第 215–333 行的谓词包装与缓冲实现；`c/usearch/types.h` 的枚举注释；`src/dense_specializations.cuh` 的谓词分派。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md) 与 `cpp/README.md`：“One writing an admission per key of a batch is expensive by default, asked once per round, unless `us::predicate_t {handler, usearch_predicate_cost_cheap_k}` says otherwise.”
- [USearch Python 包](https://github.com/unum-cloud/usearch/tree/main/python)：`usearch.Batch(handler, cost=)` 的公开说明。

## 与主核 / AI 的关系

向量检索系统里，过滤条件经常要落到外部事实：权限表、时间窗口、黑名单。代价分级解决的是这类跨边界调用的“摊薄”问题。对这类系统的设计启示是：把单次调用的固定成本显式交给下层，由下层决定何时把调用攒批，比让上层手工按批构造查询灵活，也避免上层为了“高效”而重复实现检索的循环。代价涉及哪些环节要与实际负载对照：如果昂贵回调的延迟占主导，批量把次数从 10 次降到 1 次会非常明显；如果向量计算本身占大头，这类差别会被掩盖。做基准时应显式声明 `cost` 档位并记录每次调用的 `count`；把 `cheap` 与 `expensive` 作为切换对照，两者应得到相同的过滤节点集合，若不同则几乎总是回调本身带有可变状态或线程不安全。
