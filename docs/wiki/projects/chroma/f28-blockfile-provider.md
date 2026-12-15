---
project: chroma
feature: blockfile-provider
title: BlockfileProvider 读取提供者：本地与远程读取的统一入口
page_type: feature
schema_version: 2
refs:
  - path: rust/blockstore/src/provider.rs
    symbols: [BlockfileProvider, ReadKey, ReadValue, storage, new_memory, new_arrow, read, write, clear, prefetch, close]
  - path: rust/blockstore/src/config.rs
    symbols: [BlockfileProviderConfig, Arrow, Memory]
  - path: rust/blockstore/src/arrow/provider.rs
    symbols: [ArrowBlockfileProvider, BlockfileReaderOptions, ArrowBlockfileProviderError, read, write, prefetch, clear, close]
  - path: rust/blockstore/src/memory/provider.rs
    symbols: [MemoryBlockfileProvider, StorageManager, read, write, clear]
  - path: rust/blockstore/src/types/reader.rs
    symbols: [BlockfileReader, MemoryBlockfileReader, ArrowBlockfileReader, get, get_prefix, get_range, load_data_for_keys, rank]
  - path: rust/blockstore/src/types/writer.rs
    symbols: [BlockfileWriter, commit, set, delete, id]
  - path: rust/blockstore/src/lib.rs
    symbols: [test_arrow_blockfile_provider]
---

# BlockfileProvider 读取提供者：本地与远程读取的统一入口

## 先讲个场景

同一个查询算子，在本地开发机上跑时希望 blockfile 存在进程内存的 HashMap 里——读写快、零 IO、不用起对象存储；部署到集群里时，又希望同一份查询代码不打任何补丁就能读 S3 上的 Arrow blockfile。如果上层代码直接持有「本地文件读取器」或「S3 客户端」，这两套部署就得维护两份查询实现，任何一处逻辑改动都要同步两遍。

Chroma 的做法是在上层与存储之间插一层 `BlockfileProvider`。它是一个枚举，只有两个变体：`HashMapBlockfileProvider(MemoryBlockfileProvider)` 与 `ArrowBlockfileProvider(ArrowBlockfileProvider)`。上层拿到的永远是同一个 `BlockfileProvider` 类型，调 `read(options)` 得到一个 `BlockfileReader`，调 `write(options)` 得到一个 `BlockfileWriter`；至于 reader/writer 内部是 HashMap 还是 Arrow 块，由 provider 自己在枚举分支里分派。查询代码因此完全不感知「本地还是远程」——这是这一层存在的全部理由。

这一页讲清楚三件事：`BlockfileProvider` 的两个变体各自封装了什么；`read`/`write`/`prefetch`/`clear`/`close` 五个方法如何在枚举分支里把「统一调用」翻译成两种截然不同的实现；以及 `BlockfileReader` / `BlockfileWriter` 这对下游枚举如何把差异再收敛一层，让上层连「读到的是哪种 reader」都不用关心。最后解释配置如何决定 provider 走哪条路，以及哪些能力只在 Arrow 变体上有——统一的是调用形状，不是能力集合。

<figure class="wiki-viz" data-viz="chroma-bp-state" data-kind="state-diff" data-title="同一段查询代码在 Memory 与 Arrow 两种 provider 下逐字节的调用差异"></figure>

## 一句话职责

`BlockfileProvider` 是一个二变体枚举，用 `new_memory` / `new_arrow` / `Configurable::try_from_config` 构造，把 `read`、`write`、`clear`、`prefetch`、`close` 统一成同一组方法签名；方法内部按变体分派到 `MemoryBlockfileProvider` 或 `ArrowBlockfileProvider`，产出的 `BlockfileReader` / `BlockfileWriter` 同样是枚举，上层因此不感知底层是进程内 HashMap 还是对象存储上的 Arrow 块。

## 机制是什么

### 枚举分派：统一的是签名，不是能力

`BlockfileProvider` 的声明只有两行：`#[derive(Clone)]` 与 `#[allow(clippy::large_enum_variant)]`。两个变体分别是 `HashMapBlockfileProvider(MemoryBlockfileProvider)` 与 `ArrowBlockfileProvider(ArrowBlockfileProvider)`。`Debug` 实现特意不打印内部字段——它只写出变体名，避免把 may contain sensitive 的存储配置漏进日志。`storage()` 方法则返回 `Option<Arc<Storage>>`：Arrow 变体给出 `provider.storage().clone()`，Memory 变体给出 `None`——`Option` 本身就是「这个 provider 有没有对象存储」的显式表达。

分派模式在五个方法里完全一致：`match self { HashMapBlockfileProvider(p) => ..., ArrowBlockfileProvider(p) => ... }`。差别只在返回值形态：`read` 与 `write` 两边返回同样的枚举类型，调用方完全不用 match；`storage()` 返回 `Option`；`prefetch` 在 Memory 变体上是 `unimplemented!()`；`close` 在 Memory 变体上是 `Ok(())`（无事可做）。所以这一层统一的严格说是**调用形状与返回类型**，而非全部能力——Memory 变体刻意只支持测试所需的最小子集。

### 两个 trait 把泛型约束收成名字

`ReadKey<'a>` 是一个空 trait，但它的 supertrait 列表很长：`Key + Into<KeyWrapper> + TryFrom<&'a KeyWrapper, Error = InvalidKeyConversion> + ArrowReadableKey<'a> + Sync + 'a`。`ReadValue<'a>` 则是 `Value + Readable<'a> + ArrowReadableValue<'a> + Sync + 'a`。两个 blanket impl 让所有满足约束的类型自动实现它们。

这样 `BlockfileProvider::read` 的签名就能写成 `read<'new, K: ReadKey<'new>, V: ReadValue<'new>>(...)`，而不用在方法上重复堆六七条 bound。更重要的是，这套约束同时被 Memory 与 Arrow 两条路径接受——`MemoryBlockfileReader::open` 需要 `TryFrom<&KeyWrapper>`，Arrow 路径需要 `ArrowReadableKey`，两者取交集才构成 provider 层的公共契约。**统一入口的边界，本质上是两条实现路径约束的交集**。

### BlockfileReader 枚举把差异再藏一层

`BlockfileReader<'me, K, V>` 有两个变体：`MemoryBlockfileReader(MemoryBlockfileReader<K,V>)` 与 `ArrowBlockfileReader(ArrowBlockfileReader<'me,K,V>)`。它的每个方法都做一次 `match`：`get` 对内存 reader 同步返回、对 Arrow reader `.await`；`contains`、`get_prefix`、`count`、`get_range_stream`、`get_range`、`id`、`rank` 都一样。`load_data_for_keys` 与 `load_blocks_for_prefixes` 在内存侧是空操作，Arrow 侧才真正预取块。

这里有一个容易误读的地方：`get` 的签名是 `async fn`，所以即便内存侧是同步的，调用方也统一写 `.await`。**统一入口连「要不要 await」都替调用方抹平了**——这对写算子图的开发者很重要，因为他们不想在「本地跑」与「集群跑」之间切换调用写法。

### BlockfileWriter 枚举：commit 收敛到两种 flusher

`BlockfileWriter` 有三个变体（比 reader 多一个）：`MemoryBlockfileWriter`、`ArrowOrderedBlockfileWriter`、`ArrowUnorderedBlockfileWriter`。`set` 与 `delete` 都按变体分派；`commit` 则把两个 Arrow 变体统一包成 `BlockfileFlusher::ArrowBlockfileFlusher`，内存变体包成 `MemoryBlockfileFlusher`。也就是说，有序/无序 writer 的差异在写的时候暴露在枚举里，但封段之后统一成同一种 flusher——上层 compactor 拿到 flusher 后不再区分写入模式。

`get_owned` 是个例外：它只在 `ArrowUnorderedBlockfileWriter` 上有实现，内存与有序变体都是 `todo!()`。这是「统一入口不等于全能力」的又一处证据——看到方法存在不代表所有变体都实现了。

### 配置如何决定走哪条路

`BlockfileProviderConfig` 是二层枚举：`Arrow(Box<ArrowBlockfileProviderConfig>)` 与 `Memory`，两者都有 serde alias（`"arrow"` / `"memory"`），默认实现返回 `Arrow(Box::default())`。`Configurable<(BlockfileProviderConfig, Storage)>::try_from_config` 按配置分派：Arrow 分支把配置与 `Storage` 包成元组交给 `ArrowBlockfileProvider::try_from_config`，再包回 `BlockfileProvider::ArrowBlockfileProvider`；Memory 分支直接 `MemoryBlockfileProvider::new()`，连 `Storage` 都不用。

注意 provider 层本身不读配置文件——它只接收 `(config, storage)` 元组。谁把 YAML 解析成这个元组是 worker/server 层的事；provider 只负责「给定配置与存储，造出正确的变体」。这条边界让 provider 能被单独测试：`test_arrow_blockfile_provider(max_block_size_bytes)` 用 `test_storage()` 与 `new_cache_for_test()` 造一个临时存储加两个测试缓存，返回一个 `(TempDir, BlockfileProvider)`，调用方拿着 `TempDir` 保证生命周期。

<figure class="wiki-viz" data-viz="chroma-bp-collection" data-kind="collection-state" data-title="BlockfileProvider 枚举此刻装着的变体与其持有的字段"></figure>

## 数据结构长什么样

### 两个变体的内部字段

`MemoryBlockfileProvider` 只有一个字段：`storage_manager: StorageManager`。注释写明它「在本地记录 blockfiles」，且「不打算用于生产」。它的 `read` 从 `StorageManager` 里按 UUID 开一个 `MemoryBlockfileReader`，`write` 造一个 `MemoryBlockfileWriter`，`clear` 清空 manager。整个实现不到七十行。

`ArrowBlockfileProvider` 也只有两个字段：`block_manager: BlockManager` 与 `root_manager: RootManager`。前者持有 `block_cache`、`storage`、默认块大小、指标与并发上限；后者持有 `root_cache`、`storage`、以及做 8 小时 TTL 去重的 `prefetched_roots`。两个 manager 都从 `new(storage, max_block_size_bytes, block_cache, root_cache, num_concurrent_block_flushes, max_concurrent_block_loads)` 的参数构造出来——provider 本身不创建缓存，它只是把外部注入的缓存交给 manager。

### BlockfileReaderOptions：read 的统一参数

`ArrowBlockfileProvider::read` 接收的是 `BlockfileReaderOptions`，它有两个字段：`id: Uuid` 与 `prefix_path: String`，并有 `new(id, prefix_path)` 与 `id()` 访问器。provider 层的 `BlockfileProvider::read` 也接收同一个类型：Memory 分支只取 `options.id()`（UUID 足够定位内存里的 blockfile），Arrow 分支把整个 options 转发给 `ArrowBlockfileProvider::read`（它还需要 prefix_path 拼对象存储键）。

一个类型同时服务两种实现，靠的是「参数交集」：UUID 两边都要，prefix_path 只有 Arrow 用。这与 `ReadKey`/`ReadValue` 的设计思路一致——公共层取各实现需求的最小超集。

### 五个方法的分派表

| 方法 | Memory 变体 | Arrow 变体 | 统一点 |
|---|---|---|---|
| `storage()` | `None` | `Some(block_manager.storage().clone())` | 返回 `Option<Arc<Storage>>` |
| `read(options)` | `MemoryBlockfileReader::open(id)` | root_manager 取 root + 包 reader | 都返回 `BlockfileReader` 枚举 |
| `write(options)` | `MemoryBlockfileWriter::new` | 按 ordering 选有序/无序 writer | 都返回 `BlockfileWriter` 枚举 |
| `clear()` | `storage_manager.clear()` | 清 block/root 缓存与 prefetched_roots | 都返回 `Result<(), Box<dyn ChromaError>>` |
| `prefetch(id, prefix)` | `unimplemented!()` | TTL 去重 + 只写磁盘缓存 | 签名相同，能力不同 |
| `close()` | `Ok(())` | 关闭两个 manager 的缓存 | 都返回同样的 Result |

表里唯一「不对称但签名相同」的是 `prefetch`：Memory 侧 `unimplemented!()` 会在运行期 panic。调用方若不确定 provider 类型，不能无条件调 prefetch——但 `Segment` 层用 `prefetch_supported` 之类的元数据提前判断（见 segment 类型页），把这件事变成部署期约定而非运行期惊喜。

### Configurable 的输入元组

`try_from_config` 接收 `&(BlockfileProviderConfig, Storage)` 与 `&Registry`。它先解构成 `(blockfile_config, storage)`，再 match：Arrow 分支 clone 配置与 storage 包成新元组传给 `ArrowBlockfileProvider::try_from_config`，Memory 分支忽略 storage。返回结果用 `BlockfileProvider::ArrowBlockfileProvider(...)` 或 `...HashMapBlockfileProvider(...)` 包好。

`ArrowBlockfileProvider::try_from_config` 自身还会调 `ArrowBlockfileProviderConfig` / `BlockManagerConfig::validate`（`max_block_size_bytes != 0 && num_concurrent_block_flushes != 0`），校验失败返回 `ArrowBlockfileProviderError::ConfigValidationError`。所以配置的合法性检查在 Arrow provider 内部完成，外层 `BlockfileProvider` 只做转发。

再往下一层看配置的实际形状：`ArrowBlockfileProviderConfig` 只有两个字段——`block_manager_config: BlockManagerConfig` 与 `root_manager_config: RootManagerConfig`，后者带 serde alias `sparse_index_manager_config` 以兼容旧配置名。`BlockManagerConfig` 管 `max_block_size_bytes`（默认 16 KiB）、`block_cache_config`、`num_concurrent_block_flushes`（默认 40）与 `max_concurrent_block_loads`（默认 0，表示无界）；`RootManagerConfig` 只有一个 `root_cache_config`。两个缓存配置的默认值都是 `CacheConfig::Memory(FoyerCacheConfig{capacity:1000,..})`。这组默认值解释了为什么一套 provider 能在开发机与集群上用同一份配置跑起来：默认缓存容量与块大小是保守值，部署时只需替换 storage 与 cache 配置，不必改上层代码。

### StorageManager：内存变体的两阶段账本

`MemoryBlockfileProvider` 唯一的字段 `storage_manager` 并不是一个简单的 map。`StorageManager` 持有 `read_cache: Arc<RwLock<HashMap<Uuid, Storage>>>` 与 `write_cache: Arc<RwLock<HashMap<Uuid, StorageBuilder>>>` 两张表：`create()` 造一个带新 UUID 的 `StorageBuilder` 放进 write_cache，写入期间所有 set/delete 都改 builder；`commit(id)` 把 builder 从 write_cache 中移除，把里面按值类型分开的 BTreeMap 槽位（bool/string/u32/f32/roaring bitmap/uint32 array/data record id/embedding）转成只读 `Storage`，再插入 read_cache。reader 只查 read_cache，writer 只碰 write_cache——**这正好解释了内存变体为什么不需要 fork、不需要版本 root：两个阶段用两张表就隔开了读写可见性**。

这个细节也让 `BlockfileProvider::clear()` 在两边的行为对齐：Memory 侧把两张 HashMap 都 clear 并 `shrink_to_fit`，Arrow 侧把块缓存、root 缓存与 prefetched_roots 都清空。两侧都在清「所有已提交与未提交的句柄」，只是内存侧清的是两张表，Arrow 侧清的是三类缓存。

<figure class="wiki-viz" data-viz="chroma-bp-graph" data-kind="graph-relate" data-title="BlockfileProvider 指向谁、被谁持有：从 server 到 reader/writer 的持有关系"></figure>

## 怎么实现的

### 构造：三条入口

`new_memory()` 直接包一个 `MemoryBlockfileProvider::new()`。`new_arrow(storage, max_block_size_bytes, block_cache, root_cache, num_concurrent_block_flushes, max_concurrent_block_loads)` 把六个参数原样转给 `ArrowBlockfileProvider::new`。`try_from_config(&(config, storage), registry)` 按配置分派，Arrow 分支再调 `ArrowBlockfileProvider::try_from_config`。三条入口产出的都是同一个枚举，后续调用完全一样。

注意 `new_arrow` 的参数顺序与 `ArrowBlockfileProvider::new` 一致——provider 层不重排、不补默认值，默认值由 `ArrowBlockfileProviderConfig` / `BlockManagerConfig` 的 `#[serde(default)]` 与 `Default` impl 提供。这种「构造参数透明转发」让 provider 层保持薄。

### read：UUID + prefix_path 到 reader

provider 层 `read` 先把 options match 到分支：Memory 调 `provider.read::<K,V>(options.id())`，这是个同步返回；Arrow 调 `provider.read::<K,V>(options).await`。Arrow 分支里，`root_manager.get::<K>(id, prefix_path, default_max_block_size_bytes)` 先查 root 缓存，未命中则从 `{prefix_path}/root/{id}` 拉字节反序列化；成功后 `ArrowBlockfileReader::new(block_manager.clone(), root)` 构造 reader，包成 `BlockfileReader::ArrowBlockfileReader` 返回。root 不存在返回 `OpenError::NotFound`，其它错误包成 `OpenError::Other`。

Memory 分支里，`MemoryBlockfileReader::open(*id, storage_manager.clone())` 直接从内存 manager 取 reader，包成 `BlockfileReader::MemoryBlockfileReader`。两条路都返回同一个 `Result<BlockfileReader, Box<OpenError>>`，调用方不需要 match。

### write：ordering 决定有序还是无序

provider 层 `write` 按变体把 options 转给各自的 `write`。Arrow 分支的 `ArrowBlockfileProvider::write` 先看 `options.fork_from`：有则从 `root_manager.fork` 派生新 root，无则新建 UUID 与（可选的）max_block_size；然后按 `options.mutation_ordering` 分四路——fork+Ordered → `ArrowOrderedBlockfileWriter::from_root`，fork+Unordered → `ArrowUnorderedBlockfileWriter::from_root`，新建+Ordered → `ArrowOrderedBlockfileWriter::new`，新建+Unordered → `ArrowUnorderedBlockfileWriter::new`；每条都包成 `BlockfileWriter` 的对应变体返回。

Memory 分支的 `write` 只支持 `Unordered` 且不支持 `fork_from`——其他组合直接 `unimplemented!()`。这是内存 provider「只用于测试」的具体表现：测试里通常用默认的 unordered 写入，不会 fork。

### prefetch：只有 Arrow 侧有真实现

`BlockfileProvider::prefetch` 把 Memory 变体映射到 `unimplemented!()`，Arrow 变体映射到 `ArrowBlockfileProvider::prefetch(...).await`。后者先 `root_manager.should_prefetch(id)` 做 8 小时 TTL 去重， TTL 未过期直接返回 0；否则 `get_all_block_ids` 从存储读 root 拿全部块 ID，对每个块调 `block_manager.prefetch(prefix_path, block_id, P1)`——注意优先级是 `P1`（后台），不是交互查询的 `P0`。所有请求用 `FuturesUnordered` 并发，最后返回实际新取回的块数。

### clear 与 close：两条缓存的收尾

`clear` 在 Memory 侧清空 `StorageManager`；Arrow 侧依次清 `block_manager.block_cache`、`root_manager.cache`、`root_manager.prefetched_roots`，确保下次读是冷启动。`close` 在 Memory 侧直接 `Ok(())`；Arrow 侧调 `block_manager.close().await` 与 `root_manager.close().await`，把持久化缓存的脏内容刷到磁盘。两者都在 worker 关闭或测试 teardown 时调用。

### 为什么这一层不能省

如果上层直接持有 `ArrowBlockfileProvider` 或 `MemoryBlockfileProvider`，那么每个使用 blockfile 的算子都要写一遍 `match deployment_mode`。Chroma 的算子图里有十几个算子会读写 blockfile，把分派收进 provider 一层，意味着新增一种部署形态（比如未来的纯磁盘缓存模式）只需加一个枚举变体与五个分支，而不是改十几个算子。这是「用一层薄枚举换掉散落的条件判断」的典型。

## 一次操作里数据怎么变

设 worker 在配置里读到 `blockfile_provider: { arrow: {...} }` 与一个 `Storage`，调用 `BlockfileProvider::try_from_config(&(config, storage), registry)`。看这个 provider 从构造到服务一次查询的完整生命周期。

| 步 | 动作 | provider 变体 | 下游对象 | 外部 IO |
|---|---|---|---|---|
| 0 | `try_from_config` | `ArrowBlockfileProvider` | block_manager + root_manager | 无（只校验配置） |
| 1 | `write(options: unordered, no fork)` | 不变 | `BlockfileWriter::ArrowUnorderedBlockfileWriter` | 无（写只在内存 delta） |
| 2 | `writer.commit()` → flusher | 不变 | `BlockfileFlusher::ArrowBlockfileFlusher` | root 与块字节写入对象存储 |
| 3 | `read(options: id, prefix)` | 不变 | `BlockfileReader::ArrowBlockfileReader` | root 缓存未命中则从 S3 拉 root |
| 4 | `reader.get_prefix(prefix)` | 不变 | 块内枚举再 match 到 Arrow reader | 块缓存未命中则从 S3 拉块 |

第 0 步：`ArrowBlockfileProvider::try_from_config` 校验 `max_block_size_bytes != 0 && num_concurrent_block_flushes != 0`，然后 `ArrowBlockfileProvider::new` 把注入的两个缓存交给 BlockManager 与 RootManager。此时 provider 里没有任何 blockfile——它只是「造 reader/writer 的工厂」。

第 1、2 步：`write` 按 unordered + 新建走 `ArrowUnorderedBlockfileWriter::new`；写完后 `commit` 返回 flusher，上层 compactor 调 flusher 的 flush 把块与 root 字节写进对象存储，存储键由 `format_key` 与 `get_storage_key` 生成。注意 provider 的 `write` 本身不写存储——它只造 writer，真正落盘在 flusher 阶段。

第 3 步：查询侧用同一个 provider 调 `read(BlockfileReaderOptions::new(id, prefix))`。root_manager 先查缓存，命中则直接构造 `ArrowBlockfileReader`；未命中则从 `{prefix_path}/root/{id}` 拉字节、`RootReader::from_bytes::<K>` 反序列化、写回 root 缓存。返回的 reader 是枚举，上层后续只面对 `BlockfileReader` 的统一方法。

第 4 步：`reader.get_prefix(prefix)` 在枚举内部 match 到 Arrow 分支，再走稀疏索引定位、块缓存查找、对象存储拉取、块内按列扫描这条链。provider 在这一步已经退场——它只负责交付 reader，不参与后续数据访问。这就是「读取提供者」的职责边界：交付统一的句柄，不代理每一次调用。

### 换成 Memory 变体时哪些步消失

如果配置改成 `memory`，第 0 步走 `MemoryBlockfileProvider::new()`，只造一个 `StorageManager`；第 1、2 步 `write` 得到 `MemoryBlockfileWriter`，commit 得到 `MemoryBlockfileFlusher`，所有数据留在进程内；第 3 步 `read` 从 `StorageManager` 直接开 reader，没有任何对象存储往返；第 4 步枚举 match 到内存分支，`get_prefix` 是同步的范围迭代。四步的形状与调用代码完全一样，消失的只有网络、反序列化与缓存层级——这正是上层「一套查询代码两种部署」的含义。

### prefetch 在两种部署下的分叉

若上层在查询前调 `provider.prefetch(&id, prefix)`：Memory 变体会 panic（`unimplemented!()`），所以只有确认 provider 类型后才会调用；Arrow 变体则按 8 小时 TTL 决定是否真取，取回的块只写磁盘缓存不占内存。这个差异不会在 API 形状上暴露，但会体现在行为上——统一入口不是统一行为，调用方仍须知道「prefetch 只在分布式部署有意义」。

## 关键取舍

**枚举分派 vs 动态 trait 对象。** `BlockfileProvider` 用枚举加 `match` 而不是 `Box<dyn BlockfileProviderTrait>`。枚举的分支在编译期确定，没有虚调用与堆分配；代价是新增变体要改所有 `match` 分支。考虑到 provider 只有两个变体且五年内不太可能再加第三种存储形态，枚举是合理的——它把「所有分支必须处理」变成编译期错误，而不是运行期漏实现。

**镜像下层枚举 vs 抹平为单一结构。** `BlockfileReader`/`BlockfileWriter` 也用枚举而非把两种实现塞进一个统一结构体。好处是两个实现可以各自保留独有方法（比如 `get_raw_from_cache` 只在 Arrow 侧有意义），坏处是每个方法都要写一次 `match`。这一层选择「保留差异但统一调用」，让上层不碰 match、下层不被迫削足适履。

**共享约束取交集。** `ReadKey`/`ReadValue` 同时满足 Memory 与 Arrow 两套需求，把公共 API 的泛型约束收紧到交集。代价是某些 Arrow 专属能力（比如 raw byte 访问）不能放进公共 trait——它仍可通过向下 match 到具体 reader 使用。收紧交集换来了「同一套泛型函数两边都能编译」。

**prefetch 的不对称留作显式。** 与其给 Memory 变体造一个假实现，不如 `unimplemented!()`——它明确告诉调用方「这个部署不支持预取」，避免 silently no-op 让人误以为数据已预热。配以上层 `prefetch_supported` 元数据检查，把运行期 panic 变成部署期可知的约束。

## 边界与常见误解

**误解一：以为 `BlockfileProvider` 是一个 trait。** 它是枚举，两个变体包着两个具体 provider。`read`/`write` 的「多态」来自枚举的 `match`，不是虚调用。

**误解二：以为 `storage()` 总返回存储。** Memory 变体返回 `None`；只有 Arrow 变体有 `Some(Arc<Storage>)`。这个 `Option` 就是「有没有对象存储」的显式表达。

**误解三：以为 `prefetch` 在两种部署下都能调。** Memory 变体是 `unimplemented!()`，调用就 panic。统一的是签名不是能力。

**误解四：以为 `read` 返回的 reader 已经把数据读进来了。** 它只是构造了 reader 句柄（Arrow 侧会先取 root）；真正取块发生在 `get`/`get_prefix` 等调用时。provider 的职责是交付句柄，不代理数据访问。

**误解五：以为 `write` 会把数据写进存储。** `write` 只造 writer，写入发生在 writer 的 delta 里；落盘在 `commit()` 返回 flusher、上层调 flush 时才发生。

**误解六：以为 `BlockfileWriter::get_owned` 对所有变体可用。** 它只在 `ArrowUnorderedBlockfileWriter` 上有实现，Memory 与 `ArrowOrderedBlockfileWriter` 都是 `todo!()`。方法存在不等于变体支持。

**误解七：以为配置解析在 provider 层完成。** provider 只接收 `(BlockfileProviderConfig, Storage)` 元组并分派；把 YAML 解析成该元组是 server 层的事。合法性校验（`validate`）则下沉在 Arrow provider 内部。

**误解八：以为 Memory 变体的 `storage_manager` 是一个简单 map。** 它内部是 `read_cache` 与 `write_cache` 两张按 UUID 索引的表：写入期间数据留在 `StorageBuilder`，commit 后才转成只读 `Storage` 进入 read_cache。reader 只读后者，所以未提交的写入天然不可见——这与 Arrow 侧「root 与块分别落盘」是两套完全不同的可见性实现。

**误解九：以为 `BlockfileReader` 的 `load_data_for_keys` 在两种部署下都预取数据。** Memory 变体的实现是空操作，因为数据本来就在进程内；只有 Arrow 变体会把键转成块 ID 并发预取。统一签名背后仍是能力不对称。

**误解十：以为 `ArrowBlockfileProvider::read` 返回的 reader 已经把全部块读进内存。** 它只取 root（缓存未命中才读一次对象存储）并构造 reader；块要等到 `get`/`get_prefix` 调用时才按稀疏索引定位、按需加载。provider 交付的是句柄，不是数据快照。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/blockstore/src/provider.rs` | `BlockfileProvider` | 二变体枚举，`storage`/`new_memory`/`new_arrow`/`read`/`write`/`clear`/`prefetch`/`close` 五个分派 |
| `rust/blockstore/src/provider.rs` | `ReadKey` / `ReadValue` | 两条实现路径约束的交集，收成名字供泛型方法使用 |
| `rust/blockstore/src/config.rs` | `BlockfileProviderConfig` | Arrow/Memory 二选一配置，默认 Arrow |
| `rust/blockstore/src/arrow/provider.rs` | `ArrowBlockfileProvider` | Arrow 变体内部：持有 block_manager 与 root_manager |
| `rust/blockstore/src/arrow/provider.rs` | `BlockfileReaderOptions` | read 的统一参数：id 与 prefix_path |
| `rust/blockstore/src/memory/provider.rs` | `MemoryBlockfileProvider` | 内存变体：只持有 StorageManager，不支持 ordered 与 fork |
| `rust/blockstore/src/types/reader.rs` | `BlockfileReader` | 下游 reader 枚举，统一 get/get_prefix/get_range/rank 等调用 |
| `rust/blockstore/src/types/writer.rs` | `BlockfileWriter` | 下游 writer 枚举，commit 把三种 writer 收敛成两种 flusher |
| `rust/blockstore/src/lib.rs` | `test_arrow_blockfile_provider` | 测试用构造器：临时存储 + 两个测试缓存 → provider |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/blockstore/src/provider.rs` 是统一入口的直接出处。
- [Rust 枚举与模式匹配](https://doc.rust-lang.org/book/ch06-01-defining-an-enum.html)：理解为什么这里用枚举而非 trait 对象做分派。
- [Chroma Blockstore 源码目录](https://github.com/chroma-core/chroma/tree/main/rust/blockstore)：provider、arrow、memory 三层结构的入口。

## 与主核 / AI 的关系

主核的存储层同样需要在「本地开发」与「分布式部署」之间切换实现，对照这一页，五条工程启示：

1. **薄枚举胜过早抽象。** 两个变体五个方法，用枚举加 match 就把差异收干净；上 trait 对象反而引入虚调用与堆分配。给 agent 设计多态时，先数变体——少于三且稳定，枚举就够。

2. **公共 API 的约束取实现交集。** `ReadKey`/`ReadValue` 把两条路径的 bound 求交，保证同一泛型函数两边都能编译。给 agent 生成跨实现公共层时，先列出每个实现的需求，再取交集，不要取并集——并集会让某些实现被迫实现它不需要的能力。

3. **能力不对称要显式暴露。** `prefetch` 在 Memory 侧 `unimplemented!()`，比 silently no-op 更诚实。给 agent 写「统一接口」时，遇到某实现不支持的方法，宁可显式失败，也不要假装成功——silent no-op 会让调用方误判系统状态。

4. **交付句柄不等于代理调用。** provider 只造 reader/writer，不代理每一次 get。这条边界让 provider 保持无状态、可克隆、易构造。给 agent 设计工厂层时，明确它负责「造什么」而不是「怎么用」。

5. **构造参数透明转发，默认值下沉到配置。** `new_arrow` 六个参数原样转给 Arrow provider，默认值由 config 的 `Default` impl 提供。这样 provider 层不用知道任何默认值，新增参数时只改实现层与配置层——对 agent 维护的大型系统来说，这类边界能显著减少连锁修改。
