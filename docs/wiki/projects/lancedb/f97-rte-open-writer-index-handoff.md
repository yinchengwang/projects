---
project: lancedb
feature: rte-open-writer-index-handoff
title: "已打开写入器的索引换岗：局部刷新、失败可见性与冻结内存表"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/merge/lsm.rs
    symbols: [ShardWriterCache, refresh_maintained_indexes, ShardWriterEntry, in_memory_memtable_refs, writer_for_shard, execute_lsm_merge_insert]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [NativeTable, build_index]
  - path: rust/lancedb/src/table/query/lsm.rs
    symbols: [resident_memtables_carry, fts_plan, index_maintained, spec_maintains, build_read_context]
---

# 已打开写入器的索引换岗：局部刷新、失败可见性与冻结内存表

## 先讲个场景

一张已启用实时写层的表，先收到几条合并写入，再在同一个进程里造一份新全文索引。底层索引已经提交成功，服务方并不会因为客户端仍有旧写入器就把新索引删掉。问题是旧写入器的枚举内存表按哪份配置建成，还能不能用新的成员集合继续接收写。`create_index` 的后续动作是 `refresh_maintained_indexes`：它尝试把新的维护集合交给已经打开的 writer，而不是通过重新连库才假设对方会读。

这道交接不把索引提交改判为失败，也不等于成功已完整传播。若刷新原 writer 时返回错误，日志说明它保留旧配置；若已经换配置，等待刷写仍可能失败。后一种日志指向已取得刷写等待条件、但冻结表尚未刷出。读路径还必须检查表内索引，不能把“维护集合里名字出现了”当作现查结果齐全。

<figure class="wiki-viz" data-viz="lancedb-rte-handoff-trigger" data-kind="flow-chart" data-title="建索引成功后怎样找到已打开的 writer，并把它与新配置交接"></figure>

下文用几个标签比较不同对象的处境。`old-config` 指刷新失败时仍保留在已打开 writer 上的配置；若后来成功换配置，原活跃表成为待刷写的 `old-frozen`，新活跃表叫 `new-active`。这些只是讲解标签，不是 Rust 字段、枚举成员或建索引进度版本号。

## 一句话职责

`ShardWriterCache::refresh_maintained_indexes` 查找已有的 `ShardWriterEntry`，持有读锁时调用 Lance 的配置刷新入口。配置刷新返回需要等待的刷写对象时，本仓也等其 `wait()`；两个阶段的错误都只告警。创建索引已成功的返回不改写成警告，专用的全文查询再依据实际内存表决定是否拒绝。

## 数据结构长什么样

| 对象或层 | 这里实际保存或返回什么 | 与交接有关的状态 |
|---|---|---|
| `ShardWriterCache::slot` | `RwLock<Option<(Uuid, Arc<ShardWriterEntry>)>>` | 一个缓存槽持某个分片及其表的引用；空槽没有能在此调用里刷新的内存索引 |
| `ShardWriterEntry` | 保存 `dir_id: String` 和 `RwLock<Option<ShardWriter>>`，后者是内核 `ShardWriter` | 按表目录身份区分旧写入器；配置已经提交不必说明槽里的 writer 已读过它 |
| `refresh_mem_wal_index_configs` 的返回值 | `Result<Option<...>>` 中可等待的刷写条件；代码只令 `Some` 项 `wait().await`，没有用某类公开返回值来代表全部初始化完成 | 配置动作与刷写动作各有完成点；`None` 在这个函数中是没有刷写条件要等，不是“可以忽略错误” |
| 活动与冻结 MemTable | 查询侧的 `InMemoryMemTables` 解为 `active` 与 `frozen`；与写入器活动、冻结项相对，查询冻结项在 `frozen` 列表中 | 刷新由旧表继续保留数据；物理索引是否存在，按活跃表和所有冻结表分别查 |
| 写规格 `maintain_all_indexes`／`maintained_indexes` | 当前数据集读取的意图集合；`spec_maintains` 在自动维护为真时认所有已纳范围的名称，否则按枚举 | “是否有名单”与“某个具体表内是否带该索引”分开；名单不是读取快照，各表仍要核 |

报错后缓存槽不会为返回错误而被清掉；成功交接也不添加一个独立的索引就绪布尔值。调用者能核到的是建索引已成功、配置刷新是否记了警报，以及具体查询的返回。读取上下文三元组返回成功，不能推出任何索引类型此时都可用。

#### 本地内存配置与已提交维护名单各查各的

若要检查存取能力，先确认已提交数据集的列、索引成员及其类型；再用实际查询核对内存表。这条查询只读当前数据集，因此同一个打开对象须另验是否采用刷新后的配置。不同进程可能各持一份 writer，只看最新版本或一份 JSON 不代表它们采用相同配置。

#### 统计里的索引名单不能替代列内检查

`MemtableStats` 返回 `indexes: Vec<String>`，可以查看表记忆中的索引名称，不能凭它证明每张表已经持久刷出。本页的 `index_store.fts_granularities_on(column)` 是在读取对象中查指定列，返回的集合可空，判断仅问其是否为空。不能把某种内存索引存在当作服务授权或性能已验证。

## 机制是什么

这里的单对象刷新先交给内核更换配置，使原活跃表成为冻结表、新活跃表接着接收写。两段告警的位置不同：刷新本身报错时原 writer 仍保留 `old-config`；拿到刷写条件后的等待报错时，配置可能已换、`old-frozen` 仍未完成刷出。两者都不把已提交的索引撤回。

刷新与新建走不同分支：前者尝试改变已经缓存的对象，失败时该对象还留着旧配置；后者在空槽或换目录时打开内核 writer，再以返回对象的 `dir_id` 建立记录。刷新没有给每张表发一个统一完成状态，发出告警时也不能按功能清单推定所有 writer 同步完成。

## 怎么实现的

### 1. 槽里取出旧引用，不是重建一个 writer

原生 `build_index` 在成功前先检查具名索引是否已经存在，再从 `dataset.create_index_builder` 构建索引。提交成功后调用 `self.dataset.shard_writer().refresh_maintained_indexes(&dataset).await`，不接回返回值，随后 `self.dataset.update(dataset)` 更新该句柄。这个 `dataset` 是此次提交返回的新数据集对象，供读取新索引记录、明确目录身份使用。缓存获取和这次更新是分开的动作，刷新可以触碰现存 writer，更新并不会自动使别的数据集实例同步。

`refresh_maintained_indexes` 先对 `self.slot` 取读锁，复制其中的 `Arc<ShardWriterEntry>` 后立即放掉槽锁。这里不调用 `writer_for_shard`：不按输入计算新 shard，不为空槽创建 writer，也不把旧 `dir_id` 项换成一个新目录的 writer。空槽立即返回；后续若某次 `merge_insert` 才打开 writer，它应依据其打开时的已提交索引集。这种“尚未打开、稍后打开”与“暂时没有被本进程缓存、以后重新被缓存”的状态，都不由本次刷新完成。

### 2. 配置替换由内核完成，返回错误不升级为建索引失败

获得 `Arc` 后，它把读守卫留在 `entry.inner` 上，再取其中可用的 `ShardWriter`。写入器的内部槽已经被其他调用关闭，或者读得为空时，同样返回。若存在，就调用 `dataset.refresh_mem_wal_index_configs(writer).await`。本仓没有在这里复制配置字典、自行换表引用或向对象存储写数据。新配置和冻结行为由 Lance 接管，错误先落入 `Err(error)`。

外层只 `log::warn!`，提示换维护集合的尝试失败、打开时那套索引配置仍被保留，然后返回。因此 `create_index` 已在前的提交没有被回滚；索引不是没建成，旧的已打开 writer 只是还没换到新配置。清除旧 writer 或日后重新打开能够得到不同的结果，但当前缓存槽还在，追不到所有进程持有的历史引用。用户若正在下线或更换索引，不能仅依据这次创建返回 `Ok`，认定所有活跃写入器已经接纳了新增索引。

新建路径从 `execute_lsm_merge_insert` 取当前 `dataset` 和已经归一的批次，先由 `resolve_input_shard` 选分片，再用 `shard_writer_config_from_defaults` 得到基础写入器配置、附上进程的 `mem_index_registry`。`writer_for_shard` 在同目录的已有缓存项中校验所选分片后复用，没有项才调用 `dataset.mem_wal_writer(shard_id, config)`，成功才用 `ShardWriterEntry::new` 把返回 writer 放进槽，其 `dir_id` 取自配置。这个调用点把已提交的索引与打开的 writer 相连；内核怎样锁定并配置它、是否重读索引由 Lance 实现，不能据这条路径猜每个后来的写都重新验证。

### 3. 冻结成功后，仍要等旧表刷出

配置刷新返回 `Some(fence)` 时，本类方法在释放两层锁之前执行 `fence.wait().await`。注释说明内核替换配置会冻结旧活跃表，新表带着更新的配置；缺少新索引的那张旧表不能靠改标识就变成已有。这个 `Some` 代表供本处等待的条件，并非所有可能返回值的穷尽证明。等待返回成功只说明此次等待未报错；错误也只记警告，写明换过配置的冻结内存表还没有刷出。这里没有外层补偿，也没有给 `create_index` 返回错误。

持锁顺序是 `ShardWriterEntry::put` 先取内部读锁，然后调用写入器，刷新也先取该读锁。它的关闭路径则先把 writer 从内部槽 `take()` 出来，再执行 `close`，不必在关闭等待期间持着该读锁。因此与刷新并发时会先行或延后，不能把这两项操作强行解释成同一原子提交。一次新建索引得到所读 `Dataset` 时，也不等于占有一个未来永不被别的线程替换的 writer；这里的缓存锁是让该轮尝试持有交给内核的对象，不取代服务对配置或提交的约束。

### 4. 名单与表内成员是两层检查

查询侧的 `spec_maintains(details, name)` 判断有效写规格是否选择该索引名字：`maintain_all_indexes` 为真，或名单中明确包含它。`index_maintained` 更具体：先在当前数据集 schema 找列，再读索引列表，要求字段编号命中、名字被规格维护，并且该索引 `index_details.type_url` 以当前查询分支请求的后缀结尾。向量与全文各自请求自己的索引类型，不能用同列上保留下来的另一种索引替代。

`resident_memtables_carry(in_memory, carries)` 接收一个查单表的谓词，先要求活跃表满足它，再用 `all` 检查所有冻结表。它不跳过无索引的表，也不只看活跃表便判定其可执行。全文分支传入的谓词检查 `index_store.fts_granularities_on(column)` 非空；因此即使存在其他列的全文索引，仍要查本次查询列对应的保留结果。一个活跃表或冻结表不合格，都足以让这个方法返回假。

### 5. 同列有索引记录，仍可能卡在旧表缺少这种能力

即使基表里有覆盖目标列的全文索引、规格允许自动维护、新活跃表也具有相关索引结构，仍可能因刷新冻结的历史表未带对应索引，使 `fts_plan` 返回 `NotSupported`。`index_maintained` 与 `spec_maintains` 分别是基表与规格层的检查，`resident_memtables_carry` 则还要覆盖所有在内存结构中实际入表的活跃、冻结项。不能因基表已通过，就假定每个旧表也已可用。

### 6. 打开、接管与刷新使用不同入口

`writer_for_shard` 在读写锁保护下先比对同一 `dir_id` 的缓存项；同项还须分片编号相等，否则返回 `InvalidInput`，不会为了本次写自动打开第二个分片而替换它。空槽或目录改变的路径先取走槽中旧项，再打开新 writer；成功返回才重新入槽。关闭被淘汰对象若报错只记警告，不把新 writer 的打开结果改成失败。配置刷新方法不自动更换目录，也不负责分片切换。

## 一次操作里数据怎么变

一个已在本进程处理写入的 writer 按旧配置产生记忆表；提交新索引后的刷新可能让旧活跃表转入冻结集合，而新表承接之后的写入。查询所持的快照仍可能包含新表及若干已冻结表，不能只看新表便判断整段历史都可执行同一索引查询。等下次读取时原冻结项是否仍在该快照中，需要重新观察。

假设在建索引后马上搜索，读侧 `in_memory` 同时有新旧表。若一张还住留的冻结表对查询列没有全文索引，`fts_plan` 返回 `NotSupported`，说明仅维护索引名单不够，缺索引的表会漏掉未合并文档。错误把用户引向只读基表，代价是这次不包含尚未合并进基表的记录。这是查询的拒绝，不是建索引对旧 writer 刷新的警告。等以后读取时旧表已经退出这个快照，再另行检查是否仍造成缺口。

返回告警不改变以上快照区别。若最终给查询的 `frozen` 列表仍含旧表，它不能因为同一 writer 已接受新配置就从检查中消去；若它已经刷出，仍以此刻列表的实际内容决定。对这个列表的观察只覆盖所读快照；它不证明之后新开的 writer 沿用同样配置或别的进程也能读取同一组内存表。

配置刷新返回错误时，索引创建仍成功，日志说已打开的 writer 保留原配置。不能将报告的新索引清单当作该对象已经换过索引。若刷新失败，日后新建打开的 writer 可能成功，它的成功点属于自己的对象。标签不代表每个内存表共享同一个可变配置对象，也不表示一次索引提交有全局版本。

等待刷写失败时，已换配置的冻结表并不因此被当作已刷出；替换本身失败时，当前 writer 留存旧配置。日志与建索引成功都没有穷尽任一读请求的结果。后者是否需要拒绝，要由具体表内索引和这次查询的类型核对。

<figure class="wiki-viz" data-viz="lancedb-rte-handoff-observations" data-kind="state-diff" data-title="同一提交后的不同观察：名单已提交、表已冻结、全文查询仍可拒绝"></figure>

## 关键取舍

- **缓存刷新失败不把已提交的建索引改判为失败。** 当前 writer 的刷新与等待只报 warning；调用者不能把建的索引成功用作热表已更换配置的替代。需要核对具体句柄的读取返回，或以新的路径另行建立 writer。
- **把旧表转冻结，保持住两代可辨。** 配置换了不意味着旧表已有的数据和结构也换掉，已经冻结的表即便成为刷新约束也必须仍在检查中。若直接删掉或忽略旧表，查询可以表面上不报错，却缺少还未合并的记录。
- **逐表查索引名和类型，不从远端计划臆测。** `fts_plan` 只掌握当前请求的单列要求以及表内索引、类型和规格枚举这几个因素；同列上理论可选的索引不全由这里决定。它宁可报出完整性风险，不静默回落到只查基表的路径。这不等于说每个表现了不存在的索引都一定错，也不是用错误替代尚需要的效率测量。

## 远端入口与原生实现的边界

本页的 `refresh_maintained_indexes` 调用来自原生 `NativeTable` 的 `build_index`。远端另有 REST 写入和 `RemoteTable` 接口，本仓这次核到的远端路径不调用这个客户端缓存方法；服务端具体怎么处理及何时完成，不应从此处外推。`get_rte_spec` 和 `get_rte_stats` 也不能代替读查询对表内索引的检查。

查询侧 `read_snapshot` 先抓写入器的内存表，再读其当前 manifest。注释提醒，如果中途刷写，部分行可能同时出现在两处，但可依去重适当地看待重复；先读新 manifest 再捕获可能留下两处都没有的行。代码在调用刷写刷新时仍持有写入器读锁，因此与关闭有先后关系；成功后返回的是已放行的引用，不表示新配置下的索引已经加载完成。

## 边界与常见误解

**“建索引返回成功，所以热表也立刻换了。”** 程序在提交之后才尝试刷新；若刷新报错，日志说明旧配置还在。若拿到等待对象而等待失败，日志说明配置已换但冻结表尚未刷出。两处都没有把错误交给建索引调用方。

**“缓存槽里没 writer，建索引之后就没有可用的内存表。”** 创建索引成功后的路径才刷新缓存，空槽不会为核对索引另开 writer。已有 writer 通过合并写打开时，调用 `dataset.mem_wal_writer(shard_id, config)` 并收取结果；不能从创建索引的成功值推出这个打开过程已执行。

**“查询拒绝就说明索引没有提交。”** 该 `NotSupported` 用来避免静默漏掉未合并文档。即使原索引已提交、规格也已允许该索引，只要活跃表或任一张冻结表缺对应 FTS 索引，仍会被拒。

**“只要刷新失败，就要撤掉索引或强关所有 writer。”** 本仓选择告警并继续，不因内存缓存问题撤回收到的成功索引。核对旧 writer 是否仍按旧配置，只能从当次分支、实际查询与后续打开验证，不能用已提交规格给一份未刷出的冻结表作担保。

## 源码落点

- [创建索引成功后的刷新调用](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/create_index.rs#L197-L250)、[共享缓存、已有项配置刷新与等刷写条件](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L548-L595)、[写与快照交错时的包装层](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L436-L488)。
- [全文规划的两路拒因及成员谓词](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs#L473-L576)、[读上下文的组装及基表索引依赖](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs#L85-L91)、[向量查询分支的范围要求](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/query/lsm.rs#L745-L757)。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：上述路径与状态均为此处静态实现，图中所用名称不是进程日志或线上实测数值。
- [Lance 仓库](https://github.com/lance-format/lance)：`refresh_mem_wal_index_configs`、写入器刷写与等待的实现由依赖提供。本页只把本仓可见的调用约束和错误处理写成结论。

## 与主核 / AI 的关系

新增列索引是否可用，不能由创建返回值推断到每一份内存表。因此正文按查询读取的可见证据检查基表、规格、新活动和冻结项，不把未知的后续打开或刷写写成已经验证。
