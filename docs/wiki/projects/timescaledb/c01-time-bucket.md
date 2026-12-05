---
project: timescaledb
feature: time-bucket
title: time_bucket 家族与时区对齐
page_type: feature
schema_version: 1
refs:
  - path: src/time_bucket.c
    symbols: [ts_int64_bucket, ts_timestamp_bucket, ts_timestamptz_bucket, ts_timestamptz_timezone_bucket, ts_time_bucket_by_type, ts_time_bucket_by_type_extended, bucket_month, validate_month_bucket, DEFAULT_ORIGIN, TIME_BUCKET_TS, ts_date_bucket, ts_uuid_bucket]
  - path: src/time_bucket.h
    symbols: [ts_time_bucket_by_type, ts_time_bucket_by_type_extended, ts_timestamp_bucket, ts_timestamptz_timezone_bucket]
  - path: src/time_utils.c
    symbols: [ts_time_get_min, ts_time_get_max, ts_time_saturating_add]
---
## 一句话职责

把一个时刻按给定宽度（或整月）对齐到所在时间桶的起点，并正确处理 offset、origin、时区与 DST，同时支持整数时间列和 UUIDv7 列。

## 机制是什么

`time_bucket` 是 TimescaleDB 最被日常使用的函数，也是「看起来简单、边界最多」的一个。它的输入空间由四个正交维度组成：

1. **桶宽的表示**：`INTERVAL` 型（可能带月）或整数型（直接当 int64 周期）。
2. **时间的类型**：`TIMESTAMP`（无时区）、`TIMESTAMPTZ`（有时区）、`DATE`、`INT2/INT4/INT8`、`UUID`。
3. **偏移与原点**：`offset`（把桶整体平移）与 `origin`（桶序列的起点）。两者不能同时给——`ts_time_bucket_by_type_extended` 里有一句 `Assert(offset.isnull == true || origin.isnull == true);`。
4. **是否指定时区**：`time_bucket(INTERVAL, TIMESTAMPTZ, TEXT, ...)` 这一支走「先转本地时间、桶对齐、再转回 UTC」的路。

代码的组织方式是「一族 `TSDLLEXPORT Datum xxx_bucket(PG_FUNCTION_ARGS)` 函数」，每个 SQL 签名对应一个 C 函数，然后由一个分发器按类型选函数指针。

**核心算法只有一个宏 `TIME_BUCKET_TS`。** 它的关键是三行：

```c
TMODULO(shift, result, period);
...
TMODULO(timestamp, result, period);
if ((timestamp) < 0)
    (result) = ((result) * (period)) - (period);
else
    (result) *= (period);
(result) += (shift);
```

`TMODULO` 是「取模且保证余数带除数符号」的宏（区别于 `%` 在 C99 里向零截断）。这里的逻辑是：先把偏移量对周期取模（`shift`），把时间戳减掉 `shift` 归到「原点对齐」的坐标系，再做一次 `TMODULO` 得到商 `result` 与余数；**如果余数为负，说明原时间戳为负且不能整除**，就要再减一个周期——因为 C99 的除法向零截断会把这个桶算到错的一侧。这五行注释写得极其直白：「need to subtract another period if remainder < 0 this only happens if timestamp is negative to begin with and there is a remainder after division. Need to subtract another period since division truncates toward 0 in C99.」

宏里还有两处防护：

- `if ((period) <= 0) ereport(ERROR, ... "period must be greater than 0")`；
- 溢出检查 `if (((shift) > 0 && (timestamp) < DT_NOBEGIN + (shift)) || ((shift) < 0 && (timestamp) > DT_NOEND + (shift)))` 就报 `ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE` / `"timestamp out of range"`。

**原点默认值是个有讲究的选择。** `DEFAULT_ORIGIN` 定义为 `JAN_3_2000`（`2 * USECS_PER_DAY`，即 2000-01-03），注释解释：

> We don't use PG epoch since it starts on a saturday. This makes time-buckets by a week more intuitive and aligns it with date_trunc. Since month bucketing ignores the day component this makes origin for month buckets 2000-01-01.

也就是说，选周一作原点，是为了让「按周分桶」和 `date_trunc('week')` 对齐；而月桶因为忽略日部分，原点自然落到 2000-01-01。

**月桶是独立的一支。** `validate_month_bucket` 只做一件事：`if (interval->day || interval->time)` 就报 `ERRCODE_FEATURE_NOT_SUPPORTED` / `"month intervals cannot have day or time component"`——月桶只能是整月的倍数，不能是 `1 month 3 days`。`bucket_month` 的做法是把日期转成「自原点起的第几个月」：

```c
j2date(date + POSTGRES_EPOCH_JDATE, &year, &month, &day);
int32 timestamp = (year * 12) + month - 1;
```

然后用同一个 `TIME_BUCKET` 宏做整数取模，最后 `date2j(year, month + 1, day) - POSTGRES_EPOCH_JDATE` 转回 `DateADT`，`day` 固定为 1。这段注释说明了设计：「This allows us to treat month bucketing similar to int bucketing. During this process we ignore the day component and therefore only support bucketing by full months.」——**把区间类型的桶化问题归约成整数桶化问题**，是整个函数族最核心的抽象复用。

**时区分支的 DST 处理**是全文件最细致的部分。`ts_timestamptz_timezone_bucket` 的流程是：

1. 若给了 offset，先在 **UTC 空间**里减掉（注释「Apply offset in UTC space to avoid DST issues (issue #7059). If we applied the offset after converting to local time, we could create non-existent times during DST transitions.」）；
2. `timestamptz_zone(tzname, timestamp)` 转到本地 `timestamp`；
3. 用 `ts_timestamp_bucket`（或带 origin 的版本）在本地时间上分桶；
4. `timestamp_zone(tzname, local_ts)` 转回 `TIMESTAMPTZ`；
5. **再修一次**：`while (DatumGetTimestampTz(result) > DatumGetTimestampTz(timestamp)) result -= period;`，注释解释了为什么需要这个循环——DST 回拨时同一个本地时间对应两个 UTC 时刻，PG 的 `timestamp_zone` 选标准时（较晚），于是桶起点可能落在时间戳**之后**，必须回退（issue #9136）；
6. 最后在 UTC 空间里加回 offset。

## 怎么实现的

`ts_time_bucket_by_type` 是唯一的重载分发点，它把参数原样转给 `ts_time_bucket_by_type_extended`，后者做两件事：`ts_internal_to_time_value(timestamp, timestamp_type)` 把内部 int64 还原成真实类型 datum，然后 `switch (timestamp_type)` 选函数指针：

- `INT2OID` / `INT4OID` / `INT8OID` → `ts_int16_bucket` / `ts_int32_bucket` / `ts_int64_bucket`，周期同样用 `ts_internal_to_interval_value` 转；
- `TIMESTAMPOID` → offset 为空走 `ts_timestamp_bucket`（它能处理 origin），否则 `ts_timestamp_offset_bucket`；
- `TIMESTAMPTZOID` → 同理在 `ts_timestamptz_bucket` / `ts_timestamptz_offset_bucket` 之间选；
- `DATEOID` → `ts_date_bucket`；`UUIDOID` → `ts_uuid_bucket`。

注释说明了为何需要这个分发器：「when working with time_buckets stored in our catalog, we may not know ahead of time which bucketing function to use, this function dynamically dispatches to the correct time_bucket_<foo> based on an inputted timestamp_type」。这是连续聚合必需的能力——cagg 的桶函数是目录里的一行配置，必须在运行时才知道用哪个。

`ts_int64_bucket` 是最干净的样本：

```c
int64 period = PG_GETARG_INT64(0);
int64 timestamp = PG_GETARG_INT64(1);
int64 offset = PG_NARGS() > 2 ? PG_GETARG_INT64(2) : 0;
TIME_BUCKET(period, timestamp, offset, PG_INT64_MIN, PG_INT64_MAX, result);
```

注意 `PG_NARGS() > 2` 而不是 `PG_ARGISNULL(2)`——注释在别处解释了原因：`USE NARGS and not IS_NULL to differentiate a NULL argument from a call with 2 parameters`。也就是说「参数个数」和「参数是否为 NULL」是两个不同的事实，不能混用。

`ts_date_bucket` 走的是「转 timestamp → 分桶 → 转回 date」的路，注释直接写「convert to timestamp (NOT tz), bucket, convert back to date」，并用 `Assert(!TIMESTAMP_NOT_FINITE(timestamp))` 守住转换的不变量。它在月桶与非月桶之间分派到 `bucket_month` 与 `TIME_BUCKET_TS`。

**无限值一律短路直返**。`ts_timestamp_bucket` 里 `if (TIMESTAMP_NOT_FINITE(timestamp)) PG_RETURN_TIMESTAMP(timestamp);`，`ts_date_bucket` 里 `if (DATE_NOT_FINITE(date)) PG_RETURN_DATEADT(date);`，`ts_timestamptz_offset_bucket` 里 `if (TIMESTAMP_NOT_FINITE(DatumGetTimestampTz(timestamp))) PG_RETURN_DATUM(timestamp);`。`-infinity` / `infinity` 是合法的时间值，分桶对它们没有意义，返回自身是最合理的语义，也避免了把 `DT_NOBEGIN` 塞进取模运算。

`check_period_is_daily` 是给需要「日粒度」的路径用的守卫：`period < day && period > -day` 报「interval must not have sub-day precision」，`period % day != 0` 报「interval must be a multiple of a day」。

## 关键取舍

**源码事实：** `src/time_bucket.c` 里 `DEFAULT_ORIGIN` 定义为 `(JAN_3_2000)`，解释注释写明「We don't use PG epoch since it starts on a saturday. This makes time-buckets by a week more intuitive and aligns it with date_trunc」；`TIME_BUCKET_TS` 宏用 `TMODULO` 两次，并有一段「division truncates toward 0 in C99」的注释解释为什么余数为负要多减一个周期；`validate_month_bucket` 拒绝 `interval->day || interval->time`；`ts_timestamptz_timezone_bucket` 里有 `while (DatumGetTimestampTz(result) > DatumGetTimestampTz(timestamp))` 的回退循环，注释标注 `issue #9136`，offset 处理的注释标注 `issue #7059`；所有 `*_bucket` 函数体里都有 `TIMESTAMP_NOT_FINITE` 短路。

**架构推论：** 「一函数一 SQL 签名 + 一个按类型分发的 internal API」这套结构，是 PG 扩展函数族的标配。它把「多态」放在了 SQL 层的重载解析里（PG 帮你做），把「动态分发」留给 C 层（cagg 需要）。代价是签名数量爆炸（`time_bucket` 在本仓有十几个重载），收益是每次调用只付一次 `switch`。

**架构推论：** 把「区间桶化」归约成「整数桶化」，是这段代码最大的抽象胜利。月桶、日桶、微秒桶、UUID 时间桶共用同一个取模宏，边界条件（负数、溢出、偏移）只需在一处正确。

**架构推论：** 时区分支的 DST 修补是「承认宿主库的语义不完美」的典型。PG 的 `timestamp_zone` 在 DST 回拨时选较晚的 UTC 解释，这在本语义下会造成「桶起点晚于时间戳」，作者没有去改 PG 的行为（也改不了），而是在结果上做一次单调回退。这个 `while` 循环理论上最多跑两次，代价可忽略。

**架构推论：** `offset` 在 UTC 空间施加（而非本地时间），是为了让偏移不参与 DST 判断。这是「先把不确定的东西固化，再做有歧义的计算」的思路——一旦进了本地时间，就不再有干净的空间去施加固定偏移。

**而有一处主核明显更强：** 桶化与裁剪是同一份代码。。 主核 `engine/db/` 的时序模态没有独立的 `time_bucket` 函数族，但它的分区裁剪 `ts_prune`（`ts_prune_select` / `ts_prune_contains_time`）直接按窗口判断「这个分区是否可能命中」，桶边界与分区边界是同一套算术。TimescaleDB 里 `time_bucket` 是标量函数、chunk 边界是 `dimension_slice`，两者只在 cagg 的 `bucket_function` 处间接对齐——一旦用户自定义 `chunk_time_interval` 不是桶宽的整数倍，桶与 chunk 就会错位，只能靠 `invalidation_expand_to_bucket_boundaries` 这类补偿逻辑兜。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/time_bucket.c` | `TIME_BUCKET_TS` | 全部固定宽度桶化的核心宏（TMODULO 两次 + 溢出保护） |
| `src/time_bucket.c` | `DEFAULT_ORIGIN` | 默认原点 2000-01-03（周一），与 date_trunc 对齐 |
| `src/time_bucket.c` | `validate_month_bucket` | 拒绝「月 + 日/时间」混合区间 |
| `src/time_bucket.c` | `bucket_month` | 把月桶归约成「第几个月」的整数桶 |
| `src/time_bucket.c` | `ts_int64_bucket` | 整数时间列的分桶样本实现 |
| `src/time_bucket.c` | `ts_timestamp_bucket` | 无时区 timestamp 分桶，含 month 分支 |
| `src/time_bucket.c` | `ts_timestamptz_bucket` | 有时区 timestamp 分桶（UTC 语义） |
| `src/time_bucket.c` | `ts_timestamptz_timezone_bucket` | 指定时区分桶，含 DST 回退修补 |
| `src/time_bucket.c` | `ts_date_bucket` | DATE 分桶（转 timestamp 再转回） |
| `src/time_bucket.c` | `ts_uuid_bucket` | UUIDv7 时间部分分桶 |
| `src/time_bucket.c` | `ts_time_bucket_by_type` | 对外统一入口（内部 int64） |
| `src/time_bucket.c` | `ts_time_bucket_by_type_extended` | 按 timestamp_type 动态选函数指针 |
| `src/time_bucket.h` | 上述 `ts_time_bucket_by_type` / `ts_timestamp_bucket` / `ts_timestamptz_timezone_bucket` | 跨模块声明 |
| `src/time_utils.c` | `ts_time_get_min` / `ts_time_get_max` | 各时间类型的有限端点 |
| `src/time_utils.c` | `ts_time_saturating_add` | 饱和加法，避免越界回绕 |

## 参考

- [TimescaleDB 源码：time_bucket.c](https://github.com/timescale/timescaledb/blob/main/src/time_bucket.c)
- [TimescaleDB 源码：time_bucket.h](https://github.com/timescale/timescaledb/blob/main/src/time_bucket.h)
- [TimescaleDB 官方文档：time_bucket](https://docs.timescale.com/api/latest/hyperfunctions/time_bucket/)
- [TimescaleDB 官方文档：time_bucket 与时区](https://docs.timescale.com/api/latest/hyperfunctions/time_bucket/#time-zones)
- [PostgreSQL 文档：日期时间类型与时区](https://www.postgresql.org/docs/current/datatype-datetime.html)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：`time_bucket` 是「正交维度组合爆炸」的教科书案例，也是两类系统成本结构差异最大的地方。**

TimescaleDB 的 `time_bucket` 必须处理 4 个正交维度（桶宽表示 × 时间类型 × offset/origin × 时区），因为它们都来自 PG 已有的类型系统与函数重载机制——用户已经习惯「同一个函数名接受什么类型都行」，扩展若不支持会在 `create_hypertable` 那一步就露馅。于是本仓有十几个重载、十几个 C 函数、一个按 `Oid` 分发的 switch。这是**宿主类型系统的税**。

主核 `engine/db/` 的时序模态只有一种内部时间表示（int64 微秒）和一种分区窗口概念，`ts_prune` 用 `ts_prune_window_of_store` / `ts_prune_contains_time` 做判断，不存在「每种时间类型写一个函数」的问题。代价是主核的时序模态不提供 SQL 层的 `time_bucket`，用户要做时间对齐得自己在 SQL 里写算术——**主核把「类型多态」这件事整个省掉了**。

**第二处差别在「DST 这类现实世界的恶意」。** TimescaleDB 必须正确（issue #7059、#9136 都是 DST 的真实 bug），因为 PG 用户会在带时区的时间列上分桶；主核的时序模态以 UTC 微秒为唯一语义，DST 问题从根上不存在，但也意味着它无法原生支持「按本地日历月分桶」。

**第三处差别在「月桶」的实现路径。** TimescaleDB 把月桶归约成「第几个月」的整数取模（`bucket_month`），是一个漂亮的抽象；主核没有月桶，也就没有这个归约——两边都没有错，只是**支持面宽度决定实现复杂度**。

**第四处差别值得单独说：主核在「桶与分区边界一致性」上更省心。** TimescaleDB 的 `chunk_time_interval` 和 cagg 的 `bucket_width` 是两套独立配置，用户可以设成不整除，于是 `invalidation_expand_to_bucket_boundaries` 必须做「把失效区间扩到桶边界」的补偿；主核的 `ts_seal` 封窗与 TTL 窗口都是分区自身的边界，不存在两套时间语义对齐的问题。

对 agent 工程的启示有五条。其一，**正交维度要数清楚**：4 个维度各 2-3 种取值就是几十个组合，必须靠「归约到统一中间表示」（这里是一切转 int64）而不是逐组合实现。其二，**取模必须用 `TMODULO` 而不是 `%`**：C99 的向零截断在负数上是错的，这段代码的五行注释值得抄进任何时间算术库。其三，**边界值（±infinity）必须显式短路**，否则会掉进取模/溢出的坑。其四，**客观事实（DST）不要试图在库内部修正**，而是在结果上加一次单调性修补循环——`while (result > timestamp) result -= period;` 比改宿主干净得多。其五，**默认原点要选得让人少想一步**：周一起点让「按周分桶」不用额外 offset，这种默认值的价值远超它的实现成本。
