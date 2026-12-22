---
project: qdrant
feature: segment-holder-swap-new
title: SegmentHolder 换段：新段先入列、旧段退场，为什么不需要重写旧文件
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, SegmentId, LockedSegment, add_new, add_existing_locked, remove, replace, swap_new, sync_segment_manifest]
  - path: lib/shard/src/segment_holder/locked.rs
    symbols: [LockedSegmentHolder, UpdatesGuard, acquire_updates_lock]
  - path: lib/shard/src/segment_holder/read_points.rs
    symbols: [segments_for_retrieval, read_points, read_points_over, _read_points]
  - path: lib/shard/src/segment_manifest.rs
    symbols: [SegmentsManifest, SegmentManifestState, NewSegmentToken, sync, preserving]
  - path: lib/shard/src/optimize.rs
    symbols: [finish_optimization, execute_optimization, unwrap_proxy]
  - path: lib/shard/src/segment_holder/proxy.rs
    symbols: [unproxy_segments]
  - path: lib/shard/src/segment_holder/flush.rs
    symbols: [flush_all_up_to, get_max_persisted_version]
---

# SegmentHolder 换段：替换的是成员关系，不是旧段里的每一个字节

## 先讲个场景

一名维护者观察到正在服务的一个分片有三张段，合段任务结束后目录里多出一张 UUID 不同的新段。此时值得问：新段是趁闲时从哪一时刻开始替旧段接收读取的？一张已经服务旧点查询的段，能否被改造成合段后的索引，还是让另一张全量建好的段接班？前端一次查询正在翻这张表，后台发布的新表到达时，它会看到新旧各读半张吗？从磁盘看，数据库没有给点位记录加一把防止别人扫到的通用行锁；从发布侧看，也没有把旧表的长度、页号和向量逐一改成新布局。

这里的答案是**先旁建，然后在同一份成员表的写权限里换成员**。单纯把一个可能变大的新段加进列表再随后删源段，读侧可能暂时同时命中新源值，或者先看见空的新表而丢失旧值。于是发布如何成为一个可见的边界，比建表本身如何快更重要。理解 `SegmentHolder::swap_new`、外层共享锁和读侧的获取方式之后，既能解释为什么旧段的引用不能在删除列表后立刻用 `drop` 当作文件回收，也能解释为什么版本文件、段清单和成员表各自有不同粒度，不能把“换段是原子的”扩大成“所有磁盘事务都是一个动作”。

## 一句话职责

`SegmentHolder::swap_new` 在已有可变成员的持有者上生成一个新 `SegmentId`，把新段加入可追加或不可追加表，再按输入 ID 从两张表中移除旧成员；它返回新 ID 和旧成员的持有句柄，不把旧 `Segment` 内容重写或递增其上业务版本。查询读取有保护的成员集合，由外层 `LockedSegmentHolder` 协调可见性，再结合点版本归并不同段里的同名点。优化器侧的公共构建与代理协议已在[公共骨架](f81-segment-optimizer-shared-rebuild.md)详述，本页聚焦持有者与发布边界。

## 机制是什么

**先在成员表上改变的是所有权和可查成员，不是点对象。** `SegmentHolder` 把 `appendable_segments` 与 `non_appendable_segments` 分别放在两个 `BTreeMap<SegmentId, LockedSegment>` 里，一张表管可继续追加的结构，另一张管不可追加的结构。`LockedSegment` 可以是原始段或代理段，存储它的包装通常带着可共享的 `Arc` 和读写锁；将 `LockedSegment` 从表中取走，只减少一个持有者，不能把已返回给其他调用者的同对象立刻清除。`swap_new` 的 `remove_ids` 是这张表里的虚拟编号，和持久目录 UUID、日志操作号都没有相等关系。

**原子性来自写锁所保护的小阶段，不来自两个 BTreeMap 操作本身自动互相绑定。** `swap_new` 确实依次调用 `add_new`、`remove`，并没有内建一个独立事务对象。调用者若已通过 `LockedSegmentHolder::write` 取得写锁，所有需要通过同一持有者的管理/读取路径都被挡在锁外；它们见到的是发布前或发布后的成员表。没有任何一读能在这个窗口看见“新、旧都走了”或“新旧同时保留”的后继状态。若在轻慢的构建期间一直占此写锁，读取与更新会停顿，所以优化的准备主要在另一条路径上做，只在最终交接时请求排他权。独立的成员引用若由外部克隆，它的存在只会延长对象的寿命，不能从它已持有的引用推出它在下一轮读到新表。

**新成员先入列的实现顺序是值得讲的细节。** `add_new` 取一个虚拟 id，接着 `add_existing` 检查该编号不在持有者中；`add_existing_locked` 判断 `is_appendable` 后把新成员放到其中的一张表。之后 `remove` 才遍历 `remove_ids`，每号先尝试可追加表，再从不追加表取；找到哪个就是旧的持有者，返回的 `Vec` 仍可能无法覆盖整个请求（未知编号或重复编号没有此集合成员）。`swap_new` 没有先校验一组源 ID，也没有循环逐张替换并让每次原子生效；它就是一个受调用环境约束的批管理方法。批调用本身返回普通元组，**不表达落盘成功或错误回滚**。移除之后，模型里不存在两张表中的名字，但被返回的旧对象可能仍活着。

**“替换”不是把新布局覆盖到旧 id 上。** `replace` 是另一个接口，先删除单一 `segment_id`，确认找到后才把传入对象用旧号加入；它适合有单槽身份的代理安装。`swap_new` 则生成独立的新号，输入列表可能填满被取代的多张段，输出的就是那些旧槽中的成员。这对对象身份很有用：已经引用旧号的异步调用仍能指对旧对象；新查询拿的是新号下的新段，不会误认为它还是原先的手写布局。`SegmentHolder::get` 查表按新/旧号分别返回，因此可在发布前后的表快照上看到一进多出，而不用在每行设置发布完成位。

**版本水纹的延续靠新段内点版本和读取规则，不靠换表时顺手加号。** `swap_new` 没有改段 `version`、点 `internal_version` 或 `max_persisted_segment_version_overwrite`。一段收到的 `op_num` 属于写入操作；换入的是承接这些操作的重写布局，其文件和持久版本要沿优化流程处理。持久的 `segments_manifest.json` 用 UUID 标识发现集合，`SegmentManifestState` 说明可否读与可否写，不是本次事务的提交序号。这一点跟 `Wal` 快照版本、点可见版本、`SegmentId` 这一随进程创建的表成员号要分开。

**段能读、段成员关系和段清单是三种事实。** 在优化 `finish_optimization` 中，前边已把新对象装好，末段先把代理上余下变化吸收，刷新并保存可加载版本，再 `swap_new`，然后把旧代理的延迟销毁登记在持表写锁内。发布后把写权降为可降级的读权，仍持有更新互斥锁，可做去重和清单同步。`sync_segment_manifest` 从当前成员推出 UUID/状态映射，而磁盘清单允许的不是“盘上精确瞬时集合”，它可先列未完成的段、也可在旧段已软删后暂时多列。故一次内存交接的结果必须和清单读到哪一个时间版本分开推理。

## 数据结构长什么样

看一个发布前的现场：`appendable_segments` 持有 `{5 → W}`，`non_appendable_segments` 持有 `{2 → P(A) ack代理, 4 → B}`。其中代理实际包含对来源的共享引用，再记录优化期间的处理增量；它可能在 holder 里阅读像旧段，外层却按代理方式归集。`P(A)` 不是另起的一份静态快照文件，而是仍有写入语义的成员。若此时 `swap_new(N, &[2,4])`，先分配未占用的新号，假设 `id_source.generate_new_key` 顺延到 6：将 `6 → N` 按其原始段的类型放进两表之一；再取 2 与 4，各自返回它们在代理层次中的 `LockedSegment`，并不继续回收它们包的实际来源。新、旧不是同一个对象的别名。

`SegmentId` 是当前 holder 的库内定位键，由 `id_source` 获取且对新 id 避让已有键；库恢复时不同进程可能重用同一数值来关联另一份数据，但不会跨重启承诺它是不可换代的持久身份。持久目录的 UUID／段路径用于确认某座具体构建，`SegmentsManifest` 的 `segments: HashMap<Uuid, SegmentManifestState>` 用 UUID 管理发现；有些状态只设置在本分片写入路径之外（例如随租约的优化态），不意味着 `swap_new` 在创建它们。`SegmentManifestState::Active` 可读也可写，`Optimizing` 可读不可作为普通追加去处，`UnderConstruction` 与 `Retiring` 不可按活跃段读；这是清单使用者的约定，不是对内存所有读取加的一层自动锁。

外层 `LockedSegmentHolder` 包括 `holder: Arc<RwLock<SegmentHolder>>` 与 `updates_mutex: Arc<Mutex<()>>`，后者生成 `UpdatesGuard`。它**不把整个 holder 包在 updates 锁下面**，允许读者读成员，同时不让新业务更新穿越发布交接。`holder.read()` 是短持有表的读权，`holder.write()` 才能走 `&mut` 成员管理，`upgrade` 的临时路径让优化先准备而最后才独占。`flush_thread` 串行化刷盘，`post_flush_actions` 是 `Vec<DeferredAction>`，每项有 `ready_at`、`ack_pin` 和可重复调用的动作；另有 `flush_dependency` 为副本写入留下的刷盘顺序边，`failed_operation` 与 `running_optimizations` 分别阻止过早收尾、给运行状态计数。它们不写入 `swap_new` 的返回值。

把表项和实体分开，就能分清“谁是成员”与“成员自己有哪些内部点”。表表的键是成员代号，值含一个仍然共同的成员包装。某个旧成员退出两张表的两张引用，不意味着某位读者保存的引用不再指向它，更不意味着其中每个子对象随表项删除。若在代理期间出现点移动，新位置可能在另一可追加段；只保留成员的代码看见代理和底层共享组件，要由具体读路径解释版本视觉。发布所做的是使当代定位成员集合稳定地进入下一态，因此表构造、表访问以及部件清理是不同范围的问题。成员数、表内最大点版本和已存版本又分别由各自的算法读出，成员 key 不要冒充持久 UUID 或一个访问计数。

## 怎么实现的

### 第一步：把新对象造在旧成员之外

换入的是一个显式的成员值；优化在提交前已按公共骨架处理可加载状态。即便是同一路径只创建了对象、尚未呈现完整内容的情况，按持久协议读取时也未达到发布资格。持有者只检查新 ID 是否被占用、根据类型放入表，不会重复执行建图，也不会把残缺目录重新制成有效段。候选若不完整，不能借从 map 取得句柄这个动作获得可读资格；`SegmentBuilder` 填内容、强刷与保存版本的主要职责见公共骨架，本节只取可发布的结果：`finish_optimization` 用 `Segment` 值执行 `swap_new`，通过 `Into<LockedSegment>` 纳入。

### 第二步：锁住更新，在短写窗发布

`finish_optimization` 先 `segment_holder.upgradable_read()`，这时还可有持有表读权的调用；再取得 `updates_guard`，让业务更新等更新任务退出发布窗口。最后 `RwLockUpgradableReadGuard::upgrade` 持有真正的写权，在写权范围内用 `swap_new` 移交。这里不是先把每张旧段写入锁住、再逐个换字段：已经拿到的旧句柄、`Arc` 旧段与仍在执行的旧查询可持有原对象。管理写权的用途是使新的表定位避开中间结构；读取旧对象、持有引用、执行一个较慢的向量计算都不妨害换表。

### 第三步：输入变化吸收是换入前条件

在这个锁窗外，代理已经记录着正在写入或删除的点变化。发布前，`finish_optimization` 在持有 `UpdatesGuard` 下再调用 `ProxyChanges::propagate`，把晚到差分交给新段，区别于前阶段已搬过去的批量变化。`optimized_segment.flush(true)` 落这些变化，再由 `SegmentVersion::save` 留下明确加载资格。若更早的一次传播错误，正常取消可以撤回代理，新目标没有成为活动成员。到 `swap_new` 之后，原有结果已经存在；若随后保存清单失败，不应把最新的对象当作“未发布而全盘回滚”删除。源码在最后返回前重新降写权，表明发布后工作与旧代理解除引用是分阶段的责任。

### 第四步：把新成员加入，再移除所指旧成员

`swap_new` 第一行实际建立的是 `add_new(segment)`：取虚拟键，校验新增号，按原始段的 `is_appendable` 判到表里。新成员在调用 `remove` 之前已经被写进 map，但遵守写锁协议的读方不能插入观察这一中间状态。随后 `remove(remove_ids)` 从可追加表尝试取再从不追加表试，返回对象按输入遍历次序和它在表中出现的位置。移除动作本身不改代理附带的 `Arc` 内容，也不需要先验证所有源 ID 都存在。调用 `swap_new` 前对输入 ID 的选择与唯一性、对此时可以执行的发布任务的有效性，需要调用者按操作场景保证。

### 第五步：用独立持有者延后不可撤回的物理动作

发布方收到 `(new_id, proxies)`，其中有 `old` 的代理包装。`finish_optimization` 枚举代理的延迟点，先准备去重列表。每个代理取最后已经持久确认的版本作为 `ack_pin`，用 `register_segment_drop(optimized_segment_version, ack_pin, proxy)` 注册一个后刷任务，而不是直接 `drop_data`。任务是销毁被换出代理引用的数据，不一定等于立刻删所有复制出的源数据；后台读取或 WAL 还可能依赖保留的字节，回收必须以后续持久水位和 pin 为依据，延迟动作可返回 `Retry`。

### 第六步：调用者参与保证成员编号与发布协议

`SegmentHolder::replace` 的 ABA 风险在于同一编号先删后加，若被观察的重入需要表内区分，需避免释放锁，`swap_new` 也应由当前持有写权调用。在发布 `UnsyncedProxySegment` 前，快照流程会先注册临时段到持久发现表、再存版本、再拿写权 finalize 与逐项 `replace`。内部的 helper 返回可解包持有者或错误，至少不应假定被换下的代理数量等于目标数；调用者如 `finish_optimization` 用 `debug_assert_eq!` 检查长度，这不是生产行为的错误分支。发布函数的返回不保证对全部编号的检查都成功：它是一个受调用协议管束的基础操作，不是单独包办快照、优化、搬迁的服务级事务。

### 第七步：读约束比单次取某段更宽

`segments_for_retrieval` 先取不可追加，再取可追加；它把当前成员的持有句柄收集进迭代器，并非锁住整个 holder 到检索完。每次都取得 `get_read_arc`，`has_points` 计算要读的 id，再用闭包读取匹配部分。源码注释给出一个关键交错：先读旧不可追加 A，再把某点移去可追加 B，随后读 B。先读 A 的调用可能看到旧值，但 B 作为较后的读取位置能看到移动后的副本；如果 B 先被删去，已从 A 取出的值可由后续版本归并保留。这里靠的是顺序与版本的配合，而不是让四条读调用处在同一个全分片事务里。

### 第八步：短读锁的内存原子性不是搜索共享快照

`read_points` 和 `read_points_over` 的通用核心是 `_read_points`，只持有每张已选择段的锁来检查和输出。它们处理传入的段句柄；`swap_new` 的排他锁保护如何贯穿一次完整搜索，又取决于外层查询 API 在什么范围持有表读权、是否通过 `read_points_over` 读取事先收集的句柄。该 helper 自己不给调用者承诺全查询和当前表处于同一时刻。服务从旧段拷贝下一份构件与新段读取多个版本，也要看版本和延迟点。这里只对持有写权的成员发布及遵守读协议时成立的结论立界，不替每一次多段请求假定存在以上一个全分片线性化点。

### 第九步：成员清单的写入不等于 `swap_new` 的结果报告

`init_segment_manifest` 在启用开关时由 builder 初始化 `SaveOnDisk<SegmentsManifest>`，`sync_segment_manifest(token)` 把额外 token 的 UUID 也放进重建映射，再通过 `manifest.write_optional` 进行比较写入。`from_segment_holder` 取当前迭代中的 UUID 并为持有者里的成员默认列 Active。关闭开关或未接入时这是带 `None` 的 no-op，不适合作为换段成功的充分条件。实际上 `add_existing_locked` 和 `remove` 只改变内存表，清理磁盘旧目录也没有在它们中执行；注释所说“所有变化经过这两点”不能推导“每个成员操作自动同步磁盘发现表”。显式发布路径必须安排 `sync_segment_manifest(None)`。

### 第十步：为什么清单可能比表宽，反而更安全

`SegmentManifestState::UnderConstruction`、`Optimizing` 的租约、`Retiring` 的时间在 `SegmentsManifest` 声明中明确写出读处理的差别。该类文档要求发现者能遇到列了但未完全创建的段、也能遇到已消失的段；前者要看持久保存的版本才认为可读。由于进程外读者不知道内存里下一次 swap 何时完成、也无法看到某个 reader 的最新句柄，清单带来的保证只是“内部表中可读的活跃材料不缺席”，不是“清单和每次内存表一同原子变化”。`sync` 调用 `write_optional` 只在有变化时写，异常只以 `OperationError::service_error` 返给调用者；它本身不负责重新发布或撤回已经 `swap_new` 的内存段。

### 第十一步：持久清单的比对不改变真实文件存活

`SegmentsManifest::preserving` 从已有清单保留优化或退役标记，只对当前重建仍列出的 UUID 恢复它们。若新段名在表里存在，`Retiring` 的时间或 `Optimizing` 的租约不会被同源的默认 Active 抹掉；已经不在 holder 的标记不会重新增添。重要处是 `new_id` 和清单 UUID 的层次不同：新包装从原始段读出 `segment_uuid`，代理通过内层识别为当前成员并不一定变成另一个独立目录。读扫描依赖 UUID 和状态，安排异步清文件则需要后续水位。清单同步成功不代表可以立刻删除目录，它只改变了发现表的状态。

### 第十二步：多读旧路径与新路径能同时活着

`LockedSegmentHolder::read` 给出的 `RwLockReadGuard` 保着访问期间的新旧表。读侧克隆出的旧 `Arc<RwLock<Segment>>` 可以继续用，不因表删了 id 失效；它释放前旧对象仍守住一些内存、映射或文件描述符。查询中的多个点按段独立读取、结果据版本去重；一个持有成员句柄的读取视图也不自动成为数据库事务。`swap_new` 不主动失效它们，这使同时运行成为可能，也意味着统计“发布结束后的空间和读取已全部换代”不能只采样当前目录文件数。

### 第十三步：区分表项、已发编号和版本字段

`SegmentHolder::len` 返回两个 `BTreeMap` 长度之和，成员加一、移除二在同一写权内后可能 `len` 变小；`generate_new_key` 的 `fetch_add` 则让曾分配的次数持续上涨。`swap_new` 添加新号并交出旧号持有的成员，不更新任一成员的点 `op_num`，不会改变点自身的版本。`SegmentHolder` 里的 `failed_operation` 是 `BTreeSet<SeqNumberType>`，`running_optimizations` 是计数，`updates_mutex` 是互斥，彼此不可互相代替。更新操作的绝对版本和成员表操作没有一一对应；单进程的成员号也不是重启后仍指同一目录的长期身份证。

### 第十四步：可见性与确认分别承担什么

换入之后，读侧立刻能看到新的整段可用布局和其下命中的向量；这不意味着另一个分片已收到所有点，更不代表写入已经落入底盘的每个文件。`flush_all_up_to` 的 `up_to` 检查段内部可持久确认值，`get_max_persisted_version` 从各段、操作和失败记录归并而得到安全的累计水位；它并不知道 `swap_new` 给新成员发的 id，也不以 `len` 或成员清单作为按点成功的约束。按版本推进的刷盘能处理新段和固定 pin，因而发布操作不需要自己给旧连接受访留下来做锁持有，但什么时候可以丢文件并不由 `swap_new` 的返回触发。

## 一次操作里数据怎么变

假设发布前内存 `{W(id5, appendable), A(id2, proxy)}`，点 11、14 在代理和旧布局上的版本不同，代理截断过点 11 的旧向量，新 N 只保留合并后的可读结果。持有更新互斥锁后，取得表写权：为 N 分配 id6、把它放入不可追加表，再移除 `A(id2)` 的代理槽。返回的是旧代理的成员包装。持有同一把表写锁的读者只能等到两个 map 操作都完成；成员身份的变化不等待持久清单已经写完。

现在点 11 的新查询读到 N 的值，旧代理对象仍可能由某个回调、运行中的旧查询或延迟动作持有。它们不是 N 的别名，持有老句柄的调用仍读取它的原布局。N 的刷新和版本文件资格在发布前完成，但磁盘段清单同步是发布之后的另一个动作：若同步失败，调用者知道没有完成这次磁盘操作，内存中的新成员工作不会随函数返回错误自动撤销。因此“表里的新段具有好语义”和“磁盘上的发现表是当前集合”须分别检查，不能合成一个开关。

此后提早强制清掉旧代理，会让持旧句柄的读取失去数据。正确的延迟动作等持久水位覆盖新段，并保留恢复仍需要的旧前缀，后台重刷才会计算何时可销毁。后续去重可能会清理延迟点或释放空壳，那是另一批成员表变化，不由 `swap_new` 再次执行。两个进程都可能分到一个数值相同的成员号，它仍不意味着同一个持久段，也不意味着点版本回退。判断一次重排的结果应联立读到的版本、成员表快照和清单，不能把成员数、成员号当作持久水位。

若换段导致原来的成员号 2 消失，新的成员号 6 出现在读表，这个事实可以直接在同一次表读权内核对。旧代理所带的那份点的值，不会凭一次成员 ID 删除就回退；读值还得与版本一起看。例如先前点 14 已在 W 中存了较新的版本，即使途中也在旧布局中有副本，归并要求选高者，不会把新表上的两点数变成三个。若另一点的向量命中仍需向后访问若干段，它所在段的读取/锁状态也可能让观测顺序不同。另一方面，必须按新的那次查询的成员集审阅结果，不能拿旧查询缓存中的一段值、再配上发布后的高版本号声称跨时间的一致视图。可测的属性是：遵守锁协议访问、版本归并后不丢点；不是给每条点拷贝下注与换表同时结束时才成立。

## 关键取舍

**旁建换取长时间不阻塞，交接设计成窄写窗。** 建新图和吸收代理大部分增量不碰最终表，读者绕开旧布局不变；代价是并发更新期间必须代理记录并保证质量，旧数据不可删除前不可只按目录清理。最优用例赢在读写可以持续，而不是让读持续拿到不属于自己查询的完整耗时内锁。

**分配新身份而淘汰旧成员，比原地覆写段落更适配共享引用。** 持有旧对象的路径看到旧值不再自动有效，它们通过点版本等规则与新段协调；也正因此旧对象不会因从 map 中离开就释放，`swap_new` 必须返回它们让调用者安排后续。采用 `replace` 则保持编号，服务的是有同一槽位身份要求的场景。

**内存成员切换与磁盘清单采用不同的可见性合同。** 内存表由管理锁与短窗统一，磁盘清单允许多列、容许未加载条目让异步发现安全；代价是磁盘读者需要能跳过并且知道就绪状态，而发布路径不可只改内存不调清单。清单同步失败、刷盘失败与召回都须有单独可观测位置。

**读多不付出所有段同时加锁。** 读侧利用不可追加先于可追加的次序，以及点级版本归并，允许移动和换段同时进行。这给并发带来扩展，也限制我们只能对遵守同一读协议的查询声明边界，不把它抬成每个独立多段搜索共有一个瞬时一致的全分片快照。

## 边界与常见误解

- **`swap_new` 不是两表合并事务。** 它实际 `add_new` 后 `remove`；调用方得持有写权并使读方遵守锁。注册未知旧 ID 不作为操作返回错误，也不是用新版本号记录重命名。
- **“一次换段”不等于“写一份原子持久清单”。** 已存在可读对象、创建 UUID、刷段、换表、清单同步、延迟销毁各具实现；清单还允许偏多列，不能视成每次读查询的精确磁盘集合。
- **删除成员不立即删除旧文件。** 新段可能替几个源布局，旧代理被递后续队列后才销毁；把旧对象从 BTreeMap 取出并未调用 `drop_data`，其结果也没有检查所有旧布局引用都消失。
- **`SegmentsManifest::sync` 的 upsert/discovery 语义与真实加载校验不同。** 同一 UUID 在发现表里出现不保证首位即可读，也不代表所有旧段都在写完后才能有资格。凭目录即可得正确视图，会混淆几种保证。
- **不能只凭“表里已经不存在旧号”决定可以删数据。** 当前读者可能保着旧段或其子组件，后台查询会按版本选择尚未被新布局覆写的副本；延迟销毁和确认仍在后续水位与任务路径实现。时间是另行的事件，优化器完成计数、成员号分配和段内版本都不会代替那些检查。
- **查询按成员定位，但不同调用不共享一份全分片事务。** 持有旧句柄读取时，发布可以在之后完成；先取表读权再借助版本读取时，源段移动次序和点版本也要参与解释。产品检索可继续使用，不意味着它在任意两次请求之间保持不可变结果；操作中调用的原子更新只在各自锁及采样合同内陈述。

## 源码落点

- [持有者字段、构建入口与成员管理](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_holder/mod.rs#L88-L142)、[add_existing_locked、remove 与 swap_new](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_holder/mod.rs#L312-L404)、[更新/读取外层](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_holder/locked.rs#L8-L69)。
- [读顺序与固定 handles](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_holder/read_points.rs#L45-L90)、[继承公共框架的发布现场](D:/opensource-repos/vector/qdrant/lib/shard/src/optimize.rs#L436-L567)。
- [清单、状态、维护约定](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_manifest.rs#L27-L121)、[清单构建与保存](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_manifest.rs#L127-L202)。
- [刷盘持久结果与确认水位](D:/opensource-repos/vector/qdrant/lib/shard/src/segment_holder/flush.rs#L318-L365)。

## 参考

- [Qdrant 官方：Storage](https://qdrant.tech/documentation/concepts/storage/)：集合、分片和段如何分层，以及为何优化较少改变对外接口。
- [Qdrant 官方：Optimizer](https://qdrant.tech/documentation/concepts/optimizer/)：索引构建、合并等优化的用户侧配置与背景。

## 与主核 / AI 的关系

对主核来说，把成员切换和文件生成分离，就是不把一次在线重建写成前台长锁任务。冷准备和热发布之间的安全界限，就是读者只能看见一个合理初始状态。这要求将锁的持有范围，以及旧对象何时还可读写清楚；用固定时间或调用延迟猜窗口，容易在负载变化时丧失。要让稳定生成具有可验证性，应该把“已发布布局”“已存新版本文件”“旧数据已可按参考回收”“外部仍能发现”分别列出来。

对 AI 语境，这与 Agent 换系统提示词或错误改用新记忆索引很相近：新模型或摘要可以在侧边算好，但不能在第一个读者只拿新、第二个只拿旧时隐藏冲突。更新策略同时要保留仍在消费旧记录的并发任务；可读的新摘要不等于无人需要原始证据，更不等于已经从日志、缓存或下游记录删除。可解释的方法比宣称“切换无痛”更重要。

<figure class="wiki-viz" data-viz="qdrant-holder-swap-steps" data-kind="step-machine" data-title="从可读候选到持表换员：写锁只负责短窗口"></figure>
<figure class="wiki-viz" data-viz="qdrant-holder-membership" data-kind="collection-state" data-title="两个成员表的外键和对象引用：旧成员退出但旧句柄尚存"></figure>
<figure class="wiki-viz" data-viz="qdrant-holder-before-after" data-kind="state-diff" data-title="同一点查询的前后命中：布局与存储位置换，逻辑值保持"></figure>
<script>window.pageTabs = [[1, 0], [2, 0], [3, 0]];</script>

[打开持有者换段、成员关系与查询结果的交互图解](_viz/qdrant-holder-swap-steps.html)。
