---
project: lancedb
feature: consistency-wrapper-state
title: DatasetConsistencyWrapper 版本一致性包装：一个状态单元如何记住跟随与钉住
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [DatasetConsistencyWrapper, DatasetState, pin, tracking_branch, tracking_branch_identifier, pinned_version, query_snapshot, ensure_mutable, restore_target, new_snapshot, new_query_snapshot, as_latest, as_time_travel, as_of, reload]
  - path: rust/lancedb/src/table.rs
    symbols: [checkout, checkout_latest, restore, checkout_current, checkout_branch_version]
  - path: rust/lancedb/src/utils/background_cache.rs
    symbols: [BackgroundCache]
  - path: rust/lancedb/src/connection.rs
    symbols: [read_consistency_interval]
---

# DatasetConsistencyWrapper 版本一致性包装：一个状态单元如何记住跟随与钉住

## 先讲个场景

一个长跑的分析任务刚打开表时读到了 v5，跑了二十分钟后要写一份报告。这期间别的进程又提交了 v6、v7。如果每次读都去问存储「现在最新是哪个版本」，这份报告前后两页的数据就会对不上；如果永远只看打开那一刻的 v5，又可能漏掉任务开始后才到达的重要修正。更麻烦的是，任务中途可能因为查询优化需要一个临时快照，而它并不想把整个表句柄钉死——查询结束就该回到原来的跟随状态。

LanceDB 把这类需求压缩进一个句柄内部的状态单元。你拿到的表句柄里只持有一份 `DatasetState`：它记住当前数据集、句柄跟踪的分支、是否钉住了某个版本、以及这次钉住是不是引擎内部的只读查询快照。所有读都先问这一个问题：「我现在该跟随最新，还是该停在一个固定版本？」答案决定读路径是直接返回缓存数据集，还是按一致性策略去刷新。写入则会更新同一个状态单元，让发起写的句柄立刻看到自己的结果。

这一页与 f03 的分工要划清。f03 讲的是 `read_consistency_interval` 如何把一次读映射成懒／强／最终三档，以及 `BackgroundCache` 的三段时间轴；本页讲的是那个装数据集与版本状态的状态单元本身——它由哪些字段组成、pin 与 as_latest 如何改写它、快照为什么单独存一份分支身份、以及 `restore_target` 为什么在提交前要先校验身份。底层 Lance 数据集的清单加载与分片读取是 git 依赖不在本仓，这里只写到包装器与底层数据集的调用边界。

<figure class="wiki-viz" data-viz="lancedb-wrapper-state-struct" data-kind="struct-layout" data-title="DatasetState 状态单元：数据集、分支标识、钉住版本与查询快照的字段布局"></figure>

## 一句话职责

`DatasetConsistencyWrapper` 用一个 `Arc<Mutex<DatasetState>>` 持有「当前数据集＋跟踪分支＋是否钉住版本＋是否内部快照」，读时先按 `pinned_version` 短路再走三档一致性，写后 `update` 替换数据集引用；`as_latest` / `as_time_travel` / `as_branch` / `new_snapshot` 只改这个状态单元，并用共享的分支身份防止分支被删后重建时误恢复。

## 机制是什么

### 一个状态单元装四件事

`DatasetConsistencyWrapper` 只有三个字段：`state`（一个 `Arc<Mutex<DatasetState>>`）、`consistency`（三档 `ConsistencyMode`）、`shard_writer`（RTE 写器缓存）。真正表达「跟随最新还是钉住版本」的是 `state` 里的 `DatasetState`。它有五个字段：`dataset`（当前可见的 `Arc<Dataset>`）、`tracking_branch`（句柄跟踪的分支）、`tracking_branch_identifier`（共享的分支身份单元）、`pinned_version`（钉住的版本号）、`query_snapshot`（是不是内部查询快照）。

关键在 `pinned_version` 的语义：`None` 表示跟随最新，`Some(version)` 表示钉住某个历史版本。这个字段是读路径的第一道闸门——`get()` 一上锁就检查它，只要非空就直接返回缓存数据集，三档一致性策略全部失效。换句话说，一致性策略只在「跟随最新」这个状态下才起作用；一旦进入时间旅行，包装器就退化成一个固定视图。

### 分支标识存了两份，各有分工

`tracking_branch` 是句柄逻辑上跟踪的分支名；`tracking_branch_identifier` 是用来验证「这条分支还是不是原来那条」的身份凭据。两者都是 `Option<String>` 级别的名字看起来重复，但身份凭据存在 `Arc<OnceCell<refs::BranchIdentifier>>` 里，而且会被快照共享。为什么？因为时间旅行会把可见数据集切到另一条分支，一旦离开原分支，`Dataset` 自己就无法再识别原分支名是否被重建。所以在切换之前，包装器先用 `get_or_try_init` 把身份固化下来：以后 `as_latest` 与 `restore_target` 都拿它比对，防止「分支被删又新建同名分支」导致的错误恢复。

`query_snapshot` 这个布尔区分两种看起来一样的状态：用户显式签出的时间旅行（`pin` 会把它置 `false`）与引擎内部为查询钉的只读快照（`new_query_snapshot` 会把它置 `true`）。两者在 `pinned_version` 上都是有值，但 RTE 安全守卫走不同分支。`time_travel_version()` 只返回「非内部快照」的钉住版本——内部查询快照对外不可见。

### pin 是一次原子改写

`DatasetState::pin(&mut self, dataset)` 一次做三件事：把 `pinned_version` 设成该数据集的版本号、替换 `dataset` 为新的 `Arc`、把 `query_snapshot` 置回 `false`。这三个动作放在一起，保证外部观察到的一致是「要么还是跟随、要么已经钉住新版本」，不会出现版本已设但数据集还是旧的中间态。调用 `pin` 的地方包括 `as_time_travel`、`as_of`，以及 `new_time_travel` 构造后的状态改写。

### 三档一致性挂在包装器外层

`ConsistencyMode` 是包装器的另一个字段，与 `DatasetState` 并列。它的三个变体——`Lazy`、`Strong`、`Eventual(BackgroundCache)`——决定「跟随最新时，一次读要不要触达版本更新」。这层与状态单元解耦：无论选哪档，pin 短路都先发生；pin 之后再按档位分派。这样的结构让「钉住版本」与「一致性策略」成为两个正交的维度——前者是状态，后者是策略。

<figure class="wiki-viz" data-viz="lancedb-wrapper-update-diff" data-kind="state-diff" data-title="写后 update 前后状态单元的变化：只换数据集引用，档位与分支身份不变"></figure>

## 数据结构长什么样

### DatasetState 五个字段的角色

| 字段 | 类型 | 作用 |
|---|---|---|
| `dataset` | `Arc<Dataset>` | 当前可见数据集，读路径克隆它返回 |
| `tracking_branch` | `Option<String>` | 句柄跟踪的分支，与快照自己的分支分开 |
| `tracking_branch_identifier` | `Arc<OnceCell<BranchIdentifier>>` | 分支身份凭据，快照共享，供 as_latest/restore 校验 |
| `pinned_version` | `Option<u64>` | `None` 跟随最新，`Some` 钉住版本 |
| `query_snapshot` | `bool` | 区分内部只读快照与用户时间旅行 |

五个字段里，`dataset` 与 `pinned_version` 决定「读什么」，`tracking_branch` 与它的身份凭据决定「恢复到哪里」，而 `query_snapshot` 决定 RTE 写守卫怎么看这次钉住。把它们放在同一个锁保护的单元里，是为了让任何状态切换都是一次加锁内的原子改写。

### ConsistencyMode 三变体与状态单元正交

`Lazy` 与 `Strong` 是无载荷枚举，`Eventual` 带一个 `BackgroundCache<Arc<Dataset>, Error>`。只有 `Eventual` 有可 `seed` / `invalidate` 的缓存对象，因此只有 `update`、`as_branch`、`as_latest`、`checkout` 这些改状态的操作会顺带 `invalidate` 缓存；`Lazy` 与 `Strong` 没有缓存，它们的「失效」就是下一次 `get()` 的行为本身。这个不对称决定了写后一致性在两档里靠不同机制实现。

### 工厂方法构造的三种包装器

`new_latest(dataset, interval)` 是常规入口：`pinned_version=None`、`query_snapshot=false`，按 interval 选档。`new_time_travel(dataset, interval)` 先调 `new_latest`，再把 `pinned_version` 设成数据集当前版本——它要求传入的数据集已经被签出到目标版本，不重新解析。`new_snapshot(interval)` 从当前可见数据集派生一个钉住版本的独立包装器，并复制 `tracking_branch` 与身份凭据。`new_query_snapshot()` 更严格，它先 `get()` 应用一致性策略，然后在同一次锁采样里同时取数据集与 pin 来源，构造出 `query_snapshot=true` 的只读包装器，`consistency` 硬编码 `Lazy`。

### 状态单元与 shard_writer 的关系

`shard_writer` 是 RTE 写器缓存，与一致性策略无关，但被 `new_query_snapshot` 通过 `Arc` 共享给快照——这样查询快照仍能保留 RTE 读语义。它不参与「跟随最新还是钉住版本」的判断，却是快照工厂必须一起复制的上下文，否则快照里的 RTE 读会看到一个空的写器缓存。

### 分支身份凭据为什么用 OnceCell

`tracking_branch_identifier` 的类型是 `Arc<OnceCell<refs::BranchIdentifier>>`，而不是一个简单的 `Option`。`OnceCell` 表达的是「只能初始化一次，之后只读」：`get_or_try_init(|| state.dataset.branch_identifier())` 在第一次需要时调用底层异步方法固化身份，后续再取直接返回同一份。把它包进 `Arc` 则让快照与原句柄共享同一份凭据——时间旅行后可见数据集已经换到别的分支，只有这份提前固化的身份还记得原分支是谁。

`validate_branch_identity` 的判定很直接：拿 `dataset.branch_identifier().await?` 与期望的 `BranchIdentifier` 比，不相等就返回 `RefNotFound`，消息写着「branch … was deleted and recreated」。`as_latest` 与 `restore_target` 在提交前都要过这一关，`set_tracking_branch_identifier` 在反序列化句柄恢复身份时也要过——后者的守卫是「若 pin 为空，或快照分支与跟踪分支同名」时才校验，防止把一个可写的替换分支暴露给调用方。

### Ref 的几种形态决定 pin 是否重算

`as_time_travel` 接收 `impl Into<refs::Ref>`，幂等判定按 Ref 形态分支：`Version(branch, Some(v))` 要比版本号与分支名，`VersionNumber(v)` 只比版本，`Version(_, None)` 与 `Tag(_)` 总是需要重新签出。这不是琐碎的分支——标签可以被移动到新版本，同名版本号在不同分支上指向的快照也可能不同，所以只有「同一分支同一版本号」才能安全跳过。这个判定放在拿锁之后、I/O 之前，避免对同一个 pin 反复做 `checkout_version`。

<figure class="wiki-viz" data-viz="lancedb-wrapper-refresh-sequence" data-kind="sequence-diagram" data-title="并发读与后台刷新之间的时序：读先取引用，刷新旁路完成后原子替换"></figure>

## 怎么实现的

### 第一步：new_latest 建立初始状态

`new_latest` 先从 `dataset.manifest().branch.clone()` 记下跟踪分支，把数据集包进 `Arc`，再按 `read_consistency_interval` 选档：零秒得 `Strong`，正数得 `Eventual`（算 `refresh_window = min(3s, d/4)`，建 `BackgroundCache` 并 `seed`），`None` 得 `Lazy`。随后构造 `DatasetState`：`pinned_version=None`、`query_snapshot=false`、`tracking_branch_identifier` 是一个空的 `OnceCell`。`shard_writer` 用默认缓存。这一刻包装器处于「跟随最新」状态，三档策略才有意义。

### 第二步：get 的 pin 短路

`get()` 第一件事是短锁检查 `pinned_version.is_some()`，非空就立刻返回 `state.dataset.clone()`。这道检查在所有一致性分派之前，而且锁只覆盖一次布尔判断与一次 `Arc::clone`，不含任何 I/O。这是读路径不需要锁住整张表的原因——刷新可以在旁路完成，读只取一个引用快照。

### 第三步：跟随状态下的三路分派

通过 pin 检查后，`match &self.consistency`：`Eventual` 先 `bg_cache.try_get()` 命中就返回，未命中才 `bg_cache.get(move || refresh_latest(state))`；`Strong` 直接 `refresh_latest(self.state.clone()).await`；`Lazy` 重新加锁克隆 `state.dataset`。三路返回都是 `Arc<Dataset>`，调用方据此创建扫描计划。这里的细节 f03 已经展开，本页只强调一个结构事实：分派发生在 pin 检查之后，所以三档只对「跟随最新」的句柄生效。

### 第四步：refresh_latest 的写回守卫

`refresh_latest(state)` 克隆当前数据集，用 `checkout_latest().await` 拿到新版，包成 `Arc`，再上锁按三道守卫决定是否写回：`pinned_version.is_none()`、新清单分支等于 `tracking_branch`、新版本号不小于当前版本。三道都过才替换 `state.dataset`。函数无论守卫是否通过都返回那个新 `Arc`——返回值是「刚查到的最新」，而权威 state 可能仍是旧值。这个差异提醒调用方：`get()` 的返回值与 `state.dataset` 在并发 checkout 下可以短暂分叉。

### 第五步：update 让写后读一致

写操作完成后调用 `update(dataset)`：先锁 state，若 `pinned_version.is_some()` 或数据集分支不等于 `tracking_branch` 就静默 `return`——写已经提交到存储，但不能替换一个 pin 或另一条分支的指针。否则只要新版本不小于当前版本就替换 `state.dataset`。放下锁后，`Eventual` 档再 `bg_cache.invalidate()`。这个结构的含义是：写后一致只对「没被并发 checkout 打断的句柄」成立，而且 `Eventual` 下写后第一次读会走同步 fetch，因为 invalidate 会把缓存清空到 `Empty`。

### 第六步：as_time_travel 的幂等判定

`as_time_travel(target_ref)` 先在锁内判断是否需要真的签出：若当前没 pin，需要；若已 pin，则按目标引用类型比较——`Ref::Version(branch, Some(v))` 要比版本号与分支名，`Ref::VersionNumber(v)` 只比版本，`Ref::Tag(_)` 与 `Ref::Version(_, None)` 总是需要重新解析。若判定不需要，直接返回。需要时先用 `get_or_try_init` 固化分支身份（在可见数据集还在原分支时），再调 `dataset.checkout_version(target_ref)`，最后 `pin(new_dataset)`。这段幂等逻辑避免同一版本被重复签出，也保护了身份凭据的采集时机。

### 第七步：as_of 的循环与分支漂移防护

`as_of(timestamp)` 是一个 `loop`：每次取当前数据集，用 `version_as_of(dataset.versions().await?, timestamp)` 找到「提交时间不晚于时间戳的最大版本」，`checkout_version(version)` 得到快照，再上锁比对 `state.dataset.manifest().branch` 是否等于取版本时的分支。相等才 `pin` 并返回；不相等说明查找期间标签把句柄切到了另一条分支，循环重来。这个分支漂移防护是时间戳签出特有的——因为版本列表是从某个分支读的，读的过程中分支可能变了。

### 第八步：as_latest 恢复跟随

`as_latest()` 先短锁检查 `pinned_version`，已为 `None` 就直接返回（幂等）。否则采样 `dataset`、`tracking_branch`、`tracking_branch_identifier`，用身份凭据 `get_or_try_init` 后调 `dataset.checkout_version(Ref::Version(tracking_branch, None))` 解析出跟踪分支的最新版，再用 `validate_branch_identity` 确认这条分支仍是原来那条。最后上锁，只有 `pinned_version` 仍非空且身份 `Arc` 指针没变，才把 `dataset` 换成新解析的、清 `pinned_version` 与 `query_snapshot`。放下锁后 `Eventual` 档 invalidate。这里的 `Arc::ptr_eq` 与身份校验是并发护栏：期间若有别的 checkout 抢先，这次恢复就作废。

### 第九步：as_branch 切换跟踪分支

`as_branch(branch)` 从当前数据集 `checkout_branch` 得到新数据集，然后一次改写 `tracking_branch`、`tracking_branch_identifier`（换成新的空 `OnceCell`）、`dataset`、`pinned_version=None`、`query_snapshot=false`，并 invalidate 缓存。它与 `as_latest` 的差别在于：as_latest 回到「原分支的最新」，as_branch 换到「另一条分支的最新」，因此身份凭据也要重置——旧分支的身份对新分支无意义。

### 第十步：reload 的双路径

`reload()` 按 `pinned_version` 分两路。跟随模式下调 `refresh_latest`，然后 invalidate 缓存；钉住模式下若当前版本已等于 pin 就什么也不做，否则 `checkout_version(version)` 重读该版本，上锁且 pin 未变才替换 `dataset`。这让「显式刷新」函数在两种状态下都有意义：跟随模式刷新到最新，钉住模式重新加载同一个版本（例如底层文件被外部替换时）。

### 第十一步：ensure_mutable 与 restore_target 的写入守卫

`ensure_mutable()` 只看 `pinned_version.is_some()`，非空就以「table cannot be modified when a specific version is checked out」拒绝写入——这是所有写操作的前置门。`restore_target()` 更严：先要求 `pinned_version` 非空且 `query_snapshot=false`（否则报「must run checkout before restore」），再要求可见数据集的分支等于 `tracking_branch`（否则拒绝跨分支恢复），最后用身份凭据 `validate_branch_identity` 确认分支没被删后重建。三道校验都在 `NativeTable::restore` 发布恢复事务之前完成，避免把错误快照写进存储。

### 第十二步：快照工厂与身份共享

`new_snapshot(interval)` 调 `get()` 应用当前一致性策略后，克隆 state，用 `new_time_travel` 构造钉住版本的包装器，再把 `tracking_branch` 与 `tracking_branch_identifier` 复制过去——快照因此知道 `as_latest` 该回到哪条分支。`new_query_snapshot()` 先 `get()` 但丢弃返回结果，注释说明 checkout 可能在 await 之后抢先，所以数据集与 pin 来源必须一起从权威 state 采样；它构造的包装器用 `new_query_snapshot` 的逻辑置 `query_snapshot=true`、`consistency=Lazy`，并共享 `shard_writer`。两个工厂都让快照独立于原句柄演进。

### 第十三步：身份凭据的延迟固化与校验

`tracking_branch_identifier()` 用 `get_or_try_init` 在第一次访问时才调用底层 `dataset.branch_identifier()` 固化身份。`set_tracking_branch_identifier` 在反序列化句柄时恢复身份，但若 `pinned_version` 为空或快照与原分支同名，会先 `validate_branch_identity` 再写入——防止把一个可写的替换分支暴露出来，或在同版本下读取替换分支的数据。`validate_branch_identity` 本身只是比较 `dataset.branch_identifier().await?` 与期望值，不等就报 `RefNotFound`（「branch … was deleted and recreated」）。

### 第十四步：状态切换与缓存失效的秩序

所有改状态的操作——`update`、`as_branch`、`as_latest`、`as_time_travel`、`reload`——都遵循同一个秩序：先改 `DatasetState`，放下 state 锁，再在 `Eventual` 档 `bg_cache.invalidate()`。把 invalidate 放在锁外是为了避免持锁调用可能阻塞的缓存操作；代价是极短窗口内读可能拿到旧缓存值，但紧接着的读会重新 fetch。`as_time_travel` 是个例外：它只 `pin` 不 invalidate——因为 pin 之后 `get()` 会短路，缓存根本不再被读，失效没有必要。

## 一次操作里数据怎么变

设包装器在 t=0 以 `new_latest(v5, None)` 建立（Lazy 档，跟随默认分支 main）。

| 时刻 | 操作 | `pinned_version` | `dataset` | `query_snapshot` | 可见版本 |
|---|---|---|---|---|---|
| t=0 | `new_latest` | `None` | v5 | false | v5（跟随） |
| t=1 | 外部提交 v6 | `None` | v5 | false | v5（Lazy 不刷新） |
| t=2 | 本句柄 `add` 后 `update(v6')` | `None` | v6' | false | v6' |
| t=3 | `as_time_travel(v5)` | `Some(5)` | v5 | false | v5（只读） |
| t=4 | `new_query_snapshot()` | `Some(5)` | v5 | true | v5（内部快照） |
| t=5 | `as_latest()` | `None` | main 最新 | false | 跟随最新 |

第 1 行到第 2 行说明 Lazy 档看不到外部写；第 3 行是 pin 后读短路；第 4 行的内部快照保留 `query_snapshot=true`，`time_travel_version()` 对它返回 `None`；第 5 行清 pin 恢复跟随。

### 写入被 pin 打断时

若 t=2 之前并发 `checkout(v4)` 抢先把 pin 设为 `Some(4)`，`update(v6')` 会检查到 `pinned_version.is_some()` 而静默返回。写已经落到存储，但这个句柄的 `state.dataset` 仍是 v4。后续 `get()` 短路返回 v4，调用方看不到自己的写——这是「写始终一致」的隐含边界，也是对状态单元最容易被误判的一点。

### 分支身份在恢复时的作用

假设句柄在 `exp` 分支上签出 v3，之后有人删除并重建了 `exp` 分支。`as_latest()` 解析出同名新分支的 v9，但 `validate_branch_identity` 比对发现身份变了，抛 `RefNotFound`，`as_latest` 不写回 state。`restore_target()` 同样会在提交前拒绝。这个校验让「同名分支」不等于「同一条分支」，是状态单元里那份额外身份凭据存在的全部理由。

### 内部快照不污染句柄

`new_query_snapshot()` 构造的是独立包装器，原句柄的 `DatasetState` 完全不变。查询在快照上跑，快照 `pinned_version=Some(v)`、`query_snapshot=true`、`consistency=Lazy`，共享 `shard_writer` 但独立演进。查询结束后丢弃快照即可，原句柄继续跟随最新——这就是「查询期版本不污染句柄」的实现方式。

### as_of 的分支漂移重来

把 t=3 的 `as_time_travel(v5)` 换成 `as_of(昨天下午三点)`，状态单元的变化多了一层循环。`as_of` 每次从当前数据集取 `versions()`，用 `version_as_of` 找到提交时间不晚于该时刻的最大版本号，再 `checkout_version(version)` 得到快照；上锁后发现可见数据集的分支已经不是取版本列表时的那条，就丢弃这次快照重来。只有分支一致时才 `pin(snapshot)`。所以时间签出可能因为标签移动或并发切分支而多跑几轮，但最终钉住的版本一定来自稳定的分支上下文——这是 `DatasetState` 在时间戳路径上比版本号路径多一道防护的原因。

### 跟随状态下的一次读与后台刷新并排

若 t=0 用的是 `Eventual` 档而非 `Lazy`，时间线会多出缓存维度。`new_latest` 已经 `seed` 了 v5，t=0.5 的读走 `try_get()` 快路径直接拿到 v5；外部在 t=1 提交 v6 后，只要读发生在刷新窗口之前，仍拿 v5；进入窗口的那次读触发 `refresh_latest` 在旁路跑，随后缓存换成 v6。但这份状态变化只发生在 `Eventual` 的 `BackgroundCache` 里，`DatasetState` 的 `pinned_version` 始终是 `None`——后台刷新换的是 state 里的 `dataset` 引用，不是把它变成钉住状态。这说明「跟随最新」是一个持续状态，刷新只是更新它看到的数据，不改变它的跟随本质。

## 关键取舍

### 取舍一：pin 短路先于一致性策略

好处是时间旅行一旦生效就绝对稳定，不会被后台刷新悄悄换到别的版本；代价是三档一致性在钉住状态下全部失效，调用方必须显式 `as_latest` 才能恢复。把「钉住」做成状态而非策略，让两者正交，也让读路径的短路判断只有一次布尔检查。

### 取舍二：分支名与身份凭据分开存

好处是同名分支的删除重建能被检测出来，恢复操作不会落到错误的分支上；代价是多一份 `OnceCell` 状态，而且要在离开原分支前及时固化。源码用 `get_or_try_init` 把固化推迟到真正需要时，兼顾了开销与正确性。

### 取舍三：query_snapshot 单独标记

用户时间旅行与内部查询快照在 `pinned_version` 上一样，但 RTE 写守卫与 `time_travel_version()` 的对外可见性不同。把它们合并会丢失语义，分开则多一个布尔字段；源码选择分开，让内部快照对调用方不可见。

### 取舍四：状态切换先改 state 再 invalidate

好处是持锁范围最小，异步缓存操作不会阻塞读；代价是极短的旧缓存窗口。对 `as_time_travel` 干脆不 invalidate，因为 pin 之后缓存不再被读——这是对「失效是否有用」的具体判断，而不是无差别地在每个状态变更后都清缓存。

## 边界与常见误解

**误解一：以为 `pinned_version` 只是个提示，刷新仍会更新数据集。** 不是。`get()` 第一道检查就短路返回，三档策略全部失效。

**误解二：以为 `tracking_branch` 与 `tracking_branch_identifier` 是一回事。** 前者是跟踪的分支名，后者是防止同名分支被重建的身份凭据，存在共享的 `OnceCell` 里。

**误解三：以为内部查询快照会让句柄进入时间旅行。** `new_query_snapshot` 返回独立包装器，原句柄状态不变，且快照的 `query_snapshot=true` 让 `time_travel_version()` 对外返回 `None`。

**误解四：以为 `as_latest` 总是能恢复成功。** 它要过分支身份校验与 `Arc::ptr_eq` 护栏；分支被删后重建会抛 `RefNotFound`，并发 checkout 抢先会让写回作废。

**误解五：以为 `update` 遇到 pin 会报错。** 它静默 `return`，因为写已经提交，报错只会误导调用方以为写失败。

**误解六：以为 `restore` 可以在任何状态下调用。** `restore_target()` 要求先 `checkout`（pin 非空且非内部快照），还要求可见分支等于跟踪分支且身份一致。

**误解七：以为 `as_of` 一次查找就能定版。** 它是循环：版本列表来自某分支，查找期间若标签把句柄切到别的分支，就重来，避免落在错误分支的版本上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/dataset.rs` | `DatasetState` | 五字段状态单元 |
| `rust/lancedb/src/table/dataset.rs` | `pin` / `as_time_travel` / `as_of` | 进入钉住状态的三种方式 |
| `rust/lancedb/src/table/dataset.rs` | `as_latest` / `as_branch` / `reload` | 状态恢复、切分支与刷新 |
| `rust/lancedb/src/table/dataset.rs` | `new_snapshot` / `new_query_snapshot` | 两种独立快照工厂 |
| `rust/lancedb/src/table/dataset.rs` | `ensure_mutable` / `restore_target` | 写入前置门与恢复校验 |
| `rust/lancedb/src/table.rs` | `checkout` / `restore` / `checkout_latest` | 表层 API 与包装器的交接 |
| `rust/lancedb/src/utils/background_cache.rs` | `BackgroundCache` | 跟随状态下的三档读缓存 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/dataset.rs`，本页所有状态单元符号的出处。
- [LanceDB 文档：时间旅行](https://docs.lancedb.com/guides/tables/)：checkout、restore 与版本快照的用户侧说明。
- [Tokio OnceCell 文档](https://docs.rs/tokio/latest/tokio/sync/struct.OnceCell.html)：分支身份凭据延迟固化所用的原语。

## 与主核 / AI 的关系

主核用 MVCC 快照与事务状态管理版本可见性，LanceDB 把它压缩成一个句柄内的状态单元，并把「恢复要校验身份」写进恢复路径。三条工程启示：

1. **状态与策略正交。** `pinned_version` 是状态，`ConsistencyMode` 是策略；钉住时策略自动短路。给 agent 设计句柄时，也应该把「现在是什么状态」与「按什么策略行动」分开，而不是混成一个配置。
2. **名字不等于身份。** `tracking_branch` 与 `tracking_branch_identifier` 分开存，防止同名重建导致误恢复。给 agent 管理外部资源时，要用不可变身份而非可复用名字做恢复校验。
3. **内部临时状态不能对外可见。** `query_snapshot` 让查询期的钉住不污染句柄，`time_travel_version()` 对它隐藏。给 agent 设计快照机制时，必须区分「用户可见的持久状态」与「引擎内部的临时状态」。
