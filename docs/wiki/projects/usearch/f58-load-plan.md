---
project: usearch
feature: load-plan
title: 加载计划：按 part 开分片与水印发布
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_load_plan, gate_, open_shards_, vetted_part_, finish]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [load_plan_t, plan_load, load, finish, settle_run_]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [plan_load, load, drain_tasks_]
  - path: include/usearch/utilities/ram_shards.hpp
    symbols: [reopen, reset_routing, routed_entries_]
---

# 加载计划：按 part 开分片与水印发布

## 先讲个场景

核对过目录和部件头之后，加载器还不能立即让查询看到图。任务可能正在写向量和邻接，某些键已经填进哈希表，另一些键还在读盘中；若此时以水位为界，读者见到新行会访问尚未填好或键表还没准备好的内容。所以加载不是一份长把“正在加载中”的图交给搜索。读取查询甚至不参与任务调度，而由负责控制该组的管理者发布一次边界；先前找不到的键不会仅因为这张表开始填入而突然出现。有时一个带额外容量的小分片在恢复前只拥有预留，真正的新图还在逐块拷贝。`shard_load_plan` 在打开时关闭相关分片的认领词、准备映射与分片所拥有的保存空间，任务按 part 写入未发布范围；最后的 `finish` 先逐片收束内部计划，然后推进路由、重新开放认领。多个 part 各有自己的身份空间和同片任务，读端可见的新边界在最后统一打开。这里要分辨加载数据是否已写、键是否已经属于对象，以及读者能否从水印看到它。

## 一句话职责

`shard_load_plan` 将一份单图或 part 清单映射到活跃分片，按 part 打开分片并派发读取任务。任务提交向量、范数、邻居和键，原图内节点号在目标范围里改写；计划成功收束后才把键表、可见水印与路由边界一起放行。失败加载拒绝发布该批。

## 机制是什么

### 打开计划先关闭未来的写入

`shard_load_plan::open` 走 `gate_`，它先要求已有分片组可用，由 residency 关闭 shard 的所有认领词，再确认 shard 尚无条目。关闭认领是后到的写插入也会被拒绝的原因；加载自身按内部计划换取尚未发布的区间。这里不是把整个搜索接口锁住：只在未发布的键上布置新行，读侧先依可见性水印决定能看到哪些节点。`shards_` 在成功后才被置空；在 plan 活着期间不能在旁边新建插入，否则就不能把这一批边界定得清楚。

### 按 part 逐个选槽

`open_shards_` 的顺序是：验证全部 part 的头部兼容性、统计行数、检查每片容量和几何、为需要新增的 part 打开分片、按配置预留、最后逐 shard `open_shard_load`。`part` 到槽位的对应是 live shard 从 `retired_shards()` 起算，part 零去活跃槽零，第二份去一。只要读取端有新 part，尚未摆放的槽位可由 residency 的 `open_shard_for_part` 打开。它不会根据向量空间把一份 part 拆给多个 shard，也不把不同 part 的邻接跨接起来；将图合并仍是 compaction 等工作。

### 预计预留的容量可以帮助打开，却不构成图

当 part 数少于需要打开的 shard 数时，没有对应 part 的 shard 只拥有空图。但 `load_config_t` 给出了 `capacity` 时，代码会按 live shard 数量计算 `share = divide_round_up(config.capacity, shards_count - retired)`，计算每个有 part 的槽位在自身节点数与分片份额之间取大、再受上限约束的预定量。没有 part 的活跃槽位取份额与零的较大者，仍可预留用于未来插入。`reserve` 能扩大已有分配，但它不等于已经加载的行：空分片不收到任务，不能被查询成含节点而不带图的中间状态。对于走 run 的加载计划，`reserve_live` 还有分段操作，先只留下上界，在打开内部计划后再按所需大小预留；这区分了运行中覆盖的节点与未来追加的节点。

### 发布是组级而非 每次任务之后

`publish_keys` 及内部 `finish` 会处理各分片。`ram_index::load_plan_t::finish` 在核对 `covered==rows` 后消费容量认领，必要时把一个开放中的 dispenser 向前更新，最后用 release 写 `last_visible_id_`，通知读取线程新行可见。`shard_load_plan::finish` 在这些逐片完成以后才 `reset_routing(rows())`，并用 `std::exchange` 释放它自己的范围指针；`reopen()` 按分片倒序恢复认领、撤销封锁，路由改变成为新的查询起点。在最后一次发布前，搜索结果起见不到“一部分 shard 已经多出新节点”的混合图。

<figure class="wiki-viz" data-viz="usearch-f58-load-finish" data-kind="sequence-diagram" data-title="逐分片任务、分片收束与整批放行的调用顺序"></figure>

## 数据结构长什么样

`shard_load_plan::task_t` 的四个主要字段分别表达**写到哪、从哪里读、来源什么范围、本片的哪段工作**：`shard` 是目标槽，`part` 是输入部件，`source_range` 是以原图节点号标注的半开区间，`inner` 是该目标分片内部计划的某个 `index_t::load_plan_t::task_t`。`operator[]` 会从已有的内部区间 `index_nodes` 切出落进此 part 的行，重新算 `source_nodes`，避免把其它 part 的节点当作当前列中可读的来源。`load(task_t)` 取该 part 的 `value/neighbors/norms` 与在目标键类型上的 widening，让内层计划按 `source_range` 检查、翻译邻居号并填入。任务表的扁平索引与某 shard 的连续 task range 不应互相替代，后者可由 `tasks_of(shard)` 获得。

内层 `ram_index::load_plan_t` 的 `base` 是该计划开始追加的节点号，`rows` 是计划拥有的行数，`run_rows` 是执行时读取与提交的粒度；`covered` 通过 `atomic_ref` 累加。它还持有容量认领 `claim_` 和内部索引指针 `index_`。读取从计划擅自换成另一个水印并非合法：`base` 在打开时取当前 `last_visible_id_`，`rows` 来自认领的行数，新增内部 `task_t::index_nodes` 与 `source_nodes` 都把这一点写清楚。`set task.position` 给调度器定位，但不会改变逻辑发布顺序。

`shard_load_plan` 的成员还记录 `mappings_`、`directs_`、`parts_`、`extra_columns_`、`keys_`、`plans_`、`residency_`、`shards_`。`mappings_` 保存整个部件字节的视图，`directs_` 是读计划有 `run_rows` 时额外打开的 `seekable_file_t`，`parts_` 保存解析后的 `safegraphs_catalog_part_t`，`extra_columns_` 让每个 header 的 producer 列引用生命期内不失效。`keys_` 在从设备拷贝的情形里暂存各行键，主机原地读取就不占这份缓冲。`plans_` 一活跃 shard 一项，含空分片自己的空计划；`shards_` 是一个跨完成与失败的指针。计划耗用后的 `finish` 将 `shards_` 空置，析构清理域内对象。图中的“键表填好了”是键数据在可访问位置，不等于普通搜索已经认可这个键。

在文件查询上还有一份独立的打开状态：`mappings_` 提供映射后的视图，`directs_` 只在内部计划可被分段读取时由 `open_direct` 打开无缓存文件，二者同时存在是为了让任务能够沿映射或直接读请求各自来源的字节。`shard_load_plan::load` 的 `staging` 是每个线程预留给键暂存的位置，实际读取 `source_nodes` 对应的行，widening 后才交给键表，读写位置并不都等同同样的虚拟地址偏移。对于从缓冲加载的普通路径，没有需要打开的 `directs_` 文件句柄。对于设备缓冲，`keys_` 是解析原设备字节并经 `stage_keys_` 传到的主机位置，它和内部索引的键表分别承担读入判定与提供查找。数据经过这几层位置或形状变化之后，最终仍要经由各片的内部计划处理邻居号、暂存行及提交计数。只要把它误认成一次内存映射后键随图立即可见，就会跳过开放、收束与分片边界。它们的字段组成不同，失败时的对象析构也不同。

<figure class="wiki-viz" data-viz="usearch-f58-empty-shard-branch" data-kind="flow-chart" data-title="part 不足时，空分片与容量预留走不同的分支"></figure>

## 怎么实现的

### 将头部和元数据一起检查

加载路径首先经 `safegraphs_catalog` 找到文件或缓冲目录，`shard_load_plan::open` 为 host 搜索计划准备额外文件句柄。之后 `open_shards_` 遍历 `parts_`，对每一份用 `vetted_part_` 对比首份头：不接受三列中的 offsets，不接受元数据 metric 与当前核不匹配，检查键可以加宽到目标类型、值列类型与邻居类型一致（目标邻接为 `u32`）。每个部件的值形状和邻居形状需一致，节点计数要同时符合三列的 header 行数及对应字节区间。接下来再检查 connectivity 为二的幂、维度非零，且不超过目标已有逻辑几何。`header.nodes()` 和 `part.nodes` 可能分别来自解析内容与清单条目，这项交叉检查让损坏清单或列声明不能只靠数字一致就顺过。

### 源范围与目标号被分开核对

内层的普通加载由 `load_plan_t::operator[]` 根据一次追加的 `base/rows/run_rows` 排进按区块切分的行任务。它们写到新追加范围，不在已有可见节点上原地覆盖。具体 `load` 接过列与键的回调，先把数据写到计划覆盖的区间，复制邻居到本节点位置后执行 rebase，将原 part 的邻接号移到本片追加范围，并使用 `compact_neighbors` 清理到本次范围内的表。越界或属于别片来源的边通过共同哨兵处理，不突然把指向第二片真实节点的编号当作第一片合法邻居。这一步决定了“每个 part 有自己号空间”为何可以从装载延续到查询。

### 逐块提交在内部已做，对外仍等待 finish

run 形状的内部任务 `settle_run_` 会用 key map 的 publish 把某个范围写入，必要时补齐大块未发布的尾部，然后通过 release 累加 `covered`。因此键表并不是到整份检查点末尾才第一次收到内容；对于使用 `publish_keys()` 的设备计划，则在逐片的收束阶段先复制键，再运行内部 finish。两条写入路径的暂存位置不同，但目标计划 `finish` 都先要求已覆盖行数等于 `rows`。成功时消费 POC claim，`next_dispensed_id_` 只有仍是旧值才从 base 推至新边界，最后 `last_visible_id_` 以 release 写出。仅把已写的键插入表不能绕开阅读可见范围，普通查找也不能借内部任务顺序提前宣称已完成。

### 任何一片不完整，整组不进行最终放行

总 `finish` 依次调用每个 `plans_[shard]` 的 `finish`。某片返回 `config_mismatch_k` 时立即退出，尚未处理的片和已处理但尚未过收束的内部计划都不会得到总计划的最终路由推进与重开。前面的键表发布或 `covered` 累加可能已经发生，所以“调用返回失败”不等于“这些可写字节完全回原样”，更不能据此让读者采样部分结果。`shard_load_plan` 析构时，如果 `shards_` 仍有对象，它清掉 `plans_`，内层计划的析构会回填未发布行的向量/邻居可再覆盖状态，并用 `keyed_.forget_from(base)` 清理键表；之后 `shards_->reopen()` 尝试撤销关闭。只有总计划最后成功，`shards_` 才在 `std::exchange` 后空掉，以免又被当作失败回滚。

### 进度报告不是提前被看到

`on_loaded` 的合同清楚写在 `finish` 注释里：它每个已完成的 shard 触发一次，返回 `cancel_k` 时 `finish` 返回 `cancelled_k`。它发生在逐片内部 finish 和清除自身 `shards_` 指针之前，不是全局 `success` 信号。`ram_indexes` 的 `load` 单次调用先执行 `drain_tasks_`，若成功才 `plan.finish(on_loaded)`。失败或取消就会在计划离开局部块、完成回滚后调用 `clear()`；这一层组件操作才是对既有 shard 内容清空的收束，与直接调用不受它管理的 `shard_load_plan::finish` 应对应区别。调用者不能只在回调 cancellations 处假设没有副作用，也不应在 plan 还活着时复用这个空索引给其他写入。

### 发布水印和继续路由是收尾的两个字段

`shard_load_plan::finish` 的 `rows()` 是各内部计划 `plan.rows` 求和，包括空计划的零。最后一轮先 `shards_->reset_routing(rows())`，后 `reopen()`。这与普通写入的分配不同：这里复位的是已路由的基线，不把图内的查询机器编号当作全局增长历史。`reopen()` 的实现是从后往前对各活跃 shard 调用 `reopen_`，以适当 atomic 操作恢复已被本次 close 关闭的认领词，清掉 `sealed_k`。虽然关闭认领前会验证不能持有进行中的批次，工程上关闭和重开仍以整组 gate 的独占侧约束，使得后来共享的批次不会从半开放 shard 集合进入。成功返回以后，该批新节点已经有可见范围，未来插入再从新水印后继续分配。

### 设备源和主机源不改变提交边界

文件或主机缓冲加载按 source 的字节路径读列；从设备输入时，`gate_` 后 `open_shards_` 前会打开 residency 自己的源，并为使用直接读取的计划留 `directs_`。有设备时打开阶段则让 `stage_keys_` 把各 part 的键分批复制到主机 `keys_`，任务拿的列仍可以是设备上的原 bytes，由内部 load 设备到设备工作，在收束时由 `publish_keys` 填各 shard 的键表。主机 `a_run_loading_index` 的 run 则先就地暂存并 file 发布自己的 keys，`finish` 不会再对它另外执行 publish_keys。不能用一个“加载时不访问主机内存”的口号代替读取路径的区分；两种路径都必须过全片覆盖与最后放行，标题中的水印才是可观测的共同点。

## 一次操作里数据怎么变

设想目标本来是一个空的分片组，读出包含两份 part 的清单。打开 `plan_load(bytes_view_t)` 后，`gate_` 关闭认领，元数据通过核对；加载只按目录把各 part 的行映射到本片的暂存范围。这里即便第一个 part 的所有向量、邻接和键已在表内，`last_visible_id_` 仍停在计划打开前的水印。第二片任务若在读取一块文件时失败，第一个片的任务结果也不会被总计划宣布为整个恢复成功。外层不将这种返回称作成功；检查点仍在，调用者有机会按原状重开或重新配置错误，不应让搜索混入已回填但不可见的行。

若两次 part 的任务均成功覆盖，并在设备场合先通过键表发布，`finish` 才能走到 `reset_routing`。总路由计数从已加载行数开始，`reopen` 释放认领和关闭标记，接下来普通查询可读到该批节点。新的插入若与恢复计划重叠 `gate_` 时要等待前批被拒绝、回滚或完成；若插入成功进入，它的水位已经越过所恢复批次。后续 `resize`、`remove` 或新的加载需按该组件各自的可见/锁合同处理，不能仅因为键表有旧项就假设它们可以重新发布邻居表。

配置预留是另一条变化：没有第三份 part 的槽位即使被 `reserve` 给容量，其 `entries` 仍不借由该容量变成正数。你能为未来插入保留位置，却不会让这组查询者把预分配字节当作真实节点。`shard_load_plan::rows()` 计算这个检查点会载入的总行数，它不包含配置多要的容量。这两类值会出现在不同变量中：一个是现在发布几行，另一个是未来可写到哪里，决策错误就会在空分片上看到数不对的边界。之后若对空分片取键，尚无先发布过的行供它匹配；而已经恢复且通过收束的片，新范围里的键与边已按本地对象准备，可以从旧水印起访问。配置的额外容量没有凭空增加未经过计划的任务，更不是向全体空槽发布一个墓碑或无效节点。

<figure class="wiki-viz" data-viz="usearch-f58-watermark" data-kind="state-diff" data-title="任务写入键与行，finish 成功后可见范围才前进"></figure>

## 关键取舍

把多 part 的加载集中在一个有闭合与收束的计划中，能保持记录覆盖与发布水印一致。代价是逐片处理键表、内部行任务和整组路由会在最后的 `finish` 形成串行点，动态 shard 增加还需一致重开；并发查询仍然存在，刚恢复的整组数据要等到最后一个必要步骤完成才被返回。

`ram_index::load_plan_t` 使用一个原水印之后的追加范围，而非先在可见图上逐块插入。这让拷贝数据可以不逐条调用普通插入和边选择，能保留文件和任务中的图结构；代价是它只适用于空索引或明确的新追加范围，不尝试自动修复已发布图与检查点之间的差异。将 part 独立放入分片也和合并一图不同：恢复还原已有的图组，不执行图合并或邻居重新选择。

## 边界与常见误解

- **每个 part 都是一组全部分片的完整图。** `tasks_of` 只属于某 shard；任务标记的 `part` 和 `source_range` 使它的来源明确。若零件数超过可用槽，`open_shards_` 在 per-part 容量检查等路径会给出 `overflow_k` 等错误，不会将超出部分偷偷并进前面的 shard。反过来，part 少于目标分片数时保留空片是合法边界，不是“复制一份图给空片”。这份能力实际依赖分片布局和兼容的配置。
- **`load` 已经把键表填好了，所以查询时已经可见。** 键表逐个 run publish 与读者看到新水位是两种事实。读图节点范围不会看到完成前尚未发布的行；失败回滚会删除暂存键并回填未发布区间，外层先让计划最终退出后才清空失效图。只考虑 `keyed_.assign` 等中间写入而不理解 total `finish`，会误解取到部分键的可能性和成功语义。
- **空分片被预留就占用一个 part。** `reserve` 给容量，chunk 覆盖后仍没有可读节点，`shard_load_plan::rows` 只按计划加载的 `rows` 求和。配置文件要求的容量与检查点本身的行数不是同一类量，不能混用来计算节点总数、可见水印或 part 计数。
- **catch 一个任务错误就能让部分加载成为可用索引。** 总计划不以部分成功为合同；`drain_tasks_` 记录首个失败并停止其余任务。`on_loaded` 提供进度且可取消，它不像全体成功的返回值；这个 API 的调用者需要尊重返回码。对直接使用底层计划的管理代码还须自己处理未完成对象和清空，前端薄封装中的 `clear()` 不能推广成所有调用方式都有相同的清理外衣。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_load_plan` / `gate_` / `open_shards_` / `finish` | 关闭认领、探针校验、全组收尾 |
| `include/usearch/dense/ram_index.hpp` | `load_plan_t` / `plan_load` / `load` / `finish` | 行任务填充、邻居重定位、水印 |
| `include/usearch/dense/ram_indexes.hpp` | `load` / `drain_tasks_` | 执行器派发与失败清理 |
| `include/usearch/utilities/ram_shards.hpp` | `reopen` / `reset_routing` | 组级路由与认领恢复 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：分片加载计划和水印实现。
- [SafeGraphs 格式文档](https://github.com/safegraphs/SafeGraphs)：部件文件和清单的结构背景。

## 与主核 / AI 的关系

若把离线向量导入视为一次建索引，用户可能更需要“整批可查，不要查一半”的结果，而不是单条插入最终会入图的承诺。分片加载计划强调的不只是性能优化，还有发布前的覆盖判定和数据可见性合同。主核查询快照也有相似的思路：更新可以先做在尚未可见空间，再由提交信息开启读版本。AI 记忆库在重建 embedding 时，若在旧图表上随倒逐批自愿切换，需另外处理图和索引版本切换；这里只给出空组恢复整批的规则，而不是允许任意旧图的在线替换。
