---
project: weaviate
feature: segment-immutable-checksum
title: Segment 段文件：不可变布局、稀疏索引与校验和
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment.go
    symbols: [segment, newSegment, dataStartPos, dataEndPos, reportIndexErr, diskIndex]
  - path: adapters/repos/db/lsmkv/segmentindex/header.go
    symbols: [Header, HeaderSize, ChecksumSize, PrimaryIndex, SecondaryIndex, ParseHeader, IndexStart]
  - path: adapters/repos/db/lsmkv/segmentindex/segment_file.go
    symbols: [SegmentFile, WriteChecksum, ValidateChecksum, addHeaderToChecksum]
  - path: adapters/repos/db/lsmkv/segmentindex/disk_tree.go
    symbols: [DiskTree, descend, GetOffsets, corruptIndexf]
  - path: adapters/repos/db/lsmkv/segment_replace_strategy.go
    symbols: [get, getBySecondary, exists]
  - path: adapters/repos/db/lsmkv/segment_bloom_filters.go
    symbols: [loadWithChecksum, bloomFilterPath, ErrInvalidChecksum]
  - path: adapters/repos/db/lsmkv/segmentindex/header_version.go
    symbols: [SegmentV1, CurrentSegmentVersion, ChooseHeaderVersion]
---

# Segment 段文件：不可变布局、稀疏索引与校验和

## 先讲个场景

你打开一个分片目录，看到一地 `.db` 文件，每个都带一段看起来像时间戳的编号。你想知道一条对象是怎么从这些文件里被定位出来的——是直接从头扫到尾，还是有什么索引能跳着找。你又注意到有些段旁边还有 `.bloom`、`.metadata`、`.cna` 这些伴生文件，它们和主文件是什么关系？

更关键的一个疑点：这些 `.db` 文件自写入后就再也不改了吗？如果一条对象被删除，段文件是原地抹掉那一段字节，还是留个标记等以后重写？答案是后者——段是**不可变**的。删除只是往新段里追加一条墓碑，旧段原封不动；多个段靠「谁更新谁说了算」裁决。不可变性带来一个直接好处：读的时候完全不用加锁担心文件被改，代价是删除和覆盖都要等合并才真正回收空间。

但不可变也带来一个新问题：既然文件写出去后不碰了，怎么保证它在磁盘上没被 bitwise 损坏？答案在文件末尾的 CRC32 校验和——读段前先从头到尾算一遍，和文件尾的 4 字节比对，不符就整个段拒绝加载。这一页把段文件的物理布局、稀疏索引怎么跳读、布隆过滤器怎么快速否掉、以及校验和怎么守住「宁可失败不返回错数据」讲清楚。

<figure class="wiki-viz" data-viz="weaviate-segment-layout" data-kind="struct-layout" data-title="段文件从数据区、稀疏索引、伴生元数据到末尾校验和的字段布局"></figure>

## 一句话职责

`segment` 是一份写出去后不再修改的不可变 LSM 段：文件头 `Header`（16 字节，含层级、版本、策略与指向索引区的 `IndexStart`）后依次是按键排好序的键值数据区、稀疏索引树与二级索引区、末尾 CRC32 校验和；读时先用布隆过滤器否掉不可能的键，再用 `DiskTree.descend` 在稀疏索引里跳读到偏移，复制出节点解析，而 `newSegment` 在建段对象前先 `ValidateChecksum`——校验不符直接报错，绝不把损坏数据当正常结果返回。

## 机制是什么

### 段是不可变的：一次写入，多次读取

memtable 刷盘时把整张有序树写成一份段文件，此后不再改动。对象删除不修改旧段，而是往新 memtable → 新段追加一条墓碑；对象更新同样追加新值。于是同一个键可能在多个段里有多个版本，读的时候按段的新旧顺序查，最新段的版本优先，墓碑屏蔽更早段的值。段不可变让读路径彻底无锁：多个读者可以并发读同一份 `contents`（mmap）或 `pread` 同一文件，不用担心有人正在改。空间与多版本的代价由后台合并回收——多个小段归并成大段时丢弃过期版本与墓碑。

### 文件头：16 字节钉死整份文件的解释方式

`segmentindex.HeaderSize = 16`，布局是「2 字节 Level + 2 字节 Version + 2 字节 SecondaryIndices + 2 字节 Strategy + 8 字节 IndexStart」。`Header.WriteTo` 用 `byteops.ReadWriter` 按这个顺序写。这 16 字节是段文件的自描述契约：`Strategy` 决定用哪种游标解码，`SecondaryIndices` 决定有几棵二级索引，`IndexStart` 给出索引区起点——数据区就是从 `HeaderSize` 到 `IndexStart` 这一段。每份段都带着自己的头，读的时候先 `ParseHeader`，再按头里的信息解释后面的字节。

版本字段 `Version` 与校验和相关：`SegmentV1 = 1` 引入校验和支持，`ChooseHeaderVersion(checksumsEnabled)` 在开启校验时返回 1、否则返回 0。老段（版本 0）没有校验和，`newSegment` 只在 `header.Version >= SegmentV1 && cfg.enableChecksumValidation` 时才验证。这让校验成为**可选且向后兼容**的能力：新段可以带校验，老段照样能读。

### 数据区在前，索引在后

数据区从 `dataStartPos = HeaderSize` 开始，到 `dataEndPos = header.IndexStart` 结束——键值节点按键的顺序连续排布。每个 Replace 节点的形态在 `disk_tree.go` 的注释里写明：`[keyLen:4][key:keyLen][start:8][end:8][left:8][right:8]`，`start`/`end` 是该节点值在数据区的字节范围，`left`/`right` 是稀疏索引树里的子指针。索引区紧随数据区之后，由 `IndexStart` 指向。

倒排策略是例外：它有扩展头 `HeaderInverted`（`KeysOffset` 与 `TombstoneOffset`），`newSegment` 会用 `LoadHeaderInverted` 加载它，把数据区改成 `[KeysOffset, TombstoneOffset)` 这一段——倒排的帖子列表区与墓碑位图区分开存放。这是「策略决定物理布局」的又一个体现：通用段头之上，每种策略有自己的扩展结构。

### 稀疏索引：跳着找，不逐条扫

`DiskTree.descend(key, mode)` 是稀疏索引的核心。它不在每条记录上建索引，而是抽一部分键建一棵磁盘上的树，查找时沿树下降，几次跳转就把范围缩到某个节点，再读那个节点的 `[start,end)` 拿到值。`descend` 有三种模式：`descentEqual`（必须精确命中）、`descentGreaterThanEqual`（最小的大于等于）、`descentGreaterThan`（严格大于）——分别服务精确查、Seek 与 Next。

下降过程有防护：`steps > maxSteps` 时报 `corruptIndexf("cyclic child pointers...")`——子指针指回已访问节点会让下降无限循环，用步数上限挡住。8 字节的键（整数、日期、docID 编码）走快路径：等长键的字典序等于大端 uint64 的数值序，单次整数比较代替 `bytes.Compare`。下降在内存中的 `t.data` 上进行，键就地比较，不分配——这是段能用 mmap 支撑高并发读的关键。

### 布隆过滤器：先否掉不可能的键

`segment.get(key)` 的第一步不是查索引，而是 `if s.useBloomFilter && !s.bloomFilter.Test(key) { return nil, lsmkv.NotFound }`。布隆过滤器能对「键一定不在」给出确定答案——直接返回不存在，省掉一次索引下降。它对「可能存在」只能给概率答案，所以当 Test 为真时还是得走真正的索引定位。布隆过滤器体积很小，常驻内存，用来挡掉绝大多数不存在键的查询。它有独立的伴生文件（`.bloom`，二级索引各有自己的），加载时走 `loadWithChecksum`——连伴生文件也带校验。

### 校验和：整文件 CRC32，读前必验

`WriteChecksum()` 在段写完时调 `addHeaderToChecksum()` 把头也纳入哈希（注释：头最后加进校验），再把 CRC32 写到文件尾部。读段时 `newSegment` 调 `ValidateChecksum(size, headerSize)`：用 `integrity.NewCRC32Reader` 从文件头开始流式读整个数据区，再读尾部 4 字节校验和比对；不符返回 "invalid checksum"，`newSegment` 包装成 `validate segment "<path>": invalid checksum` 直接失败——**段根本不会被加载**，更谈不上返回错数据。这是「宁可失败不可返回错数据」的物理落地。

### 不可变带来的读取纪律：复制一次

`segment.get` 查到偏移后不直接返回 mmap 里的切片，而是 `contentsCopy := make([]byte, end-start)` 复制一份再解析。注释详述原因：段可能被合并移除，若把 mmap 切片直接交给上层，合并后那段内存失效，读取会 SEGFAULT（还挂了 GH issue 1837）。所以段虽然不可变，读出的值仍要复制一次以脱离段的生命周期。这是不可变设计的一个反直觉细节——不可变省的是写锁，不是内存所有权。

<figure class="wiki-viz" data-viz="weaviate-segment-space-scale" data-kind="space-scale" data-title="段内数据区、稀疏索引、布隆过滤器与校验和的空间占用比例"></figure>

## 数据结构长什么样

### `segment` 结构体的字段分组

`segment` 持有：`path`、`level`、`version`、`strategy`、`secondaryIndexCount`——来自文件头的元数据；`dataStartPos`/`dataEndPos`/`segmentStartPos`/`segmentEndPos`——数据区与索引区边界；`contents []byte` 与 `contentFile *os.File`——mmap 内容或文件句柄；`index diskIndex` 与 `secondaryIndices []diskIndex`——主键树与各二级树；`bloomFilter`/`secondaryBloomFilters`——布隆过滤器；`invertedHeader`/`invertedData`——倒排扩展；`refCount atomic.Int64`、`deleteMarkerSuffix`、`segmentFileSuperseded`——生命周期与并发控制。

`diskIndex` 是一个接口（`Get`/`GetOffsets`/`Seek`/`Next`/`AllKeys`/`Contains` 等），`DiskTree` 是它的实现。把索引抽象成接口让段能按策略换索引实现，而读路径只需要「给键拿偏移」这一个动作。

### 伴生文件：主段之外的四类边车

`segmentConfig` 与 `segment_metadata.go` 显示，段除了主 `.db` 文件，还可能有：`.bloom`（布隆过滤器）、每棵二级索引一份 bloom、`.cna`（count net additions，相对下层的净增计数）、`.metadata`（把 bloom + cna 打包）。`segment_metadata_test.go` 的用例列出组合：只有 `.db`、`.db`+`.bloom`、`.db`+`.bloom`+`.cna`、或全部打包进 `.metadata`。这些边车都是**派生的**——丢了能从主段重建（`overwriteDerived` 配置控制是否重建）。段是不可变的，派生文件更是一次生成多次读。

### 校验和的两处落点

校验和出现在两个层次：主段文件尾部一个（`WriteChecksum`/`ValidateChecksum`，版本 1 才有）；伴生文件头部 4 字节（`loadWithChecksum` 读前 4 字节作校验、其余算 `crc32.ChecksumIEEE` 比对）。前者是链式读整个数据区、最后把头也算进去；后者是简单的「头 4 字节 + 剩余内容」校验。两者都返回 `ErrInvalidChecksum`，让损坏的派生文件不会被当真。

### 段头里的策略是持久化契约

`Strategy` 字段被写成 `uint16` 存进头，`ParseHeader` 解析后 `newSegment` 立刻 `CheckExpectedStrategy(header.Strategy)`——不认识的策略报「unsupported strategy in segment」。这和第 13 页讲的 `SegmentStrategyFromString` 遇未知策略 `panic` 一脉相承：策略是写进文件格式的，不是运行时标签。读一个老版本段能知道它用什么策略编码，才能选对游标。

### 一个读请求会碰到的数据结构全景

把上面几组字段放到一次读的语境里，能看清它们如何分工。`segment` 对象本身是「解释这份文件的上下文」：头给出策略与边界，`contents` 是 mmap 映射的字节，`index` 与 `secondaryIndices` 是把索引区字节解释成树之后的对象，`bloomFilter` 是常驻内存的近似判据。一次 `get` 先问 `bloomFilter`（在不在的粗判），再问 `index`（精确的偏移），再从 `contents` 的偏移复制出节点——三者分别回答「可能吗」「在哪」「内容是什么」三个问题。

`diskIndex` 接口把「索引」抽象成一组查询能力，其中 `GetOffsets(key)` 是热路径最常用的：它只返回载荷的 `[start,end)`，不构造 `Node` 对象，省掉一次键值拷贝。`Get`/`Seek`/`Next` 则用于需要键本身的游标场景（范围扫描、合并归并）。`diskIndex` 的实现要能区分三种「没有」：`NotFound`（键确实不在）、正常命中、以及损坏错误——`contains` 与 `get` 的注释反复强调「把读取错误当成不存在会丢掉段里实际持有的键」，这是段层错误处理的核心纪律。

### 段的生命周期字段

`refCount atomic.Int64` 记录还有多少读者持有这个段；合并完成、旧段被移除时，要等引用归零才能真正释放 mmap。`deleteMarkerSuffix` 是合并期间给待删段加的标记后缀——带这个后缀的段在挂载循环里被删掉而不是打开，保证「合并中断」不会留下一个半删段被误读。`segmentFileSuperseded` 标记 `.db` 被新段原地覆盖的情况，此时 drop 流程不再去找 `.deleteme` 副本。这三个字段都服务于「段不可变但生命周期可变」这一矛盾：内容不动，但谁来读、何时删是要精确管理的。

## 怎么实现的

### 第一步：写段时定好头与数据区

`memtable.writeSegmentTo` 写 `.db.tmp`：先按策略调 `flushDataReplace` 等写数据区、收集 `keys []segmentindex.Key`，再 `WriteIndexes` 写稀疏索引与二级索引、`WriteChecksum` 写尾部校验、`f.Sync()`、`os.Rename(tmp, final)`、fsync 父目录。段头由 `Header{Level: 0, Version: ChooseHeaderVersion(...), Strategy: ...}` 序列化到文件开头——新段总是 level 0，`IndexStart` 在数据写完后回填。写临时文件再改名的顺序保证崩溃时不会留下半截段被加载。

### 第二步：`newSegment` 打开并校验

`newSegment(path, logger, metrics, existsLower, cfg)` 读文件内容，`ParseHeader(contents[:HeaderSize])` 解析头，`CheckExpectedStrategy` 验策略。接着若 `header.Version >= SegmentV1 && cfg.enableChecksumValidation`，seek 回文件头、构造 `SegmentFile`、调 `ValidateChecksum(size, headerSize)`——倒排策略的 headerSize 还要加上 `HeaderInvertedSize`。任一失败直接返回错误，段对象不会被构造出来。这是读路径的第一道门：损坏的段在加载阶段就被挡下。

### 第三步：切出数据区边界并建索引

校验通过后，`dataStartPos := HeaderSize`、`dataEndPos := header.IndexStart`（倒排策略改用扩展头的偏移）。代码检查 `IndexStart > len(contents)` 报 `ErrCorruptIndex: index starts at X, past the segment`；检查 `dataEndPos < dataStartPos || dataEndPos > IndexStart` 报 `data section [...] ends outside the index`。然后 `NewDiskTreeWithValueBounds(primaryIndex, dataStartPos, dataEndPos)` 用索引区字节建树，节点里的偏移被这个边界约束。二级索引逐棵用 `header.SecondaryIndex(contents, i)` 切出字节、分别建 `DiskTree`。

### 第四步：布隆过滤器与派生元数据

若 `metadataRead` 为假（没有打包的 `.metadata`），`newSegment` 按配置 `initBloomFilters` 与 `initCountNetAdditions`。`loadWithChecksum` 加载 `.bloom` 文件并校验——文件里前 4 字节是校验和、`crc32.ChecksumIEEE(data[4:])` 算实际值，不符返回 `ErrInvalidChecksum`。`bloom.NewWithEstimates(count, 0.001)` 用的误判率是 0.1%——每千次「不存在」的查询约有一次误判成「可能存在」，多走一次索引下降。

### 第五步：读路径一次 get 的完整流程

`segment.get(key)`：验策略是 Replace → 布隆过滤器否掉不存在 → `s.index.GetOffsets(key)` 拿 `[start,end)`，NotFound 直接返回、`reportIndexErr` 包装其他错误 → `contentsCopy := make([]byte, end-start)`、`s.copyNode` 复制节点 → `replaceStratParseData` 解析出值 → 返回。`getBySecondary(pos, key, buffer)` 类似，但查的是 `s.secondaryIndices[pos]` 与 `secondaryBloomFilters[pos]`，且检查 `pos >= len(secondaryIndices)` 报「no secondary index at pos」。布隆 → 索引 → 复制 → 解析，四步就是一次段内定位的全部。

### 第六步：校验不符时 pointeur 拒绝

`reportIndexErr` 是关键的分叉：当索引返回的错误是 `lsmkv.IsNotFound` 时，`get` 返回正常的 NotFound；其他错误（包括 `ErrCorruptIndex`）交给 `reportIndexErr`——它用 `corruptIndexReportOnce` 保证一份损坏段只记一条日志，然后返回错误。`segment_group_cleanup.go` 对 `ErrCorruptIndex` 有专门处理：清理时跳过损坏段而不是整桶崩掉。于是「校验不符」有两个落点：加载期 `ValidateChecksum` 失败直接拒绝打开段；读取期索引损坏经 `reportIndexErr` 报错、按策略跳过或上抛。两条都坚持「不返回可能错的数据」。

### 第七步：一次读穿过段组的定位

把链路串起来：桶的 `Get` 先 `GetConsistentView` 固定 active/flushing/段组 → 内存表查不到 → 段组按新旧顺序逐个 `segment.get` → 每段先布隆否掉 → `DiskTree.descend` 跳读定位 → 复制节点 → 解析返回值 → 最新版本命中即返回。段不可让读无锁，但每次复制保证值脱离段的生命周期；校验保证段内容可信；稀疏索引保证定位是 O(log n) 跳读而非全扫。

<figure class="wiki-viz" data-viz="weaviate-segment-checksum-flow" data-kind="flow-chart" data-title="校验和不符时拒绝加载段与读取期索引损坏的分叉流程"></figure>

## 一次操作里数据怎么变

以一次 Replace 段的加载与读 `get(k)` 为例，只看 `contents`、`header`、`index`、`bloomFilter`、`contentsCopy` 与返回：

| 步 | 动作 | 状态 | 结果 |
|---|---|---|---|
| 0 | 刷段落盘 | `.db.tmp` 改名成 `.db`，尾部写 CRC32 | 段文件完整 |
| 1 | `newSegment` 读头 | `ParseHeader` 得 Level/Strategy/IndexStart | 头解析成功 |
| 2 | `ValidateChecksum` | 流式算 CRC32，比对尾部 4 字节 | 一致才继续 |
| 3 | 切数据区、建索引 | `dataStartPos=16`、`dataEndPos=IndexStart` | `DiskTree` 建好 |
| 4 | 加载布隆 | `loadWithChecksum(".bloom")` | 常驻内存 |
| 5 | `get(k)` | 布隆 Test 通过 → `descend` 定位偏移 | 拿到 `[start,end)` |
| 6 | 复制并解析 | `contentsCopy` → `replaceStratParseData` | 返回 v |

`contentsCopy` 这一步看似多余，实则是整条读链路里唯一的所有权切分点。`copyNode` 按 `[start,end)` 从 mmap 里精确复制一个节点的字节，之后 `replaceStratParseData` 在副本上解析——从这里往后的值不再依赖段的存活。若不复制，段组在读期间可以拿 `maintenanceLock` 挡住合并，但读一旦返回、锁一释放，合并就可能移除段并 unmap 那片内存；上层持有切片再访问就是 SEGFAULT。复制把「读时的短暂一致性」变成「返回后的长期所有权」，代价是一次拷贝。

二级键查询 `getBySecondary(pos, key, buffer)` 走的是同一条四步路径，只是换成了 `secondaryIndices[pos]` 与 `secondaryBloomFilters[pos]`，并且多一道 `pos >= len(s.secondaryIndices)` 的越界检查。调用方传入 `buffer` 作为复用缓冲，避免在高频二级键查询里反复分配——这是热路径上的优化，与正确性无关，但说明段读的每次分配都被认真计算过。

### 校验失败的两种时刻

若第 2 步 CRC32 不符，`ValidateChecksum` 返回 "invalid checksum"，`newSegment` 包装成错误直接返回——段对象不存在，桶打开失败或该段被跳过。若段加载成功但在第 5 步索引返回 `ErrCorruptIndex`（比如子指针成环触发 `corruptIndexf`），`get` 经 `reportIndexErr` 返回错误而非错误的数据，清理时按 `ErrCorruptIndex` 跳过该段。两个时刻都贯彻同一原则：不确定就失败，不拿可疑字节当答案。

### 删除与覆盖如何体现在段上

段本身不变。删除 k 不修改含 k 的旧段，而是往新段追加 `tombstone: true` 的节点；覆盖 k 追加新值节点。读时段组按新旧查，最新段的墓碑命中就返回「已删除」，屏蔽旧值。空间回收发生在合并：多个段归并时，最老段参与且 `cleanupTombstones` 为真时墓碑与旧值一起丢弃。这张时间表把「不可变」的收益（读无锁）与代价（延迟回收）写成可核对的状态序列。

## 关键取舍

### 取舍一：不可变段 + 合并回收，而非原地修改

段写出去后不改，读完全无锁、可 mmap 并发；代价是删除与更新只追加新版本，空间与读放大要等合并才收敛。**用「读简单 + 延迟回收」换掉了「空间即时回收」**——这是 LSM 树写友好、读可控的根本。

### 取舍二：稀疏索引而非全量索引

只对部分键建树，索引区只占文件一小部分，能常驻内存；代价是每次定位要在树里下降几跳，比哈希的一次定位慢。**用「几跳树下降 + 小索引」换掉了「全量内存的哈希定位」**——段越大这个取舍越划算。

### 取舍三：校验默认可选，版本向后兼容

只有版本 1 且 `enableChecksumValidation` 为真才校验，老段照读。好处是升级平滑、新段默认带保护；代价是老段仍可能藏着静默损坏。**用「向后兼容」换掉了「所有段强制校验」**——这是既有数据不中断的务实选择。

### 取舍四：读出必须复制一次

mmap 的值复制一份再交给上层，避免合并移除段后 SEGFAULT。代价是每次读多一次拷贝，换来值脱离段生命周期、上层可自由持有。**用「一次拷贝」换掉了「读与段生命周期的耦合」**——不可变没有省掉所有权管理，只是把它挪到了读出口。

## 边界与常见误解

**误解一：以为段是不可变就等于读出的切片可以长期持有。** 不是。`segment.get` 明确复制一份——合并移除旧段后，直接返回 mmap 切片会 SEGFAULT（GH issue 1837）。不可变省的是写锁，不是所有权。

**误解二：以为段头是固定 8 字节。** `HeaderSize = 16`：Level/Version/SecondaryIndices/Strategy 各 2 字节，加 8 字节 IndexStart。倒排策略还有额外的 `HeaderInverted` 扩展头。

**误解三：以为所有段都做校验。** 只有 `Version >= SegmentV1` 且 `enableChecksumValidation` 为真时才 `ValidateChecksum`。老段（版本 0）没有校验和，照常读。

**误解四：以为布隆过滤器说"可能存在"就一定能查到。** 布隆只有 0.1% 的假阳性率——「一定不存在」是确定的，「可能存在」还得走真实索引定位，可能扑空。

**误解五：以为校验失败会让整个桶崩溃。** 加载期失败段不建对象；读取期 `reportIndexErr` 报错，清理时 `ErrCorruptIndex` 被跳过。都不返回可疑数据，但不至于让正常段一起挂掉。

**误解六：以为稀疏索引是哈希。** 它是磁盘上的树 `DiskTree.descend`，键就地比较不分配；8 字节键走大端整数比较快路径。子指针成环时用 `maxSteps` 挡住死循环。

**误解七：以为 `segment` 里只有一个索引。** 它有一个主键树加零到多个二级索引树（`secondaryIndices []diskIndex`），各有独立布隆过滤器。二级索引越界在 `getBySecondary` 里显式拒绝。

**误解八：以为派生文件丢失就得重建整段。** `.bloom`/`.cna`/`.metadata` 都是从主段派生的，丢了可以重算（`overwriteDerived` 控制），主 `.db` 文件本身才是不可变真相。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/segmentindex/header.go` | `Header` / `HeaderSize` | 16 字节文件头与字段布局 |
| `adapters/repos/db/lsmkv/segmentindex/header.go` | `IndexStart` / `PrimaryIndex` | 数据区边界与索引区定位 |
| `adapters/repos/db/lsmkv/segmentindex/segment_file.go` | `WriteChecksum` / `ValidateChecksum` | 段尾部 CRC32 的写与读前校验 |
| `adapters/repos/db/lsmkv/segmentindex/disk_tree.go` | `DiskTree` / `descend` | 稀疏索引跳读定位 |
| `adapters/repos/db/lsmkv/segment.go` | `newSegment` | 加载时校验、切边界、建索引 |
| `adapters/repos/db/lsmkv/segment_replace_strategy.go` | `get` / `getBySecondary` | 布隆→索引→复制→解析的读流程 |
| `adapters/repos/db/lsmkv/segment_bloom_filters.go` | `loadWithChecksum` | 伴生文件的校验加载 |
| `adapters/repos/db/lsmkv/segmentindex/header_version.go` | `SegmentV1` / `ChooseHeaderVersion` | 校验的版本门控 |

## 参考

- [Weaviate 官方仓库：lsmkv segment](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`segment.go`、`segmentindex/` 下段格式与索引的全部源码。
- [Weaviate 文档：存储架构](https://docs.weaviate.io/weaviate/architecture/storage)：不可变段、稀疏索引与校验和的对外说明。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：不可变 SSTable 与稀疏索引的理论基础。
- [Bloom Filter 原理](https://en.wikipedia.org/wiki/Bloom_filter)：布隆过滤器假阳性与负查询快速拒绝的数学基础。

## 与主核 / AI 的关系

主核 `engine/db/` 的页式存储用 B+ 树原地修改，Weaviate 的段用不可变 SSTable + 稀疏索引。对照这一页，五条工程启示：

1. **不可换来的无锁读要配所有权纪律。** 段不可变让读无锁，但 mmap 切片必须复制一次才安全——「不可变」不等于「值可长期持有」，所有权的边界要显式画出来。
2. **稀疏索引是空间与定位速度的经典折中。** 只索引部分键、常驻内存、几跳下降——数据量越大越划算，是磁盘结构中反复出现的模式。
3. **校验要在加载期而非使用期做。** `newSegment` 在读之前先 `ValidateChecksum`，损坏段根本不进内存——把「数据可信」变成加载门槛，比在使用处处处设防更可靠。
4. **可选校验 + 版本门控让升级平滑。** 新段带校验、老段照读——给已落盘格式加保护时，向后兼容往往比强制全量校验更重要。
5. **失败要显式，不返回可疑值。** 校验不符直接报错、`ErrCorruptIndex` 被跳过——对 agent 的检索系统，宁可返回「数据损坏」也不能静默返回错向量，否则错误会沿链路被当成真相放大。
