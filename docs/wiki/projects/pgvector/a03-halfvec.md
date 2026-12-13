---
project: pgvector
feature: halfvec
title: halfvec：半精度位型与编译期分派开关
page_type: feature
schema_version: 2
refs:
  - path: src/halfvec.h
    symbols: [HalfVector, HALFVEC_SIZE, HALFVEC_MAX_DIM, half, HALF_MAX]
  - path: src/halfutils.h
    symbols: [Float4ToHalf, Float4ToHalfUnchecked, HalfToFloat4, HalfIsNan, HalfIsInf, HalfIsZero]
  - path: src/halfvec.c
    symbols: [halfvec_in, halfvec_out, InitHalfVector, vector_to_halfvec, halfvec_l2_normalize, CheckElement, CheckDim]
  - path: src/vector.c
    symbols: [halfvec_to_vector]
  - path: src/halfutils.c
    symbols: [HalfvecInit, HalfvecL2SquaredDistanceDefault]
  - path: sql/vector.sql
    symbols: [halfvec_in, halfvec_to_vector, vector_to_halfvec]
---

# halfvec：半精度位型与编译期分派开关

## 先讲个场景

你在 Postgres 里存了 200 万条 1536 维的 embedding。`vector` 列每行 `8 + 4 × 1536 = 6152` 字节，表和索引加起来把一台小机器的 shared_buffers 吃干。有人建议改成 `halfvec`：每行 `8 + 2 × 1536 = 3080` 字节，正好一半。

改完先跑了一遍回归：`SELECT '[0.6,0.8]'::halfvec` 回来的是 `[0.60009766,0.7998047]`。再跑 `SELECT l2_normalize('[3,4]'::halfvec)` 回来的是 `[0.60009766,0.7998047]`——本该是 `[0.6,0.8]`，误差落在小数点后第四位。

于是两个问题同时冒出来。**第一，丢的到底是哪几位？** 0.6 的单精度位型是 `0x3F19999A`，半精度只能留下 11 位有效位，落回去是 `0.60009765625`。这不是"少了两位小数"，而是"尾数从 23 位掉到 10 位"，相对误差上限 2⁻¹¹ ≈ 0.05%。**第二，为什么输出是 8 位有效数字？** 这串数字长得离谱——要读回同一个半精度值，`0.6` 就够了（实测：把 `0.6` 读成半精度，得到的正是同一个位型 `0x38CD`）。多出来的七位来自一个实现选择：`halfvec_out` 不打印半精度的最短十进制，它先把值摊回 `float`，再打印那个 `float` 的最短往返表示。同一个值，按半精度写是 `0.6`，按单精度写是 `0.60009766`——**输出长度暴露的是打印器的精度，不是存储的精度**。

这一页讲的就是这条链路上的三个决定：半精度怎么存（`half` 到底是 `_Float16` 还是裸 `uint16`）、怎么来回换（`Float4ToHalf` 与被它包住的 `Float4ToHalfUnchecked`）、以及在哪儿会掉精度（入口一次，且只有入口）。先说结论：**`half` 不一定是 C 的浮点类型，`halfvec` 的上限 16000 与索引的 4000 是两笔账，而精度损失是确定性的、可预测的、只发生一次。**

## 一句话职责

`halfvec` 用 `varlena` 头加 `int16` 维数加 16 位宽的 `half` 数组表示一个稠密向量，每维 2 字节；`halfvec_in` 把文本按 `strtof` 解成 `float` 后立刻压成 `half` 并检查"是否压成了无穷"，`halfvec_out` 反过来把每个 `half` 摊回 `float` 再用最短往返十进制打印；`vector_to_halfvec` 与 `halfvec_to_vector` 是这两个方向的逐元素转换，前者可能报越界，后者永远无损。

## 机制是什么

### 它解决什么

三个具体问题：

1. **工作集减半，而距离语义不变**。向量检索的瓶颈几乎总是内存带宽与缓存，不是算力。`halfvec` 把每维从 4 字节压到 2 字节，同一个 `ef_search` 能在缓存里放下两倍的图节点；而 SQL 层的 `l2_distance`、`<->`、opclass 名字与参数一个字都不用改。这正是它的设计目标：**换的是存储与带宽，不是接口**。
2. **索引维度上限翻倍**。HNSW 与 IVFFlat 的条目要装进 8 KB 的页，维度越高每条越大。`vector` 的索引上限是 2000 维，`halfvec` 的对应上限是 4000 维——不是把常量改大，而是 `maxDimensions` 字段写成了 `HNSW_MAX_DIM * 2`。索引维度的天花板本质上是"页装不装得下"，每维减半自然就把天花板顶高一倍。
3. **给"从 float 模型输出到库里"提供一条带检查的窄化通道**。`vector → halfvec` 是隐式转换，但窄化会遇到两个新失败点：值超出 ±65504 会变成无穷，值小于 2⁻²⁵ 会变成零。前者必须报错（静默变成 `Infinity` 会让距离算出 `NaN`），后者必须放行（下溢在归一化向量里是常态）。这条"一严一松"的边界就是 `halfvec_in` 里那两条范围条件的由来。

### 它不解决什么

四条边界：

- **不做误差补偿，也不做随机舍入**。压成半精度就是最近舍入（偶数优先），没有 Kahan 求和、没有误差反馈。相邻两次写入同一个 `vector` 值，得到的 `half` 位型永远相同——这是可复现性的前提，也意味着误差不会被"平均掉"。
- **不替代量化索引**。`binary_quantize` 把每维压成 1 位，是另一个数量级的取舍；`halfvec` 仍然是浮点，仍然保留符号、指数与 11 位有效位，距离的排序质量与 `vector` 基本一致。
- **不改变类型上限**。`HALFVEC_MAX_DIM` 与 `VECTOR_MAX_DIM` 都是 16000，因为两者受同一个约束——`dim` 是 `int16`，且文本解析要在栈上开一个定长数组。半精度在这条约束上没有任何优势。
- **不保证跨编译器的字节级等价**。`half` 可能是 `_Float16` 也可能是 `uint16`，手写路径与硬件路径的舍入在边界上是否逐位相同，取决于实现质量。pgvector 的做法是让两条路径都实现"最近舍入、偶数优先"，但这一点靠代码保证，不靠语言标准保证。

### 上下游是谁

- **上游**：文本入口 `halfvec_in`（`strtof` → `Float4ToHalfUnchecked`）、二进制入口 `halfvec_recv`（按 16 位原样读，`CheckElement` 逐个查）、数组入口 `array_to_halfvec`（`int4`/`float4`/`float8`/`numeric` 四种元素类型，统一走带检查的 `Float4ToHalf`）。
- **下游**：距离函数。`halfvec_l2_distance` 之类的 SQL 函数只做维度校验，真正干活的是 `src/halfutils.c` 里的四个函数指针，默认实现用 `HalfToFloat4` 逐元素展开后按 `float` 累加。函数指针怎么被 `_PG_init` 填上、F16C 与 SVE2 两条快路径怎么选，是另一页的事；本页只关心**展开这一步是无损的**。
- **邻居**：`vector`（4 字节/维，同一套头）、`sparsevec`（非零元素才存）、`bit`（1 位/维）。四者共享 `external` 存储策略、共享 `CheckElement` 的语义（禁止 NaN 与 Inf）、共享同一套 typmod 通道。

## 数据结构长什么样

### 声明原文

```c
#define HALFVEC_MAX_DIM 16000

#define HALFVEC_SIZE(_dim)		add_size(offsetof(HalfVector, x), mul_size(sizeof(half), _dim))
#define DatumGetHalfVector(x)	((HalfVector *) PG_DETOAST_DATUM(x))

typedef struct HalfVector
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	int16		dim;			/* number of dimensions */
	int16		unused;			/* reserved for future use, always zero */
	half		x[FLEXIBLE_ARRAY_MEMBER];
}			HalfVector;
```

四个字段与 `Vector` 逐字对应，唯一改动是 `float` 换成 `half`。这不是巧合：`HALFVEC_SIZE` 里用的是 `offsetof(HalfVector, x)` 而不是写死 `8`，所以只要头三段的宽度不变，偏移就永远由编译器算——`4 + 2 + 2 = 8` 恰好满足 `half` 的 2 字节对齐，头尾之间没有填充。

| 字段 | 类型 | 宽度 | 偏移 | 含义 |
|---|---|---|---|---|
| `vl_len_` | `int32` | 4 | 0 | varlena 总长（含头），写前左移两位 |
| `dim` | `int16` | 2 | 4 | 维数，同时也是元素个数 |
| `unused` | `int16` | 2 | 6 | 保留位，永远 0，二进制入口会校验 |
| `x[]` | `half` | 2 × `dim` | 8 | 柔性数组，紧跟在头后面 |

**28000 字节的差别在 `sizeof(half)` 这一处**。1536 维时 `vector` 是 6152 字节、`halfvec` 是 3080 字节；16000 维时是 64008 对 32008。两者都远在 varlena 的 1 GB 上限之内，所以"上限 16000"从来不是长度字段的限制。

<figure class="wiki-viz" data-viz="halfvec-layout" data-kind="struct-layout" data-title="HalfVector 的四段布局：头 8 字节之后是每维 2 字节的 half 数组"></figure>

### half 是宏，不是类型

这是本页最容易被跳过、又最容易踩坑的一处。`src/halfvec.h` 里没有 `typedef _Float16 half`，而是一段条件编译：

```c
/* F16C has better performance than _Float16 (on x86-64) */
#if defined(__F16C__)
#define F16C_SUPPORT
#elif defined(__FLT16_MAX__) && !defined(HALFVEC_DISPATCH) && !defined(__FreeBSD__) && (!defined(__i386__) || defined(__SSE2__))
#define FLT16_SUPPORT
#endif

#ifdef FLT16_SUPPORT
#define half _Float16
#define HALF_MAX FLT16_MAX
#else
#define half uint16
#define HALF_MAX 65504
#endif
```

三个宏的关系是"先二选一、再决定类型"：

- `F16C_SUPPORT` 成立于编译器开了 `__F16C__`（即 `-mf16c`）。此时 `half` 是 **`uint16`**，转换靠 `_cvtss_sh` / `_cvtsh_ss` 两条硬件指令。
- `FLT16_SUPPORT` 成立于编译器认识 `_Float16` **并且没有开 HALFVEC_DISPATCH**。此时 `half` 是真正的 16 位浮点类型，转换就是一句 C 强制转换。
- 两者都不成立时，`half` 是 `uint16`，转换走 `src/halfutils.h` 里那段手写的位运算。

第二条里的"并且没有开 HALFVEC_DISPATCH"是整段条件编译里最反直觉的一笔。`HALFVEC_DISPATCH` 在 x86-64 上只要编译器够新就会定义（GCC ≥ 9 或 Clang ≥ 7），它的用途是让距离函数在**运行时**按 CPU 特性选 F16C 版本。但它一旦成立，就会把 `FLT16_SUPPORT` 关掉——原因写在注释里：**F16C 在 x86-64 上比 `_Float16` 快**。于是最常见的那种构建（x86-64、现代 GCC、没加 `-mf16c`）落在第三条路上：`half` 是裸 `uint16`，逐元素转换是手写位运算。

这意味着那段手写位运算不是"保底分支"，而是**主流路径**。它每天在每台 x86-64 服务器上跑，只是被 `_mm256_cvtph_ps` 在距离函数的快路径里绕开了。

<figure class="wiki-viz" data-viz="halfvec-type-grid" data-kind="matrix-grid" data-title="三组宏与五种构建：half 到底映射成哪种类型、转换走哪条实现"></figure>

### binary16 的十六个位

`half` 的数值语义是 IEEE 754 binary16：

| 段 | 位置 | 宽度 | 说明 |
|---|---|---|---|
| 符号 | 最高位 | 1 | 与 `float` 相同 |
| 指数 | 次高 5 位 | 5 | 偏置 15，全 0 表示次正规数，全 1 表示 Inf/NaN |
| 尾数 | 低 10 位 | 10 | 隐含前导 1（正规数），共 11 位有效位 |

四条由位宽直接推出的数量级：

- **最大有限值 65504**。指数 30、尾数全 1：`(1 + 1023/1024) × 2¹⁵`。再往上就是 Inf，所以 `HALF_MAX` 在两条分支里分别是 `FLT16_MAX` 与字面量 `65504`，两者必须相等。
- **最小正规数 6.103515625 × 10⁻⁵**，即 2⁻¹⁴。比它小的值进次正规区，精度逐位递减。
- **最小次正规数 5.9604644775390625 × 10⁻⁸**，即 2⁻²⁴。这是"能表示的最小非零值"，也是 `'[1e-8]'::halfvec` 输出 `[0]` 的原因：1e-8 比它还小一半以上。
- **有效位 11 位**，十进制约 3.3 位。所以 `1.23456` 落成 `1.234375` 不是"截断到 6 位"，而是"落到最近的 11 位二进制格点上"。

**`half → float` 是精确的**。binary16 的每一个位型（含次正规数、Inf、NaN）都能无损映射到 binary32，因为后者指数更宽、尾数更长。这一条决定了整条链路的误差结构：**压缩有损、展开无损**。距离函数把每个 `half` 摊成 `float` 再累加，所以它引入的误差只有"存储时那一次舍入"，转换本身不加新误差。

### 两个上限：类型 16000，索引 4000

`HALFVEC_MAX_DIM` 是 16000，与 `VECTOR_MAX_DIM` 相同。但建索引时看到的上限不是它：

```c
FUNCTION_PREFIX PG_FUNCTION_INFO_V1(hnsw_halfvec_support);
Datum
hnsw_halfvec_support(PG_FUNCTION_ARGS)
{
	static const HnswTypeInfo typeInfo = {
		.typeName = "halfvec",
		.maxDimensions = HNSW_MAX_DIM * 2,
		...
```

`HNSW_MAX_DIM` 是 2000，乘 2 得 4000；`ivfflat_halfvec_support` 里是同一套算法（`IVFFLAT_MAX_DIM * 2`），也是 4000。README 里"halfvec 最多 4000 维"说的就是这条索引上限，而类型本身能存到 16000——**同一句话在两种语境下指两个不同的常量**。建索引报错时的 hint 还把这条关系写成了阶梯：

```c
		if (buildstate->dimensions <= HNSW_MAX_DIM * 2)
			hint = "Use halfvec or binary quantization.";
		else if (buildstate->dimensions <= HNSW_MAX_DIM * 32)
			hint = "Use binary quantization if possible.";
```

所以"3000 维的 `vector` 建不了 HNSW"这条错误会建议你换 `halfvec`，而"9000 维的 `halfvec` 建不了 HNSW"这条会建议你做二值量化。上限是按**每维字节数**换算的，不是按类型名硬编码的。

<figure class="wiki-viz" data-viz="halfvec-footprint" data-kind="space-scale" data-title="同维数下 vector 与 halfvec 的占用：4 × dim + 8 对 2 × dim + 8"></figure>

## 怎么实现的

### 第一步：halfvec_in 的骨架与 vector_in 逐句相同

```c
	half		x[HALFVEC_MAX_DIM];
	int			dim = 0;
	...
	while (halfvec_isspace(*pt))
		pt++;
	if (*pt != '[')
		ereport(ERROR, ...);
	...
	for (;;)
	{
		if (dim >= HALFVEC_MAX_DIM)
			ereport(ERROR, ...);
		...
		errno = 0;
		val = strtof(pt, &stringEnd);
		if (stringEnd == pt)
			ereport(ERROR, ...);
		x[dim] = Float4ToHalfUnchecked(val);
```

八处 `ereport`、`strtof` 推 `stringEnd`、尾随垃圾检查、最后两段式搬运——全部照抄。真正的新东西只有三行：

1. 栈上数组是 `half x[HALFVEC_MAX_DIM]`，占 **32000 字节**而不是 64000。
2. `val` 仍然是 `float`：解析始终在单精度里做，只在写进临时数组那一步压成 `half`。
3. 压的时机在**范围检查之前**，所以后面检查的是"压完的结果"而不是"原始 float"。

第 2 条值得停一下。源码没有选择"先解成 `half` 再比"，因为 `strtof` 只有 `float` 版本；也没有选择"解析完再统一压"，因为那样范围检查就得对 `float` 数组做，而错误消息需要的是"这一个数"的原文。于是结构变成：**解一个、压一个、查一个**，每个元素独立走完全程。

### 第二步：范围条件是两个析取的并

```c
		x[dim] = Float4ToHalfUnchecked(val);

		/* Check for range error like float4in */
		if ((errno == ERANGE && isinf(val)) || (HalfIsInf(x[dim]) && !isinf(val)))
			ereport(ERROR,
					(errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE),
					 errmsg("\"%s\" is out of range for type halfvec", pnstrdup(pt, stringEnd - pt))));

		CheckElement(x[dim]);
		dim++;
```

两条条件各守一类越界：

- **`errno == ERANGE && isinf(val)`**：`strtof` 自己就溢出了（`4e38`）。这与 `vector_in` 完全一致，是"文本超出单精度"。
- **`HalfIsInf(x[dim]) && !isinf(val)`**：`strtof` 成功、`val` 有限，但压成 `half` 之后变成无穷（`65520`）。这是半精度独有的失败模式——**同样的输入在 `vector` 上完全合法**。

第二条为什么必须存在？因为 `Float4ToHalfUnchecked` 的语义就是"不检查"：它把超出 ±65504 的值直接落成 `0x7C00`。如果这里不补一刀，`'[70000]'::halfvec` 会安静地存成无穷，而 `CheckElement` 紧接着会报 `infinite value not allowed in halfvec`——错误是报了，但消息说错了病：用户写的是"七万"，得到的是"无穷不允许"，中间那一步"半精度装不下"被藏起来了。

`pnstrdup(pt, stringEnd - pt)` 只截取这一个数字，和 `vector_in` 一样。所以 `'[65520,-65520]'::halfvec` 的消息是 `"65520" is out of range for type halfvec`，不是整串。

### 第三步：同一个错误消息，两条来源

`Float4ToHalf` 是带检查的版本，它被用在三条路径上：`array_to_halfvec`、`vector_to_halfvec`、`halfvec_avg`。

```c
static inline half
Float4ToHalf(float num)
{
	half		result = Float4ToHalfUnchecked(num);

	if (unlikely(HalfIsInf(result)) && !isinf(num))
	{
		char	   *buf = palloc(FLOAT_SHORTEST_DECIMAL_LEN);

		float_to_shortest_decimal_buf(num, buf);

		ereport(ERROR,
				(errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE),
				 errmsg("\"%s\" is out of range for type halfvec", buf)));
	}

	return result;
}
```

注意消息模板与 `halfvec_in` 里那条**逐字符相同**，但填进去的东西不同：

- `halfvec_in` 填的是 `pnstrdup` 出来的**输入原文**，所以 `'[65520]'::halfvec` 里的 `1e5`、`65520.0`、`65520` 会原样回显。
- `Float4ToHalf` 填的是 `float_to_shortest_decimal_buf` 格式化出来的**单精度值**，所以 `'[65520]'::vector::halfvec` 与 `'[65520.4]'::vector::halfvec` 都会显示成规范化后的那个数。

Ryu 在这一页里出现两次，两次都不是"打印数据"：`halfvec_out` 用它打印元素值（这是 a02 讲过的用法），`Float4ToHalf` 用它把错误消息里的那个数写成可读的十进制。第二次用法值得说一句：这里没有原文可引用（值是从 `array_to_halfvec` 的 `Datum` 或 `halfvec_avg` 的 `float8` 算出来的），所以只能格式化；而 `halfvec_in` 有原文，就直接 `pnstrdup` 那一段字符——**"错误消息里的数从哪来"是逐函数决定的，不是全局统一**。

### 第四步：Float4ToHalfUnchecked 的三条实现

```c
static inline half
Float4ToHalfUnchecked(float num)
{
#if defined(F16C_SUPPORT)
	return _cvtss_sh(num, 0);
#elif defined(FLT16_SUPPORT)
	return (_Float16) num;
#else
	/* 手写位运算：拆 binary32，重排到 binary16 */
```

三条路径的语义必须一致：都实现 IEEE 754 的"最近舍入、偶数优先"，都让超范围变 Inf、让极小值变零。前两条把语义交给硬件或编译器，第三条得自己写。所以真正需要读的是第三条。

### 第五步：手写路径的四段解剖

```c
	swapfloat.f = num;
	bin = swapfloat.i;
	exponent = (bin & 0x7F800000) >> 23;
	mantissa = bin & 0x007FFFFF;

	/* Sign */
	result = (bin & 0x80000000) >> 16;

	if (isinf(num)) { result |= 0x7C00; }
	else if (isnan(num)) { result |= 0x7E00; result |= mantissa >> 13; }
	else if (exponent > 98)
	{
		int			m, gr, s;

		exponent -= 127;
		s = mantissa & 0x00000FFF;

		/* Subnormal */
		if (exponent < -14)
		{
			int			diff = -exponent - 14;

			mantissa >>= diff;
			mantissa += 1 << (23 - diff);
			s |= mantissa & 0x00000FFF;
		}

		m = mantissa >> 13;

		/* Round */
		gr = (mantissa >> 12) % 4;
		if (gr == 3 || (gr == 1 && s != 0))
			m += 1;

		if (m == 1024) { m = 0; exponent += 1; }

		if (exponent > 15) { result |= 0x7C00; }
		else
		{
			if (exponent >= -14)
				result |= (exponent + 15) << 10;
			result |= m;
		}
	}
```

四段各管一件事：

**第一段：符号位搬家。** `(bin & 0x80000000) >> 16` 把第 31 位挪到第 15 位。右移 16 而不是 31，是因为结果是一个 16 位字，符号就该在最高位——这一步同时把"清零其余位"做掉了。

**第二段：三个特例按顺序短路。** Inf 直接落 `0x7C00`；NaN 落 `0x7E00` 并把原尾数的高 10 位塞进去（保 payload）；`exponent > 98` 是"值不算太小"的闸门。指数段 98 对应无偏指数 −29，所以这道闸门实际切在 `exponentField ≥ 99`，也就是值 ≥ 2⁻²⁸。

半精度能表示的最小非零值是 2⁻²⁴，舍入到零的分界线是它的一半 2⁻²⁵。**任何小于 2⁻²⁵ 的输入结果必然是零**，而闸门切在更低的 2⁻²⁸——所以它偏保守：`[2⁻²⁸, 2⁻²⁵)` 这一段仍然进主分支、走完次正规计算，最后正确地给出 0。**这道闸门的职责只是"保证走这条路的一定是零"，不是"精确地只放必要的进来"**——正因为判据只需要充分、不必必要，一个魔数就够用，不必精确算出 2⁻²⁵ 的指数段是多少。

**第三段：次正规数右移对齐。** `exponent < -14` 时（无偏指数比半精度最小正规指数还小），得把尾数右移 `diff = -exponent - 14` 位，让隐含的前导 1 落到次正规格点上；接着 `mantissa += 1 << (23 - diff)` 补回被右移丢掉的隐含位。`s` 是"粘滞位"（sticky）：它记录右移过程中被丢掉的低位里是否有非零，供后面的舍入判断用。

**第四段：`gr` 与 `s` 一起实现"最近、偶数优先"。** 代码里三行是整段的灵魂：

```c
		m = mantissa >> 13;              /* 保留的高 10 位 */
		gr = (mantissa >> 12) % 4;       /* 舍入位的两位：本位 + 次位 */
		if (gr == 3 || (gr == 1 && s != 0))
			m += 1;
```

`gr` 取的是 `m` 的第 12、13 两位（`(m >> 12) % 4`）。注意这两位的身份不一样：

- **第 12 位**是"第一个被舍弃的位"（舍入位）。
- **第 13 位**同时是保留部分 `m >> 13` 的最低位（末位）。**同一个位被两个量共用**，这正是舍入逻辑能写成一行判断的原因。

于是 `gr` 的四个取值各自对应一种明确情况：

- `gr == 0`（舍入位 0、末位 0）：丢掉的分量小于半格，**舍**。
- `gr == 2`（舍入位 0、末位 1）：同样小于半格，**舍**。`65519` 就是这一格——它落在 `65504` 与下一个格点之间偏下的位置，安静地落成 `0x7BFF`。
- `gr == 3`（舍入位 1、末位 1）：丢掉的分量 ≥ 半格，**进位**。这个末位是奇数，进位后正好变成偶数。
- `gr == 1`（舍入位 1、末位 0）：丢掉的分量 ≥ 半格，末位已经是偶数——**若恰好等于半格（`s == 0`）就停在原处**（平局取偶），若还在半格之上（`s != 0`）就进位。

所以"进位"的完整条件是 `gr == 3 || (gr == 1 && s != 0)`，四格穷尽、互不重叠。用两个能精确落在半精度格点中点的例子验证：`1.00048828125` 是 `1.0` 与 `1.0009765625` 的正中间，末位 0（偶数），于是 `gr == 1 && s == 0`，落成 `1.0`；`2047.5` 是 `2047` 与 `2048` 的正中间，末位 1（奇数），于是 `gr == 3`，进位后 `m` 从 1023 溢出、清成 0 并把指数加 1，落成 `2048`。两个都是平局，取偶方向相反。

顺带澄清一个容易搞混的值：`1023.5` 在半精度里是**精确可表示**的（指数 9 的格点间距是 0.5），它根本不参与舍入——它的 `gr == 2` 只是因为保留末位恰好是 1、舍入位是 0，舍掉的那 13 位全零。`gr == 2` 本身只保证"丢掉的分量小于半格、必舍"，不保证"没丢东西"。真正的中点要求舍入位是 1 且它下面全零。

进位还有一个连锁反应：`m == 1024` 意味着 10 位尾数溢出到了第 11 位，必须把尾数清回 0、指数加 1。加完之后如果 `exponent > 15`（超出半精度最大指数 15），结果就是 Inf——这就是 `65520` 变 `0x7C00` 的那一步，也是 `Float4ToHalf` 里那条范围检查要拦的形态。

<figure class="wiki-viz" data-viz="halfvec-round" data-kind="step-machine" data-title="0.6 的单精度位型怎么被压成半精度：符号搬家、尾数截断、平局取偶"></figure>

### 第六步：这条手写路径到底对不对

它承担了"主流构建里每一次元素转换"，所以值得验一遍。做法不是读代码猜，而是**用另一种实现逐位比对**：

- **`half → float` 可以全枚举**。16 位字一共 65536 个位型，排除 Inf 与 NaN 后剩 63488 个有限值。把 `HalfToFloat4` 的手写路径翻成脚本，对每个位型算一遍，与语言自带的 binary16 解码逐位比较——63488 个全等。这个结论很强：展开方向没有边界问题。
- **`float → half` 不能全枚举**，只能抽样。取随机位型、取 2 的整数次幂附近的临界点（`1023.5`、`1024.5`、`2047.5` 这些正好落在中点的值）、取 ±70000 附近的超范围值，几十万样本对上"最近、偶数优先"的参考实现，逐一相同。

抽样里最值得注意的是**中点**那一类。`51056` 恰好落在半精度两个相邻值 `51040` 与 `51072` 的正中间（间距 32），这个值单精度能精确表示，压成半精度必须是平局。它的保留末位是 571（奇数），于是走 `gr == 3` 的进位分支，落到 572（偶数）——实测两者一致。反过来 `1.00048828125` 的保留末位是 0（偶数），走 `gr == 1 && s == 0` 的"不动"分支。**两个都是平局，一个进位一个不进，区别只在末位奇偶**，这正是"取偶"两个字的全部内容。

这类值只在"单精度能精确表示一个半精度中点"时出现。在正规区，它的形态很固定：尾数最低 13 位恰好是 `0x1000`（只有舍入位置 1、下面全零）。次正规区还要先经过右移对齐，此刻的判据要看右移之后那 13 位。数量不多但分布在整个值域，用随机大样本很难撞上，必须专门构造。

这也是"精度损失是确定性的"这句话的技术含义：不是"大约掉 0.05%"，而是"每个输入都有一个确定的、与硬件无关的输出位型"，前提是各条编译路径都正确实现了同一条舍入规则。

### 第七步：halfvec_out 先摊回 float

```c
	buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
	ptr = buf;

	AppendChar(ptr, '[');

	for (int i = 0; i < dim; i++)
	{
		if (i > 0)
			AppendChar(ptr, ',');

		/*
		 * Use shortest decimal representation of single-precision float for
		 * simplicity
		 */
		AppendFloat(ptr, HalfToFloat4(vector->x[i]));
	}
```

缓冲公式与 `vector_out` **逐字符相同**：`16 * dim + 3`。理由是每个元素摊成 `float` 之后最坏还是 15 字节文本，上限与 `vector` 一致。注释里那句 `for simplicity` 是全部解释——它没有为半精度单独实现一套最短十进制。

代价是输出比必要长度长。`0.6` 这个半精度值的精确十进制是 `0.60009765625`，能让它读回同一个 `half` 的最短十进制就是 `0.6`（1 位有效数字）；但要读回同一个 `float`，最短是 `0.60009766`（8 位）。`halfvec_out` 打的是后者。同理 `0.7998046875` 这个半精度值能用 `0.8` 读回，输出却是 `0.7998047`。所以：

- `SELECT '[0.6]'::halfvec` 输出 `[0.60009766]`，不是 `[0.6]`——尽管 `[0.6]` 再插回去会得到同一个值。
- `SELECT '[1.23456]'::halfvec` 输出 `[1.234375]`；这一串恰好是 7 位，因为它的精确十进制就是 7 位（能读回同一个 `half` 只需 `1.234`）。
- `SELECT l2_normalize('[3,4]'::halfvec)` 输出 `[0.60009766,0.7998047]`：一个 8 位、一个 7 位，同一个向量里长度不齐。**文本长度不是一个稳定指标**，别拿它当"精度够不够"的判据。

代价换来的是三处一致：`vector_out`、`halfvec_out`、`sparsevec_out` 共用同一个 `AppendFloat` 宏与同一个长度常量。a02 里那条"输出不随 `extra_float_digits` 变化"的性质，在这里同样成立。

### 第八步：InitHalfVector 只换了 SIZE 宏

```c
HalfVector *
InitHalfVector(int dim)
{
	HalfVector *result;
	Size		size;

	size = HALFVEC_SIZE(dim);
	result = (HalfVector *) palloc0(size);
	SET_VARSIZE(result, size);
	result->dim = dim;

	return result;
}
```

与 `InitVector` 逐行对应，只有 `size` 的算法不同（`8 + 2 * dim` 对 `8 + 4 * dim`）。`palloc0` 保证 `unused` 与所有未写满的元素都是 0；`SET_VARSIZE` 写的是**含头总长**，不是元素个数——这两个数在半精度上差得更远（16000 维时 32008 对 16000），混用会让 `varlena` 层读到错误边界。

### 第九步：两个方向的转换函数

```c
FUNCTION_PREFIX PG_FUNCTION_INFO_V1(vector_to_halfvec);
Datum
vector_to_halfvec(PG_FUNCTION_ARGS)
{
	Vector	   *vec = PG_GETARG_VECTOR_P(0);
	int32		typmod = PG_GETARG_INT32(1);
	HalfVector *result;

	CheckDim(vec->dim);
	CheckExpectedDim(typmod, vec->dim);

	result = InitHalfVector(vec->dim);

	for (int i = 0; i < vec->dim; i++)
		result->x[i] = Float4ToHalf(vec->x[i]);

	PG_RETURN_POINTER(result);
}
```

四个要点：

1. **用的是带检查的 `Float4ToHalf`**。转换函数没有原文可以回显，所以它必须自己负责"值超出半精度"这件事——这正是第三步里那段 `palloc` 加 Ryu 格式化的用武之地。
2. **`CheckDim` 与 `CheckExpectedDim` 都调**。前者守 1 到 16000，后者对 typmod；但 `vec->dim` 已经过了 `vector` 自己的校验，所以 `CheckDim` 在这里其实是恒真的。留着它是因为这个函数是"从别的类型进来"的入口，不该假定上游一定合法。
3. **反方向永远不报越界**。`halfvec_to_vector` 用 `HalfToFloat4` 逐元素展开，半精度的任何有限值都在单精度范围内，所以函数体里没有任何范围检查，只有维度检查。这条不对称是"窄化要查、放宽不查"的直接体现。
4. **两个方向的 cast 等级也不同**：

```sql
CREATE CAST (halfvec AS vector)
	WITH FUNCTION halfvec_to_vector(halfvec, integer, boolean) AS ASSIGNMENT;

CREATE CAST (vector AS halfvec)
	WITH FUNCTION vector_to_halfvec(vector, integer, boolean) AS IMPLICIT;
```

`vector → halfvec` 是 **IMPLICIT**，`halfvec → vector` 是 **ASSIGNMENT**。方向看起来反了——通常"会丢信息"的方向该更保守——但这里的取舍是：`halfvec` 是推荐的省空间类型，让 `vector` 值能直接喂进 `halfvec` 列/参数，用户才不用到处写 `::halfvec`。代价是**隐式窄化**：一条 `INSERT ... SELECT` 或一个函数调用可以在没有任何显式标记的情况下把 1536 维单精度压成半精度，而 `65520` 这样的值会在运行时报错。想避免意外，就在目标列上写清 `halfvec(dim)`，让 typmod 参与校验。

### 第十步：二进制格式不走内存布局

`halfvec_send` 里每个元素过一遍 `pq_sendhalf`：

```c
static void
pq_sendhalf(StringInfo buf, half h)
{
	union { half h; uint16 i; } swap;

	swap.h = h;
	pq_sendint16(buf, swap.i);
}
```

注意这个 union：它把 `half` 与 `uint16` 叠在一起，然后按 16 位整数发出去。**不管 `half` 编译期是 `_Float16` 还是 `uint16`，线上字节都一样**——因为 binary16 的位型就是那 16 个位，`_Float16` 的内存表示也只是这 16 个位。`halfvec_recv` 那边用对称的 `pq_getmsghalf` 读回来。

于是二进制格式与内存布局的关系是"值相同、形态不同"：`dim` 与 `unused` 是显式按 `int16` 写的（走过 `pq_sendint16` 的字节序协商），元素是原样 16 位；相比内存里那块 `8 + 2 * dim` 的缓冲，少了 `vl_len_`，其余逐字节对应。`recv` 还多一步 `unused != 0` 的检查——内存布局里 `unused` 是保留位，线上格式里它成了"协议对齐的哨兵"。

### 第十一步：算术与归一化的溢出闸门

`halfvec` 支持 `+`、`-`、`*`、`||`，每条都遵循同一套写法：先算，再扫一遍检查。

```c
	for (int i = 0, imax = a->dim; i < imax; i++)
		rx[i] = Float4ToHalfUnchecked(HalfToFloat4(ax[i]) + HalfToFloat4(bx[i]));

	/* Check for overflow */
	for (int i = 0, imax = a->dim; i < imax; i++)
	{
		if (HalfIsInf(rx[i]))
			float_overflow_error();
	}
```

三个细节：

- **用 `Unchecked` 而不是 `Float4ToHalf`**。因为这里不能"遇到第一个越界就报错"——算术的结果是整条向量，报错前先算完更简单；更重要的是乘法还要查下溢，而 `Float4ToHalf` 只管上溢。
- **乘法多查一条下溢**：`if (HalfIsZero(rx[i]) && !(HalfIsZero(ax[i]) || HalfIsZero(bx[i]))) float_underflow_error();`。两个非零数乘出零，说明结果掉进了半精度的次正规区以下。这条检查只在 `*` 里有，`+` 与 `-` 没有——两个非零数相减得零是正常结果，相乘得零才是精度被吃光。
- **归约用 double 累加**。`halfvec_l2_normalize` 先用 `double` 求平方和、开方，再逐元素除以范数、压回 `half`，最后扫一遍 `HalfIsInf`。这里不用 `Float4ToHalf` 是因为除法的结果理论上不会越界（单位向量每维 ≤ 1），但浮点世界里"理论上"要靠 `HalfIsInf` 兜底。

### 第十二步：为什么 IVFFlat 的中心不用 Float4ToHalf

同一次 k-means 迭代里，样本回写与中心回写走的是两条路：

```c
static void
HalfvecUpdateCenter(Pointer v, int dimensions, float *x)
{
	...
	for (int i = 0; i < dimensions; i++)
	{
		float		value = x[i];

		if (value > HALF_MAX)
			value = HALF_MAX;
		else if (value < -HALF_MAX)
			value = -HALF_MAX;

		vec->x[i] = Float4ToHalfUnchecked(value);
	}
}
```

中心点**截断到 ±65504 而不是报错**。理由是中心是浮点累加再除以计数的结果，它的数值范围由样本决定，但"中心略微超出范围"不应该让整个 `CREATE INDEX` 失败——截断到边界仍然给出一个可用的聚类中心，而报错会让索引根本建不起来。`HALF_MAX` 这个宏在这里第一次被真正用到：它的存在意义就是"截断时有个权威上界"，而不是给转换函数做比较。

样本侧则相反：`HalfvecSumCenter` 把 `half` 累加进 `float` 数组，`HalfvecItemSize` 返回 `HALFVEC_SIZE(dimensions)`——索引条目与表里的值同构，所以半精度省下的空间在索引里也省了。

## 一次操作里数据怎么变

拿 `SELECT '[1.23456,65519,1e-8,0.6]'::halfvec(4)` 走一遍：

| 步 | 动作 | `pt` 指向 | `x[]` 与 `dim` | 谁在动 |
|---|---|---|---|---|
| 0 | 进入 `halfvec_in`，栈上开 32000 字节 | `[` | `dim = 0`，`x[]` 未初始化 | 类型输入机制 |
| 1 | 跳过空白、确认 `[`、跳过空白 | `1` | 同上 | `halfvec_isspace` |
| 2 | `strtof` 解出 `1.23456`（`float`） | `,` | 临时 `val = 1.23456f` | `strtof` |
| 3 | `Float4ToHalfUnchecked` 压成 `0x3CF0` | `,` | `x[0] = 1.234375`，`dim` 仍 0 | 位运算/硬件 |
| 4 | 范围条件两条都不成立，`CheckElement` 通过 | `,` | `dim = 1` | 两道检查 |
| 5 | `strtof` 解出 `65519`，压成 `0x7BFF` | `]` | `x[1] = 65504` | 舍入到最大有限值 |
| 6 | `HalfIsInf(x[1])` 为假（`0x7BFF` 是有限值） | `]` | `dim = 2` | 范围检查放行 |
| 7 | `strtof` 解出 `1e-8`，`errno == ERANGE`，压成 `0x0000` | `,` | `x[2] = 0`，`dim = 3` | 下溢放行 |
| 8 | `strtof` 解出 `0.6`，压成 `0x38CD` | `]` | `x[3] = 0.60009765625`，`dim = 4` | 最近舍入 |
| 9 | 见 `]`，`break`，收尾只允许空白 | `\0` | 不变 | 循环出口 |
| 10 | `CheckDim(4)` 与 `CheckExpectedDim(4, 4)` | `\0` | 不变 | 两道维度检查 |
| 11 | `InitHalfVector(4)` → `palloc0(16)` | `\0` | 堆上 16 字节，头为 `16 / 4 / 0` | `HALFVEC_SIZE` |
| 12 | 逐元素搬运 `half` | `\0` | `result->x[0..3]` 被覆盖 | 最后一次 `for` 循环 |

压成三句话：

**第 2 到第 8 步，每个元素都在 `strtof` 之后立刻被压成 16 位。** 临时数组里躺的已经是半精度值，不是 `float`。这一步的位置决定了整条链路的误差结构：范围检查看的是压缩结果，`CheckElement` 看的是压缩结果，错误消息里引的却是原文——三处各取所需。

**第 5 步与第 7 步是两个方向的边界，处理方式相反。** `65519` 落在半精度最大有限值之上、Inf 之下，最近舍入把它压到 `65504`，**不报错**；`65520` 越过中点，舍入成 Inf，**报错**。`1e-8` 比最小次正规数的一半还小，舍入成 0（负数则是 `-0`），**不报错**。三条规则的共同点是"看结果，不看输入"：判据永远是压完之后那个 16 位字。

**第 11 到第 12 步之间所有权转移，且缓冲只有一半大。** 与 `vector_in` 的差别是 `palloc0(16)` 而不是 `palloc0(24)`：16000 维时是 32008 对 64008。栈上那块也减半：32000 对 64000。**半精度省内存这件事，在解析路径上就已经省下来了。**

### 反向走一遍：halfvec 到 vector

`SELECT '[0.60009766,0.7998047]'::halfvec::vector` 的过程简单得多：`halfvec_to_vector` 逐元素 `HalfToFloat4`，值变成 `0.60009765625` 与 `0.7998046875`，缓冲从 `8 + 2n` 扩成 `8 + 4n`。没有舍入、没有范围检查、不可能失败（除了维度不符）。

有意思的是**这条路径上的文本变化**：源头 `'[0.6,0.8]'`，中间 `halfvec` 的文本是 `[0.60009766,0.7998047]`，转成 `vector` 之后的文本是 `[0.60009766,0.7998047]`——一模一样。因为两个半精度值都是单精度可精确表示的，摊回 `float` 之后的最短十进制没有变长也没有变短。**只有在半精度值不是"单精度最短表示恰好等于半精度最短表示"时，两次输出才会不同**，而这类情况需要该值在十进制上"更像半精度"才会出现，实际很少见。

### 为什么不能在 halfvec_in 里省掉那一刀范围检查

有人会想：`Float4ToHalfUnchecked` 已经把超范围变成 Inf 了，紧跟着的 `CheckElement` 不就报 `infinite value not allowed` 了吗？为什么还要多一条 `HalfIsInf(x[dim]) && !isinf(val)`？

因为两条消息说的不是同一件事，而用户需要的是后一条。`'[65520]'::halfvec` 的正确诊断是"这个数超出半精度范围，最大 65504"；如果只剩 `CheckElement`，用户看到的是"无穷不允许"，然后去检查自己是不是写了 `Infinity`——查半天发现没写。**入口检查的职责不只是拦下坏数据，还要把"坏在哪一层"说清楚**：`strtof` 溢出了是一层，单精度装得下半精度装不下是另一层。

反过来说，这条检查也用不上 `Float4ToHalf`：`halfvec_in` 有原文在手，直接 `pnstrdup` 那一段字符比格式化一个 `float` 更准确、更省事。两处检查因此长得不一样，但触发条件与错误码完全相同。

## 关键取舍

### 取舍一：用 11 位有效位换一半工作集

放弃的是精度：尾数从 23 位掉到 10 位，相对误差上限 2⁻¹¹，十进制约 3.3 位有效数字。`0.6` 变成 `0.60009766`，`1/3` 变成 `0.333251953125`。

换来的是每维 2 字节。在 1536 维、200 万行的规模上，这是 6 GB 与 3 GB 的差别，直接决定能不能把索引与热数据装进同一台机器。**这笔交易的关键在于误差是"每维独立的、有界的、确定性的"**：它不随向量长度累积（累加在 `float` 里做），也不随查询次数漂移（没有随机舍入）。如果误差会累积，半精度在 1536 维上根本不能用——正因为不会，它才成为推荐配置。

### 取舍二：入口就压，而不是惰性保存

放弃的是"原始 `float` 值"。一旦写进 `halfvec` 列，那 13 位尾数就永久没了，`::vector` 转回来也拿不回 `0.6`，只有 `0.60009765625`。想保留原始精度只能另存一列 `vector` 或者存原始文本。

换来的是三重简化：存储减半（这是目的）、距离函数的输入类型单一（不需要"可能是 float 也可能是 half"的分支）、以及**误差只发生一次**。如果惰性保存、在计算时才压，那么同一个值参与 N 次查询就会被压 N 次，每次的舍入点都一样——结果相同，但每次都付转换开销；更麻烦的是索引里的条目必须提前压（否则页装不下），于是表里 `float`、索引里 `half`，同一个值在两条路径上会有两份不同的位型。**入口压死，是让"库里的值"与"索引里的值"永远是同一个位型的唯一办法。**

### 取舍三：文本输出走 float 的最短往返，而不是 half 的

放弃的是文本长度。`0.6` 只需要 3 个字符，输出是 `0.60009766`（10 个字符）；`0.8` 只需要 3 个，输出是 `0.7998047`（9 个）。在 `pg_dump` 与逻辑复制的场景里，这是实打实的字节数——一张 200 万行、1536 维的表，每个元素多出五到七个字符，文本导出就能差出几 GB。

换来的是三类型共用一套输出算术：同一个 `16 * dim + 3` 的缓冲公式、同一个 `AppendFloat` 宏、同一条"输出不随 `extra_float_digits` 变化"的性质。若为 `halfvec` 单独实现 binary16 的最短十进制，要引入第二套 Ryu 变体（binary16 的区间更窄、次正规更多），而换来的只有文本变短——**文本不是 `halfvec` 的存储格式**，它只在导出与人工查看时出现。这笔交易在实现成本上完全划算。

### 取舍四：类型上限不动，索引上限用乘数表达

放弃的是"类型上限跟着索引上限走"的直觉。`HALFVEC_MAX_DIM` 保持 16000 与 `VECTOR_MAX_DIM` 相同，索引侧的上限则写成 `HNSW_MAX_DIM * 2`——同一个数字 4000 出现在两个索引类型里，而类型系统完全不知道它。

换来的是两个上限各自独立演进：类型上限由 `int16` 与栈上数组决定（改它要动解析器），索引上限由"8 KB 页装几条"决定（改它只动一个结构体字段）。**如果硬把两者绑成一个常量，那么"想给索引加一档"就得动类型定义**，而这会连带影响文本解析的栈用量。乘数写法看起来像魔法数字，实际上是把"每维字节数"这个中间量显式写了出来：`2000 × 4 = 8000` 与 `4000 × 2 = 8000`，两个上限背后是同一页。

### 取舍五：half 可以是裸 uint16

放弃的是"用语言类型表达语义"。在主流构建下 `half` 是 `uint16`，`Result->x[i]` 里躺的是位型，任何直接对它做 `+` 的代码都会编译失败或算错——所以所有算术都必须先 `HalfToFloat4`、再算、再压回去。

换来的是不依赖编译器是否支持 `_Float16`。GCC 12 之前 x86-64 上没有 `_Float16`，MSVC 的支持时间更晚，而 pgvector 要支持一大堆 PG 版本与编译器组合。**把"16 位浮点"降级成"16 个位 + 一组转换函数"，是用可移植性换表达力**——代价是每条算术都得写三遍（`#ifdef FLT16_SUPPORT` 的直算版本 + 展开再压的版本），收益是任何 C99 编译器都能编出正确的二进制。

## 边界与常见误解

**误解一：以为 `halfvec` 最多 4000 维。** 类型上限是 16000（`HALFVEC_MAX_DIM`），4000 是 **HNSW/IVFFlat 索引**的上限（`HNSW_MAX_DIM * 2` 与 `IVFFLAT_MAX_DIM * 2`）。`halfvec(8000)` 的列完全合法、能存能算，只是建不了索引。README 里"half-vec up to 4,000 dimensions"说的是索引那一节，被到处转述成了类型上限。判别方法很简单：报错消息里写 `halfvec cannot have more than 16000 dimensions` 是类型，写 `column cannot have more than 4000 dimensions for hnsw index` 是索引。

**误解二：以为 `'[65520]'::halfvec` 会存成无穷。** 它在入口就报 `"65520" is out of range for type halfvec`。判据是 `HalfIsInf(x[dim]) && !isinf(val)`——压完之后是 Inf、但原文不是 Inf，说明是"半精度装不下"。而 `'[65519]'::halfvec` **不报错**，安静地存成 `[65504]`：65519 在半精度最大有限值 65504 与下一个格点（Inf）之间，最近舍入落在 65504 上。**65504 到 65520 之间是一条只报一半的窄带**，跨过去才失败。

**误解三：以为 `1e-8` 会报错。** 它存成 0（负数存成 `-0`）。`1e-8` 小于半精度最小次正规数 2⁻²⁴ ≈ 5.96e-8 的一半（2⁻²⁵ ≈ 2.98e-8），最近舍入就是零。这跟 `vector` 的下溢处理一致：`errno == ERANGE` 只有在上溢时才报错。`'[1e-7]'::halfvec` 则是另一回事——它落在次正规区（`0x0002`），能存下，值约 `1.19e-7`。

**误解四：以为输出 `1.234375` 说明半精度有 7 位有效数字。** `1.234375` 是那个半精度值的**精确**十进制（二进制有限小数），不是"7 位精度"。同一个类型在 `0.6` 上只能给出 `0.60009766`，而真实可分辨的位数约 3.3 位。**文本长度由值决定，不由类型决定**：`65504` 是 5 位、`5.9604645e-08` 是 8 位，都在描述同一套 11 位有效位。判断精度要看"相邻两个半精度值差多少"，别看输出字符串多长。

**误解五：以为 `half` 就是 `_Float16`。** 它在主流构建（x86-64、现代 GCC、未加 `-mf16c`）下是 **`uint16`**，因为 `HALFVEC_DISPATCH` 一旦成立就会把 `FLT16_SUPPORT` 关掉，`half` 走 `uint16` 分支，逐元素转换是 `src/halfutils.h` 里的手写位运算。只有编译器认识 `_Float16` **且**没有开 dispatch 时才是真类型。三种组合下内存布局完全相同（都是 2 字节），不同的只有转换实现。

**误解六：以为 `vector → halfvec` 的 cast 是 ASSIGNMENT。** 实际是 `IMPLICIT`，反向 `halfvec → vector` 才是 `ASSIGNMENT`。所以往 `halfvec` 列写 `vector` 值不需要显式转换——包括 `INSERT ... SELECT`、函数参数、以及更隐蔽的复合表达式。这条设计的前提是"`halfvec` 是推荐类型，别让用户到处写 cast"，代价是**隐式窄化**：`65520` 这样的值会在运行时炸，而 SQL 语句里一个 `::` 都没有。

**误解七：以为精度损失会在读取时继续发生。** 不会。写入时压一次，之后每次读、每次算、每次转 `vector` 都是精确展开。`half → float` 是无损映射（指数更宽、尾数更长），所以 `l2_distance` 的输入误差只有存储那一次舍入，转换本身不加新误差。这也是"半精度可以用"的根本原因：如果每次转换都再掉一位，1536 维早就崩了。

**误解八：以为 `a01` 里那个 `VECTOR_DIM` 宏在 `halfvec` 上也存在。** 全仓没有 `VECTOR_DIM` 宏，也没有 `HALFVEC_DIM` 宏；维数上限是两个 `#define` 常量（`VECTOR_MAX_DIM` / `HALFVEC_MAX_DIM`，都是 16000），运行时维数是结构体里的 `int16 dim` 字段。写代码时想取维数用 `vector_dims()`（SQL）或读 `->dim`（C），别去猜宏名。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/halfvec.h` | `HalfVector` | 四段布局：`vl_len_` / `dim` / `unused` / `x[]` |
| `src/halfvec.h` | `HALFVEC_SIZE` | `offsetof` 起算的 `8 + 2 * dim`，与 `VECTOR_SIZE` 只差 `sizeof` |
| `src/halfvec.h` | `HALFVEC_MAX_DIM` | 16000，栈上数组与循环闸门共用 |
| `src/halfvec.h` | `half` | 条件编译宏：`_Float16` 或 `uint16` |
| `src/halfvec.h` | `HALF_MAX` | 65504，IVFFlat 中心点截断的上界 |
| `src/halfutils.h` | `Float4ToHalfUnchecked` | 三条实现：F16C 指令 / `_Float16` 转换 / 手写位运算 |
| `src/halfutils.h` | `Float4ToHalf` | 带检查版本，越界时用 Ryu 格式化错误消息 |
| `src/halfutils.h` | `HalfToFloat4` | 展开方向，全位型无损 |
| `src/halfutils.h` | `HalfIsNan` / `HalfIsInf` / `HalfIsZero` | `FLT16_SUPPORT` 下走 `isnan`/`isinf`，否则查位型 |
| `src/halfvec.c` | `halfvec_in` | `strtof` 后立刻压、两条范围条件、收尾搬进 `InitHalfVector` |
| `src/halfvec.c` | `halfvec_out` | 摊回 `float` 后走最短往返，缓冲与 `vector_out` 同式 |
| `src/halfvec.c` | `InitHalfVector` | `palloc0(HALFVEC_SIZE(dim))` + `SET_VARSIZE` + `dim` |
| `src/halfvec.c` | `vector_to_halfvec` | 用带检查的 `Float4ToHalf`，窄化唯一会失败的转换 |
| `src/halfvec.c` | `halfvec_l2_normalize` | `double` 累加范数、统一压回、`HalfIsInf` 兜底 |
| `src/halfvec.c` | `CheckElement` | `HalfIsNan`/`HalfIsInf` 两个出口，消息里写 `halfvec` |
| `src/halfvec.c` | `CheckDim` | 1 到 16000，与 `halfvec_in` 循环顶部那道闸门分工不同 |
| `src/vector.c` | `halfvec_to_vector` | 逐元素 `HalfToFloat4`，无范围检查 |
| `src/halfutils.c` | `HalfvecInit` | `_PG_init` 里调用，默认函数指针 + 运行时换 F16C/SVE2 |
| `src/halfutils.c` | `HalfvecL2SquaredDistanceDefault` | 默认实现，逐元素 `HalfToFloat4` 后按 `float` 累加 |
| `sql/vector.sql` | `halfvec_in` | `CREATE TYPE halfvec` 里的 `INPUT`（`STORAGE = external`） |
| `sql/vector.sql` | `vector_to_halfvec` | `CREATE CAST (vector AS halfvec) ... AS IMPLICIT` |
| `sql/vector.sql` | `halfvec_to_vector` | `CREATE CAST (halfvec AS vector) ... AS ASSIGNMENT` |

## 参考

- [pgvector 官方仓库](https://github.com/pgvector/pgvector)：`src/halfvec.h` 的类型与宏定义、`src/halfutils.h` 的三条转换实现、`src/halfvec.c` 的 I/O 与转换函数。
- [halfvec 的回归测试期望输出](https://github.com/pgvector/pgvector/blob/master/test/expected/halfvec.out)：本文所有数值（`[1.234375]`、`[65504,-65504]`、`[0,-0]`、`[0.60009766,0.7998047]`）与错误消息（`"65520" is out of range for type halfvec`）都出自这里。
- [类型转换的回归测试](https://github.com/pgvector/pgvector/blob/master/test/expected/cast.out)：`vector → halfvec` 与 `halfvec → vector` 两个方向的边界用例，含 `[65520]`、`[1e-8]` 与 typmod 不符。
- [half-precision floating-point format](https://en.wikipedia.org/wiki/Half-precision_floating-point_format)：binary16 的 1+5+10 位划分、偏置 15、最大有限值 65504、最小次正规数 2⁻²⁴。
- [IEEE 754](https://en.wikipedia.org/wiki/IEEE_754)：最近舍入与"平局取偶"的规范定义，对应 `gr == 3 || (gr == 1 && s != 0)` 那三行。
- [pgvector README：Halfvec Type](https://github.com/pgvector/pgvector#halfvec-type)：`2 * dimensions + 8` 的存储公式与"最多 16,000 维"的类型说明；索引上限 4,000 维另见索引小节。
- [PostgreSQL 文档：CREATE CAST](https://www.postgresql.org/docs/current/sql-createcast.html)：`IMPLICIT` 与 `ASSIGNMENT` 两个等级在哪些位置被自动使用。

## 与主核 / AI 的关系

主核的向量列目前是定长 `float[dim]`，没有半精度表示。对照这一页，五条工程启示：

1. **"每维多少字节"要作为一个显式的中间量存在，不要硬编码成上限。** `2000 × 4` 与 `4000 × 2` 是同一页的两种填法。写索引维度上限时如果能写成"每页字节数 ÷ 每维字节数"，那么加一种元素类型就是加一行配置，而不是改一个魔法常量——后者一定会漏掉某个分支，症状是"新类型建索引时上限莫名其妙是旧类型的值"。

2. **窄化转换的唯一失败点必须被说清楚，而不只是被拦住。** `halfvec_in` 用原文拼消息、`Float4ToHalf` 用格式化后的值拼消息，两条消息模板相同、来源不同。工程上这意味着"错误消息的输入来自哪一层"是一个要显式决定的接口：有原文时用原文（准），没原文时用规范化后的值（可读但不准）。

3. **"展开无损、压缩有损"是一条要写进文档的单向性质。** 因为 `half → float` 无损，距离函数可以放心在 `float` 里算；因为 `float → half` 有损，所有写入路径都必须带检查。把这条单向性写成契约，读者才不会问"检索时会不会再掉精度"。反过来，如果哪天引入一种"展开也有损"的表示（比如查表量化），这条契约就得重新论证。

4. **确定性比"更小的误差"更重要。** 半精度不是误差最小的选择（`bfloat16` 尾数更少但有更宽的指数，`int8` 量化误差更大但更省），它胜在"每个输入有唯一确定的输出位型、与硬件无关"。任何会被写进索引的结构，都应该优先保证"同一次输入永远得到同一位型"——否则同一份数据在两台机器上建出的索引不可比，而这在分布式场景里是灾难。

5. **文本表示不是存储，别为它牺牲通用性。** `halfvec_out` 输出比必要长两三位，换来三种类型共用一套最短十进制算术。做导出/序列化设计时先问一句："这个文本会被谁读？"答案是"人、`pg_dump`、别的数据库"——三者都不在意多两位，而在意"能不能读回"。反过来，如果文本被当成缓存键或哈希输入，那多出来的位就是 bug 而不是取舍。
