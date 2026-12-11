---
project: pgvector
feature: vector-varlena
title: vector：varlena 头加维度加 float 数组的可变长存储
page_type: feature
schema_version: 2
refs:
  - path: src/vector.h
    symbols: [Vector, VECTOR_SIZE, VECTOR_MAX_DIM, DatumGetVector]
  - path: src/vector.c
    symbols: [InitVector, vector_in, vector_out, vector_typmod_in, vector_recv, vector_send, CheckDim]
  - path: src/halfvec.h
    symbols: [HalfVector, HALFVEC_SIZE, half]
  - path: src/sparsevec.h
    symbols: [SparseVector, SPARSEVEC_SIZE, SPARSEVEC_VALUES]
  - path: src/ivfflat.h
    symbols: [IvfflatListData, IVFFLAT_LIST_SIZE]
  - path: sql/vector.sql
    symbols: [vector_in, vector_typmod_in, external]
---

# vector：varlena 头加维度加 float 数组的可变长存储

## 先讲个场景

你在做一个商品向量检索库，模型吐 1536 维的 float。按直觉，这不过是一列普通的浮点数组：建表时写 `embedding vector(1536)`，插入时写 `'[0.1, 0.2, ...]'`，查询时算个距离。整条链路上没有任何一处需要你操心"这条数据在磁盘上占几个字节"。

问题是 PostgreSQL 的行存储不是这么工作的。它的堆表（heap）把一行的所有列**首尾相接拍平在同一个元组里**，元组又必须塞进一个 8 KB 的页。于是"一列有多长"必须在读取时就能算出来——你不能靠"这个类型固定 4 字节"或者"看表定义里的 1536"，因为同一个列里允许出现不同维度的值，而且 1536 个 float 就是 6 KB，已经逼近页容量。**变长、能超过一页、还要能被 TOAST 机制单独搬到行外**，这三个条件一起把"普通数组"这条路堵死了。

PostgreSQL 对此的答案是 varlena：一种"长度写在值自己的开头"的变长类型约定。任何满足这个约定的类型都能享受一整套现成的基础设施——TOAST、逻辑复制、二进制 `COPY`、`pg_column_size`、按值比较的排序。`vector` 就是照着这个约定做的一个类型：开头 4 字节是 varlena 长度头，紧跟 2 字节维数、2 字节保留位，然后是 `dim` 个 float。

这一页要讲的，就是这 8 个字节的头怎么和后面的浮点数组拼成一个自描述的值，以及这个拼法带来了哪些必须遵守的纪律。最要紧的一条：**读 `x[i]` 之前必须先把值 detoast 成 4 字节头形态**。源码里所有入口都用 `DatumGetVector` 而不是 `(Vector *) DatumGetPointer(datum)`——这不是风格偏好，是唯一正确的读法。搞混这一次，小向量会读到错位的浮点数，大向量会读到 TOAST 指针里的垃圾，而且两者都不会报错。

## 一句话职责

`Vector` 把「4 字节 varlena 长度头 + 2 字节维数 + 2 字节保留位 + `dim` 个 float」拼成一个自描述的变长值，让 PostgreSQL 的行存储、TOAST 与索引都能在不认识"向量"这个概念的前提下搬运它；长度由 `VECTOR_SIZE(dim)` 一次算出，维数由头里的 `dim` 字段给出，元素区永远是紧跟在头后面的 `dim * 4` 字节。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实的工程约束：

1. **一列里的值可以长短不一，而读取端不需要外部元数据**。表定义 `vector` 不带维度时，同一列可以存 3 维也能存 1536 维。读一行拿到的只是一个 `Datum`，要判断"这条有几个 float"只能靠值自己说——`Vector` 头里的 `dim` 就是那句话。索引页里同样如此：HNSW 的元素元组把向量体原样 `memcpy` 进去，读回来时依然靠值头的 `dim` 定位。
2. **超过一页的值能被子系统搬走**。1536 维是 6152 字节，16000 维是 64008 字节。TOAST 机制看到"值以 varlena 头开头"就知道可以把它切块搬到附属表、在行内只留一个 18 字节的指针。`vector` 自己一行代码都不用写，因为它遵守了 varlena 约定。
3. **二进制协议与文本协议都只要一份实现**。`COPY ... WITH (FORMAT BINARY)`、逻辑复制、客户端驱动的批量装载，走的都是 `vector_send`/`vector_recv` 这一对。它们的字节布局刻意**不**等于内存布局（没有 varlena 头，维数用 `int16` 显式发出），所以跨版本、跨架构都不依赖内存对齐。

### 它不解决什么

四条明确的边界：

- **不负责压缩**。`STORAGE = external` 的意思是"允许搬到行外，但不尝试压缩"。浮点数组压缩率本来就差，压了白花 CPU；这个选择在 0.6.0 版本从 `extended` 改过来，改的就是这一件事。想要压缩得自己 `ALTER COLUMN ... SET STORAGE extended`，代价是每次读都多一次解压。
- **不做维度约束的强制执行**。`vector(3)` 里的 3 存在 `atttypmod` 上，`vector` 类型本身对"这一列该是几维"一无所知。约束发生在输入函数拿到 `typmod` 参数的那一刻，以及 `vector()` 转换函数被调用时。绕开这两条路（比如在 C 里直接 `InitVector`）就没有任何校验。
- **不保证顺序无关的相等**。`vector_cmp` 先逐元素比、比完再比维度，与 PostgreSQL 数组的比较规则一致；`NaN` 和 `Infinity` 在入口就被拒绝，所以不存在"NaN 不等于自己"这类排序坑——代价是表达不了缺失分量。
- **不负责索引侧的容量上限**。值本身能存到 16000 维，但 HNSW 和 IVFFlat 只到 2000 维。这个上限不在 `vector.h` 里，在 `hnsw.h` 与 `ivfflat.h` 里，是"索引元组要塞进一个 8 KB 页"推出来的，跟存储格式无关。

### 上下游是谁

- **上游**：`vector_in` 把文本解析成 `float` 数组再调 `InitVector`；`vector_recv` 从二进制流读；`array_to_vector` 从 `int4[]`/`float8[]`/`float4[]`/`numeric[]` 转；`halfvec_to_vector` 与 `sparsevec_to_vector` 从兄弟类型转。
- **下游**：所有距离函数（`l2_distance`、`inner_product`、`cosine_distance` 等）拿到 detoast 后的 `Vector *` 直接读 `->x`；HNSW/IVFFlat 的构建与扫描把整条值 `memcpy` 进索引页或图节点。
- **邻居**：`halfvec` 与 `sparsevec` 是同一个约定的两个变体，头一样、元素宽度或元素布局不同；`VarBit`（`bit` 类型）也是 varlena，但头后面是 `int32 bit_len` 加位串，元素按位而非按字节。

<figure class="wiki-viz" data-viz="vector-layout" data-kind="struct-layout" data-title="Vector 的四个字段与偏移：8 字节头之后才是 float 数组"></figure>

## 数据结构长什么样

### 声明原文

`src/vector.h` 里这个结构体一共四行，一个字节都不多：

```c
typedef struct Vector
{
	int32		vl_len_;		/* varlena header (do not touch directly!) */
	int16		dim;			/* number of dimensions */
	int16		unused;			/* reserved for future use, always zero */
	float		x[FLEXIBLE_ARRAY_MEMBER];
}			Vector;
```

四段的偏移是编译器按对齐规则排出来的，不是手写的：`vl_len_` 占 0 到 3，`dim` 占 4 到 5，`unused` 占 6 到 7，`x` 从 8 开始。`float` 要求 4 字节对齐，8 已经是 4 的倍数，所以头尾之间**没有 padding**。这就是为什么 `offsetof(Vector, x)` 正好等于 8，而不是 12 或 16。

`FLEXIBLE_ARRAY_MEMBER` 是一个空宏，`float x[]` 不占结构体尺寸，只提供一个"从偏移 8 开始"的类型化地址。`sizeof(Vector)` 因此是 8，但这个值没有意义——真正的长度必须用 `VECTOR_SIZE(dim)` 算。

### VECTOR_SIZE 为什么从 offsetof 起算

```c
#define VECTOR_SIZE(_dim)		add_size(offsetof(Vector, x), mul_size(sizeof(float), _dim))
```

这个宏有三层讲究：

第一层，**起点是 `offsetof(Vector, x)` 而不是 `sizeof(int32) + sizeof(int16) * 2`**。两串数字现在都等于 8，但后者是"手算的常量"，将来有人给结构体加一个字段、或者改字段顺序，后者立刻变成错的值且没有任何编译错误，前者自动跟着走。同理终点也不是 `8 + 4 * dim`，而是让编译器自己算出 `x` 的位置。

第二层，**用 `add_size` 与 `mul_size` 而不是 `+` 和 `*`**。这两个函数在 PostgreSQL 里做的是"带溢出检查的算术"：一旦结果超过 `Size` 能表示的范围就 `ereport` 报错，而不是安静地回绕成一个小数字。为什么这一层非有不可——因为 `VECTOR_SIZE` 的返回值会直接喂给 `palloc`，如果 `mul_size` 那一步回绕了，`palloc` 会分出一小块内存，随后 `vector_in` 往里面写 `dim` 个 float，就是一次标准的堆溢出。`dim` 的来源是外部输入，这个检查不是防御性编程，是安全边界。

第三层，**`sizeof(float)` 而不是写死的 4**。C 标准不保证 `float` 是 4 字节，虽然现实中没见过别的。写 `sizeof` 让这个宏在任何 ABI 下都自洽——`halfvec.h` 里同一个位置写的是 `sizeof(half)`，而 `half` 在有的平台上定义为 `_Float16`、有的是 `uint16`，靠的就是这一层间接。

16000 维代进去：`8 + 4 * 16000 = 64008`。

### 三个兄弟类型的头对比

把 `Vector`、`HalfVector`、`SparseVector` 并排看，差异一目了然：

| 类型 | 头字段 | `offsetof` 元素区 | 每元素字节 | 单值大小 |
|---|---|---|---|---|
| `Vector` | `int32 vl_len_` + `int16 dim` + `int16 unused` | 8 | 4（`float`） | `8 + 4 * dim` |
| `HalfVector` | `int32 vl_len_` + `int16 dim` + `int16 unused` | 8 | 2（`half`） | `8 + 2 * dim` |
| `SparseVector` | `int32 vl_len_` + `int32 dim` + `int32 nnz` + `int32 unused` | 16 | 8（`int32` 索引 + `float` 值） | `16 + 8 * nnz` |

三个关键差异：

**维度字段的宽度不同。** `Vector` 与 `HalfVector` 用 `int16`，`SparseVector` 用 `int32`。这一条直接决定了三者的维度上限量级：`int16` 最大 32767，所以 `VECTOR_MAX_DIM` 定在 16000 是"在 16 位字段里安全放得下"的选择；`int32` 给了 `SPARSEVEC_MAX_DIM` 十亿的余量。**上限不是 varlena 逼出来的**——varlena 的 4 字节头有 30 位存长度，能表示将近 1 GB，64008 字节离它远得很。

**变长部分是一段还是两段。** `Vector` 的 `x[]` 是一段连续的 float；`SparseVector` 的 `indices[]` 后面还有一段 `values[]`，位置要靠 `SPARSEVEC_VALUES` 算：

```c
static inline float *
SPARSEVEC_VALUES(SparseVector * x)
{
	return (float *) (((char *) x) + offsetof(SparseVector, indices) + (x->nnz * sizeof(int32)));
}
```

这就是为什么 `SparseVector` 的 `SPARSEVEC_SIZE` 是**两个** `mul_size` 相加，而且写成 `static inline` 函数而不是宏——宏会对 `nnz` 求值两次。

**元素个数的含义不同。** `Vector` 的 `dim` 既是"逻辑维度"又是"元素个数"，两者恒等；`SparseVector` 把两者拆成 `dim`（逻辑维度，可以到十亿）与 `nnz`（实际存了几个非零元素，限 16000）。这个拆分让稀疏向量在存储上极省，代价是每次访问都要过一道索引映射——距离函数里那套双指针归并就是为了避免随机访问。

<figure class="wiki-viz" data-viz="vector-size-scale" data-kind="space-scale" data-title="不同维度下单条 vector 的字节数，与 TOAST 阈值、页大小、varlena 上限的位置关系"></figure>

### dim 与 typmod 是两份账

`vector(3)` 里的那个 3，走的是 PostgreSQL 的 `atttypmod` 通道：建表时解析器把 `3` 交给 `vector_typmod_in`，它校验完返回 `int32` 的 3，PostgreSQL 把这个值存进 `pg_attribute.atttypmod`。注意它**就是 3，没有加偏移**——很多内建类型会把 `VARHDRSZ` 或别的常量加到 typmod 上，`vector` 没有。

运行时，值的头里还有一份 `dim`。两份账可能不一致：

- 声明 `vector`（不带括号）时 `atttypmod` 是 -1，任何维度都收；
- 声明 `vector(3)` 后插 `'[1,2]'`，`vector_in` 拿到的 `typmod` 是 3、解析出的 `dim` 是 2，`CheckExpectedDim` 当场报 `expected 3 dimensions, not 2`；
- 从 `vector` 列 `CAST` 到 `vector(3)` 时，`vector()` 这个转换函数负责对账。

对账的落点是两个函数，都只有几行：

```c
static inline void
CheckExpectedDim(int32 typmod, int dim)
{
	if (typmod != -1 && typmod != dim)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("expected %d dimensions, not %d", typmod, dim)));
}
```

**所以"列宽"这件事在 pgvector 里是软约束**：约束不在存储层，在输入函数和转换函数这两个入口上。索引侧另有一道硬检查——HNSW 建索引时从 `atttypmod` 取维度存进元页，之后每插一行都用 `HnswCheckDim` 跟值头里的 `dim` 比对，不一致直接报错。这也解释了为什么 `vector`（无 typmod）列**不能**建 HNSW 索引：建索引时读到的 `atttypmod` 是 -1，代码里那句"列没有维度"的检查会挡住它。

## 怎么实现的

### 第一步：InitVector 只做三件事

```c
Vector *
InitVector(int dim)
{
	Vector	   *result;
	Size		size;

	size = VECTOR_SIZE(dim);
	result = (Vector *) palloc0(size);
	SET_VARSIZE(result, size);
	result->dim = dim;

	return result;
}
```

三件事，顺序不能换：

1. `palloc0` 而不是 `palloc`。多出来的那个 0 不是洁癖——`unused` 字段和整个 `x[]` 都靠它归零。`vector_in` 之后会把每个元素覆盖写一遍，但 `l2_normalize` 这类函数在"零范数"分支里直接返回一个**没写过的**零向量，那个向量的正确性完全依赖 `palloc0`。换成 `palloc` 就会漏出内存里的旧数据，而且不报错。
2. `SET_VARSIZE(result, size)` 必须在写任何字段**之前**就位。因为 `size` 是局部变量算出来的，与结构体内容无关；如果先写 `dim`、后设长度，中间那一刻这个值处于"头里的长度是垃圾"的状态。单线程里没人看得见，但任何一次 `ereport`（比如内存不足）都可能触发内存上下文清理，清理逻辑会去读这个头。
3. `result->dim = dim` 最后写。此时长度头已经正确，即使这里出错，这块内存至少是一个结构合法的 varlena。

注意 `unused` 一个字都没写。它靠 `palloc0` 归零，而这个"靠"是有意的省略：既然已经 `palloc0`，再写一行 `result->unused = 0` 只是重复劳动；代价是读代码的人必须知道 `palloc0` 的存在才能确信 `unused` 一定是 0。

### 第二步：SET_VARSIZE 写的是含头总长

这是全篇最容易搞错的一个数。`SET_VARSIZE(result, size)` 里的 `size` **包含 4 字节头本身**，不是"数据长度"。所以 3 维向量的长度头里存的是 20，不是 16。

```c
#define SET_VARSIZE(PTR, len) \
	SET_VARSIZE_4B(PTR, len)
```

而 `SET_VARSIZE_4B` 在小端机器上做的事是 `va_header = ((uint32) (len)) << 2`——**左移两位**。为什么？因为 32 位长度字的最低两位被借去当标志位了：小端布局里最低位是 1 表示"1 字节短头"、倒数第二位是 1 表示"行内压缩"。真正的长度存在高 30 位里，读取时要 `>> 2` 再掩掉高位。30 位能表示的最大值是 2 的 30 次方减 1，也就是大约 1 GB——这是 PostgreSQL 单个值的大小上限，不是 `vector` 自己的限制。

由此推出一条纪律：**长度头只能通过宏读写，不能直接赋值**。`Vector` 的注释里那句"do not touch directly"说的就是这件事：`result->vl_len_ = size` 会写出一个没左移的值，读的时候右移两位，长度就变成原来的四分之一，然后所有按 `dim` 访问的代码都会越界写。

### 第三步：dim 用 int16，把维度上限锁在 32767 以内

`VECTOR_MAX_DIM` 是 16000，而 `int16` 能表示到 32767。为什么留这一半余量？

先看代码里怎么用这个上限。`CheckDim` 是唯一的守门人：

```c
static inline void
CheckDim(int dim)
{
	if (dim < 1)
		ereport(ERROR,
				(errcode(ERRCODE_DATA_EXCEPTION),
				 errmsg("vector must have at least 1 dimension")));

	if (dim > VECTOR_MAX_DIM)
		ereport(ERROR,
				(errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
				 errmsg("vector cannot have more than %d dimensions", VECTOR_MAX_DIM)));
}
```

`vector_in` 里的循环还在解析阶段就查了一次 `dim >= VECTOR_MAX_DIM`，那是为了**在写爆栈上那个 16000 元素的 `float x[VECTOR_MAX_DIM]` 之前**就停下。这两个检查一前一后，位置不同、职责不同：循环里那个防的是栈溢出，`CheckDim` 防的是"从别的路径构造出非法维度"（`array_to_vector`、`vector_recv`、`subvector` 都走它）。

回到"为什么是 16000 而不是 32767"：这个数是 0.4.0 版本从 1024 提上来的。提到 16000 之后单值 64008 字节，已经远超一个页；再往 32767 提，单值 131 KB，TOAST 要切成 65 个块才能存一条，索引侧早就装不下了。**16000 是一个"存储层还能优雅处理、索引层通过量化还能间接支持"的折中值**，不是 `int16` 的物理上限。

### 第四步：unused 为什么留着，又为什么必须补零

`unused` 是 `int16`，永远 0。它存在的唯一理由是**给二进制格式留一个可扩展的位置**，而它在二进制格式里确实被用上了：

```c
pq_begintypsend(&buf);
pq_sendint16(&buf, vec->dim);
pq_sendint16(&buf, vec->unused);
for (int i = 0; i < vec->dim; i++)
	pq_sendfloat4(&buf, vec->x[i]);
```

发的时候原样发出，收的时候严格校验：

```c
if (unused != 0)
	ereport(ERROR,
			(errcode(ERRCODE_DATA_EXCEPTION),
			 errmsg("expected unused to be 0, not %d", unused)));
```

这条校验看着无厘头——明知道是 0 还查——但它挡住的是**协议错位**：如果客户端按另一套布局发包（比如把 `unused` 当成某个扩展字段），这里会立刻报错，而不是把后面所有 float 都读错位。同理，如果将来要给二进制格式加版本号，最自然的落点就是这个字段；校验语句会换成"只接受已知版本"，那时这个"无用的 2 字节"就变成了兼容性的开关。**用 2 字节换一个可演进的位置，是这个设计最便宜的一笔投资。**

### 第五步：typmod 通道的四个错误出口

`vector_typmod_in` 是解析 `vector(n)` 时被调用的函数，它把 `cstring[]` 形式的类型修饰符变成 `int32`：

```c
tl = ArrayGetIntegerTypmods(ta, &n);

if (n != 1)
	ereport(ERROR, ... errmsg("invalid type modifier"));
if (*tl < 1)
	ereport(ERROR, ... errmsg("dimensions for type vector must be at least 1"));
if (*tl > VECTOR_MAX_DIM)
	ereport(ERROR, ... errmsg("dimensions for type vector cannot exceed %d", VECTOR_MAX_DIM));

PG_RETURN_INT32(*tl);
```

这里有三条出口是 `vector_typmod_in` 自己写的：修饰符不是恰好一个整数（`vector(3, 2)`）报 `invalid type modifier`、小于 1（`vector(0)`）报 `must be at least 1`、大于 16000（`vector(16001)`）报 `cannot exceed 16000`。第四条不出在这个函数里：`vector('a')` 会先挂在 `ArrayGetIntegerTypmods` 那句上，报的是 `invalid input syntax for type integer`，因为把 `cstring[]` 里的元素转成整数这一步发生在拿到 `tl` 之前。

关键在于**返回值就是维数本身**。PostgreSQL 的 typmod 是个 `int32`，约定上允许类型自己定编码；有些类型会把长度加 `VARHDRSZ` 存进去，`vector` 不加。这让后续所有用到 typmod 的地方都只有一句话——"typmod 就是维数"，不需要减偏移，也不会有"typmod 到底存的是 3 还是 7"这种疑问。**简单编码换来的是一处都不用记的换算规则。**

顺带一提：`sql/vector.sql` 里 `CREATE TYPE vector` 只声明了 `TYPMOD_IN`，**没有** `TYPMOD_OUT`。所以 `\d` 显示出来的 `vector(3)` 是 PostgreSQL 用 typmod 原始值拼的，不是 pgvector 输出的格式化字符串。

### 第六步：vector_in 怎么把文本灌进缓冲

`vector_in` 的骨架是一个"先解析到栈上、再一次性搬运"的两段式：

第一段在栈上开 `float x[VECTOR_MAX_DIM]`，用一个游标 `pt` 扫文本。跳过空白、要求首字符是 `[`、遇到 `]` 立即报"至少一维"、然后进循环：每次 `strtof(pt, &stringEnd)` 解一个数、`CheckElement` 查 NaN 与 Inf、写进 `x[dim++]`、把 `pt` 推到 `stringEnd`、再看下一个非空白字符是 `,` 还是 `]`。

这段里有三个细节值得拎出来：

- **用 `strtof` 而不是 `strtod` 再截断**。源码注释写的是"避免 double-rounding"，也就是先把十进制字符串舍入到 `double`、再舍入到 `float`，可能与直接舍入到 `float` 得到不同的值。这与 PostgreSQL 内建 `float4in` 的取舍一致。
- **`ERANGE` 只在 `isinf(val)` 时才算错**。下溢（比如 `1e-46` 变成 0）不算错误，上溢（`4e38` 变成无穷）才算。这条区分让"极小的分量被压成 0"这种正常现象不会变成报错。
- **解析完要求只剩空白**。`'[1,2,3]9'` 这种尾随垃圾会报 `Junk after closing right brace.`，而不是安静地忽略。这条检查挡的是"格式看起来对但其实有残留"的输入。

第二段是搬运：`CheckDim(dim)`、`CheckExpectedDim(typmod, dim)`，然后 `InitVector(dim)`，再把栈上那 `dim` 个 float 逐个写进 `result->x[i]`。

**为什么不在解析过程中直接往 `palloc` 出来的缓冲里写？** 因为解析过程中 `dim` 是未知的，`VECTOR_SIZE` 算不出来。要么先扫一遍数逗号（等于解析两遍），要么用 `repalloc` 反复扩（每次扩容都可能搬家）。栈上开一个 `16000 * 4 = 64000` 字节的定长数组、解析完一次分配，是这两条之外的第三条路——代价是任何一次 `vector_in` 调用都占 64 KB 栈空间，这在中止递归很深的查询里是要算进 `max_stack_depth` 的。

<figure class="wiki-viz" data-viz="vector-in-segments" data-kind="array-segments" data-title="文本 '[1,2,3]' 到 InitVector 缓冲的分段：哪一段由谁写、写几次"></figure>

### 第七步：vector_out 的缓冲怎么算出来

输出方向的难点不是格式化，是**算缓冲区大小**。`vector_out` 用的是 pgvector 自己的最短十进制表示：

```c
buf = (char *) palloc(add_size(mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim), 3));
```

`FLOAT_SHORTEST_DECIMAL_LEN` 是 PostgreSQL 提供的常量，值 16，含义是"一个 float 的最短十进制表示最多占多少字节（含结尾的 NUL）"。乘 `dim` 得到最坏情况下的总长度，加 3 是 `[`、`]`、结尾 `\0`。

注意缓冲只按 `mul_size(FLOAT_SHORTEST_DECIMAL_LEN, dim) + 3` 算：`dim` 个元素最多各占 `FLOAT_SHORTEST_DECIMAL_LEN - 1` 字节（那个常量里的结尾 NUL 被省掉），分隔符最多 `dim - 1` 个，再加 `[`、`]`、`\0` 三个字节。按最坏情况展平是 `16 * dim + 2` 字节，缓冲区是 `16 * dim + 3` 字节——**刚好富余 1 字节**。源码注释把这个账逐项写了出来，因为改任何一项（比如把 `+ 3` 改成 `+ 2`）都会立刻变成缓冲区溢出，而且只在"每个元素都顶到 15 字节"这种极端输入上才会踩到。

搬运部分用两个宏推进指针：

```c
#define AppendChar(ptr, c) (*(ptr)++ = (c))
#define AppendFloat(ptr, f) ((ptr) += float_to_shortest_decimal_bufn((f), (ptr)))
```

`float_to_shortest_decimal_bufn` 是"不带 NUL 结尾"的版本，返回写入了几个字节，直接加到指针上。整条链上没有一个 `sprintf`，没有一个 `strlen`，长度全靠返回值累加。**这是输出路径上性能与正确性同时成立的前提：不重新算长度，就不会算错长度。**

最后还有一个容易忽略的动作：`PG_FREE_IF_COPY(vector, 0)`。如果 `PG_GETARG_VECTOR_P` 那次 detoast 复制出了新副本，这行负责释放；如果没有复制（值本来就在 4 字节头形态），它什么都不做。少了这行就是每次输出 6 KB 泄漏一次。

### 第八步：recv/send 走的不是内存布局

这是最容易误解的一处。二进制协议里**没有 varlena 头**：

- 发送：`int16 dim`、`int16 unused`、`dim` 个 `float4`，全部按网络字节序。
- 接收：读 `int16 dim`、`int16 unused`，查 `unused == 0`，`CheckDim`、`CheckExpectedDim`，再 `InitVector(dim)` 并逐元素 `pq_getmsgfloat4`。

也就是说线上格式是 `4 + 4 * dim` 字节，内存格式是 `8 + 4 * dim` 字节。差的那 4 字节就是 varlena 头——**它是本地的内存管理设施，不是数据的一部分**。

这个分离带来两个好处：客户端不需要懂 varlena 那套位移编码；服务端升级 varlena 的内部表示（比如将来支持短头或压缩）不会改变二进制协议。代价是服务端收到数据后必须重建整个头，不能用 `memcpy` 直接落地。

### 第九步：DatumGetVector 必须 detoast，三种形态各怎么还原

`src/vector.h` 把这个宏定义得很短：

```c
#define DatumGetVector(x)		((Vector *) PG_DETOAST_DATUM(x))
```

`PG_DETOAST_DATUM` 展开到 `pg_detoast_datum`，它的行为是"如果值的头不是标准的 4 字节未压缩形态，就复制一份并转成那个形态"。三种需要转的形态：

1. **行外存储（TOAST 指针）**。行内 18 字节的指针里有原始大小 `va_rawsize`、保存后大小、值 ID、TOAST 表 OID。detoast 去附属表按块取回，拼成一个完整的 4 字节头值。
2. **行内压缩（`STORAGE = extended` 时可能出现）**。4 字节头的倒数第二位置 1 表示压缩，detoast 调解压函数展开。
3. **1 字节短头**。小于 30 维的向量在堆里会被压成短头形态（下一节展开），detoast 分配 `data_size + VARHDRSZ` 字节、写一个标准 4 字节头、再把数据搬进去。

三次都发生在 `pg_detoast_datum` 里，调用方看到的永远是一个"4 字节头 + 头后面跟数据"的值。**这就是为什么全库只有 `DatumGetVector` 一个入口，没有第二处直接强转。**

反过来，写路径上有一处必须主动 detoast：`HnswFormIndexValue` 里那句 `PointerGetDatum(PG_DETOAST_DATUM(values[0]))`。注释写的是"Detoast once for all calls"——一个值要在建图过程中被反复读，先展开一次比每次展开便宜。展开之后所有距离函数拿到的都是裸的 `float *`，可以直接给 SIMD 循环。

### 第十步：堆里会被改写成 1 字节短头

这一条几乎没人会想到，但它决定了"能不能直接按 `Vector` 结构体读一个堆元组里的值"。

PostgreSQL 的 `heap_fill_tuple` 在往元组里写一个 varlena 属性时，会先看这个属性能不能压成短头：

```c
else if (att->attispackable && VARATT_CAN_MAKE_SHORT(val))
{
	/* convert to short varlena -- no alignment */
	data_length = VARATT_CONVERTED_SHORT_SIZE(val);
	SET_VARSIZE_SHORT(data, data_length);
	memcpy(data + 1, VARDATA(val), data_length - 1);
}
```

`attispackable` 的定义是"这个属性的存储策略不是 `PLAIN`"。`vector` 的存储策略是 `external`，不是 `plain`，所以 `attispackable` 为真，短头压缩对它生效。

`VARATT_CAN_MAKE_SHORT` 的判据是：`VARSIZE - VARHDRSZ + VARHDRSZ_SHORT <= 127`。代进 `VECTOR_SIZE`：`8 + 4 * dim - 4 + 1 <= 127`，即 `4 * dim <= 122`，`dim <= 30`。

**所以 30 维及以下的向量在磁盘上用的是 1 字节头，不是 4 字节头。** 一条 `vector(3)` 在堆里占 8 + 12 - 3 = 17 字节，而不是 20 字节。此时如果代码直接把 `Datum` 强转成 `Vector *` 去读 `->dim`，读到的是"长度字节之后的第二个字节"——完全是垃圾。这就是 `DatumGetVector` 存在的全部理由。

`ALTER TABLE ... SET STORAGE PLAIN` 会关掉这个优化（`attispackable` 变假），代价是失去 TOAST 能力，收益是值永远以 4 字节头形态落地，省一次 detoast 的拷贝。README 里对 `halfvec` 给的性能建议正是这个开关。

### 第十一步：STORAGE 从 extended 改成 external 改了什么

0.6.0 版本有一行变更记录叫"Changed storage for vector from `extended` to `external`"，对应的迁移脚本只有一句 `ALTER TYPE vector SET (STORAGE = external);`。

`extended` 与 `external` 的区别只在压缩：前者"允许搬到行外，也允许压缩"，后者"允许搬到行外，不压缩"。改成 `external` 之后：

- 浮点数组不再尝试压缩。这个选择很实在——`float` 数组的字节分布接近随机，通用压缩算法（pglz、lz4）在这种数据上收益极低而 CPU 花得实实在在。
- 值的原始大小与保存后大小在 TOAST 指针里变成同一个数，`toast_datum_size` 之类的函数少一次判断。
- **短头压缩不受影响**，因为它由 `attispackable`（即"不是 plain"）控制，`external` 依然满足。

还有一个容易忽略的连带效果：0.6.0 之前用 `extended` 建的库，升级后老数据**不会**被重写，仍然可能是压缩形态。所以 `hnswscan.c` 里那两句断言写的是 `Assert(!VARATT_IS_COMPRESSED(...))` 与 `Assert(!VARATT_IS_EXTENDED(...))`——它们断的是"进来之前已经 detoast 过"，而不是"磁盘上一定没压缩过"。

### 第十二步：索引里存的是 detoast 后的副本

HNSW 把整条向量值搬进索引页，搬的方式是原样 `memcpy`：

```c
memcpy(&etup->data, valuePtr, VARSIZE_ANY(valuePtr));
```

`VARSIZE_ANY` 是"不管什么形态都能读出长度"的版本，所以理论上短头和 4 字节头都能搬。但因为上游已经 detoast 过，实际搬进去的总是 4 字节头形态。

索引页里因此有两层长度：外层是页内的元组长度（由 `HnswElementTupleData` 的 `data` 偏移加 `VARSIZE_ANY` 算出来，再 `MAXALIGN` 到 8 字节），内层是值自己的 varlena 头。**两层都不能省**：外层让页面管理器知道这个元组占多少空间，内层让读回来的代码知道这个向量有几维。

索引元组的大小由 `HNSW_ELEMENT_TUPLE_SIZE` 算：

```c
#define HNSW_ELEMENT_TUPLE_SIZE(size)	MAXALIGN(add_size(offsetof(HnswElementTupleData, data), size))
```

`MAXALIGN` 到 8 字节是页内元组的对齐要求。这个公式也解释了下一节的上限来源。

### 第十三步：2000 维的上限是页装不下，不是 varlena 不够

`vector` 能存 16000 维，HNSW 只让建到 2000 维。两个数差 8 倍，原因在页：

一个 HNSW 元素元组 = 固定的元素头（类型、层级、删除标记、版本、10 个 heaptids、邻居 TID 指针、保留位）+ 向量体。向量体是 `8 + 4 * dim`。

2000 维代进去是 8008 字节。而一个 8 KB 页能放元组的空间是 `BLCKSZ` 减去页头、减去 special 区、减去一个 line pointer：

```c
#define HNSW_MAX_SIZE (BLCKSZ - MAXALIGN(SizeOfPageHeaderData) - MAXALIGN(sizeof(HnswPageOpaqueData)) - sizeof(ItemIdData))
```

8192 减 24（页头 24 字节）减 8（opaque 三个字段对齐后 8 字节）减 4（line pointer）等于 8156。

元素元组自己的固定头是 72 字节：4 个 `uint8`（类型、层级、删除标记、版本）+ 10 个 `ItemPointerData`（各 6 字节，共 60）+ 一个 `neighbortid`（6）+ 一个 `uint16` 保留位（2）。`offsetof(HnswElementTupleData, data)` 正好等于 72，因为它已经是 4 的倍数，不需要再插 padding。

所以 2000 维的元素元组是 `MAXALIGN(72 + 8008) = 8080` 字节，加 4 字节 line pointer 是 8084，离 8156 只剩 72 字节。邻居元组装不下同一个页（level 0、m=16 时它要 200 字节），只能另起一页——代码里那句"Keep element and neighbors on the same page if possible"的分支判断就是在处理这件事。再往上涨维度，元素元组自己就超了。

同一套算术解释了另外两个数：`halfvec` 每维 2 字节，所以上限翻倍到 4000；`bit` 每维 1 位，上限到 64000。`sparsevec` 的上限不是维度而是 `nnz`，HNSW 里限 1000——因为元素元组里装的是非零对。

**所以这三个索引上限是同一条物理约束的三种表现，跟 `Vector` 的布局没有直接关系。** 把 16000 维的值建成 IVF 索引、再算一次 L2 距离，完全合法；只是不能建 HNSW/IVFFlat 索引来加速它。

### 第十四步：sparsevec 把 dim 换成 int32，换来十亿维

`SparseVector` 的头是四个 `int32`：`vl_len_`、`dim`、`nnz`、`unused`。比 `Vector` 多 8 字节，换来两件事：

- `dim` 能到十亿（`SPARSEVEC_MAX_DIM`）。这对"词表 ID 空间"这类场景直接可用：一个 500 万维的 bag-of-words 向量只存几百个非零。
- 单独一个 `nnz` 字段。`Vector` 的维度与元素个数恒等，不需要这个字段；稀疏向量必须分开，因为 `dim` 是逻辑维度、`nnz` 是物理元素个数。

元素的排列在头注释里写得很明确：**索引在前、值在后，索引 0 起算且严格升序**。0 起算是为了跟 C 一致（文本表示里是 1 起算，`sparsevec_out` 输出时会加 1）；严格升序让距离函数能做双指针归并，不需要哈希也不需要随机访问。

对齐上没有坑：`int32` 数组与 `float` 数组都要求 4 字节对齐，而 `offsetof(SparseVector, indices)` 是 16，`16 + nnz * 4` 也是 4 的倍数，所以 `SPARSEVEC_VALUES` 算出来的 `float *` 天然对齐。

### 第十五步：halfvec 只换了 sizeof(half)

`HalfVector` 与 `Vector` 的结构体逐字段相同，只有元素类型从 `float` 变成 `half`。而 `half` 是个条件编译产物：

```c
#ifdef FLT16_SUPPORT
#define half _Float16
#define HALF_MAX FLT16_MAX
#else
#define half uint16
#define HALF_MAX 65504
#endif
```

两种定义都是 2 字节，所以 `offsetof(HalfVector, x)` 也正好是 8，`HALFVEC_SIZE` 与 `VECTOR_SIZE` 的公式只差 `sizeof(half)` 与 `sizeof(float)`。**布局完全同构，语义完全不同**：`uint16` 形态下它只是一袋位，所有算术都要走 `HalfToFloat4`/`Float4ToHalf` 转换。

这个设计的好处是 HNSW/IVFFlat 的类型分派只需要换"维度怎么取、值怎么归一化、一个元素多大"这几个函数指针，页面布局和元组大小公式原样复用。

### 第十六步：IVFFlat 把一个 Vector 嵌进 list 元数据

`IvfflatListData` 里有这么一段：

```c
typedef struct IvfflatListData
{
	BlockNumber startPage;
	BlockNumber insertPage;
	Vector		center;
}			IvfflatListData;
```

`center` 是**按值嵌入**的 `Vector`，但它的实际长度随维度变。这是 C 里"变长尾巴嵌在结构体中间"的经典写法：结构体的固定部分只有两个 `BlockNumber`，`center` 之后的部分长度由 `center` 自己的 varlena 头给出。所以取整块大小的宏是：

```c
#define IVFFLAT_LIST_SIZE(size)	add_size(offsetof(IvfflatListData, center), size)
```

`size` 传的是 `VECTOR_SIZE(dim)`。这条宏跟 `VECTOR_SIZE` 是同一个套路：起点用 `offsetof`、加法用 `add_size`。

代价是 `center` 不能按 `Vector` 的静态尺寸分配，必须动态算；收益是"每个 list 的中心向量"跟"这个 list 的页号"在同一次读取里拿到，不用二次寻址。**这是把 varlena 当"可变长的内嵌成员"用的标准做法**，`TupleDesc` 里的 `FormData_pg_attribute` 数组也是同一套路。

### 第十七步：vector() 转换函数只校验不复制

从 `vector` 列 `CAST` 到 `vector(3)` 时，PostgreSQL 会调用名为 `vector` 的转换函数。它的全部内容是：

```c
Vector *
vector(PG_FUNCTION_ARGS)
{
	Vector	   *vec = PG_GETARG_VECTOR_P(0);
	int32		typmod = PG_GETARG_INT32(1);

	CheckExpectedDim(typmod, vec->dim);

	PG_RETURN_POINTER(vec);
}
```

一行校验，一行返回**同一个指针**。没有任何复制、没有任何重新分配。

这个"零拷贝"是有意的：`vector` 到 `vector(3)` 的转换在语义上只是"加一个约束检查"，值本身不变，长度头、维数字段、浮点数组全部原样有效。如果这里复制一遍，每次显式转换就多一次 `dim * 4` 字节的内存分配与拷贝，在高频查询里立刻可见。

但零拷贝带来一条隐含契约：**返回的指针可能在调用方的上下文里被继续持有**，而它要么是 detoast 出来的新副本、要么直接指向元组缓冲。`PG_RETURN_POINTER` 不复制，所以持有时间超过当前表达式就是悬空指针。这类问题不会立刻崩，只会在内存上下文重置之后读到别的数据。

### 第十八步：为什么这些校验分散在三个地方

把校验点列一遍会发现它们不集中：

- `vector_typmod_in`：管 `vector(n)` 里的 n 合法（1 到 16000）。
- `vector_in` / `vector_recv` / `array_to_vector`：管值本身的维度合法，以及**与 typmod 是否一致**。
- `vector_cmp` 系列：不管维度，允许不同维度的向量比较（先比值再比维度）。

分散的理由是**每一层的输入来源不同**。`typmod` 来自 DDL 解析，`dim` 来自值解析或二进制流，比较运算来自查询表达式。三者没有公共的收口点——你不能指望 `InitVector` 去查 typmod，因为它根本拿不到；也不能指望 `vector()` 去查范围，因为它只负责"值是否符合已声明的 typmod"。

代价是**新增一条构造路径就必须自己记得加校验**。`array_to_vector`、`halfvec_to_vector`、`sparsevec_to_vector` 三处都老老实实调了 `CheckDim` 与 `CheckExpectedDim`，但这是靠人工一致性维持的，编译器不会提醒。

## 一次操作里数据怎么变

拿一次具体的插入走完：表是 `CREATE TABLE items (id bigint, embedding vector(3))`，执行 `INSERT INTO items VALUES (1, '[0.5, -1.5, 2]')`。

| 步 | 动作 | 值在内存里的形态 | 字节数 | 谁在动 |
|---|---|---|---|---|
| 0 | 起点：`vector_in` 被调用 | 栈上 `float x[16000]` 已就位，`dim` 是 3 | 64000（栈） | 解析器 |
| 1 | `CheckDim` + `CheckExpectedDim(3, 3)` | 未分配堆内存 | — | `vector_in` |
| 2 | `InitVector(3)` → `palloc0(20)` | `vl_len_` 未写、`dim` 未写、`unused` 为 0、`x` 全 0 | 20 | `InitVector` |
| 3 | `SET_VARSIZE(result, 20)` | `vl_len_` 写入 20 左移两位的结果 | 20 | `InitVector` |
| 4 | `result->dim = 3` | 头完整：20 / 3 / 0 | 20 | `InitVector` |
| 5 | 逐元素写 `x[0..2]` | 头不变，元素区被覆盖 | 20 | `vector_in` |
| 6 | 返回 `Datum`，进入元组构造 | 仍是 4 字节头形态 | 20 | executor |
| 7 | `heap_fill_tuple` 判断能否短头 | `20 - 4 + 1 = 17 <= 127`，可以 | 17 | 行存储 |
| 8 | 写进元组 | 1 字节头 + 12 字节数据 | 17 | 行存储 |
| 9 | 后续 `SELECT` 读取 | `DatumGetVector` 展开回 4 字节头 | 20 | 任何入口 |

把这张表压缩成三句话：

**第一步到第五步，值在 `palloc` 出来的缓冲里，头已经完整，元素正在被填。** 这中间有一瞬 `x` 是零、`dim` 已是 3，值是自洽的（3 个 0 向量），不是垃圾。

**第六步到第八步，形态从"4 字节头"变成"1 字节头"。** 变的只有头前面的长度字，数据一个字节没动；总长度少了 3 字节，正好是两种头的大小差。

**第九步是反向的**：任何按 `Vector` 结构体访问的代码，都必须先经过 `DatumGetVector`，把那 1 字节头换回 4 字节头。少了这一步，`->dim` 读到的是 `vl_len_` 的第四个字节附近的垃圾。

<figure class="wiki-viz" data-viz="vector-typmod-diff" data-kind="state-diff" data-title="vector 到 vector(3) 的显式转换：只校验维数，指针与全部字节原样返回"></figure>

### 为什么头必须在数据之前写好

因为 `palloc0` 出来的 20 字节里，前面 4 个字节此刻是 0。而小端布局里"头为 0"意味着 `VARATT_IS_4B_U` 为真、长度读出 0——一个长度为零的 varlena。

这个状态本身不危险，只要没人读它。但一旦中途触发 `ereport`，PostgreSQL 的错误处理会回到最近的 `PG_TRY` 块并重置内存上下文，某些路径会遍历上下文里的 chunk 做统计或清理。此时如果有个 chunk 自称长度 0，后续的边界计算就对不上。

**更现实的理由是并发**：`palloc` 出来的内存虽然归当前后端独占，但在并行查询与共享内存构建（HNSW 的并行建索引会把值拷进共享区）里，任何"先发布、后填头"的顺序都可能让另一个进程看到一个头不完整的值。所以 `SET_VARSIZE` 紧跟在 `palloc` 后面，是所有 varlena 类型的共同纪律。

### 为什么短头压缩不影响正确性

因为所有读写路径都经过宏。`VARSIZE_ANY` 会先看最低位判断是不是 1 字节头，是就用 `VARSIZE_1B`（右移一位、掩 0x7F），否则用 `VARSIZE_4B`（右移两位、掩 30 位）。`VARDATA_ANY` 同理按形态算数据起点。

**唯一不能省的是 detoast**。`VARSIZE_ANY` 能读短头的长度，但它不知道 `Vector` 结构体的字段偏移是按 4 字节头算的——从偏移 4 读 `dim` 在短头形态下会读到数据区。所以"能读长度"与"能按结构体访问"是两件事，前者不要求 detoast，后者要求。

### 为什么 sparsevec 的 values 要用函数算

因为 `values` 的位置依赖 `nnz`，而 `nnz` 是个运行时字段。如果写成 `indices[nnz]`，编译器会认为这是个长度为 0 的数组，越界访问是未定义行为（即使实际内存够）。`SPARSEVEC_VALUES` 把指针先转成 `char *`、加偏移、再转回 `float *`，绕开了数组下标的边界假设。

写成 `static inline` 函数而不是宏还有一个直接收益：`nnz` 只求值一次。宏版本如果传 `vec->nnz` 而外面 `vec` 有副作用（比如 `SPARSEVEC_VALUES(next())`），就会被求值两次——这类 bug 在 C 里极难定位。

## 关键取舍

### 取舍一：头里存维数，而不是从长度反推

`dim` 完全可以省略：`VECTOR_SIZE` 是 `8 + 4 * dim`，反过来 `dim = (VARSIZE - 8) / 4` 也算得出来。省掉这 2 字节，`vector(3)` 从 20 字节变 18 字节。

代价是这个设计放弃的：**长度与维度的一致性无法自检**。现在头里有两份相关数据（`vl_len_` 与 `dim`），任何一处算错都会在读取时暴露成维度不符或越界；如果只存长度，一个写坏的 `vl_len_` 会导致读出的 `dim` 也是错的值，而那个值看起来完全合法，错误会一路传到距离函数里算出垃圾结果。**用 2 字节换一个交叉校验点，这个交换在任何自描述格式里都是值的。**

顺带一提，`sparsevec` 的 `dim` 与 `nnz` 就**不能**互推，因为它俩是独立的量——这正是它头更大的原因。

### 取舍二：用 `int16` 存维数，把上限压到 16000

`int32` 能存到 21 亿，用 `int16` 只能到 32767，实际还只开放到 16000。

放弃的是维度空间：16000 维以上的模型（有些视觉模型上万维）必须降维、切片，或者换 `halfvec`（同样 16000 但每维更小，对索引更友好）。代价很实在——用户遇到了就只能改模型或用 `subvector` 切。

换来的是**头只有 8 字节**。如果 `dim` 用 `int32`，头会变成 12 字节（4 长度 + 4 维数 + 4 保留），`vector(1536)` 从 6152 字节变 6156 字节——看起来只差 4 字节，但它会破坏 4 字节对齐下的"头恰好等于两个 int32"这种整洁性，而且 `offsetof` 从 8 变 12 会让所有 `VECTOR_SIZE` 的算术都多一项。**对一条要存几百万行的列来说，每行 4 字节是几十 MB 级别的差异。**

### 取舍三：`STORAGE = external` 放弃压缩

放弃的是"小值可能被压得更小"这个可能性。理论上一条 1536 维向量如果有大量重复分量，压缩能省不少；现实中模型输出接近随机浮点，收益接近零。

换来的是**读路径上少一次解压判断**。每次 `PG_DETOAST_DATUM` 都要看头判断是不是压缩形态，如果是就得调解压函数、分配新内存、再拷一遍。对一条要被反复读的向量（建索引时要读几百万次），这个分支的代价远大于压缩省下的那些字节。

这条取舍还有一个隐含的好处：`external` 下 TOAST 指针里的"原始大小"与"保存大小"基本相等，`pg_column_size` 与磁盘占用对得上，不会出现"我明明存了 6 KB 为什么只占 2 KB"这种困惑。

### 取舍四：解析走栈上定长数组，而不是两遍扫描或动态扩容

`vector_in` 在栈上开 `float x[16000]`，就是 64 KB。

放弃的是栈空间的从容：一次 `vector_in` 调用固定吃掉 64 KB 栈，一段嵌套很深的表达式里同时有十几个 `vector_in` 就可能撞上 `max_stack_depth`。这也是为什么 `dim >= VECTOR_MAX_DIM` 的检查必须在循环内部——真让它写到第 16001 个元素，栈就爆了。

换来的是**一次分配**。两遍扫描要把文本走两遍；动态扩容要 `repalloc` 若干次、每次可能搬家。对 `COPY` 装载几百万行的场景，省下的每一次 `repalloc` 都是实数。**用一段固定的栈空间换掉不确定次数的堆操作，这是解析器里常见的一笔账。**

### 取舍五：二进制格式刻意不复用内存布局

`vector_send` 发的是 `int16 dim` + `int16 unused` + float 数组，没有 varlena 头；内存布局是 `int32 vl_len_` + `int16 dim` + `int16 unused` + float 数组。

放弃的是"可以直接 `memcpy` 落地"这个便利：服务端收到二进制数据必须走 `InitVector` 重建头，客户端也不能直接把网络字节流当结构体读。

换来的是**协议与实现解耦**。varlena 的编码细节（30 位长度、最低两位的标志、短头形态）是本地的内存管理设施，不该泄漏到跨版本、跨架构的协议里。0.6.0 那次 `STORAGE` 变更完全不影响二进制协议，这就是解耦的收益。

## 边界与常见误解

**误解一：以为 `vector` 在磁盘上永远是 4 字节头加维数加 float。** 实际小于等于 30 维的向量会被堆层压成 **1 字节短头**，总长度少 3 字节。判据是 `VARATT_CAN_MAKE_SHORT`：只要 `VARSIZE - VARHDRSZ + 1 <= 127` 且属性的存储策略不是 `PLAIN`，`heap_fill_tuple` 就会改写头。`vector` 的策略是 `external`，所以它命中。这意味着**任何按 `Vector *` 直接解堆元组的代码都会读错**——`->dim` 会落在数据区。唯一正确的读法是 `DatumGetVector`，它内部走 `PG_DETOAST_DATUM` 把短头展开回 4 字节头。

**误解二：以为 16000 维的上限是 varlena 的长度上限逼出来的。** 完全不是。`vector(16000)` 是 `8 + 64000 = 64008` 字节，而 varlena 的 4 字节头用 30 位存长度，能表示到大约 1 GB——差了四个数量级。16000 是 pgvector 自己在 0.4.0 从 1024 提上来的工程折中：再往上，单值要切几十个 TOAST 块、索引侧根本装不下。另外 `int16 dim` 的物理上限是 32767，16000 只用了不到一半，余量是留给"头里还能放别的信息"的。**别把"类型上限"和"格式上限"混成一个数。**

**误解三：以为 `VECTOR_DIM` 是个宏，能像 `VECTOR_SIZE` 那样从值里取维数。** `src/vector.h` 里只有 `VECTOR_SIZE`、`VECTOR_MAX_DIM`、`DatumGetVector` 这几个宏，**没有 `VECTOR_DIM`**。维数就是 `vec->dim` 这个字段，直接读。之所以要在文档里点明这件事：很多二手资料会把它写成宏，读者去头文件里搜不到，就会怀疑自己看的版本不对。`VECTOR_MAX_DIM` 是上限常量（16000），不是"取维数"。

**误解四：以为 `SET_VARSIZE(result, dim * 4)` 是"写数据长度"。** 参数是**含头总长**。`vector(3)` 要传 20，不是 12。而且这个宏内部会把值左移两位再写进 32 位长度字——最低两位是"1 字节短头"与"行内压缩"的标志位。所以直接写 `result->vl_len_ = 20` 是错的：读的时候会右移两位得到 5，之后所有按 `dim` 的访问都越界。`Vector` 里那句注释"do not touch directly"说的就是这个。

**误解五：以为 `vector(3)` 的约束由存储层强制执行。** 存储层不认识 `typmod`，它只管字节。约束只发生在两个入口：输入函数（`vector_in`/`vector_recv`/`array_to_vector`）拿到 `typmod` 参数时调 `CheckExpectedDim`，以及 `vector()` 转换函数被调用时。在 C 里直接 `InitVector(n)` 构造一个维数不符的值，或者绕过转换函数把一个 5 维值塞进 `vector(3)` 列，数据库不会拦——但下一次读出来、或者建索引时的 `HnswCheckDim` 会发现不一致并报错。**"声明了维度"不等于"存储层锁死了维度"。**

**误解六：以为 `vector` 到 `vector(3)` 的显式转换会复制一份。** `vector()` 那个转换函数的最后一行是 `PG_RETURN_POINTER(vec)`，返回的是**进去的那个指针本身**，一个字节都没拷。这让显式转换几乎免费，但也带来一条隐含契约：返回的指针可能是 detoast 出来的新副本，生命周期挂在当前内存上下文上；把它存起来跨表达式使用就是悬空指针。同类问题在 `PG_FREE_IF_COPY` 那行上也能看出来——输出函数知道"拿到的东西可能是复制的"，转换函数则把处置权交给了调用方。

**误解七：以为 `unused` 字段完全没用，可以随手写点东西进去。** 它在二进制格式里是要被校验的：`vector_recv` 读到非 0 就直接报 `expected unused to be 0`。这条校验的真实用途是**挡住协议错位**——如果客户端按另一套字节布局发包，这里会立刻失败，而不是把后面所有 float 都读错位、算出一堆看起来合理的距离。它也是将来给二进制格式加版本号最自然的落点。**"保留字段"在格式里通常不是垃圾位，而是兼容性的锚点。**

**误解八：以为 `halfvec` 和 `vector` 的布局不一样。** 两者的结构体逐字段相同，`offsetof(HalfVector, x)` 与 `offsetof(Vector, x)` 都等于 8，长度公式只差一个 `sizeof`。差别全在元素类型：`half` 可能是 `_Float16`（有硬件转换）也可能是 `uint16`（只是一袋位，算术全靠 `HalfToFloat4` 转）。所以"`halfvec` 是另一种布局"是错的——**它是同一套布局、另一种元素**，这也是为什么索引侧的页面代码能原样复用，只需要换几个类型分派用的函数指针。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/vector.h` | `Vector` | 四字段定义：`vl_len_`/`dim`/`unused`/`x[]`，头 8 字节 |
| `src/vector.h` | `VECTOR_SIZE` | `add_size(offsetof(Vector, x), mul_size(sizeof(float), dim))` |
| `src/vector.h` | `VECTOR_MAX_DIM` | 16000，值层面的维度上限 |
| `src/vector.h` | `DatumGetVector` | 唯一的正确读入口，内部 `PG_DETOAST_DATUM` |
| `src/vector.c` | `InitVector` | `palloc0` + `SET_VARSIZE` + 写 `dim`，三步定下整个值 |
| `src/vector.c` | `CheckDim` | 维度合法性的守门人，1 到 16000 |
| `src/vector.c` | `vector_in` | 文本解析到栈上定长数组，再一次性搬进 `InitVector` 的缓冲 |
| `src/vector.c` | `vector_out` | 按 `FLOAT_SHORTEST_DECIMAL_LEN` 算紧缓冲区，指针推进式输出 |
| `src/vector.c` | `vector_typmod_in` | 解析 `vector(n)` 的 n，四个错误出口，返回值就是维数 |
| `src/vector.c` | `vector_recv` | 二进制入：读 `int16 dim`、`int16 unused` 并校验未用位为 0 |
| `src/vector.c` | `vector_send` | 二进制出：不含 varlena 头，只有维数、未用位与 float4 序列 |
| `src/halfvec.h` | `HalfVector` | 与 `Vector` 同构，元素换 `half` |
| `src/halfvec.h` | `half` | 条件编译成 `_Float16` 或 `uint16`，两种都是 2 字节 |
| `src/halfvec.h` | `HALFVEC_SIZE` | `offsetof(HalfVector, x) + sizeof(half) * dim` |
| `src/sparsevec.h` | `SparseVector` | 四个 `int32` 头，`indices[]` 后跟 `values[]` |
| `src/sparsevec.h` | `SPARSEVEC_SIZE` | 两个 `mul_size` 相加：索引区加值区 |
| `src/sparsevec.h` | `SPARSEVEC_VALUES` | 用 `char *` 偏移绕开零长数组的边界假设 |
| `src/ivfflat.h` | `IvfflatListData` | `Vector center` 按值内嵌，变长尾巴在结构体中间 |
| `src/ivfflat.h` | `IVFFLAT_LIST_SIZE` | `offsetof(IvfflatListData, center)` 起算的整块大小 |
| `sql/vector.sql` | `vector_typmod_in` | `CREATE TYPE vector` 里声明的 `TYPMOD_IN` |
| `sql/vector.sql` | `external` | `STORAGE = external`，允许出行使但不压缩 |

## 参考

- [pgvector 官方仓库](https://github.com/pgvector/pgvector)：本文所有符号的出处，`src/vector.h` 与 `src/vector.c` 覆盖了整条值类型路径。
- [pgvector README 的 Reference 一节](https://github.com/pgvector/pgvector#reference)：`4 * dimensions + 8` 这类存储公式的上游说法，与本文的 `VECTOR_SIZE` 推导逐条对得上。
- [PostgreSQL 文档：TOAST](https://www.postgresql.org/docs/current/storage-toast.html)：行外存储与压缩的机制说明，解释了为什么 `STORAGE = external` 只允许出行使。
- [PostgreSQL 源码 varatt.h](https://github.com/postgres/postgres/blob/master/src/include/varatt.h)：varlena 头的位布局、短头与压缩标志、TOAST 指针结构，本文第一至第三步的位移推导全部来自这里。
- [PostgreSQL 文档：二进制传输格式](https://www.postgresql.org/docs/current/send-function.html)：`RECEIVE`/`SEND` 函数的约定，对应本文第八步。

## 与主核 / AI 的关系

主核的向量列目前是定长 `float[dim]` 直接挂在元组上，没有 varlena 那层自描述。对照这一页，五条工程启示：

1. **"自描述"要用两份互相校验的数据，不是一份。** 长度与维数都写在头里，任何一处算错都能在读取时暴露。合成一个字段看起来省字节，实际上把错误藏到了下游——agent 设计任何紧凑格式时都该问一句"如果我算错了这里，谁会立刻发现"。

2. **上限要按最紧的那一层定，不是按最宽松的那层。** `int16` 能给 32767，varlena 能给 1 GB，但索引只给 2000。最终开放 16000 是"值能存、索引能间接用"的折中。**写文档时把三个上限分开写，比合成一句"最大 16000 维"有用得多。**

3. **形态会变，入口必须唯一。** 一个值在磁盘上可能是 1 字节头、4 字节头、压缩头、行外指针，四种形态对读者是四个雷。把读入口收敛成一个函数（这里是 `DatumGetVector`），是唯一能长期维持正确的做法；agent 生成代码时如果看到两处 `(T *) DatumGetPointer(...)`，那几乎一定是 bug 预备位。

4. **紧的缓冲区估算要配一条"为什么这么紧"的注释。** `vector_out` 的 `dim * 16 + 3` 少一项就是溢出，源码用注释把账算给读者看。让 agent 写这类公式时，要求它同时写出各项含义，否则下一个改的人一定会"顺手优化"掉那个 `- 1`。

5. **零拷贝的返回值要把生命周期写进契约。** `vector()` 返回入参指针本身，性能上完全正确，但它把"这块内存能活多久"变成了调用方的责任。**省一次拷贝的代价永远是把生命周期管理下推到调用方**——这类地方如果没有注释，就是给未来埋的悬空指针。
