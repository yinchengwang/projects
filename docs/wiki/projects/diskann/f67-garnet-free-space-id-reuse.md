---
project: diskann
feature: garnet-free-space-id-reuse
title: "Garnet 的空闲空间图：一位记录可用状态，复用队列与量化切换决定何时取号"
page_type: feature
schema_version: 2
refs:
  - path: diskann-garnet/src/fsm.rs
    symbols: [FreeSpaceMap, ReuseGuard, Barrier, IdMinter, mark_free, mark_used, next_id, claim_id, existing_id, refill_fast_free_list, enable_reuse]
  - path: diskann-garnet/src/provider.rs
    symbols: [GarnetProvider, InsertGuard, Delete, SetElement, set_quant_state, backfill_quant_vectors]
  - path: diskann-garnet/src/garnet.rs
    symbols: [Callbacks, Context, Term, read_single_wid, rmw_wid, write_wid]
---
## 先讲个场景

一张图写着写着要删除顶点，再插入新顶点；如果每次都用一个新数字作为内部位置，长期增删与批量导入留下的空洞都会留在编号范围中。于是有人用“空闲空间图”做编号回收。这里的图不是图索引本身，而是若干位组成的状态表：哪一位已经放向量，哪一位可以再用。它必须挡住的并不只是一次同时取号，而是在后台量化回填期间，一个已经复用的号码被新写入旧格式数据，另一个进程却正把那个号当作回填对象。要做到恢复后状态不乱、普通插入又不必每回都扫完整张表，队列、计数与位图就必须各有明确位置。否则要么回收得太早，让两代数据落进同一编号，要么永远不复用，让旧图空洞不断累积。以下把底层位的含义与上层允许复用的条件分别列出。

四种用途不同的层：持久位图、可重建快表、原子计数和取号护栏"></figure>

## 一句话职责

`FreeSpaceMap` 管的是用户向量的内部 ID 池，起点 ID 是被保留的例外；它决定是复用已释放的号码还是开新号，为写入提供 `ReuseGuard`，使代码能在变更量化模式时对编号分配和相应写保护做协调，并在持久位图上维护已达用的总数。

## 机制是什么

`fsm.rs` 首先告诉我们快表是什么：`ArrayQueue<u32>`，容量固定为 `FAST_SIZE = 1024`，不是存储所有删除历史的无界 FIFO。持久位图每块有 `2^16` 个 ID，占 `2^16 / 8 = 8192` 字节；它是 `rmw_wid` 以 `Metadata` 词条读改写的位图，不是多份独立的逐 ID 记录。`has_free_ids` 用以标记可能仍有可复用项，空扫描可把标志清掉；`total_used` 按位状态实际变化更新；`RwLock<IdMinter>` 护住新号上界以及块扩容。

**三态是管理语义，不一定是三个位取值。** 文件注释说 Free、Occupied、Deleted。实际 `mark_id_unchecked` 的核心就是 `update_status(used, ...)`，持久真假对应可用与已占。删除后的旧号码恢复可用，新的向量写入才能让它再次被占用，源码并没有必要把一个已经可以分配的号码永远标成另一种“已删”。所以矩阵应把“删除旧向量后进入可用集合”与“还存在删除态”分开。移除身份映射、向量，或后续释放号码，是几个时刻；FSM 不会替其他词条做原子删除。

**两条取号路线。** `next_id` 先拿 `barrier.read()`，在允许复用且认为可能有空闲位时从队列取号，随后通过 `mark_used` 尝试把位从可用改为已占。若返回 `changed == false`，说明别人已经抢先占用或位图已经不是它以为的样子，就丢弃这个候选继续；队列空了则试图补货。真正新分配走 `id_minter.write()`，跳过被保留的起点号，用 `expand_to` 确保持久位块存在，再 `mark_id_unchecked(..., true)` 并推进 `next_id`。队列空不保证全局无空闲，它只启动一次补取。标志为假就无需为了简单插入先扫表。

**要求的并不是一个可回滚的状态表。** 位图从可用变为已占，一次 `rmw_wid` 是原子存储操作；读看见某位置、拿到队列里的号，再加上写向量是三段行为，不会合成一个事务。`mark_free` 也只把位置设为可用，且把新可用号放到队列。`enable_reuse` 是发布条件，不是验证位图所有状态已经一致；它的调用时机恰是后台量化回填使所有旧用户向量都有码的时候。源码这样安排，是为了让冲突后果可按有序操作变得良性，而非因为领取动作天生互斥。

三态对照：已占不能直接领取，已删可回收，空闲位可以被抢用"></figure>

## 数据结构长什么样

`FreeSpaceMap` 有 `callbacks`、`reserved_id`、`has_free_ids`、`fast_free_list`、`id_minter`、`total_used`、`reuse_enabled`、`barrier`、`refill_lock`。`IdMinter` 里是 `next_id: u32`、`max_block: u32`、可重复覆盖的 8192 字节 `buffer`；构造时把 `max_block` 设为哨兵 `u32::MAX`，再通过写入空块把它校正成已有最大块号。`Barrier` 只有量化已启用标志与 `max_id_for_backfill`，而 `ReuseGuard` 借用持有读锁的 `barrier`，同时记着通过此层分配到的具体 ID。

`ReuseGuard::id` 返回取号结果，`should_quantize` 对当前屏障取值，`max_id_for_backfill` 读回填写上界；更新已有 ID 时 `existing_id` 也取得读屏障，但不改变位图上的占用状态。相反，新分配的护栏并不阻止别的写者完成动作，它只是把一个阶段的标识与号码绑定，使回填边界可判断。锁的获取口径是屏障→分配所用锁，而不能叫某个未存在的“全局号段事务”。

**位地址有顺序。** `indexes_for_id` 先以 `id / BLOCK_SIZE_IDS` 选块，再按余数的八分之一选字节、按余数的模八选位。`bit_used` 用 `byte >> (7 - bidx)`，所以块内先消耗最高位，与仅看最短字节数值的直觉不同；查找和翻转共用该顺序。测试及阅读位图时要按这个指定顺序，而不是把十六进制字节中的最低位一律称为第一 ID。

**扩大表是追加块。** `expand_to` 若目标块未超过 `max_block`，不做事；首次成功初始化是从第一块开始，否则从 `max_block + 1` 到 `target_block` 逐块写零值并递增已发布上界。失败会留下已经成功的块前缀，后续调用不会把那些块当作新块重复初始化。但“已创建空间”和“已占普通 ID 的编号上界”分开：导入很大的 ID 可把表扩过去，期间中间位仍是可用，因此 `total_used` 的实际值需要和 `max_id` 分开读。

**两端重启都走持久表。** `new` 在 `Metadata` 词条检查第零块是否存在，存在就 `load_state`，否则只初始化第一块。加载时从高编号部分向下读块、反向遍历每个字节和位，记录最大已用号与总数，把低于该最大值的空位试着装回快表，最后恢复 `next_id`、`max_block` 和回填上界。边界上用有符号的起始哨兵表示尚无已用位；不能把 `max_id` 简单理解为最后一位的编号或已占计数。即便加载所有块都顺利完成，队列与计数也须基于实际位重放，而不能凭原进程内存中的快表倒推出整个池。

取号流程：先尝试抢用队列或扫表补到的号，失败才由新号分配器扩容"></figure>

## 怎么实现的

### 1. 把一次删号变成可再占用的位

`Delete::delete` 首先靠 ID 映射找内部号，删除两向映射，删向量，再对 FSM `mark_free`；`mark_id` 检查这个 ID 不是保留起点且不超过 minted 范围，随后 `mark_id_unchecked` 才 RMW 位图。只有这一次真的从已占改成可用，才原子减 `total_used`，并尝试 `fast_free_list.push`；快表满时这次入队被忽略，持久空位仍可被以后扫描补回。所以总数不是根据队列长度计的，队列被占用成功消费也不自动减数，总的变化发生在持久位状态真正改变时。SQL 页、邻接表和向量等高层对象可能仍留有旧同位词条，它们的清理不在于位图是否知道一位已经空了；反而并发复用后应当能识别新的占用，不让旧对象的延迟操作把新内容报成旧对象。

### 2. 从快表领取也要落地改位

`mark_id_unchecked` 的存储回调闭包中计算 `changed`，在成功后反映结果。取号循环并不相信每个弹出的旧项都仍可用，拿到 `changed == false` 便继续，而不是把同一个号码硬发给调用者；若剩空位怀疑过期，槽位可能是并行的领取者先用、或由别的逻辑写回，实际仲裁在 RMW 之内。扫描和补货只有 `refill_lock` 一把串行锁，另一个已经补好时立即返回 `true`；扫描时跳过全 `0xff` 字节，仍尊重 `next_id` 和保留 ID，向快表装到容量满即结束。

### 3. 新号不是扫描出的空号

真要新分配时，先把“上界当前值”作为候选，遇到 `reserved_id` 往后跨一个刻度，再用 `checked_add(1)` 计算下一上界，防止 32 位边界溢出。`expand_to` 建出足够位块后 `mark_id_unchecked(..., true)` 占位，最后写 `next_id`。这些序贯步骤在同一 `id_minter` 写锁内，因此不会因为上限没写就出现同一个新号被两个写者同时取到；相对地，通过快表取已存在位置只拿屏障读保护。

`enable_reuse` 只在屏障外把复用标志发布为真，而 `enable_quantization_if` 同时设置回填上界与当前新写入的码生成标志。两件事不能颠倒：可以先让可复用的号码被新写入占走，期间若把它们的旧状态误当成已经转换的码，便可能把原向量或错位码作为量化数据。暂停复用只是把那些号码排除出可分配集合，并没有冻结后续新生成的编号或所有更新。读取这些标志的路径因此都定位到给 `ReuseGuard` 的同一处屏障，而不是各自读取一次可能已经漂移的全局量。真实写入的压缩判断与回填预约在 `provider.rs` 被接到这个回执上，这才能解释一个前台请求为何会等待或跳过某个后台范围，而不需要抢一把覆盖整个图的大锁。

### 4. 删除后，别的词条可以滞后

`mark_free` 本身不会清掉其余词条，也不负责裁剪仍在图里的边。它和主删的先后关系也不是一个提交点：途中读若无映射可能查不到该向量，而该号码回到池中；一次新插入若穿到同一位置，旧词条可能随后才被覆盖。这使回滚必须留意“已复用的号码后来看起来像新对象”。`InsertGuard` 会追踪原状态、尽力恢复，并在失败时日志报告不一致；这不是可以不加判断地覆盖任意并发对象的理由。`mark_free` 的注释也强调，它只保证位和计数，不检查删除全栈。

### 5. 量化阶段才是复用真正被卡住的窗口

构造 `FreeSpaceMap` 有 `quantization_enabled` 与 `reuse_enabled` 两个输入：没有量化器或已经量化完，允许在先前的状态基础上复用；构造后回填必需时，先暂停复用。`enable_quantization_if` 在写屏障中执行准备闭包，把当前最大值设为 `max_id_for_backfill`，再把 `quantization_enabled` 设真之后释放写锁。`next_id` 在取号出口前持有读屏障，因此下发的 `ReuseGuard` 所见的标志和回填边界具有同一个阶段；此后对普通写起的实际压缩判断与回填范围预约再检查这些信息。如果已有复用正在发生，阶段切换要等相关读护栏结束，不能在它未拿到模式时就贸然重排。

### 6. 回填再回填，不是一个可有可无的状态标签

批处理的实质是按分片遍历已占用位并重读原向量，转换成量化码。即使两批任务持有不同区间，仍不能靠“一个任务已经开始”就认为其他号码也得到保护：构造层先用屏障定义哪些号码来自旧表示，外层工作区再对会碰到它们的插入或更新预约范围，避免把转换中的同一记录另一边改成另一种表示。进度计数本身只数完成的任务；是否能发布完成还要看最后确认者、持久状态和向量码的可用性。如果仅凭线程计数变成零就认定成功，便忽略了压缩或写回可能失败而没回报有效的编号。

### 7. 批量回填与已知先占的号码

`provider.rs` 的 `backfill_quant_vectors` 分片处理已占编号和范围，分数片有并发预约逻辑与完成计数。最后一个工作线程确认后，会把起点压缩并写回、调用 `fsm.enable_reuse()`，再翻转“量化码已经齐全”的持久标志并把 `all_quantized` 发布。这里发布顺序是代码行为，并非说任意失败都由这一个状态机修复。例如起点压缩失败可能提前返回，因此故障后不能仅凭标量旗标假定每个编号都已经有码。

### 8. `claim_id` 把导入号并入池

`claim_id` 用 minting 写锁，拒绝保留起点和 `u32::MAX`（因为加一不可表示）；若超过既有上界，会扩容、占用该位，把较低尚未创建号码的空位用标志反映出来，并把 `next_id` 设到导入号后一位。重复声明同一个号不会重复增加 `total_used`，因为它只在位真正变化时改计数。扫描发现缺口时，它也会把新开号的空缺纳入可重用集合；不要把任意历史单调性保证当成这个路径的协议。

### 9. 防止误把位表当成活跃图

`visit_used` 提供逐位遍历的回调入口，按最高位优先有效位顺序返回；导出或迁移读取占用名单时，应把这个底层访问与活跃图节点集分开。`is_free` 则明确从持久块读取一位，并有一次独立的块缓存向量。它不是直接读快表，也不是问图邻接表是否有这个号码。`refill_fast_free_list` 的读取没有把扫描结果在单个远端事务内原子封存；它的语义是尽力找到给 RMW 试用的候选，再由占用步骤仲裁。

### 10. 回填护栏与对象池并行

新分配结果的 `ReuseGuard` 一直借用 ID 分配器的屏障，而 `GarnetProvider::set_element` 又把回填范围保留挂在 `InsertGuard` 上；相应的临时缓冲与回填预约都有各自的 `Drop`。因此并发时先看是否处于量化过渡，不能仅过滤 `all_quantized` 真假就省略对更新、复用和回填之间的数据交接。本章仅解释编号与转换门，不把该护栏扩展为这些操作之间的数据库级事务。

## 一次操作里数据怎么变

空池新插入 A：mint 从零开始，跨过保留起点（若它为零）选到一个可表示的 `u32`，创建第零块，位标成已占，`total_used` 加一，上界移到后一位。删除 A 时，释放后的位已空、计数减一，并尝试递增快表尾部。再插入 B 处在允许复用窗口里，则可以先获得该号，由一次 RMW 将空位改成已占，失败就丢弃这份候选，不把失败丢掉位置理解成丢失 ID。

库重启时，位图重新载入本地的 `total_used`，空位尝试灌入新队列。即使重启使某些中间可复用状态不再在快表，也不代表号永久作废：扫描或新分配只选择正确用途。一次普通重复更新会调用 `existing_id` 而不新占位；不当回收且把它错误地标为空，下一次新插入就可能把同号当新对象，这是表与上层映射协作失配的典型事故。底层单个 RMW 的先后顺序让竞争中的位值最终有确定归属，却没法把映射、副作用与回收统一成一瞬间发布；恢复协议必须考虑这个边界。

如果删除已经开始并释放了位，而新插入了同一个位置，后续任何按旧对象身份执行的恢复或补偿都必须面对两者已经不是同一个代数的问题。源码不会在每一个词条上附加版本号来阻挡这种覆盖，而是通过控制旧号何时可复用、回填上界和预约范围，尽力消除最危险的交叠；遇到其他失败要看返回的具体结果并记录不一致。故这里应把“单次改位不会撕裂字节”与“整个删除插入流程可事务提交”明确分开。

量化切换时的三个时间轴：先交付旧号护栏，再封住切换，回填完成才开放复用"></figure>

## 关键取舍

用一张可重建的快表减少普通插入扫位图的开销，但快表不保证不含过时条目，冗余抽取与扫描开销由 RMW 仲裁承担。小块更新降低写整盘/全表代价，可是每块常见分配仍要读改写的完整记录，队列和缓存不是持久状态。`mark_free` 不检查“此刻是否还有人读旧号”，依靠调用契约和较粗的栅栏避免转换冲突；这和执行严格锁定每个号是两种交易。它适合把编号分配嵌入宿主原子 KV 服务，让总体状态经真实修改收敛，而不会承诺把并行图构建变成单一事务。审查此层更应关注阶段能否正确进入和为失败留下的余量，而不是只看分配器平时速度。还有一个实际限制是启动与全表扫描在本地要一次持有一块或队列容量对应的空间；可重建不意味着不需消耗时间，只意味着中途停下后仍能从持久位图恢复。

## 边界与常见误解

- **不是第三类独立删除位。** 注释描述从占用到删除再复用，代码持久化仅一位；删除之后空位即可能被占回，不能期待 FSM 一直追踪删除事件。
- **不是任意调用 `next_id` 就优先复用。** 只有 `reuse_enabled` 与 `has_free_ids` 同时允许才会尝试；无可用时 mint。快表满、扫描截断、上界之外与被保留号都不是存储越界的证据。
- **不是 `total_used` 可当回填进度或编号总数。** 新号与空位是按状态和上界分别跟踪，失败恢复、并发重试及导入都可能让这些量不同。
- **不是所有后端都共享这一套障碍。** Bf-Tree 页面的分配逻辑不同；Garnet 的工作是围绕独立内部号码、后台转换、宿主 RMW 来构建，不应把复用条件倒套到无关实现。
- **不是持久性等价于回调返回为真的单点原子命令。** 位图一 RMW 原子，分阶段操作不原子；重建队列是容许重复的缓存，不能拿它补过上层未完成的删除。
- **不是把导入或回收缺口留在范围之外就永远安全。** 保留的起点不属于普通池，`claim_id` 增量扩容会扩大可分配范围，而 `next_id` 与 `load_state` 决定重启后的起点和上界，三者应一起核对。

## 源码落点

| 位置 | 符号 | 看点 |
|---|---|---|
| `diskann-garnet/src/fsm.rs` | `FreeSpaceMap`、`IdMinter`、`ReuseGuard` | 持久位图与两层取号接口 |
| `diskann-garnet/src/fsm.rs` | `next_id`、`mark_free`、`claim_id`、`existing_id` | 取号、占位、释放与导入声明 |
| `diskann-garnet/src/fsm.rs` | `refill_fast_free_list`、`load_state`、`enable_quantization_if` | 补表、重开、阶段转换 |
| `diskann-garnet/src/provider.rs` | `Delete`、`SetElement`、`InsertGuard`、`backfill_quant_vectors` | 谁负责时序及失败后的补救 |

## 参考

- [DiskANN / Garnet provider](https://github.com/microsoft/DiskANN/tree/main/diskann-garnet)：本页 `FreeSpaceMap` 所在的实现目录。
- [Garnet](https://github.com/microsoft/garnet)：后台存储与原子读改写的宿主项目。实际逻辑以本任务源树为准。

## 与主核 / AI 的关系

编号重用是瘦索引避免空洞的常见方法，此处的亮点是把队列缓存、持久事实和转换屏障纳入同一个分配协议。对主核可借鉴的是把“可以对外用这个编号”的条件写在分配入口，而不是依赖后台各自猜进度；但主核若做事务内标识或页面回收，还需自己的可见性与恢复规则。它并不负责向量近邻质量，也不会提升计算精度；收益在于减少元数据查找与跨越不兼容生命周期。


<figure class="wiki-viz" data-viz="diskann-f67-storage-layers" data-kind="arch-layers" data-title="四种用途不同的层：持久位图、可重建快表、原子计数和取号护栏"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f67-storage-layers.html" title="四种用途不同的层：持久位图、可重建快表、原子计数和取号护栏" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f67-fsm-actions" data-kind="matrix-grid" data-title="三态对照：已占不能直接领取，已删可回收，空闲位可以被抢用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f67-fsm-actions.html" title="三态对照：已占不能直接领取，已删可回收，空闲位可以被抢用" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f67-pick-id-branches" data-kind="flow-chart" data-title="取号流程：先尝试抢用队列或扫表补到的号，失败才由新号分配器扩容"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f67-pick-id-branches.html" title="取号流程：先尝试抢用队列或扫表补到的号，失败才由新号分配器扩容" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>


<figure class="wiki-viz" data-viz="diskann-f67-reuse-timeline" data-kind="timeline-gantt" data-title="量化切换时的三个时间轴：先交付旧号护栏，再封住切换，回填完成才开放复用"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f67-reuse-timeline.html" title="量化切换时的三个时间轴：先交付旧号护栏，再封住切换，回填完成才开放复用" loading="lazy" style="width:100%;min-height:640px;border:1px solid #d5e3e7;border-radius:8px"></iframe>
