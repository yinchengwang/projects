---
project: quickwit
feature: split-footer-offsets
title: Split Footer 偏移读取：先读尾部热区，再按需拉正文
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleStorage, open_from_storage, locate_split_footer_range, BundleFileRanges, fetch_split_tail, read_split_tail, SPLIT_FOOTER_TRAILER_MAGIC, DEFAULT_SPLIT_TAIL_WINDOW_NUM_BYTES]
  - path: quickwit/quickwit-search/src/leaf.rs
    symbols: [open_split_bundle, open_index_with_caches, configure_storage_retries]
  - path: quickwit/quickwit-search/src/lib.rs
    symbols: [extract_split_and_footer_offsets, SplitIdAndFooterOffsets]
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMetadata, footer_offsets]
  - path: quickwit/quickwit-proto/src/codegen/quickwit/quickwit.search.rs
    symbols: [SplitIdAndFooterOffsets, split_footer_start, split_footer_end]
---

# Split Footer 偏移读取：先读尾部热区，再按需拉正文

## 先讲个场景

一个 split 文件可能有几百 MB，躺在 S3 上。用户发一条查询，命中了这个 split。最朴素的做法是把整个文件下载到本地，再用 tantivy 打开——但这样每条查询都要为「只读几个词项的倒排链」付整文件的网络代价，远程对象存储上的搜索会慢到不可用。

quickwit 的做法是：split 文件是「正文 + 尾部索引块」的结构，尾部索引块（footer）里装着一张「文件表」——每个 tantivy 文件在这个 bundle 里的字节区间，以及一份 hotcache（打开索引必需的那几段热点字节）。查询侧只要先读到这个尾部的区间，就能列出「这个 split 里有哪些文件、各自在哪」，之后 tantivy 需要哪个文件，再按区间发一次范围请求去取。一次查询通常只读走文件中很小的一部分。

更关键的是「尾部在哪」这件事本身也有答案：metastore 里的 `SplitMetadata.footer_offsets` 直接记着 `[start, end)`，查询规划阶段就把它塞进 `SplitIdAndFooterOffsets` 发给叶节点。于是打开一个 split 的第一步不是「下载」，而是「一次精准的范围读」。这一页讲清楚这套机制：footer 里到底有什么、偏移怎么从 metastore 传到叶节点、`BundleStorage` 怎么把单文件模拟成多文件系统、以及新格式与旧格式如何共存。

## 一句话职责

`SplitMetadata.footer_offsets` 记录 split 尾部索引块的字节区间；查询侧用它一次 `get_slice` 拉回 footer，反序列化出 `BundleFileRanges`（文件名到字节区间的映射）与 hotcache，再由 `BundleStorage` 把后续每个文件访问翻译成对同一 split 文件的范围读，从而避免下载整个 split。

## 机制是什么

### split 是一个「装着多文件的单文件」

`docs/internals/split-format.md` 把格式讲得很直白：一个 split 是一个 `.split` 文件，内部藏着一个「静态迷你文件系统」，装着 tantivy 的索引文件（`.idx`、`.pos`、`.term` 等）、一个 Quickwit 特有的字段清单文件、以及 `split_recovery_metadata`。文件布局是「所有文件内容依次拼接 + 一个 footer」。

footer 自身又分几段：一个 JSON 对象 `BundleFileRanges`（记录所有文件的 `[start, end)` 区间）、它的 `u32` 小端长度、hotcache、hotcache 的 `u32` 小端长度，最后可选一个固定长度的 trailer（footer 起始偏移 `u64`、版本 `u32`、魔数 `QWFT`）。源码注释把完整布局写成一行：`[Files, BundleFileRanges, BundleMetadata Len, HotCache, HotCache Len, Split Footer Trailer]`。这个顺序是「从前往后」排的——正文在最前，元数据在尾部，trailer 在最尾。

### 为什么 footer 能「一次读」打开索引

`split-format.md` 说：「It packs in one read all of the information required to open a split.」这句话是整套机制的支点。打开 tantivy 索引至少需要两样东西：一是目录里有哪些文件、各自在哪；二是那些「每次打开都要读」的热点字节（term dictionary 的索引段等）。footer 把这两样打包在一段连续的字节区间里，所以一次范围读就够了。之后 tantivy 通过 `StorageDirectory` 访问单个文件时，`BundleStorage` 用 `BundleFileRanges` 把文件名映射到字节区间，再发范围请求。

<figure class="wiki-viz" data-viz="quickwit-footer-offsets-array" data-kind="array-segments" data-title="split 文件正文与 footer 的字节分段"></figure>

### 偏移从哪里来：metastore → 搜索计划 → 叶节点

`SplitMetadata.footer_offsets` 是一个 `Range<u64>`，在 split 发布时由索引侧写入（`SplitAttrs` 里也有这个字段，上传器把打包时的 `footer_range` 填进去）。查询规划阶段，`extract_split_and_footer_offsets` 把它拷进 `SplitIdAndFooterOffsets` 的两个字段 `split_footer_start` 与 `split_footer_end`，同时带上 `split_id`、时间范围、`num_docs`、`is_mature`。这个结构被序列化进叶节点请求——叶节点不需要回查 metastore，拿到请求就知道了 footer 在哪。

注意 `footer_offsets.end` 同时也是 split 文件在磁盘上的大小：`publisher.rs` 的注释直接写着「`footer_offsets.end` is the on-disk size of the split file in bytes」，`metrics.rs` 与合并调度器也拿它当 split 大小。一个区间同时表达「footer 结束位置」与「文件总长」，是因为 footer 本来就贴着文件末尾——没有 trailer 时，footer 的 end 就是文件末尾；有 trailer 时，`locate_split_footer_range` 返回的区间 end 仍是 `split_len`，把 trailer 也算进 footer 段。

### 叶节点的第一步：open_split_bundle

`open_split_bundle` 把 `split_id` 拼成 `{split_id}.split` 路径，按配置外挂 `SearchSplitCache` 与 `StorageCache` 两层缓存包装，然后发一次 `get_slice`，区间是 `split_footer_start..split_footer_end`。拿到的 `footer_data` 直接交给 `BundleStorage::open_from_split_bytes`，后者调用 `BundleFileRanges::open_from_split_bytes`：先 `strip_split_footer_trailer` 去掉尾部 trailer，再从末端切出 `u32` 的 hotcache 长度、按长度切出 hotcache、最后解析出 `BundleFileRanges`。返回值是 `(BundleStorage, hotcache_bytes)`。

`open_index_with_caches` 接着用这个 `BundleStorage` 构造 `StorageDirectory`，用 `CachingDirectory`（可选，带 `SplitWarmupMemory` 的内存预留）包一层，再用 `HotDirectory::open(caching_directory, hotcache_bytes)` 打开 tantivy 索引。`HotDirectory` 是 tantivy 的概念——它把 hotcache 里的字节预先塞进各文件的读取缓存，相当于告诉 tantivy「这些段已经在内存里了，别再读存储」。到这里，索引已经可查，而网络只花了 footer 那一次范围读。

### 不依赖 metastore 的自发现路径

除了「metastore 给偏移」这条主路径，`BundleStorage::open_from_storage` 提供了自发现能力：先 `file_num_bytes` 拿文件长度，再调 `locate_split_footer_range`。后者读文件末尾固定长度的 trailer（`SPLIT_FOOTER_TRAILER_NUM_BYTES`），用 `deserialize_split_footer_trailer` 检查魔数 `QWFT` 与版本；若匹配，直接得到 footer 起始偏移；若不匹配（旧格式），退回 legacy 布局：读最后 4 字节的 hotcache 长度，往前推 4 字节的 bundle-metadata 长度，再往前推那个长度，得到 footer 起点。这条路径让「没有 metastore 元数据的读者」（比如 split 检查工具）也能打开文件。

`fetch_split_tail` 是另一处按尾部读取的实现，用于「只取 bundle 里某一个文件」的场景。它先读一个初始窗口（默认 `DEFAULT_SPLIT_TAIL_WINDOW_NUM_BYTES = 1024 * 1024`，即 1 MiB），定位 footer 区间；若窗口没覆盖完整 footer，再按已知边界补读一次。这个「猜一个窗口，不够再补」的策略在大多数情况下一次 GET 就够——1 MiB 往往既覆盖 footer 又覆盖目标文件，省掉后续读取。

### 新 trailer 与旧格式的共存

`split-format.md` 讲了一段部署纪律：读者同时接受带 trailer 与不带 trailer 的 split；写者默认仍产出旧格式，因为旧版本的读者会把最后 4 字节解释成 hotcache 长度，打不开追加了 trailer 的文件。trailer 通过环境变量 `QW_ENABLE_SPLIT_FOOTER_TRAILER=true` 开启，并要求「先升级所有读者，再打开写者开关」的两阶段灰度。这是格式演进里典型的兼容性处理——新格式必须能被旧读者安全忽略，或至少不破坏旧读者的读取路径。

<figure class="wiki-viz" data-viz="quickwit-footer-offsets-format-diff" data-kind="state-diff" data-title="新 trailer 与旧布局的 footer 定位差异"></figure>

<figure class="wiki-viz" data-viz="quickwit-footer-offsets-trace" data-kind="trace-path" data-title="一次查询从 footer 到 posting 列表的读取路径"></figure>

## 数据结构长什么样

### SplitIdAndFooterOffsets：叶请求的导航包

| 字段 | 类型 | 来源 |
|---|---|---|
| `split_id` | `String` | `SplitMetadata.split_id` |
| `split_footer_start` | `u64` | `footer_offsets.start` |
| `split_footer_end` | `u64` | `footer_offsets.end` |
| `timestamp_start` / `timestamp_end` | `Option<i64>` | `time_range` |
| `num_docs` | `u64` | `num_docs` |
| `is_mature` | `bool` | `is_mature(now)` |

这个结构把「定位数据」与「描述数据」放在一起：前三个字段回答「去哪读」，后面几个回答「这个 split 大概多大、什么时间、成不成熟」。叶节点拿到它就能直接发范围读，不必查 metastore——这是 two-stage 检索里「规划与执行分离」的具体落地。它也是 `root_search` 与 `leaf_search` 之间的契约之一：根节点从 split 元数据抽出这份描述下发，叶节点只看请求就能完成全部读取决策，双方的耦合面被压缩到一个扁平结构。这个结构在 protobuf 里定义为 `quickwit.search.rs`，字段用 `u64` 表达偏移，与 split 文件大小同宽，即使 split 超过 4 GB 也不会截断。

### BundleFileRanges：bundle 内的文件表

`BundleFileRanges` 只有一个字段 `files: HashMap<PathBuf, Range<u64>>`，把 bundle 内的文件名映射到 split 文件里的字节区间。它的 `files` 用 `PathBuf` 作键——与 tantivy 眼里的相对文件名一一对应，`BundleStorage.get(path)` 就是一次哈希表查询；查不到返回 `None`，调用方据此报「missing file ... in split bundle」。版本枚举 `BundleFileRangesVersions` 目前只有 `V1`，magic number 是 `403_881_646`，序列化就是把结构体写成 JSON 字符串。`open` 方法从 `FileSlice` 末尾切出 4 字节元数据长度，再按长度切出 JSON 反序列化。

### footer 的字节布局（从前往后）

1. **正文**：所有 tantivy 文件、字段清单、`split_recovery_metadata` 依次拼接。
2. **`BundleFileRanges`**：描述上面每段正文的区间。
3. **`BundleMetadata Len`**：4 字节 `u32`，第 2 段的长度。
4. **`HotCache`**：打开索引必需的热点字节。
5. **`HotCache Len`**：4 字节 `u32`，第 4 段的长度。
6. **`Split Footer Trailer`**（可选）：16 字节——footer 起始 `u64`、版本 `u32`、魔数 `QWFT`。

`footer_offsets` 覆盖的是第 2 段到第 6 段（或到文件末尾）。注意 trailer 的「footer start」指的是 inclusive 起点，而 `footer_offsets.start` 也是这个位置——`serialize_split_footer_trailer` 的参数就叫 `footer_start_inclusive`。

### trailer 的 16 字节

`SPLIT_FOOTER_TRAILER_NUM_BYTES = 8 + 4 + 4 = 16`：`SPLIT_FOOTER_START_NUM_BYTES`（`size_of::<u64>()`）、`SPLIT_FOOTER_TRAILER_VERSION_NUM_BYTES`（`size_of::<u32>()`）、魔数 `QWFT` 的 4 字节。版本固定为 `SPLIT_FOOTER_TRAILER_VERSION = 1`。`deserialize_split_footer_trailer` 先检查长度恰好 16，再读起始偏移与版本，最后比对魔数；魔数不符返回 `None`（视为旧格式），版本不符则报错。这个「魔数不对就当没有」的宽容设计让旧 reader 能把 trailer 误读成 hotcache 长度时不至于崩——当然，旧 reader 本就不该遇到带 trailer 的文件，这是灰度部署要解决的问题。

### 缓存包装的顺序

`open_split_bundle` 的存储包装顺序是：`SearchSplitCache`（可选）→ `StorageCache`（可选）→ 原始存储。`StorageCache` 里通常就有 footer 字节——`open_index_with_caches` 的注释写明「The `storage_cache` given by `SearcherContext.storage_cache_opt`, including footer bytes」。也就是说，热 split 的第二次查询可能连 footer 都不用去对象存储取，直接从进程内缓存命中。这解释了为什么 footer 读取是「延迟最低的第一步」：它是最容易被缓存的一小段字节。

## 怎么实现的

### 第一步：规划阶段抽取偏移

`extract_split_and_footer_offsets` 在 `root_search` 的 split 规划结果上逐个调用，把 `SplitMetadata` 的 `footer_offsets` 拷成 `SplitIdAndFooterOffsets`。这一步只做字段搬运，不做校验——区间合法性在 split 创建时就由 `SplitMetadata` 的校验保证（`!footer_offsets.is_empty()`）。查询规划拿到的 split 列表带着偏移一起下发，叶节点因此拥有「自足」的读取信息。

### 第二步：叶节点打开 footer

`leaf_search_single_split` 最终走到 `open_index_with_caches`，它先包一层 `TimeoutAndRetryStorage`（若配置了 `storage_timeout_policy`）——注释说目标是「ensure a low latency」，慢请求要重试而不是拖住整体。然后调 `open_split_bundle`，发出那次关键的 `get_slice(split_footer_start..split_footer_end)`。若这次读取失败，错误信息带上存储 URI 与 split id（`failed to fetch hotcache and footer ...`），并保留原始错误——测试 `test_open_split_bundle_preserves_footer_fetch_error` 专门验证这一点。

### 第三步：解析 footer

`BundleFileRanges::open_from_split_bytes` 把字节包成 `FileSlice`，先 `strip_split_footer_trailer`：若末尾 16 字节是合法 trailer 就切掉，否则原样返回。接着从末端切出 4 字节 hotcache 长度，按这个长度切出 hotcache，剩余的交给 `BundleFileRanges::open` 解析出文件表。最终 `BundleStorage` 持有 `file_ranges`，`hotcache_bytes` 单独返回给上层。

### 第四步：用 BundleStorage 模拟文件系统

`BundleStorage` 实现 tantivy 的 `Storage` trait，把 `get_slice(path, range)` 翻译成「查 `file_ranges.files[path]` 得到文件的 `[start, end)`，再对 split 文件发 `get_slice(start + range.start .. start + range.end)`」。tantivy 以为自己在读一堆独立文件，实际所有读取都落在同一个 `.split` 对象的不同字节段上。这就是「迷你静态文件系统」的实现——没有真实的目录结构，只有一张区间表。

### 第五步：hotcache 让 tantivy 少读几轮

`HotDirectory::open(caching_directory, hotcache_bytes)` 把 hotcache 灌进 tantivy 的目录缓存。tantivy 打开索引时本来要读若干文件的头部（term dictionary 的索引、字段元数据等），这些都在 hotcache 里，于是打开动作不再触发额外网络请求。`CachingDirectory` 进一步把后续读取缓存下来（可以是进程级 `ByteRangeCache`，也可以是单次搜索的临时缓存），`with_memory_reserver` 还能给预热阶段加内存预算闸门。

### 第六步：按需读正文

真正执行查询时，tantivy 只读命中的 posting 列表、文档块等——这些通过 `BundleStorage` 发范围请求，且大概率被 `CachingDirectory` 命中。一次查询的网络量因此与「命中数据」而非「split 体积」成正比。这就是「开查询不需要下载整个 split」的完整链条：偏移定位 → 一次 footer 读 → hotcache 打开索引 → 按需读正文。

### 自发现路径的实现细节

`locate_split_footer_range` 先确保文件长度至少 16 字节，然后只 `get_slice` 最后 16 字节。`locate_split_footer_range_in_tail` 优先尝试 trailer；若失败，按 legacy 布局从末尾读 hotcache 长度，往前推得到 bundle-metadata 长度字段的区间。若这个字段不在刚读的 tail 里（`tail_start > bundle_metadata_len_start`），返回 `FooterLocation::ReadBundleMetadataLen`，让调用方再补读一次那 4 字节；否则直接在 tail 里解析。这个「可能需要第二次读」的分支是 legacy 格式特有的——新格式 trailer 一次就能定位。

### fetch_split_tail 的窗口策略

`fetch_split_tail` 用 1 MiB 初始窗口读尾部，这个默认值在 `bundle_storage.rs` 里出现两次（生产常量与测试常量）。窗口大则一次 GET 覆盖更多内容，可能连目标文件一起带回来；窗口小则节省带宽但可能多一轮 GET。代码先 `clamp` 窗口到 `[16, split_len]`，读一次，定位 footer；若窗口没覆盖完整 footer，再按 `footer_num_bytes` 精确补读。这个策略把「不知道 footer 多大」的问题转成「先猜再校准」，而 metastore 偏移路径根本不需要猜——这正体现了 `footer_offsets` 的价值。

### trailer 的灰度纪律

`split-format.md` 明确说写者默认不产 trailer，因为旧读者会把末尾 4 字节当 hotcache 长度。开启 `QW_ENABLE_SPLIT_FOOTER_TRAILER=true` 前必须「先升级所有读者（searcher、indexer、compactor、检查工具）」。读者侧 `deserialize_split_footer_trailer` 的「魔数不对就返回 None」让升级后的读者能同时处理两种格式——这正是两阶段灰度的技术前提：读者先具备双格式能力，写者再切换。

## 一次操作里数据怎么变

假设一个 200 MB 的 split，`footer_offsets = 199_000_000..200_000_000`（1 MB footer），用户查询命中它：

| 步 | 组件 | 读取量 | 说明 |
|---|---|---|---|
| 0 | 规划 | 0 字节 | metastore 元数据里已有 footer 偏移 |
| 1 | 叶节点 | ~1 MB | `get_slice` 拉 footer |
| 2 | 解析 | 0 字节 | `BundleFileRanges` + hotcache 从内存解出 |
| 3 | 打开索引 | 0 字节 | `HotDirectory` 用 hotcache 打开 tantivy |
| 4 | 执行查询 | 几十 KB | 按 posting 区间发范围读 |
| 5 | 结果 | — | 命中文档 id 与评分回传 |

对比「下载整个 split」的 200 MB，这条路径只读了约 1 MB 元数据加少量正文。第 1 步若命中 `StorageCache`，网络量还能降到 0。第 3 步之所以能完全不访问存储，是因为 hotcache 里正好放着 tantivy 打开索引必须读的那几段字节——这不是「顺手缓存 hot split」，而是格式设计时就约定这些段一定在 footer 里。一个 split 打开后是否可查，取决于这次 footer 读取是否完整：若 footer 截断或解析失败，`open_split_bundle` 会以带上下文的错误返回，查询在该 split 上失败，而不是静默用不完整的索引回答。

### 命中与未命中时的读取差异

同一个 split 被反复查询时，差异主要在 footer 与热点段：第一次查询把 footer 读进 `StorageCache` 并把打开索引所需字节放进 `CachingDirectory`，后续查询连第 1 步都可能跳过，直接从内存拿到 `BundleFileRanges` 与 hotcache。只有真正命中新词项的 posting 段才会触发新的正文范围读。这解释了为什么「预热」（warmup）在 quickwit 里是一等公民：cold split 的代价集中在 footer 与目录头部，一旦这些热起来，查询就只剩命中数据的读取。

### 自发现路径的一次操作

检查工具打开同一个 split 但没有 metastore：先 `file_num_bytes` 得 200 MB（一次 HEAD），再读末尾 16 字节；若是新格式，trailer 直接给出 footer 起点，再一次 `get_slice` 拉 1 MB footer；若是旧格式，可能要多读一次 4 字节的 bundle-metadata 长度。无论哪条，都不需要下载正文。

### footer 区间与文件大小的关系

`footer_offsets.end` 等于 split 文件大小。所以 `Publisher` 用它统计发布字节数、`MergeSchedulerService` 用它估算合并代价、`metrics.rs` 用它记录 split 大小。一个字段四种用途，根因是 footer 贴着文件末尾——这个布局约定让「footer 终点 = 文件长度」成为全局不变量。

## 关键取舍

**尾部放索引 vs 头部放索引。** footer 必须在尾部，因为 `BundleFileRanges` 描述的是「前面所有正文的区间」，只有正文写完后才知道每段起止。代价是自发现需要读文件末尾（对象存储支持范围读，所以可行）。

**metastore 给偏移 vs 每次自发现。** 主路径用 `footer_offsets` 省掉 trailer 探测与 backward walk，代价是偏移必须随 split 元数据一起持久化与传播。`BundleStorage::open_from_storage` 保留自发现作为兜底，覆盖没有 metastore 的场景。

**1 MiB 猜窗口 vs 精确两段读。** `fetch_split_tail` 先猜再补，优点是多数情况一次 GET；缺点是窗口选得不好会多读无用字节。1 MiB 是经验值——足够覆盖多数 footer 与目标小文件。

**默认旧格式 vs 立即切新格式。** trailer 让定位变成一次读，但旧 reader 不兼容。项目选择「先升级读者、再开写者开关」的两阶段灰度，把格式演进的成本摊到部署流程里，而不是让运行时承担兼容判断。

## 边界与常见误解

**误解一：以为查询会下载整个 split。** 不会。它只拉 footer 区间与命中的正文段，正文读取是范围读且多数被缓存。

**误解二：以为 `footer_offsets` 只是「footer 起点」。** 它是一个 `[start, end)` 区间，end 同时是 split 文件长度——发布统计与合并代价都依赖这一点。

**误解三：以为叶节点要回查 metastore 拿偏移。** 不会。偏移在规划阶段就塞进 `SplitIdAndFooterOffsets` 随请求下发，叶节点自足。

**误解四：以为 hotcache 与 `BundleFileRanges` 是同一个东西。** 不是。前者是 tantivy 打开索引必需的热点字节，后者是文件名到区间的映射表；两者都在 footer 里，但用途不同。

**误解五：以为 trailer 总是存在。** 不是。写者默认产出 legacy 布局，trailer 由 `QW_ENABLE_SPLIT_FOOTER_TRAILER` 控制；读者通过魔数判断，`deserialize_split_footer_trailer` 遇到非 `QWFT` 返回 `None`。

**误解六：以为 `BundleStorage` 在磁盘上真有多个文件。** 不是。它用 `BundleFileRanges` 把单个 `.split` 文件的不同字节段映射成 tantivy 眼里的多个文件，是逻辑文件系统。

**误解七：以为 footer 读失败会被静默忽略。** 不会。`open_split_bundle` 用 `with_context` 保留 URI 与 split id 的错误信息，并配合 `TimeoutAndRetryStorage` 做低延迟重试。

**误解八：以为 `StorageCache` 只缓存正文。** 不是。注释明确说 `storage_cache_opt` 包含 footer 字节，热 split 的二次查询连 footer 都能命中缓存。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `open_from_storage` / `locate_split_footer_range` | footer 定位与自发现 |
| 同上 | `BundleFileRanges` / `BundleStorage` | bundle 内文件区间表与逻辑文件系统 |
| 同上 | `fetch_split_tail` / `read_split_tail` | 尾部窗口读取与补读 |
| 同上 | `SPLIT_FOOTER_TRAILER_MAGIC` / `DEFAULT_SPLIT_TAIL_WINDOW_NUM_BYTES` | trailer 魔数与默认窗口 |
| `quickwit/quickwit-search/src/leaf.rs` | `open_split_bundle` / `open_index_with_caches` | 叶节点一次范围读打开索引 |
| `quickwit/quickwit-search/src/lib.rs` | `extract_split_and_footer_offsets` | 偏移从元数据抽取到叶请求 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `footer_offsets` | 偏移的持久化位置 |
| `quickwit/quickwit-proto/src/codegen/quickwit/quickwit.search.rs` | `SplitIdAndFooterOffsets` | 叶请求携带的偏移字段 |

## 参考

- [Quickwit split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：footer 布局与 trailer 灰度纪律。
- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-storage/bundle_storage.rs` 与 leaf 侧打开逻辑。
- [tantivy 文档](https://docs.rs/tantivy/latest/tantivy/)：`HotDirectory` 与目录缓存的语义。

## 与主核 / AI 的关系

主核按页随机读取、靠 buffer pool 缓存热页；quickwit 按字节区间读取，靠 footer 把「文件表」压缩进一次范围读。三条启示：

1. **把元数据放在数据的热点末尾。** 写入时正文先定、区间后知，所以索引块天然适合放尾部；配合范围读，打开成本从「下载整文件」降到「读一小段」。给大对象设计访问协议时，这个布局值得优先考虑。
2. **让定位信息随任务下发。** `footer_offsets` 在规划阶段就进入叶请求，执行节点无状态、不回查——这是水平扩展的前提。AI 系统里把「数据在哪」的元信息随任务传递，可避免执行层成为中心瓶颈。
3. **格式演进要留自发现兜底。** 新 trailer 靠魔数区分，旧布局靠 backward walk；读者先双格式、写者后切换。任何持久化格式变更都需要类似的「先读后写」灰度顺序，否则新旧版本无法共存。
