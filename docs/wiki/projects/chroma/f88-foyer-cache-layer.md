---
project: chroma
feature: foyer-cache-layer
title: Foyer 缓存层：配置统一成枚举，真正决定内存与磁盘行为的是构建器
page_type: feature
schema_version: 2
refs:
  - path: rust/cache/src/lib.rs
    symbols: [CacheConfig, Cache, PersistentCache, Weighted, from_config, from_config_persistent, CacheError]
  - path: rust/cache/src/foyer.rs
    symbols: [FoyerCacheConfig, FoyerHybridCache, FoyerPlainCache]
  - path: rust/blockstore/src/arrow/block/types.rs
    symbols: [Block]
  - path: rust/log-service/src/lib.rs
    symbols: [CachedBytes, PersistentSnapshotCache]
---
# Foyer 缓存层：配置统一成枚举，真正决定内存与磁盘行为的是构建器

## 先讲个场景

一次查询读到同样的块或清单，每次都从对象存储取会付出网络往返的成本。`chroma_cache`  crate 提供了一层以键值服务本地读写的抽象：块存储、日志服务等组件可以声明自己需要哪种缓存，再经构建函数拿到 `Box<dyn Cache<..>>` 或 `Box<dyn PersistentCache<..>>`。这层抽象的背后是 Foyer：内存缓存由 `FoyerPlainCache` 包装，带磁盘的混合缓存由 `FoyerHybridCache` 包装。理解它的关键是知道配置里哪一档、哪一个数字真正影响行为，而哪些名字只起装饰作用。

块存储中的向量数据以块为单位读取，Arrow 块文件把相关数据组织进块，查询随后才由上层合并成候选集。反复扫描同一批块、反复读同一版本的快照清单时，这些字节在网络传输中保持不变。Foyer 缓存层就在这个位置替调用方把读过的字节留一份本地副本：第一次未命中仍然去底层取，命中就省一次往返。它与上面几章提到的快照缓存不同，后者关心的是游标与清单的语义缓存，而 `chroma_cache` 提供的是通用的、以键值对为单位的存储抽象，既不理解向量也不理解版本。

<figure class="wiki-viz" data-viz="chroma-foyer-space-scale" data-kind="space-scale" data-title="Foyer 的容量单位：内存加权容量、磁盘 MiB、块权重"></figure>

## 一句话职责

`chroma_cache` 用 `CacheConfig` 描述缓存配置，用 `from_config` 与 `from_config_persistent` 按配置构造内存、无界、空实现或 Foyer 混合缓存；`FoyerPlainCache` 与 `FoyerHybridCache` 分别包装 Foyer 的 `Cache` 与 `HybridCache`，并补上命中计数、延迟直方图与持久缓存的专用写盘接口。以下把 `CacheConfig` 的分派、`FoyerCacheConfig` 的参数语义与两类包装器的行为边界分开说明。

## 机制是什么

### 配置是一个四选一枚举

`CacheConfig` 带 `#[derive(Default)]` 且 `Nop` 标了 `#[default]`，因此 `CacheConfig::default()` 是空实现。四个变体各带不同载荷：`Nop` 无数据；`Unbounded(UnboundedCacheConfig)` 为无淘汰的内存表；`Memory(FoyerCacheConfig)` 与 `Disk(FoyerCacheConfig)` 共用同一个 Foyer 配置结构。源码中 `Memory` 声明了 `alias = "lru"`、`"lfu"`、`"weighted_lru"` 三个别名，它们都映射到同一个 Foyer 内存缓存，不选择不同淘汰算法。`Disk` 档才是带磁盘的 `FoyerHybridCache`。这纠正了“Foyer Cache 以 CacheConfig 统一内存与磁盘缓存，热点段与清单的读取先查缓存”的粗略印象：配置确实统一在一个枚举里，但哪些组件实际用哪种档位、缓存哪些键，由各组件自行决定，并不存在一个横跨全系统的统一缓存层。

### 三个工厂函数、两条 trait 边界

`from_config` 构造 `Box<dyn Cache<K, V>>`：`Memory` 调 `FoyerCacheConfig::build_memory`，`Disk` 直接返回 `CacheError::InvalidCacheConfig`。`from_config_with_event_listener` 进一步只接受 `Memory`，其它三档都报错。真正支持磁盘的是 `from_config_persistent`：返回 `Box<dyn PersistentCache<K, V>>`，`Disk` 变体调 `build_hybrid`，`Memory` 变体调 `build_memory_persistent`。两条 trait 的差别在约束：`PersistentCache` 额外要求键实现 `StorageKey`、值实现 `StorageValue`，并新增 `insert_to_disk` 与 `close`。普通 `Cache` 方法包括 `insert`、`get`、`remove`、`clear`、`obtain` 和 `may_contain`；`obtain` 把所有权交出去，让 Foyer 有机会把条目提升到高优先级层，而 `get` 只借用键。

<figure class="wiki-viz" data-viz="chroma-foyer-arch-layers" data-kind="arch-layers" data-title="Foyer 所在层次：配置枚举、构建器、包装器与底层存储"></figure>

### FoyerCacheConfig 字段的真实分工

`FoyerCacheConfig` 大约有二十个字段，但在两条构建路径里起作用的只是其中一部分。`FoyerPlainCache::memory` 只读 `capacity`、`name`、`shards`，再用 `v.weight()` 作为加权函数。`capacity` 默认 1048576，是加权单位；`shards` 默认 64。`eviction`、`mem`、`disk`、`dir` 以及各种 `trace_*` 字段在内存路径完全未被读取，因此 `Memory` 档配置一个 `eviction: "fifo"` 不会报错，也不会改变策略。

### 混合缓存构建器的关键参数

`FoyerHybridCache::hybrid` 才读取完整配置。内存层用 `config.mem`（默认 1024），与 `capacity` 无关；磁盘容量用 `config.disk * MIB`（默认 1024 MiB），单文件大小用 `config.file_size * MIB`（默认 64 MiB）。`dir` 是必填项，缺省直接返回 `missing dir` 错误。`admission_rate_limit` 非零时叠加写入限流 `Throttle`，决定新条目进入磁盘缓存的速率。`deterministic_hashing` 为真时使用固定种子，测试 `test_foyer_hybrid_cache_can_recover` 证明：关掉它后重启恢复读不到原条目。`recover_mode` 固定为 `RecoverMode::Strict`。

### 淘汰策略只在混合路径生效

`eviction` 字段的匹配覆盖 `lru`、`lfu`、`fifo`、`s3fifo` 四个取值，其它值返回带 `eviction:` 前缀的错误。`invalid_ratio` 默认 0.8 与 `FifoPicker` 一起组成混合缓存的回收选择器。`flushers`、`reclaimers`、`recover_concurrency`、`buffer_pool`、`flush`、`shards` 都进入 `LargeEngineOptions` 与设备选项。因此说“`foyer.rs` 的淘汰策略决定缓存行为”只对混合缓存成立，且策略名称直接对应 Foyer 提供的配置结构。

### 命中计数与计时埋在包装器里

两种包装器各自持有一组 OpenTelemetry 计数器与直方图：`cache_hit`、`cache_miss`、`get_latency`、`obtain_latency`、`insert_latency`、`remove_latency`、`clear_latency`，混合缓存另有 `insert_to_disk_latency`。`get` 与 `obtain` 之后按 `Option` 是否为 `Some` 记命中或未命中，`remove` 不额外检查存在性；因此删除一个不存在的键不会计入 `cache_miss`，直写路径也只记录耗时、不改变命中与未命中计数。`FoyerHybridCache::may_contain` 同样没有额外的命中计数。

`Unbounded` 档的 `UnboundedCacheConfig` 没有任何字段，`Nop` 档不带载荷；需要禁用某个组件的缓存时写 `nop`，在测试里需要无淘汰表时则用 `new_cache_for_test` 或 `new_non_persistent_cache_for_test` 直接构造 `UnboundedCache`，绕过配置枚举。

`FoyerCacheConfig` 的 `Default` 实现把 `dir` 置为 `None`，所以直接对默认值调用 `build_hybrid` 会返回 `missing dir` 错误；测试里每次构建混合缓存都会显式给出 `dir: Some(dir.clone())`。`Default` 也把 `flush` 置为 false、`deterministic_hashing` 置为 true、`eviction` 置为 `"lru"`，与 CLI 参数 `#[arg]` 的默认值保持一致。配置文件反序列化时每个字段都带 `#[serde(default = ...)]`，因此老配置缺少新字段也能补上默认值。

`FoyerCacheConfig` 同时派生 `Parser`，所以同一个结构体既能作为 clap 的命令行参数解析，也能作为 serde 的配置片段；`Disk` 与 `Memory` 两个变体持有的是同一类型，仅靠字段本身无法区分档位，档位由枚举变体决定。`from_config` 里的 `Memory` 分支只构建内存缓存，因此 `CacheConfig::Disk` 一旦走到非持久工厂就会明确报错，而不是悄悄退化；`from_config_with_event_listener` 也只接受 `Memory` 分支，混用其它档位会得到 `InvalidCacheConfig`。这两处报错信息里分别写了方法名和传入的变体名，调用方可以据此定位是哪个组件错配了工厂函数。`FoyerPlainCache` 的 `get` 直接调用同步的 `self.cache.get(key)`；`FoyerHybridCache` 的 `get` 则是异步的 `self.cache.get(key).await`，因为可能需要从磁盘读或等待并发加载。

### 直写磁盘与关闭语义

`PersistentCache::insert_to_disk` 的默认实现回退到普通的 `insert`，`FoyerPlainCache` 没有改写它。只有 `FoyerHybridCache` 把它实现为 `self.cache.storage_writer(key).insert(value)`，注释说明这是为了预取暂不立即需要的数据，避免污染内存层。`close` 同样只有混合缓存覆写，它把 Foyer 的关闭错误映射成 `CacheError::DiskError`；构建器 `with_flush_on_close(true)` 且写入策略为 `WriteOnEviction`，所以 `close` 之前内存里的条目会被刷到磁盘。测试 `test_writing_only_to_disk_works` 与 `test_inserted_key_immediately_available` 分别验证只写磁盘后能读到、普通写入后立即可读。

### 加权单位不等于字节

内存层和磁盘层使用的权重都来自 `Weighted::weight`。不同类型的实现差别很大：`Block::weight` 是 `ceil(size / 1 MiB).max(1)`，一个 10 KiB 的块与一个恰好 1 MiB 的块权重都为 1；`CachedBytes::weight` 直接返回字节长度。因此同一个 `capacity=1048576` 对块缓存与对清单缓存意味着完全不同的实际内存量。`FoyerCacheConfig` 里的 `disk`、`file_size`、`buffer_pool` 以 MiB 为单位，而 `capacity`、`mem` 的注释写的是加权单位，读者不能把两者混用。

## 数据结构长什么样

`CacheConfig` 是一个 serde 枚举，四个变体共享一个名字空间：

| 变体 | 载荷 | `from_config` 结果 | `from_config_persistent` 结果 |
|---|---|---|---|
| `Nop`（默认） | 无 | `NopCache`，所有读返回空 | 同左 |
| `Unbounded` | `UnboundedCacheConfig` | `UnboundedCache` 内存表 | 同左 |
| `Memory` | `FoyerCacheConfig` | `FoyerPlainCache` | `FoyerPlainCache`（也满足 `PersistentCache`） |
| `Disk` | `FoyerCacheConfig` | 错误 `InvalidCacheConfig` | `FoyerHybridCache` |

`FoyerPlainCache` 与 `FoyerHybridCache` 都是 `Clone`，内部字段分别为 `foyer::Cache` 与 `foyer::HybridCache`，外加一组指标与 `hostname` 标签。`CacheError` 有两个变体：`InvalidCacheConfig(String)` 映射到 `ErrorCodes::InvalidArgument`，`DiskError(anyhow::Error)` 映射到 `ErrorCodes::Unavailable`。混合缓存的 `get`、`obtain`、`clear`、`close` 会把 Foyer 错误转换成 `CacheError::DiskError`。`FoyerCacheConfig` 在混合缓存构建时由 `DirectFsDeviceOptions` 转成设备选项，但结构体本身只保存原始数值：`disk`、`file_size`、`buffer_pool` 以 MiB 为单位，`admission_rate_limit` 以 MiB/s 为单位，其余容量字段是加权单位或计数。

`FoyerCacheConfig` 里真正影响混合路径的数值：`mem`（默认 1024）、`disk`（默认 1024，单位 MiB）、`file_size`（默认 64 MiB）、`flushers`（4）、`reclaimers`（2）、`recover_concurrency`（16）、`buffer_pool`（256 MiB）、`shards`（64）、`invalid_ratio`（0.8）、`admission_rate_limit`（100 MiB/s）、`flush`（false）、`deterministic_hashing`（true）、`eviction`（"lru"）。`dir` 为 `Option<String>` 默认 `None`，混合缓存缺少它时报错。

`CacheConfig` 通过 serde 的 `rename` 在配置文件里写成小写字符串，四种形态各自携带的载荷不同：

| 配置写法 | 变体 | `from_config` | `from_config_persistent` | 内存与磁盘行为 |
|---|---|---|---|---|
| `nop` | `Nop` | `NopCache` | `NopCache` | 读恒为空，写为空操作 |
| `unbounded` | `Unbounded` | `UnboundedCache` | `UnboundedCache` | 无淘汰容量上限，适合测试 |
| `memory`（别名 `lru`/`lfu`/`weighted_lru`） | `Memory` | `FoyerPlainCache` | `FoyerPlainCache` | 仅内存 |
| `disk` | `Disk` | 错误 `InvalidCacheConfig` | `FoyerHybridCache` | 内存加本地磁盘 |

`UnboundedCacheConfig` 是空结构体 `UnboundedCacheConfig {}`，所以配置文件里写 `unbounded` 即可不附加任何字段。`NopCache` 是单元结构体，所有 trait 方法都直接返回空结果或成功。持久化路径中 `Memory` 之所以也能返回满足 `PersistentCache` 的类型，是因为 `FoyerPlainCache` 为它的键值类型实现了两个 trait；对 `Memory` 档调用 `from_config` 得到的是 `Box<dyn Cache<..>>`，不需要 `StorageKey`/`StorageValue` 约束，而调用 `from_config_persistent` 需要这些额外约束，两者在类型层面就能区分开。

把这些字段按用途分组，可以看清一个配置结构为何承担两套语义。容量组里，`capacity` 默认 1048576，决定内存缓存的加权上限；`mem` 默认 1024 只在混合缓存中作为内存层大小；`disk` 与 `file_size` 以 MiB 计，分别控制磁盘总容量和单个文件大小；`buffer_pool` 默认 256 MiB，注释提醒它至少要能容纳单个最大条目的体积乘以 `flushers`。并发组里，`flushers` 默认 4、`reclaimers` 默认 2、`recover_concurrency` 默认 16，分别对应刷写器、回收器与恢复时的并发度；`shards` 默认 64，同时分片内存缓存与磁盘缓存索引。策略组里，`eviction` 取 `lru`、`lfu`、`fifo`、`s3fifo` 之一，缺省为 `lru`；`invalid_ratio` 默认 0.8，与 `FifoPicker` 一同交给 `LargeEngineOptions`；`admission_rate_limit` 默认 100，单位 MiB/s，为 0 时不挂限流器。可靠性组里，`flush` 默认 false，对应 `with_flush(...)`；`deterministic_hashing` 默认 true，决定哈希种子是否固定。诊断组里的五个 `trace_*_us` 默认均为 100000 微秒，只在编译开启 `mtrace` 特性时随追踪选项生效。内存层构建器只读 `capacity`、`name`、`shards` 三个字段，因此策略组与可靠性组对纯内存路径不起作用。

## 怎么实现的

`FoyerPlainCache::memory` 用 `foyer::CacheBuilder::new(config.capacity)`，链上名字、分片数和加权闭包后调用 `build()`，再向全局 meter 注册指标。`FoyerHybridCache::hybrid` 则要处理更多分支：`eviction` 的四个字符串匹配、`deterministic_hashing` 决定使用固定种子还是随机种子、是否带 `dir`、是否附限流、`LargeEngineOptions` 里放回收选择器。构建完成后调用 `cache.enable_tracing()` 并更新追踪选项。`from_config` 和 `from_config_persistent` 本身很短，只是按变体分派，所以配置分支与构建逻辑集中在 `foyer.rs`。

构建时机也值得注意：包装器并不会在第一次读时懒初始化，`hybrid` 与 `memory` 都在 `await` 构建过程中申请指标、装配分片并注册到全局 meter。`FoyerHybridCache::hybrid` 在 `builder.build().await` 成功后还会调用 `enable_tracing()` 并更新追踪选项，之后才返回可用实例。如果构建失败，例如 `eviction` 写了不认识的值或缺少 `dir`，错误在启动阶段就暴露出来，而不是等到第一次读写才失败。这种“构建即校验”的风格使 `CacheConfig` 既能通过 serde 从配置文件反序列化，也能在反序列化之后由构建器发现语义错误；但它只对混合路径严格，纯内存路径会忽略不相关的字段而不报错。

源码还给出了内存缓存的行为保证测试：`test_foyer_memory_cache_can_close_file_descriptor` 把一万个 `Arc<File>` 放进容量 54 的缓存并消费淘汰事件，证明条目被淘汰后其克隆的 `Arc` 会被释放、文件描述符随之关闭。这说明包装器不需要自己维护淘汰回调，Foyer 的内存层淘汰策略会调用事件监听器，监听器把被淘汰的键值发送到通道。这个测试也说明 `capacity` 是加权容量而非条目数：每个文件句柄权重为 1，容量 54 时同时保留的条目远少于一万个。

## 一次操作里数据怎么变

以混合缓存的读为例：调用方调用 `get(key)`，包装器启动 `Stopwatch`，若命中内存层，Foyer 返回条目、包装器克隆值并累加 `cache_hit`；若内存未命中，Foyer 可能去磁盘层查，磁盘命中也会被包装器计为命中，因为计数只区分返回 `Some` 与否。`obtain(key)` 走同样的计数逻辑，但把键所有权交给 Foyer 以便提升层级。`insert_to_disk(key, value)` 跳过内存层，直接交给 `storage_writer`；随后普通 `get` 能否立即看到它取决于 Foyer 的写入与可见性，而不是包装器缓存了一份副本。写路径与读路径都不会主动访问对象存储：`FoyerHybridCache` 的底层是 Foyer 的磁盘引擎，对象存储仍在调用它的组件之外。

写路径的完整步骤是调用方通过 `Arc<dyn PersistentCache<..>>` 调用 `insert(key, value)`，包装器先记录延迟直方图并开启计时，再调用 Foyer 的 `HybridCache::insert`；这是同步式的调用，条目的落盘时机由构建器中设置的 `WriteOnEviction` 策略和 `flush` 开关控制。若调用方希望对暂不需要的数据只写磁盘，可以改调 `insert_to_disk`，包装器会调用 `storage_writer(key).insert(value)` 直接进入存储层而跳过内存层，并记录 `insert_to_disk_latency`。关闭阶段，`close` 把 Foyer 的关闭错误映射为 `CacheError::DiskError`，测试里先 `close` 再重建缓存后仍能读到数据，证明关闭时的刷写是真实发生的。

一次读取中真正需要读者记住的是：命中计数只区分 `Some` 与 `None`，并不区分来自内存层还是磁盘层，因此 `cache_hit` 升高不一定意味着内存命中；延迟直方图则按方法分别记录 `get_latency`、`obtain_latency` 与磁盘直写延迟。这些指标统一加在包装器外层，每次调用都从全局 meter 读取并附加 `hostname` 标签，所以同一进程内多个缓存实例会共享同一组指标名，只能靠实例名称 `name` 在 Foyer 自身的追踪里区分。

`FoyerPlainCache` 的读路径更短：`get` 直接调用同步的 `Cache::get`，命中时克隆 `v.value()`，`obtain` 在内存路径里退化为先 `get(&key)` 再克隆，同样记录 `obtain_latency` 与命中计数。`clear` 同步清空后返回成功，`insert` 与 `remove` 也同步完成。整个包装器没有内部锁、没有后台任务，也没有缓存穿透合并：多个并发请求对同一个缺失键同时调用 `get`，会各自向底层发起取数。这一点与上一页仓库里 `AdmissionControlledS3Storage` 的 in-flight 合并不同，后者才专门处理并发同键读取。

<figure class="wiki-viz" data-viz="chroma-foyer-sequence" data-kind="sequence-diagram" data-title="一次混合缓存读取与直写磁盘的时序"></figure>

## 关键取舍

内存路径刻意保持简单：只有容量、名字、分片与加权函数，没有淘汰策略配置，也没有磁盘选项。这让组件用 `CacheConfig::Memory` 时几乎不可能配置失败。代价是同一个 `FoyerCacheConfig` 结构在不同档位下语义不一致，`eviction` 与 `mem` 这样的字段在内存档被静默忽略，没有校验告警。混合路径把错误都归到 `InvalidCacheConfig`，包括构建器失败和磁盘相关错误，调用方从错误消息前缀区分原因。

`insert_to_disk` 作为默认回退的 trait 方法，保证只实现内存的缓存仍能满足 `PersistentCache`，但调用它不会产生持久化；如果需要真正的磁盘层，调用方必须用 `Disk` 变体构建并确认得到的是 `FoyerHybridCache`。`CacheError::DiskError` 同时覆盖读磁盘和关闭失败，状态码总是 `Unavailable`，没有区分可恢复的 I/O 问题与配置问题。

混合缓存的恢复与一致性也作出了取舍：`with_recover_mode(RecoverMode::Strict)` 意味着启动时会严格检查磁盘上的已有缓存文件，损坏或哈希不一致的条目不会被当作有效数据返回，代价是恢复时间随磁盘缓存规模增加，`recover_concurrency` 只能并行度而不能跳过检查。`deterministic_hashing` 默认为真，所以同一个目录在不同进程重启后可以再次命中磁盘条目；关闭它会提高哈希的随机性，但测试已经证明恢复后读不到旧条目，因此需要持久化的场景不能随手关闭。`with_flush_on_close(true)` 与 `WriteOnEviction` 组合保证了正常关闭前把仅存于内存的条目写入磁盘，但进程被强制终止时这些条目会丢失，缓存文件不是可靠的持久化数据库。

对象边界上，`may_contain` 直接委托给 Foyer 的 `contains`，trait 注释已经说明它可能返回假阳性；需要准确结果时应当调用 `get`。`get` 与 `obtain` 返回的是值的克隆，若值本身很大（例如大块字节），克隆成本会计入调用方；`obtain` 额外要求把键所有权交出，能在 Foyer 内提升条目的优先级，但对调用方来说不如借用式 `get` 方便。

## 边界与常见误解

清单里说“热点段与清单的读取先查缓存”，需要按组件分开看：块存储的块缓存与稀疏索引缓存、日志服务的 `PersistentSnapshotCache` 都通过 `chroma_cache` 构建，但是否启用取决于各自的配置，`CacheConfig::default()` 是 `Nop`，即默认不缓存。日志服务的 `CachedBytes::weight` 按实际字节计数，块按 MiB 向上取整计权，二者不能用同一个容量数字类推。`Memory` 档的别名 `weighted_lru` 并不等价于 `Disk` 档的 `eviction` 选择器；内存路径也没有根据 `lru`/`lfu` 名称切换策略。`Unbounded` 不淘汰，长期运行可能无限增长，不应被当作默认选择。

“缓存”这个词在 Chroma 里有不止一个所指：WAL3 快照缓存偏重版本与游标的语义，Foyer 缓存层只是对字节块的通用存储，前者并不通过后者工作。日志服务给清单与 ETag 生成的字符串键形如 `{collection_id}::MANIFEST/ETAG`，但它同样把读到的条目先当作缓存中的快照来用，判断是否过期需要调用方核对底层存储。`CacheConfig::Disk` 里的 Foyer 磁盘缓存同样是本地磁盘，不是 S3 或其他对象存储；它不会跨节点共享，各自的缓存文件互相独立。Foyer 缓存也不会主动失效某个键对应的旧值，删除旧数据或更新清单后，旧缓存是否还保留取决于显式的 `remove`、`clear` 或淘汰策略。

另一个常见误解是把 `FoyerHybridCache` 理解为内存加磁盘的两级一致性存储。它是典型的“内存优先、磁盘兜底”缓存：条目进入内存层后，何时落盘由 `WriteOnEviction` 策略决定；`insert_to_disk` 只写磁盘、不写内存。因此一次普通 `insert` 之后立即读，通常走内存层；而仅写磁盘之后能否马上读到，取决于磁盘引擎的可见性，需要调用方等待或验证，不能假设包装器会维护一份可读视图。包装器也不提供跨组件的锁，多个调用者对同一个键并发 `insert` 与 `remove` 的行为由 Foyer 层决定，不在此处加序。

从量级上看，混合缓存的磁盘容量以 MiB 配置，默认 1024 MiB 即 1 GiB，单文件 64 MiB；而纯内存缓存的 `capacity` 默认 1048576 加权单位，若类型是 `Block` 这类按 MiB 向上取整的对象，相当于约 1048576 个 1 MiB 块的能力，若类型是 `CachedBytes` 这类按字节计权，则等于 1 MiB 内存。`FoyerPlainCache` 与 `FoyerHybridCache` 的内存层用 `v.weight()` 作为同一把尺子，但不同值类型的尺子不同，跨组件比较容量数字没有意义。

- **默认不缓存**：`CacheConfig::default()` 是 `Nop`；块缓存、清单缓存是否生效取决于各组件传入的配置。
- **本地缓存不是对象存储**：`Disk` 档只写本机 `dir` 下的文件，不跨节点共享，也不主动失效旧值。
- **内存档忽略策略参数**：`Memory` 路径不读取 `eviction`、`mem`、`disk`、`dir` 与 `trace_*` 字段，配置了也不报错。

## 源码落点

- `rust/cache/src/lib.rs`：`CacheConfig` 枚举、`Cache` 与 `PersistentCache` trait、`Weighted`、`from_config`、`from_config_persistent`、`from_config_with_event_listener`、`CacheError`。
- `rust/cache/src/foyer.rs`：`FoyerCacheConfig` 及其默认值、`FoyerHybridCache::hybrid`、`FoyerPlainCache::memory`、包装器实现与测试。
- `rust/cache/src/nop.rs`、`rust/cache/src/unbounded.rs`：空实现与无界内存表。
- `rust/blockstore/src/arrow/block/types.rs`：`Block::weight` 的 MiB 向上取整计权。
- `rust/log-service/src/lib.rs`：`CachedBytes::weight` 按字节计权、`PersistentSnapshotCache` 与 `from_config_persistent` 调用处。
- `rust/blockstore/src/arrow/provider.rs`：块缓存与稀疏索引缓存经 `from_config_persistent` 构建。

## 参考

- [Foyer 官方项目](https://github.com/foyer-rs/foyer)：本仓依赖 `foyer = "0.17.3"`，启用 `tracing` 与 `serde` 特性。
- [Chroma 数据模型与写入语义文档](https://docs.trychroma.com/docs/overview/introduction)：帮助区分本地缓存与持久化权威数据的边界。

## 与主核 / AI 的关系

Foyer 缓存层不是向量检索算法的一部分，而是若干 Rust 存储组件共享的本地缓存设施。向量索引的块读取、日志服务的快照清单读取都可能走它，但缓存命中与否不改变持久化数据的正确性；在需要强一致读的新写入场景，调用方不能依赖缓存返回最新内容。对 AI 含义上，它影响的是查询与合拢时的尾延迟，不参与嵌入计算。
