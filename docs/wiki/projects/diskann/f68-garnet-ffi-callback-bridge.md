---
project: diskann
feature: garnet-ffi-callback-bridge
title: "Garnet 的 FFI 桥：函数指针接回宿主，标签判断无权决定几何接纳"
page_type: feature
schema_version: 2
refs:
  - path: diskann-garnet/src/garnet.rs
    symbols: [FilterCallback, LogCallback, ReadCallback, ReadDataCallback, Callbacks, matches_filter, log, Context, term]
  - path: diskann-garnet/src/lib.rs
    symbols: [create_index, search_vector, insert, SearchResults, Overflow, interpret_vector, overflow_results]
  - path: diskann-garnet/src/provider.rs
    symbols: [GarnetProvider, DynamicAccessor, compute_filter_decisions, expand_beam_filtered, expand_beam_accept_only, Rerank]
  - path: diskann-garnet/docs/ffi-design.rs
    symbols: [FilterCallback, LogCallback, ReadCallback, search_vector]
---
## 先讲个场景

查询已经带了标签，但宿主不仅保存向量，还保存属性、调用日志和结果输出缓冲。算法要在展开时知道候选是接受还是拒绝，宿主又要知道该用哪些上下文的键读属性、哪条日志能帮助企业追踪故障。如果让 Rust 直接访问宿主的对象，ABI 就会把内部布局暴露出去；如果仅把谓词拷出来，又丢掉当前查询和过滤条件。更麻烦的是，宿主往往先把属性写进存储，等到图已经开始收敛时才需要一个判断；这时温度计式的只读采样解释不了拒绝之后的行为。必须让回调同时看清是读数据还是提申请、是否应当覆盖默认值，以及谁来承担数据释放。源码把入口做成 C 函数，把筛选与日志作为额外的事件送回，从而让控制权在一次搜索中多次跨越边界。


## 一句话职责

`lib.rs` 的 `unsafe extern "C" fn` 把 Rust 索引暴露给宿主，`garnet.rs` 的 `Callbacks` 则封装宿主提供的事件入口；`FilterCallback` 回答一条属性是否命中，`LogCallback` 接收 UTF-8 故障消息，二者的含义不能由函数返回类型单独推出。

## 机制是什么

`create_index` 接收读、写、删、读改写、过滤和日志六个回调，连同维度、量化类型、度量、搜索图和起点等创建参数，返回不透明索引指针。应用检查日志、路由等是宿主职责；Rust 侧 `Callbacks::new` 把这组指针放入可复制的结构。`matches_filter` 在稍后发调用 `(filter_callback)(ctx.inner, ptr_or_null, len)`，值为空切片时明确送空指针；`log` 调用 `(log_callback)(ctx.inner, msg.as_ptr(), msg.len())`，注释明确 `Term` 位标明消息属于哪块区域。两路都不以结果对象回传大量数据。

**读值回来是另一层。** `read_multi_lpiid` 把批次、长度提示和键地址沿宿主入口送走；结果不是返回值数组，而是由回调对每条真实记录再传索引、值字节和长度。这个值与“宿主调用 Rust 的过滤”容易混淆：这里宿主是读请求的提供者，Rust 是调用者；过滤时 Rust 调 `matches_filter`，函数指针可能再次进入 Rust 的宿主适配器。真正的编排权仍在本 crate 的访问器，不是 C++ 存储代码调用自己设计的所有查询策略。

**并不是所有过滤都直接抛掉候选。** `compute_filter_decisions` 先为整个批次的 `filtered_decisions` 填上空的属性所对应的默认值，再仅对存在属性的记录发回 `matches_filter`。真正在展开时，几何谓词和属性谓词各自参与，`expand_beam_accept_only` 会先去掉不通过条件和起点，再按属性过滤结果做额外调整；`expand_beam_filtered` 则同一个结果可被标为接受或拒绝，交给上层处理。故“过滤回调返回否”不意味着向量永远不会被调用方的图算法观察到，更不能把传播距离的决定交给这个回调。过滤的拒绝判定由算法后续消费，过滤器接口也不接收要写入的邻接表或分布状态。过滤的拒绝判定由算法后续消费，过滤器接口也不接收要写入的邻接表或分布状态。过滤的拒绝判定由算法后续消费，过滤器接口也不接收要写入的邻接表或分布状态。


## 数据结构长什么样

源码筛选用的是具名函数指针类型：`FilterCallback = unsafe extern "C" fn(u64, *const u8, usize) -> bool`；日志是 `unsafe extern "C" fn(u64, *const u8, usize)`。前面的 `u64` 是宿主借以识别调用环境的句柄，路径不是把 C++ 虚拟表整体跨语言传递。这里不存在一个具有 `context`、`callback` 成员供对象长期持有的 `FFI` 实参结构；`Callbacks` 是六个函数指针的包装，筛选、日志只是其中两个。临时回调的共同数据由 `usize`、`*mut c_void` 等桥接参数表达。

`Context` 有一个 `u64` 的 `inner` 和一个共享的 `ContextState`，后者含 `quantizer_ready`、`insert_is_update` 两个原子标记。`term` 用低三位 `TERM_BITMASK` 区分七类记录，保留共享的 `Arc<ContextState>`，必要时克隆句柄给回调的异步/恢复流程。用固定数值上下文去编码读改写的目标信息，与控制流历史分开，不能将本地标志误当持久状态。

参数不是一律压成裸指针：索引以不透明 `*const c_void` 穿过 ABI，内部是带类型擦除 `Box<dyn DynIndex>`、量化类型与就绪状态的 `Index`。`GarnetId` 以四字节前缀加变长内容持有 `Arc<[u8]>`，解引用后只有外部字节。句柄可以克隆、丢弃，但每个调用入口仍须满足自己的地址与生命周期前提。其他输入若需与索引向量计算，先经 `interpret_vector` 检查量化类型给出字节长度；32 位元素数与指针对齐也是安全前提，未对齐的 `f32` 输入有 `PolyCow` 的拥有型复制路径，并非所有输入都零拷贝。固有不安全入口和安全的 Rust 类型内部分界不能混谈；传给回调的 `&[u8]` 更不是调用返回后还要保存的独立拥有型值。

**回调和指针不在同一种名单。** 过滤、日志及取属性只有很短的 ABI 签名，索引、向量结果、外部 ID 则是不同形态的对象。读数据和写数据的上下文指针与尺寸临时生成，交由一个外部函数使用；原始的 `SearchResults` 和 `Overflow` 则需跨多个 FFI 调用维护写入位置和剩余项，其中 `SearchResults` 额外写入自己的溢出 `Vec`，其寿命与借用输入分开。


**临时数据与拥有型结果。** 属性读取转为 Rust 切片后只对本次回调有效，回调可以把它算成布尔，但不应把地址当作跨操作保存。`SearchResults` 则跨几次结果写入存在：能放进调用者数组的 ID 与距离直写，剩余到拥有型溢出；`Overflow` 中保存实际字节与距离缓冲，游标来自已经交付的记录，而不是凭首尾指针猜测。`Context` 的低位写的是一类路由信息，归并进句柄值；它不承载向量数据。因此这里没有任何“一个结构放进所有回调即可处处通用”的布局。

## 怎么实现的

### 1. 用不透明句柄穿过命名稳定的入口

`create_index` 做参数转换并创建该句柄，调用者不得解引用其内部。`drop_index` 按 `Arc::from_raw` 接管创建时交出的所有权，让句柄对应资源正常释放；借出的搜索与查询过程仍须先满足调用方的寿命要求。导出函数包含 `#[unsafe(no_mangle)]` 及 C ABI，但 Rust 入口本身是 `unsafe`：非法地址可能未进入正常的错误分支就触发未定义行为，源码 `-1` 或 `false` 返回值只覆盖已经进入函数并可以判定的错误，不是内存错误恢复机制。

### 2. 创建期传入的很长的列表都是契约，不是装饰

读回调含键数量、值长度提示、键起点与字节长度、接收输出值回调及它的状态；写、删除还分别传键和值的地址、`usize` 长度并回布尔值。读改写另有长度与修改函数；写回长度是请求宿主准备好的值大小，回调指针与不透明状态成对。日志只给句柄、地址和长度，没有 NUL 结尾承诺。属性过滤传空数据时地址为空，空属性与未写属性可能走默认决策。

### 3. 把异步内部调用收敛成同步 ABI

`search_vector`、`search_element` 等导出返回数字或状态，内部访问器返回 future；适配层内部有专门的同步桥接，查询构造与搜索循环不能只按正常函数直接调用就看懂。`DynamicAccessor` 用池化 `filtered_ids` 保存长度前缀键、`filtered_decisions` 保存默认之后的状态。`Rerank` 同样用批读回全精度向量，这些批量底层由回调自行决定怎样完成，Rust 侧只按读到后返回处理。

### 4. 如何知道空属性该接受还是拒绝

`default_decision = self.provider.callbacks.matches_filter(self.context, &[])` 是在展开循环前对空输入取样。然后为每个候选填默认值；`compute_filter_decisions` 对缓存属性做 `read_multi_lpiid`，遇到一个被宿主发布的值才对相应位置覆盖。若某记录不存在属性，它保留默认结果，不自行假设该属性一定为空字符串，也不默认拒绝。仅对有属性的区域触发过滤器，由数据回调决定哪些位置需要覆盖。此接口与传统的过滤集合有差别，不能把默认值简写成固定返回 `true`。

### 5. `filtered_ids` 里同时有键与原始编号

`filtered_ids` 保存 `[4, id, 4, id, …]`。传给 `read_multi_lpiid` 时，其 `i` 是键索引，不是 `u32` 在扁平数组中的下标；于是判定数组按 `i / 2` 取，真实 ID 则取 `i * 2 + 1`。`compute_filter_decisions` 传入强类型 `u8` 读属性，得到 `attrs` 后只调用过滤函数；随后把候选按结果并入几何打分或拒绝的输出。纠正这一下标关系比把整个代码迁去 C 实现更重要。

### 6. 日志与过滤没有同一种返回约定

`matches_filter` 是布尔函数：接受或拒绝是谓词语义。`log` 返回无值，即使宿主日志层面失败也不能借此在这里制造一个 ANN 错误。过滤调用没有权限直接写官方输出缓冲，输出、截断和映射由后续算法或 `CopyExternalIds` 处理。源码内部还在 `Callbacks` 上封装固定错误、编号范围以及过滤决策；它们与日志混用同一个通用上下文，但绝不表示同一个动作具备相同完成保证。

### 7. `parallel_filter` 不在生产导出接口里

清单和旧模板容易把疑似机制写得比源码更广。Rust 源码中同名字样出现在 `#[cfg(test)]` 的测试侧，`parallel_filter(_context: u64, _data: *const u8, _length: usize) -> bool` 是用于验证并发调用的测试函数指针，并未被用作 `create_index` 导出的生产过滤实现。ffi-design 的筛选回调也是普通每记录判断，而非并行开关。不能在没有跨语言调用图与导出证据时把测试名当作功能保证。

### 8. 返回量不足与错误是两件事

`SearchResults` 把小端长度前缀和 `f32` 距离写进宿主所给缓冲，缓冲不足转存到溢出；调用者 `overflow_results` 配合继续取，错误 `-1` 不等于所有结果已结束。`Overflow` 在 Rust 侧以拥有型 `Box` 保存，转成不透明指针。调试用 `card` 的错误值是 `u64::MAX`，不能用零误认成空索引。另一个零值线索是 FFI 文档允许 `reduce_dim`、`delta` 等参数但源码当前忽略，不应拿注释宣称已经实现降维或半径过滤。

### 9. 错误清除与长寿命要分开看

若属性设为空字节时，函数会调用删除属性的路径，而非存储长度为空的普通属性值；若传入配置上的空指针，可能只是不操作。打包进来的指针、拥有型字符串、溢出对象不能随意用同一种释放方式：句柄或溢出由各自的转移函数接管，借用输入在回调返回前有效。导出 C ABI 的体验是短函数，底层却可能需要多轮异步搜索、属性读与回写，不能想当然地假设所有参与对象一直留在栈上。

把一次检索看作三段也更有助于定位问题：入口解析并建立临时对象，搜索用端上的字节逐步更新候选，收尾或溢出取回才把外部 ID 和距离交给调用者。若只在最后检查计数，就看不出标签缺失、过滤拒绝或图候选不同究竟发生在哪一段；三者的返回方式和影响范围不同。

## 一次操作里数据怎么变

先向 `create_index` 给齐过滤与日志入口，建索引后为部分向量保存标签属性。查询某节点时，访问器对邻接候选先问空属性的默认决策，随后读取部分候选的真实属性；有多少有效回传，就覆盖多少个对应位置。未读到的项留默认值，图的几何打分由访问场景完成，属性拒绝变为下一次展开的输入而不是宿主自动删除节点。过一会儿又取出一个更远的节点，它同样开始于这一轮已更新的默认值。

进入结果阶段后，如果确有量化重排，它先批读原向量重算距离，再通过映射把内部号交换为外部 ID。此时过滤拒绝的候选也不会从上一帧消失；若宿主缓冲太小，后续还保留溢出。若本轮是语义拒绝，本地距离和 ID 数组仍须按实际策略填，而不能把日志成功、收到一条属性或设置一个布尔都理解为所有相关数据同时提交。一次查询的数据由此分布在宿主属性、局部判定数组、图内候选以及最终输出等不同区域。
查询返回后，宿主只消费本次协议给出的计数与输出，不可据此假定整个标签集都被扫描过。过滤用于减少语义上收纳的结果，可能仍扩展被拒属性对应的图节点；真正库内要删除这个顶点还需独立的删除语义。一次结果溢出也不把下一条不在本地的输出写进这个缓冲，游标只在复制成功后才推进，未装下的前缀和值仍留在溢出拥有者，直到调用者继续取走。属性回传、判定接受、图节点结局、输出交付是不同数据状态，不能在日志上画一条统一提交线。

## 关键取舍

函数指针式桥接避免把宿主运行时内的对象交给 Rust 长期管理，也允许相同逻辑接入别的主机适配层；代价是这些指针存一长段时间，需明确其调度器、线程安全性、生命周期与出错返回。回调使读属性和图打分来回穿插，但局部代价集中在小判断、固定数量的指针调用上，而不是把所有属性信息复制进 Rust 对象。Refuse 或接受的信息有意义在过滤后的距离与输出过程，在底层图的几何去向则由算法决定，这是“过滤条件可下推”与“图完全删除不相关节点”之间的区分。

## 边界与常见误解

- **不是单向上调一次 Rust 就完了。** 读回调内部可以回调数据提供者，过滤入口也由 Rust 直接调用以取得默认值；全景需沿各次控制权交接，不是把所有字段从 Rust 扇出。
- **不是 `FilterCallback` 的签名里有个带状态的结构体。** 拿来的是句柄、字节指针和长度；状态嵌入临时上下文，而不是结构成员枚举。`Callbacks` 本身以函数指针为主。
- **不是所有标签排除都等价于图不去扩展。** 默认拒绝和打开过滤后的策略决定路径；`search_vector` 的过滤模式还要结合位图输入来理解。
- **不是测试回调或设计草稿就是生产 ABI。** `docs/ffi-design.rs` 文件自身说明它不编译；生产察看 `#[unsafe(no_mangle)]` 导出 `lib.rs`。`parallel_filter` 在该源码树仅是测试位置。
- **不是每个暴露参数都有实现。** 注释过时必须以实际分支为准；当搜索遇到非法指针、分配等失败，应判断是否能在安全层捕获，不能只凭 `-1` 猜所有情况已经由库转换。
- **不是日志或过滤的结果会进入调用者的距离数组。** 对应 ABI 不接收输出缓冲，图中的判断也先写进局部决策数组，只有后处理或底层输出操作用到真实结果列表。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-garnet/src/lib.rs` | `create_index`、`search_vector`、`drop_index` | C ABI 与句柄 |
| `diskann-garnet/src/garnet.rs` | `FilterCallback`、`LogCallback`、`matches_filter`、`log` | 一路往宿主、一路回 Rust |
| `diskann-garnet/src/provider.rs` | `DynamicAccessor`、`compute_filter_decisions`、`expand_beam_filtered` | 默认、缓存、下标与展开 |
| `diskann-garnet/docs/ffi-design.rs` | `search_vector`、`ReadCallback` | 阅读辅助的接口清单 |

## 参考

- [DiskANN Garnet 集成源码](https://github.com/microsoft/DiskANN/tree/main/diskann-garnet)：实际 ABI、属性和异步封装所在位置。
- [Garnet Vector Sets](https://microsoft.github.io/garnet/docs/vectorservice/overview)：标签与检索语义的宿主背景；本页没有用外部文档代替源码核对。

## 与主核 / AI 的关系

跨语言的过滤包装相当于把“检索谁”与“然后再判定”拆开，AI 应用中常用标签限定召回范围。此处真正的过滤不是事后从已有 top-k 中删掉不符合条件的项，而是将谓词接入展开与收集的路径。主核借鉴时需同时保留两点：语义谓词可以拒绝，几何扩展仍须正确；边界资源交给明确所有者，不把危险的 ABI 返回值包装成无条件的成功。


**以一次属性否决为例。** 宿主并非在后台把图整体删一片，Rust 也不是仅凭过滤结果直接写邻接表。它把一个属性判定送回正在执行的展开过程，由过程决定后续距离、是否接纳这次候选。读回调仍要为取得这些字节负责；日志只把错误字节发出，不改变构造返回。区分方向是读懂 FFI 桥的起点。




**重排照常走距离，不把接受看作没被读取。** 一个候选即使带上了拒绝标记，进入搜索输出之前仍可能参与全精度重排，因此查询吞吐未必随标签更高而线性减少。我们考虑的例子是属性可以影响候选被保留到最终结果的方式，不是提前删图。`Rerank`每候选距离后排序，`CopyExternalIds`才输出经过映射的外部字节；标签判断只覆盖属性判断数组。若只看名字或最终结果数，就会忘记这一层消耗。

**一次结果如何被真正读走。** 当结果数比 ID 字节容量大时，调用首先得到已写入的数量和一个不透明的剩余项对象。继续取要把它交回 `overflow_results`，并再次提供 ID 和距离缓冲。实现先从保存字节读取四字节长度，没空间就停在这个记录，不部分跨读；成功复制前缀、正文和距离后才推进游标。这个边界保护的是 真实 ID 字节，但调用者仍要遵守 ABI 一般不安全性、同一溢出对象不重复接管等规则。不要把正常返回的零与错误哨兵当作同一信号。




<figure class="wiki-viz" data-viz="diskann-f68-ffi-layers" data-kind="arch-layers" data-title="桥的两侧：C ABI 稳定入口与 Rust 类型封装，以及回调造成的倒转"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f68-ffi-layers.html" title="桥的两侧：C ABI 稳定入口与 Rust 类型封装，以及回调造成的倒转" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f68-filter-log-struct" data-kind="struct-layout" data-title="回调结构不是带上下文字段的数据对象，而是函数指针的窄接口"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f68-filter-log-struct.html" title="回调结构不是带上下文字段的数据对象，而是函数指针的窄接口" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

<figure class="wiki-viz" data-viz="diskann-f68-cross-call-sequence" data-kind="sequence-diagram" data-title="过滤的控制权交接：读取属性和 Rust 判定的两次跨越"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f68-cross-call-sequence.html" title="过滤的控制权交接：读取属性和 Rust 判定的两次跨越" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
