---
project: prometheus
feature: xor-chunk
title: XOR 块编码
page_type: feature
schema_version: 1
refs:
  - path: ./tsdb/chunkenc/xor.go
    symbols: [XORChunk, Appender]
---
## 一句话职责

`XORChunk` 把一条序列的浮点样本（时间戳 + float64 值）压成紧凑的位流：时间戳做 delta-of-delta，值做 Gorilla 风格的 XOR 差分。`tsdb/chunkenc/xor.go` 开头注明这段代码「largely written by Damian Gryski as part of https://github.com/dgryski/go-tsz」，并说明做了「modified to accommodate reading from byte slices without modifying the underlying bytes, which would panic when reading from mmapped read-only byte slices」的改动——这解释了为什么实现里读写状态都保存在迭代器/appender 对象里而不是字节流里。它只负责编码/解码一个 chunk 的样本，不负责 WAL、不负责查询、也不负责直方图（往 float chunk 追加 histogram 会直接 panic）。

## 机制是什么

chunk 的物理结构极简：`chunkHeaderSize = 2` 字节头存放样本数（`NumSamples()` 用 `binary.BigEndian.Uint16(c.Bytes())` 读出），后面是变长位流。`chunkAllocationSize = 128` 是初始容量，`chunkCompactCapacityThreshold = 32` 是压缩回收阈值：`Compact()` 在 `cap(c.b.stream) > l+32` 时重新分配恰好长度的切片，避免 chunk 长期持有多余内存。`NewXORChunk()` 用 `make([]byte, chunkHeaderSize, chunkAllocationSize)` 建 `bstream`。

时间压缩：`xorAppender.Append(_, t, v)` 按当前样本数 `num` 分支。第一个样本用 `binary.PutVarint(buf, t)` 写绝对时间戳，再用 `a.b.writeBits(math.Float64bits(v), 64)` 写完整 64 位值。第二个样本写 `tDelta = uint64(t - a.t)` 的 uvarint，再写值差分。第三个及以后写 `dod = int64(tDelta - a.tDelta)`（delta-of-delta）并按 `bitRange(dod, nbits)` 选择码长：`dod == 0` 只写 1 个 `zero` 位；`bitRange(dod, 14)` 写 `0b10` 前缀 + 14 位；`bitRange(dod, 17)` / `20` 写 `0b110` / `0b1110` + 对应位数；否则 `0b1111` + 完整 64 位。源码注释解释「Gorilla has a max resolution of seconds, Prometheus milliseconds. Thus we use higher value range steps with larger bit size.」

值压缩在 `xorWrite(b, newValue, currentValue, leading, trailing)`：`delta := math.Float64bits(newValue) ^ math.Float64bits(currentValue)`，为 0 写一个 `zero` 位；否则写 `one`，计算 `newLeading = bits.LeadingZeros64(delta)`、`newTrailing = bits.TrailingZeros64(delta)`，把 leading 钳到 31（`if newLeading >= 32 { newLeading = 31 }`）。若新旧窗口满足 `newLeading >= *leading && newTrailing >= *trailing`，复用旧窗口只写一个 `zero` + 有效位；否则写 `one` + 5 位 leading + 6 位 sigbits + 有效位。注释说明了为什么 sigbits 为 0 不需要编码：「we never need to encode 0 significant bits, since that would put us in the other case (vdelta == 0)」。

<!--CONT-->

## 怎么实现的

读取侧大量使用「直接看 bit buffer」的快路径。`xorIterator.Next()` 在 `numRead == 0` 读 varint 绝对时间 + 64 位值；`numRead == 1` 读 uvarint tDelta；`numRead >= 2` 先看 `it.br.buffer` 的最高位：若为 0 表示 `dod == 0`，注释原话「Fast path: for the most common case of regular scrape intervals, dod is 0 which is encoded as a single 0 bit. Check the bit directly from the buffer to avoid the loop and switch below.」；紧接着若值位也是 0，则「Super fast path: if the value is also unchanged (next bit is 0), we can skip the xorRead call entirely」。否则才走 4-bit 前缀循环解出 `d = 0b10/0b110/0b1110/0b1111` 并读相应位数。`readValue()` 同样先试「值未变」与「复用 leading/trailing」两条快路径，命中就直接 `math.Float64frombits` 返回，未命中才调 `xorRead(&it.br, &it.val, &it.leading, &it.trailing)`。这些快路径解释了为什么 Prometheus 对规整抓取间隔的样本压缩率极高。

写侧的一个重要约束在 `Appender()` 的注释：「It is not valid to call Appender() multiple times concurrently or to use multiple Appenders on the same chunk.」若 chunk 非空，它先用 `c.iterator(nil)` 迭代到末尾来恢复 appender 状态（`t/v/tDelta/leading/trailing`），并设置 `c.b.count = it.br.valid` ——注释说明「To get an appender we must know the state it would have if we had appended all existing data from scratch.」这使得从 mmap 只读字节切片恢复后仍能继续追加。`Iterator()` 的注释则允许「after it returns you can use an Iterator concurrently with an Appender or other Iterators」，读写并发边界被明确划清。

`NumSamples()` 读 2 字节头，写满时 `case math.MaxUint16: panic("chunk capacity exceeded")`。`AppendHistogram` / `AppendFloatHistogram` 两个方法直接 `panic("appended a histogram sample to a float chunk")`，`AtHistogram` / `AtFloatHistogram` 同理 panic——类型边界在编译期之外再以运行时断言保护。`bitRange(x, nbits)` 用 `-((1<<(nbits-1))-1) <= x && x <= 1<<(nbits-1)` 判断可表示范围，见 `docs/bstream.md`。

## 关键取舍

**源码事实：** `tsdb/chunkenc/xor.go`（576 行）常量 `chunkHeaderSize = 2`、`chunkAllocationSize = 128`、`chunkCompactCapacityThreshold = 32`；`type XORChunk struct { b bstream }`，`NewXORChunk()` 注释与实现使用 `make([]byte, chunkHeaderSize, chunkAllocationSize)`；`Appender()` 注释「It is not valid to call Appender() multiple times concurrently or to use multiple Appenders on the same chunk.」以及「To get an appender we must know the state it would have if we had appended all existing data from scratch.」；`Append()` 里 `case math.MaxUint16: panic("chunk capacity exceeded")` 与注释「Gorilla has a max resolution of seconds, Prometheus milliseconds. Thus we use higher value range steps with larger bit size.」`xorWrite()` 里 `Clamp number of leading zeros to avoid overflow when encoding.`、`if *leading != 0xff && newLeading >= *leading && newTrailing >= *trailing` 复用窗口；`xorIterator.Next()` 注释「Fast path: for the most common case of regular scrape intervals, dod is 0 which is encoded as a single 0 bit.」与「Super fast path: if the value is also unchanged (next bit is 0), we can skip the xorRead call entirely.」文件头注明代码源自 dgryski/go-tsz 并修改为支持只读 mmap 字节片。

**源码事实：** `XORChunk.Iterator()` 注释「Iterator() must not be called concurrently with any modifications to the chunk, but after it returns you can use an Iterator concurrently with an Appender or other Iterators.」`AppendHistogram` / `AppendFloatHistogram` / `AtHistogram` / `AtFloatHistogram` 均以 panic 拒绝直方图样本。`NumSamples()` 读 `binary.BigEndian.Uint16(c.Bytes())`；`Compact()` 在 `cap(c.b.stream) > l+chunkCompactCapacityThreshold` 时重新分配。

**架构推论：** 其一，「时间戳 dod + 值 XOR 双差分」对规整抓取几乎只写 1 位时间戳 + 1 位值，是 TSDB 压缩率的核心。其二，「快路径直读 bit buffer」把最常见的 0-bit/复用窗口分支从函数调用降为位运算。其三，「appender 通过迭代恢复状态」让只读 mmap 数据也能继续追加，契合块不可变但 head chunk 可写的混合模型。其四，「并发约束写在注释里」是 unsafe 位流读写的必要纪律。其五，「类型边界用 panic 守门」把错误提前到开发期而非污染数据。

而有一处主核明显更强：**主核的 TOAST 压缩是透明的、按列/按值自适应且带解压校验**（`pg_column_size`、`pgstattuple` 可观测），Prometheus 的 XOR 是硬编码针对浮点序列的专用编码，既不支持直方图，也没有版本演进位——`bitRange` 的分桶写死在代码里，文件格式变更需要全量迁移。专用换来的极致压缩率，牺牲的是通用性与可演进性。

对 agent 工程最直接的价值有五条。其一，**「针对数据形态做专用编码」**：agent 的高频事件可设计专用紧凑格式。其二，**「双差分 + 快路径」**：对规整流先识别最常见分支并位级优化。其三，**「只读数据可继续追加」**：mmap  Immutable 数据加增量状态的设计值得借鉴。其四，**「并发边界写进注释」**：agent 的共享缓冲要明确单写多读纪律。其五，**「类型错配用 panic 早暴露」**：agent 的强类型管道不要静默降级。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/chunkenc/xor.go` | `XORChunk` | XOR 编码 chunk（576 行） |
| `tsdb/chunkenc/xor.go` | `Appender` / `xorAppender.Append` | 时间 dod + 值 XOR 写入 |
| `tsdb/chunkenc/xor.go` | `xorWrite` | leading/trailing 窗口编码 |
| `tsdb/chunkenc/xor.go` | `xorIterator.Next` | 位级快路径读取 |
| `tsdb/chunkenc/xor.go` | `bitRange` | 14/17/20/64 位分桶判定 |
| `tsdb/chunkenc/xor.go` | `Compact` | 回收多余容量 |

## 参考

- [Prometheus 源码：tsdb/chunkenc/xor.go](https://github.com/prometheus/prometheus/blob/main/tsdb/chunkenc/xor.go)
- [Gorilla 论文：Compressing Time Series Data](https://www.vldb.org/pvldb/vol8/p1816-teller.pdf)
- [Prometheus 存储格式：chunk encoding](https://prometheus.io/docs/prometheus/latest/storage/)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

Prometheus 的 `XORChunk` 对应主核的 **页内元组压缩 + TOAST** 的极端特化版：主核按属性选择 `pglz`/`lz4` 并可能把大值外移到 TOAST 表，`XORChunk` 则针对「规律时间戳 + float64 值」固定用 delta-of-delta + XOR，压缩率极高但零通用性。主核的 `pg_column_size` / `pgstattuple` 让压缩效果可查询；`XORChunk` 只有 `NumSamples()` 和固定码表，没有「压缩率统计」。

**具体对照**：`XORChunk` 的 2 字节头 ≈ 主核页头中的 tuple 数量；`xorWrite` 的 leading/trailing 窗口 ≈ 主核 varlena 头部的压缩标志；`Appender()` 通过迭代恢复状态 ≈ 主核在已有页上追加元组前先校验页布局；`panic` 拒绝直方图 ≈ 主核类型系统的运行时保护。**主核更强的一处是通用性与可演进性**：TOAST 对任意类型透明，格式可版本化；XOR chunk 格式写死码表，直方图不得不另起 `HistogramChunk` 编码。

对 agent 工程的启示有五条。其一，**「按形态选编码」**：agent 的事件流若规整可用差分压缩。其二，**「位级快路径」**：高频解码路径先处理最常见分支。其三，**「追加状态从数据恢复」**：只读历史加增量写入的设计。其四，**「共享缓冲单写多读」**：并发边界要显式声明。其五，**「类型错配早失败」**：agent 的多模态管道不要让类型静默降级。
