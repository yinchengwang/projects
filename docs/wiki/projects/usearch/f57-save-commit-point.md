---
project: usearch
feature: save-commit-point
title: 保存计划：先写列数据，最后用头与清单提交
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_save_plan, frame_part_, write_manifest_, open_buffer_]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [save_plan_t, plan_save, finish, tasks, save]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [plan_save, save, drain_tasks_]
  - path: include/usearch/utilities/blocking_files.hpp
    symbols: [replace_file_durably, sync_directory, mapped_file_t]
---

# 保存计划：先写列数据，最后用头与清单提交

## 先讲个场景

保存一组正在使用的分片，和打开一个临时文本文件再往里写不一样。读取者可能随时来映射目录清单或单个图，它不懂“把文件改到一半”的中间状态；写入者也不该要求每个读线程先停下来等一把控制整个文件的锁。真实写入如果先公布头，再写邻居列，查到的节点可能指向尚不存在或旧版本的边；文件存在、有看起来有效的魔数，不等于里面便是一份完成的图。读取者甚至可能在第一次写入完成前就尝试打开文件，而检查文件头与清点列只是它常规的第一步。如果写入者先发布头，它便要读者遵守特殊的“查前等待”；让头最后出现，可以把这段等待移出读取接口。分片的保存计划因此先预留数据区域，再逐任务写入数据，等所有行的写入检查都通过，最后把图头或目录清单提交出来。理解这个提交点，关键在于分清“数据已经落在字节里”和“读端可以确认这里是一份图”两件事。

## 一句话职责

`shard_save_plan` 把保存排成可并行的列任务和一次串行的收尾。单 part 的提交头由 `frame_part_` 发布；多个 part 时先写各 part 头，再写外置清单。失败或取消未到提交点，读取端找不到完整的可读检查点，但这不等于已写字节会自动恢复原值。

## 机制是什么

### 行任务先于提交

`shard_save_plan` 的 `plans_` 包含每个活跃分片自己的保存计划。任务并不把完整图作为一整个 copy 动作，而按行区间切分，邻接行的折叠、行向量和键的复制属于任务部分。即便写完图行，还有一层 `finish` 核查：每片要确认其任务覆盖了规划时的数据行，对并发快照还要验证计数没有在保存期间表示有新提交。这里不是先告诉用户保存成功，再回头查行数；总保存路径由 `drain_tasks_` 先把失败与覆盖处理完，只有成功以后再调用总计划的 `finish`。

### 映射的初值不是提交

`mapped_file_t::write` 打开部件文件或映射，并把新内容按零字节准备。计划已经知道各列预期的位置，就可以分别写入不同区段；但零头、半写邻居、未完成的向量都不构成合法的头。`shard_save_plan` 不把图头放到任务阶段写，不把加工中的目录当成可遍历数据。这样读者无需读过内部 plan、明白任务边界，它只用已经约定的头格式判断文件能否被系统识读。尤其空行、零向量可能全是合法值，因此“区域里有字节”和“该区域已完成”必须靠流程区分。

### 单 part 只在最末端提供魔数

`finish` 对只有一个活跃分片的保存不会提前调用 `frame_part_`。它先让那片自己的任务都完成和关闭，还确认没有后续的逐片进度回调可以返回 `cancelled_k`；之后才 `frame_part_(0, fields)`。`safegraphs_write_header` 写魔数、JSON 列声明和对齐后的头布局，`mappings_[part].sync()` 再将写入持久化，并回传错误。这份头本身是提交记录，所以单个文件在写完全部列前应没有可读的魔数。这个先后顺序适用于路径保存；保存缓冲时也有同样的设计意图，保留头或前缀作为最后写入的入口。

### 多 part 的两层记录

多于一个活跃分片时，`finish` 按 part 序完成各分片行写入后，逐一 `frame_part_`。单图暂时能被按它自己的魔数打开，但组检查点还等外置清单：`write_manifest_` 在 `finish` 最后一轮调用 `safegraphs_write_manifest`，把相对 filename、各份字节大小和节点数写入 plan 的路径。这个清单的完整可见才是多 part 组的提交。清单写出会走 `replace_file_durably`：先把同级 `.tmp` 写满、flush、关文件，再 rename 覆盖旧路径；rename 后再同步父目录。它保护的是这条清单文件，而不是为你记录任意一份数据文件的前日志。

<figure class="wiki-viz" data-viz="usearch-f57-save-sequence" data-kind="sequence-diagram" data-title="列任务完成，头校验与清单提交的先后关系"></figure>

读侧在 `write_manifest_` 完成后才拿到新的完整目录，并仍须验证相对 offset 或文件名、每片头、数据类型与具体索引格式相互匹配。这里“最后提交”只解释了发布先后，读端仍须有独立的正确性检查。特别地，一个只验证魔数的工具不能代替加载检查：它有合法头，也可能因列声明与调用者的索引类型不符而不属于可加载版本。计划数组按构造时的活跃分片固定，新建或耗尽后的分片不无声进入同一批任务。列写入失败、覆盖检查失败和最终目录写入失败各自返回到调用者，不能因某步有了进度回调就把剩余部分假设为成功。例如一条尚未覆盖的行可能在任务临时缓冲里已有部分数据，直到 `covered` 检查失败，它依旧不会被提交为完整索引。这样的错误返回帮助调用者分辨是计划内容不合适、覆盖不齐还是发布 I/O 失败，而不再需要从零散输出猜哪个阶段出错。

头部布局只说明期望写到哪里，行任务的偏移读写把值与头声明的列对应。`scalar_t` 与 key 序列化类型在安排列时被使用，而不是从宿主对象大小猜一个字节行宽。`mapped_file_t::write` 负责形状和生命期，`safegraphs_write_header` 负责头的格式，`mapped_file_t::sync` 负责返回持久化错误；这个分工也解释了为何 `frame_part_` 不是只往数组里写几个字节。`headers_` 同时保留每一份图的边界，`plans_` 由一份分片自己的保存计划组成；不要把它们的下标混成一件事：前者描述序列化，后者描述数据源和要执行的行区间。保存者结束以后，读取方使用同样的图形几何与类型约束重新选择列，但不会把内存指针或本进程的临时标志作为有效数据来接受。

## 数据结构长什么样

`shard_save_plan::task_t` 只有 `shard` 与 `inner` 两项：前者指示来自哪个分片，后者是该分片自己的一个行区间任务。`plans_` 是每片只有一个的内部保存计划；`tasks()` 把各片任务按放置顺序串成扁平的 `indexed_range`，`operator[]` 找到数组位置属于哪份 plan，并换回实际 `shard` 编号（包括加回 `retired_shards`）。`tasks_of(shard)` 则给出某片连续的一段，便于先在本地分片取任务。两套索引不改变提交单位：任务可按计划并行，但总计划的 `finish` 和体内循环仍是结构化阶段。

单片的 `ram_index::save_plan_t` 保存 `columns`、`visible`、`allocated`、`covered`，以及内部的 `index_` 指针和 `synchronization` 标记。`visible` 是规划时的水印；`allocated` 是分配计数，用来发现并发保存期间插入改变了已保存区域之外的数据结构。`columns` 是写入区段而不是一份图已经写好的证据；`covered` 用于每个数据任务核对已完成的节点数。保存计划的 `task_t` 则以 `index_nodes` 与 `source_nodes` 指定索引中的行和输出列中的区间，各有半开边界。行列的目标位置由外层保存计划算好，内层任务并不创建 manifest，也不运行 durably flush。

`shard_save_plan` 的 `mappings_` 是变换持久化的部件，`offsets_` 是缓冲里的一个整数偏移表，`path_` 保存清单路径，`fields_` 保存要写进各头的 metric 与 provenance，`headers_` 与 `norms_columns_` 负责各头的列布局。某些字段在路径版与缓冲版是互斥使用的：不可以将 offsets 直接当成任意一个映射操作的索引。总 `finish` 成功时用 `std::exchange` 把 `shards_` 清空，表示本计划已经花费，再结束 residency 的保存状态；后续 `save` 或再 `finish` 对已花费计划给出 `uninitialized_k`。未完成的计划析构也要释放映射和状态，但不把自己的析构声明为“回滚已写入字节”。对象的任务所有权、底层文件的同步报告和可被读端接受的检查点，是三件相关但不同的事实。

<figure class="wiki-viz" data-viz="usearch-f57-parallel-tasks" data-kind="timeline-gantt" data-title="并行列任务与串行收尾的时段归属，不表示实测耗时"></figure>

例如，两片各有一千行，第一片的登记节点从零开始，第二片存在自己空间的独立图，不因为它是第二份便从一千开始保存节点向量。组计划给每项记 `shard`，内层索引标注它自己的区间。某条任务的 `inner` 覆盖的键、值、邻居位置和总图头所列的列一致，但它不能填错同名但来自另一片的列。通过总数校验，保存器才知道任务表不是只写了开头几段，没有重写或漏掉一整块区间。任务分给哪一个线程不影响这个对应关系。

## 怎么实现的

### 打开保存计划时先固定范围

`shard_save_plan::open` 在路径或缓冲两种入口最终都先验证索引和配置，然后进入 `open_files_` 或 `open_buffer_`。这两支都先 `frame_parts_`，在此时计算每片头部所需的列布局，记录当时的 `nodes`。映射或前置缓冲空间也在这个阶段按各头准备。`open_shards_` 用这些目标构建内部计划，内部 `ram_index::plan_save` 取得排他保存的 `visible`。如果此时有已发出但未发布的插入，内部计划会返回 `contended_k`，不会把“已拿到号、数据尚未铺完”的行纳入快照。保存者拿到的计划可被调度分给多个线程，不是每个线程开一个写入文件的独立事务。

### 任务如何知道自己要写哪里

`shard_save_plan::save` 先复用对应 `plans_[part].save(task.inner)`，它把向量、范数及折叠后的邻居写入这个 part 自己的列。比如指向高于水位节点的邻居在保存时会折成哨兵，未写入的域不会成为读者可以跟过去的目标。内层返回成功后外层继续取 `task.inner.index_nodes`，通过 `header.rows_of(target_(part), header.key, ...)` 定位键列区间，再用原分片的 `keys().column().for_each_span` 逐段复制。键的类型可能不同于目标序列化的标量，因此不能只用一次恒等字节复制假定两种表达总相同。若键写操作返回 I/O 错误，它会把该任务判失败；行数据已经写了也不因此改称整份图已提交。

### 并发任务不是并发提交

`drain_tasks_` 先向执行器 `claim`，为每个线程分配游标并取任务。它按 `tasks_of(shard)` 访问共享分片的任务段，用原子 `fetch_add` 领取一项。任务之前的失败检查可让线程返回；每个任务内部的失败被写到 `outcome`，调度器最终传回首错状态。这里只有列数据的任务被分发，`write_header`、最后的跨 part 清单和 `end_save` 不在这个并发工作函数里。一个很小的索引仍可能被内部计划拆成多个任务，但线程调度开销可能抵消并行收益；计划不承诺每片只能给一个线程。

### 收尾把“已覆盖”与“稳定”分成两次判断

内层 `ram_index::save_plan_t::finish` 先以 acquire 读 `covered`，与规划时的 `visible` 比较；少了就 `config_mismatch_k`。在 `concurrent_k` 下还要读相关计数：`last_visible_id_` 必须仍等于计划的水印，`next_dispensed_id_` 等于水印或未知值，`last_allocated_id_` 必须等于计划捕捉到的值。否则是 `contended_k`。向量写入不受后续插入的截断影响，但写入旧行的邻接可能被并发 refine 改；注释说拷行时的锁能观测到此类改动体现出的计数变化，不能在验不过时默默留一个不一致图。`immutable_k` 和 `exclusive_k` 的普通拷贝路径只读数据，专为调用者证明稳定时省去额外探测，不把三个同步契约合成一刀切。

### 每片头在总计划里才持久化

`finish` 的多 part 分支逐个调用 `frame_part_`，该函数既写头，也调用该 part 的 `mapped_file_t::sync()`。若只处理内存中的 list，`mappings_` 为空，`frame_part_` 只做头写入而不走磁盘 sync。`finish` 在调用 `on_saved` 时已经处理一片的图头和完成行，然而如果尚未走到最后的清单提交，用户还是要把这当作“当前片步骤完成”，不能把该回调等同于整个列表已可恢复。对 `plans_.size()==1`，它有意不逐片触发 frame，等所有进度机会结束再写入单图的头，从而避免一个后续取消留下表面上成功的单文件头。这里单 part 写的仍是 SafeGraphs 头，不是原生 C++ 对象内存。

### 最后写清单的耐久文件协议

路径多 part 时 `write_manifest_` 按 basename 计算每个 part 的相对路径，并调用 `safegraphs_write_manifest`。最终打印的是 `safegraphs_manifest_document_` 构出的 JSON。`replace_file_durably` 用 `open_native_file` 打开 `.tmp`，`write_native_file` 写字节，只有写满全部字节才进入 `flush_native_file`；关闭错误也会继续向外传。`rename_file` 在 Windows 中使用 `MoveFileExA`，带 `MOVEFILE_REPLACE_EXISTING` 与 `MOVEFILE_WRITE_THROUGH`；其他平台的包装用 `std::rename`，随后父目录 `sync_directory`。对目录做同步是为了提交文件系统目录项，不能把“数据文件在页缓存中写得动”当成已过崩溃边界。`.tmp` 只用于替换阶段，在 rename 前失败可删掉该临时文件；rename 成功后目录同步失败则有可能存在新文件但返回失败。因此 I/O 成功与否不是只看一次 write 的返回值。

### 缓冲的前缀提交等价物

对缓冲保存，`open_buffer_` 一开始将前缀用 `std::memset` 清掉，并核对预算让它够容纳 manifest 和所有图。它只覆盖向调用者借来的区间，不是恢复了调用者先前的内容。`finish` 调用 `write_manifest_` 的内存储函数 `safegraphs_commit_buffer`，写入 `safegraphs_commit_buffer` 的路径在 part 只有一个时直接成功表示无需外置清单。多 part 的 JSON 从偏移零开始，以 NUL 结束；`safegraphs_manifest_entries_` 用 JSON 解析，验证所有条目为可表示数值的 `offset/bytes/nodes`，offset 必须位于 JSON 之后、不能越过整个 buffer，它读分区时并不执行文件 I/O；随后由读取计划走设备或主机字节。缓冲式“列表写在图的线性前头”依赖受保护的已分配区域，不会自动因进程崩溃让调用者先前的内容复原。

### 出错之后谁来清理

`drain_tasks_` 若取任务失败，就把首个错误留在 outcome，其他线程减少工作并返回。`shard_save_plan` 并非事务对象，完成之后调用者可以重新 plan；已花费的一次性计划不得复用。写列错误时尚未到总计划的最后 `finish`，不会先发布多为清单，`finish` 的取消 `cancelled_k` 可以在清单之前停止剩余 part。写头或 sync 返回失败后 `finish` 直接返回，不写清单，所谓“两者等价”限于检查点未被读方作为完整版本接受，不意味着磁盘物理上没有任何修改，更不意味着此前已经有一个存在的目标时也会恢复其旧文件。写入的顺序还涉及与另一执行者并发改写同一路径的问题，源实现里另有清单锁阻止多写者；本页的路径入口 `shard_save_plan` 没有把整个保存过程封装成目录原子替换，调用者面对多版本文件时需要遵守外层独占或路径命名约束。

<figure class="wiki-viz" data-viz="usearch-f57-failure-paths" data-kind="flow-chart" data-title="任务失败、未覆盖、写头失败与取消的退出位置"></figure>

## 一次操作里数据怎么变

用一个有两份活跃 shard 的例子。第一，规划时分别读到可见行数，写头只计算位置并未把魔数发布出去。路径版映射先形成两份空白件，缓冲版则在开头形成清单区域和两份偏移。第二，执行器把任务按行分给线程：某分片的 vectors 与规范化邻居可能已经写了一半，同一份图的键还在另一个任务复制，另一份图可能已写完；总保存计划仍没有在发布状态中把两部分一起叫成完成。第三，任务返回后，每份内部计划的 `covered` 检查必须行齐，并要求 concurrent 模式下计数没有越过当时的观察。失败时 `drain_tasks_` 返回，不调用多片的 `frame_part_` 和 `write_manifest_`，调用者可检查错误并重试规划，而不是将这个已经失败的计划再 finish。第四，都稳定后，第一个 part 自己的头写入并刷映射，第二个同理，最后清单才写盘。此时读端取得的是可定位的一对图；若它在两个头均完整时但清单未写完就已打不开目录，它必须把这次保存看为没有成功名单，不应根据目录的空白去猜测。读路径在目录不存在或非图时拒绝，不会从两份已写但无目录的图合成一个新索引。对存到缓冲的同样步骤，则最后调用多 part 前缀写清单，而不是说最后修改缓冲的最高偏移区。

若只保存一个活跃分片，头不会在逐片回调前写好，最后那次检查通过后直接 `frame_part_(0, fields)`。这是一个特别有用的单文件案例：如果在文件写列阶段中断，置零的魔数位置不能进入 binder；相反，如果已经出现完整头，说明按当前流程已经跨过该提交点。但文件头存在也不能代替 `shard_load_plan` 对键宽、维度、metric、列形状与对齐边界的校验。两者分别是“发布依据”与“可以载入的判定”，请勿混为一谈。

## 关键取舍

把提交缩到头或目录记录，可避免为一个很长的行写阶段保存整份快照锁；读取查询或并发搜索无须为一个尚未完成的行写任务逐字接受数据。代价是崩溃后的输出**不保证等价于没写过**：零填充之外的残片、旧文件被覆盖、未同步的写入都可能留存，只要读端能用提交规则拒绝它们，就不把它视作可读版本。写头、刷父目录与返回值仍是显式错误路径，不做用户感知的魔法。

并行写多个独立 part 能把大文件的向量与图列复制错开，但并不能并行写同一个目录清单。提交本身应当短和明确，未合计的进度不能提前触发 `success`。对多次写并发语义，计划采用“检测与拒绝”的合同：并发修改下返回 `contended_k`，不尝试回滚未成功的检查点或保证单行一致；这让保存者可用确定的失败来避免发布撕裂数据，而无需承诺对正在运行的读写全部停摆。

## 边界与常见误解

- **只要头最后写，任何时刻中断都绝不留下半个样子。** “可读”特指由读端按提交入口接受和遵守的图，并不针对任意解析器的鲁棒性。半写文件或旧文件可能以错魔数、长度溢出、列越界等被拒绝；这不是原文件和目录自动回到上一次事务快照的保证。多 part 尤其要同时核对清单是否存在、各个文件是否是这次规划对应的那些字节。
- **完成每片的 `on_saved` 回调意味着整个多 part 索引已经提交。** 在 `finish(internal_callback)` 中，多片回调发生在前一片图头之后，但最后的跨 part 清单尚未写。此时后面的 part 仍可能失败或取消，所以整个组仍需 `finish` 最终成功。单 part 与多 part 的回调时点还受到专门的提交顺序约束，不可拿同一套顺序推断。
- **`cancelled_k` 只代表没完成的部分会原样回滚。** plan 的析构使映射和保存状态收束，调用者不应读取已经调用过的 plan 任务；磁盘或外层缓冲中已写 part、旧目标文件并不会因为取消而自动删除。把是否存在一份完整清单和 `success` 传给调用方认作是否提交，才是这道机制的边界。并发读写和共享目的地还要由调用者另行协调。
- **清单最后写就一定是目录中的最后一个字节，或单 part 一定有 manifest。** 对路径写入，图与清单是不同文件，操作系统不按名字的字序决定提交；单 part 没有独立 JSON 清单。对缓冲多 part，JSON 的前缀才是最近一次提交动作，但其线性位置在前。两套事实都应从 `write_manifest_` 与 `finish` 的分支去读，不只看某一句格式口号。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_save_plan` / `save` / `finish` | 列任务、各片头与清单发布 |
| `include/usearch/dense/ram_index.hpp` | `save_plan_t` / `plan_save` / `finish` | 行区间、覆盖与并发稳定性判断 |
| `include/usearch/dense/ram_indexes.hpp` | `save` / `drain_tasks_` | 将任务分发后收尾 |
| `include/usearch/utilities/blocking_files.hpp` | `replace_file_durably` / `sync_directory` | 清单持久替换与目录同步 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：入库的检查点计划与 safe file 原语。
- [SafeGraphs 格式文档](https://github.com/safegraphs/SafeGraphs)：目录和单个图的格式背景。

## 与主核 / AI 的关系

主核也有把一个检查点准备成一个可见版本的边界：WAL 记录和事务提交标识帮助恢复读序，本页的 USearch 提交则由单图头或多 part 目录表示。两种实现都不是把“把文件写完”孤立看成成功；都应该区分实际持久化、格式有效和上层可发布。对 Agent 的向量记忆库，批量导入的大块 embedding 若想让失败导入不污染查询，写前保留旧的可读版本或使用不同目录代际，是外层系统更直接的选择。不要从本页的写入顺序外推一个 USearch 已提供的事务回滚协议；它提供的是明确可拒绝的半成品与计划级写入顺序。
