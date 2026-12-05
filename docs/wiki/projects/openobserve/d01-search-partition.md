---
project: openobserve
feature: search-partition
title: 搜索分区与结果早出
page_type: feature
schema_version: 1
refs:
  - path: src/search_service/src/partition/mod.rs
    symbols: [generate_partitions]
  - path: src/search_service/src/partition/settings.rs
    symbols: [calculate_partition_settings, PartitionSettings]
  - path: src/search_service/src/partition/regular_partition.rs
    symbols: [generate_partitions_with_mini_partition, create_mini_partition]
  - path: src/search_service/src/partition/histogram.rs
    symbols: [generate_partitions_aligned_with_histogram_interval]
---
## 一句话职责

这条机制负责把一个查询的时间范围 `[start_time, end_time]` 切成**一串有序的子区间**，让每个子区间可以被独立、并行地执行，而且（在合适的查询形态下）先完成的区间可以先返回给用户。它不负责单个分区内部怎么扫文件（那是 `c01`/`c02`），也不负责把多个分区结果合并成最终响应（那是 streaming/cache 层）。它要回答的问题是：**这次查询切几片、每片多宽、切片的边界要不要对齐直方图的桶、以及从哪一头开始切。**

## 机制是什么

分区由三层信息决定：SQL 的形状、配置的时间刻度、以及查询是否支持「按时间切开再拼」。

**一、SQL 上下文 `PartitionSqlContext`。** 它的文档注释：`SQL-derived context for a search partition request. Parses the request SQL once and pre-computes all query-characteristic flags needed by the partitioning logic.` 字段把「切不切」的判据摆得很直白：`sql`（解析后的 SQL）、`ts_column`（时间列名，供排序用）、`agg_cache_fields`（能命中聚合缓存时给出缓存点的 GROUP BY）、`time_splittable_output`（**最终输出能不能被时间切开再拼接**）、`use_single_partition`（要不要退化成单分区）、`is_histogram_eligible`（能不能按直方图对齐）、`sql_order_by`（`OrderBy::Asc` / `Desc`）。

`PartitionSqlContext::new` 先 `Sql::new(&query, org_id, stream_type, None)` 解析一次，再算四个标志：`is_explain`、`ts_column = get_ts_col_order_by(...)`、`time_splittable = is_time_splittable(&req.sql).unwrap_or(false)`、`agg_cache_fields = agg_cache_group_by_fields(...)`，还有 `apply_over_hits`（判断 `query_fn` 里的函数是否是 `RESULT_ARRAY` 且非空）。最后一段注释把 `time_splittable_output` 的推导说透了：`Agg cache slices merge state; any other split concatenates final rows, which only time-ordered rows and histograms cut on their bucket grid survive.` —— **只有「结果按时间有序」或「直方图落在桶网格上」两种形态，切开再拼才等价于不切**。

**二、片数与步长 `calculate_partition_settings`。** 它返回 `PartitionSettings { min_step, step }` 两个微秒值。片数先按 `part_num = max(1, total_secs / query_partition_by_secs)` 算，除不尽就 `+1`，再用 `query_partition_max_num.max(1)` 封顶。`min_step` 默认 1 秒；若查询是复杂查询且有时间列，`min_step *= histogram_interval`（没有显式 interval 就用 `generate_histogram_interval((start, end))` 推一个，转换失败退化成 10 秒）。`step = (end - start) / part_num`，然后**两次对齐**：`step < min_step` 时抬到 `min_step`；`step % min_step > 0` 时向下取整到 `min_step` 的整数倍（注释举了例子：`min_step = 5 分钟、step = 17 分钟 → step = 15 分钟`）。最后若 `!skip_max_query_range && max_query_range > 0 && step > max_query_range`，把 `step` 压到 `max_query_range` 并对齐 `min_step`——**单次查询的时间跨度上限会反过来压小分区步长**，这是个容易被忽略的相互作用。

**三、切分算法有两套，按「有没有直方图」分派。** `generate_partitions(ctx, partition_settings)` 的判据只有三条：

- `ctx.sql.histogram_interval.is_some()`：若 `histogram_offset` 也是 `Some`，走 `generate_partitions_aligned_with_histogram_interval`；否则**整段一个分区**（注释：`Histograms with different offsets have no common bucket grid to split on`）；
- `ctx.sql.is_complex`：整段一个分区；
- 否则走 `generate_partitions_with_mini_partition`。

**四、「迷你分区」是让首屏更快的那一刀。** `generate_partitions_with_mini_partition(start, end, step, order_by, mini_partition_duration_secs)` 先算 `mini_partition_size = min(mini_partition_duration_secs * 1_000_000, step)`，再 `create_mini_partition(...)` 造一块「贴着用户视角那一端」的小分区：`Desc` 时是 `[max(end - mini, start), end]`，`Asc` 时是 `[start, min(start + mini, end)]`。若 `mini_partition_size >= duration` 就返回 `None`（整段还没迷你块大，没必要），退回普通切分。拿到迷你块之后，剩下的部分按 `step` 走 `generate_regular_partitions`：`Desc` 从 `end` 往前走、`Asc` 从 `start` 往后走。最后若结果为空就塞一个 `[start, end]`——**任何路径都不能返回空 vec**。

`regular_partition.rs` 的测试把这个行为钉死了：30 分钟窗口、10 分钟 step、60 秒迷你块、`Desc` 时输出 `[[1740,1800], [1140,1740], [540,1140], [0,540]]`——**迷你块在最前（最新的一分钟），后面才是 10 分钟的大块，最后一块被 `start_time` 截断成 9 分钟**。

## 怎么实现的

**分区的执行顺序与切分顺序是同一件事。** 三种切分函数都返回 `Vec<[i64; 2]>`，元素顺序就是建议的执行顺序：`Desc` 查询先拿到最新的块，`Asc` 查询先拿到最老的块。`generate_histogram_aligned_partitions` 里最后两步是 `partitions.sort_by(|a, b| b[0].cmp(&a[0]))`（按起点降序）再 `if order_by == OrderBy::Asc { partitions.reverse() }`——**先统一按降序排，再按需整体反转**，这样两套顺序的代码路径只有一处差异。

**直方图对齐要处理首尾两个不完整的桶。** `generate_histogram_aligned_partitions` 先看 `end_time`：`histogram_bucket_offset(end_time + tz_offset, min_step)` 算出「末尾这个桶已经走了多少」，若大于 0 且 `duration > min_step`，就把 `[end - offset, end]` 单独切出来、`new_end` 前移到桶边界。再对 `start_time` 做同样处理，切出 `[start, start + min_step - offset]`、`new_start` 后移到边界。之后中间段按 `step` 从 `new_end` 往回切到 `new_start`。**这样每个分区边界都落在直方图的桶边界上**，切出来的直方图结果可以直接相加，不需要跨分区合并桶。

**时区偏移是显式参数。** `tz_offset` 参与桶边界计算（`end_time + tz_offset`），因为直方图桶是「用户本地时间的整点/整分」，不是 UTC 的。这也是为什么 `histogram_offset` 缺失时干脆不切：**偏移不明的直方图无法确定桶网格**。

**`is_ranked_by_non_ts_column` 是个否决项。** `PartitionSqlContext::new` 里 `time_splittable_output` 的五个与条件是 `rows_or_aligned_buckets && time_splittable && ts_column.is_some() && !apply_over_hits && !is_ranked_by_non_ts`。其中 `is_ranked_by_non_ts` 判断「排序主键不是时间列」——比如 `ORDER BY duration DESC`，这时**切片的局部 Top-N 拼不出全局 Top-N**，所以必须放弃切片。这是整条机制里最容易被忽略但最致命的一条：**切开等价于合并，只在「时间有序」或「可加聚合」这两种代数结构上成立。**

**`use_single_partition` 是显式的退化开关。** 判据是 `is_explain || (agg_cache_fields.is_none() && !time_splittable_output)`——即「不能命中聚合缓存、又不能按时间拼接」时，切了也没用（拼不回来），干脆一个分区。`is_explain` 单独列出，因为 `EXPLAIN` 的输出是计划文本不是数据，切分毫无意义。

**`generate_partitions` 的三个分支刻意保持极简。** 它只读四个字段（`time_range`、`histogram_interval`、`histogram_offset`、`is_complex`）、两个设置（`step`、`min_step`）、一个配置（`search_mini_partition_duration_secs`）。**没有「根据文件数量自适应」这类逻辑**——分区是纯时间维度的切分，文件层面的并行交给 `TableBuilder::split_files`（见 `c01`）。两者的分工是：`generate_partitions` 决定「查哪些时间段」，`split_files` 决定「一段时间内怎么并行读文件」。

**迷你分区的目的是首屏延迟而不是总吞吐。** 60 秒的迷你块在 30 分钟窗口里只占 3.3% 的数据量，但它能让 `ORDER BY _timestamp DESC LIMIT 100` 这类查询在几十毫秒内返回第一批结果。源码测试的期望值把这个意图写得很清楚：迷你块**排在最前面**。这也是为什么 `create_mini_partition` 要按 `order_by` 决定贴哪一端——**贴用户正在看的那一端才有意义**。

**空结果兜底是每个切分函数的最后一步。** `generate_partitions_with_mini_partition` 与 `generate_partitions_aligned_with_histogram_interval` 都有 `if partitions.is_empty() { partitions.push([start_time, end_time]); }`。这条兜底很重要：一个空分区列表会让上层「没有任何任务可派发」，进而返回空结果——**那会是比慢更严重的错误**。

## 关键取舍

**源码事实：** `calculate_partition_settings` 的 `part_num = max(1, total_secs / query_partition_by_secs)` 向上取整、再用 `query_partition_max_num` 封顶；`step` 会被 `min_step` 抬升并向下取整到整数倍；`max_query_range > 0 && step > max_query_range` 时反向压小 `step`；`generate_partitions` 在 `histogram_interval.is_some() && histogram_offset.is_none()` 时返回整段一个分区；`mini_partition_size = min(mini_partition_duration_secs * 1e6, step)`；`time_splittable_output` 需五个条件同时成立；`use_single_partition` 在 `is_explain` 时恒为真；三个切分函数都有「空则整段」兜底。

**架构推论：**
- **分区是「时间切片」，不是「数据切片」。** 它不知道文件在哪、不知道哪个分区数据多，只按时间切。这让分区逻辑可以完全脱离存储层测试（`regular_partition.rs` 与 `histogram.rs` 里的测试都是纯函数测试），代价是切出来的分区可能严重不均衡（比如某些小时没数据）。
- **「切开再拼」的正确性被做成一组显式谓词。** `time_splittable`、`ts_column.is_some()`、`!apply_over_hits`、`!is_ranked_by_non_ts`、`rows_or_aligned_buckets` —— 五个条件各自对应一类「拼不回来」的原因。**这是把分布式查询的正确性条件枚举出来的做法**，比「切了再说、错了再补」可靠得多。
- **迷你分区是「用不均匀换首屏」。** 切分本来可以均匀（`step` 是常量），但均匀意味着第一块也要等满 `step` 的数据扫完。插入一个远离用户那一端的块，让「第一批结果」的等待时间从 O(step) 降到 O(mini)。代价是分区数多一个、且最后一个大块被截短（测试里 540s 而不是 600s）。
- **直方图对齐是「让部分结果可加」的技术前提。** 桶边界不对齐时，两个分区的直方图在交界处会各出一个半个桶，合并时要跨分区合并桶；对齐后每个桶完整落在某个分区里，合并就是简单相加。**这属于「多花一点切分复杂度，换掉一整类合并逻辑」的取舍。**
- **配置里的三个旋钮各自管一件事：`query_partition_by_secs` 管片宽、`query_partition_max_num` 管片数上限、`search_mini_partition_duration_secs` 管首屏粒度。** 它们不互相覆盖（`step` 先由片宽与片数定，再被 `min_step` 与 `max_query_range` 修正），但**修正顺序会影响结果**——`min_step` 的修正发生在 `max_query_range` 之前，所以一个很长的查询范围可能被 `min_step` 抬高 `step` 之后又被 `max_query_range` 压回去，最终 `step` 等于 `max_query_range` 向下取整到 `min_step` 的倍数。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询是**单次执行、无分区**：`query/` 层拿到一个计划就在一个进程里跑完，游标从 B-tree 或 heap 顺序推进，`LIMIT` 是算子内部的提前终止而不是「切小再拼」。所以主核不需要问「切开再拼是否等价」——它从不切。OpenObserve 必须切，因为（a）数据量在对象存储上，（b）要把查询扇出到多个节点与多个分区。这套机制的价值全在「切了还能对」，而它的复杂度也全在那些 `!is_ranked_by_non_ts` 之类的否决条件上。**主核的简单是「不切」换来的，OpenObserve 的能力是「切」换来的，两者的正确性论证成本差了一个量级。**

## 源码落点

- `src/search_service/src/partition/mod.rs` —— `generate_partitions` 的三分支分派与「直方图无 offset 则整段」的注释、`search_mini_partition_duration_secs` 的读取。
- `src/search_service/src/partition/settings.rs` —— `PartitionSettings` 的 `min_step`/`step`、`calculate_partition_settings` 的片数计算与二级封顶、`min_step` 按直方图区间放大、`step` 的两步对齐（抬到 `min_step`、向下取整到 `min_step` 倍数）、`max_query_range` 的反向压制与那段 `base_speed`/`partition_secs` 的日志。
- `src/search_service/src/partition/regular_partition.rs` —— `generate_partitions_with_mini_partition` 的 `mini_partition_size = min(..., step)`、`create_mini_partition` 按 `OrderBy` 贴端、`generate_regular_partitions` 的两个 while 循环、空结果兜底、以及 `test_generate_partitions_with_mini_partition_desc_and_asc` 里 30 分钟窗口的期望输出。
- `src/search_service/src/partition/histogram.rs` —— `generate_partitions_aligned_with_histogram_interval` 的空兜底、`generate_histogram_aligned_partitions` 的 `histogram_bucket_offset` 首尾对齐、`new_end`/`new_start` 的推算法、`sort_by` 降序再按 `OrderBy::Asc` 反转。
- `src/search_service/src/partition/sql_context.rs` —— `PartitionSqlContext` 的七个字段与文档注释、`new` 里的 `is_explain`/`ts_column`/`is_time_splittable`/`agg_cache_group_by_fields`/`apply_over_hits`、`time_splittable_output` 的五个与条件与那段「Agg cache slices merge state」的注释、`use_single_partition` 的判据、`is_ranked_by_non_ts_column`。

未建页但相关：`src/search_service/src/partition/cpu_cores.rs`（并行度与 CPU 核数）、`src/search_service/src/streaming/`（分区结果如何流式拼装）、`src/config/src/utils/sql.rs` 的 `is_time_splittable`/`is_eligible_for_histogram`。

## 参考

- [OpenObserve 官方文档](https://openobserve.ai/docs/)
- [Prometheus 官方文档：查询与范围向量](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [OpenObserve GitHub 仓库](https://github.com/openobserve/openobserve)
- [Apache DataFusion 官网](https://datafusion.apache.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的查询不分区、一次跑完，`LIMIT` 靠算子提前终止；OpenObserve 必须把时间范围切开再拼。对照两者给 agent 五条工程启示：

1. **「切开再拼是否等价」要做成一串可命名谓词，而不是一句口头约定。** `time_splittable`、`ts_column.is_some()`、`!apply_over_hits`、`!is_ranked_by_non_ts`、`rows_or_aligned_buckets` —— 五个条件各自对应一类拼接失败的原因。主核若将来支持并行扫描，第一件事是把这类条件写出来，而不是先并行再补。
2. **局部 Top-N 拼不出全局 Top-N，这是分布式查询的头号陷阱。** `ORDER BY duration DESC LIMIT 10` 切十个分区各取 10 行、合并再取 10 行，结果是错的（可能全来自一个分区）。**除非每个分区取的 N 足够大且能证明**，否则必须放弃切分。agent 写「并行 + 排序 + 限制」的组合时，先确认排序键与切分键的关系。
3. **首屏延迟与总吞吐是两个目标，要用不同的机制。** 迷你分区只为首屏。主核的查询没有这个概念（它不流式返回），但主核若要做「渐进式返回」，同样需要「先扫一小块能代表用户关注端的数据」这种结构，而不是等全量扫完。
4. **边界对齐是「让结果可加」的技术前提。** 直方图桶边界对齐后，分区结果可以直接相加；不对齐就得写跨分区的桶合并。主核的聚合若将来要分片，先问「桶边界能不能都落在分片边界上」——能，就少一类合并代码；不能，就必须显式实现合并。
5. **兜底 `[start, end]` 比优化更重要。** 三个切分函数都以「空则整段」收尾。一个返回空列表的分区函数在调用侧表现为「查询成功但零结果」——**静默错误比报错危险得多**。agent 写任何「切分/分配/派发」逻辑，都必须保证输出非空。
