---
project: weaviate
feature: bloom-filter-negative-lookup
title: BloomFilter 布隆过滤器：负查询快速拒绝
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment_bloom_filters.go
    symbols: [initBloomFilters, initBloomFilter, computeAndStoreBloomFilter, storeBloomFilterOnDisk, loadBloomFilterFromDisk, initSecondaryBloomFilter, getBloomFilterSize, buildPath, writeWithChecksum, loadWithChecksum]
  - path: adapters/repos/db/lsmkv/bloomhash/bloomhash.go
    symbols: [Hash, Sum, Test, digest128]
  - path: adapters/repos/db/lsmkv/segment_replace_strategy.go
    symbols: [get, getBySecondary]
  - path: adapters/repos/db/lsmkv/segment_collection_strategy.go
    symbols: [getCollection, getCollectionBytes]
  - path: adapters/repos/db/lsmkv/segment_inverted.go
    symbols: [getInvertedNodeAndDocCount]
  - path: adapters/repos/db/lsmkv/segment_roaring_set_strategy.go
    symbols: [roaringSetGet, roaringSetMergeWith]
  - path: adapters/repos/db/lsmkv/segment.go
    symbols: [useBloomFilter, bloomFilter, secondaryBloomFilters]
  - path: adapters/repos/db/lsmkv/segment_metadata.go
    symbols: [loadMetaFromDisk, initBloomFiltersFromData, recalculatePrimaryBloomFilter]
  - path: adapters/repos/db/lsmkv/segment_net_count_additions.go
    symbols: [canRecomputeSidecar, ErrInvalidChecksum]
  - path: adapters/repos/db/lsmkv/bucket_options.go
    symbols: [WithUseBloomFilter]
---

# BloomFilter 布隆过滤器：负查询快速拒绝

## 先讲个场景

一次带过滤条件的向量检索落到 shard 上，倒排桶里有三个不可变段，对象桶里也有三个。用户想找「属性 `status = shipped` 且向量近邻」的对象：过滤器先要在这三个倒排段里问「`shipped` 这个词项在不在」，只有含这个词的段需要真的去解倒排帖子列表，再和向量候选求交。

最笨的做法是把每段都打开：定位词项在段索引里的偏移、读出倒排节点、解码帖子列表、拿去和过滤集合求交。三个段里若只有一个真含 `shipped`，另外两个段的这次打开就是纯浪费——它们本来可以给「不存在」的答案，却因为没人能快速回答「不在」，付出了和存在时一样的 IO。

Weaviate 在每段旁边放一枚布隆过滤器（`segment_bloom_filters.go`），让「不在」这个答案变得极便宜：读路径先问过滤器，判「肯定不在」就直接返回 `NotFound`（或等效的空），一次段数据都不碰；判「可能在」才继续走索引查找。`bloom.NewWithEstimates(count, 0.001)` 把假阳率定在千分之一——代价是约千分之一的查询会白开一次段，收益是绝大多数负查询连段索引都不读。

这一页盯住四件事：过滤器按什么粒度挂在哪儿、位数组与哈希是怎么把键映射成位的、读路径上「跳段」的那道守卫具体长什么样、以及为什么小段读入内存时这道守卫会被关掉。

<figure class="wiki-viz" data-viz="weaviate-bloom-negative-skip-flow" data-kind="flow-chart" data-title="布隆判不存在直接跳段、判可能存在才开段的分叉"></figure>

## 一句话职责

每个 LSM 段在创建时用主索引的全部键（以及每个二级索引的全部键）各构建一枚 `bloom.BloomFilter`，序列化成带 CRC32 校验的 sidecar 文件（`.bloom` / `.secondary.N.bloom`），挂到 `segment` 的 `bloomFilter` / `secondaryBloomFilters` 字段；读路径在查段数据之前先 `Test(key)`，`Test` 为假立即返回 `NotFound`/空结果。RoaringSet 策略因为 key 是直接编码的 docID，用 `bloomhash.Sum`/`bloomhash.Test` 复用一次哈希去测多枚过滤器。

## 机制是什么

### 粒度：一段一枚，不是整桶一枚

LSM 桶由 memtable 加若干不可变段组成，段以 `segment` 结构表示（`segment.go`）。它的字段里并排放着 `useBloomFilter bool`、`bloomFilter *bloom.BloomFilter` 和 `secondaryBloomFilters []*bloom.BloomFilter`——一个段一份主过滤器，加上每个二级索引各一份。`bucket_options.go` 的 `WithUseBloomFilter(bool)` 决定桶级开关，最终落到段的 `useBloomFilter` 字段上。

这个粒度是权衡的结果。段是不可变的，键集合一旦落盘就不再变化，所以一枚过滤器可以一直有效到段被合并；跨段共享一枚则每次新段产生都要重建、且无法回答「具体哪个段可能有」。粒度越细，负查询能跳过的段越多；代价是每段多一份 sidecar 文件与一段加载期工作。

文件命名由 `buildPath` 统一处理：`bloomFilterPath` 用模板 `%s.bloom`，`bloomFilterSecondaryPath(pos)` 用 `%s.secondary.%d.bloom`；若段路径以 `.tmp` 结尾，模板算完后还会补回 `.tmp` 后缀。也就是说 sidecar 与段主文件同目录、同 basename、只换扩展名，且和段一样区分临时文件。

### 构建：`NewWithEstimates(count, 0.001)`

`computeAndStoreBloomFilter` 先看 `s.index.KeyCount()` 拿到主索引键数，再 `bloom.NewWithEstimates(uint(count), 0.001)` 按这个键数和目标误判率 0.001 推导位数组大小 m 与哈希函数个数 k，然后 `s.index.ForEachKey(func(key []byte){ s.bloomFilter.Add(key) })` 把每个键点亮进去。二级索引走同一个套路：`computeAndStoreSecondaryBloomFilter` 用 `s.secondaryIndices[pos].KeyCount()` 与 `ForEachKey`，过滤器存进 `s.secondaryBloomFilters[pos]`。

`NewWithEstimates` 来自 `github.com/bits-and-blooms/bloom/v3`，m 与 k 都由「预期插入数 + 目标误判率」算出来。这里的关键是尺寸随段的实际键数走：小段过滤器小，大段过滤器大，误判率统一压在 0.001。不是固定大小，也不是固定每键几位——后者会让小段浪费、大段误判率失控。

`segment_metadata.go` 里还有另一条构建路径：`recalculatePrimaryBloomFilter` / `recalculateSecondaryBloomFilter` 用 `index.AllKeys()` 在加载期重算，用于 sidecar 缺失或校验失败的恢复场景。两条路径用的是同一个 `NewWithEstimates(..., 0.001)` 与 `Add`，只是键的来源不同（`ForEachKey` 逐键回调 vs `AllKeys()` 取切片）。

### 落盘：头部 4 字节 CRC32 + 过滤器字节

`storeBloomFilterOnDisk` 先用 `getBloomFilterSize` 算出大小——注释写明是「位集的二进制存储大小加两个 uint64 参数」——然后 `byteops.NewReadWriter(make([]byte, bfSize+4))`，先把写位置前移 4 字节留 checksum 位，`s.bloomFilter.WriteTo(&rw)` 把过滤器字节写进去。`writeWithChecksum` 对第 4 字节起的缓冲区算 `crc32.ChecksumIEEE`，回到绝对 0 位置写 uint32 checksum，再整块写出。

读的时候 `loadBloomFilterFromDisk` 调 `loadWithChecksum(path, -1, observer)`：`-1` 表示不做长度检查，只校验前 4 字节 CRC32 与剩余字节的实际 checksum 是否相等，不等返回 `ErrInvalidChecksum`，相等则把 `data[4:]` 交给 `bloomFilter.ReadFrom`。二级版本完全对称。

`canRecomputeSidecar`（`segment_net_count_additions.go`）把 `ErrInvalidChecksum` 与 `fs.ErrNotExist` 判为「可重算」：加载期发现 sidecar 坏了或丢了，不报错退出，而是走进重算路径重建一枚。这是 sidecar 作为「可重建派生数据」的定位——它加速查询，但不是唯一真相。

### 哈希：一次 murmur3，点亮 k 个位

`bloom.BloomFilter` 的 `Add(key)` 用 murmur3 把键散成 128 位，再由 `baseHashes`/`location` 推出 k 个位置并置位；`Test(key)` 同样算 k 个位置，全为 1 才答「可能存在」，任一位为 0 就答「肯定不在」。位数组只增不减——段不可变，键集合不变，所以从不删除位，也就不存在假阴性。

这里有一个 Weaviate 特有的优化点：`bloomhash` 包（`bloomhash.go`）把 murmur3 抽出来复用。它的注释写明来自 `bits-and-blooms/bloom/v3 v3.7.0` 的 `murmur.go`，`Sum(key)` 用 `digest128.sum256(key)` 一次算出 `Hash [4]uint64`，`Test(f, h)` 按 bloom 的 `location` 公式 `h[i%2] + i*h[2+(((i+(i%2))%4)/2)]` 逐位 `loc % m` 测位。普通策略直接 `f.Test(key)`（内部自己哈希），RoaringSet 策略用 `bloomhash.Sum` 一次、再 `bloomhash.Test` 测多枚过滤器——因为 RoaringSet 的键是 docID 的二进制编码，每段都要测同一枚键，复用哈希省掉重复计算。

<figure class="wiki-viz" data-viz="weaviate-bloom-bit-array-layout" data-kind="struct-layout" data-title="布隆位数组与哈希点亮：假阳性为什么不可避免"></figure>

### 假阳性从哪来

布隆只回答两种确定答案中的两种：「肯定不在」（任一位为 0，百分之百可信）与「可能存在」（k 位全 1，但可能是别的键把这 k 位点亮了）。设位数组 m 位、插入 n 个键、k 个哈希函数，某一位仍为 0 的概率约 `(1-1/m)^(kn)`，于是空过滤器被 n 个键误判为「可能存在」的概率约 `(1-e^(-kn/m))^k`。`NewWithEstimates` 在给定 n 与 0.001 时挑最优 k 与 m，把这个概率压到千分之一量级——不是零，因为把 m 加到无限才能消除碰撞，那等于不压缩。

所以读路径遇到「可能存在」不能当成「一定存在」，必须继续查段索引确认；而遇到「肯定不在」可以放心跳段。千分之一的假阳只让少数负查询退化成一次正常的段查找，不会答错——这正是过滤器能安全前置的前提。

### 尺寸权衡：`0.001` 固定，m 随段走

位数组越大，假阳率越低，但每段的 sidecar 也越大、加载期读入越多。Weaviate 把假阳率固定成 `0.001`，让 m 随 `KeyCount()` 线性增长：一个 1000 键的段与一个 100 万键的段用不同的位数组，但都承诺千分之一的误判。这条曲线是调参的依据——若把 `0.001` 改小，每个键要多花几位；改大则省内存但负查询更容易白开段。

<figure class="wiki-viz" data-viz="weaviate-bloom-false-positive-curve" data-kind="curve-plot" data-title="位数组每位键数增大时误判率下降、内存上升的权衡曲线"></figure>

## 数据结构长什么样

### `segment` 里的三个字段

```go
useBloomFilter        bool
bloomFilter           *bloom.BloomFilter
secondaryBloomFilters []*bloom.BloomFilter
```

`segment.go` 把这三个字段并排声明，注释把 bloom 的细节指向 bucket。`useBloomFilter` 是总开关：关掉时所有读路径的守卫直接短路，不测过滤器——这是「过滤器加速可选」的关键，关闭后逻辑仍然正确，只是负查询不再省 IO。主过滤器对应主索引键集合，`secondaryBloomFilters[i]` 对应第 i 个二级索引的键集合。

### sidecar 文件布局

| 偏移 | 长度 | 内容 | 来源 |
|---|---|---|---|
| 0 | 4 字节 | CRC32（小端 uint32） | `writeWithChecksum` 对第 4 字节起算 |
| 4 | 余下 | `bloom.BloomFilter` 序列化字节 | `bloomFilter.WriteTo` |

序列化字节内部是 `bitset.BitSet` 的二进制存储加两个 uint64 参数（位数组长度 m 与哈希函数个数 k），这正是 `getBloomFilterSize` 的计算口径。文件名：主索引 `%s.bloom`，二级索引 `%s.secondary.%d.bloom`，`%s` 是段主文件路径去掉扩展名（`.tmp` 段会去掉两层扩展名再补 `.tmp`）。

### 合并进 metadata 的形态

当桶配置开启 `writeMetadata` 时，主过滤器与二级过滤器不只写独立 sidecar，还会合并进 `.metadata` 文件（`segment_metadata.go`）：`loadMetaFromDisk` 先读 version（须等于 `MetadataVersion`），再依次用 `ReadBytesFromBufferWithUint32LengthIndicator` 读出 primaryBloom、netAdditions、各 secondaryBloom，最后 `initBloomFiltersFromData` 把它们 `ReadFrom` 回 `bloom.BloomFilter`。所以加载期有两条来源：独立 `.bloom` 文件，或 `.metadata` 里的内嵌字节——两条都带 CRC32 保护，且都可在损坏时重算。

### `bloomhash.Hash` 的四个 uint64

```go
type Hash [4]uint64
func Sum(key []byte) Hash
func Test(f *bloom.BloomFilter, h Hash) bool
```

`Sum` 用 `digest128.sum256(key)` 一次得 h1..h4；`Test` 按 bloom 的 k 逐个算 `loc := h[i%2] + i*h[2+(((i+(i%2))%4)/2)]` 并测 `set.Test(uint(loc % m))`。这份代码逐字复刻 `bits-and-blooms/bloom/v3` 的 murmur 与 location 公式，所以 `bloomhash.Test(f, bloomhash.Sum(key))` 与 `f.Test(key)` 等价，只是一个键可被多枚过滤器复用。

需要留意的是这份复刻带来的耦合边界：`bloomhash` 只认 v3.7.0 的 location 公式，一旦上游 bloom 库改动哈希派生方式，这里算出的位位置就会与 `Add` 时写进去的位置错开，导致本该答「可能存在」的键被误判成「肯定不在」——这是真正的假阴性，会丢数据。所以源码注释特意写明来源版本并附上游版权声明，等于把「必须与 bloom 库同版」这条约束钉在文件头。对读代码的人来说，这提醒了一件事：布隆的正确性建立在「Add 与 Test 用同一套哈希派生」之上，任何一边被单独改动都危险。

把这几种形态放在一起看，过滤器有两层结构：内存里是可直接测位的 `bloom.BloomFilter` 对象，磁盘上要么是独立 `.bloom` 文件、要么是 `.metadata` 里的字节段，两层之间通过 `WriteTo`/`ReadFrom` 与 CRC32 互转。构建期从段索引的键集合生成内存对象，加载期从磁盘字节恢复内存对象，二者都不触碰段主数据——这种「旁路派生」正是它可以随时丢弃重建的前提。

## 怎么实现的

### 第一步：段加载时决定用不用过滤器

`newSegment`（`segment.go`）先取 `cfg.useBloomFilter`，再按段大小决定驻留方式：若 `size > cfg.MinMMapSize` 或有内存压力、分配检查失败，就 `mmap.MapRegion` 映射文件，保留 `useBloomFilter` 的值；否则把段整个读进内存，并显式 `useBloomFilter = false`。理由很实际：段已在内存里，测过滤器省的 IO 不存在，反而多一次哈希与测位，所以小段直接查索引更快。接着 `parseHeader`、`initBloomFilters`。这一句把「过滤器是否为纯收益」做成了按驻留方式的动态决策。

### 第二步：加载或重算

`initBloomFilters(metrics, overwrite, existingFilesList)` 先 `initBloomFilter` 处理主索引，再按 `secondaryIndexCount` 循环 `initSecondaryBloomFilter(i)`。每一个都先看 `fileExistsInList`：`existingFilesList` 非空时按 basename 查表，空时退回 `fileExists`。文件在且 `overwrite=false` 时 `loadBloomFilterFromDisk()`；成功即返回。失败时 `canRecomputeSidecar(err)` 判断能否重算——校验失败或不存在就继续往下走 `computeAndStoreBloomFilter`，否则把错误抛上去。`overwrite=true` 时直接 `os.Remove` 旧文件再重算。这段逻辑让 sidecar 成为纯粹的加速数据：丢了他能自己长回来。

### 第三步：读路径的守卫——以 Replace 策略为例

`segment.get(key)`（`segment_replace_strategy.go`）开头先检查策略必须是 `StrategyReplace`，紧接着就是守卫：

```go
if s.useBloomFilter && !s.bloomFilter.Test(key) {
    return nil, lsmkv.NotFound
}
```

过了守卫才 `s.index.GetOffsets(key)` 拿偏移、拷贝数据、返回。守卫的位置在索引查找之前，这正是「省的是哪次 IO」的答案：省掉的是段索引的二分/跳表查找与段数据的读取，而不只是最后那点解码。`NotFound` 向上传递时，调用方（如 `bucket.Get`）会继续查更老的段；这里的「跳段」是「本段不参与」，不是「整个查询无结果」。

`segment.getBySecondary(pos, key)` 同构，只是测 `s.secondaryBloomFilters[pos].Test(key)`。

### 第四步：Collection / Inverted / RoaringSet 各自的守卫

- `segment_collection_strategy.go` 的 `getCollection` 与 `getCollectionBytes` 在策略检查后同样 `if s.useBloomFilter && !s.bloomFilter.Test(key) { return nil, lsmkv.NotFound }`，然后才 `s.index.GetOffsets(key)`。Set/Map/Inverted 三种策略共用这条路径。
- `segment_inverted.go` 的 `getInvertedNodeAndDocCount(key)` 是倒排词项查询的入口：策略须为 `StrategyInverted`，然后同一句守卫；失败返回 `segmentindex.Node{}, 0, false`，调用的 BM25 打分就当作本段无此词项，不打开倒排节点。注意它紧接着从节点前 8 字节读 posting doc count——这是 IDF 计算的输入，所以「跳段」同时影响 IDF 的分母，这个副作用在 f24 的 Blockmax 页里会再次出现。
- `segment_roaring_set_strategy.go` 的 `roaringSetGet` 与 `roaringSetMergeWith` 改用 `bloomhash.Test(s.bloomFilter, h)`，其中 `h` 是调用方用 `bloomhash.Sum(key)` 预计算的哈希。`roaringSetGet` 的注释点明 key 是 docID 的二进制编码（f21 讲过容器布局），对多个段要用同一枚键测多枚过滤器，所以复用哈希。守卫失败分别返回 `NotFound` 与 `nil`（不改动累加器）。

五条路径、两种测法（直接 `Test(key)` 与 `bloomhash.Test(hash)`），但守卫的形态一致：`useBloomFilter && !命中 → 提前返回`。这一行就是整页的核心机制。

### 第五步：校验与恢复串起来

`loadWithChecksum` 读整个文件（metered reader 记录观测），长度检查参数 `-1` 表示跳过，`len(data) < 4` 也判 `ErrInvalidChecksum`。CRC32 相等才把 `data[4:]` 交给 `ReadFrom`。坏文件在 `initBloomFilter` 里触发 `canRecomputeSidecar`，走进重算：重算用 `index.ForEachKey` 或 `AllKeys()` 重新 Add 全部键，再写回 sidecar（或 metadata）。

所以 sidecar 的生命周期是：段构建时算 → 落盘带校验 → 加载时校验 → 坏了重算 → 段合并时随旧段一起淘汰。它从不单独更新，因为段从不单独更新——不可变性是这套设计能成立的根基。

### 第六步：假阳的代价边界

当过滤器答「可能存在」而段里实际没有这个键时，读路径多付一次 `GetOffsets` 失败与 `reportIndexErr` 调用；在倒排路径上会被 `getInvertedNodeAndDocCount` 吞成 `false`（注释里还留着 `bm25-corruption-swallow` 的 TODO，说明不可读索引也会被吞成「无帖子」）。这是正确性无虞、性能偶有回退的典型形态：误判率 0.001 意味着千次负查询里约一次走完整查找，换来的是其余九百九十九次连段都不打开。


## 一次操作里数据怎么变

拿一个刚 flush 完成的 Replace 段（主索引有 1000 个键，其中含 `user:42`）走一遍，看键 `user:42`（存在）与 `user:999`（不存在）分别发生什么。

| 步 | 动作 | 过滤器状态 | `Test(user:42)` | `Test(user:999)` |
|---|---|---|---|---|
| 0 | 段构建完成 | `bloomFilter` 还未构建 | — | — |
| 1 | `KeyCount()` = 1000，`NewWithEstimates(1000, 0.001)` | 位数组全 0，k、m 已定 | 假（尚未 Add） | 假 |
| 2 | `ForEachKey` 把 1000 个键 Add 进去 | 每个键点亮 k 位 | 真 | 大概率假 |
| 3 | `WriteTo` + CRC32 写成 `.bloom` | sidecar 落盘 | 真 | 大概率假 |
| 4 | 段加载，`loadWithChecksum` 校验后 `ReadFrom` | 内存中的过滤器恢复 | 真 | 大概率假 |
| 5 | `get(user:42)` | 守卫放行 → `GetOffsets` → 读数据 | 真 | — |
| 6 | `get(user:999)` | 守卫拦下 → `NotFound`，不碰段索引 | — | 假 |

第 2 步的「大概率假」是最需要强调的：`user:999` 从未 Add，但它的 k 个位可能恰好被 1000 个真键点亮——概率约千分之一。若真的撞上，第 6 步会放行到 `GetOffsets`，得到一次查找失败；结果仍然正确，只是没省下 IO。第 4 步如果 sidecar 校验失败，`canRecomputeSidecar` 会让流程回到第 1、2 步重算，段数据本身不动。

对二级索引，同一张表里的 `user:42` 要换成 `secondaryBloomFilters[pos]`；对 RoaringSet，键换成 docID 的编码字节，哈希由 `bloomhash.Sum` 先算一次，再对每段调用 `bloomhash.Test`。

### 查一个二级索引键时的数据流

二级索引路径 `getBySecondary(pos, key)` 与主路径的区别只在测哪枚过滤器：`s.secondaryBloomFilters[pos].Test(key)`，而 `pos` 对应建段时登记的第 pos 个二级索引。假设 `status = shipped` 写在二级索引 0 上，那么查这个属性时：先测段 0 的 `secondaryBloomFilters[0]`，假则跳段；真才 `s.index.GetOffsets(key)` 取主索引偏移（二级索引最终仍映射到主索引的节点位置），再拷贝数据。二级索引过滤器让「属性过滤」也能享受跳段，而不只是主键点查。

### 假阳之后发生了什么

把第 6 步改成假阳场景：`user:999` 的 k 位恰好全被点亮，守卫放行，`GetOffsets(user:999)` 在段索引里查不到，返回 `lsmkv.NotFound`。这一段读路径与没有过滤器时完全相同，只是多付出一次 `Test`。在倒排路径上，这个失败由 `getInvertedNodeAndDocCount` 吞成 `false`，BM25 打分当作本段无此词项继续；在 Replace 路径上，`NotFound` 继续往更老的段传播。所以假阳的代价是「白跑一次精确查找」，不是「答错」。

### 从构建到跳段的一条完整因果链

整个机制可以压缩成一句话链：段不可变 → 键集合固定 → 构建期一次性 Add 全部键 → 位数组落盘带校验 → 加载期恢复同一枚位数组 → 读路径用同一套哈希测位 → 「肯定不在」可安全跳段。链条上任何一环断裂都会破坏正确性：键集合若变了却没重建过滤器会出现假阴性；Add 与 Test 用了不同哈希会全盘误判；sidecar 损坏若没被 CRC32 挡住也会误判。这三条风险分别由「段不可变」「bloomhash 复刻上游公式」「loadWithChecksum + 重算」挡住——理解这页，关键是理解这三条防线各自守在哪里。

### 小段为何关掉守卫

同一个段若 `size <= MinMMapSize` 且内存充足，`newSegment` 走 `io.ReadAll` 分支并设 `useBloomFilter = false`。上表第 5、6 步里 `Test` 两列都变成「不执行」：两次查询都直奔 `GetOffsets`。因为段已在内存，索引查找是内存中的二分，测过滤器反而多一轮哈希。这个开关让「布隆总是更快」的直觉失效——它只在段还在磁盘上、需要真实 IO 时才划算。

## 关键取舍

### 取舍一：每段一枚而不是共享一枚

共享一枚过滤器只需一份内存，但每次段变化都得重建，且无法定位到具体段。每段一枚让负查询能精确到「跳过哪几段」，代价是 sidecar 文件数随段数增长、加载期要逐段校验。LSM 的段本来就是不可变、批量更替的，把过滤器绑在段上正好复用这个生命周期。

### 取舍二：误判率固定 0.001，尺寸随段走

固定每键位数实现简单，但小段浪费、大段误判率失控；固定误判率让 `NewWithEstimates` 按 `KeyCount()` 每段单独算 m 与 k，代价是 sidecar 大小不固定、需要按段记录参数（m、k 随序列化字节一起存）。在「负查询多、段多」的检索场景，省下的 IO 远大于多出的那点内存。

### 取舍三：可重算的 sidecar 而非权威数据

过滤器不是唯一真相，`.db` 段文件才是。sidecar 丢了或坏了可以重算，这让加载路径敢用 `canRecomputeSidecar` 吞掉错误；代价是重算要遍历全部键（构建期 `ForEachKey` 或加载期 `AllKeys()`），在段很大时是一次可观的启动成本。换来的是运维上的韧性：派生索引的损坏不会让整库打不开。

### 取舍四：小段读入内存时关掉过滤器

这是「按驻留方式决定是否加速」的务实一笔。它让 `useBloomFilter` 不再是桶的固定属性，而是段加载期根据 `MinMMapSize`、内存压力、分配检查结果动态决定的值。代价是行为不那么直观：同一个桶里，大 mmap 段用过滤器、小内存段不用，排障时要先看段是怎么加载的。收益是不做无意义的哈希。

## 边界与常见误解

**误解一：以为布隆答「可能存在」就是「一定存在」。** 显然是错的——k 位全 1 可能是多个键碰撞点亮的。读路径必须继续查 `GetOffsets` 确认，`NotFound` 只来自「肯定不在」那一侧。

**误解二：以为布隆会产生假阴性。** 不会。段不可变、键只 Add 不删除、位数组只增不减，所以真存在的键 k 个位必然都是 1，`Test` 必然答真。假阴性只可能出现在「过滤器与段数据不同步」的损坏场景，而 CRC32 校验与重算路径正是为了挡住它。

**误解三：以为所有段都用过滤器。** 不是。小段走 `io.ReadAll` 分支时 `useBloomFilter = false`，守卫被短路；另外 `WithUseBloomFilter(false)` 可以在桶级关掉。关掉后读路径逻辑不变，只是不再提前跳段。

**误解四：以为 RoaringSet 直接调用 `bloomFilter.Test(key)`。** 不是。它用 `bloomhash.Sum` 预计算 `Hash [4]uint64`，再 `bloomhash.Test(f, h)`——因为同一枚 docID 键要测多个段的过滤器，复用一次 murmur3。两条实现等价，但写页/排障时要认准调用点。

**误解五：以为过滤器只在独立 `.bloom` 文件里。** 开启 metadata 时还会合并进 `.metadata`：`loadMetaFromDisk` 读 version、primaryBloom、netAdditions、各 secondaryBloom，`initBloomFiltersFromData` 解出过滤器。独立 sidecar 与内嵌字节是两条加载来源，都受 CRC32 保护。

**误解六：以为跳段等于「整个查询无结果」。** 不是。`lsmkv.NotFound` 或 `false` 只代表「本段不参与」，调用方会继续查更老的段并合并结果。布隆裁掉的是段，不是查询。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/segment_bloom_filters.go` | `initBloomFilters` | 主/二级过滤器加载或重算的总入口 |
| `adapters/repos/db/lsmkv/segment_bloom_filters.go` | `computeAndStoreBloomFilter` | `NewWithEstimates(count, 0.001)` + `ForEachKey` 构建 |
| `adapters/repos/db/lsmkv/segment_bloom_filters.go` | `writeWithChecksum` / `loadWithChecksum` | 头部 CRC32 与校验读 |
| `adapters/repos/db/lsmkv/segment_bloom_filters.go` | `getBloomFilterSize` | bitset 二进制存储 + 两个 uint64 |
| `adapters/repos/db/lsmkv/bloomhash/bloomhash.go` | `Sum` / `Test` | 复用 murmur3 与 bloom location 公式 |
| `adapters/repos/db/lsmkv/segment_replace_strategy.go` | `get` / `getBySecondary` | Replace 策略的跳段守卫 |
| `adapters/repos/db/lsmkv/segment_collection_strategy.go` | `getCollection` | Set/Map/Inverted 共用守卫 |
| `adapters/repos/db/lsmkv/segment_inverted.go` | `getInvertedNodeAndDocCount` | 倒排词项跳段，影响 IDF 输入 |
| `adapters/repos/db/lsmkv/segment_roaring_set_strategy.go` | `roaringSetGet` / `roaringSetMergeWith` | docID 键用 bloomhash 测多段 |
| `adapters/repos/db/lsmkv/segment.go` | `useBloomFilter` | 小段读入内存时置假 |
| `adapters/repos/db/lsmkv/segment_metadata.go` | `loadMetaFromDisk` | 从 `.metadata` 恢复过滤器字节 |
| `adapters/repos/db/lsmkv/segment_net_count_additions.go` | `canRecomputeSidecar` | 校验失败/文件缺失判为可重算 |
| `adapters/repos/db/lsmkv/bucket_options.go` | `WithUseBloomFilter` | 桶级开关 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)：`adapters/repos/db/lsmkv/` 下过滤器构建、加载与各策略读路径的出处。
- [bloom v3 包文档](https://pkg.go.dev/github.com/bits-and-blooms/bloom/v3)：`NewWithEstimates`、`Add`、`Test` 的误判率与参数推导。
- [Bloom Filters — Wikipedia](https://en.wikipedia.org/wiki/Bloom_filter)：假阳率公式、不可删除位的原因与典型权衡。
- [Weaviate LSM 存储设计文档](https://docs.weaviate.io/weaviate/architecture)：段、桶策略与不可变段在整体存储中的位置。

## 与主核 / AI 的关系

主核 `engine/db/` 的 LSM 路径没有对应的段级布隆过滤器：它的查询是直接走索引结构，没有「多段回溯、按段跳读」这一层。对照这一页，五条工程启示：

1. **负查询加速要先问「省的是哪次 IO」。** 布隆之所以在小段上被关掉，是因为段已驻留内存、没有 IO 可省。给 agent 设计缓存/过滤层时，先算清被省掉的操作是否真的昂贵，否则加速层本身就是开销。

2. **概率数据结构要配一条确定性退路。** `Test` 为假才跳段，为真必须继续确认——假阳只退化性能、不改答案。让 agent 用近似结构做「快速拒绝」时，必须保留精确路径作为真值来源，并把近似结果严格限定为「拒绝」一侧。

3. **派生数据要可重建、带校验。** sidecar 有 CRC32、丢了能重算、坏了不致命；这比「派生索引损坏就拒绝启动」更适合长期运行的检索服务。agent 的长期记忆索引也应遵守：可丢弃、可重建、重建不污染主数据。

4. **开关要跟着驻留状态走，而不是写死在配置里。** `useBloomFilter` 在段加载期按 `MinMMapSize` 动态决定，避免无意义的哈希。把「用不用加速」做成运行期决策，需要让决策依据（内存压力、大小阈值）可观测，否则排障时会以为过滤器始终生效。

5. **同一机制在不同策略上有不同的调用形态。** 五个读路径、两种测法（`Test(key)` 与 `bloomhash.Test(hash)`），语义一致但代码分散。让 agent 维护这类横切机制时，把「守卫」抽成单一入口比让每处各写一遍更安全——这与 faiss 把训练状态检查下放子类、基类一处不设关卡的教训正好相反。
