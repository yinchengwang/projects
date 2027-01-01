---
project: postgres
feature: date-time-types
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/timestamp.c
    symbols: [timestamp_in, timestamp_out, timestamptz_in, interval_in]
  - path: src/backend/utils/adt/datetime.c
    symbols: [DecodeDateTime, ParseDateTime]
  - path: src/backend/utils/adt/date.c
    symbols: [date_in, date_out]
---

# 日期时间类型

<figure class="wiki-viz" data-viz="postgres-l04-date-time-types" data-kind="flow-chart" data-title="日期时间类型"></figure>

## 一句话职责


日期时间类型把外部文本解析成内部时间点或时间跨度，并在输出时按 DateStyle 与显示精度还原文本。

讲日期时间类型：DateADT/Timestamp/Interval 的内部表示、ParseDateTime 与 DecodeDateTime 的两层解析、tm2timestamp 与时区归一、typmod 精度、interval 的三段存储与 ISO 回退、DateStyle/TimeZone 对输出文本的影响。

## 先讲个场景

把 `'2024-01-31 12:34:56.789+08'` 存进 `timestamptz` 列，再在另一个时区的会话里读出来，会显示成另一个本地时间，但它是同一个时刻。日期时间类型的难点就在这里：文本是「带时区或不带时区的本地时间」，而内部要存一个确定的时刻（或一个「无时区的本地时间」）。

PostgreSQL 对 `date`、`timestamp`、`timestamptz`、`interval` 使用**同一套文本解析前端**：`ParseDateTime` 先把输入切成字段并标注每个字段是什么（数字、时间、时区名、月份名、特殊词……），`DecodeDateTime` 再按字段类别把它们合成一个 `struct pg_tm`（年月日时分秒等）、秒以下小数（`fsec`）以及可选的时区偏移。之后各类型走各自的转换：`timestamp`/`timestamptz` 用 `tm2timestamp` 变成「自 2000-01-01 起的微秒数」（`timestamptz` 会把时区偏移减掉，从而得到 UTC 时刻）；`date` 用 `DateADT` 直接存「自 2000-01-01 起的天数」；`interval` 用「月、日、微秒」三段分别保存（因为一个月是 28~31 天、一天可能有夏令时切换，不能固定换算）。

输出时反过来：`timestamptz_out` 用 `timestamp2tm` 结合会话的 `TimeZone` 把 UTC 时刻换算回本地时间与偏移，再按 `DateStyle` 的格式编码成文本；`timestamp_out` 不做时区换算。所以「时区」只在输入/输出两端参与，内部存的是绝对时刻。

## 数据结构长什么样



### `Timestamp`、`DateADT`、`Interval` 的字段

`Timestamp` 是 `int64`，单位微秒，基准是 `2000-01-01 00:00:00 UTC`（`POSTGRES_EPOCH_JDATE` 对应）；可取的范围由 `MIN_TIMESTAMP`/`END_TIMESTAMP` 限定，而 `DT_NOBEGIN`（`INT64_MIN`）与 `DT_NOEND`（`INT64_MAX`）两个特殊值表示 `-infinity` 与 `+infinity`（`TIMESTAMP_NOBEGIN`/`TIMESTAMP_NOEND` 判定）。`DateADT` 是 `int32`，单位天，同样以 2000-01-01 为基准；`DATEVAL_NOBEGIN`/`DATEVAL_NOEND` 是无穷。`TimeADT` 是 `int64` 微秒（一天内的时刻，`0` 到 `24*3600*1e6`），`TimeTzADT` 是 `{TimeADT time; int32 zone;}`（时刻加时区偏移秒数）。`Interval` 是 `{TimeOffset time; int32 day; int32 month;}`（`TimeOffset` 是 `int64` 微秒）：`month` 与 `day` 是整数（可以为负），`time` 是微秒。`pg_tm`（`struct pg_tm`）是「拆开的人读形式」：`tm_sec`、`tm_min`、`tm_hour`、`tm_mday`、`tm_mon`（1~12）、`tm_year`（实际年份，不是从 1900 起）、`tm_wday`、`tm_yday`、`tm_isdst`、`tm_gmtoff`、`tm_zone`；`fsec`（`int32`，微秒的小数部分，0..999999）与它一起传。`timestamp_in` 的 `typmod` 由 `timestamp(p)` 的 p 决定（0~6，表示秒的小数位数）。

### `DateTimeErrorExtra` 与 `DateTimeParse` 的字段类别

解析的「字段类型」常量（`datetime.h`）：`DTK_NUMBER`（数字）、`DTK_STRING`（字符串）、`DTK_DATE`（日期）、`DTK_TIME`（时间）、`DTK_TZ`（时区）、`DTK_SPECIAL`（特殊词：`epoch`、`now`、`today`、`tomorrow`、`yesterday`、`infinity`、`-infinity`、`allballs`……）、`DTK_ISODOW`、`DTK_JULIAN` 等。`ParseDateTime` 的输出是「字段数组」`int *field` 与「每个字段的起始位置/长度」，以及字段类型数组；`DecodeDateTime` 的输出是 `pg_tm`、`fsec`、`tzp`（时区偏移指针）、`dtype`（`DTK_DATE` 等）以及 `fmask`（已经出现了哪些字段，用于检测重复/矛盾）。`DecodeInterval` 用 `DTK_TZ` 来区分 `+`/`-` 后面的数字是时区还是时间。

### `pg_tm` 与 `fsec`：解析时的临时结构

`struct pg_tm`（`datatype/timestamp.h`）是「拆开的人读时间」：`tm_sec`（0..60，允许闰秒的 60）、`tm_min`、`tm_hour`（0..23）、`tm_mday`（1..31）、`tm_mon`（1..12，注意不同于 C 的 `struct tm` 的 0..11）、`tm_year`（实际年份，如 2024，不同于 C 的「从 1900 起」）、`tm_wday`（0..6）、`tm_yday`（0..365）、`tm_isdst`（>0 夏令时、0 否、<0 未知）、`tm_gmtoff`（UTC 偏移秒数）、`tm_zone`（时区名）。秒以下的小数不放在 `pg_tm` 里，而是单独的 `int32 fsec`（微秒，0..999999）。`DecodeDateTime` 的输出就是 `pg_tm *tm`、`int32 *fsec`、`int *tzp`（时区偏移，NULL 表示未给）、`int *dtype`（`DTK_DATE`/`DTK_SPECIAL` 等）以及 `DateTimeErrorExtra`（报错时带出细节）。`pg_tm` 只用于解析、格式化、运算的中间步骤，从不作为存储形式。

### 常量与范围：微秒基准与两端特殊值

`USECS_PER_SEC = 1000000`、`USECS_PER_MINUTE = 60 * USECS_PER_SEC`、`USECS_PER_HOUR`、`USECS_PER_DAY = 86400 * USECS_PER_SEC`；`POSTGRES_EPOCH_JDATE = 2451545`（儒略日，对应 2000-01-01）；`DATEVAL_NOBEGIN`/`DATEVAL_NOEND`（`int32` 的两端极值或专门值）、`DT_NOBEGIN`/`DT_NOEND`（`int64` 两端）。`IS_VALID_JULIAN(y, m, d)` 检查年月日是否落在 `DATETIME_MIN_JULIAN`..`DATE_END_JULIAN` 范围；`MIN_TIMESTAMP`/`END_TIMESTAMP` 是 `Timestamp` 的合法范围；`TIMESTAMP_NOT_FINITE(t)` 判定是否为无穷特殊值（`DT_NOBEGIN`/`DT_NOEND`），`DATE_NOT_FINITE(d)` 同理。`interval` 的合法范围由 `interval_in` 里的检查保证（`time`、`day`、`month` 各自的上下界，避免溢出）。这些常量决定了「能表示哪些日期」以及「infinity 怎么被区分」—— 特别地，`infinity` 不是「一个很大的时间戳」，而是一个专门的标志值，所有比较与运算函数都要先判断 `TIMESTAMP_NOT_FINITE`。

### `DateTimeErrorExtra` 与错误码

解析失败时 `DecodeDateTime` 不只返回一个 `DTERR_*` 码，还能通过 `DateTimeErrorExtra *extra` 带出更多线索：`extra->dtee_timezone`（出问题的时区名）、`extra->dtee_abbrev`（歧义的缩写）等。错误码包括 `DTERR_BAD_FORMAT`（格式不对）、`DTERR_FIELD_OVERFLOW`（字段越界，如 2 月 30 日、25 点）、`DTERR_MD_FIELD_OVERFLOW`（月/日歧义引起的越界）、`DTERR_MINUTES_IN_INTERVAL`、`DTERR_SECONDS_IN_INTERVAL`、`DTERR_TZDISP_OVERFLOW`（时区偏移超出 ±15:59）、`DTERR_BAD_TIMEZONE`、`DTERR_BAD_ABBREV` 等。各 `*_in` 函数用 `DateTimeParseError(errcode, str, extra)` 把这些码翻译成 `ereport` 消息（`ERRCODE_DATETIME_VALUE_OUT_OF_RANGE` 或 `ERRCODE_INVALID_DATETIME_FORMAT`），所以同一种输入在 `timestamp_in` 与 `interval_in` 下可能得到不同措辞的错误（前者说「invalid input syntax for type timestamp」，后者说「invalid input syntax for type interval」）。

### `DateStyle`、`IntervalStyle`、`TimeZone`、`timezone_abbreviations`

四个影响文本 I/O 的 GUC：`DateStyle` 是「格式 + 顺序」的组合（如 `ISO, MDY`、`SQL, DMY`、`Postgres, MDY`、`German`），其中「格式」决定输出形状（`2024-01-31`、`01/31/2024`、`31.01.2024`），「顺序」决定输入时对歧义的数字顺序的解释（`MDY` 把 `01/02/2024` 当作 1 月 2 日，`DMY` 当作 2 月 1 日）；`IntervalStyle` 决定 `interval` 的输出风格（`postgres`/`postgres_verbose`/`sql_standard`/`iso_8601`）；`TimeZone` 决定 `timestamptz` 的显示与 `timestamp`↔`timestamptz` 转换；`timezone_abbreviations` 指定时区缩写表（如 `Default`、`Australia`、`India`）。这些 GUC 都只是「文本层」的设置，不改变存储的数值。

## 机制是什么



`date`、`timestamp`、`timestamptz`、`interval` 使用共享的文本解析前端：`ParseDateTime` 把输入切成字段并标注字段类别，`DecodeDateTime` 将这些字段合成为 `struct pg_tm`、秒以下小数与可选时区偏移。timestamp 系列再经 `tm2timestamp` 转换成以儒略日与日内时间为基准的内部整数，date 用 `DateADT` 直接表达日序，interval 用月/日/微秒三段分别保存。

这些函数负责类型的文本 I/O 与 typmod 精度约束，不负责时区数据库规则本身的维护、时间运算语义（如加减、跨时区比较）也不在本文范围。`timestamptz_in` 与 `timestamp_in` 共享解析流程，差别在于是否读取并应用时区；输出时 timestamp 不带时区，而 timestamptz 的显示依赖会话时区与 DateStyle。

日期时间类型共享一个「**文本前端 + 各自内部表示**」的结构。文本前端分两层：`ParseDateTime`（词法：按字符把输入切成字段并给出每个字段的候选类别 —— 数字、时间、日期、时区、字符串、特殊词）与 `DecodeDateTime`（语义：按 `DateStyle` 与字段类别把它们组合成 `pg_tm`、`fsec`、时区偏移，并用 `fmask` 检查缺漏/重复/矛盾）。内部表示：`date` 是自 2000-01-01 起的天数（`int32`），`timestamp`/`timestamptz` 是自 2000-01-01 起的微秒数（`int64`）—— 其中 `timestamptz` 在输入时就把时区偏移应用到时间点上（得到 UTC 微秒）；`interval` 由 `month`、`day`、`time`（微秒）三段组成，因为月与日的长度不固定。`time` 是一天内的微秒数，`timetz` 带一个时区偏移。`typmod`（`timestamp(p)`、`interval(p)`）控制秒的小数位数，由 `AdjustTimestampForTypmod`/`AdjustIntervalForTypmod` 做舍入与范围检查。输出时 `DateStyle` 决定日期文本的排列（ISO/MDY/DMY…），`TimeZone` 决定 `timestamptz` 换算成哪个本地时间。

日期时间机制没有「一个万能类型」：`date` 是日序（无时间）、`time` 是一天内的微秒（无日期）、`timestamp` 是微秒时间戳（无时区）、`timestamptz` 是微秒时间戳（表示 UTC 时刻）、`interval` 是月/日/微秒三段、`timetz` 是时间加偏移。它们共享 `ParseDateTime` 这个「词法切分」前端与 `EncodeDateTime` 这个「文本输出」后端，以及 `date2j`/`j2date` 的儒略日换算、`tm2timestamp`/`timestamp2tm` 的「拆开 ↔ 微秒」互转。每种类型的 `*_in` 是这个公共前端的薄封装：指定是否读时区、用哪种 `DecodeXxx`、转成哪种内部表示、再按 typmod 舍入。`DateStyle` 影响解析与输出的文本排列（`ISO`、`Postgres`、`SQL`、`German`），`TimeZone` 影响 `timestamptz` 的显示与 `timestamp`/`timestamptz` 之间的隐式转换。两端的 `-infinity`/`infinity` 用专门的极值常数表示，运算与比较都要专门判断。

## 怎么实现的



1. `ParseDateTime` 跳过字段间空白，按首字符判断字段类型：数字可能是时间、日期或纯数字；小数点后接数字视为小数秒；字母串可能是月名、星期、特殊词或时区名。它把规范化后的字段指针与类型数组返回，超出字段上限或缓冲区不足即返回格式错误。
2. `DecodeDateTime` 按字段类型逐个消费并累积 `fmask`：识别日期分量、时间分量、时区说明与 `AD/BC`、儒略日、ISO 周日期等前缀形式；已经出现月与日时，后续数字字段可能被当作时区复合字段拆分。缺少必需日期分量、字段重复或矛盾时返回对应的 `DTERR` 错误码。
3. `timestamp_in` / `timestamptz_in` 调用上述两步，`dtype` 为普通日期时用 `tm2timestamp` 转换，`DTK_EPOCH` 取纪元时间，`DTK_LATE`/`DTK_EARLY` 生成无穷边界值。`timestamptz_in` 把解析出的时区偏移传入 `tm2timestamp`，从而把本地时间转为 UTC 时间点。
4. 解析成功后再由 `AdjustTimestampForTypmod` 按类型精度舍入，超出可表示范围时报告越界；`date_in` 只接受日期类别并借助 `IS_VALID_JULIAN` 检查转换范围。
5. `interval_in` 用同一前端切字段，但改由 `DecodeInterval` 解释年月日与时分秒；若该路径报格式错误，则再尝试 `DecodeISO8601Interval` 解析 ISO 8601 形式，最后由 `itmin2interval` 填充分段字段并按 typmod 调整。
6. 输出侧：`date_out` 对有限值把 `DateADT` 经 `j2date` 还原为年月日再 `EncodeDateOnly`；`timestamp_out` 对有限值 `timestamp2tm` 得到 `pg_tm` 与 fsec 后 `EncodeDateTime`，不传时区；无穷值统一走 `EncodeSpecialTimestamp` 等特殊文本路径。

实现要点：**`tm2timestamp`** 把 `pg_tm` 的年月日时转成一个 `Timestamp`：用 `date2j` 把年月日换成儒略日，`j - POSTGRES_EPOCH_JDATE` 得天数，再乘 `USECS_PER_DAY` 加当天的微秒（时、分、秒、`fsec`），最后减去时区偏移（若有 `tzp`）；检查结果在 `MIN_TIMESTAMP`..`END_TIMESTAMP` 内，否则 `ereport` 越界。**`timestamp2tm`** 反向：把 `Timestamp` 的日数与日内微秒拆开，按会话时区（或给定 `tzp`）确定本地偏移（`DetermineTimeZoneOffset`，含夏令时判断），`j2date` 得年月日。**夏令时与模糊时间**：`DetermineTimeZoneOffset` 对「在夏令时切换的重复小时内的本地时间」有规则的取舍（默认取标准时还是夏令时由实现决定），`timestamptz_in` 在输入未给偏移时用会话时区、`tm2timestamp` 做解析 —— 这一点是很多歧义输入报错或取某个偏移的根源。**`DecodeDateTime` 的 `DateStyle` 依赖**：`2024-01-02` 在 ISO 下是 2024 年 1 月 2 日，而在 `MDY` 下「01-02-2024」才是 1 月 2 日 —— 解析器先看格式（`YYYY-MM-DD` 通常被识别为 ISO 形式），否则按 `DateStyle` 的字段顺序；`DecodeDateTime` 返回 `DTERR_BAD_FORMAT`/`DTERR_FIELD_OVERFLOW`/`DTERR_MD_FIELD_OVERFLOW` 等错误码。**`interval_in` 的回退**：先 `ParseDateTime` + `DecodeInterval`，若得到 `DTERR_BAD_FORMAT` 再 `DecodeISO8601Interval`（支持 `P1Y2M3DT4H5M6S`、带符号与小数）；其他错误直接报出。**`itmin2interval`**：把积累的 `TimeOffset`（微秒）与 `day`/`month` 填进 `Interval`。**`AdjustIntervalForTypmod`**：按 `interval(p)` 的精度舍入，并可截断 `day`/`month` 等（`interval(3) year to month` 这类限定字段的类型会截断）。**`time_out`/`timetz_out`**：`EncodeTimeOnly`；`timetz` 的偏移按 `TimeZone` 或给定值输出。

再补充几个实现细节。**`DecodeDateTime` 的字段消费状态机**：它循环 `for (i = 0; i < nf; i++)`，对每个字段按 `dtype[i]` 分派：`DTK_NUMBER` 尝试解析成「年」或「时间」（依据字段长度与是否已有值、是否有冒号在后）、`DTK_DATE`（像 `2024-01-31` 这样已被 `ParseDateTime` 拼成一个整体）、`DTK_TIME`、`DTK_TZ`（时区偏移 `+08` 或名字 `UTC`）、`DTK_STRING`（月名 `Jan`、`January`，用 `DecodeTimezoneName` 试时区，特殊词 `now`/`today`/`epoch` 等）。当一个字段与已填的字段冲突（例如出现两个「年」）或缺少必需分量（只有月没有日）时返回 `DTERR_BAD_FORMAT` 或 `DTERR_FIELD_OVERFLOW` 等错误码，并可由 `DateTimeErrorExtra` 提供更具体的解释。**`ParseDateTime` 的缓冲区**：`buf` 里对每个字段做小写化/规范化（去引号、去冒号），字段多于 `MAXDATEFIELDS` 或缓冲区不足时返回「字段上限/缓冲区溢出」错误。**`timestamptz_in` 的时区确定**：解析得到 `tzp`（输入中明确的偏移/时区名）时用它；否则用会话 `TimeZone`。若输入给了时区名（如 `America/New_York`），`DecodeTimezone` 会用 `pg_tz` 的规则算出那天的实际偏移（包括当天是否夏令时）。**`timestamp2tm` 的 `tzp` 参数**：传 NULL 表示按 UTC（`timestamp_out` 的用法），传 `&tz` 表示按会话时区（`timestamptz_out`）；也可以传一个固定的偏移（`timetz` 的输出）。**`interval` 的比较**：`interval_cmp` 把 month 先按 30 天折算成秒、day 按 24 小时折算成秒，加上 time 再比较（源码注释承认这是一种「近似」，但为了排序/索引的确定性必须如此；`interval` 的 `>` 等比较因此与「加到具体日期上的结果」不一定一致）。**`interval` 的输出**：`EncodeInterval` 按 `IntervalStyle`（`postgres` 输出 `1 mon 2 days 03:04:05`，`iso_8601` 输出 `P1M2DT3H4M5S`，`sql_standard` 输出更接近 SQL 标准的格式）；当有负值时各种风格的处理不同。

## 一次操作里数据怎么变



再走一段过一遍「时间运算」中的典型路径，看内部值怎么变。

**`timestamptz + interval`**：`SELECT '2024-01-31 12:00+08'::timestamptz + '1 month'::interval`。`timestamptz_in` 得 UTC 时刻（2024-01-31 04:00 UTC）。`interval_in` 得 `month = 1, day = 0, time = 0`。执行 `timestamptz_pl_interval`：它先对 UTC 时刻做时区换算（按会话时区），在**本地时间**上加 `month`（月数加到 `tm_mon`、进位到年），再按本地日历调整到有效日期（1 月 31 日 + 1 月 → 2 月 29 日？ 实际实现会 clamp 到目标月的最后一天：2 月 29 日或 28 日），加上 `day` 与 `time`（微秒），再换算回 UTC。因此「1 个月后」的结果取决于当时的月份长度 —— 这正是 `Interval` 分三段存储的意义：如果 `1 个月` 存成 30 天，结果就会是 3 月 1 日而不是 2 月底。

**`date + int`**：`date_pli(date, days)` 直接把 `DateADT`（日数）加上整数天（无时区、无时间），结果仍是 `DateADT`；`date - date` 得 `int32` 天数差。

**`timestamp` 与 `timestamptz` 比较**：`timestamp_cmp` 直接比 `int64` 微秒；`timestamptz_cmp` 同样比 `int64`（因值已归一为 UTC）。两者之间比较时，`timestamp` 会被当作会话时区的本地时间转成 `timestamptz`（隐式转换按 `TimeZone`），所以结果依赖会话时区 —— 这是一个常被忽略的语义。

### `date` 与 `timestamp` 之间

`SELECT '2024-02-30'::date`：`ParseDateTime` 切出三个数字字段，`DecodeDateTime` 识别为年 2024、月 2、日 30，但 `j2date`/`IS_VALID_JULIAN` 或 `DecodeDateTime` 里的日期验证发现 2 月没有 30 日 → 返回 `DTERR_FIELD_OVERFLOW`，`date_in` 据此 `ereport(ERROR, "date/time field value out of range: ...")` 或 `"date ... is out of range"`。若输入 `'2024-02-29'` 合法（2024 是闰年）→ `date2j` 算出日序（`DateADT`）并检查 `IS_VALID_JULIAN`。`date` 与 `timestamp` 之间没有隐式比较的歧义：`date` 与 `timestamp` 比较时 `date` 会被转成那天的 `timestamp`（`date_timestamp` 或 `timestamp_date` 转换函数，`date` → `timestamp` 是把日序乘以 `USECS_PER_DAY` 加上基准日）。`date` 与 `timestamptz` 比较则会按会话时区把 `date` 的**午夜**解释为本地时间再转成 UTC —— 结果依赖于会话的 `TimeZone`。

### `timestamptz` 舍入与 typmod 的边界

`SELECT '2024-01-01 00:00:00.123456'::timestamp(3)`：`AdjustTimestampForTypmod(&result, typmod)` 把微秒部分舍入到 3 位小数（毫秒）。实现是 `TimestampModulo`：`if (typmod >= 0) { round off; }`，对正负时间戳都按「远离零方向」的四舍五入（对负数要小心：`-0.123456` 舍入到毫秒得到 `-0.123`）。`timestamp(0)` 会舍入到整秒。`timestamptz(p)` 同理。`interval(2)` 对 `Interval.time` 部分舍入，`AdjustIntervalForTypmod` 还会按 `Interval` 的字段限定（`year to month`、`day to hour` 这类）截断或调整。若舍入后结果超出 `Timestamp` 的可表示范围（例如 `294276-12-31 23:59:59.999999` 舍入到整秒后超出），会报 `timestamp out of range`。

### `interval` 的解析与输出一圈

`SELECT '1 year 2 months 3 days 04:05:06'::interval`：`ParseDateTime` 切出 `1`、`year`、`2`、`months`、`3`、`days`、`04:05:06`；`DecodeInterval` 识别单位（`year`→`DTK_STRING` 后面的 `year` 单位把前面的数字当作月数乘 12），累计成 `month = 14`、`day = 3`、`time = 4*3600e6 + 5*60e6 + 6*1e6`。`itmin2interval` 把这组数填进 `Interval{time, day, month}`。`interval_out` 调 `EncodeInterval`，在 `IntervalStyle = postgres` 下输出 `"1 year 2 mons 3 days 04:05:06"`（它会按需要合并成 year/mon 或 mon，视数量大小写与单复数形式而定）。在同一会话里 `SET IntervalStyle = iso_8601;` 后再查同一个值，输出变成 `P1Y2M3DT4H5M6S`。这是同一个 `Interval` 结构、不同渲染格式的例子。

再看 ISO 回退：`SELECT 'P1Y2M3DT4H5M6S'::interval`。`ParseDateTime` 把它当成一个字符串字段（不是数字），`DecodeInterval` 返回 `DTERR_BAD_FORMAT`，于是 `interval_in` 尝试 `DecodeISO8601Interval`，它按 ISO 8601 规则解析年 `Y`、月 `M`、日 `D`、时 `H`、分 `M`、秒 `S`，得到同样的 `month=14, day=3, time=...`。注意 ISO 形式里 `M` 在日期部分表示「月」、在时间部分表示「分」，解析器按位置区分。

## 边界与常见误解


- **误解：`timestamp` 与 `timestamptz` 只是显示不同。** 不只是：输入时 `timestamptz` 把「本地时间 + 偏移」换算成 UTC 时刻；`timestamp` 则原样记为无时区的时间（一个「墙上时间」）。两者比较时 `timestamp` 会按会话时区隐式转换。
- **误解：`timestamptz` 存了时区。** 不，它存的是 UTC 微秒数（绝对时刻）；时区只在输入/输出（以及和 `timestamp` 互转时）参与。
- **误解：`interval` 的「1 个月」等于 30 天。** 不。`Interval` 分 `month`/`day`/`time` 三段；`'1 month'` 加到 1 月 31 日会 clamp 到 2 月的最后一天。
- **误解：日期时间解析只支持 ISO 8601。** 不。`ParseDateTime`/`DecodeDateTime` 支持多种格式，受 `DateStyle` 影响；`interval` 另有 ISO 8601 回退（只在旧式解析返回 `DTERR_BAD_FORMAT` 时）。
- **误解：`infinity` 是普通的大数。** 它是专门的特殊值（`DT_NOEND` 等），比所有有限值都大/小，并输出为 `'infinity'`/`'-infinity'`。
- **误解：`DateStyle` 会影响内部存储。** 不，`DateStyle` 只影响文本的输入/输出（以及某些歧义格式的解释）；内部值是固定的微秒/日数。
- **边界**：本页讲日期时间类型的文本 I/O 与内部表示。时区数据库（`pg_timezone_names`、`TimeZone` GUC 的切换规则）的维护、时间运算的各种函数（`date_trunc`、`age`、`extract` 的细节）都在别的页面。

- **误解：`pg_tm` 是存储形式。** 不，它只是解析、格式化与运算的临时结构（且它的 `tm_mon` 是 1~12、`tm_year` 是实际年份，与 C 的 `struct tm` 不同）。
- **边界**：`timetz` 的时区只表示「这个时间点的偏移」，`timetz` 之间的比较按 UTC 归一；`time` 则完全无时区。这一组类型（`time`/`timetz`）常被误用于「时刻」，实际应使用 `timestamp`/`timestamptz`。

## 关键取舍


- **源码事实：**文本解析被拆成 `ParseDateTime`（词法切分与字段分类）与 `DecodeDateTime`（语义合成与校验）两层，date/timestamp/timestamptz/interval 各自复用前端。**架构推论：**以一处共享切分规则保证多类型输入语法一致，代价是各类型需自行解释字段组合；若每类型独立实现词法，格式扩展会出现不一致的接受范围。
- **源码事实：**timestamp 的内部表示是时间点，timestamptz 在输入时即时应用时区偏移；输出时 `timestamp_out` 的 `timestamp2tm` 传 NULL 时区参数。**架构推论：**把时区归一化放在输入边界，使内部比较与存储不受会话时区影响，显示再现则由输出路径决定；若存储本地时间并随时区换算，同一时间点在不同会话中会得到不同的存储值。
- **源码事实：**`interval_in` 在 `DecodeInterval` 返回 `DTERR_BAD_FORMAT` 时才回退尝试 `DecodeISO8601Interval`，其他错误码直接报错。**架构推论：**仅在语法不被传统格式接受时启用 ISO 8601 路径，避免两种语法语义冲突时静默择一，代价是部分歧义输入仍按传统规则解释。

- **源码事实：文本解析被拆成 `ParseDateTime`（词法切分与字段分类）与 `DecodeDateTime`（语义合成与校验）两层，date/timestamp/timestamptz/interval 各自复用前端。** 架构推论：以一处共享切分规则保证多类型输入语法一致，代价是各类型需自行解释字段组合；若每类型独立实现词法，格式扩展会出现不一致的接受范围。
- **源码事实：`timestamptz` 在输入时即时应用时区偏移并归一为 UTC 微秒；`timestamp_out` 的 `timestamp2tm` 传 NULL 时区参数。** 架构推论：把时区归一化放在输入边界，使内部比较与存储不受会话时区影响，显示再现则由输出路径决定；若存储本地时间并随时区换算，同一时间点在不同会话中会得到不同的存储值。
- **源码事实：`interval_in` 在 `DecodeInterval` 返回 `DTERR_BAD_FORMAT` 时才回退尝试 `DecodeISO8601Interval`，其他错误码直接报错。** 架构推论：仅在语法不被传统格式接受时启用 ISO 8601 路径，避免两种语法语义冲突时静默择一，代价是部分歧义输入仍按传统规则解释。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/timestamp.c` | `timestamp_in` | 解析文本、选择 dtype 分支并转换为时间点后应用 typmod。 |
| `src/backend/utils/adt/timestamp.c` | `timestamp_out` | 把内部时间点还原为 `pg_tm` 并按 DateStyle 格式化。 |
| `src/backend/utils/adt/timestamp.c` | `timestamptz_in` | 在共享解析流程中读取时区偏移并归一化为 UTC 时间点。 |
| `src/backend/utils/adt/timestamp.c` | `interval_in` | 解析时间跨度字段，含传统格式与 ISO 8601 回退路径。 |
| `src/backend/utils/adt/datetime.c` | `DecodeDateTime` | 将已分类字段合成为日期时间分量并校验一致性。 |
| `src/backend/utils/adt/datetime.c` | `ParseDateTime` | 切分输入字段并标注类型，供各日期时间输入函数复用。 |
| `src/backend/utils/adt/date.c` | `date_in` | 复用解析前端并限定只接受日期类别，构造 `DateADT`。 |
| `src/backend/utils/adt/date.c` | `date_out` | 由日序还原年月日并按 DateStyle 输出日期文本。 |

- `src/backend/utils/adt/timestamp.c`：`timestamp_in`、`timestamp_out`、`timestamptz_in`、`timestamptz_out`、`timestamp_recv`/`send`、`timestamp_cmp`、`timestamp_pl_interval`、`timestamptz_pl_interval`、`tm2timestamp`、`timestamp2tm`、`AdjustTimestampForTypmod`、`interval_in`、`interval_out`、`DecodeInterval`、`DecodeISO8601Interval`、`itmin2interval`、`AdjustIntervalForTypmod`。
- `src/backend/utils/adt/datetime.c`：`ParseDateTime`、`DecodeDateTime`、`date2j`、`j2date`、`DetermineTimeZoneOffset`、`EncodeDateTime`、`EncodeDateOnly`、`EncodeTimeOnly`、`DecodeTimeOnly`、`DecodeTimezone`。
- `src/backend/utils/adt/date.c`：`date_in`、`date_out`、`date_recv`/`send`、`date_pli`、`date_mi`、`date_cmp`、`EncodeSpecialDate`、`IS_VALID_JULIAN`。
- `src/include/utils/datetime.h`：`DTK_*` 字段类型、`DTERR_*` 错误码、`DateTimeErrorExtra`；`src/include/datatype/timestamp.h`：`Timestamp`、`DateADT`、`Interval`、`pg_tm`、`DT_NOBEGIN`/`DT_NOEND`。

## 参考

- [PostgreSQL 文档：日期时间类型](https://www.postgresql.org/docs/current/datatype-datetime.html) —— 说明 timestamp、timestamptz、date 与 interval 的语义差异。
- [PostgreSQL 官方源码：日期时间解析](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/datetime.c) —— 对照字段切分与日期时间合成规则。

## 与主核 / AI 的关系


暂无直接对应。可借鉴“共享词法前端 + 各类型语义解释”的划分；时区数据库与时区归一化策略需由主核自行引入与验证。

日期时间类型是「表示（绝对时刻 / 日序 / 月日微秒三段）+ 文本前端（词法 + 语义）+ 渲染设置（DateStyle/TimeZone）」的典型分层：内部永远是一个确定的数，文本的多义性由解析器按规则消解，显示的多变由会话 GUC 决定。值得借鉴的几点：其一，`interval` 不能把月和日折算成秒（因为长度不固定），必须分段保存；其二，`timestamptz` 在输入边界就把时区归一为绝对时刻，比较和存储都只看这个数；其三，「解析错误码」细分（缺字段、越界、重复、格式）便于给出准确的错误信息；其四，`DateStyle` 这类会话设置只影响文本 I/O，不影响内部值。对 AI/应用侧，最常见的坑是「`timestamp` 无时区 + 跨时区比较时的隐式转换」以及「`interval` 的月/日按日历而非固定秒数推进」。

