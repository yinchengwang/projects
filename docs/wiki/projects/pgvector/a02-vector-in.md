---
project: pgvector
feature: vector-in
title: vector_in 的文本解析与最短十进制输出
page_type: feature
schema_version: 2
refs:
  - path: src/vector.c
    symbols: [vector_in, vector_out, CheckElement, CheckDim, CheckExpectedDim, AppendFloat]
  - path: src/vector.h
    symbols: [VECTOR_MAX_DIM, DatumGetVector, PG_GETARG_VECTOR_P]
  - path: src/halfvec.c
    symbols: [halfvec_in, halfvec_out, CheckElement]
  - path: src/halfutils.h
    symbols: [Float4ToHalf, float_to_shortest_decimal_buf]
  - path: src/sparsevec.c
    symbols: [sparsevec_in, sparsevec_out, AppendFloat, AppendInt]
  - path: sql/vector.sql
    symbols: [vector_in, vector_out]
---

# vector_in 的文本解析与最短十进制输出

## 先讲个场景

你要把一批商品向量灌进 PostgreSQL。动手之前先写了个小脚本，把模型吐出来的 `numpy.float32` 数组 `str()` 一下拼成 `'[0.123456789, -0.987654321, ...]'`，然后 `INSERT`。跑完 `SELECT` 出来一看，数字变了：`0.123456789` 变成了 `0.12345679`。

第一反应是"精度丢了"。但接着做了一次往返验证：把查出来的字符串再插回去，再查出来，字节完全一致。也就是说，**这条链路已经稳定了**——只是它稳定的那个值，不是你输入的那个十进制字面量。中间的舍入发生在入口，之后不会再漂。

这件事和两件事同时有关，而它们在源码里是两个函数：

**入口是 `vector_in`**。它把一段文本变成一个 `Vector` 值，同时充当整条链路上最密集的校验点：方括号对不对、逗号后面有没有东西、这个数是不是 `NaN`、上溢了没有、尾巴上是不是还挂着垃圾。任何一个不满足就当场 `ereport`，错误消息里连原始字面量一起打出来。

**出口是 `vector_out`**。它把一个 `Vector` 变回文本，用的不是 `printf` 家族的 `%g`，而是 PostgreSQL 从 Ryu 移植过来的 `float_to_shortest_decimal_bufn`——那个"最短且能原样读回"的十进制表示。

这两件事合起来定义了 `vector` 的**文本契约**：`out` 的输出一定能被 `in` 原样读回，`in` 的接受面比 `out` 的输出面宽得多（你可以写 `1e-46`，读回来是 `0`）。这一页要讲的就是这条契约的实现细节，以及它为什么必须在几个地方比 PostgreSQL 内建的 `float4` 更严、又必须在一个地方比它更松。最要紧的一条先放在这里：**`vector_in` 从不相信输入的长度，它只相信自己在栈上那个 16000 元素的定长数组**。

## 一句话职责

`vector_in` 把 `'[a,b,c]'` 形式的文本逐字符推进成一个 `float` 数组，边推进边校验语法、数值范围与有限性，最后一次性搬进 `InitVector` 分配的缓冲；`vector_out` 反过来，用最短往返十进制把每个 `float` 写成文本，长度靠 `float_to_shortest_decimal_bufn` 的返回值累加，缓冲按 `16 * dim + 3` 一次算足。

## 机制是什么

### 它解决什么

三个具体问题：

1. **文本是 `vector` 唯一的人可写入口，校验必须在这里收口**。`INSERT` 语句、`COPY` 的文本格式、`'"' || ... || '"'` 拼出来的动态 SQL、客户端驱动的 `setString`，最终都落到 `vector_in`。二进制入口是另一个函数（`vector_recv`），它拿到的字节已经是 `float4` 了，只剩维数与 `unused` 要查。所以"这个输入能不能信"的全部判断，只有这里能做。
2. **不合法必须当场失败，因为下游没有任何一处会再检查**。距离函数拿到 `Vector *` 之后直接开 SIMD 循环，它假定每个元素都是有限值。这个假定之所以成立，唯一原因就是 `CheckElement` 在入口把 `NaN` 与 `Inf` 挡掉了。一旦有非有限值漏进存储，`l2_distance` 会算出 `NaN`，排序里 `NaN` 的比较行为又会让 KNN 结果凭空少行——这类错误没有报错，只有错的结果。
3. **输出必须能被自己读回，否则备份、逻辑复制、`pg_dump` 都不可靠**。`pg_dump` 导出的是文本；如果 `out` 打印的十进制读回来不是同一个 `float`，一次 dump/restore 就会静默改数据。最短往返表示（shortest round-trip）就是为这个需求存在的：它是所有能读回同一个 `float` 的十进制串里最短的那个，所以既不浪费字节，也不丢位。

### 它不解决什么

四条边界：

- **不做数值规范化**。`vector_in` 不会把 `0.1` 变成什么"更好的"数，`strtof` 给什么就是什么。`1e-46` 下溢成 0 是 IEEE 754 的规则，不是 pgvector 的选择——它只是选择**不把这个当错误**。
- **不做单位换算，也不做正态化**。`l2_normalize` 是独立的函数，`vector_in` 只负责"解析"，不负责"加工"。
- **不解析科学计数法之外的格式**。`[0x1p3]` 这类十六进制浮点会被 `strtof` 接受（C 库行为），但 pgvector 没有对此做任何承诺，也没有测试覆盖；契约面只有普通的十进制与 `e` 指数。
- **不保证跨版本输出完全一致**。最短表示的选取依赖 `STRICTLY_SHORTEST` 这个编译期开关与 `to_chars` 的格式阈值。既然 `out` 的输出总是能被 `in` 读回，格式变化的兼容性损失仅在"字符串逐字比较"这一层——而 `vector` 的相等判断是数值比较，不是字符串比较。

### 上下游是谁

- **上游**：PostgreSQL 的类型输入机制。`CREATE TYPE vector` 声明了 `INPUT = vector_in`，解析器在遇到 `'...'::vector` 或向 `vector` 列插入文本时调用它；`typmod` 作为第三个参数传进来（`vector(3)` 就是 3，`vector` 就是 -1）。
- **下游**：`InitVector(dim)` 与随后那次逐元素拷贝；再往下是行存储、TOAST 与索引。
- **邻居**：`halfvec_in`、`sparsevec_in` 是同一套写法的两个变体——`halfvec_in` 在 `strtof` 之后多一步 `Float4ToHalfUnchecked` 并检查"有限 float 是否被压成 half 的 Inf"；`sparsevec_in` 走 `{1:0.5,3:0.25}/5` 这套"下标加冒号"的语法，还要多一次 `qsort` 排序才敢校验下标。

<figure class="wiki-viz" data-viz="vector-in-branches" data-kind="flow-chart" data-title="vector_in 的十个失败出口：每一条守在哪一处坏形态上"></figure>

## 数据结构长什么样

### 文本语法与内存表示的对照

`vector_in` 面对的输入是一个 C 字符串，`vector_out` 面对的是一块 `8 + 4 * dim` 字节的 varlena。两者的语法层级不一样：

| 文本里的部分 | 对应内存里的什么 | 谁产生 | 谁校验 |
|---|---|---|---|
| 前导空白 | 无 | 调用方 | `vector_isspace` 跳过 |
| `[` | 无 | 调用方 | 首个非空白字符必须是它 |
| 第 i 个数字 | `x[i]`（`float`，4 字节） | `strtof` | `CheckElement`、`errno == ERANGE` |
| 数字之间的 `,` | 无 | 调用方 | 每个元素之后必须是 `,` 或 `]` |
| `]` | 无 | 调用方 | 循环出口 |
| 尾随空白 | 无 | 调用方 | 只允许空白 |
| 数字个数 | `dim`（`int16`） | 循环计数 | `CheckDim` 与 `CheckExpectedDim` |

**表里有三行是"无"**。方括号、逗号、空白在内存表示里完全没有痕迹——它们只是文本的分隔符。这就是为什么 `'[1,2,3]'` 与 `'[ 1 , 2 , 3 ]'` 存进库里是**同一个值**，也是为什么 `vector_out` 的输出里永远是紧凑的 `[1,2,3]`，一个空格都没有。

### 两个常量定了两端的边界

输入端只有一个空间约束，来自 `src/vector.h`：

```c
#define VECTOR_MAX_DIM 16000
```

输出端只有一个长度约束，来自 PostgreSQL 的 `src/include/common/shortest_dec.h`：

```c
#define FLOAT_SHORTEST_DECIMAL_LEN 16
```

16 这个数在头文件里写了两个用例来论证：`-9.99999999e+29` 占 15 字节，`-0.000999999999` 也占 15 字节，各加一个结尾 NUL 就是 16。**这两个用例分别代表科学计数法与定点小数的最坏情况**——前者是尾数 9 位加符号、小数点、`e+`、两位指数；后者是 `0.` 加 9 位有效数字、再加前导零。

注意这个常量的名字里没有"保证"二字。它是"上游 Ryu 实现在当前格式阈值下最长能输出多少"，一旦 `to_chars` 里那句 `exp >= -4 && exp < 6` 的阈值被改动，16 就不再成立。源码在 `to_chars` 那里留了一句注释，明说 `to_chars_f` 的代码与 `FLOAT_SHORTEST_DECIMAL_LEN` 的值都对这两个阈值敏感——**这是一处必须成对维护的耦合**。

### 输出缓冲的三个加数

`vector_out` 的缓冲是按源码注释里那张账算出来的：

```c
/*
 * dim * (FLOAT_SHORTEST_DECIMAL_LEN - 1) bytes for
 * float_to_shortest_decimal_bufn
 *
 * max(dim - 1, 0) bytes for separator
 *
 * 3 bytes for [, ], and \0
 */
buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
```

三个加数逐项看：

- **元素区 `dim * 15`**。注意是 `FLOAT_SHORTEST_DECIMAL_LEN - 1`，那个 `- 1` 减掉的正是常量里包含的结尾 NUL——`bufn` 版本不带 NUL。
- **分隔符 `dim - 1`**。第一个元素前没有逗号。
- **`[`、`]`、`\0` 三个字节**。

最坏情况展平是 `15 * dim + (dim - 1) + 3 = 16 * dim + 2` 字节，而分配的是 `16 * dim + 3`。**永远恰好富余 1 字节**。这个"恰好"不是巧合，是把 `16` 当作 `15 + 1`、再把那个 `1` 当成"每个元素旁边的逗号"来用的算术：`dim` 个元素旁边最多 `dim - 1` 个逗号，所以余 1。

`mul_size` 与 `add_size` 在这里的作用与 `VECTOR_SIZE` 里一样：带溢出检查的乘加。`dim` 上界是 16000，乘 16 是 256000，远不到 `Size` 的边界，所以这里的检查实际不会被触发——但写成检查版本的收益是"改上限时不用回头审这段代码"。

<figure class="wiki-viz" data-viz="vector-out-budget" data-kind="space-scale" data-title="输出缓冲的预算：16 × dim + 3 字节怎么被元素、逗号与三个标点分掉"></figure>

### 三个类型共用同一套输出算术

`halfvec_out` 与 `vector_out` 的缓冲表达式**逐字符相同**：

```c
buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
```

`halfvec` 每个元素只占 2 字节存储，但输出时先 `HalfToFloat4` 转成 `float` 再走最短十进制，所以一个元素最多还是 15 字节文本——两者的输出长度上界与维数上界（都是 16000）完全一致，缓冲公式因此可以照抄。

`sparsevec_out` 就必须自己算：

```c
buf = (char *) palloc(add_size(mul_size(12 + FLOAT_SHORTEST_DECIMAL_LEN, sparsevec->nnz), 15));
```

每个非零元素是"下标 + 冒号 + 值 + 逗号"：下标按 11 字节留（含符号），冒号 1 字节，值上限 15 字节，逗号预算 1 字节，凑成 28 字节；末尾 15 字节留给 `{`、`}`、`/`、`\0` 四个字节加维度数字的 11 字节。**这里换成 `nnz` 而不是 `dim`**——稀疏表示的长度只跟非零个数有关，这正是它省空间的地方在输出路径上的体现。

## 怎么实现的

### 第一步：跳过空白，然后只认一个左方括号

```c
while (vector_isspace(*pt))
	pt++;

if (*pt != '[')
	ereport(ERROR,
			(errcode(ERRCODE_INVALID_TEXT_REPRESENTATION),
			 errmsg("invalid input syntax for type vector: \"%s\"", lit),
			 errdetail("Vector contents must start with \"[\".")));

pt++;

while (vector_isspace(*pt))
	pt++;

if (*pt == ']')
	ereport(ERROR,
			(errcode(ERRCODE_DATA_EXCEPTION),
			 errmsg("vector must have at least 1 dimension")));
```

两个错误出口，SQLSTATE 不同，这不随意：

- 首字符不是 `[`（含空串）报 `ERRCODE_INVALID_TEXT_REPRESENTATION`，并带一句 `errdetail` 说明期望什么。空串 `''` 走的也是这条——因为 `*pt` 是 `'\0'`，它不等于 `[`。
- 左括号之后紧跟 `]`（中间的空白已被跳过）报 `ERRCODE_DATA_EXCEPTION` 的 `vector must have at least 1 dimension`。注意这里**没有** `errdetail`，而且它和 `CheckDim` 里那句一模一样的消息是**两条独立语句**：一条在解析前守"空盒子"，一条在解析后守"零维值"。后一条对 `vector_in` 来说永远不会触发（因为空盒子已被前一条拦下），它的真实用户是 `vector_recv`、`array_to_vector` 与 `subvector`。

`vector_isspace` 在 PostgreSQL 17 之前的版本里是一个自己写的六字符判断：

```c
static inline bool
vector_isspace(char ch)
{
	if (ch == ' ' ||
		ch == '\t' ||
		ch == '\n' ||
		ch == '\r' ||
		ch == '\v' ||
		ch == '\f')
		return true;
	return false;
}
```

17 起直接映射到 `scanner_isspace`。**为什么不用 `isspace`**：`isspace` 的行为依赖当前 locale，而 PostgreSQL 虽然启动时把 `LC_NUMERIC` 设成 C，`LC_CTYPE` 不是——一个把某些高位字节也算成空白的 locale 会让解析结果随环境变化。自己写死六个 ASCII 字符，是为了让"什么算空白"在任何机器上都一样。

### 第二步：循环顶部的维度闸门

解析循环的第一件事不是读数字，是查维度：

```c
for (;;)
{
	float		val;
	char	   *stringEnd;

	if (dim >= VECTOR_MAX_DIM)
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("vector cannot have more than %d dimensions", VECTOR_MAX_DIM)));
```

**这道闸门必须在写 `x[dim]` 之前**。栈上那个数组是 `float x[VECTOR_MAX_DIM]`，正好 16000 个 `float`；`x[16000]` 就是越界写，而它写坏的是当前栈帧之外的返回地址。放在循环顶部而不是 `x[dim++] = val` 之前，意味着"第 16001 个元素"的输入在 `strtof` 之前就被拒——连解析都不做。

这条检查与 `CheckDim` 的分工很明确：循环里这条防**栈溢出**，`CheckDim` 防"从别的路径构造出非法维度"。`CheckDim` 在解析完全成功之后才被调用，那时缓冲区已经是堆上的了，再报错只是浪费一次 `palloc`，不会有安全后果。

### 第三步：strtof，以及 stringEnd 就是新的 pt

```c
	errno = 0;

	/* Use strtof like float4in to avoid a double-rounding problem */
	/* Postgres sets LC_NUMERIC to C on startup */
	val = strtof(pt, &stringEnd);

	if (stringEnd == pt)
		ereport(ERROR, ...);

	...
	CheckElement(val);
	x[dim++] = val;

	pt = stringEnd;

	while (vector_isspace(*pt))
		pt++;

	if (*pt == ',')
		pt++;
	else if (*pt == ']')
	{
		pt++;
		break;
	}
	else
		ereport(ERROR, ...);
}
```

这段是整个解析器的核心，四个细节：

**一是 `strtof` 而不是 `strtod` 再截断**。源码注释写的理由是避免 double-rounding：先把十进制串舍入到 `double`、再舍入到 `float`，可能与直接舍入到 `float` 得到不同的结果。这与 PostgreSQL 内建 `float4in` 的取舍一致。代价是"解析"这一步的精度上限就是 `float`，好处是不会出现"两次舍入之后偏了一个 ULP"这种只在极端输入上出现的偏差。

**二是 `stringEnd == pt` 是唯一的"这不是一个数"判据**。`strtof` 失败时不返回错误码，而是把 `endptr` 设回起点。所以 `[1a]` 里 `1` 之后 `pt` 停在 `a`，跳过空白后既不是 `,` 也不是 `]`，走的是循环末尾那个 `else`；而 `[1,]` 里 `]` 之前那次 `strtof` 的 `endptr` 等于起点，走的是 `stringEnd == pt` 这条。两条出口的 SQLSTATE 一样、消息一样，但**位置不同**：前者说明"分隔符坏了"，后者说明"这个位置该有数但没有"。

**三是 `pt = stringEnd` 而不是 `pt++`**。这一行决定了"一次解析不会吞掉下一个元素"：`strtof` 已经把整个数字（含指数部分，比如 `-1.5e+38`）消费完了，`stringEnd` 指向数字之后第一个字符。如果这里写成按固定步长推进，`1.5e+38` 会被拆成 `1.5` 与随后的 `e+38`，而 `e` 又不是分隔符，于是报"语法错误"——错误消息看着对，但根因完全不同。

**四是 `errno = 0` 每次循环都重置**。`strtof` 通过 `errno` 报告范围错误，而 `errno` 是线程局部但**不自动清零**的全局状态。漏了这一行，前一个元素的上溢会把 `ERANGE` 留给后一个元素；虽然下一条检查还要求 `isinf(val)`，实际危害有限，但这是那种"改了附近代码就会变成真 bug"的脆弱点。

<figure class="wiki-viz" data-viz="vector-in-trace" data-kind="trace-path" data-title="[1.5e+38,-1e-46,3]9 的解析轨迹：pt 每次被改成 stringEnd，尾随垃圾在最后一关被拦"></figure>

### 第四步：ERANGE 只在上溢时报错

```c
	/* Check for range error like float4in */
	if (errno == ERANGE && isinf(val))
		ereport(ERROR,
				(errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE),
				 errmsg("\"%s\" is out of range for type vector", pnstrdup(pt, stringEnd - pt))));
```

条件是**合取**，不是单看 `errno`。`strtof` 在两种情况下都会置 `ERANGE`：上溢（结果变成 ±Inf）与下溢（结果变成 0 或次正规数）。这里只把上溢当错误，因为下溢在向量场景里完全正常——一个 1536 维的单位向量里，某些分量本来就可能是 `1e-30` 这种量级，把它压成 0 是可接受的数值行为，报错反而会让正常数据进不来。

测试用例把这两个方向都钉住了：`'[4e38,1]'` 报 `"4e38" is out of range for type vector`，而 `'[1e-46,1]'` 安静地存成 `[0,1]`。更细的一条在负零上：`'[-1e-46,1]'` 输出 `[-0,1]`——符号位保留了，因为 `strtof` 下溢到的是 `-0.0`，而最短十进制在打印真零时会看符号位。

消息里嵌的是 `pnstrdup(pt, stringEnd - pt)`，也就是**只截取这一个数字**。这与另外几条消息形成对照：语法错误嵌的是整个 `lit`。选择很清楚——数值越界时读者只需要知道"哪个数"，而语法错误时读者需要看到整串才能定位。

### 第五步：CheckElement 是 NaN 与 Inf 的唯一闸门

```c
static inline void
CheckElement(float value)
{
	if (isnan(value))
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("NaN not allowed in vector")));

	if (isinf(value))
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("infinite value not allowed in vector")));
}
```

它和上一步的顺序值得注意：`CheckElement` 在 `ERANGE` 检查**之后**调用。所以 `4e38` 报的是"out of range"而不是"infinite value"，尽管两者的 `val` 都是 `inf`。而字面量 `'[Infinity,1]'` 走 `strtof` 得到 `inf`、`errno` 没被置位，于是穿过上一步、被 `CheckElement` 拦下，报 `infinite value not allowed in vector`。

**同一个 `inf`，两条不同的错误消息，区别只在它是"算出来的"还是"写出来的"。** 这个区分对用户有实际价值：看到 out of range 说明该改数量级，看到 infinite 说明该改字面量。

`NaN` 只有一个出口，因为 `strtof` 能把 `NaN`、`nan`、`-nan`、`NAN(123)` 都解成 NaN，而所有这些都不该进存储。理由不在"NaN 存不下"（`float` 完全能存），在于**比较与排序**：`NaN` 与任何值比较都为假，`vector_cmp` 的逐元素循环会走进一个既非 `<` 也非 `>` 的分支，btree 里的定位与去重都会错。入口拒绝是唯一便宜的解法。

### 第六步：收尾只允许空白

```c
	/* Only whitespace is allowed after the closing brace */
	while (vector_isspace(*pt))
		pt++;

	if (*pt != '\0')
		ereport(ERROR,
				(errcode(ERRCODE_INVALID_TEXT_REPRESENTATION),
				 errmsg("invalid input syntax for type vector: \"%s\"", lit),
				 errdetail("Junk after closing right brace.")));
```

`'[1,2,3]9'` 在这里被拦，`errdetail` 直接叫"右括号之后有垃圾"。这条检查看似多余——谁会往方括号后面写东西——但它挡的是一类真实事故：**拼接出来的文本**。比如 `'[' || array_to_string(arr, ',') || ']' || '::vector'` 少写了一层括号，或者某个客户端把两条记录粘在一起。没有这条检查，`'[1,2,3][4,5,6]'` 会被安静地当成三元素向量入库，后面的数据全丢。

同一条检查在 `halfvec_in` 与 `sparsevec_in` 里都有，`sparsevec_in` 的那条消息是 `Junk after closing.`（少了 `right brace` 三个词）——两处消息不完全一致，是历史遗留，不影响语义。

### 第七步：为什么是"先解析到栈上，再一次性搬运"

```c
	CheckDim(dim);
	CheckExpectedDim(typmod, dim);

	result = InitVector(dim);
	for (int i = 0; i < dim; i++)
		result->x[i] = x[i];

	PG_RETURN_POINTER(result);
```

解析完才分配，代价是那块 64 KB 的栈。三条路里为什么选这条：

**路线一：先扫一遍数逗号，再分配，再扫一遍填。** 最省内存，但文本要走两遍。对 `COPY` 装载百万行的场景，这是实打实的双倍字符串遍历开销；而且两遍之间文本可能被改动（虽然 `cstring` 在当前上下文里是稳定的，仍然多一层需要论证的不变量）。

**路线二：边解析边 `repalloc` 扩。** 不需要预知长度，但 `repalloc` 可能搬家，意味着每个元素都要重新算地址；且扩容是几何增长，最坏浪费一倍内存。

**路线三（实际选的）：栈上定长数组，解析完一次分配。** 只需要遍历一遍文本、只分配一次堆内存、不需要任何"长度未知"的处理逻辑。代价固定且可预算：每次 `vector_in` 调用吃 64000 字节栈。这个数要算进 `max_stack_depth`——在嵌套很深的表达式里同时有十几个 `vector_in` 是能撞到栈上限的，这也是为什么第二步那道闸门必须在循环顶部。

还有一条隐含收益：**栈上那块缓冲在解析失败时不需要清理**。任何一条 `ereport` 出口上，堆上还没有任何属于这个值的内存，错误恢复路径不必回收半成品。

### 第八步：vector_out 的缓冲算术与两个推进宏

```c
#define AppendChar(ptr, c) (*(ptr)++ = (c))
#define AppendFloat(ptr, f) ((ptr) += float_to_shortest_decimal_bufn((f), (ptr)))

	buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
	ptr = buf;

	AppendChar(ptr, '[');

	for (int i = 0; i < dim; i++)
	{
		if (i > 0)
			AppendChar(ptr, ',');

		AppendFloat(ptr, vector->x[i]);
	}

	AppendChar(ptr, ']');
	*ptr = '\0';

	PG_FREE_IF_COPY(vector, 0);
	PG_RETURN_CSTRING(buf);
```

两个宏的分工是"谁写、写多长、谁负责推进指针"：

- `AppendChar` 写一个字节并自增指针，长度恒为 1。
- `AppendFloat` 把指针**加上函数的返回值**。`float_to_shortest_decimal_bufn` 的返回值就是它写了几个字节，所以指针推进不需要任何额外的 `strlen` 或"先格式化到临时缓冲再拷贝"。

**整条链上没有一次 `sprintf`，没有一次 `strlen`。** 这不是微优化：`sprintf` 要返回"如果缓冲够大会写多少"，`strlen` 要把刚写的字节再读一遍；而 `bufn` 本来就返回长度，重算一遍纯属浪费。更重要的是正确性——按最坏情况 15 字节预留的缓冲已经证明够用，所以"写多少"和"能写多少"都由同一个常量 16 控制，缓冲溢出这条路径在设计上就被关掉了（前提是那个要成对维护的耦合不被破坏）。

`PG_FREE_IF_COPY(vector, 0)` 是收尾必须的一行。`PG_GETARG_VECTOR_P` 展开成 `DatumGetVector(PG_GETARG_DATUM(x))`，再展开成 `PG_DETOAST_DATUM`——如果进来的值不是标准 4 字节头形态（短头、压缩、行外指针），这一步会复制出一份新副本。输出函数拿到的是自己不需要的副本，必须还回去；少了这一行，每次输出一个 1536 维向量就泄漏 6 KB。

### 第九步：最短十进制是 Ryu，不是 printf

`float_to_shortest_decimal_bufn` 不在 pgvector 里，它在 PostgreSQL 的 `src/common/f2s.c`，是从 [ulfjack/ryu](https://github.com/ulfjack/ryu) 移植的单精度版本。它的目标不是"打印得好看"，而是"打印出**唯一确定**的最短串"：给一个 `float`，在它所有能读回自身的十进制表示里挑最短的那个；长度相同则挑最接近的那个。

算法分五步，pgvector 只消费最后一步的结果：

1. **解码**。把 32 位拆成符号、8 位指数、23 位尾数，统一正规与非正规两种情况。
2. **确定合法区间**。任何一个 `float` 对应实轴上的一段区间，区间内任何实数舍入回来都是它自己。代码里用 `mv = 4 * m2`、`mp = 4 * m2 + 2`、`mm = 4 * m2 - 1 - mmShift` 三个量表示"精确值、上界、下界"。
3. **换底**。把二进制区间端点换成十进制，用 `FLOAT_POW5_INV_SPLIT[31]` 与 `FLOAT_POW5_SPLIT[47]` 两张预计算表，配合 `mulShift` 做"乘以 5 的幂再右移"，全程 32 位整数运算，不用浮点、不用大数。
4. **在区间内取最短**。`while (vp / 10 > vm / 10)` 一次剥掉一位十进制，直到再剥就会让上界掉到下界之下。循环次数在注释里给了分布：0 次 13.6%、1 次 70.7%、2 次 14.1%，3 次以上不到 1.6%。
5. **打印**。`to_chars` 把"尾数 + 指数"变成字符。

第 4 步里有个容易忽略的取舍。`ryu_common.h` 顶部写着：

```c
#define STRICTLY_SHORTEST 0
```

关掉它的后果是 `acceptBounds = false`——区间端点不被接受为自己的最短表示。注释给的理由是**可移植性**：如果输出恰好落在两个相邻 `float` 的精确中点，读者必须正确实现"就近取偶"才能读回原值，而这是各语言解析器最常见的出错点。放弃这一位长度，换来"任何正确的解析器都能读回"，这笔交易在数据库的导出路径上完全值得。

### 第十步：to_chars 的两个格式区间

`to_chars` 先算一个"显示指数"：

```c
	uint32		olength = decimalLength(output);
	int32		exp = v.exponent + olength - 1;

	if (sign)
		result[index++] = '-';

	if (exp >= -4 && exp < 6)
		return to_chars_f(v, olength, result + index) + sign;
```

两个区间，边界由 `exp` 决定：

- **`-4 <= exp < 6` 走定点**。`to_chars_f` 负责插小数点或补尾随零。这个区间是照着 `printf` 的默认行为选的——`0.0001` 打印成 `0.0001` 而不是 `1e-04`，`123456` 打印成 `123456` 而不是 `1.23456e+05`。
- **其余走科学计数法**。尾数写成 `d.dddd` 形式，然后 `e` 加正负号，**指数固定两位**：

```c
	memcpy(result + index, DIGIT_TABLE + 2 * exp, 2);
```

这个"固定两位"是 `DIGIT_TABLE` 那张两字节一张的查表决定的。所以测试输出里是 `1.5e+38`、`1.5e-38`，而不是 `1.5e38`。指数超过 99 时这段代码只会写出两位——单精度 `float` 的指数范围是 `1e-45` 到 `3.4e38`，两位刚好覆盖，所以这不是 bug，而是一条依赖"指数上界小于 100"的隐式约束。

`decimalLength` 那个函数也值得一提：它用一串 `if` 判 9 个数量级，而不是循环除 10。注释写着"9 digits are sufficient for round-tripping"——`float` 只有 24 位尾数，约等于 7.2 位十进制有效数字，所以最短往返表示的有效数字最多 9 位。函数开头那句 `Assert(v < 1000000000)` 就是在钉住这个前提：调用者保证传进来的不是 10 位数。

### 第十一步：真零、负零与特殊值的打印

`float_to_shortest_decimal_bufn` 在解码之后立刻分出一个分支：

```c
	if (ieeeExponent == ((1u << FLOAT_EXPONENT_BITS) - 1u) || (ieeeExponent == 0 && ieeeMantissa == 0))
	{
		return copy_special_str(result, ieeeSign, (ieeeExponent != 0), (ieeeMantissa != 0));
	}
```

`copy_special_str` 的三条路：尾数非零写 `NaN`、指数全 1 写 `Infinity`（带符号）、否则写 `0`（带符号）。

**这就是 `'[-1e-46,1]'` 输出 `[-0,1]` 的地方**。`strtof("-1e-46")` 下溢到 `-0.0`，它的位模式是符号位 1、指数全 0、尾数全 0，于是进 `copy_special_str`，写 `-` 再写 `0`。于是库里存着一个"负零"，`vector_out` 忠实地把它打印成 `-0`，`vector_in` 又能把 `-0` 读回来——往返成立。

顺带一个有意思的推论：`-0` 与 `0` 在 `vector_cmp` 的逐元素比较里相等（`-0.0 == 0.0` 为真），所以它们在 btree 里是同一个值，但文本表示不同。**"文本相等"与"值相等"在 `vector` 上不是同一件事**，这是最短往返表示的必然结果，不是缺陷。

### 第十二步：和 float4out 的一处真实差异

PostgreSQL 内建的 `float4out` 对最短表示是**有条件**的：

```c
	int			ndig = FLT_DIG + extra_float_digits;

	if (extra_float_digits > 0)
	{
		float_to_shortest_decimal_buf(num, ascii);
		PG_RETURN_CSTRING(ascii);
	}

	(void) pg_strfromd(ascii, 32, ndig, num);
```

也就是说 `extra_float_digits <= 0` 时，`float4` 的输出走的是"按有效位数截断"的老路子。`vector_out` 没有这个分支——它**永远**调 `float_to_shortest_decimal_bufn`。

差别是可观测的：把 `extra_float_digits` 设成 0 或负数，`SELECT 0.1::float4` 的输出会变短（可能读不回原值），而 `SELECT '[0.1]'::vector` 的输出不变、永远是能读回的那一串。**这是 pgvector 有意不做的一个跟随**：向量元素的唯一用途是参与距离计算，让它们随一个 GUC 变得不可往返，等于让 `pg_dump` 的可靠性依赖会话配置。`float4` 那边这么做是为了兼容"给人看的报表"，向量没有这个场景。

`halfvec_out` 与 `sparsevec_out` 同理，都直接用 `float_to_shortest_decimal_bufn`。三处一致，没有例外。

### 第十三步：三个兄弟类型的同一套骨架

把三个 `_in` 并排看，骨架逐句对应：

| 环节 | `vector_in` | `halfvec_in` | `sparsevec_in` |
|---|---|---|---|
| 起始符 | `[` | `[` | `{`，且必须带 `/维度` 尾巴 |
| 元素语法 | 数字 | 数字 | `下标:数字` |
| 临时缓冲 | 栈上 `float x[16000]` | 栈上 `half x[16000]` | 堆上 `SparseInputElement` 数组，容量翻倍 `repalloc` |
| 元素解析 | `strtof` | `strtof` + `Float4ToHalfUnchecked` | `strtol` 解下标 + `strtof` 解值 |
| 范围错误条件 | `errno == ERANGE && isinf(val)` | 同左，**或** `HalfIsInf(x[dim]) && !isinf(val)` | `errno == ERANGE && (value == 0 \|\| isinf(value))` |
| 排序 | 无 | 无 | 解析后 `qsort` 按 `index` 排序 |
| 额外校验 | 无 | 无 | 下标范围、重复下标、跳过我零值 |
| 收尾 | 只允许空白 | 只允许空白 | 只允许空白 |

三处差异各自有理由：

**`halfvec_in` 多一个条件**。`Float4ToHalfUnchecked` 把一个有限 `float` 转成 `half` 时，如果超出 `half` 的范围（±65504），结果是 `half` 的 `Inf`，而原值本身是有限的、`errno` 也没被置位。所以必须再查一次 `HalfIsInf(x[dim]) && !isinf(val)`，否则 `'[70000]'::halfvec(1)` 会安静地存成无穷。`Float4ToHalf` 那个带检查的版本更狠，它直接把原值用 `float_to_shortest_decimal_buf` 格式化进错误消息——**Ryu 在这里的第二次用途是打印错误消息，而不是打印数据**。

**`sparsevec_in` 的范围条件反过来更严**：它把"下溢到 0"也当错误。因为它接下来要把显式零值全部丢掉（`if (elements[i].value != 0) nnz++`），而 `AppendElement` 里的 `CheckElement(value, true)` 明确禁止 `checkZero` 为真的零值。一个 `1e-46` 的输入如果被安静地压成 0，就会产生一个"你写了下标但下标不存在"的诡异结果——`{1:1e-46}/3` 存进去再读出来变成 `{}/3`，下标 `1` 凭空消失。宁可在入口报 out of range。

**`sparsevec_in` 必须先排序才能校验**。`vector_in` 的元素顺序就是维度顺序，不需要校验"顺序"这个概念；稀疏表示要求下标严格升序，而用户写 `{3:0.25,1:0.5}/5` 是完全合理的。所以它先 `qsort(elements, elementsLength, sizeof(SparseInputElement), CompareIndices)`，之后才检查范围、重复与 `nnz`。这也是三个 `_in` 里唯一需要堆上临时数组的——元素个数在解析前未知，只能几何扩容。

<figure class="wiki-viz" data-viz="vector-num-errors" data-kind="state-diff" data-title="同样得到 inf 或 0 的四个输入，为什么落到四种不同的错误出口"></figure>

## 一次操作里数据怎么变

拿 `SELECT '[1.5e+38,-1e-46,3]'::vector(3)` 走一遍，看每一段字节在哪：

| 步 | 动作 | `pt` 指向 | `dim` 与 `x[]` | 谁在动 |
|---|---|---|---|---|
| 0 | 进入 `vector_in`，`lit` 就位 | `[` | `dim = 0`，栈上 64 KB 未初始化 | 类型输入机制 |
| 1 | 跳过前导空白，确认 `[` | `[` | 同上 | `vector_isspace` |
| 2 | `pt++`，跳过空白，`*pt` 是 `1` 不是 `]` | `1` | 同上 | 空盒子检查 |
| 3 | `dim < 16000` 通过；`strtof` 解出 `1.5e38` | `,` | `x[0] = 1.5e38`，`dim = 1` | `strtof` + `CheckElement` |
| 4 | 见 `,`，`pt++` | `-` | 不变 | 分隔符分支 |
| 5 | `strtof` 解出 `-1e-46`，`errno == ERANGE` 但 `isinf` 为假 | `,` | `x[1] = -0.0`，`dim = 2` | 范围检查放行下溢 |
| 6 | 见 `,`，`pt++` | `3` | 不变 | 分隔符分支 |
| 7 | `strtof` 解出 `3` | `]` | `x[2] = 3`，`dim = 3` | 最后一轮 |
| 8 | 见 `]`，`pt++` 后 `break` | `\0` | 不变 | 循环出口 |
| 9 | 跳过空白，`*pt == '\0'` 通过 | `\0` | 不变 | 尾部垃圾检查 |
| 10 | `CheckDim(3)` 与 `CheckExpectedDim(3, 3)` 通过 | `\0` | 不变 | 两道维度检查 |
| 11 | `InitVector(3)` → `palloc0(20)` | `\0` | 堆上 20 字节，头为 `20 / 3 / 0` | `InitVector` |
| 12 | 逐元素搬运 | `\0` | `result->x[0..2]` 被覆盖 | 最后一轮 `for` |

压成三句话：

**第 0 到第 9 步，值只活在栈上那 64 KB 里。** 文本被单向消费，`pt` 单调前进，从不回头；`x[]` 里已经躺着的元素不会被任何后续步骤读到，所以"什么时候写 x[i]"与"什么时候校验"的先后顺序不影响结果。这正是一次单向扫描解析器的全部优势。

**第 5 步是全部逻辑里最微妙的一步。** `errno` 被置位了、`val` 是个"不正常"的零，但两个条件没有同时成立，所以它安静地通过。这里没有任何输出告诉用户"你的数被压成 0 了"——这是有意的，因为向量分量下溢在数值上是正常现象。

**第 10 到第 12 步之间有一次"所有权转移"。** 前 10 步的错误恢复不需要清理任何堆内存；第 11 步之后每一次 `ereport` 都要靠内存上下文回收。把两道维度检查放在 `InitVector` 之前，正是为了最大化"失败时零负担"的区间。

### 为什么输出不重新算长度

`vector_out` 的做法在很多人看来是反直觉的：它先按最坏情况分配 `16 * dim + 3`，然后一边写一边推进指针，从不检查剩余空间。为什么这样是安全的？

因为**最坏情况的上界是确定的**，且这个上界与具体数值无关。`float_to_shortest_decimal_bufn` 的返回值有一个硬上界 15（`FLOAT_SHORTEST_DECIMAL_LEN - 1`），这个上界在 `shortest_dec.h` 里用两个极端用例论证过。所以"写了多少"与"最多能写多少"是两件独立的事：前者是运行时的，后者是编译期的，只要后者的加总正确，前者再怎么变都不会溢出。

反过来的写法——先算每个元素的确切长度、加总、再分配——要多一次格式化（或用变长缓冲分两次写）。对一条 1536 维的向量，那是 1536 次额外调用。**"用最坏情况换一次分配"在这条路径上比在解析路径上更划算**，因为输出发生在每一行 `SELECT` 上，而输入只在写入时发生一次。

### 为什么 `AppendFloat` 用返回值而不是 `strlen`

因为 `float_to_shortest_decimal_bufn` 的返回值是"我写了几个字节"这件事的**唯一权威**。用 `strlen(ptr)` 反推看似等价，但它把一个 O(1) 的信息变成了 O(长度) 的扫描，而且引入了一个新的失败模式：如果哪天 `bufn` 写出的内容里意外出现 `\0`（比如格式化 `NaN` 之外的某条特殊路径出错），`strlen` 会算出偏小的长度，指针推进不足，下一轮又从头覆写——结果是"输出少了一半元素"而程序不崩。

源码里那句 `Assert(index < FLOAT_SHORTEST_DECIMAL_LEN)` 在 `_buf` 版本里就是为了钉住这个契约：写出的长度不可能达到常量本身。

## 关键取舍

### 取舍一：栈上 64 KB，换一次分配

`float x[VECTOR_MAX_DIM]` 是 64000 字节的栈空间，每次 `vector_in` 调用都占着。

放弃的是栈的从容：嵌套很深的表达式里同时有几个 `vector_in`，稳态占用就是几百 KB，可能撞上 `max_stack_depth`（默认 2 MB 左右，但可被 `ulimit -s` 与 GUC 双向约束）。这个失败模式还特别难诊断——它报的是 `stack depth limit exceeded`，跟向量没任何关系。

换来的是三件事：**单遍扫描**（文本只走一次）、**一次堆分配**（不需要 `repalloc`）、**失败时零清理**。对 `COPY` 装载百万行的场景，前两件事直接决定吞吐。**把"长度未知"这件事用一段固定的栈空间吸收掉，是解析器里最经典的一笔交易**——它的风险不在性能，而在于"固定"这个词：任何把 `VECTOR_MAX_DIM` 提上去的改动都会等比放大这块栈。

### 取舍二：下溢不报错，靠文档而非错误消息

`'[1e-46]'` 存成 `[0]`，没有任何提示。

放弃的是"用户能立刻知道自己的数被压没了"。这条信息在调试数值精度问题时很有价值，但代价是把一个正常数值现象变成硬错误——预训练模型的输出里、归一化后的向量里、`1/r` 这类计算的中间结果里，下溢出现的频率远高于"用户真想知道"的频率。

换来的是**"有限值都能入库"这条简单规则**。规则简单的好处是它可被下游依赖：距离函数不需要处理"某个分量为什么是 0"这种上下文，`pg_dump` 不需要区分"原始值是 0"与"原始值是 1e-46"。如果这里报错，那么"我能不能插入这条向量"就取决于它的小分量，而这在写入时是无法预判的。

### 取舍三：`STRICTLY_SHORTEST = 0`，放弃一位长度

上游 Ryu 的输出是真正最短的；PostgreSQL 把它改成了"避开精确中点"。

放弃的是极端情况下的 1 个字符。有些 `float` 的最短往返表示恰好是两个相邻值的精确中点，写全它需要多一位数字。

换来的是**解析器无关性**。那种串要正确读回，读者必须实现"就近取偶"；而各语言、各版本的 `strtof`/`atof`/`parseFloat` 在这条规则上的实现质量参差不齐，最常见的就是简单截断。数据库导出的文本要在别人的系统里被读回，这个风险不能承受。**"最短"是美学诉求，"能读回"是正确性诉求，冲突时后者优先。**

### 取舍四：不从 `extra_float_digits` 取策略

`vector_out` 无视那个 GUC，永远输出最短往返表示。

放弃的是"用户想要短输出时可以调 GUC"这个灵活性。对 `float4` 列，把 `extra_float_digits` 设成 -1 能让输出明显变短（报表场景有用）。

换来的是**输出与会话状态无关**。这条性质让"导出的文本"成为一个纯函数：同一个值在任何会话、任何配置下导出成同一个串。对 `pg_dump`、逻辑复制、跨库比对来说，这是必须的。**让数据的序列化形式依赖 GUC，等于让备份的可靠性依赖会话**——`float4` 可以冒这个险（它的文本主要给人看），`vector` 不能。

## 边界与常见误解

**误解一：以为 `vector_in` 会先分配缓冲再解析。** 实际顺序完全相反：解析全程只用栈上那块 `float x[VECTOR_MAX_DIM]`，`InitVector` 在 `CheckDim` 与 `CheckExpectedDim` 都通过之后才被调用。这意味着任何语法或数值错误发生时，堆上还没有属于这个值的一个字节，错误恢复路径不需要回收半成品。代价是每次调用固定吃 64 KB 栈——这不是实现细节，是要算进 `max_stack_depth` 的运行时成本。

**误解二：以为 `4e38` 报的是"无穷不允许"。** 它报的是 `"4e38" is out of range for type vector`。原因是 `strtof` 上溢时会同时给出 `inf` 与 `errno == ERANGE`，而范围检查排在 `CheckElement` 之前。字面量 `'[Infinity]'` 才是 `infinite value not allowed in vector`——它穿过 `strtof` 时 `errno` 没被置位。**同一个 `inf` 有两条消息，区别只在它是算出来的还是写出来的**；看到 out of range 该改数量级，看到 infinite 该改字面量。

**误解三：以为 `[]` 与 `''` 报的是同一个错。** `'[]'` 报 `vector must have at least 1 dimension`，SQLSTATE 是 `ERRCODE_DATA_EXCEPTION`；`''` 报 `invalid input syntax for type vector: ""` 加 `errdetail: Vector contents must start with "[".`，SQLSTATE 是 `ERRCODE_INVALID_TEXT_REPRESENTATION`。空串连左括号都没有，它走的是"起始符不对"那条路；空盒子已经正确解析出括号了，它走的是"维度不足"。写客户端错误处理时把这两个当成同一类会漏。

**误解四：以为 `FLOAT_SHORTEST_DECIMAL_LEN` 就是"一个 `float` 输出最长 16 字节"。** 16 **含**结尾 NUL，实际最长输出 15 字节。`vector_out` 的缓冲公式里用的正是 `dim * (FLOAT_SHORTEST_DECIMAL_LEN - 1)` 这个 `- 1` 后的值，但 `mul_size` 那一步乘的却是未减的 16，于是总量多出一个"每元素 1 字节"的余量，正好被 `dim - 1` 个逗号吃掉。**这个常量与 `to_chars` 里 `exp >= -4 && exp < 6` 的阈值是一对**：改任一个，15 与 16 的论证就同时失效。

**误解五：以为 `1e-46` 会被拒绝。** 它被安静地存成 0（负数则存成 `-0`）。`vector_in` 的范围检查是 `errno == ERANGE && isinf(val)`，下溢不满足第二个条件。与之对照，`sparsevec_in` 的条件是 `errno == ERANGE && (value == 0 || isinf(value))`——**它把下溢也当错误**，因为稀疏表示会丢弃显式零值，`{1:1e-46}/3` 存进去再读出来会变成 `{}/3`，下标凭空消失。

**误解六：以为 `vector_out` 的 `AppendFloat` 之后要自己补 `\0`。** 不需要，也不该补：`bufn` 系列不带结尾 NUL，整条输出只有最后一句 `*ptr = '\0'` 写一个 NUL。同理，`AppendFloat` 靠函数的**返回值**推进指针，全程没有一次 `strlen`——用 `strlen` 反推长度会把 O(1) 的信息变成 O(长度) 的扫描，还会在"输出里意外含 `\0`"时算出偏短的长度，症状是"输出少了一半元素但程序不崩"。

**误解七：以为 `vector` 的文本输出会随 `extra_float_digits` 变化。** 不会。`float4out` 在 `extra_float_digits <= 0` 时走 `pg_strfromd` 按有效位截断，`vector_out` 没有这个分支，永远用最短往返表示。所以同一个向量在任何会话里导出成同一个串——这是 `pg_dump` 可靠性的前提，也是 `vector` 与 `float4` 在文本层最直观的一处分歧。

**误解八：以为 `-0` 与 `0` 是同一个文本。** 数值上相等（`-0.0 == 0.0` 为真，`vector_cmp` 判它们相等），文本上不同：`vector_out` 打印真零时会看符号位。`'[-1e-46,1]'` 输出 `[-0,1]` 就是这条路径——`strtof` 下溢到 `-0.0`，`copy_special_str` 先写 `-` 再写 `0`。**"文本相等"与"值相等"在 `vector` 上不是同一件事**，按字符串比对向量列会得到与 `=` 不同的结果。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/vector.c` | `vector_in` | 文本到值：起始符、循环、十个错误出口、两段式搬运 |
| `src/vector.c` | `vector_out` | 值到文本：`16 * dim + 3` 预算、两个推进宏 |
| `src/vector.c` | `CheckElement` | `NaN` 与 `Inf` 的唯一闸门，排在范围检查之后 |
| `src/vector.c` | `CheckDim` | 1 到 16000 的维度守门人，在 `InitVector` 之前 |
| `src/vector.c` | `CheckExpectedDim` | `typmod` 与解析出的 `dim` 对账 |
| `src/vector.c` | `AppendFloat` | `ptr += float_to_shortest_decimal_bufn(f, ptr)`，长度即推进量 |
| `src/vector.h` | `VECTOR_MAX_DIM` | 16000，栈上数组与循环闸门共用这个上界 |
| `src/vector.h` | `DatumGetVector` | `PG_DETOAST_DATUM`，输出前必须展开成 4 字节头 |
| `src/vector.h` | `PG_GETARG_VECTOR_P` | `vector_out` 的入参宏，与 `PG_FREE_IF_COPY` 成对 |
| `src/halfvec.c` | `halfvec_in` | 同构解析，多一条"有限 float 压成 half Inf"的检查 |
| `src/halfvec.c` | `halfvec_out` | 缓冲公式与 `vector_out` 逐字符相同 |
| `src/halfvec.c` | `CheckElement` | `HalfIsNan`/`HalfIsInf` 版本，消息里写 `halfvec` |
| `src/halfutils.h` | `Float4ToHalf` | 越界时用 `float_to_shortest_decimal_buf` 拼错误消息 |
| `src/halfutils.h` | `float_to_shortest_decimal_buf` | Ryu 的公开入口，在此被当作格式化工具复用 |
| `src/sparsevec.c` | `sparsevec_in` | `{下标:值}/维度` 语法、`qsort` 排序、范围条件含下溢 |
| `src/sparsevec.c` | `sparsevec_out` | `28 * nnz + 15` 的独立预算公式 |
| `src/sparsevec.c` | `AppendFloat` | 与 `vector.c` 同名同义的宏，值段输出 |
| `src/sparsevec.c` | `AppendInt` | `pg_ltoa` 推进指针，写 1 起算的下标与维度 |
| `sql/vector.sql` | `vector_in` | `CREATE TYPE vector` 里的 `INPUT` |
| `sql/vector.sql` | `vector_out` | 同一处的 `OUTPUT` |

## 参考

- [pgvector 官方仓库](https://github.com/pgvector/pgvector)：`src/vector.c` 的 `vector_in`/`vector_out`，以及 `src/halfvec.c`、`src/sparsevec.c` 的对应实现。
- [pgvector 的类型回归测试期望输出](https://github.com/pgvector/pgvector/blob/master/test/expected/vector_type.out)：本文所有错误消息与边界用例（`[4e38,1]`、`[1e-46,1]`、`[1,2,3]9`、`[1,]`）都出自这里。
- [PostgreSQL 的 Ryu 单精度实现 f2s.c](https://github.com/postgres/postgres/blob/master/src/common/f2s.c)：`float_to_shortest_decimal_bufn` 的五步算法、`mulShift`、`to_chars` 的格式阈值。
- [shortest_dec.h：16 与 25 两个常量的推导](https://github.com/postgres/postgres/blob/master/src/include/common/shortest_dec.h)：`FLOAT_SHORTEST_DECIMAL_LEN` 背后的两个最坏用例。
- [ulfjack/ryu 上游实现](https://github.com/ulfjack/ryu)：最短往返浮点打印的原始算法与论文入口，`STRICTLY_SHORTEST` 语义的出处。
- [PostgreSQL 文档：float4out 与 extra_float_digits](https://www.postgresql.org/docs/current/datatype-numeric.html)：内建浮点类型的文本输出策略，对照本文第十二步。

## 与主核 / AI 的关系

主核的向量列目前是定长 `float[dim]`，文本入口是一段自写的 `strtof` 循环。对照这一页，五条工程启示：

1. **把"谁负责校验"钉在一个函数上，比分散在三处更可靠。** `vector_in` 一个函数体内有八处 `ereport`，加上 `CheckElement` 里的 NaN 与 Infinite 两条，一共十个错误出口；下游因此可以假定"元素一定有限"。写解析器时不要指望"调用方会检查"——一旦有第二个入口（`vector_recv`），假定就会被打破，而打破的方式通常是"某条路径安静地存进了一个 NaN"。

2. **错误消息里该放整串还是放片段，是一个要显式决定的设计。** 语法错误嵌整个 `lit`（用户需要看到上下文才能定位）；数值越界只嵌 `pnstrdup` 出来的那一个数字（用户只需要知道是哪个数）。混着来会让错误消息时而长得没法看、时而短得没法查。

3. **"不报错"与"报错"之间的那条线，要按数据形态定，不能按直觉定。** 稠密向量允许下溢到 0，稀疏向量不允许——不是谁更严格，而是稀疏表示会丢弃显式零值，下溢会让下标消失。同一条现象在不同表示下有不同的后果，这类判断必须逐类型做。

4. **最坏情况的长度估算要能逐项对上，且要写进注释。** `16 * dim + 3` 这个公式被三项加数解释得清清楚楚，余量恰好 1 字节。让 agent 生成这类公式时，要求它同时写出每一项的来源；否则下一个改的人一定会"顺手"把 `+ 3` 优化成 `+ 2`。

5. **序列化形式不要依赖会话状态。** `vector_out` 无视 `extra_float_digits`，代价是失去一个调优旋钮，收益是"同一个值永远导出成同一个串"。做任何导出/备份路径时先问一句："这个输出会不会因为我今天改了某个配置而变？"如果会，备份的可靠性就在依赖配置。
