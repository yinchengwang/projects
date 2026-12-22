---
project: diskann
feature: search-output-buffers
title: 搜索输出缓冲：连续数组、可增长向量与平行结果槽
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search_output_buffer.rs
    symbols: [SearchOutputBuffer, BufferState, IdDistance, IdDistanceAssociatedData, capacity, position, size_hint, push, extend]
  - path: diskann/src/neighbor/mod.rs
    symbols: [BackInserter, Neighbor, Vec, is_available, size_hint, push, extend]
  - path: diskann/src/graph/glue.rs
    symbols: [CopyIds, SearchPostProcess, post_process, Output, SearchPostProcessStep]
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, search]
  - path: diskann-disk/src/search/provider/disk_provider.rs
    symbols: [SearchOutput, extend_output, SearchPayload, RerankAndFilter, IdDistanceAssociatedData]
  - path: diskann-benchmark-core/src/internal/buffer.rs
    symbols: [Buffer, SearchOutputBuffer, push, size_hint]
---

# 搜索输出缓冲：连续数组、可增长向量与平行结果槽

## 先讲个场景

图搜索可以算出几十个候选，但调用方只需保留其中几个。它们可能要把邻居编号与距离作为复合结果交给 C++ 或数据库层，也可能只需要编号；另一些场景还期望一次取得编号、距离与关联数据。若每个后处理步骤都自建一个 Vec、把结果重组后返回，既要在所有实现里重复做截断，也很难把“已经写满”这一事实传给上一层。

这里的输出缓冲不是一个新结果池，而是写入结果的接口。它从上游收到 `Neighbor`，写入调用者已提供的空格，或写入自己会增长的向量；新增量以返回的计数和状态表示。下面比较固定切片与增长容器，以及把一条结果的编号与距离拆成平行数组的形态。关键问题是容量何时能拿到，满了以后是否还有空间，以及一次搜索实际写入了哪些字段。

<figure class="wiki-viz" data-viz="diskann-output-layout" data-kind="struct-layout" data-title="三种输出写入位置：同形条目、编号距离两列与可增长向量的逻辑布局"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-output-layout.html" title="三种输出写入位置：同形条目、编号距离两列与可增长向量的逻辑布局" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`SearchOutputBuffer<I, D>` 把后处理结果向前端容器写入，统一询问剩余容量、提交一项、读当前长度和从迭代器填充。`BackInserter` 写入调用者拥有的 `[Neighbor<I, D>]`；`Vec<Neighbor<I, D>>` 自行增长；`IdDistance` 把编号与距离拆成同下标的两份切片。接口控制的是输出位置和结果数，不负责计算排名。

## 机制是什么

后处理用 `SearchPostProcess::post_process` 把候选迭代器写到 `output`。`Knn::search` 先运行图搜索，随后把 `scratch.best.iter()` 交给这个阶段；内核搜索窗口的大小 `l` 与调用者实际希望的结果数不由输出缓冲决定。调用者若传容量小的数组，`CopyIds` 这类实现会写入可放的部分并停止，返回的是写入数量。容量不足一般不是图检索错误，搜索仍返回已填的结果和统计；存储、距离或后处理步骤本身的系统错误另有错误类型。

`BufferState` 是提交结果的状态，不是消费者读取总览。枚举有 `Available`、`Full`。按 trait 的文档，`push` 也预示未来是否还能接收；添加最后一项时实现即可返回 `Full`，无需等下一次溢出尝试。这一状态不固定由所有 writer 的同一分支计算，它先是接口规约，各实现要一致遵守。`extend` 从迭代器最多填剩余槽，返回本次实际写入的数量。`size_hint` 从结构实时估计剩余位置；普通增长向量不能给出固定上界，返回 `None`。因此，`Some(0)` 与 `None` 含义不同：前者能确认已无可写位置，后者只是不承诺上限。

## 数据结构长什么样

三种形态分别保存不同数量的写入状态。下表按源码字段和逻辑含义并列示意，不表示可以把不同 Rust 结构拼成同一个类型，也不提供未经测量的 C ABI 偏移或总字节数。

```rust
// diskann::neighbor::BackInserter（源字段名为 buffer，不是 capacity）
buffer: &'a mut [Neighbor<I, D>]; position: usize; // capacity() = buffer.len()

// diskann::graph::search_output_buffer::IdDistance
ids: &'a mut [I]; distances: &'a mut [f32]; position: usize;

// diskann::graph::search_output_buffer::IdDistanceAssociatedData
ids: &'a mut [I]; distances: &'a mut [f32];
associated_data: &'a mut [A]; position: usize;
```

`BackInserter` 不拥有底层条目，只借一段已经初始化的可变切片；构造时容量为切片长、游标为零。`Vec<Neighbor<I, D>>` 的容量和长度由向量自己管理，新增条目可以重新分配，接口的 `size_hint` 没有必要读其物理容量。`IdDistance` 与附带关联数据的版本都有 `position`，成功写入一项时都按这个位置同时写入对应切片。它们的 `capacity` 方法返回 `ids.len()`。两个 uint 切片在机器内存里未必相邻，图会把逻辑配对画在同一行，而非硬说 `ids[i]` 与 `distance[i]` 地址相差固定字节。

`IdDistanceAssociatedData` 是源码中已有的三列版本，服务于需要外部 ID、关联载荷与距离的路径。它把关联载荷单独摆在一列，调用方可用同一编号查回数据库关联字段，不必把三元组装成一个通用的 `Neighbor` 再交给下游。`associated_data` 不一定是另一次查找的结果，也未必包含完整的原向量；后者属于独立请求，不能把三列输出当成已取得原向量。

磁盘后处理的 `SearchOutput` 另有一个私有包装，其 `output` 字段是 `IdDistanceAssociatedData<'a, u32, A>`，还有 `indexed_vectors: Option<&'a mut [IndexedVector<VectorData>]>`。这里的索引向量列用 `Option<Box<[VectorData]>>` 作每项，表示未必能把向量借出，但一旦有值，就是本次准备交付的拥有型批量数据，不是仅在 writer 临时借用的原查询切片。索引向量放进 `SearchPayload`，不混入外部 ID 或距离的标量。新增这种字段须检查列长和可选配置；不能因为公共距离写入器已经保证等长，就跳过附加列的检查。三列情况也需要各自在接受前检查，并非只有第一列存在就能默认为有效结果。

这些结构共同把“可写空间”与“已写前缀”分开：切片长度可以预留十格，实际长的只是当前 `position` 条；后面的格已经安全可写，但可能仍是默认值或来自先前使用者。单独持有额外 writer 时，调用方看到输出长度才能决定哪个范围的编号和距离配得上。读写游标且不负责写回长度字段的容器不同时，超过有效前缀的格子不可见，即便原型数组保留了它们。认作已写入的各项不必再次清空；wrapper 结束借用也不会自动将调用者数组全部清零。调用者凭返回总数量和实际有效范围继续读取，不应把完整预留长度当作结果长度。图展示的是输出接口的这些逻辑关系，而非 Rust 的结构体二进制布局。

<figure class="wiki-viz" data-viz="diskann-output-capacity" data-kind="flow-chart" data-title="固定写入器：未满追加、填到最后一格即报告 Full 与满载后再推的区别"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-output-capacity.html" title="固定写入器：未满追加、填到最后一格即报告 Full 与满载后再推的区别" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 一、接口定义先让所有后处理共享一次写入

`SearchOutputBuffer<I,D=f32>` 的 `D` 默认是 `f32`，但底层包装保留可替换距离类型；`BufferState` 带有提醒必须考虑返回值的属性。`current_len` 取已写数量，`push` 写入一个 `Neighbor`，`extend` 从迭代器尽可能多写入，`size_hint` 报告剩余。`CopyIds` 是只有 `output.extend(candidates)` 的默认后处理，其输出元素是访问器的内部 ID，其他策略可通过关联的 `DefaultPostProcessor` 换成外部 ID、带附加数据的元组或经重排的结果。此处不能把 `CopyIds` 的名字理解成实际进行了映射；磁盘的默认后处理是 `RerankAndFilter`，内存英文路径的 `Translate` 才会执行内部到外部号的转换。

### 二、固定连续数组用位置做容量判断

`BackInserter::new` 从调用者的切片创建 writer 并置零。`size_hint` 使用数组总容量减 `position`；`push` 在游标超过或达到长度时返回 `Full`且不写，未满才把一个完整 `Neighbor` 型值放到 `buffer[position]`，再推进游标。两列与三列变体都要求能成功写入便留下对应项。若第一次 `push` 就给某列末尾位置分配最后一个空槽，则写入成功后返回 `Full`；若写后仍有空位则返回 `Available`。第四个邻点不能再改已写前缀。这与首次面对已满 writer 就立即拒绝是相同状态规约的两个入口，策略执行者看到 `Full` 就不应再认为下一回调可成功写入。对可增长向量来说，满只意味着当前后备长度用完，下一次会分配而不是拒写；应用层的 k 上限应由自己的计数或裁剪处理，不能盲目依靠 `Available` 限制输出数。

`extend` 用 `zip` 把从 `position` 起的可写槽与输入迭代器一一配对，只写配对成功的条目，最后增加实际计数。Rust 的迭代器和切片借用意味着源序列还没到末尾但目标已装满时，写入循环就会自动终止。因为 `BackInserter` 实现取的是 `&mut` 目标切片，若其容量为 0，尚未填任何条目时 `push` 会直接回 `Full`；不会调用它去借用未初始化 `[Neighbor]` 的读取动作。这个拒绝说明这一轮已写入零，不会把零当成长度满后下一条才失败。

### 三、可增长向量只需保持追加语义

`impl SearchOutputBuffer for Vec<Neighbor<I, D>>` 让调用者可以只准备一个空向量。`push` 追加条目并返回 `Available`，即便它当前预留空间刚好用完，下一次还要扩容也不改变这里的可用是相对功能而言的，即没有固定容量拒绝。`extend` 记录前后长度并整段 `Extend::extend` 追加，返回值是两者差值。`size_hint` 是 `None`，所以不要将 `None` 当满或在循环外以 `size_hint() == Some(0)` 判终止：真正的完整迭代器驱动应当依赖输出接口的写入/计数契约。分配器能预留多少、是否摊销重新分配由 Vec 实现负责，本 trait 没有提供“绝不再分配”的承诺。

### 四、拆成平行列后共享一个已写游标

`IdDistance::new` 先检查两类切片的 `len` 一致，不等则 panic；能成功创建便表示已有等量的编号和距离槽。`position` 同时记录两列已写的位置，成功提交时直接把同一个邻居的 ID 和分数写到对应列。`current_len` 和剩余大小只需读 `position`、`capacity`；输出接口没有允许独立推进其中一列，因而其他模块读取前可相信同下标匹配。它省的是把 ID、分数重新包成 `Neighbor` 再沿接口传递的那次打包；底层候选仍通过 `Neighbor` 进入，不能把接口解释成距离完全不再产生。

`extend` 把从游标后的编号列、距离列与输入邻居做三层 `zip`，同步写配对项，再给共享游标加上写入数。结构并没有挪动游标前的有效前缀，两个列存在预先装入的旧值也不代表已经写够容量。相反，调用者传入两个长长度相等却不是所需内容的数组，只是借给 writer，初始有效长度为 0；它不会按“数组非空”自动把它们当成先前结果。

### 五、三列变体及磁盘的可选索引向量

`IdDistanceAssociatedData` 在 `new` 里分别断言 `ids` 与距离、`ids` 与 `associated_data` 的长度相等；`push` 在三列同一位置写入，`extend` 同步写三项。关联数据突破标量接口：trait 的元素类型可变成 `(I, A)`，其 `Clone` 和 `Send` 约束由实现规定。在磁盘搜索输出处，`SearchOutput::new` 还会检查可选的 `indexed_vectors` 数组长度与 `ids` 相等，不等时返回索引错误。`push` 先经同一容量门控更新 `IdDistanceAssociatedData`，如配置了索引向量，再填同位置的槽。调用者必须为请求的附加输出预留空间；只给三列却请求了额外列，不能被子类自动补齐。

### 六、填满状态如何影响下一阶段

`BufferState` 的定义面向将来是否成功，所以最后一个成功推入也可能得到 `Full`；典型的内存 `post_process_as` 正是先 `output.push(...).is_available()`，不可用时不增加返回的写入数并结束该阶段的输出循环。若最后一项恰占满，写入已发生，却仍会停止继续扫描。这意味着一个刚好够 k 个位置的输出，不必为了发现“已满”再取出并丢弃下一项；当它仅可用时，计数加一，表示在这一步之后仍允许尝试追加。此判断与 `size_hint() == Some(0)` 在刚填满的固定 writer 上相吻合，但不能拿后者替代所有实现都必须遵守的状态规约。

### 七、填充多列与可选向量的两种路径

`SearchOutput` 是磁盘访问器与该搜索后处理的局部类型。它的 `extend` 保存起始长度，对每个输入先调自己的 `push`，若返回 `Full` 就跳出，最后用长度之差报实际写入；所以它也会在成功写入最末一格后立即停，没有把“成功”误当成允许继续。这里的扩展循环与纯切片的逐项填充形式不同，没有强制二者同一个控制流；一致的是已填数量、拒绝再多填和保留对应关系。带索引向量的后处理在 `extend_output` 中另有按 `size_hint()==Some(0)` 的提前检查，读到提示为零便不再消耗重排结果。没有索引向量时直接走忽略该附加列的 `output.extend` 路径。带索引向量时，每项还可能从距离缓存移出此前保存的真实向量；没有复制件就向底层取一份，并增加计数。即使 `push` 告知已经填满最后一项，返回时也已经把这项及其向量交付完成，后续循环才停止。

### 八、状态不决定候选质量，后处理决定

图遍历的 `search_scratch(l, additional)` 仍由 `Knn` 申请；当调用者传入长度为 3 的固定 writer 时，图搜索并不把窗口变成 3。较深的后处理可能收到完整优先队列，却只把自己的前几个结果交给 writer；也可能重排后按新顺序写。内存 `Translate` 在实际写入前对每个候选尝试内部到外部号的映射，缺失映射可跳过，遇到输出不可用则停止。此类跳过发生在 writer 看到之前，固定缓冲只会收到未跳过的候选，不能为被跳过项留下空洞。磁盘后处理可能先对候选做全精度重排并追加外部关联数据，然后才经 `extend_output` 写到上述可适配接口，因此距离和排序属于谁应在调用位置分清。

### 九、适配不同数据边界的位置

统一输出接口也用于测试型和 bench 型工具。`diskann-benchmark-core` 的内部 `Buffer<'_, I>` 根据底层 `Inner::Slice` 或 `Inner::Vec` 分支：切片写入时先经 `get_mut` 确认当前格，满则 `Full`；向量则追加并保持可用。这种工具层输出只保留 ID，丢弃额外分数；其行为和图内核输出共同证明接口抽象的是交付位置，上层可以为了基准而摘掉字段。真正需要分离列、附加载荷、连续结构的业务路径，自选适合消费方式的 writer，不意味着每种 writer 都返回完全相同的缓冲区或排序。特别是关联数据和可选索引向量的长度，均是构造时的确切检查或前端要预留的资源。

<figure class="wiki-viz" data-viz="diskann-output-diff" data-kind="state-diff" data-title="相同候选写完三种容器：连续条目与两列镜像保存相同业务内容"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-output-diff.html" title="相同候选写完三种容器：连续条目与两列镜像保存相同业务内容" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

设候选迭代器按既定后处理顺序给出 `(4, 0.35)`、`(2, 0.15)`、`(8, 0.80)`，预定容量都是 3。这里的顺序是送给 writer 的流，不是另宣称所有搜索一定会产生此顺序。先用 `BackInserter` 包装 `[Neighbor::default();3]` 的本地数组，三次结果分别把对应完整编号和距离写到 0、1、2 格的 `position` 指向处；索引的有效前缀成为 `[(4,0.35),(2,0.15),(8,0.80)]`。第三次成功写入后，writer 的 `position=3`，`size_hint` 为 `Some(0)`，返回值是 `Full`；若还有第四个邻点 `(6,0.2)`，它直接拒绝，不替换现有任何项。最后两个未用格没有有效语义，下标在有效区之外的默认值也不能当作结果。接下来一次成功写入才会改变其后某格的 `position`；对已满足上限的写入器，第四次尝试本身不改变两列或连续数组的业务内容。调用者必须保存 `push` 返回的状态或最后读取 `current_len`，而不是假设容器长度总等于实际写入条目数。

若同一个候选流交给从零开始的 `IdDistance`，先调用时 `ids[0]=4`、`distances[0]=0.35`，游标变 1；再写时分别进下标 1 与 2。第三项之后两列前缀各自为 `[4,2,8]`、`[0.35,0.15,0.80]`，仍是一个索引位置对应一个结果。`current_len=3`，剩余 `Some(0)`，两个列没有被 writer 静默改成升序；它们与连续结构里的业务对都相同。其 `extend` 的分支若一开始只有一个空余槽，输入即使有四项，也只会写第一项并返回 1；它不会视第四项更有价值而替换第四项。要按距离取最优者是队列和后处理做的决定，不是容器满时自动保留最低浮点值。

换用独立的可增长向量，默认已写 0，前三次追加新增三项，第四项也可加入而长度变 4。固定样式查剩余可写的数是 0，提升为 `None` 是向量本身未知上限的抽象结果，并不表示当前没写入。考虑混有过滤的步骤：第一候选被跳过时，到达 writer 的候选流只有其余项，输出下标与源迭代器的遍历下标不一定相同。调用者要按输出长度与返回计数取结果，不用源位置强行索引已写的前缀。`SearchOutput` 的附加索引向量在第三项插入时还需在该下标存对应可选值；这条路径会在访问已有全精度缓存时把它移出，以便连接到输出而不长期留两份。缺复制件时从底层顶点 provider 读取；计数在写入之前增加，之后再看返回是否 Full。若采集向量的读取失败，错误会向上层传播，不会用 `None` 偷换为正确向量。多列如果漏写，则会破坏列对齐，而不只是少一个统计字段。

## 关键取舍

返回容量状态让热路径能确认何时该停，但比“push 后永远返回成功”多一个需要判断的结果；枚举被标为必须处理，防止调用方意外忽略满状态。固定切片不需要 writer 拥有它的内存，支持复用同一套存储或输出到前端预留区，代价是容量紧张时可能少写。可增长向量让数据完整性更显式，却将扩容放在交出结果之后，并且没有固定的终止容量提示。因而后续需要错误分类时，应把“结果上限截断”与“后端求距失败”分开：前者可预期且能读返回数目。

拆列适合下游直接消费编号列或距离列的批处理。两个可变切片来自不同位置，不能从 Rust 接口推出实际存储在物理页、缓存或 SIMD 中绑定到同一宽度；它省的是接口对象打包，不是把距离丢掉或取消查找。借用同一 `position` 要求实现维持下标对等；构造时校验的是初始长度，并非每个消费者另外再核对已写项。若在独立 API 层自己同时调用多个 writer，就无法由没有事务的接口补偿两次写入之间的失败。

## 边界与常见误解

- **可增长的例子是 `Vec<Neighbor<I, D>>` 的缓冲实现，不是一个另起名字的抽象容器。** 它可对调用者追加不设上限，但并未修改 `output` 的底层所有权；适配 `BackInserter` 时仍是调用者拥有的定长切片。写入容量和优先队列的搜索窗口是两个参数。
- **“满了就拒绝”并非所有实现都同样使用失败布尔值。** `Vec` 会一直 append 并返回 Available，且 `size_hint` 为 None；固定写入器已经成功填最后一项即可返回 Full，应把成功写入数与 Future 状态分开读。
- **拆列不保证内容同步的数据库事务，也未改变搜索排名。** 列表的下标只由同一个 writer 的提交推进；容量不等在构造时即会触发断言，各类输出可理解成同一组候选，但业务上需要重排或转换要由后处理明确完成。
- **接口的 `D=f32` 默认参数不表示所有载体均为浮点或都保留距离。** 基准的内部 Buffer 丢弃分数，只输出 ID；磁盘还有关联数据与索引向量的独立列。某 writer 的参数类型和可用列，必须与实际输出请求相符。

## 源码落点

- [输出 trait、状态和适配构造](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search_output_buffer.rs#L8-L100)：容量提示、push、分数和下标不变量的含义。
- [两列与三列写实现](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search_output_buffer.rs#L102-L237)，[切片与 Vec 实现](https://github.com/microsoft/DiskANN/blob/main/diskann/src/neighbor/mod.rs#L212-L302)：满状态的边界和写入回报。
- [CopyIds、Translate 类后处理入口](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/glue.rs#L657-L705)，[还原内存输出循环](https://github.com/microsoft/DiskANN/blob/main/diskann-inmem/src/provider/mod.rs#L529-L580)：如何把候选写到 writer。
- [磁盘可选输出列与磁盘填充](https://github.com/microsoft/DiskANN/blob/main/diskann-disk/src/search/provider/disk_provider.rs#L315-L418)：校验列长、包装分数和索引向量、遇满停止。
- [基准型 Buffer 的分支](https://github.com/microsoft/DiskANN/blob/main/diskann-benchmark-core/src/internal/buffer.rs#L52-L84) 与 [实现测试](https://github.com/microsoft/DiskANN/blob/main/diskann/src/graph/search_output_buffer.rs#L257-L356)：对照只留 ID 和固定窗口的编写。

## 参考

- [DiskANN 仓库](https://github.com/microsoft/DiskANN) 与 [SearchOutputBuffer API](https://docs.rs/diskann/latest/diskann/graph/search_output_buffer/trait.SearchOutputBuffer.html)：Rust v0.63.0 主线的输出说明；本页不引用旧 C++ 容器约定。写入例子为接口手算，不是计时实验。

## 与主核 / AI 的关系

数据库的查询流水线也常要输出 ID、分数和外键载荷，但一次返回太早截断会在上层看不见未处理候选。这里的原则是把输出容量问题从候选排序中隔离，由明确的计数和容量状态对外报告；“只写一部分”不等于求距失败。AI 检索若后续还要重排、招回更多候选或拼接引用上下文，调用方可按需要保留分数或关联数据，而基准可以只留 ID。独立列便于把编号列直接送向消费端，连续条目适合统一搬运，扩展向量适合长度变化的结果；它们的取舍应由后续数据形态决定，不改变排序算法本身。
