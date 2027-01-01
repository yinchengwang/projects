---
project: postgres
feature: numeric-type
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/numeric.c
    symbols: [numeric_in, numeric_out, numeric_add, numeric_cmp]
---

# numeric 与 decimal

<figure class="wiki-viz" data-viz="postgres-l03-numeric-type" data-kind="flow-chart" data-title="numeric 与 decimal"></figure>

## 一句话职责


numeric 以变长十进制数字序列表示任意精度数值，并提供受 typmod 约束的解析、舍入、算术与排序语义。

讲 numeric 类型：Numeric 存储形式与 NumericVar 工作形式的字段（weight/sign/dscale/digits）、NBASE 与 DEC_DIGITS、numeric_in/out 对特殊值与显示精度的处理、typmod 的 precision/scale 校验、算术与比较（NaN 的全序）、dscale 的传播规则。

## 先讲个场景

金额、计数、需要「精确十进制」的场合，PostgreSQL 用 `numeric`（`decimal` 是它的同义词）。`SELECT 0.1 + 0.2` 在 `float8` 下是 `0.30000000000000004`，在 `numeric` 下就是精确的 `0.3`。它能存任意精度的数（理论上受内存与 `NUMERIC_MAX_PRECISION` 限制），还可以带精度约束：`numeric(10, 2)` 表示总共 10 位十进制数字、其中 2 位小数。

实现上，`numeric` 是一种 `varlena` 类型，存储形式（`Numeric`）把数字按 4 个十进制位一组（`NBASE = 10000`、`DEC_DIGITS = 4`）存在一个 `NumericDigit` 数组里，加上符号、`weight`（最高位的「组」权重，指示小数点位置）与 `dscale`（显示的小数位数）。内部计算时把 `Numeric` 转成一个工作形式 `NumericVar`（`weight`、`sign`、`dscale`、`digits`、`ndigits`、`maxdigits`）：可扩展、方便对齐与进位。运算完成后 `make_result` 打包回 `Numeric`。

这套机制要仔细处理几件事：**精度与标度**（`typmod` 编码了 precision 与 scale；写入时要先按 scale 舍入，再判断整数位数是否超过 precision）、**显示小数位**（`dscale` 决定输出是 `1.000` 还是 `1`）、**特殊值**（`NaN`、`+Infinity`、`-Infinity`；`NaN` 与任何非 NaN 比较时排在后面且与自身相等，这是为了 btree 排序有一个全序，而不是照搬 IEEE 浮点语义）、以及**每个运算的 dscale 传播规则**（加减取较大、乘取和、除按 rscale）。

## 数据结构长什么样



### `Numeric` 的存储布局

`NumericData`（`Numeric` 是指向它的指针）开头是 varlena 头 `int32 vl_len_`，接着是 `uint16 n_sign_dscale`（把符号 `NUMERIC_SIGN_MASK` 的位与 `dscale`（`NUMERIC_DSCALE_MASK`）打包在一个 16 位里），然后是 `int16 n_weight`（权重），`uint16 n_ndigits`（digit 组数），之后是 `NumericDigit digits[]`（`NumericDigit` 是 `int16`，每个 0 到 `NBASE-1` = 9999）。`weight` 的含义：最高位那组数字的「指数」—— 若最高位是第 `weight` 组（每组对应 10^(4*weight) 到 10^(4*weight+3)），则 `weight = 0` 表示最高位在个位/千位组之间（比如 `1234` 的 digits=[1234], weight=0；`0.1234` 的 weight=-1）。`dscale` 是小数位数（0 到 `NUMERIC_DSCALE_MAX`）。`NumericVar`（工作形式）有相同的语义字段，但 `digits` 是 `palloc` 出来的可变数组、带 `maxdigits` 与 `ndigits`，`weight`/`sign`/`dscale` 是 `int`；转换函数 `init_var_from_num` 把 `Numeric` 的字段填进 `NumericVar`（digits 指向原数组，不做拷贝），`make_result` 分配新的 `Numeric`。`zero_var` 把一个 `NumericVar` 置零。

### `typmod` 的编码与 `apply_typmod`

`numeric(p, s)` 的 `typmod` 由 `make_numeric_typmod(precision, scale)` 生成：`((precision << 16) | (scale & 0x7ff)) + VARHDRSZ`（scale 可负数，用 11 位有符号编码：`NUMERIC_TYPMOD_SCALE_MASK` 之类）；`typmod = -1` 表示无约束（没有 `(p, s)` 的 `numeric`）。`apply_typmod(v, typmod, ...)`：`round_var(v, scale)` 先把值舍入到 `scale` 位小数（四舍五入），然后算整数位数：`(weight + 1) * DEC_DIGITS` 是「最高位组之前的位数 + 最高组内的 4 位」的一个上界；若它超过 `precision - scale`，还要逐个检查最高位的十进制前导零（`digits[0]` 可能是 `1` 而不是 `1000`，要扣掉它前面的零位）得到真实整数位数；最后比较是否超过 `precision - scale`，超过就 `ereport(ERROR, "numeric field overflow")`。这个「先舍入、后判位」的顺序是注释明确的取舍。

### `Numeric` 与 `NumericVar` 的字段对照

`Numeric`（在内存里是 `NumericData`）的字段：`vl_len_`（varlena 头）、`n_sign_dscale`（一个 `uint16`：符号位 + dscale）、`n_weight`（`int16`）、`n_ndigits`（`uint16`）、`n_data[FLEXIBLE_ARRAY_MEMBER]`（`NumericDigit` 数组）。`NumericVar` 的字段：`weight`（int）、`sign`（int：`NUMERIC_POS`、`NUMERIC_NEG`、`NUMERIC_NAN`、`NUMERIC_PINF`、`NUMERIC_NINF`）、`dscale`（int）、`digits`（`NumericDigit *`）、`ndigits`（int）、`maxdigits`（int，已分配的容量）。`NumericDigit` 在 64 位平台上通常是 `int16`（`NBASE = 10000`，能装 0..9999）。几个常量：`DEC_DIGITS = 4`（每位组 4 个十进制位）、`NUMERIC_MAX_PRECISION = 1000`、`NUMERIC_MIN_SIG_DIGITS = 16`、`NUMERIC_DSCALE_MAX = NUMERIC_MAX_PRECISION * 2` 之类。重要不变量：`digits[0] != 0`（除非为零值，此时 `ndigits = 0`）、每个 digit 在 `[0, NBASE)` 内、`weight` 与 `ndigits` 满足「最高位所在组」。

### `NumericVar` 的 `weight` 与数位示例

以 `12345.678` 为例（`NBASE = 10000`、`DEC_DIGITS = 4`）：整数部分 12345 分成两组高的 `1`（万位）与低的 `2345`；小数部分 678 右补零成 `6780`。按最高组权重：`digits = [1, 2345, 6780]`？ 实际上「12345.678」的整数有 5 位，最高组（万位）的权重是 1（因为 `10^(4*1) = 10000`），所以 `weight = 1`、`digits = [1, 2345, 6780]`、`ndigits = 3`、`dscale = 3`。再看 `0.001`：digits = `[10]`？ 不 —— `0.001` 的 dscale 是 3，其小数位按每 4 位一组从 weight = -1 开始：`0.0010` 对应 `digits = [10]`（组内值是 0010 = 10）、`weight = -1`。这说明 `digits` 里的数是以「组」为单位，`weight` 决定第一组对应的数量级（`10^(4*weight)`），而组内是普通的十进制位。`dscale` 与 `ndigits` 不必对应：`1.000` 的 dscale 为 3，而 `digits = [1]`、`weight = 0`、`ndigits = 1`（尾随零不是存储的 digit，是 dscale 表达的）。

### `typmod` 的位布局与几个边界值

`make_numeric_typmod(precision, scale)` 生成的 `typmod` 是一个 `int32`：低 11 位（`NUMERIC_TYPMOD_SCALE_MASK` 之类）存 `scale`（可正可负，负数表示「没有小数，且靠左的零要舍入」这类场景，PostgreSQL 15 起允许 `numeric(p, -s)`），高 16 位存 `precision`，再加上 `VARHDRSZ`（因为历史原因，typmod 要偏移掉 varlena 头）。`numeric(10, 2)` 的 typmod 是 `((10 << 16) | 2) + 4`。几个常量：`NUMERIC_MAX_PRECISION = 1000`（precision 上限）、`NUMERIC_MAX_DISPLAY_SCALE = NUMERIC_MAX_PRECISION`、`NUMERIC_MIN_DISPLAY_SCALE = 0`、`NUMERIC_MIN_SIG_DIGITS = 16`（最小有效数字，用于除法选精度）。`make_numeric_typmod` 里会对 `precision`/`scale` 的范围做断言或校验（`numeric(p,s)` 的 DDL 里 `numerictypmodin` 检查 `s <= p` 等）。

### `NumericVar.sign` 与特殊值的字段

`NumericVar.sign` 取 `NUMERIC_POS`（1）、`NUMERIC_NEG`、`NUMERIC_NAN`、`NUMERIC_PINF`、`NUMERIC_NINF`；`Numeric` 存储里 `n_sign_dscale` 的高位也把这些符号编码进去。特殊值 `NaN` 在 `Numeric` 里的 `n_weight`、`n_ndigits` 等无意义，只靠 `sign` 判别；`NumericVar` 也不需要 `digits`。所有算术入口（`numeric_add`、`numeric_mul`、`numeric_div`、`numeric_cmp` 等）在进入真正的数值计算前都先 `if (NUMERIC_IS_SPECIAL(a) || NUMERIC_IS_SPECIAL(b))` 走专门的 `numeric_special_*` 处理（如 `numeric_add_opt_error` 里对特殊值的组合表）。

## 机制是什么



`Numeric` 是 varlena 值，其内容承载符号、display scale、weight 与以 `NBASE` 为基的数字序列；内部运算统一转为 `NumericVar`（`weight`、`sign`、`dscale`、`digits`、`ndigits`）以便对齐位数与进位。精度和标度通过 typmod 传入，超出 precision 时按规则报错，scale 决定显示与舍入的小数位。

numeric 负责数值本身的十进制语义与显示精度，不负责类型目录登记、文本缓冲区管理之外的 I/O 分派，也不处理 SQL 表达式的类型推导。`NaN`、`±Infinity` 作为特殊值参与比较与算术：`cmp_numerics` 明确把 NaN 排在所有非 NaN 之后、NaN 与 NaN 相等，这是为得到一致排序所做的取舍，而非 IEEE 浮点语义的照搬。

`numeric` 用「十进制基 + 分组」的方式精确表示任意精度的十进制数：数字按 `NBASE = 10000`（4 位一组）存在 `NumericDigit` 数组里，`weight` 表示最高组的小数点位置，`dscale` 表示显示的小数位数，`sign` 表示符号。存储形式 `Numeric`（varlena）紧凑、只读；计算时转成 `NumericVar`（可变的 `digits` 数组 + `maxdigits`），在它上面做对齐、进位、借位、乘法、长除，完成后再 `make_result` 打包回 `Numeric`。`typmod` 把 `(precision, scale)` 编码成一个整数（高 16 位 precision、低 11 位 scale，加 `VARHDRSZ`），`apply_typmod` 先按 scale 舍入、再按 real 的整数位数判断是否超过 precision，超过报 `numeric field overflow`。算术上「每个运算自己决定结果的 dscale」（加减取 max、乘取和、除按 rscale），特殊值 `NaN`/`±Infinity` 按「使排序成为全序」的方式参与比较与运算。

`numeric` 的「精确」来自两点：其一，数值以十进制为基（`NBASE = 10000`）按组存储，不存在二进制无法表示 0.1 的问题；其二，**显示精度（dscale）是值的一部分** —— `1.000` 与 `1` 在数值上相等，但 dscale 分别是 3 与 0，输出文本不同，并且运算结果的 dscale 由运算规则决定（加减取 max、乘取和、除按 rscale）。`typmod` 则是另一层：`numeric(p, s)` 在写入与运算结果上强制「总位数不超过 p、小数位舍入到 s」，`apply_typmod` 先 `round_var` 到 s 位、再计算整数位数（必要时扣掉最高组里的前导零）与 `p - s` 比较，超过即 `numeric field overflow`。特殊值 `NaN`、`±Infinity` 处理成：运算时 NaN 传染、`Inf + (-Inf) = NaN`；比较时得到全序 `-Inf < 有限 < +Inf < NaN` 且 `NaN = NaN`，这样 btree 排序与索引才能工作。

## 怎么实现的



1. `numeric_in` 先跳过前导空白、解析正负号；若符号后不是数字或小数点，则按 `NaN` / `Infinity` / `inf` 识别特殊值，并检查尾随内容只有空白。普通数值则交内部字符串转换构造 `NumericVar`，再依 typmod 舍入与校验。
2. typmod 由 `make_numeric_typmod` 打包：高 16 位存 precision，低 16 位中取 11 位存 scale，并加 `VARHDRSZ`。`apply_typmod` 先用 `round_var` 舍入到目标 scale，再按 `(weight + 1) * DEC_DIGITS` 估算整数位，必要时逐位扣除高位的十进制前导零以判断真实位数，超限则报 numeric field overflow。
3. `numeric_out` 对特殊值直接输出 `NaN`/`Infinity`/`-Infinity`；其余由 `init_var_from_num` 还原 `NumericVar`，`get_str_from_var` 依 weight、dscale 与基数字组装十进制文本，保证显示精度遵循 dscale。
4. `numeric_add` 转调 `numeric_add_safe`：先处理特殊值组合（NaN 传染，Inf 与相反 Inf 得 NaN），再 `init_var_from_num` 拆出两个操作数，由 `add_var` 按符号选择加绝对值或比较绝对值后相减，最后由 `make_result_safe` 打包回 Numeric。
5. `add_var` 内部以 `add_abs`/`sub_abs` 处理对齐与进位借位，并在相等抵消时用 `zero_var` 并把 `dscale` 取两者较大值，避免结果丢失显示精度信息。
6. `numeric_cmp` 直接调用 `cmp_numerics`；后者先按特殊值序给出结果，普通值再走 `cmp_var_common` 比较符号、weight 与数位，从而对任意精度数值给出三值比较。

实现细节：**`make_result`** 把 `NumericVar` 打包成 `Numeric`：strip 掉前导零、算 `ndigits`、按 `NBASE` 把 `digits` 写进 varlena，计算 `n_weight` 与 `n_sign_dscale`；`make_result_opt_error` 在结果超过最大精度时返回 NULL/错误。**`add_var`/`sub_var`**：比较两个 `weight`，若不同则把 weight 较小的一方左移对齐（相当于补前导零组）；若符号相同做 `add_abs`（逐组求和、处理进位），若不同则比较绝对值大小再 `sub_abs`（逐组求差、处理借位）；结果若为零（`ndigits == 0`）用 `zero_var` 并把 `dscale` 设为两者最大值（避免 `1.000 - 1.000` 丢失 dscale）。**`mul_var`** 的 `maxdigits = a->ndigits + b->ndigits + 1`；逐位乘并累加到结果的相应位置（用 `int64` 累加以防溢出），最后统一进位。**`div_var`** 用 long division：先算商的小数点位置（`weight`），逐位「试商」—— 对每一位估计 `(余数高位 * NBASE + 下一位) / divisor 的最高位`，调整后减，直到达到 `rscale`。**`round_var`** 按 `rscale` 截断 `digits` 并对被截断部分判断是否进位（实现是四舍五入：看剩余部分最高位 >= NBASE/2），进位可能沿着 weight 上升（所以它可能改变 `weight`，这也是 `apply_typmod` 必须先舍入再判位的原因）。**`cmp_var_common`**：先比 `sign`，同号则比 `weight`（weight 大的绝对值大），再逐组比较 `digits`。**`numeric_in` 的字符串解析**：`set_var_from_str` 用「按字符扫描、累积到 `NumericDigit` 的 4 位组」的方式，处理正负号、小数点、指数（`1e5` 是允许的输入形式），同时记录整数位数与小数位数（`dscale`）。**特殊值**：`numeric_in` 看到非数字开头时调用 `get_str_from_var` 之外的识别（`lookup_numeric_special` 之类）识别 `NaN`/`Infinity`/`Inf`；`NumericVar.sign` 用 `NUMERIC_NAN`/`NUMERIC_PINF`/`NUMERIC_NINF` 表示，运算函数对它们逐一判断。

实现要点：**`init_var_from_num` / `make_result`** 是存储形式与工作形式之间的桥。`init_var_from_num` 直接把 `Numeric` 的字段拷进 `NumericVar`（`digits` 指向原数组、`maxdigits` 不设）；`make_result` 拷出前导零、计算 `ndigits`、分配 `Numeric`（`VARSIZE` 与头 + digits）、按 `NBASE` 填 digits、设 `n_weight` 与 `n_sign_dscale`。`zero_var(v)` 把 `digits` 清空、`ndigits = 0`、`weight = 0`（但保留 dscale 的设定）。**`add_abs` / `sub_abs`**：按 `weight` 对齐（给 weight 较小的一方在「高位」补 0 组），从低位组向高位组逐组相加/相减并处理进位/借位；结果长度取两者较长者。**`round_var`** 的四舍五入：找到 dscale 对应的「组」与「组内位」，截断后面的 digit 与位，并看被截断的最高位是否 ≥ 5 决定进位；进位时可能使 digits 增长（`weight` 增一）。**`div_var`** 的 `rscale`：结果的 scale 由调用者指定（`numeric_div` 用 `select_div_scale(a, b)` 或按 `dscale` 规则选）；除法按 long division 逐位求商，直到达到 rscale 位（并多看一位判断舍入）。**`numeric_div_trunc`** 则直接截断（不四舍五入）。**`numeric_sqrt`、`numeric_exp`、`numeric_ln`、`numeric_power`** 都是「牛顿迭代/级数」算到指定精度再 `round_var`。**`numeric_cmp`** 用 `cmp_numerics`；其 `cmp_var_common` 先比符号，同号比 weight，再比 digits（高位到低位）。**哈希** `numeric_hash` 按 `n_sign_dscale`、`n_weight`、digits 做哈希（使相等值得相同哈希：`1.0` 与 `1.00` 是否哈希相同？它们 `dscale` 不同 —— numeric 的等值比较（`=`）认为 `1.0 = 1.00` 为真，所以哈希函数必须对 dscale 之后的部分做规范化）。

## 一次操作里数据怎么变



看一次「带 typmod 的写入」：`INSERT INTO t (amount) VALUES (999.995)`，列是 `numeric(5, 2)`。

`numeric_in("999.995", typmod)` 解析：符号正，整数 `999`、小数 `995`，得到 `NumericVar`（digits 为 `[999, 9950]`？—— 按 NBASE 分组，小数点前后：`999.995` → 整数部分 999、小数部分 995（不足 4 位右补零成 9950）→ 若 weight=0 表示最高组在 `10^0..10^3` 范围；`999` 是 3 位，左右合并可表示为 digits=[999, 9950] 或 digits=[9990, 9950] 取决于对齐，取决于具体实现细节）。`round_var(v, 2)` 舍入到 2 位小数：`999.995` → `1000.00`（进位！）。然后检查整数位数：`1000.00` 有 4 位整数，而 `precision - scale = 5 - 2 = 3`，4 > 3 → `numeric field overflow` 报错。若值是 `99.995`：舍入得 `100.00`（3 位整数），`precision - scale = 3` → 恰好通过，存为 `100.00`（dscale = 2，输出 "100.00"）。这个例子说明了「舍入可能在最高位进位，所以必须在舍入之后判断溢出」。

再对比无 typmod 的 `numeric`：`SELECT 1.000` 的 dscale 是 3，`numeric_out` 输出 `1.000`；`SELECT 1.000 + 2.00`：dscale 取 max(3, 2) = 3，结果 `3.000`。如果这两列定义为 `numeric(10, 2)`，`1.000` 在写入时先 `round_var` 到 2 位小数 → `1.00`；加法结果 `3.00`。

前面走了 `0.1 + 0.2` 与带 typmod 的写入；这里换两个更细的场景。

**乘法与 dscale**：`SELECT 1.20 * 3.0`。`1.20` 的 dscale = 2，`3.0` 的 dscale = 1。`numeric_mul` 的结果 dscale = 2 + 1 = 3（乘法的 dscale 取两者之和，因为把两个数的小数位都完全乘出来）。`1.20 * 3.0 = 3.600`（dscale 3）。数值上它等于 3.6，但 `numeric_out` 会输出 "3.600"。若列是 `numeric(10, 2)`，写入结果时 `apply_typmod` 舍入到 2 位小数 → "3.60"。

**除法的 rscale**：`SELECT 1 / 3.0`（注意 `1` 是 int4，「1 / 3.0」里 `1` 被隐式转成 numeric 再除）。`numeric_div` 计算结果的 dscale：源码的规则大致是取「被除数 dscale 与除数 dscale 的差加上一些余量（`NUMERIC_MIN_SIG_DIGITS`）」，保证至少给出 16 位有效数字左右（具体实现里 `select_div_scale` 会保证结果精度），所以 `1 / 3.0` 输出类似 `0.33333333333333333333`（20 位）；`numeric_div_trunc` 则按指定 rscale 截断。这些 dscale 规则是「numeric 除法结果为什么有那么多小数位」的原因。

**特殊值的算术**：`SELECT 'NaN'::numeric + 1` → `NaN`；`SELECT 'Infinity'::numeric + '-Infinity'::numeric` → `NaN`；`SELECT 'Infinity'::numeric - 'Infinity'::numeric` → `NaN`；`SELECT 'NaN'::numeric = 'NaN'::numeric` → true（这是 numeric 的等值比较，不是 IEEE 的 NaN 语义）；`SELECT 'NaN'::numeric > 'Infinity'::numeric` → true（NaN 排最后）。

### 一次 `numeric` 的排序与索引

`CREATE INDEX ON t (amount)` 会为 `numeric` 选 btree 操作类 `numeric_ops`，比较函数是 `numeric_cmp`。`SELECT * FROM t ORDER BY amount` 时，`tuplesort` 拿到 `numeric_cmp` 的 `FmgrInfo`，逐个比较元组里的 `Numeric` 值：`init_var_from_num`（不拷贝）→ `cmp_var_common`（比符号、weight、digits）→ 返回 -1/0/1。若有一行是 `NaN`，它会排在所有 `+Infinity` 之后（`NaN > Infinity`）且多个 `NaN` 视为相等，于是排序稳定可预测、btree 索引可以正确维护。`numeric` 的哈希（用于 hash join / hash aggregate）用 `numeric_hash`，它需保证「`1.0` 与 `1.00` 这两个 `=` 为真的值有相同的哈希」—— 实现上按规范化后的数值计算（去掉尾随零、只看有效数字与 weight），所以 `dscale` 不同不会导致哈希不一致。

### 一次 `numeric` 的聚合

`SELECT avg(amount) FROM t`（`amount` 是 `numeric`）：`avg` 的 `numeric` 版本用 `numeric_avg_accum` 把每个值累加到一个 `NumericAggState`（内部保存 `sumX` 的 `NumericVar`、`N` 计数、`sumX2` 等，用于 avg/stddev/variance），`numeric_avg` 结束时算 `sumX / N` 并设结果的 dscale。注意累加是在 `NumericVar` 上原地完成的（用 `accum_sum_add`），所以不是每来一行就构造新的 `Numeric`，而是聚合结束才 `make_result`。这也是为什么数值需要在 `NumericVar` 与 `Numeric` 之间转换：存储形式不可变，工作形式可反复修改。

## 边界与常见误解


- **误解：`numeric` 是浮点数。** 不是，它是十进制精确数（任意精度），`0.1 + 0.2 = 0.3` 精确成立；`float4`/`float8` 才是二进制浮点。
- **误解：`numeric` 的 `scale` 就是显示位数。** `scale` 是精度约束的一部分（`typmod` 的 `s`）；显示位数由 `dscale` 决定（无 typmod 时由输入的小数位决定）。`1.000` 与 `1.00` 是不同的 `numeric` 值（dscale 不同、文本不同）。
- **误解：`NaN` 与任何值比较都是 false。** 对 `numeric`，`NaN` 与 `NaN` 相等，且大于所有非 `NaN`（包括 `+Infinity`）—— 这是为全序做的取舍，不是 IEEE 语义。
- **误解：`numeric` 没有 `Infinity`。** 较新版本支持 `+Infinity`/`-Infinity`（`NUMERIC_PINF`/`NUMERIC_NINF`）。
- **误解：`numeric` 能表示任意精度而无上限。** 受 `NUMERIC_MAX_PRECISION`（如 1000 位）与可分配内存限制；`typmod` 只有 16 位 precision 编码。
- **误解：`numeric` 的运算总是绝对精确。** 除法与超越函数（`sqrt`、`exp`、`ln`、`power`）要按 `rscale` 舍入，可能引入误差；`numeric_sqrt` 等接受 scale 参数。
- **边界**：本页讲 `numeric` 的表示、I/O、算术、比较与 `typmod` 的处理。聚合函数（`numeric_sum`/`numeric_avg`）、SQL 类型推导、目录登记（`pg_type` 的 numeric 行）都在别的页面。

- **误解：numeric 的 `precision` 是小数位数。** `numeric(p, s)` 里 `p` 是总位数（整数位 + 小数位），`s` 是小数位；能放的整数位是 `p - s`。
- **误解：numeric 的存储里保留了尾随零。** 不：`digits` 会被 strip 掉前导零（`ndigits` 反映实际组数），尾随零只由 `dscale` 表达。所以 `1.000` 的 `digits` 是 `[1]`、`dscale` 是 3。
- **边界**：`numeric` 的聚合实现（`numeric_sum`/`numeric_avg`/`numeric_stddev`）以及并行聚合的 `numeric_combine`、`numeric_serialize`/`deserialize` 在别处（同一文件的不同函数），本页不展开。

## 关键取舍


- **源码事实：**内部以 `NBASE` 为基、`DEC_DIGITS` 位一组存储，`get_str_from_var` 在输出时按 dscale 补零/截断。**架构推论：**以十进制基存储换取精确的十进制舍入与显示，避免二进制浮点表示误差，代价是位运算不能直接复用、算术需处理按组进位。
- **源码事实：**`cmp_numerics` 注释说明把所有 NaN 视为相等且大于任何非 NaN（含 Infinity），理由是保持排序一致。**架构推论：**牺牲与 IEEE 比较规则一致的做法，换取索引与排序可用的全序；若让 NaN 比较结果不可比，btree 排序与哈希分组都会缺少确定的序关系。
- **源码事实：**`numeric_in` 在应用 typmod 前就检查尾随垃圾，注释说明希望语法错误优先于 typmod 语义错误；`apply_typmod` 在舍入之后才判溢出，因为舍入可能抬高 weight。**架构推论：**把校验顺序固定下来，使错误报告可预测且不误判边界值；若先按未舍入值判溢出，会把本可舍入进范围的数误报为溢出。

- **源码事实：内部以 `NBASE` 为基、`DEC_DIGITS` 位一组存储，`get_str_from_var` 在输出时按 dscale 补零/截断。** 架构推论：以十进制基存储换取精确的十进制舍入与显示，避免二进制浮点表示误差，代价是位运算不能直接复用、算术需处理按组进位。
- **源码事实：`cmp_numerics` 注释说明把所有 NaN 视为相等且大于任何非 NaN（含 Infinity），理由是保持排序一致。** 架构推论：牺牲与 IEEE 比较规则一致的做法，换取索引与排序可用的全序；若让 NaN 比较结果不可比，btree 排序与哈希分组都会缺少确定的序关系。
- **源码事实：`numeric_in` 在应用 typmod 前就检查尾随垃圾，注释说明希望语法错误优先于 typmod 语义错误；`apply_typmod` 在舍入之后才判溢出，因为舍入可能抬高 weight。** 架构推论：把校验顺序固定下来，使错误报告可预测且不误判边界值；若先按未舍入值判溢出，会把本可舍入进范围的数误报为溢出。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/numeric.c` | `numeric_in` | 解析符号、特殊值与十进制文本，并按 typmod 校验。 |
| `src/backend/utils/adt/numeric.c` | `numeric_out` | 由内部表示按 dscale 生成十进制显示文本。 |
| `src/backend/utils/adt/numeric.c` | `numeric_add` | 处理特殊值后调用 `add_var` 完成任意精度加法。 |
| `src/backend/utils/adt/numeric.c` | `numeric_cmp` | 通过 `cmp_numerics` 给出含 NaN/Infinity 的全序比较结果。 |

- `src/backend/utils/adt/numeric.c`：`numeric_in`、`numeric_out`、`numeric_send`、`numeric_recv`、`numeric_add`、`numeric_sub`、`numeric_mul`、`numeric_div`、`numeric_mod`、`numeric_abs`、`numeric_sqrt`、`numeric_exp`、`numeric_ln`、`numeric_power`、`numeric_cmp`/`cmp_numerics`、`make_numeric_typmod`、`apply_typmod`、`init_var_from_num`、`make_result`、`add_var`、`sub_var`、`mul_var`、`div_var`、`round_var`、`set_var_from_str`、`get_str_from_var`。
- `src/backend/utils/adt/numeric.c` 的聚合：`numeric_sum`、`numeric_avg`、`numeric_avg_accum`、`numeric_stddev_*` 等（另有 `numeric_support` 用于并行聚合）。
- `src/include/utils/numeric.h`：`Numeric`、`NumericVar`、`NBASE`、`DEC_DIGITS`、`NUMERIC_MAX_PRECISION`、`NUMERIC_DSCALE_MASK` 等。

## 参考

- [PostgreSQL 文档：numeric 类型](https://www.postgresql.org/docs/current/datatype-numeric.html) —— 说明任意精度数值的精度、标度与特殊值语义。
- [PostgreSQL 官方源码：numeric 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/numeric.c) —— 对照十进制基存储、舍入与比较实现。

## 与主核 / AI 的关系


暂无直接对应。主核若需要精确十进制语义，可借鉴“按组十进制存储 + 显式 scale”与 NaN 全序约定；具体基数和 typmod 打包方式需按主核类型系统自行定义。

`numeric` 是一个「用自己的一小套算法实现精确十进制算术」的完整案例：存储形式与工作形式分离（紧凑 vs 可变）、以十进制为基（避免二进制无法精确表示 0.1 的问题）、精度与标度通过 typmod 约束并规定「先舍入后判溢出」、每个运算规定 dscale 的传播、特殊值按「全序」而非 IEEE 处理。对自研内核的启发：若需要精确的十进制算术，不能用二进制浮点加格式化来凑，要么像这里以十进制基分组实现，要么明确声明使用定点的缩放整数；此外「精度检查必须在舍入之后」这类顺序细节、以及「NaN 如何参与排序」这类为索引服务的取舍，都是实现时要事先想清楚的。

