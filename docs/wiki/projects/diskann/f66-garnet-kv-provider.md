---
project: diskann
feature: garnet-kv-provider
title: "Garnet KV 上的 provider：图在 Rust 里走，数据按词条交给宿主的回调"
page_type: feature
schema_version: 2
refs:
  - path: diskann-garnet/src/provider.rs
    symbols: [GarnetProvider, DynamicQuantization, DynamicAccessor, Rerank, CopyExternalIds, get_neighbors, append_vector, SearchResults]
  - path: diskann-garnet/src/garnet.rs
    symbols: [Callbacks, Context, Term, ReadCallback, ReadDataCallback, GarnetId, read_multi_lpiid]
  - path: diskann-garnet/docs/ffi-design.rs
    symbols: [ReadCallback, ReadDataCallback, create_index, search_vector]
---
## 先讲个场景

你想把一份可更新、带过滤属性的向量图放进 Garnet。宿主要保存的数据、访问它时的锁和内存归 Garnet 管；图搜索、剪枝以及图邻接表的语义应由 DiskANN 负责。真正的难点不在把组件的名字并列起来，而在一次访问邻居时要先找哪个键、读完能否复用缓冲、图在没有某条记录时是否应该把它当成空表。设想用户给一条查询带上标签，递归展开要求每个候选都能读到字节，节点却已经被别的事务删走，或者值只返回了邻接表的一部分。调用者不能靠重新建一张本地大表掩盖这些细节，它必须先知道缺失与空记录的区别、什么时候会在远端看到一段图，什么时候只在本地重排结果。`GarnetProvider` 把外部身份、词条和回调拆开；`garnet.rs` 把 Rust 数据类型翻译成宿主的字节接口。这一页沿着一条查询追到这些边界。


<iframe class="wiki-viz-frame" src="_viz/diskann-f66-callback-layers.html" title="三层分工：图算法借访问器建模，provider 翻译记录，Garnet 回调执行存储操作" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>



<figure class="wiki-viz" data-viz="diskann-f66-callback-layers" data-kind="arch-layers" data-title="三层分工：图算法借访问器建模，provider 翻译记录，Garnet 回调执行存储操作"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f66-callback-layers.html" title="三层分工：图算法借访问器建模，provider 翻译记录，Garnet 回调执行存储操作" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`GarnetProvider<T>` 提供图算法使用的数据抽象：以内部 `u32` 定位向量记录、量化码、邻接表、属性与身份映射；对外的索引入口则通过 `SearchResults` 把结果交给 C ABI 调用者。远端记录读写由注入的 `Callbacks` 完成。

## 机制是什么

`provider.rs` 中 `impl DataProvider for GarnetProvider<T>` 把 `InternalId` 设为 `u32`、`ExternalId` 设为 `GarnetId`、`Context` 设为 `Context`、`Guard` 设为 `InsertGuard`。`GarnetId` 是带四字节长度前缀的字节串容器，解引用不包含长度；它和四字节内部键是不同层次的东西。`Term` 枚举另有 `Vector`、`Neighbors`、`Quantized`、`Attributes`、`Metadata`、`IntMap`、`ExtMap`。低三位随上下文通过回调传给宿主，保证同名整数 ID 用来取向量、取码或取邻接表时不会轻易相撞。

**一排回调，五种存储事务。** `Callbacks` 保存读、写、删、读改写、过滤、日志六个函数指针。`garnet.rs` 的 `read_multi_lpiid` 把 `[4, I1, 4, I2, …]` 格式的整批键交给一个 `read_callback`；回传时 `ReadDataCallback` 携带批次下标和值切片。`rmw_iid` 把当前值交给 `rmw_call`，再由闭包就地改写；这使邻居追加和空闲位翻转能被宿主作为读改写执行，而非由 Rust 获取一把全局存储锁。

**搜索沿图寻址，在后处理换取数对象。** `DynamicQuantization::search_accessor` 按 `provider.is_quantized()` 选用量化或全精度表示。`DynamicAccessor` 的展开先为每个被展开节点读邻接表，再拼成下一批键，用一次 `read_multi_lpiid` 请求返回这些候选向量。这里的“批量”是提交给回调的一次逻辑调用，不是 Rust 直接发 HTTP、或宣称每条记录只占一个网络包。`DefaultPostProcessor` 的 `glue::Pipeline<glue::FilterStartPoints, glue::Pipeline<Rerank, CopyExternalIds>>` 还会让量化路径的 `Rerank` 回到 `Term::Vector` 做批读，最后才映射外部 ID。`Rerank` 在 `!accessor.quantized` 时直接交下一阶段；不能把“默认 pipeline 含重排”说成每一条全精度查询都必须重排。


<iframe class="wiki-viz-frame" src="_viz/diskann-f66-multi-read-sequence.html" title="查询回端边界：邻接表一个键，候选向量一批键，缺失项由回调是否送出决定" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>



<figure class="wiki-viz" data-viz="diskann-f66-multi-read-sequence" data-kind="sequence-diagram" data-title="查询回端边界：邻接表一个键，候选向量一批键，缺失项由回调是否送出决定"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f66-multi-read-sequence.html" title="查询回端边界：邻接表一个键，候选向量一批键，缺失项由回调是否送出决定" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`full_vector_size()` 计算 `dim * size_of::<T>()`；量化码长度是 `quantizer.bytes()`，没有量化器则 `quant_vector_size()` 为零。邻接表单条记录是 `max_degree + 1` 个 `u32`，前 `max_degree` 个位置放邻居，最后的位置存数量，并非额外存储一条指向另一个数组的指针。`get_neighbors` 先调整输出容量，命中起点缓存可抄入并 `finish`；远端读取失败会得到空表，而读到后的长度来自末槽，随后由 `finish(len)` 恢复逻辑长度。所以 `append_vector` 读写整张定长表，只改有效前缀及末槽计数。

`GarnetId` 的 `Arc<[u8]>` 里前四字节是长度、后部是原 ID；`read_single_eid` 和 `delete_eid` 去掉长度交给回调。批量读则特意保留前缀，作为回调协议的一部分。`SearchResults` 同时借出调用者的 ID 字节缓冲和距离数组；能容纳的结果按小端 `u32` 长度加字节写入，不够的部分先进入 `overflow_ids` 和 `overflow_dists`，满到 `k` 就不再收。它不是无界的 Rust `Vec` 返回协议。

`GarnetProvider` 的 `ObjectPool` 分别给邻接表、过滤候选、过滤判定、重排邻居和量化缓冲做复用；起点三份 `DashMap` 分别缓存原向量、码与邻居。另有身份映射，`IntMap` 从外部键取内部 `u32`，`ExtMap` 做逆映射。`Callbacks` 本身并不拥有全部 `Arc<T>` 数据：指针可以 `Copy`，上下文里的状态另由 `Context` 保留，底层记录寿命仍受调用者和存储协议约束。

**把词条看成不同的记录，而不是一个“顶点对象”。** 正常写入的普通节点，属性词条可能没有键，没有量化器时码词条也没有键，它们的缺失与故障并不直白表示“删除”；但向量、身份映射和邻接表各有自己的词条。已经分配的顶点即使还没插边，邻接表在该路径也可能读到空；反过来，删掉向量后遗留的邻居 ID 也仍是图的一部分，遇到读不到的值并不意味着邻接槽位会被顺手清空。实现正是利用这两件事，让图的近似维护与索引词条的失效分别发生。

**值与键的相对布局。** 下面数字只说明布局，并不表示当前 Garnet 全库的固定记录宽度。内部身份映射的值是四字节 ID；全精度值的长度随元素类型变化，而 `Term` 的七个变体不含单独的批量读取词条，批量读写只改变调用方打包键的方式。`Vec<u32>` 中最后一项的计数保存在同一个记录尾槽，因而不存在额外一条“邻接表长度”的可独立读取记录。批量读结果的键索引、内部顶点号、外部的变长 ID 看起来都可能是整数，但它们的宽度与编码互不通用。

## 怎么实现的

### 1. 外部键先翻译，再选记录

`SetElement<(&[T], &[u8])>` 的 `set_element` 会先查 `to_internal_id`：已有就按更新用既有 ID；查不到就 `fsm.next_id` 分配。`DataProvider::to_internal_id` 从 `Term::IntMap` 读出 `u32`。图算法后来只拿这个整数，查邻接表和取向量不必每次都重新哈希外部键。

### 2. 起点与普通节点的取法不同

`get_full_vector` 在 ID 等于起点时从 `start_point_cache` 复制；普通节点走 `Term::Vector` 的单键读取。`get_neighbors` 的起点分支先查 `neighbor_cache`；不然才读 `Term::Neighbors`。写入邻居时 `set_neighbors` 与 `append_vector` 的 RMW 闭包会维护起点的邻居缓存。源码注释明确用 `rmw_iid` “to guarantee cache coherence”，因此不能把缓存理解成一个独立、无需更新依据的副本。

### 3. 需要时合并读，不是一律单条读

`Rerank` 先检查量化标志，再把候选 ID 编成长度前缀键，从原向量词条批量读。返回的 `i` 回索引到 `filtered_ids[i * 2 + 1]`，避免把批次位置的编号当作内部顶点号。`FilteredAccessor::expand_beam_filtered` 同样先读邻接表、过滤候选、批量读；根据 `quantized` 决定 `Term::Quantized` 或 `Term::Vector`。反而是独立辅助查询 `neighbors()` 对每个邻接 ID 逐个 `get_full_vector`、`to_external_id` 并算距离，展示的是调试/辅助路径，不是默认搜索内循环。

### 4. 量化标志决定读取空间

`is_quantized()` 要求有量化器且 `all_quantized` 为真。`all_quantized` 在初始化、载入持久状态或最后完成的回填会改变；量化器存在本身不够说明所有记录已经可做量化搜索。`DynamicAccessor::new` 会据此建合适的距离计算器。`Rerank` 确实会显式读取全精度原向量重算距离；但全精度模式经该阶段直接进入下步。

### 5. 双映射与失败清理

新增时依次写向量、适用的量化码、非空属性、`ExtMap`、`IntMap`；更新不重写两向身份映射。`InsertGuard` 未 `complete` 时，新建回滚清理各词条、映射并更新 FSM；更新保存四项旧值，`Drop` 中尽力恢复。这里没有全量事务日志。恢复失败用 `log` 报告“stored terms may be inconsistent.”；不是断言整次插入具有跨键原子性。

### 6. 宿主怎样回传结果，不止一种调用

读回调既可用于单键，也可用于一批键。`read_multi_lpiid` 开头遇到空批次便返回，并不向存储层提交空请求；有键时把原始编码数组的指针、长度和项数一起交给宿主，同时给驱动器提供 Rust 闭包实参作为不透明上下文。宿主读取部分值时只对命中的下标回调，Rust 再从下标找实际 ID。由于两端没有共用同一份切片所有权，闭包中的收集结果和更新后的缓冲由这次调用管理，不能将回调看到的字节指针直接保存到调用之后。

删除不需要批量路径，`delete_eid` 把真实字节的首地址交给宿主，不会拿带长度头的切片当作键。写入也区分固定记录与外部键：内部 ID 走已知值类型写入，外部 ID 直接传字节。这样的封装避免在每个 `GarnetProvider` 方法里反复手工计算 C 指针。对读改写的可修改区，回调允许就地改写，但其持久化完成情况只能从返回布尔值判断；调用者不能看到一份缓冲区被改过就认为提交已经成功。

### 7. 量化重排与普通输出在同一个管线上

`Rerank` 的清空、打包和读取均围绕访问器的 scratch 展开。它复用 `filtered_ids` 放键，用 `rerank_pool` 取容器，再以不稳定排序排列新距离。下一个阶段 `CopyExternalIds` 只映射已有内部 ID，不重新推断几何；它能及时处理读映射失败，但没有现成的网络重试或新图搜索。因此看后处理应先查 `DynamicAccessor` 的量化分支，再分别看 `Rerank` 与 `CopyExternalIds`，不能用其中一个类的实现概括全部。

### 8. 资源与异常路径的分层

`GarnetProvider::new` 从 `available_parallelism` 初始化池规模，量化池使用最终确定的码长；这不是每个查询各自进行动态容量规划。初始化还会从远端试读起点与持久状态，`InvalidQuantizer`、`StartPoint` 等错误用枚举区分，不是统一返回空表。`get_full_vector` 等读函数的 `GarnetError::Read` 到达图算法后被错误适配；邻接表读取的布尔值则在该层分支处理，空表也可能来自远端读取失败，这一点调用者须留意。对象池只提高局部复用，不承诺一个完整查询无分配。


<iframe class="wiki-viz-frame" src="_viz/diskann-f66-batch-fork.html" title="批读与单读不是同一条路径，代码里应按功能而非一律按批处理来理解" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>



<figure class="wiki-viz" data-viz="diskann-f66-batch-fork" data-kind="flow-chart" data-title="批读与单读不是同一条路径，代码里应按功能而非一律按批处理来理解"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f66-batch-fork.html" title="批读与单读不是同一条路径，代码里应按功能而非一律按批处理来理解" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

用一次无过滤量化查询作例子：上下文从 `create_index` 经 C ABI 传入。访问器按当前索引是否已量化选读取空间，展开某节点时 `get_neighbors` 先填局部表，算法选出待评分候选，`Callbacks::read_multi_lpiid` 在宿主的读事务里逐个回调有效值；Rust 中据下标把原值传给计算器。原始键和返回值都在访问期间消费，候选位置更新交给算法；不是为每个候选写回一块 Rust 向量永存库中。对于一次插入，先取得分配记录，填充向量并建立身份，最后由图算法调用邻接表写入与剪枝；这些动作不会因为都用回调而得到同一个事务。源码允许搜索与插入并发，所以读同一顶点时看到哪份值应服从宿主读写时序。

最终候选进入 `Rerank`：清空借用来的键数组与重排缓冲，把每个 ID 编码成同样的长度前缀形式，一次批读原向量；已返回的有效值重算距离、局部排序，再交 `CopyExternalIds` 转换身份。`CopyExternalIds` 对映射读失败直接跳过；默认输出受 `SearchOutputBuffer` 的 `k` 限制。距离、本地 scratch、远端记录是三种不同寿命的数据。

边界情况：邻接表里保存的 ID 可能已没有对应向量；批量读协议只要求对存在且读到的键触发数据回调，不能指望回调为缺失项占满一个值。`ReadCallback` 的回调实现以索引和值字节操作，条目不要当已知存在地解引用。日志、过滤返回值与读写布尔值分别走各自的语义，过滤只决定候选是否进入业务集合，不能当成磁盘写入已被回滚。

插入更新的时序也不同：`set_element` 先获取旧四项快照，写新向量、码和属性；更新不必重写两层映射。若调用者在 `InsertGuard` 没完成前丢弃它，就进入恢复逻辑，成功完成的正式路径才跳过恢复。换言之，先把新向量写到远端并不等于整个更新已经提交；后续读取必须按接口的完成与失败语义使用，而非把任一次写入返回当作全部图状态可见。

## 关键取舍

批量读把许多逻辑取数集中到一次宿主调用，省去 Rust 侧每次跨边界包装；但记录是否命中、结果怎样拼、调用者缓冲多大，依旧是协议问题。图算法的状态在 `GarnetProvider` 和访问器，持久记录则借现有 Garnet 存储；这意味着 Rust 可以保留真实图算法而不另造一套存储引擎，也可能把一次错误隔离在一个键、一次 RMW 或一个批处理里。接口层越薄，越容易把 Rust 的本地短锁与存储事务分开看，不过靠调用约定保证安全时，故障恢复也不能自动继承事务语义。实现用显式失败返回和尽力补偿换取可维护性，不把未生效的清理假装成全局回滚。

这里的调用是函数指针式桥接，不能仅凭出库名曰“Garnet”就断言它已经经过网络。`docs/ffi-design.rs` 的文件首注释明确说该文件不参与编译，只是导出符号与回调列表；接口的真实定义在 `lib.rs` 与 `garnet.rs`。

## 边界与常见误解

- **不是每展开一个邻居就必然发一次远端请求。** 默认搜索对候选是批读，邻接表自身仍是按展开节点读取；具体打包与延迟依赖宿主，源码没在此 crate 固定网络成本。
- **不是所有功能都统一用了批量。** 独立 `neighbors` 辅助函数仍逐条取邻居，而 `append_vector` 的原子读改写在宿主侧完成。
- **不是调用任意同名 Rust 函数就完成桥接。** `create_index` 签名接收六个回调；`Callbacks::new` 保存这组入口。函数指针的 ABI、有效指针与作用范围由 `unsafe extern "C"` 约定约束。
- **不是一张全局哈希表就表示全部数据。** 词条区分职责，原始调用者的 `SearchResults` 有容量边界；结果放不下时存在溢出对象，契约不是“永远分页返回”。
- **不能把文档、辅助函数与默认执行路径混写。** `docs/ffi-design.rs` 是符号清单说明，`neighbors()` 是辅助观察路径，默认搜索与重排使用自己的动态策略；`DefaultPostProcessor` 含 `Rerank` 也不等于全精度和固定图构建都必须重算距离。
- **不能用未提交的中间态替代正常输出。** 插入先写记录，算法随后才维护边；读端遇到不完整或已失效记录要按实际错误路径处理，不能擅自假定这是另一张稳定的内存图。源码中的尽力补偿有边界，也不把普通读改写写成分布式事务。

## 源码落点

| 位置 | 符号 | 观察点 |
|---|---|---|
| `diskann-garnet/src/provider.rs` | `GarnetProvider`、`DynamicAccessor`、`DynamicQuantization` | 数据抽象与策略装配 |
| `diskann-garnet/src/provider.rs` | `Rerank`、`CopyExternalIds`、`get_neighbors`、`append_vector` | 重排、输出与邻接表 |
| `diskann-garnet/src/garnet.rs` | `Callbacks`、`read_multi_lpiid`、`rmw_iid`、`GarnetId` | 回调及键编码 |
| `diskann-garnet/src/lib.rs` | `SearchResults`、`drop_index` | C ABI 输出缓冲与句柄寿命 |
| `diskann-garnet/docs/ffi-design.rs` | `ReadCallback`、`search_vector` | 契约参考，不是可执行实现 |

## 参考

- 源码仓 `microsoft/DiskANN` 的 `diskann-garnet` crate，工作区补丁核对到 317d537f0 所在树。
- [Garnet 项目](https://github.com/microsoft/garnet)：宿主的背景资料；本页机制以 crate 的快照为准。
- [Garnet Vector Sets 文档](https://microsoft.github.io/garnet/docs/vectorservice/overview)：宿主命令语义的外部背景，不能替代上述 Rust 源码审计。

## 与主核 / AI 的关系

这层是把图索引嵌进宿主 KV 的适配器，不是数据库事务内核。对向量检索而言，外部身份、原始向量、过滤属性、图的物理关系保留宿主管理，而 Rust 保留“展开哪些节点、怎样算距离、何时重排”的算法决策。它给主核的可借鉴边界是：适配层应暴露真实词条和事务，而不是伪装成内存数组。此页只按源码描述接口，不把性能优势当作已实测数字。
