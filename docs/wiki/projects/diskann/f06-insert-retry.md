---
project: diskann
feature: insert-retry
title: 插入重试与搜索窗口放大：候选不够时 l_build 翻倍再试的退路
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/config/experimental.rs
    symbols: [InsertRetry, max_retries, retry_if_candidates_shorter_than, saturate_on_last_attempt, should_retry, should_saturate]
  - path: diskann/src/graph/index.rs
    symbols: [insert, search_and_prune, num_insert_attempts, search_l, search_internal, robust_prune, resize]
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, Builder, experimental_insert_retry, insert_retry, l_build]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, resize]
  - path: diskann-benchmark/src/inputs/graph_index.rs
    symbols: [InsertRetry, retry_threshold, num_insert_attempts, saturate_inserts, try_as_config]
---

# 插入重试与搜索窗口放大：候选不够时 l_build 翻倍再试的退路

## 先讲个场景

往 Vamana 图里插一个新点，正常路径是"沿图搜一圈拿到候选 → 用遮挡规则剪枝 → 写下出边"（见 f01）。绝大多数插入一次就够。但有一种情况很烦人：图还很空、新点落在稀疏角落、或者邻居彼此遮挡得太厉害，剪完枝一看邻接表只有两三条边——远达不到目标度数。这时候如果照常写下去，这个点就成了图上的"半孤岛"：出度极低，从别处很难走到它，召回被这类点一点点拖低。

朴素的办法是把建图搜索窗口 `l_build` 一开始就调得很大，让每次插入都看得足够远。可这是全局代价：`l_build` 翻倍，所有点的搜索成本、候选池大小、剪枝的平方级比对量一起涨。为了少数难插的点把整批插入拖慢，不划算。DiskANN3 选了另一条路——**只在需要时重试**：先按正常 `l_build` 搜一次剪一次，数一下候选数；不够就把搜索窗口翻倍再搜再剪，最多试 `max_retries` 次。这个逻辑是实验性配置 `InsertRetry`，默认不开启（没配就是 1 次尝试，等同老行为）。

这一页要讲清楚三件事：重试的判定到底比的是什么（候选数与阈值、次数上限两条条件），窗口怎么放大（`search_l *= 2` 之后 scratch 要 resize 并清空），以及最后那次尝试的"饱和"兜底（`saturate_on_last_attempt`）。这三件事合起来，才构成"候选不够时自动放大再试"的完整退路——它不是盲目重跑，而是一条有预算、有终止条件、有终局兜底的受控升级路径。

## 一句话职责

`InsertRetry` 在每次插入的搜索—剪枝之后检查候选数：低于 `retry_if_candidates_shorter_than` 且未用完 `max_retries` 就把 `search_l` 翻倍重来，最后一次可按 `saturate_on_last_attempt` 强制饱和补边，从而用局部代价救回稀疏邻域而不抬高全局 `l_build`。

## 机制是什么

### 它解决什么

**第一，救稀疏邻域，而不是提高全局搜索广度。** 一次插入剪完枝发现候选不足，说明这次搜索"没看够"。与其把 `l_build` 全局调大，不如只对这个点把窗口翻倍再看一次。这是把成本从"所有点 × 固定大窗口"改成"少数难点 × 递增窗口"，总开销更贴合实际分布。

**第二，给重试上两道闸。** 不是候选少就无限重试。`should_retry` 同时要求"还不是最后一次尝试"且"候选数低于阈值"，两个条件缺一不可。次数上限保证最坏情况下一次插入最多做 `max_retries` 轮搜索—剪枝，阈值保证邻域已经够密时不做无谓重试。两道闸一起，把重试的最坏成本钉死在可预测的范围内。

**第三，给终局一次补边机会。** 即使翻了 `max_retries - 1` 次窗口，候选仍可能不足——这时已没有下一次可试。`saturate_on_last_attempt` 允许在最后一次剪枝时打开 `force_saturate`，让 `robust_prune` 从候选里贪心补齐到目标度（饱和逻辑见 f02）。这是"实在搜不够，就从已有的候选里尽量凑满"的兜底，和"再搜一次"是两种不同的补救：前者加信息，后者榨干现有信息。

### 两个阈值不是同一个量

这里有个容易混的点：`retry_if_candidates_shorter_than` 与建图的 `l_build`、`max_degree` 都在说"数"，但含义不同。

- `max_retries` 是尝试轮数的上限，`NonZeroU32`，至少为 1。
- `retry_if_candidates_shorter_than` 是**剪枝后候选数的阈值**，也是 `NonZeroU32`。源码注释说它"相对于父配置的 `max_degree`"，但在 core 里它就是个绝对数：`should_retry` 直接拿 `num_candidates` 与它比大小，不做任何换算。
- 换算发生在配置边界。基准工具的 `insert_retry.retry_threshold` 是一个 `f32` 比例，`try_as_config` 把它乘上 `exact_max_degree`（即 `max_degree × 1.3`）再转成 `NonZeroU32` 传给 core。所以用户填的是"目标度数的几分之几"，core 收到的是"绝对条数"。

这个分层很重要：core 只认绝对条数，比例语义由上游的基准配置层负责翻译。写页时不能把 `retry_if_candidates_shorter_than` 说成比例——它在 `experimental.rs` 里是 `NonZeroU32`，`should_retry` 里就是一次普通的小于比较。

### 默认不开启

`Config` 里 `experimental_insert_retry: Option<InsertRetry>`，构建器默认 `None`（`Builder::new` 里 `insert_retry: None`）。`insert` 里 `insert_retry.map_or(1, |v| v.max_retries().get())` 把"没配"翻译成 1 次尝试——循环只跑一轮，`should_saturate` / `should_retry` 全因为是 `None` 而返回 `false`，窗口永不放大。也就是说，这个机制是** opt-in 的实验特性**，关闭时行为与更早的版本完全一致，没有任何性能回退。

### 上下游是谁

- **上游**：基准配置的 `InsertRetry`（`retry_threshold` 比例、`num_insert_attempts`、`saturate_inserts`）经 `try_as_config` 翻译成 core 的 `experimental::InsertRetry`；`Builder` 的 `insert_retry` 方法把它塞进 `Config`。
- **本层**：`Config::experimental_insert_retry()` 返回引用；`insert` 与 `search_and_prune` 两条插入路径各自取出重试配置。
- **下游**：`search_internal` 用当前 `search_l` 做图搜索，`robust_prune` / `robust_prune_with` 用 `Options.force_saturate` 决定是否饱和；窗口放大时 `scratch.resize(search_l)` 与 `scratch.clear()` 重置暂存区。
- **终局**：写出边、回填反向边（f05）之后 `guard.complete()` 收口，重试不影响这部分后续流程。

<figure class="wiki-viz" data-viz="diskann-retry-decision-flow" data-kind="flow-chart" data-title="候选数不足时决定重试、接受或饱和兜底的分叉"></figure>

## 数据结构长什么样

### InsertRetry 的三个字段

`InsertRetry` 定义在 `diskann/src/graph/config/experimental.rs`，是个只含三个字段的小结构：`max_retries: NonZeroU32`（最多尝试几轮）、`retry_if_candidates_shorter_than: NonZeroU32`（剪枝后候选数低于多少就重试）、`saturate_on_last_attempt: bool`（最后一轮是否强制饱和）。它派生 `Debug, Clone, PartialEq`，没有别的运行期状态。用 `NonZeroU32` 而不是 `u32` 是为了把"0 次重试""0 条阈值"这类无意义配置在类型层挡掉——构造函数 `new` 直接收 `NonZeroU32`，调用方想传 0 得先过 `NonZeroU32::new` 这一关。

### 四个访问器与两个判定

结构只暴露getter：`max_retries()` 与 `retry_if_candidates_shorter_than()` 通过 `ToNonZeroUsize` 转成 `NonZeroUsize`（在 64 位上这次转换被 LLVM 优化掉），`saturate_on_last_attempt()` 直接返回布尔。真正决定行为的是两个判定方法：

- `should_saturate(attempt)`：`saturate_on_last_attempt() && (attempt == max_retries().get() - 1)`。即只有最后一轮（下标从 0 数到 `max_retries-1`）才饱和。因为 `max_retries` 非零，减一不会下溢。
- `should_retry(attempt, num_candidates)`：`attempt != max_retries.get()-1 && num_candidates < retry_if_candidates_shorter_than().get()`。**先判是不是最后一轮，再比候选数**——顺序上最后一轮优先，哪怕候选数极低也不再重试（因为没有下一轮了），只能走饱和兜底或接受。

这两个判定是纯函数：给定 attempt 与候选数，结果确定，不改任何状态。它们把"何时升级"的策略集中在一处，插入循环只负责执行。

### 配置边界上的比例翻译

`diskann-benchmark/src/inputs/graph_index.rs` 里另有一个同名但不同形的 `InsertRetry`（`num_insert_attempts: NonZeroU32`、`retry_threshold: f32`、`saturate_inserts: bool`）。它是可序列化的输入配置，字段语义面向用户：`retry_threshold` 是比例（例如 0.5 表示"候选不到目标度数一半就重试"）。`try_as_config` 做翻译：

```
exact_max_degree = max_degree × 1.3
threshold = (retry_threshold × exact_max_degree) as NonZeroU32
core_retry = experimental::InsertRetry::new(num_insert_attempts, threshold, saturate_inserts)
```

注意这里 `1.3` 与建图 slack 因子同源（`exact_max_degree()` 写死 `max_degree as f32 * 1.3`），所以阈值是相对"含松弛的度数上限"而非 `pruned_degree`。如果比例太小，`as u32` 截断成 0，`NonZeroU32::new` 会失败并返回错误——这是配置层的一道隐式校验。core 层看不到这层翻译，它只收到一个绝对条数。

### 搜索暂存区随窗口放大

重试放大的是 `search_l`，而 `search_l` 初值来自 `scratch.best.search_l()`——`search_scratch(self.l_build(), num_start_ids)` 用 `l_build` 构造的 `SearchScratch`。窗口翻倍后必须调 `scratch.resize(search_l)`（即 `SearchScratch` 的 `resize`，把 best 队列改成新的 nbest），再 `scratch.clear()` 清掉上一轮的访问状态。少了 resize，队列仍只装旧 L 个候选，翻倍就白翻；少了 clear，上一轮的访问标记会让新一轮搜索跳过本该访问的点。这两个调用是窗口放大真正生效的前提。

### 判定为何要拆成两个方法

把"是否饱和"与"是否重试"拆成 `should_saturate` / `should_retry` 两个独立方法，而不是合成一个枚举返回值，是因为两者可以在末轮同时为真或互斥：末轮 `should_retry` 必为假，而 `should_saturate` 由另一个布尔开关独立控制。`insert` 里两处分别调用 `insert_retry.is_some_and(|v| v.should_saturate(attempt))` 与 `insert_retry.is_some_and(|v| v.should_retry(attempt, new_neighbors.len()))`，各取所需。若合并成一个方法，调用方就得再拆包，反而不如现在清楚。两个方法都是纯函数，给定 attempt 与候选数就能独立测试——源码测试里正是分别验证它们的边界行为（末轮、候选数刚好等于阈值、开关关闭等）。

### 与 Config 其他字段的关系

`InsertRetry` 挂在 `Config` 上，但不改 `Config` 的既有校验：`max_backedges <= pruned_degree`、`max_degree >= pruned_degree` 等约束照旧。它关联的字段是 `l_build`（提供 `search_l` 初值）与 `max_degree`：前者定起点窗口，后者参与阈值换算，`InsertRetry` 决定起点之上如何逐级放大。注意放大的是运行期的 `search_l` 局部变量，不是 `Config.l_build()` 本身——配置始终没变，只是这一轮搜索用了更大的临时窗口。`Builder` 的 `insert_retry` 方法只是把 Option 塞进 Config，本身不参与运行期判定。

<figure class="wiki-viz" data-viz="diskann-retry-window-step" data-kind="step-machine" data-title="每轮重试把 search_l 翻倍并推进 scratch 的五步"></figure>

## 怎么实现的

### 单插入循环：从 l_build 到翻倍

`insert` 在 `set_element` 拿到 internal id、构造好搜索与剪枝 accessor 之后，建 `scratch = self.search_scratch(self.l_build(), num_start_ids)`，`search_l = scratch.best.search_l()`。随后 `num_insert_attempts = insert_retry.map_or(1, |v| v.max_retries().get())`，进入 `for attempt in 0..num_insert_attempts`。每一轮做四件事：按当前 `search_l` 估访问集合容量并建 `VisitedSearchRecord`；调 `search_internal` 做图搜索；把访问点交给 `SortedNeighbors` 组成候选池，按 `Options { force_saturate: should_saturate(attempt) }` 跑 `robust_prune`；最后用 `should_retry(attempt, new_neighbors.len())` 判定是否继续。

### 判定与放大

`should_retry` 为假就 `break`，用当前 `new_neighbors` 写扇出。为真则 `search_l *= 2`，`scratch.resize(search_l)`，`scratch.clear()`，进入下一轮。注意 `new_neighbors` 没有在轮间清空——`robust_prune` 每轮会重写它，所以循环里复用同一个 `AdjacencyList`（构造期按 `max_degree_with_slack()` 预分配）；判定用的是**这一轮剪完后的长度**。窗口翻倍带来更大的访问集合，`estimate_visited_set_capacity(Some(search_l))` 也随之给出更大的预分配容量，避免放大后访问集合反复扩容。

### 饱和只在最后一轮

`force_saturate` 由 `should_saturate(attempt)` 决定，它不依赖候选数——即便候选很多，只要开了 `saturate_on_last_attempt` 且这是最后一轮，就会饱和补边。这与 `should_retry` 形成互补：前者管"再搜一次"，后者管"最后一次榨干候选"。饱和的具体规则在 f02 讲过：`robust_prune` 在普通候选处理完后，若仍有度数余量，会从剩余候选里继续贪心挑边直到接近满度。

### 批量路径的同构逻辑

`search_and_prune`（批量候选生成的最小任务）几乎照搬这套循环，只有两处不同：一是剪枝走 `robust_prune_with`，额外把同批邻近项的 id（`async_tools::around(ids, position, candidates)`）注入候选池（见 f07）；二是判定用 `prune_scratch.neighbors.len()` 而非 `new_neighbors.len()`。窗口放大、饱和判定、break 时机与单插入完全一致——重试被设计成插入策略的横切关注点，单条与批量两条路径遵守同一套规则。

### 配置关闭时零成本

未配置时 `num_insert_attempts = 1`，循环只跑一次；`should_saturate` / `should_retry` 因 `insert_retry.is_some_and(...)` 短路为 `false`，不产生任何额外搜索、resize 或 clear。这是"实验特性默认关"的关键：关闭路径与没有这段代码的旧实现等价，只是多了一次 `Option` 判空。

### 重试与后续写入解耦

重试只影响"出边候选怎么选"。一旦循环 break，`set_neighbors`、`max_backedges` 截断、`add_edge_and_prune` 回填反向边这一整套后续流程照常执行（f05）。换句话说，重试不会重复写图——它只在**写图之前**多搜几轮，把最终那一份 `new_neighbors` 选好。写入次数仍然是每点一次，代价只加在搜索和剪枝阶段。

## 一次操作里数据怎么变

设配置 `max_retries=3`、`retry_if_candidates_shorter_than=32`、`saturate_on_last_attempt=true`、`l_build=16`，看一个难插点的三轮轨迹。

| 轮次 attempt | search_l | 剪后候选数 | should_retry | force_saturate | 动作 |
|---|---|---|---|---|---|
| 0 | 16 | 9 | true（非末轮且 9<32） | false | 接受 9 条？否，翻倍到 32 |
| 1 | 32 | 21 | true（21<32） | false | 翻倍到 64 |
| 2 | 64 | 30 | false（末轮） | true | 饱和补边后写出 |

第 0 轮按 `l_build=16` 搜，只拿到 9 条候选。因为 9 < 32 且不是末轮，判定重试：`search_l` 从 16 变 32，`scratch.resize(32)` 让 best 队列能装下 32 个候选，`scratch.clear()` 抹掉上一轮的访问标记。第 1 轮搜到 21 条，仍不足 32，再翻倍到 64。第 2 轮是末轮（`attempt == 3-1`），此时 `should_retry` 因"是末轮"直接为假——即便 30 < 32 也不再翻窗；但 `should_saturate` 为真，剪枝会打开饱和，从剩余候选里尽量补齐到接近目标度。最终写出的边集来自第 2 轮，代价是三轮搜索 + 两次 resize，而不是把全局 `l_build` 提到 64。

如果第 0 轮就拿到 40 条（≥32），`should_retry` 为假，循环立即 break，只做一轮——这就是阈值的省成本作用：邻域够密时不升级。如果配置里 `saturate_on_last_attempt=false`，末轮 30 条就按 30 条写出，不再补边。

### 失败点的另一种轨迹

再换一个更极端的点：三轮之后候选仍只有 5 条，且 `saturate_on_last_attempt=false`。第 0 轮 16 搜到 2 条，翻倍到 32；第 1 轮搜到 4 条，翻倍到 64；第 2 轮是末轮，`should_retry` 因"是末轮"为假，饱和开关也关着，于是 5 条就写出。这说明重试不是质量 guarantees——它只是在预算内尽量补救，最坏情况仍可能留下稀疏点。选择 `max_retries=3` 还是更大，就是在"最坏情况下允许多少额外搜索"与"能救回多少难点"之间做经验权衡。

### 两条插入路径的判定对齐

单插入用 `new_neighbors.len()`、批量 `search_and_prune` 用 `prune_scratch.neighbors.len()` 作为 `should_retry` 的候选数输入，但两者拿到的都是"本轮剪枝后的邻接表长度"，语义完全一致。这意味着同一份 `InsertRetry` 配置在两条路径上的行为可预测：阈值 32 时，无论单条还是批量，候选低于 32 就升级、达到或超过就接受。唯一的差别来自批量的额外候选注入（`around` 取同批邻近项），那会让批量路径更容易一次达标、少走重试——但那是候选来源的差异，不是重试策略的差异。

### 与反向边回填的边界

重试循环 break 之后才进入写出阶段。写出边时 `take(max_backedges)` 会按预算截断反向边（f05），这个截断与重试轮数无关：即使某点重试了三轮才选出 64 条出边，反向边仍只回填前 `max_backedges` 个邻居。两条机制各管一段——重试管"出边候选选得够不够"，`max_backedges` 管"这些出边里有多少要补反向边"。把它们分开，才能独立调"图质量"与"写入成本"两个旋钮。

## 关键取舍

### 局部重试 vs 全局大窗口

把 `l_build` 全局调大，所有插入都付高搜索成本；按需重试只让难插点付递增成本。代价是重试逻辑引入分支、resize 与 clear，且最坏情况下单点要做 `max_retries` 轮搜索。这个取舍在点分布均匀时基本无收益（一轮就够），在分布倾斜、有稀疏角落时才显现价值——所以它做成 opt-in 实验特性，让使用者按数据分布决定开不开。

### 两道闸 vs 召回上限

`should_retry` 用"次数 + 阈值"双条件卡住升级，把最坏成本钉死。但这也意味着：若 `max_retries` 设得太小或阈值设得太高，真正难插的点仍可能以稀疏邻域收场——重试不是万能的，它只是在给定预算内尽量补救。饱和兜底能缓解（末轮从已有候选补边），但补不出搜索根本没触及的邻居。

### 比例语义放在配置层 vs 放在 core

core 的 `retry_if_candidates_shorter_than` 是绝对条数，`experimental.rs` 里没有任何比例换算；比例翻译交给基准工具的 `try_as_config`。这让 core 保持纯粹（只做整数比较），代价是同一个概念有两套结构、两个名字（`retry_threshold` vs `retry_if_candidates_shorter_than`），跨层阅读时容易误认。写页时特意点明这层翻译，就是为了避免把 core 字段误说成比例。

### 默认关闭 vs 行为稳定性

做成 `Option` 且默认 `None`，保证老配置行为不变。这是实验特性的标准做法：新机制先在 opt-in 通道里积累证据，再决定是否扶正。代价是默认路径拿不到这个优化，需要用户主动配置——对不知情的调用方，稀疏邻域问题依然存在。

<figure class="wiki-viz" data-viz="diskann-retry-tradeoff-curves" data-kind="curve-plot" data-title="重试阈值放宽时建图时间与平均度数的定性曲线"></figure>

## 边界与常见误解

- 以为候选少就会无限重试，其实 `should_retry` 只在 `attempt != max_retries-1` 时为真，末轮绝不重试。
- 以为阈值是比例，其实 core 的 `retry_if_candidates_shorter_than` 是 `NonZeroU32` 绝对条数；比例 `retry_threshold` 只在基准配置层经 `try_as_config` 换算后才变成它。
- 以为饱和判定也看候选数，其实 `should_saturate` 只看 `saturate_on_last_attempt` 和是否末轮，与候选数无关。
- 以为窗口翻倍只要改数字，其实必须 `scratch.resize(search_l)` 扩队列、`scratch.clear()` 清访问标记，否则翻倍不生效。
- 以为重试会重写多次图，其实重试只发生在写图之前，最终只写一次 `set_neighbors`。
- 以为默认就开启重试，其实 `Builder::new` 里 `insert_retry: None`，`map_or(1, ...)` 让默认只有一次尝试。
- 以为批量路径与单插入判定不同，其实两者都用 `should_retry`，只是取的候选长度来源一个是 `new_neighbors`、一个是 `prune_scratch.neighbors`。
- 以为最后候选还不够会报错，其实末轮直接接受当前候选（或按配置饱和补边）并正常写出，不抛错。
- 以为 `max_retries` 是"额外重试次数"，其实它是"总尝试轮数"：配 3 表示最多三轮搜索—剪枝，其中后两轮才是重试。
- 以为 `should_saturate` 与 `should_retry` 互斥，其实它们是两个独立判定，末轮时 `should_retry` 为假而 `should_saturate` 可为真，正好形成"不再搜、尽量补"的组合。
- 以为放大窗口会改 `Config.l_build()`，其实只放大循环里的局部 `search_l`；配置值固定不变，下次插入仍从原始 `l_build` 起步。
- 以为基准配置的 `retry_threshold` 直接就是 core 阈值，其实它先乘 `exact_max_degree`（`max_degree × 1.3`）转成绝对条数，core 里看不到任何比例。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/config/experimental.rs` | `InsertRetry` / `should_retry` / `should_saturate` | 重试策略与两条判定 |
| `diskann/src/graph/config/mod.rs` | `experimental_insert_retry` / `insert_retry` | 配置的 Option 装载与默认关闭 |
| `diskann/src/graph/index.rs` | `insert` / `search_and_prune` / `num_insert_attempts` | 两条插入路径的重试循环 |
| `diskann/src/graph/index.rs` | `search_l` / `search_internal` / `robust_prune` | 窗口放大与每轮搜索剪枝 |
| `diskann/src/graph/search/scratch.rs` | `SearchScratch` / `resize` | 暂存区随窗口扩容 |
| `diskann-benchmark/src/inputs/graph_index.rs` | `retry_threshold` / `try_as_config` | 比例到绝对阈值的翻译 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：本文所有符号的出处，本地为 Rust workspace v0.63.0，重试逻辑在 `diskann/src/graph/config/experimental.rs`。
- [DiskANN 项目 Wiki：论文与机制总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：Vamana 建图搜索窗口与图质量的背景。
- [Vamana 论文（DiskANN 的前身）](https://arxiv.org/abs/1905.06888)：搜索窗口大小与稀疏邻域对图连通性影响的原始讨论。

## 与主核 / AI 的关系

这一页体现的是一个通用工程模式：**把"全局调参"改成"局部按需升级"**。与其把所有插入都拉到最高搜索预算，不如让机制自己识别困难样本（候选不足），只在这些样本上逐级放大投入，并用次数上限和收益阈值把最坏成本钉死。这种"快路径为主、慢路径兜底"的分层，在 AI 系统里到处可见——检索失败才扩召回、缓存未命中才回源、路由不确定才升级到更贵的模型。

第二点是**策略判定与执行解耦**。`should_retry` / `should_saturate` 是纯函数，`insert` 与 `search_and_prune` 两条路径共用同一套判定，只是候选来源不同。把"何时升级"收敛到一处，比在每条路径里各写一遍条件更不容易走偏。这对 AI agent 的工具重试策略同样适用：重试条件应当由独立策略模块给出，执行层只管照做，才能在不同调用点保持一致。

第三点是**配置层与内核层的语义分工**。core 只认绝对条数，比例翻译留在基准配置层——这种分层让内核保持简单、可测，也提醒我们：读源码时要分清"哪个数是用户填的、哪个数是内核真正用的"。跨层概念同名不同形，是这类分层设计最典型的阅读陷阱。
