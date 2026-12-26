---
project: tantivy
feature: ram-directory-memory-accounting
title: "只换未终结的写者那一笔内存账：按容量而非长度、凑够一万字节才上报、丢弃时自动回吐"
page_type: feature
schema_version: 2
refs:
  - path: src/directory/ram_directory.rs
    symbols: [MEMORY_USAGE_UPDATE_THRESHOLD, MemoryUsageTracker, shared_usage, reported_bytes, unreported_bytes, add, release, VecWriter, is_finished, total_mem_usage, persist, active_writer_mem_usage, terminate_ref, Write, write, flush, InnerDirectory, exists, delete, watch]
---

# 只换未终结的写者那一笔内存账：按容量而非长度、凑够一万字节才上报、丢弃时自动回吐

## 先讲个场景

内存目录把所有索引文件放在 `Vec<u8>` 里。一个写者正在追加数据时，这段缓冲区**尚未成为文件**——但它已经真实占着内存。若只统计「已完成文件的总字节」，一个正在被大量写入的索引会显示「几乎不占内存」。

于是需要**两笔账**：已完成文件的长度之和（读时算），加上**尚未终结的写者占用**（写者自己记）。

第二笔账的难点在于：写者数量可变、每个写者的增长是**跳变的**（`Vec` 扩容一次可能翻倍），而每次写入都去原子地累加会让记账本身成为开销。这段代码用三个机制解决：**按容量记账、攒够一万字节再上报、丢弃时自动回吐**。


第三层麻烦是**可见性**。内存目录有「已完成文件」与「进行中写者」两套状态，而「文件存在吗」这个问题对两者都成立。若只用一张表，「正在写」就会被误判为「不存在」，调用方会去读一个 404。
## 一句话职责

`MemoryUsageTracker` 每个写者一个，持两个计数（已上报字节、待上报字节）与一个共享原子总量；`add(n)` 把 `n` 记进待上报，达到一万字节就把整笔加进共享总量；`release()` 只减已上报的部分；`Drop` 调 `release`。`RamDirectory::total_mem_usage()` 把「已完成文件总长」与「活跃写者占用」相加。

## 机制是什么

### 按容量记账，不是按长度

```
fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
    self.is_finished = false;
    let previous_capacity = self.data.get_ref().capacity();
    self.data.write_all(buf)?;
    let capacity = self.data.get_ref().capacity();
    self.memory_usage.add(capacity - previous_capacity);
    Ok(buf.len())
}
```

**两次 `capacity()` 之差才是这次写入真实多占的内存。** 若改用 `buf.len()` 记账，写入一万字节到一个已经预留了两万字节容量里，账上会多记一万而实际一个字节都没多占。

反过来，**缩短不会减少容量**：`Vec::truncate` 或 `clear` 之后容量还在，于是这里也不减——**口径一致**。

代价是**容量增长是跳变的**：一次写入可能让容量翻倍，于是那一笔上报可能远大于实际写入量。这是「准确反映真实占用」换来的代价。

### 一万字节的阈值：把原子操作摊薄

```
const MEMORY_USAGE_UPDATE_THRESHOLD: usize = 10_000;

fn add(&mut self, num_bytes: usize) {
    self.unreported_bytes += num_bytes;
    if self.unreported_bytes >= MEMORY_USAGE_UPDATE_THRESHOLD {
        self.shared_usage.fetch_add(self.unreported_bytes, Ordering::Relaxed);
        self.reported_bytes += self.unreported_bytes;
        self.unreported_bytes = 0;
    }
}
```

**这是本段最值得学的一处。** 一次 `fetch_add` 在共享缓存行上会产生竞争；若每次写入都做一次，多个写者会互相拖慢。凑够一万才做一次，就把原子操作次数**降到写入次数的三分之一或更少**（取决于单次写入大小）——**而 `Ordering::Relaxed` 进一步去掉了栅栏成本**，因为这条计数只用于「估算」，不需要跨线程顺序保证。

文档注释把这条近似明确写了出来：`total_mem_usage` 的说明是「Active writer allocations are reported in 10 kB increments.」——**「估算」这个词和「一万字节一跳」这个粒度都属于公开契约**。

<figure class="wiki-viz" data-viz="tantivy-f27-memory-usage-threshold" data-kind="state-diff" data-title="两个计数，一个阈值"></figure>

### 释放只减已上报的，待上报的直接丢

```
fn release(&mut self) {
    if self.reported_bytes > 0 {
        self.shared_usage.fetch_sub(self.reported_bytes, Ordering::Relaxed);
        self.reported_bytes = 0;
    }
    self.unreported_bytes = 0;
}
```

**这两句的顺序与语义是要点**：已上报的部分**必须减回去**（因为它已经进了共享总量），待上报的部分**直接从账上抹掉**（因为它从未进过共享总量，减了就会让总量变负）。

若把两句写成对称形式（都 `fetch_sub`），就会在「只写过几百字节就终结」的写者上把共享总量减成负值——而 `usize` 的减法下溢会让总量变成一个巨大的数。

这条区分是本段的**唯一正确性关键**，而它没有被注释特别强调。


把这四条放在一起看，这段代码解决的是同一个问题的四个面：**如何在一个「内容都在内存里」的目录上，把真实占用、写入可见性与异常收尾都表达清楚**。四个面各用一个极小的机制：容量差、阈值上报、两张表、丢弃时回吐。
## 数据结构长什么样

### 三个字段，两种生命周期

| 字段 | 类型 | 生命周期 |
|---|---|---|
| `shared_usage` | `Arc<AtomicUsize>` | 与目录同寿，跨所有写者共享 |
| `reported_bytes` | `usize` | 每个写者一个，随 `add` 增长、随 `release` 清零 |
| `unreported_bytes` | `usize` | 每个写者一个，`add` 累加、达阈值后清零 |

**`Arc<AtomicUsize>` 是这一族里唯一跨写者共享的东西**——它被 `VecWriter::new` 从 `RamDirectory` 里 `Arc::clone` 出来。于是记账的三个状态被分成「共享一笔」与「本地两笔」，**本地两笔只在写者自己的线程上动，不需要原子操作**。

这条分层是性能的关键：若三个字段都放进共享结构，每次写入都要加锁或原子操作；现在只有跨过阈值时才碰共享。

### `is_finished` 与 `Drop` 的告警

`VecWriter` 的 `is_finished` 初值是 **`true`**（新建时算已完成），第一次 `write` 把它置为 `false`，`terminate_ref` 再置回 `true`。

这条反向初始化让 `Drop` 能区分两种情形：**从未写过就丢弃**（`is_finished` 仍是 `true`，静默）与**写了却没终结就丢弃**（`false`，打 `warn!`）。

告警文案很直接：「You forgot to terminate {:?} before its writer got Drop. Do not rely on drop. This also occurs when the indexer crashed, so you may want to check the logs for the root cause.」——**它承认了两条来源**：调用方漏写终结，或者索引器崩了。

而 `Drop` 里还有一句 `fs.active_writers.remove(&self.path)`——**无论是否告警，都要把这条路径从活跃写者集合里摘掉**，否则目录会永久认为「有写者正在写这个文件」。

<figure class="wiki-viz" data-viz="tantivy-f27-writer-state-machine" data-kind="flow-chart" data-title="写者的三个状态与两条收尾路径"></figure>


### 为什么共享的只有一笔

`MemoryUsageTracker` 被设计成「共享一笔 + 本地两笔」，而这三笔的划分**不是按语义而是按访问频率**。

`shared_usage` 每次跨过阈值才会被碰一次，所以用 `Arc<AtomicUsize>`；`reported_bytes` 与 `unreported_bytes` 每次写入都会被读写，所以**留在本地**——若把它们也放进共享结构，每次写入都要取一次锁或做一次原子操作，记账成本会超过记账本身。

这条划分带来一个副作用：**同一时刻不同写者的 `reported_bytes` 之和可能小于 `shared_usage`**（还有待上报的部分没进去），也可能在释放的瞬间短暂大于（`fetch_sub` 与本地清零之间）。**总量因此是「近似」而非「精确」**，而文档注释把这一点写进了公开契约。

对比一个「每次写入都精确更新共享总量」的实现：那样总量精确，但多个写者会在这一个缓存行上反复竞争。**「近似 + 低频更新」是并发记账里唯一实用的选择。**

`MemoryUsageTracker` 没有任何方法返回自己的账——**它只有一个 `add`、一个 `release`、一个隐式的 `Drop`**。三笔账都不是公开可读的，唯一的出口是目录级的 `total_mem_usage`。
## 怎么实现的

### 写可见性：只有终结后文件才出现

`InnerDirectory` 有**两张表**：`fs: HashMap<PathBuf, FileSlice>`（已完成文件）与 `active_writers: HashSet<PathBuf>`（进行中路径）。

写者创建时把路径插进 `active_writers`，数据全在写者自己的 `Cursor<Vec<u8>>` 里；**只有 `terminate_ref` 才把 `Vec` 取出来、`shrink_to_fit`、插进 `fs`**。

于是 `open_read` 对「正在写的文件」会返回 `FileDoesNotExist`——**这正是模块文档说的「Writes are only made visible upon terminating the writer.」**

`exists()` 则两边都查：

```
fn exists(&self, path: &Path) -> bool {
    self.fs.contains_key(path) || self.active_writers.contains(path)
}
```

**两条表的分工很清楚**：`fs` 回答「内容在哪」，`active_writers` 回答「有谁在写」。前者参与读取，后者只参与存在性判断与告警清理。

### `terminate_ref` 的六步

1. `std::mem::take(self.data.get_mut())` 把缓冲区取走（留下一个空 `Cursor`）；
2. `shrink_to_fit()` **把容量压到长度**——于是「终结后这个写者占的内存降为零」，而这份内存转移到了文件里；
3. 加写锁；
4. `active_writers.remove(&self.path)`；
5. `write_owned(path, data)` 把数据插进 `fs`；
6. `is_finished = true` 并 `memory_usage.release()`。

**第 2 步与第 6 步是配套的**：`shrink_to_fit` 让写者不再持有超额容量，`release` 让它的整笔账回吐。若不 `shrink_to_fit` 就 `release`，那些容量会变成「没人记账的占用」——**账面上消失、内存里还在**。

### `persist` 是唯一的「导出」入口

`persist(dest)` 遍历 `fs`，对每个文件 `dest.open_write`、写入、`terminate`。文档注释坦白了两条限制：**「Files are all written using the `open_write()` meaning, even if they were written using the `atomic_write()` api」**（导出的文件都是普通写，不保留原子写的语义）、**「If an error is encountered, files may be persisted partially」**（中途失败会留下部分文件，没有回滚）。

这两条限制让「内存目录导出到磁盘」这件事**不具备原子性**。对单元测试来说无关紧要（它本来就是测试用途），但若有人把它当作「落盘」用，就会在失败时得到半成品。


`flush()` 的实现是 `Ok(())`——**它什么都不做**。这是必要的：内存目录没有需要刷新的缓冲，而 trait 要求这个方法存在。**把空实现写成显式的 `Ok(())` 而不是省略**，是让调用方读代码时能确认「这里确实没有待刷的东西」，而不是怀疑漏了。
## 一次操作里数据怎么变

设一个写者写三次：100 字节、200 字节、400 字节，每次写入都触发一次 `Vec` 扩容。

第一次：容量从 0 涨到（假设）8，`add(8)` → 待上报 8，未达一万，共享总量不变。第二次：容量 8 → 16，`add(8)` → 待上报 16。第三次：容量 16 → 32，`add(16)` → 待上报 32。

**三次写入之后，共享总量仍是 0**——因为待上报才 32 字节。此时 `total_mem_usage()` 报的是「已完成文件总长 + 0」，**与实际占用差 32 字节**。

这个偏差远小于一万字节的阈值，正是设计容许的：**文档明说「reported in 10 kB increments」**。

再设某写者写得很多，累计新增容量达到 12000：在跨过一万的那一次 `add` 里，整笔 12000 被 `fetch_add` 加进共享总量、记为已上报。之后若只再写几百字节就终结，`release` 会 `fetch_sub` 12000、并把那几百字节的待上报直接抹掉。**共享总量回到工作前的值，不多不少。**

最后看「从未写过就丢弃」：`is_finished` 仍是 `true`，`Drop` 不打警告；`fs.active_writers.remove` 照做；`memory_usage.release()` 里 `reported_bytes == 0` 于是不 `fetch_sub`、`unreported_bytes` 本来就是 0。**这次丢弃对共享总量零影响**——正确，因为它从未贡献过。


第六个场景是「多个写者同时写」：写者 A 与 B 各自持有自己的两笔本地账，只有跨阈值时才各自 `fetch_add`。**两条 `fetch_add` 可以任意交错**，因为加法可交换。

而 `release` 里的 `fetch_sub` 与 `add` 里的 `fetch_add` 在同一写者上是配对的，于是「A 释放的整笔一定是它自己加进去的」这条成立。**跨写者不存在配对关系**，也不需要——总量本身只是一个和。

第七个场景是「`total_mem_usage` 与真实占用的偏差方向」：由于待上报只加不减地攒着，`total_mem_usage` **倾向于低估**，且低估量在零到一万字节之间。**它不会高估**，因为已上报的部分在释放时严格减回。

第八个场景是「阈值恰好命中」：待上报累计正好等于 10000 时，条件 `>=` 成立，于是立即上报并把待上报清零。**边界是闭区间**，不是「超过」。

第九个场景是「`persist` 导出时正在写」：某文件有活跃写者但从未终结，于是它不在 `fs` 里，`persist` 遍历不到它。**导出会漏掉它**，而没有任何告警。
## 关键取舍

- **按容量而非长度记账。** 反映真实占用；代价是数字跳变、且可能远大于实际写入量。
- **凑够一万字节才上报。** 原子操作被摊薄；代价是总量最多滞后一万字节。
- **`Ordering::Relaxed`。** 零栅栏成本；代价是这条计数不提供任何跨线程顺序保证（也不需要）。
- **释放只减已上报、待上报直接抹。** 避免下溢；代价是要求读者理解这两笔账的区别。
- **`terminate` 时 `shrink_to_fit` 再 `release`。** 账与内存同步归零；代价是多一次容量压缩。
- **写者未终结就丢弃要告警。** 漏写会被看见；代价是崩溃时会产生噪声日志。
- **`persist` 不保证原子性。** 简单；代价是失败会留下部分文件。


七条取舍的共同背景是**这是测试用途的目录实现**（模块文档写「It is mainly meant for unit testing.」）。于是它可以在精确性上让步，但**不能在有副作用的地方让步**：写者未终结就丢弃会给告警、`persist` 会明说可能留下部分文件。
## 边界与常见误解

- **总量最多滞后一万字节。** 文档明说「10 kB increments」，不是精确值。
- **按容量记账，不是按写入长度。** 容量只增不减，于是缩短不减少账。
- **释放时待上报的字节被直接抹掉，不是减掉。** 减掉会让总量下溢。
- **正在写的文件对 `open_read` 不可见。** 只有 `terminate` 后才进 `fs`。
- **`exists` 会查两张表。** 正在写的路径也算「存在」。
- **`persist` 中途失败会留下部分文件。** 没有回滚。
- **`is_finished` 初值是 `true`。** 从未写过的写者丢弃时不告警。

- **总量只低估不高估。** 待上报部分尚未计入，且释放时严格减回已上报部分。
- **多条 `fetch_add` 交错是安全的。** 加法可交换，不需要配对。
- **阈值判断是 `>=` 而不是 `>`。** 正好一万字节也会触发上报。
- **记账三笔都不可公开读。** 唯一出口是目录级的 `total_mem_usage`。
- **`persist` 会漏掉尚未终结的写者。** 它们不在 `fs` 里，遍历不到，也不告警。
- **`flush()` 是显式空实现。** 内存目录没有待刷内容，但方法按 trait 要求存在。
- **`is_finished` 初值是 `true`。** 从未写过的写者被丢弃时不打告警，因为它没有未终结的写入。
- **`total_mem_usage` 只是估算。** 精确值需要每次写入都更新共享原子，代价是竞争。
## 源码落点

- [阈值常量与三个字段](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L18-L34)：`MEMORY_USAGE_UPDATE_THRESHOLD = 10_000`、`shared_usage` / `reported_bytes` / `unreported_bytes` 与 `new`。
- [凑够才上报](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L36-L46)：`add` 的阈值判断、`fetch_add` 的 `Relaxed`、以及三个计数的一进一出。
- [释放的两句不同处理](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L48-L56)：`reported_bytes > 0` 才 `fetch_sub`、`unreported_bytes` 直接清零。
- [丢弃即回吐](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L58-L63)：`impl Drop for MemoryUsageTracker` 调 `release`。
- [写者的字段与初值](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L65-L88)：`VecWriter` 的 `data: Cursor<Vec<u8>>`、`is_finished: true` 的反向初始化。
- [未终结丢弃的告警](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L90-L103)：`if !self.is_finished` 的 `warn!` 与那句「Do not rely on drop」、以及无条件摘掉活跃写者。
- [按容量记账的写入](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L108-L117)：两次 `capacity()` 之差、`write_all`、返回 `buf.len()`。
- [终结的六步](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L119-L130)：`mem::take`、`shrink_to_fit`、摘活跃写者、`write_owned`、置 `is_finished`、`release`。
- [两张表与存在性判断](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L132-L172)：`fs` 与 `active_writers`、`exists` 的两边都查、`total_mem_usage` 与文件长度之和。
- [总量与导出](/D:/opensource-repos/search/tantivy/src/directory/ram_directory.rs#L186-L212)：`total_mem_usage` 把两笔相加、文档里「10 kB increments」、`persist` 的两条限制。

## 参考

- [Tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/directory/ram_directory.rs`，本页所有符号的出处。
- [Rust 标准库 `Vec::capacity`](https://doc.rust-lang.org/std/vec/struct.Vec.html#method.capacity)：本页只用它确认「容量只增不减、`shrink_to_fit` 才压缩」这条事实。

## 与主核 / AI 的关系

这是「把高频记账换成低频上报」的一个具体做法：按容量反映真实占用、凑够阈值才动共享原子、释放时严格区分「已上报」与「待上报」。需要记住的三条边界是——总量最多滞后一万字节、释放时待上报是抹掉而不是减掉、以及 `terminate` 不先 `shrink_to_fit` 就会留下无人记账的容量。把第二条写反，会在只写过少量数据的写者上把共享总量减成负值。
