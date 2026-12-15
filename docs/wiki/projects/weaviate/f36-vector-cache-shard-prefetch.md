---
project: weaviate
feature: vector-cache-shard-prefetch
title: 向量缓存：ShardCache 预取与内存驻留
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/vector/cache/cache.go
    symbols: [Cache, MultiCache, IfAbsentPreloader, DefaultDeletionInterval]
  - path: adapters/repos/db/vector/cache/sharded_lock_cache.go
    symbols: [shardedLockCache, Get, handleCacheMiss, storeLocked, Grow, growTargetFor, Prefetch, PrefetchGet, prefetchVector, Preload, PreloadIfAbsent, Drop, deleteAllVectors, replaceIfFull, watchForDeletion, stripeCountFor, CountVectors]
  - path: adapters/repos/db/vector/hnsw/search.go
    symbols: [floatBatchDistancer, DistancesToNodes, floatPrefetchAhead]
  - path: adapters/repos/db/vector/hnsw/vector_cache_prefiller_parallel.go
    symbols: [useParallelPrefill, parallelPrefillEligible, prefillCacheParallel]
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [NewShardedFloat32LockCache, normalizeOnRead]
---

# 向量缓存：ShardCache 预取与内存驻留

## 先讲个场景

HNSW 图搜索的每一步都要算「查询向量到某个节点的距离」，而节点只存编号，向量本身在对象桶或段文件里。如果每次比较都去磁盘读一遍 float32 向量，一次查询要做几百次随机读，延迟会高到不可接受。Weaviate 的做法是给每个分片维护一个向量缓存：把最近用到的向量按节点编号驻留在内存里，搜索热路径先查缓存，命中就直接在内存里算距离，未命中才回落到存储。

更有意思的是「预取」。缓存不是被动等你来取，插入新向量时顺手 `Preload`，批量打分时提前几步发 `PrefetchGet` 提示，启动时还能并行游标扫描对象桶把缓存一次性填满（`prefillCacheParallel`）。这一页讲清楚这套缓存的分片锁结构、增长与淘汰策略、命中/未命中路径，以及预取到底省的是哪次 DRAM 缺失。

同一套缓存结构还被压缩索引复用：量化后的字节码走 `NewShardedByteLockCache`，RQ 的 uint64 码走 `NewShardedUInt64LockCache`，它们与 float32 缓存共享分片锁、增长与淘汰逻辑，只是槽里存的字节数不同。理解这一页的单向量缓存，也就理解了压缩缓存的外壳；差别只在回源函数与预取字节上限（`prefetchBytes`）。

<figure class="wiki-viz" data-viz="weaviate-vector-cache-hierarchy" data-kind="cache-hierarchy" data-title="从段文件对象桶到分片缓存再到搜索热路径的搬运层级"></figure>

## 一句话职责

`shardedLockCache` 用按 id 分片读写锁加一个可增长的 `[][]T` 槽位数组，把向量按节点编号驻留内存；`Get` 命中直接返回、未命中经 `handleCacheMiss` 回落到 `vectorForID` 并回填；`PrefetchGet` 在批量打分里提前发缓存行预取提示，把指针追逐与距离计算重叠起来。

## 机制是什么

### 它解决什么

**第一，把图搜索的距离计算从随机磁盘读变成内存访问。** 缓存槽按节点编号索引，`Get(ctx, id)` 一次分片读锁就能取到向量。命中时 `distanceToFloatNode` 直接用它算距离；未命中才调 `vectorForID` 读存储并回填槽位。

**第二，用分片锁而不是一把大锁。** `shardedLocks` 是 `common.LazyShardedRWLocks`，按 id 取条带锁：不同节点可以并行读写，只有扩容或清空这种全局维护才通过 `maintenanceLock` 拿全部条带锁。条带数随缓存长度按 `stripeCountFor` 增长（每 64 槽一个条带，量化到 2 的幂，上限 `DefaultShardedLocksCount`）。

**第三，把预取做成滚动的。** `PrefetchGet(id)` 并不读向量内容，而是对已取到的 slice 头部指针发缓存行预取提示（`prefetchVector` 提示的是 `&vec[0]` 指向的数据，而非 slice 头本身——因为数据指针是一次依赖加载，CPU 无法自己跟上）。批量打分 `DistancesToNodes` 先给前 `floatPrefetchAhead` 条发提示，之后每消费一条就提前几条再提示一条，让 DRAM 缺失与当前距离计算重叠。

### 它不解决什么

- **不是无限缓存。** `maxSize` 默认 `1e12` 近似无界；一旦被调小，`replaceIfFull` 后台 ticker 在占用达到上限时清空全部槽位（整表清空，不是 LRU 淘汰单条）。
- **不缓存多向量 passage 的位置信息在单向量缓存里。** 单向量缓存与多向量缓存（`shardedMultipleLockCache`）是两套结构，多向量按 `(docID, relativeID)` 寻址，靠 `GetKeys`/`SetKeys` 维护映射。
- **不对已丢弃的缓存重新分配。** `Drop()` 后 `dropped` 置位，读仍穿透到 `vectorForID`，但 `Grow` 不再扩容，避免内存压力期反复分配。
- **预取提示不等于加载。** `Prefetch` 只是 CPU 缓存行提示，槽位仍为 nil 时 `PrefetchGet` 返回 nil，调用方要回落到 `distanceToFloatNode` 真正加载。

### 上下游是谁

- **构造侧**：`hnsw/index.go` 按配置选缓存类型——单向量/MUVERA 用 `NewShardedFloat32LockCache`，多向量用 `NewShardedMultiFloat32LockCache`；cosine-dot 度量时 `normalizeOnRead=true`，读回自动归一化。
- **写入侧**：插入节点经 `Preload` 直接把向量放进槽；压缩器有自己的字节缓存（`NewShardedByteLockCache`/`NewShardedUInt64LockCache`）。
- **读取侧**：`floatBatchDistancer.DistancesToNodes` 与压缩 distancer 都会用 `PrefetchGet` 滚动预取；启动期 `prefillCacheParallel` 并行游标扫描对象桶预热。

<figure class="wiki-viz" data-viz="weaviate-vector-cache-hotset" data-kind="collection-state" data-title="缓存槽位此刻的热向量与冷向量占用状态"></figure>

## 数据结构长什么样

### `shardedLockCache[T]` 的字段

`shardedLockCache[T float32|byte|uint64]` 的字段：

| 字段 | 类型 | 作用 |
|---|---|---|
| `cache` | `[][]T` | 按节点编号索引的槽位数组，nil 表示未驻留 |
| `vectorForID` | `VectorForID[T]` | 未命中时的回源函数 |
| `shardedLocks` | `*LazyShardedRWLocks` | 按 id 的条带读写锁 |
| `maintenanceLock` | `sync.RWMutex` | 串行化 Grow/清空等全局操作 |
| `count` | `int64`（atomic） | 已驻留向量数，命中/未命中切换时增减 |
| `maxSize` | `int64`（atomic） | 占用上限，`maxSizeOrDefault` 把非正值映射成 `1e12` |
| `dropped` | `atomic.Bool` | 缓存是否已丢弃 |
| `prefetchBytes` | `int` | 预取提示的字节上限 |
| `deletionInterval` | `time.Duration` | 后台清空检查间隔，默认 3 秒 |

空切片会被 `emptyToNil` 归一成 nil，这样零长度向量不占 `count`——`storeLocked` 用 `occupancyDelta` 只在占用真的变化时原子更新计数。

槽数组本身只保存向量的引用，不复制向量内容。写入缓存的 float32 切片大多来自对象解码或解码器池，生命周期由槽位持有；`Delete` 只是把槽置 nil 让引用可被 GC 回收。这里没有额外的内存池或对象复用层——注释明确说缓存的作用是「保留已经解码好的向量」，而不是管理向量的分配。

### `LazyShardedRWLocks` 的粒度

条带锁按 id 取模映射到锁数组。小缓存初始 8 个条带，随着 `Grow` 扩容按 `stripeCountFor(newSize)` 调整：每 64 槽一个条带、量化到 2 的幂、上限 `common.DefaultShardedLocksCount`。量化到 2 的幂是为了让扩容时的重排次数有界——每次升级都要 `EnsureCount` 把旧锁集合 drain 掉，如果条带数频繁变化，扩容就会变成锁迁移风暴。`GetAllInCurrentLock` 则反过来利用条带粒度：一次锁住一个页（page）内的所有 id，批量取相邻向量。

### 多向量缓存的差异

`shardedMultipleLockCache` 同样的分片结构，但寻址是 `(docID, relativeID)`：`GetKeys(id)` 返回这对键，`SetKeys(id, docID, relativeID)` 写映射。删除必须清掉键映射而不只是向量槽，所以 `Drop` 释放的不只是向量切片，还有节点到文档的键——它刻意返回 `ErrDropped` 而不是 `storobj.ErrNotFound`，因为对象本身还在，只是缓存不能再按 node id 找回 passage。

### 增长公式 `growTargetFor`

缓存是惰性增长的：`Grow(node)` 只在 id 超出当前长度时扩容，目标长度由 `growTargetFor` 算——取 `node*1.25`，但不小于 `node+20`（`MinimumRelativeGrowthDelta`），也不小于 `node+2000`（`MinimumIndexGrowthDelta`）。小缓存按相对增量长，避免刚建的租户缓存动辄分配几千槽；大缓存保底 2000 的头部空间。扩容时拿 `maintenanceLock` 写锁和全部条带锁，新建切片并 copy 旧内容，同时按 `stripeCountFor(newSize)` 调整条带数。

### 命中与未命中

`Get` 先加 id 的读锁，若 id 越界就解锁、`Grow(id)`、直接走 `handleCacheMiss`；若在范围内取到非 nil 槽就解锁返回；槽为 nil 则解锁后走 `handleCacheMiss`。`handleCacheMiss` 先过 `allocChecker.CheckAlloc(1024)` 做内存压力闸门（压力过高就记 `vector_load_skipped_oom` 并拒绝加载），再调 `vectorForID` 回源，拿到非空向量后重新加 id 写锁、`storeLocked` 回填——二次加锁是因为回源期间 `Drop` 可能已把缓存丢掉，回填前要再确认 id 仍被覆盖。

### 预取的数据流

`prefetchVector(vec, maxBytes)` 先读 slice 头拿到数据指针，再对 `&vec[0]` 调架构相关的 `prefetchNFunc`（amd64/arm64 各有实现），并对 `n = min(len(vec)*sizeof(T), maxBytes)` 字节发提示。注释点明关键：只提示 slice 头的地址没用，因为真正贵的 DRAM 缺失在向量数据上，而数据指针是一次依赖加载，CPU 预取器无法提前跟随——必须软件显式发提示。`PrefetchGet` 把「提示」与「返回 slice」合成一步，方便调用方既拿到数据又提前提示下一批。

## 怎么实现的

### 第 1 步：按配置构造缓存

`NewShardedFloat32LockCache` 把 `vecForID` 包一层：若 `normalizeOnRead` 为真，回源后调 `distancer.Normalize` 再返回，于是缓存里存的都是归一化向量，cosine-dot 距离可以直接点积。初始条带数 8，后台起 `watchForDeletion` ticker。

### 第 2 步：搜索热路径读缓存

`distanceToFloatNode` 调 `vectorForID`（即缓存的 `Get`）拿到向量，再交给 distancer。`floatBatchDistancer.DistancesToNodes` 是批量版：scratch 缓冲按 ids 扩容一次，先对前 `floatPrefetchAhead`（值为 4）条 `PrefetchGet`，循环里每条推进时再提前 4 条提示一条；槽为 nil 的走 `distanceToFloatNode` 真正加载，算完把 `vecs[i]` 置 nil 避免持有引用。

### 第 3 步：写入时回填

插入路径 `h.Preload(id, vector)` 直接把新向量放进槽，省掉第一次查询的回源。`PreloadIfAbsent` 只在槽为空时写，避免覆盖并发写入的更新版本——它先加条带锁判断，id 未覆盖则 `Grow` 后重试，已 `Drop` 则直接放弃，不会死循环。

### 第 4 步：扩容与条带调整

`Grow` 用双重检查（先 `maintenanceLock.RLock` 快查，再写锁内复查）避免并发重复扩容。扩容拿全部条带锁保证读时期望的切片不会被换掉，`EnsureCount(stripeCountFor(newSize))` 调整条带数——条带数按 2 的幂量化，保证扩容时只需要有限次重排。

### 第 5 步：容量淘汰

`watchForDeletion` 每 `deletionInterval`（默认 3 秒）调一次 `replaceIfFull`：`count >= maxSize` 就 `deleteAllVectors` 整表清空。注意这是全清而非逐条淘汰——源码注释明确默认 `maxSize` 极大，通常不会触发；一旦调小，命中率会随清空周期呈锯齿状波动。

### 第 6 步：启动预热

`prefillCacheParallel` 走并行游标扫对象桶：`useParallelPrefill` 只在「同步预热、无界缓存、单向量」三个条件同时成立时启用——因为快照游标的覆盖写会与在线写冲突，多向量/MUVERA 向量不在对象桶里。`parallelPrefillEligible` 是纯决策函数：`waitForPrefill && !multivector && !muvera && cacheMaxSize >= nodeCount`。扫描时 `onVector` 原地归一化后 `Preload`；`Preload` 按需 `Grow`，能覆盖预热期间新写入的 id。

### 第 7 步：丢弃与穿透

`Drop()` 用 `CompareAndSwap` 保证幂等，拿维护锁与全部条带锁把 `cache` 置 nil、`count` 归零。之后的 `Get` 因 id 越界会尝试 `Grow`，但 `Grow` 发现 `dropped` 直接返回，于是读穿透到 `vectorForID` 且不再分配大切片——这是内存压力下的降级路径。

## 一次操作里数据怎么变

以一次 k=10 的图搜索、缓存初始为空为例：

| 步 | 数据形态 | 关键点 |
|---|---|---|
| 入口 | 缓存 `[id]=nil` | 首次查询全部未命中 |
| 第 1 次 `Get(id)` | id 越界 → `Grow(id)` | 槽数组扩到至少 id+2000 |
| 回源 | `vectorForID(id)` 读对象桶 | 经 `allocChecker` 内存闸门 |
| 回填 | `storeLocked(id, vec)` | `count` 原子 +1 |
| 后续 `Get` | 命中非 nil 槽 | 一次读锁，零磁盘读 |
| 批量打分 | `PrefetchGet` 滚动提示 4 条 | DRAM 缺失与距离计算重叠 |
| 写入新向量 | `Preload(id2, vec2)` | 提前驻留，省首次回源 |

### 命中缓存省的是哪次读取

一次 DRAM 缺失大约上百纳秒，而一次对象桶随机读（可能落盘）是微秒级。缓存命中把后者变成前者；滚动预取再把前者的延迟藏进距离计算里。三级叠加：命中省磁盘读，预取省 DRAM 等待，分片锁省锁争用。整个热路径的设计目标是：让图搜索每一步的距离计算都不触碰存储，只在极少数未命中时才付一次随机读的代价。

<figure class="wiki-viz" data-viz="weaviate-vector-cache-flow" data-kind="flow-chart" data-title="缓存命中直接返回、未命中回源并二次加锁回填的分叉"></figure>

### 为什么要二次确认槽位

`handleCacheMiss` 回源期间可能几十微秒，其间 `Drop()` 可能已把 `cache` 置 nil。若回填时不重新加写锁并确认 `id < len(s.cache)`，就会往一个已丢弃的切片写数据——轻则内存浪费，重则并发写 panic。二次加锁是正确性护栏，不是性能优化。

### `maxSize` 的两层默认

构造缓存时 `maxSizeOrDefault(int64(maxSize))` 把任何非正值映射成 `defaultCacheMaxSize = 1e12`，注释解释原因：若把 0 原样存进去，`replaceIfFull` 的 `count >= maxSize` 在零条时就成立，后台 ticker 会每个间隔都把缓存清空一遍。所以配置里看到 `VectorCacheMaxObjects=0` 表示「无界」，不是「禁用」。只有在显式设置有限值时，容量淘汰才会生效。

### `count` 为什么用原子加减而不是直接赋值

多个 worker 可能同时回填不同的 id，`count` 是对「已驻留槽位数」的全局计数。`storeLocked` 用 `occupancyDelta(oldVec, newVec)` 计算变化量（nil→非 nil 为 +1，非 nil→nil 为 -1，都非空时按长度差调整），再用 `atomic.AddInt64` 更新。这样无论多少条带锁并行工作，`replaceIfFull` 看到的都是一致的占用数。普通赋值会丢更新，导致容量到顶却不清空。

### 预取字节上限为何区分类型

float32 缓存的 `prefetchBytes` 是 `floatPrefetchMaxBytes`，压缩字节缓存是 `compressedPrefetchMaxBytes`。8 位量化码比 float32 短得多，一次提示覆盖更多条；而单条 float32 向量（如 1536 维约 6 KB）需要提示多个缓存行。`prefetchVector` 用 `min(len(vec)*sizeof(T), maxBytes)` 截断，避免对超长向量发出海量提示反而拖慢调用方。

## 关键取舍

**分片锁换并发度与内存。** 条带数随缓存大小增长，读不同节点互不阻塞；代价是锁数组本身占内存，且扩容时要短暂拿全部锁。

**全清换实现简单。** 容量到达上限就整表清空，比 LRU 简单得多，也没有维护链表或访问时间的开销；代价是调小 maxSize 后命中率呈锯齿。

**依赖指针的软件预取换流水线重叠。** CPU 硬件预取器跟不上传指针的依赖加载，`prefetchVector` 显式提示数据地址，把 DRAM 缺失提前发起——这是理解「预取省什么」的关键。

**分条件启用并行预热。** 快照游标与在线写冲突、多向量不在对象桶里，所以只在同一组严格条件下走并行路径，其余回退到串行 by-id 预热——宁可慢，不要错。

## 边界与常见误解

**误解一：以为缓存命中还要读桶。** 命中直接返回槽里的向量，零 IO；只有槽为 nil 才回源。

**误解二：以为 `Prefetch` 会把向量加载进缓存。** 它只是 CPU 缓存行提示；槽为 nil 时 `PrefetchGet` 返回 nil，调用方仍要走加载路径。

**误解三：以为淘汰是逐条 LRU。** 实际是 `replaceIfFull` 达到容量后 `deleteAllVectors` 整表清空。

**误解四：以为预取提示 slice 头地址就够了。** 真正贵的缺失在向量数据；slice 头里的数据指针是一次依赖加载，CPU 预取器无法跟随，必须显式提示 `&vec[0]`。

**误解五：以为 `Drop` 后缓存马上能重新分配。** `dropped` 置位后 `Grow` 直接返回，读穿透到回源函数且不再分配新切片。

**误解六：以为并行预热总能用。** 它需要「同步 + 无界缓存 + 单向量」三者同时成立；多向量、MUVERA、有界缓存都回退到串行路径。

**误解七：以为所有向量读回都不归一化。** cosine-dot 度量的缓存构造时 `normalizeOnRead=true`，回源就归一化；预热的并行路径则显式 `normalizeVecInPlace`，因为 `Preload` 绕过了缓存的归一化包装。

**误解八：以为 `VectorCacheMaxObjects=0` 表示禁用缓存。** `maxSizeOrDefault` 把非正值映射成 `1e12`（无界）；存 0 会让后台每 3 秒清空一次缓存。

**误解九：以为 `count` 是槽数组长度。** `Len()` 返回的是切片长度，`CountVectors()` 返回的才是 `count`（实际驻留的向量数）——容量到顶判断用的是后者。

**误解十：以为多向量缓存 `Drop` 后报 `ErrNotFound`。** 它报 `ErrDropped`：对象还在，只是节点到 passage 的键映射已随缓存释放，不能用对象不存在来解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/cache/cache.go` | `Cache` / `IfAbsentPreloader` | 缓存接口与条件回填契约 |
| `adapters/repos/db/vector/cache/sharded_lock_cache.go` | `shardedLockCache` / `Get` / `handleCacheMiss` | 分片缓存主体与命中/回源 |
| `adapters/repos/db/vector/cache/sharded_lock_cache.go` | `Grow` / `growTargetFor` / `stripeCountFor` | 惰性扩容与条带调整 |
| `adapters/repos/db/vector/cache/sharded_lock_cache.go` | `PrefetchGet` / `prefetchVector` | 软件预取与依赖指针提示 |
| `adapters/repos/db/vector/hnsw/search.go` | `floatBatchDistancer` / `DistancesToNodes` | 批量打分中的滚动预取 |
| `adapters/repos/db/vector/hnsw/vector_cache_prefiller_parallel.go` | `prefillCacheParallel` / `parallelPrefillEligible` | 启动期并行预热与准入条件 |

## 参考

- [Weaviate 文档：向量索引缓存配置](https://docs.weaviate.io/weaviate/config-refs/schema/vector-index)
- [HNSW 论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)
- [Weaviate GitHub 源码仓库](https://github.com/weaviate/weaviate)

## 与主核 / AI 的关系

向量缓存给 AI 工程的第一条经验是：**把昂贵的随机读换成廉价的驻留内存访问，并用分片锁守住并发**。图搜索每一步都要距离，缓存命中与否直接决定延迟量级——这类「热路径读放大」问题在 agent 的记忆检索、特征服务里普遍存在。

其次，`prefetchVector` 展示了软件预取的适用边界：当访问链里有 CPU 无法预测的依赖加载时，显式发缓存行提示能把 DRAM 缺失藏进计算。第三，惰性增长公式用小缓存的相对增量与大缓存的固定头部分开处理，避免小租户一上来就占几千槽。第四，`Drop` 后穿透而非重分配，是内存压力下的正确降级——降级路径必须是「变慢但不崩溃」。第五，并行预热的严格准入条件提醒我们：能并行的前提是数据完整且无写冲突，否则宁可走慢路。
