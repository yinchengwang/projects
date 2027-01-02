---
project: rocksdb
feature: bloom-filter
title: Bloom/Ribbon 过滤器与块级剪枝
page_type: feature
schema_version: 2
refs:
  - path: include/rocksdb/filter_policy.h
    symbols: [FilterPolicy, GetBuilderWithContext, CreateFromString]
  - path: table/block_based/filter_policy.cc
    symbols: [BloomFilterPolicy, NewBloomFilterPolicy, GetBuilderWithContext]
  - path: table/block_based/full_filter_block.cc
    symbols: [FullFilterBlockReader, KeyMayMatch, PrefixMayMatch]
---

<figure class="wiki-viz" data-viz="rocksdb-d02-bloom-filter" data-kind="flow-chart" data-title="Bloom/Ribbon 过滤器与块级剪枝：FilterPolicy 与失败即放行"></figure>

## 一句话职责


为 SST 的 key 集合生成位图过滤器，让点查在读索引和前先被否掉，从而省下绝大部分无效 I/O。

用 FilterPolicy 抽象把「某个 SST 是否可能含有某键」做成一枚可插拔的位图过滤器（快速本地 Bloom、遗留 Bloom 或 Ribbon），随文件写出并在读路径读索引与数据块之前先剪枝；任何读取失败都必须返回「可能在」，绝不允许出现假阴性。

## 先讲个场景

你要查的键 `user:99999` 其实根本不在数据库里。一个开了若干层的 LSM，可能要为此在每一层的至少一个 SST 里各做一次索引查找、读一个数据块、解压、比较——即使每一处最终都告诉你「这里没有」。这种「查不存在键」的读放大，是布隆过滤器最典型的用武之地：每个 SST 文件附带一个位数组，在写这个文件时就把其中所有键的哈希位记下来。读这个文件之前先问它一句「可能含有这个键吗」，回答否，整个文件一次 I/O 都不必发生。

RocksDB 里这个过滤器由 `FilterPolicy` 抽象出来：内建有布隆与 Ribbon 两种，布隆又分快速本地布隆和遗留布隆；过滤器可以整文件一个，也可以按分区切段。所有实现都恪守同一条纪律——**失败必须放行**：过滤器的存在只是为了少读，它说「没有」才能跳过；一旦它自己读坏了或没启用，就必须当作「可能有」，绝不能因此漏掉真实数据。

## 数据结构长什么样


### 一个布隆位数组

一个布隆过滤器是一个长度为 `m` 位的位数组，外加一个整数 `k`（探针数）。写文件时，每来一个键就计算它的哈希，由此派生 `k` 个独立的位置 `h1..hk ∈ [0, m)` 并把对应位设为 1。查询时对目标键算出同样的 `k` 个位置：只要有一位是 0，就说明这个键从未被加入过，回答「一定不在」；若全部是 1，则回答「可能在」。

`bits_per_key`（常见默认 10）决定每个键分到多少位：位数越多假阳性越低、过滤器占内存越大。按布隆过滤器的理论最优，`k` 取约 `bits_per_key × ln 2`。RocksDB 的位数组不是「一个键一组位」，而是所有键的哈希位累加在一起——这是标准布隆过滤器与「每键一个槽」的计数型结构的区别。

### 文件里的过滤器块与元数据

过滤器在文件中是一个独立的块，旁边元索引用名字（过滤策略名）指向它的句柄。块内容是序列化的位数组，并按文件里自己的格式带上几个小字段：以多少位为一个字、是否需要缓存行对齐、探针数、以及若干保留字节。旧的分块过滤器则是把每个数据块的过滤器首尾相接成一个大数组，并附一个按数据块偏移索引的偏移数组，读某块前先读它对应的那一小段位数组。

### 构造器与读取器的对象形状

写侧的构造器接口只有两个动作：来一个用户键就把它的哈希记下，全部来完后收尾产出位数组字节。读侧的读取器持有对这个位数组的只读视图，外加一个访问它的函数：给定目标键，算出若干位并检查。读取器本身不持有文件句柄；它拿到的是从块缓存取出的已解析块，因此创建时还要说明是否预取、是否钉住、是否经过缓存，这三者的组合决定了读取器在其生命周期内怎样持有这份数据。

### 过滤器在表构建器里的位置

写文件时表构建器持有两样东西同时在跑：一边把键值追加进数据块构建器，一边把同一个用户键交给过滤器的构造器。它与索引块是并列的两个「附属输出」——索引块记录的是「每块最后键到块句柄」，过滤器记录的是「这个文件里所有键的哈希位」，两者都会在文件收尾时各自写成一个块，各自在元索引里留下以名字索引的句柄。读文件时读者先依据元索引把过滤器块取出来封装成一个读取器，之后每次要判断「这个文件可能含有目标键吗」，都是向这个读取器发问。

## 机制是什么




**LSM 的读放大主要来自「查一个 key 要看很多层很多文件」**。Bloom filter 的价值就是**在真正读 SST 块之前，用一个几字节的位图判断「这个 key 一定不在」**——假阳性允许，假阴性不允许。

**`FilterPolicy` 是策略抽象**（`include/rocksdb/filter_policy.h`），继承 `Customizable`。它的注释说明：决定在 SST 中生成哪种过滤器以及在什么条件下生成；用户可实现自定义策略，并根据 `GetBuilderWithContext` 收到的上下文决定委派给哪个内建策略。**关键接口是 `GetBuilderWithContext(const FilterBuildingContext&)` 与 `CompatibilityName()`**——前者按上下文选择构造器，后者决定这个过滤器文件能否被哪个策略读回。

**「read-compatible family」概念**：`CompatibilityName()` 是纯虚函数（注释说明）：内建的 Bloom 与 Ribbon 属于同一个可读家族，family 共享一个兼容名，而家族内的具体品种有各自的 `Name()`。**这让新建过滤器与读取过滤器可以分属不同品种，但仍有兼容性保证**。

**过滤器是文件级还是块级？RocksDB 三种都有**：full filter block（整文件一个过滤器）、partitioned filter block（大文件切成多段过滤块）、以及遗留的 block-based filter。默认 full filter。**`FullFilterBlockReader::KeyMayMatch` 是「整文件级剪枝」的入口**。

### 过滤器在 LSM 读路径上的位置

一次 `Get` 要问的候选来源有多个：当前活跃内存表、若干不可变内存表、L0 的每个重叠文件、L1 及以上每一层中可能覆盖目标键的那个文件。内存表不设过滤器（它们本身就是内存里的有序结构）；对每个 SST 文件，读路径在真正查索引之前先问它的过滤器。于是过滤器的位置非常靠前——在块缓存查找与磁盘读取之前，它把一个「可能在这个文件」的集合缩成更小的子集。

过滤器只回答「可能含有」这个布尔问题，不给出位置、不改变有序语义。因此它可以完全独立于索引格式实现：索引负责在确认「可能有」之后定位到块与条目，过滤器负责决定要不要费力气去定位。两者组合的结果是读放大下降而正确性不受影响。

### 过滤器在 LSM 读路径上的位置

一次 `Get` 要问的候选来源有多个：当前活跃内存表、若干不可变内存表、L0 的每个重叠文件、L1 及以上每一层中可能覆盖目标键的那个文件。内存表不设过滤器（它们本身就是内存里的有序结构）；对每个 SST 文件，读路径在真正查索引之前先问它的过滤器。于是过滤器的位置非常靠前——在块缓存查找与磁盘读取之前，它把一个「可能在这个文件」的集合缩成更小的子集。

过滤器只回答「可能含有」这个布尔问题，不给出位置、不改变有序语义。因此它可以完全独立于索引格式实现：索引负责在确认「可能有」之后定位到块与条目，过滤器负责决定要不要费力气去定位。两者组合的结果是读放大下降而正确性不受影响。

### 过滤器在 LSM 读路径上的位置

一次 `Get` 要问的候选来源有多个：当前活跃内存表、若干不可变内存表、L0 的每个重叠文件、L1 及以上每一层中可能覆盖目标键的那个文件。内存表不设过滤器（它们本身就是内存里的有序结构）；对每个 SST 文件，读路径在真正查索引之前先问它的过滤器。于是过滤器的位置非常靠前——在块缓存查找与磁盘读取之前，它把一个「可能在这个文件」的集合缩成更小的子集。

过滤器只回答「可能含有」这个布尔问题，不给出位置、不改变有序语义。因此它可以完全独立于索引格式实现：索引负责在确认「可能有」之后定位到块与条目，过滤器负责决定要不要费力气去定位。两者组合的结果是读放大下降而正确性不受影响。

## 怎么实现的




**构造侧：`NewBloomFilterPolicy(bits_per_key, use_block_based_builder)`（`table/block_based/filter_policy.cc`）**返回 `BloomFilterPolicy` 实例。`BloomFilterPolicy::GetBuilderWithContext`根据上下文决定返回哪个 bits builder——现代版本默认返回 `FastLocalBloomBitsBuilder`，也可返回遗留的 `LegacyBloomBitsBuilder`或 Ribbon 系列（`Standard128RibbonBitsBuilder`，）。**「同一策略按上下文产出不同过滤器」是策略与实现分离的体现**。

**工厂与序列化**：`FilterPolicy::CreateFromString` 让过滤器可以通过字符串配置（`"bloomfilter:4"` 之类）创建；`BloomFilterPolicy::kClassName()` 返回 `"bloomfilter"`，`kNickName()` 返回 `"rocksdb.BloomFilter"`——**nickname 是配置兼容层，让旧配置名仍可解析**。

**查询侧：`FullFilterBlockReader::KeyMayMatch`（`full_filter_block.cc`）**很简单却关键：

1. `if (!whole_key_filtering()) return true;` —— 若未启用整键过滤，视为「可能存在」，不做剪枝；
2. 否则调用 `MayMatch(key, ...)`；
3. `MayMatch` 先 `GetOrReadFilterBlock` 取出（可能从 block cache 命中）的 `ParsedFullFilterBlock`；
4. 若读取失败 `return true`（**失败必须放行，绝不能因过滤器出错而漏读数据**）；
5. 取 `filter_bits_reader`，命中则 `PERF_COUNTER_ADD(bloom_sst_hit_count, 1)` 并返回 true，否则 `bloom_sst_miss_count` 返回 false。

**「失败即放行」是这里最重要的正确性纪律**：过滤器是纯优化，任何读取/解析错误都必须退化为「可能存在」，否则会变成数据丢失。

**`PrefixMayMatch`** 用前缀而非整键：配合 `prefix_extractor`，在 prefix seek 场景剪枝。**注意它不检查 `whole_key_filtering()`**，因为前缀过滤是独立开关。

**`FullFilterBlockReader::Create`** 支持 prefetch/pin/use_cache 三种组合：`assert(!pin || prefetch)` 强制「要 pin 必须先 prefetch」；`use_cache && !pin` 时把 filter_block 重置（不持有引用）。**「缓存持有策略显式建模」避免长生命周期 pin 占满 cache**。

### 过滤器从写文件到读文件的生命周期

写侧：表构建器在每处理一条键值、把它交给数据块的同时，也把该键的用户键送给过滤器构造器。构造器在构造时就决定了采用哪种哈希（默认按布隆的经典双重哈希派生多个探针位），收集所有键后在收尾时分配位数组并置位，序列化时把探针数等参数写在位数组前面。块写进文件后，表构建器把这份过滤器的元数据（哪个策略、哪个句柄）写进元索引或文件属性，供读侧识别。

读侧：打开文件时根据文件属性里记录的策略名与参数创建对应的读取器。若文件记录的兼容家族名一致，就允许用该家族的实现来读；这是为什么新建的快速本地布隆与遗留布隆、Ribbon 都归在同一个可读家族名下——写文件时用的具体品种可以升级，读文件的实现仍然认得它。查询时读取器从块缓存或文件取位数组，按同样的参数算位并检查。

### 过滤器从写文件到读文件的生命周期

写侧：表构建器在每处理一条键值、把它交给数据块的同时，也把该键的用户键送给过滤器构造器。构造器在构造时就决定了采用哪种哈希（默认按布隆的经典双重哈希派生多个探针位），收集所有键后在收尾时分配位数组并置位，序列化时把探针数等参数写在位数组前面。块写进文件后，表构建器把这份过滤器的元数据（哪个策略、哪个句柄）写进元索引或文件属性，供读侧识别。

读侧：打开文件时根据文件属性里记录的策略名与参数创建对应的读取器。若文件记录的兼容家族名一致，就允许用该家族的实现来读；这是为什么新建的快速本地布隆与遗留布隆、Ribbon 都归在同一个可读家族名下——写文件时用的具体品种可以升级，读文件的实现仍然认得它。查询时读取器从块缓存或文件取位数组，按同样的参数算位并检查。

### 过滤器从写文件到读文件的生命周期

写侧：表构建器在每处理一条键值、把它交给数据块的同时，也把该键的用户键送给过滤器构造器。构造器在构造时就决定了采用哪种哈希（默认按布隆的经典双重哈希派生多个探针位），收集所有键后在收尾时分配位数组并置位，序列化时把探针数等参数写在位数组前面。块写进文件后，表构建器把这份过滤器的元数据（哪个策略、哪个句柄）写进元索引或文件属性，供读侧识别。

读侧：打开文件时根据文件属性里记录的策略名与参数创建对应的读取器。若文件记录的兼容家族名一致，就允许用该家族的实现来读；这是为什么新建的快速本地布隆与遗留布隆、Ribbon 都归在同一个可读家族名下——写文件时用的具体品种可以升级，读文件的实现仍然认得它。查询时读取器从块缓存或文件取位数组，按同样的参数算位并检查。

## 一次操作里数据怎么变


### 写文件时一个键进入过滤器的路径

假设配置的是每键十位的快速本地布隆。每写一条内部键，表构建器把它的**用户键**交给过滤器构造器（内部键里的序号与类型不会进入哈希，因为同一用户键的多个版本在「该文件是否可能含有这个用户键」这个问题上是同一个答案）。构造器把该用户键的哈希值追加到内存里的一个列表；当文件的一个分区（或整文件）写满时，收尾函数按每键十位的规则确定位数组的长度与探针数，对这个列表里的每个哈希依次派生若干个位位置并置位，最后把位数组连同几个字节的参数序列化出来，交给表构建器写成一个块，并在元索引里记下这个块的句柄。此后这个文件的每一次「可能含有吗」询问，都只查这个已经冻结的位数组。

### 读文件时一次剪枝的路径

查键时，首先看这个文件有没有过滤器、是否启用了整键过滤；若没有或未启用，直接当作「可能在」。否则取出过滤器块（可能来自块缓存，首次则从文件读并校验），若读取或解析失败，同样当作「可能在」。一切顺利时，对目标键算哈希，派生同样个数的位位置，逐个检查位数组中对应的位：遇到第一个为零的立刻返回「一定不在」，于是这个文件的所有数据块都不必读；全部为一则返回「可能在」，读路径继续到索引查找。剪枝成功与失败分别计入不同的统计计数器，供调优时判断过滤器是否物有所值。

### 分块过滤器里的一次查询

若文件使用的是遗留的按数据块分块的过滤器，查询过程又多一层定位：先根据索引找到目标将落入的数据块，拿到这个数据块的偏移，再在过滤器块的偏移数组上找对应的那一段位数组，只检查那一段，而不是整个文件的位图。这解释了为什么分块格式在大文件上反而讨喜：虽然每次要多查一次偏移数组，但要检查的位数与要读入内存的过滤器字节都小得多。整文件格式则省掉了这次偏移查找，代价是把整个位图一次性读进来并缓存在块缓存里。

## 边界与常见误解


7. **「布隆过滤器不会误报」——会假阳性但不会假阴性。** 假阳性只是多查一个文件；假阴性意味着把真实存在的键说成不存在，这是绝不允许的，因此所有实现都在「保守方向」上偏向放行。
8. **「过滤器可以跨文件复用」——不行。** 一个文件的过滤器只在该文件被写出时按它的键集合构建；两个文件各有一份。压缩产生的新文件会按新键集合重建过滤器，旧文件连同它的过滤器一起消失。

3. **「一个键的多个版本会各占过滤器的一个位」——不会。** 写文件时送进过滤器的只有用户键；内部键里的序号与类型不参与。所以同一用户键的多个版本（Put、Delete、Merge）在过滤器里是同一个查询目标，过滤器回答的也是「这个用户键是否可能出现在本文件里」。
4. **「分区过滤器与整文件过滤器是两种 FilterPolicy」——不是。** 它们是同一种过滤策略的两种**布局**：由表选项（分区大小、格式版本等）决定按整文件一个还是按分区多个；策略只决定怎么把一组键压成位数组。两种布局在读侧有不同的读取器，但都遵循同样的「失败即放行」纪律。

## 关键取舍




**源码事实：** `include/rocksdb/filter_policy.h`注释说明 `FilterPolicy` 决定生成何种过滤器， `class FilterPolicy : public Customizable`，注释解释 `CompatibilityName()` 是纯虚且供兼容家族共享兼容名， `CreateFromString` 支持 `"bloomfilter:[bits_per_key]"` 字符串配置。`table/block_based/filter_policy.cc`  `FastLocalBloomBitsBuilder`、 `Standard128RibbonBitsBuilder`、 `LegacyBloomBitsBuilder`、 `BloomFilterPolicy::BloomFilterPolicy(double bits_per_key)`、 `GetBuilderWithContext`、 `NewBloomFilterPolicy`，并有 `kClassName()` 返回 `"bloomfilter"` 与 `kNickName()` 返回 `"rocksdb.BloomFilter"`。`table/block_based/full_filter_block.cc` `KeyMayMatch` 在 `!whole_key_filtering()` 时直接 `return true`， `MayMatch` 在读取失败时 `return true` 并用 `PERF_COUNTER_ADD(bloom_sst_hit_count/miss_count)` 计数， `Create` 断言 `!pin || prefetch`。

**架构推论：** 「失败即放行」把过滤器定义为纯优化，**正确性不依赖它，性能依赖它**——这个方向一旦反过来就是数据丢失。

**架构推论：** 「CompatibilityName 家族」让格式演进不必强制重建所有 SST，**兼容性是显式的格式属性而非约定**。

**架构推论：** 「按上下文选择构造器」让同一策略能适配不同文件规模（full vs partitioned），**策略接口承接了形状决策**。

**架构推论：** 「命中/未命中计数器」把优化效果变成可观测指标，**没有指标就无法判断过滤器是否值得**。

**而有一处主核明显更强：「约束与统计的可查询性」。** 主核 catalog 里索引/约束的存在性、有效性（`pg_index` 风格）与使用统计都可查询；RocksDB 的过滤器虽被配置在 `BlockBasedTableOptions` 中，**但「这个 SST 用的哪种过滤器、误判率多少」缺少统一系统视图**。对 agent 工程而言，**优化开关必须伴随效果指标与可查询状态**。

对 agent 工程最直接的价值有五条。其一，**「失败退化为正确路径」**：缓存/索引等加速结构出错必须回落到慢但正确的路径。其二，**「单边错误可接受」**：允许假阳性、禁止假阴性。其三，**「兼容性显式声明」**：格式家族用显式兼容名。其四，**「按上下文选实现」**：同一策略适配不同规模。其五，**「优化要有指标」**：命中/未命中计数不可或缺。

### 位数的代价与收益

每个键多分一位，过滤器内存就多约八分之一字节；假阳性率随位数指数下降，但边际收益递减：十位左右已经到百分之一量级，再往上要想把假阳性降到千分之一以下就得显著加位。同时过滤器在每次读文件时都先被查一次（热点路径），它的计算量也会影响查不存在键的延迟。RocksDB 因此把过滤器的种类做成可插拔的策略、把位数做成配置，让使用者按自己的内存预算与读负载选一个点；而默认值是一个长期实测得到的折中。

### 位数的代价与收益

每个键多分一位，过滤器内存就多约八分之一字节；假阳性率随位数指数下降，但边际收益递减：十位左右已经到百分之一量级，再往上要想把假阳性降到千分之一以下就得显著加位。同时过滤器在每次读文件时都先被查一次（热点路径），它的计算量也会影响查不存在键的延迟。RocksDB 因此把过滤器的种类做成可插拔的策略、把位数做成配置，让使用者按自己的内存预算与读负载选一个点；而默认值是一个长期实测得到的折中。

### 位数的代价与收益

每个键多分一位，过滤器内存就多约八分之一字节；假阳性率随位数指数下降，但边际收益递减：十位左右已经到百分之一量级，再往上要想把假阳性降到千分之一以下就得显著加位。同时过滤器在每次读文件时都先被查一次（热点路径），它的计算量也会影响查不存在键的延迟。RocksDB 因此把过滤器的种类做成可插拔的策略、把位数做成配置，让使用者按自己的内存预算与读负载选一个点；而默认值是一个长期实测得到的折中。

## 源码落点




| 路径 | 符号 | 作用 |
|---|---|---|
| `include/rocksdb/filter_policy.h` | `FilterPolicy` | 过滤器策略抽象（继承 Customizable） |
| `include/rocksdb/filter_policy.h` | `GetBuilderWithContext` | 按上下文选择构造器 |
| `include/rocksdb/filter_policy.h` | `CreateFromString` | 字符串配置创建策略 |
| `table/block_based/filter_policy.cc` | `BloomFilterPolicy` | 内建 Bloom 策略 |
| `table/block_based/filter_policy.cc` | `NewBloomFilterPolicy` | 工厂函数 |
| `table/block_based/full_filter_block.cc` | `FullFilterBlockReader` | 整文件过滤块读取器 |
| `table/block_based/full_filter_block.cc` | `KeyMayMatch` | 块级剪枝入口 |
| `table/block_based/full_filter_block.cc` | `PrefixMayMatch` | 前缀剪枝 |

### 符号与文件对应

- `include/rocksdb/filter_policy.h`：`FilterPolicy` 抽象（`CreateFromString`、`GetBuilderWithContext`、`CompatibilityName`）、`FilterBuildingContext`。
- `table/block_based/filter_policy.cc`：`BloomFilterPolicy`、`NewBloomFilterPolicy`、`RibbonFilterPolicy` 与各 BitsBuilder（`FastLocalBloomBitsBuilder`、`LegacyBloomBitsBuilder`、`Standard128RibbonBitsBuilder`）。
- `table/block_based/filter_block.cc`：`FilterBlockBuilder`、`FilterBlockReader` 基类与遗留分块格式。
- `table/block_based/full_filter_block.cc`：`FullFilterBlockBuilder`、`FullFilterBlockReader`（`KeyMayMatch`、`PrefixMayMatch`、`Create`）。
- `table/block_based/partitioned_filter_block.cc`：分区过滤器的构建与读取。

### 符号与文件对应

- `include/rocksdb/filter_policy.h`：`FilterPolicy` 抽象（`CreateFromString`、`GetBuilderWithContext`、`CompatibilityName`）、`FilterBuildingContext`。
- `table/block_based/filter_policy.cc`：`BloomFilterPolicy`、`NewBloomFilterPolicy`、`RibbonFilterPolicy` 与各 BitsBuilder（`FastLocalBloomBitsBuilder`、`LegacyBloomBitsBuilder`、`Standard128RibbonBitsBuilder`）。
- `table/block_based/filter_block.cc`：`FilterBlockBuilder`、`FilterBlockReader` 基类与遗留分块格式。
- `table/block_based/full_filter_block.cc`：`FullFilterBlockBuilder`、`FullFilterBlockReader`（`KeyMayMatch`、`PrefixMayMatch`、`Create`）。
- `table/block_based/partitioned_filter_block.cc`：分区过滤器的构建与读取。

### 符号与文件对应

- `include/rocksdb/filter_policy.h`：`FilterPolicy` 抽象（`CreateFromString`、`GetBuilderWithContext`、`CompatibilityName`）、`FilterBuildingContext`。
- `table/block_based/filter_policy.cc`：`BloomFilterPolicy`、`NewBloomFilterPolicy`、`RibbonFilterPolicy` 与各 BitsBuilder（`FastLocalBloomBitsBuilder`、`LegacyBloomBitsBuilder`、`Standard128RibbonBitsBuilder`）。
- `table/block_based/filter_block.cc`：`FilterBlockBuilder`、`FilterBlockReader` 基类与遗留分块格式。
- `table/block_based/full_filter_block.cc`：`FullFilterBlockBuilder`、`FullFilterBlockReader`（`KeyMayMatch`、`PrefixMayMatch`、`Create`）。
- `table/block_based/partitioned_filter_block.cc`：分区过滤器的构建与读取。

## 参考




- [RocksDB 源码仓库](https://github.com/facebook/rocksdb)
- [FilterPolicy 源码：include/rocksdb/filter_policy.h](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/filter_policy.h)
- [RocksDB Wiki: Bloom Filter](https://github.com/facebook/rocksdb/wiki/RocksDB-Bloom-Filter)
- [Bloom Filter 原始论文](https://en.wikipedia.org/wiki/Bloom_filter)

- [RocksDB Wiki：布隆过滤器与 Ribbon 过滤器](https://github.com/facebook/rocksdb/wiki/RocksDB-Bloom-Filter)
- [filter_policy.h 源码](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/filter_policy.h)
- [RocksDB Wiki：Ribbon 过滤器设计](https://github.com/facebook/rocksdb/wiki/Ribbon-Filters)

- [RocksDB Wiki：布隆过滤器与 Ribbon 过滤器](https://github.com/facebook/rocksdb/wiki/RocksDB-Bloom-Filter)
- [filter_policy.h 源码](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/filter_policy.h)
- [RocksDB Wiki：Ribbon 过滤器设计](https://github.com/facebook/rocksdb/wiki/Ribbon-Filters)

- [RocksDB Wiki：布隆过滤器与 Ribbon 过滤器](https://github.com/facebook/rocksdb/wiki/RocksDB-Bloom-Filter)
- [filter_policy.h 源码](https://github.com/facebook/rocksdb/blob/main/include/rocksdb/filter_policy.h)
- [RocksDB Wiki：Ribbon 过滤器设计](https://github.com/facebook/rocksdb/wiki/Ribbon-Filters)

## 与主核 / AI 的关系

RocksDB 的过滤器与主核（多模态数据库内核 `engine/db/`）的 `index/btree.c` 查找路径在「**如何在不必读数据前排除不存在的键**」上给出两种方案。

**「概率剪枝 vs 结构确定性」是根本差异。** RocksDB 用位图给出「一定不在 / 可能存在」的概率判断；主核的 B+ 树用内部页键范围做确定性排除。**前者省内存但可能多读，后者精确但需要维护树**。

**「失败即放行 vs 索引损坏即报错」是第二种差异。** RocksDB 的 `MayMatch` 在过滤块读取失败时 `return true`（退化为可能存在）；主核的索引页校验失败会返回明确错误并标记索引无效。**RocksDB 的过滤器是纯优化，主核的索引是正确性结构**——**两者对错误的容忍度必须不同**。

**「CompatibilityName 家族 vs 索引版本号」是第三种差异。** RocksDB 用显式的兼容家族名支持格式演进；主核在 catalog 中记录索引类型与版本。

**「命中/未命中计数 vs pg_stat 索引使用统计」是第四种差异。** RocksDB 用 `PERF_COUNTER_ADD(bloom_sst_hit_count)` 在进程内累加；主核可把索引使用统计纳入系统视图供查询——**后者可跨会话、可查询**。

**而有一处主核明显更强：「索引有效性与使用情况可查询」。** 主核能回答「这个索引是否有效、最近是否被使用、为何未被选中」（`EXPLAIN` + 索引状态）；RocksDB 的过滤器配置在 `BlockBasedTableOptions` 里，**「这个 SST 用哪种过滤器、误判率多少」缺少统一系统视图**。

对 agent 工程最直接的价值有五条。其一，**「失败退化为正确路径」**：加速结构出错要回落。其二，**「单边错误可接受」**：允许假阳性、禁止假阴性。其三，**「兼容性显式声明」**：格式家族用显式兼容名。其四，**「按上下文选实现」**：同一策略适配不同规模。其五，**「优化要有指标」**：命中/未命中计数不可或缺。
