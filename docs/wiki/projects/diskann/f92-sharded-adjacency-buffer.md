---
project: diskann
feature: sharded-adjacency-buffer
title: "内存邻接缓冲：一块定宽记录、片锁与可变快照"
page_type: feature
schema_version: 2
refs:
  - path: diskann-inmem/src/neighbors.rs
    symbols: [Neighbors, LOCK_GRANULARITY, lock_index, set, get, Lock, append, Snapshot, snapshot, Overflow, OutOfBounds, TooLong, SetError, lock_blocks_get, append_preserves_existing_and_adds_new, lock_append_rejects_overflow]
  - path: diskann-inmem/src/buffer.rs
    symbols: [Buffer, get_unchecked, RawSlice, alloc_zeroed]
  - path: diskann-inmem/src/repr/full.rs
    symbols: [InspectNeighbors, inspect_neighbors]
---
## 先讲个场景

相邻节点的出口可以查询，也可以被修改；正在整理的更新需要往表中追加编号。表号在构造时确定，每张邻接表均按同一个容量预留邻居格，但当前的邻居可能少于这个上限。会发生的两种请求是读一条表的现有邻居，以及往这条表追加。前者可以返回单独一份数据，后者必须改原表。查询只想读这些编号，而更新可能向同一表追加。若直接借用原字节，必须同时核清写入与读取的范围。`diskann-inmem`的`Neighbors`把每条表放在固定宽度的连续记录中：开头是当前长度，后面是邻居编号。复制时取到的是邻居拷贝；快照借出原切片，两者对存储的借用方式不同。

<figure class="wiki-viz" data-viz="diskann-f92-row-layout" data-kind="struct-layout" data-title="邻接表的一块连续记录：四字节长度后是定宽邻居格，下一表的起点由 stride 决定"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f92-row-layout.html" title="邻接表的一块连续记录：四字节长度后是定宽邻居格，下一表的起点由 stride 决定" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

这个模块的 `Neighbors` 用一个 `Buffer` 保存全部邻接表，另有一组按表号划分的 `RwLock<()>`。`get` 按表号复制有效邻居，`set` 在容量内覆盖，`lock` 给出写入口 `Lock`。`snapshot` 则要求 `&mut Neighbors`，返回可遍历原行的 `Snapshot`；它不会逐行加锁或复制到调用者的邻接列表。模块接口在 crate 内使用，公开的快照另供上层读取。

## 机制是什么

`max_degree`决定一条记录可容纳多少邻居，`entries`决定有多少条记录。行的地址不与当前邻居个数绑定。每条定宽记录为`(max_degree + 1) × size_of::<u32>()`字节，开头的`u32`专门放长度，后面的槽才放邻居。邻居数量可变但地址边界固定：`Buffer`按`基址 + i×stride`取第`i`行。即使某表只有三项有效项，它也占满同样的字节跨度；写满六项时也结束在那一行边界。后面各行的地址不因前一行少填几个槽向左移动。

锁表与数据分开，锁编号由取整的`i/16`决定。常量`LOCK_GRANULARITY`为 16，一行表数与邻接表容量是不同的参数。`Neighbors::new`为`entries.div_ceil(16)`片建锁；末片可以只覆盖几个编号。读、覆盖都先按表号和片锁限制，再改或取一条记录。`Buffer`自己没有这些锁，不能单从它取得原字节就认为所有访问都按`Neighbors`的规则进行。

## 数据结构长什么样

`Neighbors`有一个字节存储`neighbors: Buffer`和锁数组`locks: Vec<RwLock<()>>`。存储记录首地址、固定宽度和行数；锁数组存放片锁，执行读写范围限制。前者不能替代后者提供同步，后者不保存每行字节。按表号由`Buffer`取得字节段，由`locks`取得对应片的读写权限。`Buffer`不拥有与行下标相配的显式下标检查；调用它的内部方法先要有已验证的表号和布局。表中的表号先由`Neighbors`检查，再决定如何进入内部方法；`Buffer`对原始地址取出字节，不在此处另查邻居号。

`Buffer`字段是`ptr: NonNull<u8>`、`stride: Bytes`、`entries: usize`、`layout: Layout`。例如每行六项的标准`u32`布局，四字节头后留出二十四字节数据，一行占二十八字节。各表地址按固定宽度递增，不是把当前各表的实际长度逐个相加；即使中间许多行是空的，后面的行照样保留相应起点。`stride / size_of::<u32>() - 1`还原容量。头那一项和六个邻居格都被计入构造的分配布局，但没有填充的有效邻居不算当前项。整个数据区的基址按128字节对齐，构造时也检查对齐至少足够解释`u32`；基址是分配值。`layout`用于在这块区域释放时配套匹配。非零布局由`alloc_zeroed`取得，初始内容全为零字节；析构对这块区域使用原布局释放，零大小布局只保留非空悬址而不走分配。

`Lock<'a>`保留行首`ptr: NonNull<u32>`、`capacity: usize`及`parking_lot::RwLockWriteGuard<'a, ()>`。`append(self, neighbors)`按值消费写入口；持有的锁只负责该片，行首指针只负责这一条记录。读`len`先解码行头，再与容量限制；`append`可由它算出放置起点。一个片锁不只保护正在写的那一行。`get_row_mut`、`get_row`在进入行方法前分别取得该片写或读守卫，`Lock`把写守卫带到调用方。测试构建中的方法另算，不能把私有测试访问当成通用接口，不能将私有测试便利当作公开用法。

`Snapshot<'a>`持有`&'a mut Neighbors`。其`max_degree`和`entries`给出行大小和范围，`get(i)`直接在原缓冲上取一段行切片：从邻居字段开始，不含长度前缀，长度由行头并受容量限制。快照切片指向原缓冲；可变借出期间不能通过`Neighbors::set`、`Neighbors::lock`或再次`snapshot`访问同一原对象。它既不是公共`Lock`的写法，也不是原数据的副本。

## 怎么实现的

### 1. 创建一条定宽行和一批片锁

`Neighbors::new(id_limit,max_degree)`先计算`(degree+1)×4`，加法和乘法是否溢出，才把每行宽交给 `Buffer::new`。后者再用 `checked_mul` 计算整块字节并构造布局，若失败，通过 `BufferError` 变成 `NeighborsError`。即使布局通过校验，`alloc_zeroed` 仍可能返回空；此时直接调用 `handle_alloc_error`，并不返回这个错误枚举。构造完成的数据区从零填充开始，锁数组有 `entries.div_ceil(16)` 项。

以 `entries=34` 和 `max_degree=6` 为例，假设 `u32` 为四字节，则每行 `(6+1)×4=28` 字节，整块 `34×28=952` 字节，另建 `34.div_ceil(16)=3` 把片锁。数据起点是基址，行号 `i` 的字节偏移为 `i×28`，而非当前所有邻居数的前缀和。释放时才按原布局回收这块带过对齐的分配，分配大小未因逻辑行数改变。

### 2. 查表号、持片锁与复制前缀

调用者提供`out: &mut AdjacencyList`，`get`用`out.resize(len)`使输出长度对应有效前缀；`resizer.finish(len)`再固定为这个长度。`get`拿哪片只读锁、找哪个表号能分成两步核对：表号越界在取锁之前返回，合法时才按编号取锁并读数据。

`get(i,&mut out)`先`check(i)`；`i>=entries`返回`OutOfBounds`。合法时按`lock_index(i)`取只读守卫，在该片锁下取原行，从行头读长度，再与容量上限取小。按长度把编号复制到`out`，原行头不计为邻居。复制的目标由调用者所持有的`AdjacencyList`给出，可以把有效几项还给调用者保留；`get`结束后不留下该片的读锁。

`set(i,&[u32])`先检表号，再检输入是否可装入容量，拒绝时在取得写锁、修改原表之前返回。成功后可写空输入，把长度置零；正式覆盖时复制编号再更新长度。存储层不验证邻居编号去重或目标是否存在，更不验证图上是否可达。这些是上层边语义，不属于表号与容量检查。

### 3. 追加读旧长，容量内才改动表

`lock(i)`在表号有效后返回持有该片写锁的`Lock`。`append`读它的`len`，用`saturating_add`合并输入长度；若和大于容量，返回`TooLong`，不搬运输入，不改变旧项和长度。若容量够，将输入复制到原记录邻居区旧长之后，再单独把长度更新为新总和；空输入可以成立，旧项仍保留。此方法不去重，输入中重复的编号照该书写的条数计入。

`set`或`append`成功后才改变对应长度；被拒绝那次尝试不会改变原五项的有效范围。`set`替换输入指定的列表，`append`保留已有前缀再加一段；两者都从容量读出判断，但不是同一个写入口。一个调用不创建另一个拥有者；同一表再次修改需从原表重新取得`Lock`，不能把已按值消费的旧值继续用。这里的可写旧表始终留在同一片锁下；若同一个调用者还想锁另一行，模块要求不持有两个`Lock`，同片会互争，跨片还要另核对等待顺序。`Buffer`本身没有加锁或图语义。

### 4. 片宽决定竞争范围，不决定行大小

每一片一个锁对象，不按各表的实际容量分配；一行容量可以大于十六，片内行数也不是按候选个数决定。同一个片锁保护按编号归在一起的表。写表十六时，表零也会与该行争同一把锁；写表零时，表十六的普通读取便不能进入。表十六还可能不被本条记录写入，但不会因此少占一片锁。这把锁没有按哪些编号之间实际有图边来划分。

`lock_index(i)=i/16`，例如零至十五共用第一片、十六至三十一共用第二片。`entries=34`时第三片只覆盖三十二、三十三。这些是按编号对齐的范围，不是任意取几条相邻邻居归一组。拿住一行的写入口，同片的普通读取不能穿过它；即使那些表没有边相连也要遵守这一点。反之，相邻编号算出的行地址可相差一条stride，不能拿地址位置当片的依据。

没有同一片上每一行一把锁的容量。读某片的`RwLock`只读守卫，和写某行的`Lock`携带的写守卫会作用于同一片；上层的写入安排需要避开同片表的并发访问。图选择哪些边在前一层决定，它不按邻居数目重新定义分片，也不替图算法选择新邻居。

### 5. 整批快照用`&mut`，不是逐行拿读锁

`Neighbors::snapshot(&mut self)`直接构造`Snapshot(self)`。要从原对象取得可变借用，调用期间不能用该原对象的其他入口同时读或写。`Snapshot::get(i)`在原字节上读取前缀并以容量限制返回切片；它没有对`Neighbors::locks`逐片调用`read`，也没有把有效邻居复制进一个新的`AdjacencyList`。因此整批读取的条件是独占的可变借用，不能把它简写成只看`&Neighbors`就能免费取得。

`Full<T>`的`InspectNeighbors::inspect_neighbors(&mut self)`就通过`self.store.neighbors_mut().snapshot()`返回这个视图。共享引用上的普通读取应走`Neighbors::get`，按片锁复制；快照另有一条持有前提。选择哪个不是凭名字“只读”，而是看手上是共享对象还是可变对象、需要遍历原行还是持有一份列表。

### 6. 一份结果与一行原数据的区别

读到长度五、容量六，`get`写入的`AdjacencyList`只有这五项，没有行头长度和第六个空槽。输出由调用者持有，读原表的借用可以先行结束。快照返回的切片也只到有效长度，但数据仍在原缓冲区内；其借用不能活得比快照更久。在有效项数之外，容量仍决定原记录和后续记录的地址；拿到切片的代码不能再把第六空槽当成第六个邻居。

## 一次操作里数据怎么变

下列数字只演示这一个表的有效长度、行位置和锁索引。下面先假定表数至少十八，以确保零、十六、十七三个编号均有效；并不要求全图实际有十八个节点或存在相应连接。

这里只依据容量、步长和行头手算，不代表已经运行过这些操作。

取表号零、容量六的标准邻接表。初始长度是零，六个预留槽并非当前项；空表先追加`[12,19]`，再从新取得的`Lock`追加`[7,25,11]`，五次成功追加后的序列为`[12,19,7,25,11]`，长度五。它没有重写旧两项，也没有移动下一条的地址；仍剩一格容量。返回前五项可以来自`get`的副本，也可来自`Snapshot`对原行的只读切片。

两条有效项之和为五。空切片可以追加，长度仍为五；若已有五项再追加 `[11,12,13]`，代码用饱和加法得到 `newlen=8`，大于容量六，返回 `TooLong`，`got` 为八，`max` 为六。旧五项及长度不动。将新输入改为 `[11]` 时，长度可达六并在第六格写入，但再追加非空输入就因容量拒绝。邻居数量、表头的逻辑长度字段和 `Buffer` 的字节长度是不同单位。第五个有效邻居格与第六个空格仍在内存，只有长度五进入读取切片，不能拿全部容量作有效邻居数。图算法读取的是有效项；片锁按表号归属，与这张表当前有无邻居无关。

再看另一个高表号：在这些行的索引中，表十六的行起点偏移`16×28=448`字节，表十七是`17×28=476`字节，两条各自占一行，而它们的片锁都是索引一。表十六的内容即使没有邻居，仍归该片。数据行地址与锁片索引不是同一计算；受锁的是编号片的访问，不是相邻的两个邻居对之间的边。

<figure class="wiki-viz" data-viz="diskann-f92-append-path" data-kind="flow-chart" data-title="追加一段邻居的路径：锁内读当前长度，容量不支则不动原表，否则先写格再更新长度"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f92-append-path.html" title="追加一段邻居的路径：锁内读当前长度，容量不支则不动原表，否则先写格再更新长度" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f92-shard-freeze" data-kind="state-diff" data-title="同一批表有两个索引：字节起点按 28 推进，锁按 16 行分片"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f92-shard-freeze.html" title="同一批表有两个索引：字节起点按 28 推进，锁按 16 行分片" loading="lazy" width="100%" style="min-height:560px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 关键取舍

行宽和容量在构造时固定，定位只需表号与宽度的乘法，各表有效长度不必影响下一条的行起点。追加到容量后失败，调用者知道需要更大的表，而不是让存储悄悄扩张或丢掉旧项。片锁减少了锁对象数，但共享片的两个编号不同的表也会彼此排斥；上层不能凭表号不同假定无争用。

另一方面，快照由可变借用取得，整批读取不用逐行加读锁，却要暂时排开对同一原对象的方法调用。源码的要求由类型签名表达，其他实现路径可以不同。具体存储组织并不替上层评估并发收益，也不证明所有并发使用模式已被测试。

## 边界与常见误解

- **有效长度不一定填满容量。** 长度五只有前五项有效，空槽仍占记录空间；第六个槽当前未被计入邻居。
- **快照与拷贝用途不同。** `get`把有效邻居复制给调用者，快照返回原行切片。快照要由原对象的可变借用产生；普通共享读取走`get`，须先按索引拿片锁，再把结果复制给调用者。
- **不提供邻居语义校验。** 两个写入入口只检查可容纳的项数；不去重，不判断邻居编号是否存在，也不保证沿边可达。`set`保留在新长度不超过容量的情况下执行；空输入在已达容量时也可追加，长度不变。追加失败保留旧内容，图算法须按自己的规则处理。
- **两种写入口的取舍。** `set`可以替换或清空已有邻接表；`append`先看当前长度，保留已写项再增加。写入口只负责容量内的改动，是否需要重做图结构仍由上层决定。
- **未实测吞吐。** 本页核对的是构造尺寸、锁片、长度版本和借用规则；手算不是Rust测试。不同有效长度、容量和并发组合应分别处理。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-inmem/src/neighbors.rs` | `LOCK_GRANULARITY`、`lock_index`、`Neighbors::new` | 十六行共用一把锁，行宽和总容量独立 |
| `diskann-inmem/src/neighbors.rs` | `Neighbors::get`、`Neighbors::set`、`Neighbors::lock` | 下标边界、片锁、前缀复制与覆盖 |
| `diskann-inmem/src/neighbors.rs` | `Lock`、`append`、`len` | 独占写守卫，读旧长后相加，写邻居与更新长度 |
| `diskann-inmem/src/neighbors.rs` | `Snapshot`、`snapshot`、`Overflow`、`TooLong` | 可变借用、原行切片、错误边界 |
| `diskann-inmem/src/buffer.rs` | `Buffer`、`get_unchecked`、`BufferError`、`Drop` | 一块对齐存储、字节预算和释放 |
| `diskann-inmem/src/repr/full.rs` | `InspectNeighbors`、`inspect_neighbors` | 从可变索引表示取得快照 |

## 参考

- [DiskANN 源码](https://github.com/microsoft/DiskANN)：`diskann-inmem/src/neighbors.rs`和同目录的`buffer.rs`对应布局、锁、追加及快照。本文依据本地实现，不据此推定其它后端采用相同存储。
- [Parking Lot 锁的实现](https://github.com/Amanieu/parking_lot)：`RwLock`与持有时返回的写守卫；本文讨论本仓库怎样限制范围和借出切片，未采用外部吞吐结论。

## 与主核 / AI 的关系

服务更新图时，也可能同时为查询读取邻居。这里的定宽记录把有效邻居、剩余容量和表地址分开，把同步范围交给编号分片和借用条件。上层可把已有列表或只读切片交给算法；它是否能在同片更新间并发，仍取决于其选用哪个入口。这类边界可用来核对保存和读取时的职责，但不替代模型质量或索引性能的证据。
