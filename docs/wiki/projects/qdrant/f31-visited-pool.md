---
project: qdrant
feature: visited-pool
title: VisitedPool 防重复扩展：访问标记池
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/visited_pool.rs
    symbols: [VisitedPool, VisitedListHandle, VisitedList, check, check_and_update_visited, unvisit, next_iteration, get, return_back]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [GraphLayersBase, search_on_level, search_on_level_acorn, get_visited_list_from_pool]
  - path: lib/segment/src/index/hnsw_index/search_context.rs
    symbols: [SearchContext, with_entries, lower_bound, process_candidate]
  - path: lib/segment/src/index/hnsw_index/graph_layers_healer.rs
    symbols: [GraphLayersHealer, search_shortcuts_on_level]
  - path: lib/common/common/src/defaults.rs
    symbols: [POOL_KEEP_LIMIT]
---

# VisitedPool 防重复扩展：访问标记池

## 先讲个场景

HNSW 图是一个有环图：A 连到 B、B 连到 C、C 又连回 A。一次零层搜索从入口出发宽束扩散，如果不记"这个点我已经看过"，同一个点会被它的多个前驱反复塞进候选集。第一轮 A 扩展到 B、C，第二轮 B 又把它俩列进邻居，第三轮 C 还是——图越密、环越多，重复入队的次数越接近指数增长。更糟的是，两个互为邻居的点会互相把对方当候选，形成打不破的循环，`while let Some(candidate) = candidates.pop()` 永远出不来。

qdrant 的解法很朴素：给每个点配一个"访问标记位"，扩展一个点之前先看它有没有被标记过，标记过就跳过，没标记才打分、才入队。**关键是标记要在扩展之前写下**，而不是打分之后——晚一步，并行或下一轮就可能在同一个点上重复打分。而每次查询开始时，所有标记位必须表现为"全空"：不能让上一次查询的访问记录污染这一次。如果每次都真的清空一张长度等于点数的表，高 QPS 下这笔 `memset` 本身就成瓶颈。`VisitedPool` 用一个小技巧绕开它：表里的每个槽不存布尔，而存一个"批次号" `current_iter`（u8），每次查询开始时把批次号加一——旧标记自然失效，一个字节都不用清。这一页讲清这张表怎么布局、批次号怎么滚动、以及它怎么被图搜索、ACORN 和建图修复共用。

## 一句话职责

`VisitedPool` 是访问标记表的对象池：借出一张 `VisitedListHandle`，其底层 `VisitedList` 用 `visit_counters: Vec<u8>` 按点号索引、用 `current_iter: u8` 作当批次标记；`get(num_points)` 弹出复用表并推进批次（`next_iteration`），`check` / `check_and_update_visited` 在点扩展前判重并落标，`Drop` 时把表归还池子；池容量受 `POOL_KEEP_LIMIT` 约束，批次号回绕到 0 时才真正把整表填零。

## 机制是什么

### 一张表服务多次查询，靠批次号而非清零

`VisitedList` 只有两个字段：`current_iter: u8` 初值 1，`visit_counters: Vec<u8>` 按点号存最后访问它的批次号。`check(point_id)` 判的是 `visit_counters[point_id] == current_iter`——相等说明"这个点在本批次已被标记"。每次借出表时 `next_iteration()` 把 `current_iter` 加一，于是上一批写下的所有旧号都不再等于新号，整张表**逻辑上**瞬间清空，实际一个字节都没动。只有加一后回绕到 0 时（`wrapping_add(1)`），才走 `if current_iter == 0 { current_iter = 1; visit_counters.fill(0); }` 真正清一次表——因为源码约定 0 永远是"未访问"，不能当合法批次号。u8 的可用批次号是 1..=255，一张表每被复用 255 次才付一次清零成本。

### 标记在扩展前写下，不是打分后

`check_and_update_visited(point_id)` 是核心：它先按需扩容 `visit_counters.resize(idx + 1, 0)`，再用 `std::mem::replace` 把该槽写成 `current_iter` 并返回旧值——返回 `旧值 == current_iter` 就是"之前访问过"。这个"替换并返回旧值"的一步到位写法保证判与写是原子的（在单线程借用语义下），不存在"先 check 再 update"之间被别人插进来的窗口。图搜索正是靠它：`for_each_link` 收集邻居时用 `check` 过滤已访问的，打分入候选后用 `check_and_update_visited` 落标——顺序是先判断、再打分、再标记，标记紧跟在候选被接纳之后、下一次扩展之前。

### 池化让并发查询各拿一张表

`VisitedPool` 是 `RwLock<Vec<VisitedList>>`：多个查询线程并发时，`get(num_points)` 从池尾 `pop()` 一张；池空就 `VisitedList::new(num_points)` 现造一张；借到的表先 `resize(num_points)` 再 `next_iteration()`，然后包成 `VisitedListHandle` 返回。`VisitedListHandle` 持有 `&VisitedPool` 与表的唯一所有权，实现 `Drop`：`drop` 时 `pool.return_back(take(&mut visited_list))`，把表放回池尾。`return_back` 只在 `pool.len() < POOL_KEEP_LIMIT` 时收，`POOL_KEEP_LIMIT` 是 `LazyLock<usize>`，值为 CPU 核数 clamp 到 16..128——并发请求超过这个上限时，多余的表用完即弃，防止内存随峰值请求无界增长。

### 图搜索里的两条 visited 用法

普通 `search_on_level` 借一张表：`SearchContext::with_entries(ef, level_entries, &mut visited_list)` 把入口点先标记并压进候选；每轮从 `candidates.pop()` 取候选，用 `for_each_link` 收集未访问邻居（`if !visited_list.check(link)`），打分入候选时对 `score_point.idx` 调 `check_and_update_visited`。ACORN 的 `search_on_level_acorn` 借两张：`hop1_visited_list` 标记已作为结果打分或已安排 2-hop 的点，`hop2_visited_list` 标记已走过的 2-hop 邻居——源码注释特别说明，在 hop2 表里的点**不妨碍**它之后作为 1-hop 被处理，两张表职责不同。建图修复 `GraphLayersHealer::search_shortcuts_on_level` 也借一张，用同一套 `check_and_update_visited` 在已删子图里防重复钻取。

### 它不解决什么

它不保证线程安全地把同一张表共享给多个查询——每张表在任一时刻只归一个 `VisitedListHandle` 所有，池本身用 `RwLock` 保护借用/归还；它不存"点是否删除"——那是位图与 `ScorerFilters` 的事；它不决定候选排序——那是 `SearchContext` 的 `nearest` 与 `candidates`；它不持久化——表只在进程内复用，重启后重新分配。

<figure class="wiki-viz" data-viz="qdrant-visited-pool-layout" data-kind="struct-layout" data-title="访问池按点行号定位标记位的布局与批次号"></figure>

### 上下游是谁

上游是三个借表者：`GraphLayersBase::get_visited_list_from_pool`（调 `visited_pool.get(links.num_points())`）、`StructPayloadIndex` 的过滤扫描（`visited_pool` 字段）、`GraphLayersHealer`。下游是 `SearchContext::with_entries`——它持 `&mut VisitedListHandle` 把入口标记进表；以及图游走里的 `check` / `check_and_update_visited` 判定。邻居是 `sparse::search_scratch`：它用 `POOL_KEEP_LIMIT` 做另一套稀疏搜索暂存区的池化，与 `VisitedPool` 共享同一个容量常量但结构独立。

## 数据结构长什么样

### VisitedList 的两字段布局

```rust
struct VisitedList {
    current_iter: u8,
    visit_counters: Vec<u8>,
}
```

`visit_counters` 的长度是"到目前为止见过的最大点号 + 1"，不必等于段内点数——`get(num_points)` 会 `resize(num_points, 0)` 保证至少覆盖当前点数，但 `check_and_update_visited` 遇到更大的点号还会就地扩容。槽位下标就是 `PointOffsetType`（u32 点号），槽值是与 `current_iter` 比较的批次戳。这张布局让判重变成一次数组索引加一次整数比较，是热路径上极便宜的操作。

### VisitedPool 的池

| 字段 | 类型 | 作用 |
|---|---|---|
| `pool` | `RwLock<Vec<VisitedList>>` | 空闲表的栈，借用从尾部 `pop`，归还从尾部 `push` |

容量上限来自 `POOL_KEEP_LIMIT`：`LazyLock::new(|| cpu::get_num_cpus().clamp(16, 128))`。clamp 的两端都有讲究——下限 16 保证高并发机器上有足够多的表可借，上限 128 防止核数极大的机器上缓存过多长表。构造时 `Vec::with_capacity(*POOL_KEEP_LIMIT)` 预分配槽位，让归还的表直接 push 而不触发扩容。

### VisitedListHandle 的借用契约

`VisitedListHandle<'a>` 字段是 `pool: &'a VisitedPool` 与 `visited_list: VisitedList`。生命周期 `'a` 把表绑在池上：表不可能活得比池久，池也不能在表借出期间被销毁。`Drop` 实现保证任何退出路径（正常结束、`?` 提前返回、panic 展开）都会归还表——不需要调用方记得 `release`。这是 RAII 在池化场景的典型用法。

### 五种操作一览

| 方法 | 归属 | 语义 | 何时用 |
|---|---|---|---|
| `check(point_id)` | `&self` | 该点本批次是否已标记 | 收集邻居时过滤已访问点 |
| `check_and_update_visited(point_id)` | `&mut self` | 标记并返回"之前是否标记过" | 候选被接纳后落标、入口初始化 |
| `unvisit(point_id)` | `&mut self` | 写回 0（0 永不代表已访问） | 需要临时放开某个点 |
| `next_iteration()` | `&mut self` | 批次号加一，回绕时清表 | 每次借出新表时 |
| `resize(num_points)` | `&mut self` | 扩表到至少 num_points | 借出后用当前段点数对齐 |

`check` 用 `get(point_id as usize).is_some_and(|x| *x == current_iter)`——点号越界返回 false（未访问），不 panic。`check_and_update_visited` 则会先扩容到 `idx + 1`，保证任意点号都能标记。`unvisit` 用 `get_mut` 写 0，越界时什么也不做——它依赖"current_iter 从不为 0"的不变式。这三个方法的组合让一张表既能回答"是否访问过"，又能在需要时撤回标记，而不用触碰批次号。

### 批次号的回绕测试

源码单测 `test_visited_list` 是一个很好的行为说明：借一张 10 点的表，循环两轮——每轮先断言点 0 未访问、`check_and_update_visited(0)` 返回 false、再断言已访问、第二次 `check_and_update_visited(0)` 返回 true；随后跑 `u8::MAX * 2 + 10` 次 `next_iteration()`，每次都断言点 0 又变回未访问。这段测试把"批次号回绕后必须真的清表"这个最容易出错的边界固定住了——如果忘了回绕清零，u8 溢出后旧标记会突然重新变成"已访问"，搜索会莫名其妙漏点。

<figure class="wiki-viz" data-viz="qdrant-visited-pool-mark-fork" data-kind="flow-chart" data-title="已访问点跳过与新点落标扩展的分叉判定"></figure>

## 怎么实现的

### 第一步：借表——池空则造，非空则滚动批次

`VisitedPool::get(num_points)` 先取 `self.pool.write().pop()`。若池空，`VisitedListHandle::new(self, VisitedList::new(num_points))` 造一张新表，其 `current_iter` 是 `Default` 给的 1、`visit_counters` 全是 0——第一批标记可直接使用。若借到旧表，则依次 `resize(num_points)`（保证长度覆盖当前段）与 `next_iteration()`（批次号加一，让上一批标记失效）。注意借出的是 `VisitedListHandle` 而不是裸 `VisitedList`，归还责任随之转移给 RAII。

### 第二步：入口点先标记

`SearchContext::with_entries(ef, entries, visited_list)` 遍历入口点：对每个 `entry`，只有 `!visited_list.check_and_update_visited(entry.idx)` 为真（此前未标记）才 `process_candidate(entry)`。这保证多个人口指向同一点时只入队一次；也保证入口点之后作为邻居被收集时，会被 `check(link)` 挡住——不会自己扩展自己。

### 第三步：收集邻居时只取未访问的

`search_on_level` 每轮 `points_ids.clear()` 后 `for_each_link(candidate.idx, level, |link| { if !visited_list.check(link) { points_ids.push(link); } })`。这里的 `check` 只读不写：它把明显重复的邻居挡在打分之前，省掉无效距离计算。注意此时还没有落标——同一个点可能同时是多个候选的邻居，会被多轮收集进 `points_ids`；落标发生在下一步。

### 第四步：打分接纳后才落标

`points_scorer.score_points(&mut points_ids, limit)` 返回一批 `ScoredPointOffset`，对每个 `score_point` 做两件事：`search_context.process_candidate(score_point)` 更新 `nearest` 与 `candidates`，`visited_list.check_and_update_visited(score_point.idx)` 落标。落标在接纳之后但绝不晚于下一次扩展：这个点下次作为某个候选的邻居出现时，`check` 就会返回 true 而不再打分。即使 `score_points` 因过滤把某些点丢掉，它们不会被落标——下次仍可能被收集，这是正确的（被过滤掉不等于"访问过合格点"）。

### 第五步：批次滚动与回绕清零

`next_iteration()` 把 `current_iter` 做 `wrapping_add(1)`。uint8 从 255 再加一回到 0，代码立刻把它重置成 1 并 `visit_counters.fill(0)`。这段逻辑是"逻辑清零"正确性的基石：只要批次号没回绕，旧戳与新戳必然不等；一旦回绕，物理清零接手。源码注释明确 `current_iter` 从不为 0，所以 `unvisit` 写 0 永远表示"未访问"，不会与任何合法批次号冲突。

### 第六步：归还与容量闸门

`VisitedListHandle` 被 drop 时，`Drop::drop` 把表 `take` 出来交给 `pool.return_back`。后者取写锁，仅在 `pool.len() < POOL_KEEP_LIMIT` 时 push。这意味着并发峰值时借出的表多于上限，超出的表在查询结束后被直接丢弃——用一点分配换内存上界。池本身用 `RwLock` 而非 `Mutex`：借用/归还都是短临界区（一次 pop/push），不会成为查询热路径的锁竞争点。

### 第七步：ACORN 的两张表怎么分工

`search_on_level_acorn` 借两张表后，`SearchContext::with_entries` 只把它们中的 `hop1_visited_list` 传给候选维护。`hop2_visited_list` 专门记录 2-hop 走过的不匹配邻居：收集时若 `hop2_visited_list.check_and_update_visited(hop2)` 为真就跳过，避免同一条桥被反复穿越；但源码注释说在 hop2 表里的点不妨碍它之后作为 1-hop 被处理——即两张表互不遮挡。这让 ACORN 的 2-hop 补偿既能防重复，又不会误伤正常的匹配邻居收集。

### 第八步：过滤扫描的借用

`StructPayloadIndexReadView` 持有 `visited_pool: &'a VisitedPool`，`StructPayloadIndex` 与只读视图都有这个字段。过滤扫描（如按 payload 条件物化点集）从同一个池借表，用相同的 `check_and_update_visited` 防重复。这说明池是段级共享资源：图搜索与过滤扫描不会同时持有同一张表（每次 `get` 弹出不同表），但共享同一个容量上限与同一套批次号语义。

## 一次操作里数据怎么变

跟踪一次图搜索：段内 1000 点，借到一张复用过的表（上批次 `current_iter = 7`，若干槽是 7），本批次开始。

| 步 | 动作 | `current_iter` | 槽 3 / 槽 5 / 槽 9 | 候选集 |
|---|---|---|---|---|
| 0 | 从池 `pop` 出旧表 | 7 | 7 / 7 / 0 | — |
| 1 | `resize(1000)` + `next_iteration()` | **8** | 7 / 7 / 0 | — |
| 2 | 入口点 3：`check_and_update_visited(3)` | 8 | **8** / 7 / 0 | 入队 3 |
| 3 | 弹 3，收集邻居 [5, 9]：`check` 均 false | 8 | 8 / 7 / 0 | 打分 5、9 |
| 4 | 接纳 5、9 并落标 | 8 | 8 / **8** / **8** | 5、9 入队 |
| 5 | 弹 5，邻居又含 9：`check(9)` true → 跳过 | 8 | 8 / 8 / 8 | 9 不再重复打分 |
| 6 | 查询结束，`Drop` 归还池 | 8 | 8 / 8 / 8 | — |
| 7 | 下次借出：`next_iteration()` | **9** | 8 / 8 / 8（旧戳失效） | — |

三个细节。第一，第 1 步的批次号从 7 滚到 8 是"逻辑清零"：槽里的 7 不需要被抹掉，因为它们再也不等于 8。第二，第 3 步用 `check` 只读，第 4 步用 `check_and_update_visited` 才落标——同一个点 9 在第 3 步被两个候选各收集一次，第 4 步第一次落标后，第二次落标的返回值会是 true，但接纳判定已经在 `process_candidate` 里按点号去重了，不会造成重复结果。第三，第 7 步新查询借到同一张表时，旧戳 8 立即失效——这正是"池在每次查询开始时重置"的真相：不是清表，是换批次号。第四，整段过程里 `visit_counters` 一个字节都没被清零，直到批次号回绕——节省的正是这笔 O(n) 的内存写。

### 没有 visited 会怎样

把第 4 步的落标去掉：弹 9 时它的邻居含 5，5 的邻居又含 9，两个点在候选堆里来回入队，`candidates.pop()` 永不为空，`lower_bound` 提前终止也救不了——因为 `nearest` 一直被"新"的（其实是重复的）候选刷新。这就是环图上的死循环。即使图是无环的， diamond 结构（A→B、A→C、B→D、C→D）也会让 D 被打分两次——它先从 B 到达、又从 C 到达，两次都进 `points_ids`、两次都算距离。标记池省下的不只是算力，更是终止性：它把"每个点至多被扩展一次"变成一条由槽位与批次戳保证的不变式，而不是靠遍历顺序的巧合。

### 批次号回绕的那一次

如果一张表被连续借出 255 次，`current_iter` 会从 1 涨到 255，下一次 `next_iteration` 得到 0，代码把它重置成 1 并 `visit_counters.fill(0)`。这一瞬间 1000 个槽被真清一次——与"每次查询全清"相比，成本被摊薄了 255 倍。单测里特意跑 `u8::MAX * 2 + 10` 次滚动来验证这个边界。

<figure class="wiki-viz" data-viz="qdrant-visited-pool-growth-curve" data-kind="curve-plot" data-title="有访问标记与无访问标记时扩展次数随图规模增长对比"></figure>

## 关键取舍

### 取舍一：批次戳代替物理清零

每次查询清一张 1000 万点的表要写 10 MB；改用批次号后，每次查询只做一次 u8 自增。代价是引入"批次号会回绕"的边界，必须靠 `if current_iter == 0` 的清零分支兜底——一次写错的回绕判断会让整张表在溢出后突然全部显示为"已访问"。用一段极小的边界代码换掉热路径上的大块内存写，这笔交易在高 QPS 下非常划算。

### 取舍二：u8 而非更大的整数

批次号只有 8 位，255 次复用就回绕一次。用 u32 能把回绕推到 40 亿次，但槽位也要从 1 字节变成 4 字节，表体积翻四倍——在千万点段上这是几十 MB 的差距。qdrant 选择小槽位、高频但廉价的清零：一次 10 MB 的 `fill(0)` 分摊到 255 次查询，比长期多占四倍内存更划算。

### 取舍三：对象池 + 容量上限，而不是每次新建

每次查询新建一张 1000 点的表要分配并零初始化 1 KB；池化让同一张表被反复借用，只付一次分配。`RwLock` 的 pop/push 是短临界区，锁竞争可忽略。代价是峰值并发超过 `POOL_KEEP_LIMIT`（16..128）时多造的表用完即弃，偶尔付分配成本——用这一点点浪费换内存上界，避免突发流量把内存吃满。

### 取舍四：check 与 check_and_update_visited 分离

收集邻居时用只读的 `check` 过滤，接纳候选后才用 `check_and_update_visited` 落标。分离带来一个微妙但重要的语义：被过滤掉或不进候选的点不会被标记，下次仍有机会被重新考虑。若合并成一步（收集即落标），被裁剪掉的邻居就永远失去机会——在 `limit` 截断场景下这会损伤召回。

## 边界与常见误解

- **以为每次查询都会清空整张访问表。** 不会。借出时只把 `current_iter` 加一，旧戳自然不等于新批次号，表在逻辑上"清空"；只有批次号从 255 回绕到 0 时才真的 `fill(0)`。单测 `test_visited_list` 用 `u8::MAX * 2 + 10` 次滚动专门验了这个边界。
- **以为标记是在打分之前写下的。** 收集邻居时用只读 `check` 判断，打分接纳后才用 `check_and_update_visited` 落标。分离的好处是被过滤/被 `limit` 截断掉的点不会被误标为"已访问"，下次仍可重新考虑。
- **以为 `check` 在点号越界时会 panic。** 不会。它用 `get(point_id).is_some_and(...)`，越界返回 `false`（未访问）；而 `check_and_update_visited` 会先 `resize(idx + 1, 0)` 扩容，任意点号都能标记。
- **以为池里的表是共享给并发查询的。** 不是。`VisitedPool::get` 用 `pop` 把表从池里取出，包成独占的 `VisitedListHandle`；同一张表同一时刻只归一个查询所有，`Drop` 时才归还。共享的只是池本身（用 `RwLock` 保护借用/归还）。
- **以为 `unvisit` 把槽写成 `current_iter - 1`。** 它写的是 0。源码约定 `current_iter` 从不为 0，所以 0 永远是"未访问"的安全值；批次号回绕时也借这个约定做清零。
- **以为 ACORN 只用一张访问表。** 它借两张：`hop1_visited_list` 管结果与 1-hop 探索，`hop2_visited_list` 管 2-hop 桥。在 hop2 表里的点不妨碍它之后作为 1-hop 被处理——两张表职责不同、互不遮挡。
- **以为访问标记管删除与过滤。** 不管。删除由位图与 id_tracker 负责、payload 条件由 `ScorerFilters` 负责；`VisitedList` 只回答"这个点在本批次是否已被扩展过"。
- **以为 `POOL_KEEP_LIMIT` 是常数 128。** 它是 `LazyLock`，值为 `cpu::get_num_cpus().clamp(16, 128)`——核数少于 16 时取 16，多于 128 时封顶 128，按机器规模自适应。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/visited_pool.rs` | `VisitedPool` | 表的对象池，`get` 借出、`return_back` 归还、容量受 `POOL_KEEP_LIMIT` 限制 |
| `lib/segment/src/index/visited_pool.rs` | `VisitedList` | `current_iter` 批次戳与 `visit_counters` 槽位布局 |
| `lib/segment/src/index/visited_pool.rs` | `VisitedListHandle` | RAII 借用句柄，`Drop` 自动归还表 |
| `lib/segment/src/index/visited_pool.rs` | `check_and_update_visited` | 判重并落标的核心操作 |
| `lib/segment/src/index/visited_pool.rs` | `next_iteration` | 滚动批次号，回绕时物理清零 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level` | 普通图搜索借一张表、收集时 `check`、接纳时落标 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `search_on_level_acorn` | ACORN 借两张表分别管 1-hop 与 2-hop |
| `lib/segment/src/index/hnsw_index/search_context.rs` | `with_entries` | 入口点初始化时先标记去重 |
| `lib/common/common/src/defaults.rs` | `POOL_KEEP_LIMIT` | 池容量上限的机器自适应常量 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`visited_pool.rs`、`graph_layers.rs`、`search_context.rs` 的直接出处。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图搜索的候选维护与 visited 集合在分层导航中的作用。
- [Rust `Drop` trait 文档](https://doc.rust-lang.org/std/ops/trait.Drop.html)：`VisitedListHandle` 用 RAII 保证访问表归还的语言机制。

## 与主核 / AI 的关系

主核（`engine/db/`）若要在图上做遍历，这一页提供四条可迁移的经验。

1. **环图上的 visited 是终止性条件，不只是优化。** 没有标记，互为邻居的点会让候选队列永不为空；`lower_bound` 提前终止也救不了。给 agent 写图遍历时，visited 要与循环 termination 一起设计，而不是事后补的性能优化。
2. **用批次戳代替全表清零。** 一次 u8 自增换掉 O(n) 的 `memset`，把成本从"每次查询"摊到"每 255 次查询"。给 agent 设计"每次都要重置"的大表时，先问能否用版本号把物理清零变成逻辑失效。
3. **判与写要合成一步。** `check_and_update_visited` 用 `mem::replace` 一次完成"返回旧值 + 写新值"，没有 check 与 update 之间的窗口。给 agent 写并发/热路径代码时，把这类复合操作收进一个方法，别让调用方自己拼两步。
4. **池的容量要按机器规模自适应并设上限。** `POOL_KEEP_LIMIT = cpus.clamp(16, 128)` 兼顾并发借表与内存上界。给 agent 写对象池时，容量不要写死成常数，也不要无界增长——用 clamp 把两端都钉住。
