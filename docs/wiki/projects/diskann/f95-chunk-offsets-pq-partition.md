---
project: diskann
feature: chunk-offsets-pq-partition
title: "PQ 分块的偏移表：三条构造校验、一个缓存维度字段，以及「按余数前置」的均分规则"
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/views.rs
    symbols: [ChunkOffsetsBase, ChunkOffsetError, PartitionError, PartitionIntoError, new, len, is_empty, dim, dim_nonzero, at, get, as_view, to_owned, as_slice, max_chunk_dim, ChunkOffsetsView, ChunkOffsets, partition, partition_into, fill_chunk_offsets, ChunkViewImpl, ChunkViewError, ChunkView, MutChunkView]
---

# PQ 分块的偏移表：三条构造校验、一个缓存维度字段，以及「按余数前置」的均分规则

## 先讲个场景

乘积量化把一条向量切成若干段，每段独立量化、独立查表。切法用一个偏移表描述：第 `i` 段取 `x[offsets[i]..offsets[i+1]]`。表长比段数多一，首项固定为 0，末项等于总维度。

这张表看起来只是几个整数，但它承载的信息比「切点」更多：它同时决定段数、总维度、最长段宽，而且一旦构造成功就被下游当作「已验证合法」直接使用。于是校验必须在构造期一次做完，而不是每次取段时再查。

另一个约束来自类型：总维度不能为零。若用一个普通 `usize` 存维度，就得在每次使用时考虑零的可能性；用 `NonZeroUsize` 则把这个可能性在构造期一次性排除。

这三个约束还决定了错误信息的形状：长度不足给出「实际长度」，起点不为零给出「实际起点」，不递增则同时给出「前一项」「它所在的位置」与「后一项」。报错文本里带位置，是为了让调用方直接定位到表里的哪一格出了问题，而不是只知道「整张表不合法」。

## 一句话职责

`ChunkOffsetsBase<T>` 在偏移数组之外**额外缓存一个 `NonZeroUsize` 的维度**（`dim`），取值等于末项。`new` 校验三条不变量（长度至少 2、首项为 0、严格递增）；`len` 是数组长度减一，`get`/`at` 按段号取区间，`max_chunk_dim` 扫出最长段宽。`ChunkOffsets::partition` 与 `ChunkOffsetsView::partition_into` 是两种构造方式：前者自己分配数组，后者写进调用方的 scratch 再借出视图。

## 机制是什么

### 三条校验，第三条用 NonZeroUsize 顺手完成

`new` 的第一步判长度：`len < 2` 返回 `LengthNotAtLeastTwo(len)`。第二步判起点：`slice[0] != 0` 返回 `DoesNotBeginWithZero(start)`。

第三步是严格递增，写法值得细看：它先用 `NonZeroUsize::new(slice[1])` 起步——若第二项为 0 就立刻以 `NonMonotonic` 报错（此时 `start` 记 0、`next_val` 记 0）；拿到了非零值之后，循环 `2..len`，每次用 `NonZeroUsize::new(slice[i])` 同时完成「检查非零」与「参与比较」两件事：为 `None` 直接报错，为 `Some(v)` 时比较 `slice[i-1] >= v` 判非递增。

于是「严格递增」与「每段宽度非零」是同一条判定的两个面：只要相邻两项相等或倒退，宽度就为零或负。用 `NonZeroUsize` 承载中间状态，让「末项即维度」这件事在类型上就非零，`dim` 字段因此不必再存一个可能为零的 `usize`。

<figure class="wiki-viz" data-viz="diskann-f95-chunk-offsets-validate" data-kind="flow-chart" data-title="构造的三道关：长度、首项、严格递增（非零与比较合一）"></figure>

### 维度是缓存的，不是每次算的

结构注释解释了为什么单独存 `dim`：「本可以写成 `offsets.last().unwrap() - 1`，但把它预计算出来，需要时就能就近取到」。于是 `dim()` 直接返回缓存值，`dim_nonzero()` 直接把 `NonZeroUsize` 交出去。

缓存带来的是一条**结构性不变量**：`dim` 与 `offsets` 末项在任何时刻都相等。这条不变量没有在类型系统里表达，只靠「构造时赋值、之后不再修改」维持——`ChunkOffsetsBase` 的字段全私有，`new` 是唯一的构造入口。

<figure class="wiki-viz" data-viz="diskann-f95-chunk-offsets-partition" data-kind="state-diff" data-title="均分规则：整除余数分给前几段，前缀和写入偏移表"></figure>

## 数据结构长什么样

### 一个结构两套别名

| 名字 | 底层存储 | 生命周期 |
|---|---|---|
| `ChunkOffsetsBase<T>` | 泛型 `T: DenseData<Elem = usize>` | 通用定义 |
| `ChunkOffsetsView<'a>` | `&'a [usize]` | 借用视图，可 `Copy` |
| `ChunkOffsets` | `Box<[usize]>` | 拥有所有权的 'static 版本 |

三个名字共享同一个结构定义，只是 `T` 不同。`ChunkOffsetsBase` 派生 `Debug, Clone, Copy, PartialEq`——注意 `Copy` 只在 `T` 为 `Copy` 时成立（`&[usize]` 是 `Copy`，`Box<[usize]>` 不是）。

`as_view` 把拥有版本借成视图（保留指针），`to_owned` 把视图拷成拥有版本（指针必然不同，测试专门断言了这一点）。`impl From<ChunkOffsetsView> for &[usize]` 允许直接把视图还原成裸切片，绕过结构本身。

两个泛型别名之外还有一层：`ChunkViewImpl<'a, T>` 把一个数据切片与一个偏移视图绑在一起，`ChunkView`/`MutChunkView` 分别是借用与可变借用的别名。它的 `new` 校验「数据长度 == 偏移维度」，不一致时报 `ChunkViewError { got, should }`。

### 分块视图的字段与相等语义

| 字段 | 类型 | 作用 |
|---|---|---|
| `data` | 泛型 `T: DenseData` | 被分块的原始数据 |
| `offsets` | `ChunkOffsetsView<'a>` | 切点方案 |

`ChunkViewImpl` 派生 `Debug, Clone, Copy`，但它的 `T` 可能是 `&mut [T]`——`Copy` 是否成立取决于 `T`，因此可变借用版本不会被意外复制。它没有派生 `PartialEq`：两张分块视图相等与否，源码并没有给出定义。

`new` 的注释解释「以 `offsets` 为准」：「`ChunkOffsetsView` 更可能只构造一次被复用，因此更可能是想要的结果」。于是长度不对时保留的是切点方案、被拒的是数据。这条选择对调用方有实际含义：出错时应当检查数据，而不是怀疑切点。

`Index` 与 `IndexMut` 都把越界交给 `offsets.at(i)`，也就是会 panic 而不是返回 `None`；想安全取段得绕到 `offsets.get(i)` 再自己切片。

### 三张表与一个泛型的关系

| 层 | 依赖什么 | 校验什么 |
|---|---|---|
| `ChunkOffsetsBase` | `T: DenseData<Elem = usize>` | 长度、首项、严格递增 |
| `ChunkViewImpl` | `T: DenseData` 与 `ChunkOffsetsView<'a>` | 数据长度等于偏移维度 |
| `partition` / `partition_into` | `NonZeroUsize` 的维度与段数 | 段数不超过维度、scratch 至少两格 |

三层各管一段：偏移表管切点合法，分块视图管数据与切点匹配，两条构造管输入范围。任一层都不重复下一层的检查——`ChunkViewImpl::new` 不重新验证偏移表，因为它拿到的类型已经是验证过的 `ChunkOffsetsView`。

`DenseData` 这个 trait 边界也是这层设计的一部分：结构与视图都抽象在「能被当作连续切片访问」的容器上，而不是绑死 `&[usize]` 或 `Box<[usize]>`。于是同一套校验与取值逻辑同时服务借用与拥有两态，不必写两遍。

### 段号越界有两种答案

`at(i)` 与 `get(i)` 是同一件事的两种接口：`get` 在 `i >= len()` 时返回 `None`，`at` 则 `panic!`，消息形如 `index {i} must be less than len {len}`。`at` 上挂了 `#[expect(clippy::panic, reason = "this is documented to panic for out-of-bounds i")]`，把「故意 panic」这件事显式登记，而不是让 linter 静默或全局关闭。

`len()` 内部有 `debug_assert!(self.offsets.as_slice().len() >= 2)`，说明「减一不会下溢」依赖构造期的不变量；`is_empty()` 直接返回 `false`，注释写明「按类不变量，至少总有一段」——一个长度为 2 的表对应一段，所以空是不存在的状态。

## 怎么实现的

### 均分靠「余数前置」而不是「尽量平均」

`fill_chunk_offsets` 是两条构造路径共用的内部函数。它先取 `num_chunks = offsets.len() - 1`，把 `offsets[0]` 置 0，然后对每一段累加「基础宽度」并在前 `dimensions % num_chunks` 段多加 1，最后写进 `offsets[chunk_index + 1]`。

测试把这条规则的具体结果钉住了：`partition(9, 3)` 得 `[0, 3, 6, 9]`；`partition(8, 3)` 得 `[0, 3, 6, 8]`——基础宽度 2、余数 2，前两段各加一，于是段宽是 3、3、2。也就是说「多出来的元素**全部集中在前面几段**」，后面的段不一定比前面小，但绝不会更大。这条「余数前置」让输出确定，不随实现细节漂移。

`partition` 自己分配 `num_chunks + 1` 长的 boxed slice；`partition_into` 则假设 `scratch.len() - 1` 就是段数，写完之后用同一个 `dim` 借出视图。后者多一层错误：`scratch.len() < 2` 报 `ScratchTooSmall`，因为此时根本无法推断段数。

<figure class="wiki-viz" data-viz="diskann-f95-chunk-offsets-view" data-kind="layer-graph" data-title="三层：偏移表、偏移视图、以及数据切片绑上视图后的分块视图"></figure>

### 最长段宽要扫一遍，代价换来的是不必预存

`max_chunk_dim` 从 `NonZeroUsize::MIN` 起步，用 `windows` 式的相邻遍历算 `next - previous`，取最大值。注释说明「不会下溢，因为偏移已验证严格递增」；每个差值再过一次 `NonZeroUsize::new`，为 `None` 时跳过（按不变量不可能发生），为 `Some` 时与原最大值比较。

实现上它没有把最长段宽缓存进结构——与 `dim` 的处理相反。这个不对称有理由：`dim` 是每条取段与校验都要读的量，而最长段宽只在「按最大段宽分配缓冲」这类少数场景需要。

## 一次操作里数据怎么变

设有一个 8 维向量配 3 段。`ChunkOffsets::partition(nonzero(8), nonzero(3))` 先判 `3 > 8`？不成立，继续。分配长 4 的 boxed slice，`fill_chunk_offsets` 算基础宽度 `8 / 3 = 2`、余数 `8 % 3 = 2`：第一段 `0 + 2 + 1 = 3`，第二段 `3 + 2 + 1 = 6`，第三段 `6 + 2 = 8`，得到 `[0, 3, 6, 8]`。

构造成功后 `dim` 字段被赋值 8（来自循环里最后一次 `NonZeroUsize`）。`len()` 得 3，`is_empty()` 恒假。`get(0)` 得 `0..3`，`get(1)` 得 `3..6`，`get(2)` 得 `6..8`，`get(3)` 得 `None`；若调 `at(3)` 则 panic。

把一条 8 元素的数据切片与这个视图交给 `ChunkViewImpl::new`：`got = 8`、`should = dim = 8`，相等，构造成功。此后 `view[1]` 走 `Index` 实现，内部是 `&data[offsets.at(1)]`，也就是 `&data[3..6]`。

若把同一个视图与一条 7 元素切片绑定，`got = 7` 与 `should = 8` 不等，返回 `ChunkViewError`，消息里同时给出 `got` 与 `should`——这比单说「长度不符」更有用，因为调用方要判断是数据短了还是切法错了。

再看非法构造：`[0, 10, 20, 30, 30, 40, 41]` 里第 3 与第 4 项相等，报 `NonMonotonic { start_val: 30, start: 3, next_val: 30 }`；`[0, 0, 11, 12, 20]` 里第二项为 0，在起步阶段就以 `NonMonotonic { start_val: 0, start: 0, next_val: 0 }` 报错，连循环都没进。

还有一个「合法但退化」的例子：`partition(nonzero(4), nonzero(4))` 得 `[0, 1, 2, 3, 4]`，四段各宽 1。此时 `max_chunk_dim()` 是 1，`len()` 是 4——段数等于维度，是均分能达到的最细粒度。若再想分成 5 段，`num_chunks > dim` 直接报错，不会退化成「部分段宽为零」。

反过来，`partition(nonzero(5), nonzero(1))` 得 `[0, 5]`：只有一段，`len()` 为 1，`max_chunk_dim()` 为 5。这是「不切」的退化情形，它仍满足「长度至少 2」，因此与非法输入严格区分得开。

再对照两条构造路径的一致性：测试把 `ChunkOffsets::partition(nz(8), nz(3))` 得到的 `[0, 3, 6, 8]` 与 `ChunkOffsetsView::partition_into(nz(8), &mut [0; 4])` 得到的结果逐项比对，确认视图版写出的值与拥有版相同。两条路径共用 `fill_chunk_offsets`，这条测试是在锁住「共用」这件事本身。

最后看一条贯穿三层的数据流：偏移表构造成功后，`as_view()` 借出一份指针相同的视图；同一份视图被同时用于 `ChunkViewImpl::new` 绑定数据、用于 `at(i)` 取段区间、以及用于 `max_chunk_dim()` 估算最大段宽。这三处读的都是同一组偏移项，因此一旦某处假设「段宽相等」，就会与另外两处冲突——比如按「总维度除以段数」预先分配每段缓冲，在「余数前置」的规则下会对前几段少算一格。

`to_owned()` 出现在需要把视图延长到 `'static` 上下文时：它拷一份 `Box<[usize]>` 并把 `dim` 一并带过去，因此拷贝后的对象无需再校验。这条设计让「验证过的表」可以被移动和跨作用域持有，而不必把校验逻辑再执行一遍。

## 关键取舍

- **维度缓存进结构。** 让 `dim()` 与 `dim_nonzero()` 无计算；代价是多一个字段，且与偏移数组的一致性靠构造期维持而非类型系统。
- **校验只在构造期做一次。** 下游取段不再检查；代价是所有构造路径都必须走 `new` 或 `partition`，绕过它们直接拼结构是不可能的（字段私有）。
- **余数前置而非后置。** 输出确定；代价是段宽分布不均等——前面的段总是更宽，按段号做的任何优化都要考虑这一点。
- **`at` 故意 panic，`get` 返回 `Option`。** 给调用方两种风格的接口；代价是 `at` 的越界不是可捕获的常规错误。
- **最长段宽不缓存。** 留给需要它的少数场景现算；代价是每次调用都扫一遍偏移表。

## 边界与常见误解

- **空是构造不出来的状态。** `is_empty()` 恒返回 `false`，长度下限是 2（也就是至少一段）；把「长度为 0 的偏移表」当合法输入会先被 `new` 挡掉。
- **严格递增与「每段非零」是同一条判定。** 想单独检查「有没有零宽段」不必再写一遍循环；相邻相等的报错已经覆盖了它。
- **`partition` 的段数不能超过维度。** `num_chunks > dim` 报 `PartitionError`；`partition_into` 里段数由 `scratch.len() - 1` 推出，所以传长 6 的 scratch 去分 3 维会得到「5 段分 3 维」的错误。
- **`ChunkView` 的校验方向是「数据必须等于维度」。** 它不检查数据是否「不少于」；偏长也会报错，而不是截断。
- **视图与拥有版本的相等不保证同一块内存。** `PartialEq` 比的是 `dim` 与偏移内容；`to_owned` 之后指针必然不同，测试专门断言了这一点。
- **`is_empty()` 不反映偏移表是否真的为空。** 它恒返回 `false`，因为构造不允许空表；把返回值当成字段状态会误判。
- **`max_chunk_dim` 的起点是 `NonZeroUsize::MIN` 而非 0。** 因此即使所有段宽都是 1，返回值也是 1 而不是 0；用它当作「是否有零宽段」的判据会永远得不出「有」。
- **`partition_into` 会写出调用方的 scratch。** 它把偏移写进传入的缓冲区并借出视图；缓冲区在视图存活期间不能被另作他用，出错时则可能已被部分写入。

## 源码落点

- [结构定义与错误类型](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L20-L76)：`ChunkOffsetsBase` 的 `dim` 缓存注释、`ChunkOffsetError` 三种错误、`PartitionError` 与 `PartitionIntoError`。
- [构造三道校验](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L77-L146)：长度、首项、以及用 `NonZeroUsize` 合并「非零」与「严格递增」的循环。
- [取值与派生接口](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L148-L253)：`len`/`is_empty`/`dim`/`dim_nonzero`/`at`/`get`/`as_view`/`to_owned`/`max_chunk_dim` 与两个类型别名。
- [两条均分构造](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L262-L337)：`partition` 的段数检查、`partition_into` 的 scratch 检查、`fill_chunk_offsets` 的余数前置累加。
- [分块视图](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L339-L434)：`ChunkViewImpl` 的长度校验、`Index`/`IndexMut` 的 `at()` 调用与两个别名。
- [测试钉住的具体结果](/D:/opensource-repos/vector/diskann/diskann-quantization/src/views.rs#L452-L653)：`[0,3,6,9]` 与 `[0,3,6,8]` 两组输出、五种非法偏移的报错原文、`max_chunk_dim` 的三个样例。

## 参考

- [DiskANN 源码仓库](https://github.com/microsoft/DiskANN)：`diskann-quantization/src/views.rs`，本页符号出处。
- [Rust `NonZeroUsize` 的文档](https://doc.rust-lang.org/std/num/struct.NonZeroUsize.html)：本页只用它确认「非零类型的构造即校验」这一语言事实，不引用其内存布局细节。

## 与主核 / AI 的关系

分块方案决定了「一条向量被切成几段、每段多宽」，而段宽直接决定查表大小与距离计算的循环边界。这里的几条规则会在下游显形：段宽由余数前置决定因而前面更宽、校验只在构造期做因而非法表无法进入系统、维度缓存因而 `dim()` 恒可读。把这些当成「几个切点数字」去推断，会在按段并行、按最大段宽分配缓冲、以及空表假设这几处出错。
