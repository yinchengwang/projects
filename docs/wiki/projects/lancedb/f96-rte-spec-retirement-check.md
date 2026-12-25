---
project: lancedb
feature: rte-spec-retirement-check
title: "退出实时写层：规格读取、关闭写入器与未收敛数据守卫"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/merge/lsm.rs
    symbols: [disable_rte, ensure_mem_wal_merged, get_rte_spec, rte_spec_from_details, ShardWriterCache, drain_and_close, ShardWriterEntry, close]
  - path: rust/lancedb/src/table.rs
    symbols: [RTEWriteSpec, disable_rte, get_rte_spec, test_disable_rte, test_get_rte_spec]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [RemoteTable, disable_rte, get_rte_spec, check_mutable, get_rte_stats, test_disable_rte, test_get_rte_spec_round_trips_the_selection, test_get_rte_spec_absent]
  - path: python/python/lancedb/table.py
    symbols: [Table, AsyncTable, disable_rte, get_rte_spec]
---

# 退出实时写层：规格读取、关闭写入器与未收敛数据守卫

## 先讲个场景

一张表的实时写层装好后，应用调用 `disable_rte()` 换回普通写法。不能仅因没有更多写入请求，就假定内容都已进基准表：客户端缓存的写入器可能尚有内存内容，分片也可能保留未合并的 SSTable；移除这层身份的索引后，再安装会另建目录。因此原生退出先收尾缓存写入器，再检查持久化状态，通过才提交删除。即使更早的写入已经被调用方当作成功，退出仍须排查对应分片里高于合并水位的 SSTable 及未覆盖的 WAL 尾。不是仅关闭已经拿到的 writer 就算清完：另一个进程能保有写入器，在检查之后也可能再写入。正文因此分别说明本地占用和持久记录，不能用一次成功回执替代对后者状态的读取。合并数据与维护索引的工作由内核完成，本节核对客户端发起、判断及报告结果。

另一种疑问是“现在有哪些功能配置”。客户端调用 `get_rte_spec()` 读取已安装的写策略；规格仍存在不足以证明内容已清空或业务读取已经一致。下面比较退出检查的判定与读规格的含义。

<figure class="wiki-viz" data-viz="lancedb-rte-retire-gate" data-kind="flow-chart" data-title="退出前看已关闭写入器和分片持久状态是否越过旧水位"></figure>

## 一句话职责

原生 `disable_rte` 在可写性检查后关闭缓存写入器，再调用 `ensure_mem_wal_merged`。这个守卫将分片持久 manifest 中代次严格大于记录的合并水位的 SSTable 计入 `unmerged`，将 WAL 尾位置减去该 manifest 记录的已刷覆盖位置、饱和到零的结果计入 `unflushed`。两种计数任一为正，就返回输入错误且不走到删索引。这些是守门条件，不能推出每个 WAL 条目或每份数据都已进入基准表。检查通过后才删除系统写规格索引并更新本地句柄。`get_rte_spec` 读已安装的配置，不是一次试运行的观察报告。本页的退出条件和读取状态以 Rust 实现为准。

## 数据结构长什么样

| 对象或状态 | 能读到什么 | 与退出条件的关系 |
|---|---|---|
| `Table::get_rte_spec()` | `Result<Option<RTEWriteSpec>>`，以配置呈现 `Bucket`、`Identity` 或 `Unsharded`，附维护索引集合与参数映射 | 外层 `None` 表示没装规格；安装后默认自动维护索引时，规格内仍有 `maintained_indexes()`，不能混成一个缺席的空集合 |
| MemWAL 索引的存储记录 | Lance 的 `MemWalIndexDetails`，有分片配置、目录标识与合并记录等，通过 `mem_wal_index_details()` 读取 | 读规格的底层只重编码相关配置，不把整个分片状态交给调用者作为一份新的 Spec |
| 退出枚举 `ensure_mem_wal_merged` 的检查输入 | 最新分片标识、通过 `mem_wal_index_details()` 得到的合并水位、每分片持久 manifest、WAL 尾位置 | 都是检查函数向 Lance 核心与对象存储读取；不等到错误时再找估算数字 |
| 失败文本中的两项 | 分片后先列 `unmerged` 个 SSTable，再列 `unflushed` 条 WAL 条目 | 是拒绝时计数，不是本次删除的字节数、可恢复行数或以后自愈的保证 |
| `RTEWriteSpec` 的可见配置 | `maintained_indexes()` 的 `Option<Vec<String>>`、`writer_config_defaults()` 的映射；远端响应可复现 `null`、`[]`、具名集合 | 自动与空集不同。远端解析里这两个字段的 Serde 默认都是 `None`，不能仅靠解析结果判断服务原文漏了字段，还是明确返回了 `null` |

配置接口用列名表达分片，原生还原时依据存储的字段 id 回查名称。例如 `id` 字段若已改名，回读会显示当前名称。源字段无法对应或存储内容不是预期形状时，读取会失败；不能把读到一个名字当作重新绑定成功。

#### 配置对象与分片计数不是同一类返回值

应用用 `Table::get_rte_spec` 看已安装的策略，返回 `Bucket`、`Identity` 或 `Unsharded`。退出函数另外登记每个分片触发拒绝的计数，不给 `RTEWriteSpec` 添加未合并状态。读规格时不读分片尾部；退出检查则读这两项计数。错误消息可按分片分别显示 SSTable 未合并的个数和 WAL 尾未落入已刷覆盖位置的差值。

#### 自动维护与不维护索引都是配置

外层 `None` 和安装后不维护索引的空清单不是同义。若配置 `RTEWriteSpec::unsharded().with_maintained_indexes(Vec::new())`，它仍是已安装的规格，只是不在此层维护索引。默认构造则把 `maintained_indexes` 设为 `None`，表示自动选择可维护的索引。开启实时写路径与移除规格是两次配置变更。默认提供自动维护选择，显式空列表则关闭这个维护选择；它们都没有承诺所有索引此刻可用。退出时的读数不来自这些配置字段本身。

## 机制是什么

同一份存储配置可以读回外层 `None`、带自动维护选择的规格，或带 `[]`／具名列表的规格。外层 `None` 表示未装规格；另外几种值都可能对应已安装的配置。维护集是否会自动收录表里后续增加的索引，取决于 `None` 与列表的区别；调用者实际能读哪些数据，还要看表版本、读取路径和持久状态。

退出会移除规格索引，使后续写入回到普通路径，不在退出函数内强制重写基准数据。守卫未通过时保留原索引；通过也不自动把残留数据并入基准表。

## 怎么实现的

### 1. 原生退出先查现状，再关这一表持有的写入器

`merge::lsm::disable_rte` 先 `ensure_mutable()`，读取数据集，看看 `mem_wal_index_details()`：未安装直接 `InvalidInput`，说明没有规格可取消。这里的 `ensure_mutable` 属于数据集一致性包装，与远端表用于检查显式固定版本的 `check_mutable` 不是同一个方法。客户端代理表的退出路径在真正的删除请求之前检查自己的版本固定状态。

原生层有规格记录时，它通过 `dataset.shard_writer().drain_and_close()` 关闭缓存槽中的写入器。`ShardWriterCache::drain_and_close` 对缓存槽取写锁并把值 `take()`；如果存在 `ShardWriterEntry`，再 `entry.close().await`。`ShardWriterEntry::close` 再取走其内部槽中写入器，有值则调用内核 `writer.close()`，再把结果映射成运行时错误。所以两种路径不同：关闭本身失败会返回错误；缓存槽在退出之前已经为空，仅使这次清理没有待关闭的本地项，不证明其他进程没有写。

这份缓存按表保存，不是全局的“服务器都没在写入”通知。之前关闭过的 writer 或尚未打开的状态，都不向另一进程宣读。若另一个进程有 writer，或检查后有新的写入操作，前面的关闭并不覆盖这些事实；退出仍须核对持久层状态，不能因本地已经 drain 就自动认定已合并。

### 2. 关闭后再次检查：未覆盖留下的两种后缀

`ensure_mem_wal_merged(dataset, &details)` 先取当前对象存储和数据集分支的 `base_path`。它不从规格名称猜分片，而是从 `list_mem_wal_latest_shard_ids()` 取得最新分片标识，按每个分片读取写层 manifest 与 WAL 尾。`details.compacted_sstables` 寻找同样的第一项 `shard_id`，把它的 `generation` 作为此分片水位；找不到时用零。退出检查读取的是此时的分片存储，不复用早先检查所得的对象或清单作为当前覆盖的证据。

从当前分片 manifest 统计代次严格大于已合并水位的 SSTable 数量。`unmerged` 不用体积推算，也不假定一个文件一定是一条业务行。另一个读数是 `replay_after_wal_entry_position`，记为 `flushed_through`；`WalTailer::next_position()` 取下一位置后减一得到 `wal_tip`，`unflushed` 为差值饱和到零。如果 WAL 尾没有超过已刷位置，不计为问题；大于时才保留这个计数。检查函数收集各分片的非零项，最后只要有一个分片未过，就不删索引。

“已刷”指 WAL 覆盖已进入持久化的 SSTable，不是单凭关闭 writer 就算过。源码读 WAL tip 可以看见另一进程已确认但尚未刷出的记录。这些读取间没有冻结所有分片写入；成功检查是当前所见状态的证据，不是对之后新写入的永不再现保证。

退出还读取 WAL 尾位置。本句柄关闭缓存写入器，并不证明 WAL 尾部已经持久刷写；未覆盖尾与旧文件一样须先纳入合并。

数据层已经判断当前可见状态没有越过守卫，并不表示任何时刻都能安全删去一份规格。若检查之后还可能有其他进程写入，这个函数不带一个停写所有分片的锁。规格读回也不检查未合并数量；下面的远端章节核对服务器接口，未审阅的具体实现不在这里补写。

### 3. 删除索引是独立提交，成功后更新句柄

检查通过后，原生函数克隆当前数据集，调用 `drop_index(MEM_WAL_INDEX_NAME)`，等待其提交，再把成功后的 `dataset` 更新到当前 `DatasetConsistencyWrapper`。这条路径不清空源表内容，也不回滚 WAL。索引提交失败会返回错误，不执行后面的句柄更新；这说的是错误传播路径，而非多线程并发保证。

退出后读不到写规格，并不保证索引删除范围内其他表对象都已消失，也不保证旧的缓存读数同时失效。

### 4. 重新安装只建立新规格的记录

原生 `test_disable_rte` 依次检查：未安装时关闭报错；安装能移除一次；第二次关闭报错；之后可以用不同分片参数重新安装。它证明重复调用的公开状态，不证明旧 WAL 自动成为新层的一部分。重新安装是另一次配置，不是退出时迁移残留数据的步骤。

规格缺失或存储结构不可解释，不能当作已经按原意图成功接下的一次退出。

### 5. 远端检查与本地读回不同：成功删除才更新客户端代理

### 6. 读规格实际按持久配置解释，不从运行进度推导

原生 `get_rte_spec` 先取当前数据集，再读 `mem_wal_index_details()`。没有记录返回 `None`；有记录时调用 `rte_spec_from_details(details, schema)`。它取首个 sharding spec 与首个字段，用 transform 名称匹配 `bucket`、`identity`、`unsharded`。对 bucket，参数中解析正整数桶数；缺失、零或不是整数都成为运行时错误。identity 或 bucket 的列从 source field id 反查当前 schema 的名称，unsharded 不要求路由列。存储结构不符时读取会报错。

最后根据 `details.maintain_all_indexes` 决定是否复制存储的索引选择，并复制 `details.writer_config_defaults`。读取保留此前记录的意图和值，不重新验证全部索引，也不写回存储。安装、读回、移除的测试比对是配置往返校验，不证明数据已经合并。

## 一次操作里数据怎么变

第一阶段对已启用的表发起退出。不存在规格是 `InvalidInput`；远端固定版本由 `check_mutable` 提前拒绝。成功的 `close` 只是本句柄的缓存项已被取走或还没打开；持久记录仍可能有旧代次，需要下一步逐分片判断。`disable_rte` 的错误表示不能直接删索引，不仅是客户端少更新一次界面进度。

第二阶段是逐分片核对持久状态。持久 manifest 列出目前层里的 SSTable，退出比较记录中的代次是否严格大于合并水位，把大于的个数放入 `unmerged`。如果某分片列空，`unmerged` 为零；同一快照也可能含一个代次不更大的历史 SSTable，此例不计入拒绝。WAL 尾位置来自另一份读取，不是从 SSTable 文件个数推算；尾部确实超出已刷位置，就单独记 `unflushed`。任意一项非零都会拒绝。

假设 B 有未合并 SSTable，C 有尚未覆盖的 WAL，错误文本按分片列出各自的数字。检查不修改它们。之后如果另行推进合并，再次调用 `disable_rte`，会重新运行退出流程；若仍报未完成，就不能跳过该检查提交删除。这些过程不保证任何固定轮数，也不替应用定界后台工作。

第三阶段只是读取记录和公开返回值。查询 `get_rte_spec` 不会启动关闭；即使它返回已安装的配置，也不能单凭这个回答认定退出失败或仍有未合并写入。退出完成后以成功的关闭调用及其更新为准；实际读写状态应另查相应返回。

索引移除后，后续 `merge_insert` 使用普通路径是设计意图。一个旧的内存对象不能因为读过一份规格，就证明现在仍有此层；新进程也应依据实际索引记录、表版本和真实数据检查决定是否启用。这里没有额外的后台自动合并替调用者完成重装或将旧层搬到新目录。

原生测试能验证有效规格的安装、取消与读回；远端测试以模拟响应检查路由、JSON 字段和转换，不能证明实际线上有另一个 writer。本次没有运行 Rust 测试，也不把图例或计数当成服务端实测。

<figure class="wiki-viz" data-viz="lancedb-rte-retire-outcomes" data-kind="state-diff" data-title="几种读回状态：没有规格，或者有持久配置"></figure>

## 远端入口与嵌入实现分别核对

嵌入路径的 `enable_rte` 检查当前可写、无写规格、具名索引与主键兼容，并拒绝计算列和视图等情况。远端 `RemoteTable::get_rte_spec` 的 POST `/v1/table/{identifier}/get_rte_spec/` 只返回服务解析过的 JSON，客户端把 `mode` 标签、索引选择与值重建为公开 Spec。它不执行嵌入式那套 schema 安装检查；成功读回也不说明所有依赖此刻齐全。

远端 `disable_rte` 先 `check_mutable`，再无请求体 POST `/v1/table/{identifier}/disable_rte/`；等待 `check_table_response` 通过才调用 `wal_pk_fusion.forget()`，遗忘代理行标识记忆。这个客户端错误路径不会另发删除请求或重开写入。客户端远端方法不跑原生 `ensure_mem_wal_merged` 的分片枚举；真实的远端覆盖检查由服务负责，本页未审到其实现。

`get_rte_stats` 的 `rte_stats: null` 与 `get_rte_spec` 的 `rte_spec: null` 分属两份响应。未启用时不在这里返回统计或规格，不等于另一个地址也必定缺席。统计类型没有把零值结构冒充测量结果。

## 关键取舍

- **守卫用现有存储读数，不只依靠 writer 的关闭。** 每分片保留对照的合并水位，核对高于水位的 SSTable 数量以及 WAL 尾未覆盖的差值。这些记录可指出需要哪种合并，但计数不是可恢复业务行数，公式也不会验证每个具体条目的覆盖。拒绝不直接删除索引，实际恢复仍应从持久状态出发。

- **原生读回字段名，远端复现上报配置。** 原生配置按字段标识反查当前名字，可以见到列改名后的输出，但没有额外的重新绑定写操作。远端读取只返回服务解释的配置。两边的结构相等都不证明底层分片已全部覆盖；适用层的数据检查另有作用。

- **坏配置不能当作随便的写规格。** 原生返回 Runtime，远端返回带请求标识的解析错误；数值与类型不在能解释范围不应补默认。安装期输入校验与读取时的不可解释记录是不同发起阶段。这里不把某些服务对非法值的宽松处理或自动改正写成通用逻辑。

## 边界与常见误解

**“缓存已关闭就是所有写入都停了。”** 原生退出先关闭本句柄缓存的 writer，随后检查持久状态；别的进程可能有 writer，检查后也可能进入新写入。成功退出与另一次读规格、写入之间并没有一个由本页核实的排他锁协议。

**“读规格为 `None`，或某个统计字段为空，就证明数据已全部恢复。”** 外层 `None` 只说明读到的未启用配置；缺少系统索引也不保证相关缓存或持久对象不复用。范围统计的某些字段可为空，退出时也可能报告未覆盖的记录，二者分别反映不同口径；新增写入和读取实际内容需另查。

**“安装后读回的值证明各索引都在正常工作。”** 它只报告规格和索引列表。改名后的路由列若不能从字段 id 找回，回读就可能失败；维护集变化也不代表报告出的记录已被改变。索引实际可用性还需查询或诊断。

**“远端关闭成功就证明客户端也走了分片退出枚举。”** 远端表有自己的 POST，并在成功后清除写入融合记忆；它不执行嵌入客户端的 `ensure_mem_wal_merged`。两者都指向回到标准写法，实际职责与证据仍分开。

## 源码落点

- [关闭规格、关闭缓存与对分片的退出守卫](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L198-L289)、[还原写规格配置](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L304-L382)、[关闭本地写入器的两步](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L447-L455)、[无待关闭项的正常行为](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/merge/lsm.rs#L633-L641)。
- [公开读取、移除与安装的区分](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L2891-L2927)、[原始配置与测试往返](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L7500-L7610)。
- [远端写规格与关闭入口](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs#L4305-L4380)、[远端裸响应关闭及返回状态](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs#L15444-L15536)。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：客户端关闭、配置往返与远端协议；图内数字只作解释。
- [Lance 仓库](https://github.com/lance-format/lance)：内存写层、索引和持久化实现由依赖提供。本页不将另一个仓库里的细节补成已审阅的服务审计器。

## 与主核 / AI 的关系

在 RAG 等服务变更配置时，查某份公开搜索接口是否仍用带实时层的路由，可以通过已记录规格与公开文档对照，但该读取不是服务健康检查。下线一个旧层是数据处理路径的显式状态变更；从模型应用看到的返回结果，还要结合已用表版本和读写时间。不能用某次 `get_rte_spec` 返回 `None` 就向用户承诺旧内容消失、所有查询一致或模型的内存缓存得到更新。
