---
project: typesense
feature: batch-write-queue-indexer
title: "批量写请求的排队与持久化：Raft 应用日志、分片队列、恢复跳过与内存索引"
page_type: feature
schema_version: 2
refs:
  - path: src/batched_indexer.cpp
    symbols: [BatchedIndexer, BatchedIndexer::enqueue, BatchedIndexer::run, get_req_prefix_key, get_collection_name, serialize_state, load_state, persist_applying_index, populate_skip_index, clear_skip_indices, UNSET_SKIP_INDEX, SKIP_INDICES_PREFIX, RAFT_REQ_LOG_PREFIX]
  - path: include/batched_indexer.h
    symbols: [BatchedIndexer, req_res_t, RAFT_REQ_LOG_PREFIX, serialize_state, load_state, skip_index, get_queued_writes, persist_applying_index, get_pause_mutex]
  - path: include/index.h
    symbols: [index_record, index_operation_t, DIRTY_VALUES, index_failure, index_success]
  - path: include/field.h
    symbols: [field, is_dynamic, has_numerical_index, faceted_name, is_sortable, is_str_sortable]
  - path: src/index.cpp
    symbols: [batch_memory_index, validate_and_preprocess, validate_index_in_memory, index_field_in_memory, remove, get_doc_changes, scrub_reindex_doc, coerce_string]
  - path: src/raft_server.cpp
    symbols: [on_apply, save_snapshot, get_pause_mutex, persist_applying_index]
  - path: src/collection_manager.cpp
    symbols: [BATCHED_INDEXER_STATE_KEY, load_state]
---

# 批量写请求的排队与持久化

## 先讲个场景

商家给 Typesense 导入一批商品。一次请求可能把多条文档和多次分块先后写入 Raft 应用日志，再由持久化的批处理队列分派给索引工作线程；回报部分成功时，又需要区分坏字段、更新旧值变化、已保存的原始文档和尚未能查到的结果。

这些阶段并非在同一条路径里完成：`enqueue` 先把分块写进 Store，按集合分片的处理线程再把 JSON 交给业务路由和索引，失败与跳过均有各自状态。因此导入方应看什么可以重试、清理了哪些旧值，以及哪些状态已经在持久结构留下记录，而不能只数一批返回。

本页沿当前仓的 `Raft` 应用 → `BatchedIndexer` → `Index::batch_memory_index` 追踪排队和持久化。交接原清单以 `batched_indexer_t`、`batch_indexer_t` 泛称此模块，实际源码是 **`BatchedIndexer` 类**，不是两套独立执行器。源码将应用日志后的有状态工作交给它，这也不意味着把请求存进队列就等于索引已完成或可以不管失败地重放。

## 一句话职责

`BatchedIndexer::enqueue` 把 Raft 应用日志请求按 chunk 写入 Store 对应键，并将已收完的请求放进按集合分片的队列。分片 `run` 读回日志、调用 HTTP 处理器生成响应与更新文档；读回器与内存索引阶段拥有不同的持久化和崩溃恢复边界。`Index` 则为批记录校验、清理旧值和追加字段索引的具体执行者。

## 机制是什么

### 应用日志→持久请求→集合分片队列

<figure class="wiki-viz" data-viz="typesense-g14-batch-field-fanout" data-kind="flow-chart" data-title="批处理入口先持久化请求内容，再按集合和字段组织后续索引"></figure>

`ReplicationState::on_apply` 在不同于 HTTP 的线程上逐个遍历 Raft 已提交条目；已有节点对象可取原始 request/response，历史日志则需要从 `iter.data()` 恢复请求。它标记 `log_index` 后调用 `batched_indexer->enqueue`。这里是外层已经决定提交的记录应用，而 `BatchedIndexer::enqueue` 的注释更局部：迅速把内容放队列，准备之后的收集和文档处理，这两句话的先后关系必须区分。

`enqueue` 在互斥区维护 `req_res_map`: 用请求的 `start_ts` 关联同一集合中某次写入的分块、响应对象、累计更新时间、块数和下一待处理块下标。第一次插入初始映射，后续增加记数；持久化键由前缀和 `uint32` 块序号组成，原始请求 JSON 写入 `store->insert`。判断末块后把请求登记到队列或者仅保留未完成片段。较新的请求按 `last_chunk_aggregate` 区分末块；`start_ts == 0` 的历史序列化请求有专门的等待分支，不能当成每条现代请求都遵循的规则。

### 按集合选择队列，批内字段再分派

<figure class="wiki-viz" data-viz="typesense-g14-dispatch-branches" data-kind="matrix-grid" data-title="不同类型的字段：用各种声明把文档值送到不同的索引结构"></figure>

队列数为 `num_threads`。把集合名用 `StringUtils::hash_wy` 散列后取模，定到一条队列；创建集合路由没填路径 collection 时还会看请求 JSON 的名字，让创建和贴近该集合的写入同一队列。**跨集合有并行；同一集合的请求串行由某固定分片处理**。一个请求中许多 JSON 文档仍交给 `Index::batch_memory_index` 的字段任务并发做具体文字/数/geo 结构，这不能与 OS 线程数或政策上的集合一致性锁看成同一层。

每片写线程从队列弹出一条，在 map 检查并解锁后扫描对应请求的 chunk 键。`next_chunk_index` 在上次处断下，并不从零阅读全部；为连接被传输分割的 JSON，它把上一末段与下段拼入新请求体再处理。`pause_mutex` 的共享锁护住正在进行的读回和 handler，快照抓全局唯一排它锁。这避免与某次暂停快照交错读取，但不是长期锁住所有 storage 或所有 Replica。题名别人事的“异步导入”不能借一个队列函数臆造其 HTTP 确认。

### 用重放而非承诺单次 handler 幂等

<figure class="wiki-viz" data-viz="typesense-g14-partial-failure-rows" data-kind="state-diff" data-title="重放应用时的阶段边界：请求落盘、handler 调用、字段索引失败不共享事务"></figure>

若某条请求处理到一半进程崩，前后 chunk 可仍存在持久请求日志、`next_chunk_index` 只更新到已完成一处。恢复后下一次会重新处理有疑问的记录边。`skip_index` 读取 `$XP` 元数据中的跳过依据：逐日志应用时，若当前 `write_log_index` 正好标记曾导致崩溃的位置，会记录错误并重新填充所需跳过信息；标记并非整数据库的永久坏行清单，也不是一个可调的“重试几次”规格。

`persist_applying_index` 把 Raft apply 的当前下标写到 meta store；重启 `run` 时 `populate_skip_index` 再看该记录和关联 I/O 错信息，生成跳过的具体日志范围。如果已成功应用但下一条尚未来的崩溃，可能会被再次应用，所以边界是跳过可靠性不高的条目和让重来走回放，不是证明每个业务处理绝对 exactly-once。某次重试读到旧回复、重复写入业务数据、远端有副作用，都需调用者的业务身份与事务机制，不能跨越应用器假定不存在。

### 坏日志跳过与不丢数据是两难

如果可行，重健康日志后恢复，比一条坏请求让整套引擎起不来更可用。但跳过已经提交过的更新可能让 document、索引或响应状态与原日志意图不同。Skip 不表示那张文档天然无效，不能跳过某条日志后仍宣称用户此请求一定已经被成功执行。重放至字段索引时，源动作和字段索引处理阶段还有不同状态：部分失败仍能留作响应，后续如对更新校验失败，旧分辨信息已被使用过，不可只把它们混称“没有变更”。

### 快照拿什么，有哪些地方不在快照里

<figure class="wiki-viz" data-viz="typesense-g14-snapshot-pause-relation" data-kind="graph-relate" data-title="快照的暂停锁、状态串和 RocksDB 检查点不是内存索引拷贝"></figure>

`save_snapshot` 会取得 `pause_mutex` 的排它锁，调用 `serialize_state` 并存入 `BATCHED_INDEXER_STATE_KEY`。序列化状态只包括代码声明该序列化的 `req_res_map`、`queued_writes` 等，不把 `qmutuxes`、每个 deque 的运行时内容或内存搜索树写为一张完整快照。持久化的请求日志还存于数据库，恢复时另从集合管理器中加载那些记录，重建成待处理分片队列。

`run` 的启动逻辑用数据库中需恢复的请求 map 重建 `queues`，回调内重新统计 `num_chunks`，只在 `is_complete` 响应时入队，从 queue 恢复时由 `load_state` 读取 JSON 中的 `req_res_map`，重建请求与空白响应包装，并在快照恢复后按集合散列把已完成的请求塞入队列；同一分片的队列按数值排序后通知线程，保留已有先后顺序。快照时还会清掉所用 skip 标记并生成 RocksDB checkpoint；采集锁只与重新读取共享的路径对齐，不能因为内部字段都在同一对象就认为内存中所有引用、句柄和临时 index 也稳定持久化。检查点构建失败有自己的状态，未完成快照不能用已写入的 JSON 余额加以掩盖。

## 数据结构长什么样

### 内存索引暂存记录及其操作类型

`req_res_t` 有 `start_ts`、`prev_req_body`、`req`/`res` 共享对象、`last_updated`、`num_chunks`、`next_chunk_index`、`is_complete`。共享HTTP 对象只活到这次入队需要回告与响应所需的时刻，之后处理线程可能用 map 恢复字段，不把另一线程正在访问的普通字段随手改掉。`req_res_map` 以 `start_ts` 为键，保护使用本类 mutex；`queues` 存请求 ID，不是一份完整文档列表，真正内容仍靠 `$RL_` 前缀可查的 chunk 日志。可以排已持久化请求但尚未索引的尾项，无法从 `queues.size()` 推真实文档数目。

`Index` 的每条 `index_record` 不只持有新收到的 `doc`，也有原位置、序列号 `seq_id`、完整旧文档 `old_doc`、待写新文档 `new_doc`、待移除字段的 `del_doc`。`operation` 枚举实际是 `CREATE/UPSERT/UPDATE/EMPLACE/DELETE`；`is_update` 决定已有编号的替换路径和是否显式清除旧贡献、哪些字段可继承，它不对等于请求方法或单纯布尔 `bool has_old_doc`。入批前准备 `field_index` 中 token 的偏移、分面 hash、位置和 `points`，一个 `Option<bool> indexed` 当前记录可能成功或失败；坏记录不会在后续字段回调中一律作为有效文档用。

`field` 声明名字、类型、是否可选、索引/分面/可选 infix 和 sort 等；`is_dynamic` 说明 AUTO 与某匹配名称的通配区别，不把 `auto` 全归动态。`has_numerical_index`、`is_num_sort_field`、`is_sort_field` 不是同一集合，地理点有时参与数字排序，整数数组则不因此变成单一标量数值树成员。

### 字段不同，贡献的结构不同

字段分派用 `found_fields` 收集批里实际有字段名的文档，白名单为 `id` 或 `search_schema` 中声明的字段；每个受影响字段异步处理，并等待全部字段任务达到结束。字符串路径先把同名 token 的各文档项与偏移汇在一起写 ART，按需给分面的哈希组和多桶，而 infix 记的是其自聚合的字符串候选集合。标量整数、浮点、bool 走数值树；浮点先交到强制序映射，不同地进入排序表。bool 也写数值结构，说明数值贡献不等于用于比较语义的全文查询。地理不走此数字编码，而采用 S2 term 与数组的打包经纬度索引，详情见地理页。

`del_doc` 的清扫由 `get_doc_changes` 与 `scrub_reindex_doc` 链接，校验通过后的成功会在后段某个字段任务中变化。只从 `num_indexed` 上看不到对整个搜索树与持久文档的充分保证；清楚读状态错误、清旧移除及字段分派后，才能区别返回的条目统计、可重查、可用后续修复。下文把调用和推演连到真实的批结构上。

## 怎么实现的

### enqueue 怎样把日志请求切为可用工作

`BatchedIndexer::enqueue` 的互斥区先查 `req_res_map`：首块以单条记录与该 request 的响应进入，后续块在已存在时记下当时的 `num_chunks` 当作序号并自增计数。它形成 `$RL_<请求编号><定长分块号>` 一类的键，把 `req->to_json()` 写入 Store。这里的 `req_res_t` 记录是否存在、分块编排都与写入的键关联；它是应用线程与队列持久数据之间的边界，未用静态的直接内存记录代替持久记录。

末块 `last_chunk_aggregate` 为真时把已收块数加入 `queued_writes`，根据请求集合名散列进入某分片；body 被释放以避免后续队列工作与尚在被处理 HTTP 内容冲突。若 `start_ts==0` 是旧序列化路径，不能假设有明确的流式多块边界，这个分支要等 `req_res_map` 清空后才退出，不把它设为每条现代请求的必经等待。需要在 1000 毫秒的周期中，若超过 60 秒的 GC 单调时间间隔到期，即执行一次清理。抓住互斥后挑 `is_complete == false` 且在 `GC_PRUNE_MAX_SECONDS`（3600 秒）内没有更新的未收完请求，删掉它们的全部 chunk 键，仍可回复时发一个单独的流式响应，再从 map 删除该项。这种请求后来再续发可能会被视作另建片段，不能以载有限内存做长期存储。这里的快返回是对 Raft 应用线程而言，不意味着立即给 HTTP 写成功。

### 各分片运行，按集合排队并逐块读回

`run` 开启线程池、读取 skip 索引并启动每个队列的处理循环。队列等待条件检查 `quit` 与队列是否非空；然后由队列项查回 map 取出上次未处理 chunk 键值，构造请求还原 JSON。历史分段可能把对象切在字面中途，因此 `prev_body` 接续重要；只在正常读取到需要 chunk 的情况下逐步更新游标。处理可以从 map 外进行，但对应的 map 读取必须用锁，且访问暂停锁要搬出会取消的共享范围。

正常可用路由会调它的 `found_rpath->handler`，异步返回的握手与立即响应有分支；若 handler 抛 `std::exception`，外层日志改为 400。遇到请求已离去、无路由或处理没有标为异步响应，并有响应对象可证明仍活着，会把相应回包发给消息分发者。异步路线的最终回复会另行发出，不能把 `is_complete` 的块已持久保存当成异步业务已经成功。对于线程退出或异常提前中断，应保留可读日志和错误状态，不把退出前未处理的项目都标成功。查询和重新提交前，要确认实际改动到哪，而不是靠原请求还留在分块存储里。这里的清理与 GC、崩溃后未清理的请求要分别看，只有内存映射消失不足证明原业务已成功。

### 日志下标、跳过依据与完成回执

`persist_applying_index` 将 `write_log_index` 写入 meta store；`populate_skip_index` 看这个已持久下标与关联的日志存取/索引错误来源，确定要跳过的范围，`skip_index` 只在应用时观察当前日志是否被标记，`populate_skip_index` 重读可能更新它们。进程崩溃后策略是可跳过导致先前异常的点，不应将下标不递增误读成从未提交。`clear_skip_indices` 要删除 `$XP` 并 flush meta store；另有 `clear_skip_indices` 的外围安全前提由其调用环境和锁界定，不能假设后台随每次成功自动清除且不杀任何重试。

`on_apply` 创建的 closure guard 调完成回调，入队列后释放 Raft 写线程；某些 pending_writes 被扣减是 Raft 应用侧进度，不是 http 索引收据。没有找到路由项之外的文件也不伪造已进入 document 的字段条目。当恢复加载旧 `req_res_map`、生成队列、推 counters 接续，使用真实辅助 `serialize_state/load_state` 和 snapshot 回调，而不是从 `run` 里的一个对象删掉就发布「所有持久数据重建」。

### 哪些实作尚未在批函数内验证

`batch_memory_index` 启动四份校验并等待完成，通过者发送到各自的字段任务；`index_field_in_memory` 实际按不同的字符串、数、geo 等写节点。它会在处理更新时先移旧贡献；部分数值回调抛异常后可仅标该条为失败并继续，其他字段仍根据当前 `Option<bool>` 条件进入。有字段派发异常冒到外圈时会标记整批 500。字段任务和中途失败不同，不能把任一当统一事务。检查到路由后，请求可以找到可用 handler；实际没路由、处理抛错或异步分发均是另一分支，不能把这些错误折叠成正常的字段失败。

`validate_index_in_memory` 的 `dirty_values` 涉及强转、丢弃可选字段与拒绝，不等于全值原样。例如数值数组被传非数组时，有些丢弃模式可把 optional 字段清掉，非 optional 仍拒；某些数值转换允许字符串进入整数字段、但浮点只保留 `is_number` 的输入；字符串的强制可处理数或 bool，却遇对象仍会拒绝。可选缺失不是清除旧存储值。每个记录不通过的值不会再虚构地交给字段并发 indexed。这里的代码细节给导入工具提供解释失败的原因，但别无源码证据地保证任意回放安全。

### 内存索引构建的边界

`Index` 构造器会按 schema 将已索引字符串/分面等做 ART、数值树、中缀集合、可排序 ADI/值表、地理候选 S2 表。`index_field_in_memory` 接收批量中仍在 `.indexed.ok()` 的记录，将 token 项装入对应树、将分面放哈希桶、添中缀词。可排序字符串小写后进 `str_sort_index`，数字排序有值表，`GEOPOINT_ARRAY` 不走标量排序赋值。默认排序字段可能为静态权重计算，不存在时对更新沿用已存排序值，减少并非只更新指定镜头就全变成极低权重的问题。

持久文档与内存字段索引分别处理。内存里的字段错误可能记录为部分失败，之后读到的原字段也未必仍有旧值；不能据此推导查询、持久层和副本必然一致或能整体回滚。这里的快照、GC 与抄写机制只证明为此服务指定的关系，具体集群写路径由其他机制接续。

## 一次操作里数据怎么变

在已提交 Raft 的一条导入请求到达后，enqueue 把可重放内容保存到完整块键，再将该请求 ID 入其集合分片的 Q；应用日志的进度不等待最后字段索引。worker 从队列把它读回，拼接跨段 JSON，解析并调用正确的路由；业务文档获得新序列号，更新还要找到已有编号。参与处理的代码把可用批项交给内存索引：先前旧值被删，新的文本词、数范围入口、可排序值和分面数据逐个生成。问题发生在 handler 前、字段回调和 HTTP 回告之间，因此不能都按最后的成功数字决定用户是否重复点写。

以一条新文档和一条同编号替换为例，初值刚被加入文本和数值结构；后来的 bad 字符串在某个字段任务只有该条失败时，一个简单方法只标 error 再继续，它原先的排序值或另一个字段贡献可能已在树里。如果更新文档已经在加入新值前移除旧贡献，这次失败也不是「旧值保持不变」的承诺，下一轮查询和修复必须核对当前结构。`num_indexed` 不等待最后字段结果，不应以该数反映可查条目。一个失败字符串若是文档的可选字段且使用可丢弃策略，脏值被删除后其他仍合法的字段还可以处理，原输入里被丢掉的值并不被索引。

再考虑快照前的入队暂停：拿到唯一锁后序列化请求 map，记录待写计数，另在 Store 保存集合名与回执相关状态，并由 `BATCHED_INDEXER_STATE_KEY` 恢复。尚没被处理的多块请求仍需已经落盘的 chunk 才能读回；完成标记帮助避免将只收一半的写入当作完整文档。`BatchedIndexer::run` 重启时恢复 `req_res_map` 并重构已有队列，重置处理进度，跳过先前可能导致崩溃的位置。恢复是保证可重放任务有计划，而不是说被跳过的写已经应用，或所有更新具有恰好一次的效果。这也是幂等设计不能绑在队列哈希上、而应看业务效果和实际接口的原因。

## 关键取舍

- **持久化请求片段再按队列调度，让 Raft 应用线程不必等待字段索引。** 同一个集合的请求分到一个 worker，创建和后续修改保持同一队列顺序，跨集合可并行。代价是保留 chunk、未完文档游标和回放恢复机制；真正批量字段执行仍能多路并行，且有部分失败。
- **遇到会引发崩溃的 skip 记录，换可用性。** 跳过当前有问题的提交可能让服务重建，不保证被跳过的写成功或业务状态忠实。响应、业务数据、索引与复制日志的进度不一起走到同一点，应保留实际失败和恢复记录，而不是以索引计数绑定成功重试。
- **索引结构按字段职责分开，换支持有针对的查询。** 文本、分面、中缀、有序数字和地理项各承担自己的职责，避免用通用扫描处理任意类型。增加维护结构也提高了写入和清理一致性成本。强转策略带来的问题不是多写一个树，而是最终保存的字段值、排序和过滤含义已经改变。

## 边界与常见误解

- **“批处理排队就走一个普通单线程导入器；或者队列内部 juice 计数为成功就能用来判断提交完成。”** 真实类名是 `BatchedIndexer`，按集合散列分线程，各字段仍由具体索引函数分派，统计数字、Raft 进度和可检索条目是不同观测，不能互换。
- **“持久化一个请求 chunk 等于所有文档已落库、所有处理结果已经可查。”** Chunk 可回放才能支撑 resumed worker，字段索引、业务存储和 HTTP 响应仍可能尚未完成。坏记录会跨阶段失败；更新还可以先移除旧贡献。重放应基于业务身份对实际状态复查，而不是以为重投天然幂等。
- **“skip 只是避免系统某条警告，恢复后可当写已成功；或者暂停快照就是全量复制当前内存。”** 跳过可改变实际业务可见结果，须承认省略了哪些应用。跳过行为已有代码证据，但还需同跳过记录、回复和可读索引核对；不是每次应用完成后自动保证原始写已全部执行。
- **“数组字段只添加一个贡献，或者 `DROP/INDEX` 对一切类型都保留或丢同样的值。”** 数值、字符串及位置数组逐项有不同路径，地理另成索引；`DROP`、强转与拒绝的效果取决于类型、可选、标量或数组以及是否必须字段。业务字段被丢或转成另一种形态后，原值不等于已经保存成功，批量返回也要依赖真实结果。

## 源码落点

- `src/batched_indexer.cpp`、`include/batched_indexer.h`：`BatchedIndexer::enqueue`、`run` 的分片和块读回、`populate_skip_index`、持久标量、`serialize_state/load_state`、`$RL_` 与 `$XP`。
- `src/raft_server.cpp` 的 `on_apply`、`save_snapshot` 等：应用请求至批队列与暂停、切片检查点；`src/collection_manager.cpp`：`BATCHED_INDEXER_STATE_KEY` 管理状态恢复。
- `src/index.cpp`：`validate_and_preprocess`、`batch_memory_index`、`index_field_in_memory`、移除旧贡献及类型分派；`include/index.h`：`index_record`、`index_operation_t`、`DIRTY_VALUES`。
- `include/field.h`：字段类型、可排序、分面与索引性质。

## 参考

- [Typesense Raft 应用后入队与持久化](https://github.com/typesense/typesense/blob/main/src/batched_indexer.cpp)：`BatchedIndexer` 订阅写入块、按集合散列、打 queue 与恢复。
- [Typesense Raft 应用与暂停快照](https://github.com/typesense/typesense/blob/main/src/raft_server.cpp)：`on_apply` 与 `save_snapshot` 如何接合。
- [Typesense 批量字段校验与索引](https://github.com/typesense/typesense/blob/main/src/index.cpp)：批量字段任务、移除旧值与部分失败。

## 与主核 / AI 的关系

模型检索若靠刚导入的文档，应沿着持久可重放请求、实际查询就绪和模型输入版本分别判断。批处理中的局部失败或跳过的含崩溃日志意味着某个请求不一定已按业务期待执行；模型生成不能由 `queued_writes` 或默认值推断新内容可靠进入索引。重试或补充资料需要以具体文档与查询版本，而非从队列暂时非空推断后端未完成。

