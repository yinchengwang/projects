---
project: lancedb
feature: read-consistency-three-modes
title: read_consistency_interval 与三档读一致性：懒、强、最终
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [DatasetConsistencyWrapper, DatasetState, ConsistencyMode, new_latest, get, update, refresh_latest]
  - path: rust/lancedb/src/utils/background_cache.rs
    symbols: [BackgroundCache, State, fresh_value, determine_action, try_get, seed, invalidate]
  - path: rust/lancedb/src/connection.rs
    symbols: [ConnectRequest, read_consistency_interval, ConnectBuilder]
---

# read_consistency_interval 与三档读一致性：懒、强、最终

## 先讲个场景

同一个 LanceDB 库目录，被三个进程同时打开：一个写入进程每隔几秒追加新版本，一个 Python 分析进程反复查询，还有一个 Web 服务在读同一张表。你发现三件怪事。第一，写入进程自己读，永远能看到刚写进去的数据；但另两个进程要等一段时间才看到新版本，而且这个「一段时间」不确定。第二，把间隔参数设成零之后，另两个进程每次读都能看到最新，但查询延迟明显上升，尤其在对象存储上。第三，把间隔设成一个正数之后，行为变得很微妙：大部分读很快，偶尔某次读突然变慢，然后后面一串读又快了——像有个后台任务在悄悄刷新。

这三件事来自同一个参数：`read_consistency_interval`。它是 `ConnectRequest` 上的一个 `Option<Duration>`，最终被交给 `DatasetConsistencyWrapper::new_latest`，在构造时一次性映射成三档 `ConsistencyMode`：`None` → `Lazy`、`Some(ZERO)` → `Strong`、`Some(d>0)` → `Eventual`。这一页讲这三档各自怎么决定「一次读要不要触碰版本更新」，以及 `Eventual` 那一档如何用 `BackgroundCache` 的刷新窗口把「读多时自动保鲜」做出来。底层 Lance 数据集的 `checkout_latest` 具体怎么加载清单不在本仓（列式内核是 git 依赖），这里只写到包装器调用它、以及拿到新数据集后如何守卫状态。

<figure class="wiki-viz" data-viz="lancedb-consistency-modes-diff" data-kind="state-diff" data-title="懒、强、最终三档下一次读是否触达版本清单的对比"></figure>

## 一句话职责

`DatasetConsistencyWrapper` 用一个 `Arc<Mutex<DatasetState>>` 持有当前数据集与「是否钉住版本」，并按 `read_consistency_interval` 选一档：`get()` 里先对 `pinned_version` 短路，再分三路——`Lazy` 直接返回缓存的 `Arc<Dataset>`；`Strong` 每次调 `refresh_latest` 做一次 `checkout_latest`；`Eventual` 先 `try_get()` 命中就返回，未命中则交给 `BackgroundCache::get`，由它决定后台刷新还是同步等待。写路径的 `update` 始终一致，但与三档读策略共用一个状态锁，`Eventual` 下还会顺带 `invalidate` 缓存。

## 机制是什么

### 参数到档位的映射只有一处

`new_latest(dataset, read_consistency_interval)` 里有一个 `match`：`Some(d) if d == Duration::ZERO` 选 `Strong`；`Some(d)` 选 `Eventual`，先算 `refresh_window = min(3s, d/4)` 再 `BackgroundCache::new(d, refresh_window)` 并 `seed` 当前数据集；`None` 选 `Lazy`。这个映射发生在包装器构造时，之后不再改变——除非走 `new_snapshot` / `new_query_snapshot` 新建包装器，那些工厂会显式用 `Lazy`。

参数本身来自 `ConnectRequest.read_consistency_interval`，doc comment 写得很清楚：`None` 表示不检查（默认，出于性能考虑）；零秒表示强一致，每次读检查；正时长表示最终一致，距上次检查超过间隔才检查。还特别注明「只应用于读操作，写操作始终一致」。

### 三档的核心区别是一次读的「动作」

`DatasetConsistencyWrapper::get()` 的结构值得逐行看。它先锁住 state，若 `pinned_version.is_some()` 就立刻返回缓存数据集——这一句在三档之前，意味着时间旅行（`checkout` 到历史版本）之后无论选了哪档一致性，读到的都是钉住的版本，一致性策略完全失效。通过这道门之后才 `match &self.consistency`：

| 档 | `get()` 的动作 | 一次读触达 `checkout_latest` 吗 |
|---|---|---|
| `Lazy` | 锁 state，返回 `state.dataset.clone()` | 否 |
| `Strong` | `refresh_latest(self.state.clone()).await` | 是，每次 |
| `Eventual` | `try_get()` 命中直接返回；否则 `bg_cache.get(refresh_latest)` | 仅在缓存不新鲜时 |

`Lazy` 是真正的「只信自己写的」：它返回的是上一次 `update` 放进去的那个 `Arc<Dataset>`，别的进程提交了新版本，这个句柄永远不知道。适合单进程独占写、或者「读自己的写就够」的任务。

### `Eventual` 的三段时间轴

`BackgroundCache` 把自上次缓存以来的经过时间 `t` 切成三段，源码注释里的表格写得很精确：

| 区间 | 判定 | `get()` 行为 |
|---|---|---|
| `t < TTL - refresh_window` | 新鲜 | 直接返回缓存值，零等待 |
| `TTL - refresh_window <= t < TTL` | 刷新窗口 | 启动后台刷新，**仍返回旧值** |
| `t >= TTL` | 过期 | 同步等待刷新完成，返回新值 |

`fresh_value` 用 `fresh_threshold = ttl - refresh_window` 判定「新鲜」：`State::Current(value, cached_at)` 或 `State::Refreshing { previous: Some(...) }` 下，只要 `now - cached_at < fresh_threshold` 就返回缓存副本。`DatasetConsistencyWrapper::get` 先做一次 `bg_cache.try_get()`——它是同步快路径，命中就完全不构造 fetch 闭包；未命中才进 `bg_cache.get(move || refresh_latest(state))`。

刷新窗口的起点是 `min(3s, TTL/4)`。`TTL=60s` 时窗口是 3 秒，新鲜期是 57 秒；`TTL=4s` 时窗口是 1 秒，新鲜期是 3 秒。上限 3 秒避免了长 TTL 下窗口过大、读者在过期前很久就开始拿旧值；除以 4 保证窗口总是 TTL 的一小部分（`new` 里还有 `assert!(refresh_window < ttl)` 把这条写成硬约束）。

### `Strong` 也不是无条件替换

`refresh_latest` 看起来简单——克隆当前数据集、`checkout_latest().await`、包成新 `Arc`——但写回 state 时有三道守卫：`pinned_version.is_none()`、新清单的 `branch == state.tracking_branch`、以及 `new_version >= state.dataset.manifest().version`。三道都过才 `state.dataset = new_arc`。

这意味着即使在 `Strong` 档，读也**不保证**换到「全局最新版本」：如果并发的 `checkout` 已经把句柄钉到某个版本，或已经切到另一条分支，`refresh_latest` 算出来的新数据集不会覆盖 state，函数返回的却是那个 `new_arc`。这是包装器里最容易误读的一点——`get()` 的返回值与 `state.dataset` 可能短暂不一致， guards 保护的是句柄状态不被后台刷新破坏，而不是让返回值一定等于 state。

### 写路径始终一致，但有个静默忽略的边界

`update(dataset)` 是写后调用的：先锁 state，若 `pinned_version.is_some()` 或 `dataset.manifest().branch != state.tracking_branch` 就 `return`——注释写明「并发 checkout 抢先了，写已经在存储里提交，但不能替换 pin 或另一分支的指针」。否则只要 `dataset.manifest().version >= state.dataset.manifest().version` 就替换。锁放下之后，`Eventual` 档还会 `bg_cache.invalidate()`。

「写始终一致」的准确含义因此要加一句限定：**对发起写的那个句柄**，写后 `update` 让 `state.dataset` 指向新版本，随后的 `get` 一定能读到；但如果写的同时发生了 checkout/切分支，`update` 被静默忽略，写仍然落到了存储，只是这个句柄不再跟踪它。这不是最终一致，而是状态冲突下的取舍——写已经发生，无法回滚，所以宁可放弃更新句柄。

### 钉住版本会短路所有一致性策略

`get()` 的第一道检查是 `pinned_version.is_some()`。一旦 `new_time_travel` 或 `checkout` 把版本钉住，三档 `ConsistencyMode` 全部不起作用——`Strong` 不再 `checkout_latest`，`Eventual` 不再走 `BackgroundCache`，`Lazy` 本来就不刷新。`new_snapshot` / `new_query_snapshot` 更直接：它们构造的新包装器硬编码 `ConsistencyMode::Lazy`，同时把 `pinned_version` 设成采样时的版本。这是「长任务钉住快照」在源码里的落点。

<figure class="wiki-viz" data-viz="lancedb-consistency-sequence" data-kind="sequence-diagram" data-title="最终一致模式下读请求、BackgroundCache 与 refresh_latest 的时序往返"></figure>

## 数据结构长什么样

### DatasetState：一个锁保护的句柄状态

| 字段 | 类型 | 作用 |
|---|---|---|
| `dataset` | `Arc<Dataset>` | 当前可见的数据集，读路径直接克隆它 |
| `tracking_branch` | `Option<String>` | 句柄跟踪的分支；与钉住快照自己的分支分开 |
| `tracking_branch_identifier` | `Arc<OnceCell<BranchIdentifier>>` | 快照复制时共享的分支身份，避免时间旅行替换数据集后丢失 |
| `pinned_version` | `Option<u64>` | `Some` = 钉住版本（时间旅行），`None` = 跟随最新 |
| `query_snapshot` | `bool` | 区分内部查询快照与用户可见的时间旅行，影响 RTE 安全守卫 |

`pin(&mut self, dataset)` 一次做三件事：把 `pinned_version` 设为该数据集的版本号、替换 `dataset`、把 `query_snapshot` 置 `false`。`DatasetConsistencyWrapper` 本身只有三个字段：`state`、`consistency`、`shard_writer`，后者是 RTE 写器的缓存，与一致性策略无关但被快照共享。

### ConsistencyMode 三变体

`Lazy` 与 `Strong` 是无载荷枚举变体；`Eventual` 带一个 `BackgroundCache<Arc<Dataset>, Error>`。这个结构决定了三档能力的不对称：只有 `Eventual` 有可 `seed` / `invalidate` 的缓存对象，所以只有它能在 `update`、`as_branch`、`checkout` 之后主动让缓存失效；`Lazy` 与 `Strong` 没有缓存可失效，它们的「失效」就是下一次 `get()` 的行为本身。

### BackgroundCache 的三态

`State<V, E>` 有三个变体：

- `Empty`：无缓存值，下一次 `get()` 阻塞到 fetch 完成。
- `Current(V, Instant)`：有值与缓存时刻，新鲜时立即返回。
- `Refreshing { previous, future }`：刷新进行中；`future` 是 `Shared<BoxFuture<...>>`，多个并发调用者共享同一次 fetch。

`CacheInner` 还带一个 `generation: u64`，在 invalidation、seed、启动 fetch、消费完成的 fetch 时各加一。后台任务完成时如果 `generation` 已经变了，就不写回——这是防止延迟的后台任务覆盖新状态的护栏。`get()` 的三条 `Action` 分别是 `Return(value)`、`Wait(shared_future)` 与刷新窗口下的「启动后台 fetch 但 `Return(旧值)`」。

### 时间戳与刷新窗口的来源

`fresh_value` 用 `clock::now()`，在 `#[cfg(test)]` 下是线程本地的可推进 mock 时钟，生产环境就是 `Instant::now()`。测试因此可以精确推进到刷新窗口边界，断言 `try_get()` 何时从 `Some` 变成 `None`。这一点值得记：三段时间轴不是靠真实等待验证的，而是靠 mock 时钟逐毫秒推进。

### 三个对象和它们的所有权

把这一节的结构串起来看，一致性策略由三个对象分层持有，所有权边界很清楚。`DatasetConsistencyWrapper` 是调用方拿到的句柄，它拥有 `state`（一个 `Arc<Mutex<DatasetState>>`）、`consistency`（三档枚举）与 `shard_writer`。`DatasetState` 被锁保护，里面装的是「现在应该读哪个数据集」——`dataset`、`tracking_branch`、`pinned_version` 与 `query_snapshot` 都是这一层的字段，任何读都要先拿到这把锁的一个快照。`BackgroundCache` 则只在 `Eventual` 档存在，它通过 `Arc<Mutex<CacheInner>>` 持有另一份值副本 `Arc<Dataset>`，并保存 `ttl` 与 `refresh_window` 两个时长。

两份值副本并存是有意的：state 是「写后一致」的权威，cache 是「读快路径」的加速。`update` 先改 state 再 invalidate cache，保证两份不会长期分叉；`refresh_latest` 从 state 取种子、checkout 新版本、再写回 state。读者在 `Eventual` 档可能拿到 cache 里的旧值，这正是最终一致的语义所在；但写路径的权威始终是 state，不会因为 cache 里还留着旧值而丢掉写。理解这一点，才能解释为什么 invalidate 必须在写之后调用，而不是写之前。

`shard_writer` 与三档无关，但被 `new_query_snapshot` 共享给快照——这样查询快照仍能保留 RTE 读语义。`query_snapshot` 这个布尔则用来区分「用户显式 checkout 的时间旅行」与「引擎内部为了查询而钉的快照」，两者在 `pinned_version` 上看起来一样，但在 RTE 安全守卫里走不同分支。

<figure class="wiki-viz" data-viz="lancedb-consistency-curve" data-kind="curve-plot" data-title="一致性间隔增大时读延迟与陈旧窗口的权衡曲线"></figure>

## 怎么实现的

### 第一步：连接层把参数原样传下来

`ConnectRequest.read_consistency_interval` 是 `Option<Duration>`，`ConnectBuilder::read_consistency_interval(Duration)` 把它写成 `Some(d)`。`execute` 的三条分叉最终都把这个值交给 `Database` 实现：原生路径经 `ListingDatabase::connect_with_options`，远端路径经 `RemoteDatabase::try_new`，两条路最终在创建表句柄时传给 `DatasetConsistencyWrapper::new_latest`。这一层不做语义解释——`None`、零、正数三种值在这里没有区别，解释发生在包装器构造时。

### 第二步：`new_latest` 一次性选定档位

`new_latest` 先用 `dataset.manifest().branch.clone()` 记下跟踪分支，再把 dataset 包进 `Arc`。`match read_consistency_interval` 三路：`Some(d) if d == ZERO` 直接 `ConsistencyMode::Strong`，不建缓存；`Some(d)` 算 `refresh_window = min(3s, d/4)`，构造 `BackgroundCache::new(d, refresh_window)`，`cache.seed(dataset.clone())`，得到 `Eventual(cache)`；`None` 得 `Lazy`。随后构造 `DatasetState`，`pinned_version = None`、`query_snapshot = false`、`tracking_branch_identifier = Arc::new(OnceCell::new())`。

`seed` 很关键：它把当前数据集写进缓存的 `State::Current(value, clock::now())` 并把 generation 加一。没有这一步，`Eventual` 档的第一次 `get()` 会落到 `Empty` → `Wait`，阻塞到 `checkout_latest` 完成；有了它，第一次读是快路径。

### 第三步：`get()` 的 pin 短路

`get()` 第一件事是短锁：`let state = self.state.lock()?; if state.pinned_version.is_some() { return Ok(state.dataset.clone()); }`。这道检查在 `match &self.consistency` 之前，所以三档共享它。这里的锁只覆盖一次布尔检查和一次 `Arc::clone`，不覆盖任何 I/O——这是读路径不需要锁住整个表的原因，也是 `Eventual` 后台刷新能与读并发的前提。

### 第四步：`Lazy` 与 `Strong` 的两极

`Lazy` 分支重新加锁再克隆 `state.dataset`，全程无 I/O。它给出的保证是「如果这个句柄写过，就能看到自己的写」——因为写后 `update` 已经替换了 state；别的进程写了什么，它一概不知。

`Strong` 分支调用 `refresh_latest(self.state.clone()).await`。`refresh_latest` 先短锁克隆当前 dataset，然后克隆出可变的 `ds`，`ds.checkout_latest().await?` 做一次真实更新，包成 `Arc`，最后再次上锁按三道守卫决定是否写回 state。无论守卫是否通过，函数都返回那个 `new_arc`——所以 `Strong` 档的返回值是「刚刚查到的最新」，而 state 可能仍停在旧版本（如果并发 checkout 抢先了）。读调用方通常只看返回值，这个差异只在后续 `get()` 时才显现。

### 第五步：`Eventual` 的快路径

`Eventual` 分支先 `bg_cache.try_get()`。它是同步函数：锁住 cache inner，调 `state.fresh_value(ttl, refresh_window)`，新鲜就返回 `Some(value.clone())`，`get()` 立刻返回。这个快路径不构造 fetch 闭包、不 spawn 任务，代价只是两次 `Arc::clone` 和一次锁。

未命中才走慢路径：`let state = self.state.clone(); bg_cache.get(move || refresh_latest(state)).await`。闭包被移动进 cache，只有真的需要 fetch 时才会被调用——`BackgroundCache::get` 内部还有一次快路径检查，防止在 `try_get` 与 `get` 之间缓存刚好被别的线程刷新。

### 第六步：`determine_action` 的三段判定

这是整个最终一致模式的心脏。`BackgroundCache::get` 在快路径未命中后调用 `determine_action`：

1. `State::Empty`：取走 fetch 闭包，`start_fetch` 后 `Action::Wait(shared)`——第一次或失效后必须等。
2. `State::Current(value, cached_at)`：算 `elapsed`。小于 `ttl - refresh_window` 就 `Return(value)`（理论上这一步已被快路径挡住，是防御性分支）；落在 `[ttl - refresh_window, ttl)` 就 `drop(start_fetch(...))` 启动后台刷新但**返回旧值**大于等于 `ttl` 就 `Action::Wait(shared)`，同步等新值。
3. `State::Refreshing { previous, future }`：先 `future.peek()` 看后台任务是否已完成，完成则把状态推进到 `Current` 并递归重判；否则若 `previous` 存在且没到 TTL 就返回旧值，到了 TTL 就 `Wait(future.clone())`。

这里有个精妙之处：进入刷新窗口后，第一次读启动后台 fetch 并拿到旧值，随后的读落在 `Refreshing` 分支；只要 `previous` 还新鲜（距缓存时刻小于 TTL），它们都拿旧值、共享同一个 future。等到 TTL 真正过期，读才会 `Wait` 那个 future。于是「读多时自动保鲜」成立——只要刷新窗口内有读，后台刷新就会在 TTL 之前完成；若表恰好闲置到 TTL 之后，下一次读由 `refresh_latest` 同步兜底。

### 第七步：`start_fetch` 的共享与代次护栏

`start_fetch` 把 fetch 闭包包成 `BoxFuture::shared()`，`tokio::spawn` 一个任务去驱动它。任务完成后再锁 inner，只有 `cache.generation == generation` 才写回 `State::Current(new_value, now)`；失败时若之前有 `previous` 就退回 `Current(previous)`，否则回 `Empty`。`generation` 在每次 `seed`、`invalidate`、`start_fetch` 时递增，所以任何一次写操作触发的 `invalidate` 都会让正在跑的后台刷新结果作废——它拿到的可能是写之前的版本，不该覆盖写后的状态。

这是三层之间最隐蔽的联动：`update()` 在 Eventual 档调 `bg_cache.invalidate()`，不只是让缓存过期，还会通过 generation 让所有在飞的后台刷新失效。写后的第一次读因此一定从 `Empty` 开始，走同步 fetch，看到刚写的数据。

### 第八步：其它状态变更也 invalidate

除了 `update`，`as_branch`（切分支）、`as_latest` / `checkout`（时间旅行相关）等会改变 state 的操作，在 `Eventual` 档都会 `bg_cache.invalidate()`。它们的共同结构是：先改 state，放下锁，再 `if let ConsistencyMode::Eventual(bg_cache) = &self.consistency { bg_cache.invalidate(); }`。把 invalidate 放在锁外是为了避免持锁调用可能阻塞的 cache 操作，代价是极短的窗口内读可能拿到旧缓存值——这是可接受的，因为这些操作本身改变了句柄语义，紧接着的读会重新 fetch。

### 第九步：快照工厂强制 Lazy

`new_snapshot` 先 `self.get().await?` 应用当前一致性策略，再在同一次锁采样里克隆 dataset 与 `tracking_branch`、`tracking_branch_identifier`。`new_query_snapshot` 更严格：它虽然也先 `get()`，但明确丢弃这次返回的 dataset，理由是 checkout 可能在 await 之后抢先，所以 dataset 与 pin 来源必须一起从权威 state 采样。两个工厂构造的新包装器都用 `ConsistencyMode::Lazy`，`pinned_version` 设为采样版本。也就是说，快照一旦创建，就不再跟随任何外部更新——这正是「长任务钉住版本」想要的行为。

### 第十步：测试怎么验证三档差异

`dataset.rs` 的测试直接覆盖三档：默认 `None` 的包装器在外部写入新版本后读仍看到旧版（`Lazy`）；`Some(Duration::ZERO)` 的包装器读到新版（`Strong`）；`Some(Duration::from_millis(200))` 的包装器在等待超过间隔后读到新版（`Eventual`）。`background_cache.rs` 另有一组 mock 时钟测试，验证 `try_get()` 在新鲜期返回 `Some`、进入刷新窗口返回 `None`、seed/invalidate 的代次行为，以及并发调用共享单次 fetch。这两组测试分别锁定「档位语义」与「刷新窗口时序」，是全页最容易直接核对源码行为的地方。

### 第十一步：刷新失败怎么退回，错误怎么传出来

`BackgroundCache::get` 的错误类型是 `Result<V, Arc<E>>`——`SharedFut` 把底层错误包进 `Arc`，让多个等待同一个 future 的调用者各自持有一份。`DatasetConsistencyWrapper::get` 在 `Eventual` 分支末尾写的是 `.map_err(unwrap_shared_error)`，把 `Arc<Error>` 还原成调用方熟悉的 `Error`；`Strong` 分支没有这一层，因为 `refresh_latest` 直接返回 `Result<Arc<Dataset>>`，错误没有经过 `Shared` 包装。

后台刷新失败时的状态退化也值得单独看。`start_fetch` 的 `tokio::spawn` 任务拿到 `Err(_)` 后，会看当前 `State::Refreshing` 的 `previous`：有旧值就退回 `State::Current(previous)`（连同原来的 cached_at），没有就回 `State::Empty`。所以一次失败的后台刷新不会把缓存清空——若旧值还在新鲜阈值内，下一次读仍能拿到它；只有旧值已经过期或被 invalidate，才会落到 `Empty` 走同步 fetch。错误本身由 `future` 传给正在 `Wait` 的调用者，而刷新窗口里那些拿到旧值的调用者完全感知不到这次失败。这是「后台刷新尽力而为」的具体含义：读路径的成功不依赖刷新成功，只有真正需要新值的那次读才会把错误暴露出来。

`State::Refreshing` 分支里还有一个 `future.peek()` 的细节：spawn 任务可能已经把 future 算完，但还没来得及更新 cache 状态。此时 `peek()` 直接读到结果，代码立刻把状态推进到 `Current`（成功）或按 `previous` 退回（失败），递增 generation，然后递归调用 `determine_action` 重新判定。这避免了「future 已完成但状态还停在 Refreshing」的短暂窗口里读被不必要地阻塞。

### 第十二步：generation 是并发下的最后写入者仲裁

`CacheInner.generation: u64` 在四处递增：`seed`、`invalidate`、`start_fetch`、以及消费完成的 fetch（`peek()` 分支）。`start_fetch` 把当前 generation 复制进 spawn 任务的闭包，任务完成时只有 `cache.generation == generation` 才写回新值。这样一来，任何发生在 fetch 期间的状态变更——例如本句柄自己写后调用的 `update`→`invalidate`，或一次 `checkout`——都会改变 generation，让那个基于旧状态算出的后台结果自动作废。

这个护栏解决的是异步缓存最典型的竞态：一次 `checkout_latest` 可能耗时不短（尤其在对象存储上），期间用户可能已经写了新数据或切了版本。若没有 generation，晚到的后台结果会把 state/cache 覆盖回一个过时的版本；有了它，过期结果安静丢弃，下一次读从当前状态重新 fetch。它比「持锁跨 await」轻得多——锁只在状态读写的瞬间持有，`checkout_latest` 期间不占用任何锁，这正是 `get()` 的 pin 短路检查能只用一把短锁的原因。

值得注意的是 `update` 的顺序：先改 `state.dataset`，放下 state 锁，再 `bg_cache.invalidate()`。若把 invalidate 放在改 state 之前，中间窗口里一次读可能从 cache 拿到旧值并重新 seed；现在的顺序保证写后的读从 `Empty` 起步。`as_branch`、`as_latest`、`checkout` 也遵循同样的「先改 state，放下锁，再 invalidate」结构。

### 第十三步：三档在锁与 I/O 上的实际差别

把三档放到「一次读做了几次锁、几次 I/O」的尺度上，差异会更具体。`Lazy` 分支只做一次短锁与一次 `Arc::clone`，没有任何 await、没有任何存储访问——它是三档里唯一全程同步的路径。`Strong` 分支先一次短锁读 pin，然后 `refresh_latest` 里两次短锁（取 dataset、写回 state）夹一次 `checkout_latest` I/O，每次读都付这个代价。`Eventual` 的新鲜期读做一次 cache 锁（`try_get`）与一次 state 锁（pin 检查），零 I/O；刷新窗口内触发后台 fetch 的那次读多一次 spawn；过期读则等那个 shared future。

这个尺度解释了场景里的现象：`Lazy` 吞吐最高但永远看不到外部写；`Strong` 每次读都等一次版本校验，对象存储上延迟最明显；`Eventual` 把校验成本摊到刷新窗口的少数几次读里，绝大多数读只付两次锁的代价。三档不是「一致性程度的微调」，而是三种完全不同的运行时成本结构。选档的依据应该是「这个句柄能否容忍看不到别人的写」与「一次读能承担多少额外延迟」这两个问题，而不是笼统的「要不要强一致」。

### 第十四步：从连接参数到表句柄的完整传递链

最后把三档参数的来路串成一条链，确认它在源码里没有断点。连接层 `ConnectRequest.read_consistency_interval` 是 `Option<Duration>`，`ConnectBuilder::read_consistency_interval(Duration)` 把它写成 `Some(d)`；`execute` 的三条分叉分别把请求交给 `ListingDatabase::connect_with_options`（原生与对象存储）或 `RemoteDatabase::try_new`（企业版）。前者把值存进 `ListingDatabase.read_consistency_interval` 字段，`create_table` / `open_table` 再把它作为参数传给 `NativeTable::create` / `NativeTable::open_with_params`；后者在构造远端数据库时同样带下去。表句柄最终调用 `DatasetConsistencyWrapper::new_latest(dataset, read_consistency_interval)`，在那里完成三档映射。

这条链上没有第二次解释参数的地方——`ListingDatabase` 只做转发，不判断零或非零；`NativeTable` 属于 git 依赖的列式内核，仓内看不到它内部，但从调用签名能确认它拿到的是同一个 `Option<Duration>`。所以「参数在连接时设一次、之后所有查询不用带」这句文档承诺，在源码里对应的是一条单向下传的管线：builder 写值 → request 存值 → database 转发 → 表句柄消费。要验证某次连接到底用了哪一档，只需看 `new_latest` 的那个 `match` 与传进来的值，不必在中间层到处找分支。这也解释了为什么 f02 讲选项合并时把 `read_consistency_interval` 单列在选项表之外——它不进 `options` 这张扁平 map，而是走独立字段与独立管线，不受 `apply_env_defaults` 那套 `contains_key` 规则影响。

<figure class="wiki-viz" data-viz="lancedb-consistency-machine" data-kind="step-machine" data-title="Eventual 档下一次读按 TTL 分段推进的状态机"></figure>

## 一次操作里数据怎么变

设 `TTL = 4s`，`refresh_window = min(3s, 4s/4) = 1s`，`fresh_threshold = 3s`。外部进程在时刻 0 提交 v2，包装器在时刻 0 之前 seed 的是 v1。

| 时刻 | 缓存状态 | 一次 `get()` 的动作 | 返回值 |
|---|---|---|---|
| t=0.5s | `Current(v1, 0)` | `try_get` 命中（0.5 < 3） | v1，零等待 |
| t=2.5s | `Current(v1, 0)` | `try_get` 命中（2.5 < 3） | v1，零等待 |
| t=3.2s | `Current(v1, 0)` | `try_get` 未命中 → `get` → `determine_action` 判 `[3,4)` → spawn 后台 fetch，返回旧值 | v1，零等待，后台开始 checkout_latest |
| t=3.5s | `Refreshing{previous:v1, future}` | 后台任务完成，`State::Current(v2, 3.5)` | 后续读拿到 v2 |
| t=4.5s | `Current(v2, 3.5)` | `try_get` 命中（1.0 < 3） | v2 |

若把 t=3.2s 那次读去掉，缓存一直停在 `Current(v1, 0)`；到 t=4.5s 时 `elapsed = 4.5 >= TTL`，`determine_action` 走 `Wait` 分支，这一次读要等 `checkout_latest` 完成才返回 v2。这就是「读多时自动保鲜」与「闲置后首次读变慢」的对照：两者都由同一个三段判定产生，区别只在于刷新窗口内有没有读来触发后台任务。

### 写发生后立刻读

这是另一个重要时序：t=1s 时本句柄自己 `add` 了一行，`update(v1')` 替换 `state.dataset` 为 v1' 并 `invalidate()` 缓存。此时 `State` 变 `Empty`、generation 加一。t=1.1s 的 `get()`：`try_get` 未命中 → `get` → `Empty` → `start_fetch` + `Wait`。`refresh_latest` 从 state 取到的已是 v1'，再 `checkout_latest` 看有没有更新的版本，最终返回的版本至少是 v1'。所以写后读一定能看到自己的写——这与「外部进程写入后要等 TTL」形成清晰对比，也正是文档所说「写始终一致」。

### 与钉住版本的交叉

如果在 t=2s 调了 `checkout(v1)`，state 的 `pinned_version` 变成 `Some(1)`，`invalidate` 缓存。之后无论 TTL 过多久，`get()` 的第一道检查都会短路返回 v1，`Eventual` 的缓存和 `Strong` 的 `refresh_latest` 都不再执行。想恢复跟随最新必须 `as_latest` 把 `pinned_version` 清空，并再次 invalidate。

### 三档在同一时间线上的并排对照

把三档放在同一条外部写入时间线上，差异会更直观：外部进程在 t=1s 提交 v2，本句柄在 t=0 已经 seed 了 v1，`TTL = 4s`、`refresh_window = 1s`。

| 读发生的时刻 | `Lazy` 返回 | `Strong` 返回 | `Eventual` 返回 |
|---|---|---|---|
| t=0.5s | v1 | v2（`checkout_latest`） | v1（`try_get` 命中） |
| t=3.2s | v1 | v2 | v1（后台刷新启动，仍回旧值） |
| t=3.6s | v1 | v2 | v2（后台已完成，缓存更新） |
| t=4.5s | v1 | v2 | v2（过期后同步 fetch） |

`Lazy` 这一列从头到尾都是 v1——它不感知外部写，没有任何机制让它改变。`Strong` 这一列每次都是 v2，代价是每次都做一次真实的版本校验。`Eventual` 这一列是唯一随时间变化的：前段零等待给旧值，刷新窗口触发后台任务后转为新值，若一直没人读则在过期时由那一次读同步补上。三种形态对应三种应用：离线批处理用 `Lazy` 省掉一切一致性开销，多进程协同用 `Strong` 换确定性的新鲜度，长驻服务用 `Eventual` 把刷新成本摊到高频读里。

### 一条容易被忽略的边界

`refresh_latest` 的写回守卫要求 `new_arc.manifest().version >= state.dataset.manifest().version`。若外部把分支指针回退到更早版本，`checkout_latest` 拿到的版本号更小，守卫生效，state 不回退——句柄停在当前较新版本，但 `get()` 仍返回那个较小的 `new_arc`。换句话说，包装器不会主动跟随分支回退，这不是最终一致的 bug，而是「版本单调」这一设计取向的直接结果。

## 关键取舍

### 取舍一：用时间间隔而不是事务快照

`read_consistency_interval` 以墙钟时间为旋钮，而不是让每次读声明一个快照隔离级别。好处是连接时设一次，之后所有查询不用带参数；代价是「看到哪个版本」取决于调用时刻与上次刷新时刻的相对关系，同一秒内两次读可能看到不同版本（若恰好跨过刷新点）。`new_snapshot` 提供了钉住快照的逃生口，但需要调用方显式使用。

### 取舍二：`Eventual` 默认零等待，把代价移到后台

`Lazy` 与 `Strong` 是两极，`Eventual` 选择在新鲜期返回旧值、在刷新窗口启动后台任务、只在真正过期时同步等待。好处是绝大多数读不阻塞，代价是陈旧窗口客观存在——`TTL` 越大陈旧越久。这不是「最终一致所以Eventually一定会更新」，而是「只要有人持续读，就会在 TTL 之前刷新」。

### 取舍三：`refresh_window = min(3s, TTL/4)`

给 TTL 较大的场景设一个 3 秒上限，避免最后三秒都算刷新窗口；同时除以 4 保证短 TTL 下窗口也只占四分之一。好处是 TTL=60s 时读者最多接触 3 秒陈旧数据，且在 57 秒处就开始刷新；代价是两个数字（3 秒与 1/4）写死在源码里，调用方只能调 TTL，不能单独调窗口。

### 取舍四：写后 `update` 与并发 checkout 冲突时静默忽略

`update` 遇到 `pinned_version.is_some()` 或分支不匹配时直接 `return`，不报错。好处是写已经提交到存储，无法回滚，报错只会让调用方误以为写失败；代价是这个句柄不再跟踪自己的写，后续读看不到刚写的数据。这是「写始终一致」这条承诺的隐含边界——它只对未被并发 checkout 打断的句柄成立。

### 取舍五：快照强制 `Lazy`

`new_snapshot` / `new_query_snapshot` 返回的包装器硬编码 `Lazy` 且钉住版本，不再跟随任何更新。好处是长任务的分析结果稳定、RTE 读语义可保留；代价是快照持有期间存储里发生什么它都不知道，调用方必须自己决定何时重建快照。

## 边界与常见误解

**误解一：以为 `Some(d)` 就是「每 d 秒刷新一次」。** 实际是「距上次缓存时刻超过 d 才刷新，且在最后 `min(3s, d/4)` 秒内由读触发后台刷新」。没人读的表不会按时刷新；下次读若已过期则同步等待。

**误解二：以为 `Eventual` 档每次读都可能拿旧值。** 在 `t < TTL - refresh_window` 的整个新鲜期，读拿到的是 seed 或上次刷新后的值，确实是旧值；但一旦后台刷新完成（刷新窗口内有读就会完成），后续读拿到新值。陈旧窗口的上界是 TTL，不是无限。

**误解三：以为 `Strong` 档每次读都让句柄 state 指向最新。** `refresh_latest` 返回 `new_arc`，但写回 state 要过三道守卫；并发 checkout 或分支切换会让写回被跳过。返回值与 state 可能短暂不一致。

**误解四：以为钉住版本后一致性策略还在起作用。** `get()` 的第一道检查就是 `pinned_version.is_some()`，短路返回。时间旅行之后三档全部失效，必须 `as_latest` 才能恢复。

**误解五：以为 `update` 遇到钉住版本会报错。** 它静默 `return`，写已经提交，只是句柄不再跟踪。用户看到的后续读可能看不到自己的写，这是最容易被误判成「写丢了」的场景。

**误解六：以为 `Eventual` 的后台刷新是定时器驱动的。** 没有定时器。`start_fetch` 是在 `determine_action` 判进刷新窗口时由某次读触发的；若窗口内没有读，就由过期后的那次读走同步 `Wait`。`tokio::spawn` 只是驱动这次 fetch 的 future，不是周期任务。

**误解七：以为 `try_get()` 命中就代表数据最新。** 它只说明缓存还在新鲜期内，而新鲜期由 TTL 与 refresh_window 决定；外部写入发生在前一秒，缓存仍可能返回旧值。这是最终一致的定义，不是缓存 bug。

**误解八：以为 `BackgroundCache` 里只有一套状态。** 它有 `Empty`/`Current`/`Refreshing` 三态加一个 `generation`，后台任务完成、invalidate、seed 都会改状态或代次；延迟任务写回被 generation 挡住，这是防止旧值覆盖新值的护栏。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/dataset.rs` | `DatasetState` | 锁保护的句柄状态：dataset、分支、pin、query_snapshot |
| `rust/lancedb/src/table/dataset.rs` | `ConsistencyMode` | `Lazy`/`Strong`/`Eventual` 三变体 |
| `rust/lancedb/src/table/dataset.rs` | `new_latest` | 参数到档位的唯一映射，`refresh_window` 的计算 |
| `rust/lancedb/src/table/dataset.rs` | `get` | pin 短路 + 三档分派 |
| `rust/lancedb/src/table/dataset.rs` | `update` | 写后替换 state，`Eventual` 下 invalidate |
| `rust/lancedb/src/table/dataset.rs` | `refresh_latest` | `checkout_latest` 与三道写回守卫 |
| `rust/lancedb/src/table/dataset.rs` | `new_snapshot` / `new_query_snapshot` | 强制 `Lazy` 的快照工厂 |
| `rust/lancedb/src/utils/background_cache.rs` | `BackgroundCache` | TTL + refresh_window 的缓存主体 |
| `rust/lancedb/src/utils/background_cache.rs` | `State` / `fresh_value` | 三态与新鲜判定 |
| `rust/lancedb/src/utils/background_cache.rs` | `determine_action` | 三段判定：Return / 后台刷新 / Wait |
| `rust/lancedb/src/utils/background_cache.rs` | `start_fetch` | 共享 future、spawn 后台任务、generation 护栏 |
| `rust/lancedb/src/connection.rs` | `read_consistency_interval` | 连接层参数，原样传给包装器 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/dataset.rs` 与 `rust/lancedb/src/utils/background_cache.rs`，本页所有符号的出处。
- [LanceDB 一致性文档](https://docs.lancedb.com/guides/tables/#read-consistency)：`read_consistency_interval` 的用户侧说明，零秒、正数与省略三种写法。
- [Rust tokio::spawn 文档](https://docs.rs/tokio/latest/tokio/fn.spawn.html)：`BackgroundCache::start_fetch` 驱动共享 future 所用的任务调度接口。

## 与主核 / AI 的关系

主核用事务快照与锁管理版本可见性，把「看到哪个版本」交给隔离级别；LanceDB 这一层把它压缩成一个连接期参数，并把大部分决策下放给 `BackgroundCache` 的三段判定。对照这一页，五条工程启示：

1. **一致性不是布尔，是时间轴。** 三档的差异在于「一次读触不触碰更新」，而 `Eventual` 内部还有三段。给 agent 设计一致性接口时，应要求画出时间段与触发条件，而不是只写一个「eventual」标签。
2. **后台刷新必须由读触发，并共享 in-flight 请求。** `start_fetch` 的 `Shared` future 让并发读只做一次 `checkout_latest`。给 agent 写缓存时，应把「合并同刻刷新」写进契约，而不是让每个读各发一次。
3. **代次护栏比锁更轻。** `generation` 让延迟后台任务自动失效，不必持有跨 await 的锁。给 agent 写异步状态机时，这是避免旧任务覆盖新状态的关键模式。
4. **写后一致有隐含边界。** `update` 在并发 checkout 下静默忽略，写仍提交但句柄不再跟随。给 agent 写「写后读一致」承诺时，必须同时声明冲突时怎么处理，否则承诺会在最需要它的时候失效。
5. **默认值即行为。** `None` → `Lazy` 意味着默认不感知外部写，这是性能选择；给 agent 写数据库封装时，默认值应写进测试断言，并把「换个进程就看不到」这类边界写进文档。
