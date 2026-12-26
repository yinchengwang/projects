---
project: manticoresearch
feature: hyperloglog-dense-registers
title: "HyperLogLogDense_T（默认 T=uint64_t、HASH=FarmHash_T、STORAGE=RegistersPacked_T）：精度 p 默认 14、assert 在 14..18；构造 m=1<<p 并给 storag 的每桶 6 位；Add 比散列高 p 位为桶号、再数余下位的前导零；Estimate 先 LinearCounting 判阈值再 CalcEstimate；另有两个寄存器存储 RegistersNonPacked_c（一桶一字节）与 RegistersPacked_T（位打包）"
page_type: feature
schema_version: 2
refs:
  - path: src/hyperloglog.h
    symbols: [HyperLogLogDense_T, HyperLogLogDense_T, HyperLogLogSparse_T, RegistersPacked_T, RegistersNonPacked_c, FarmHash_T, FastInversePow2, LinearCounting, Update, GetNumUnused, Add, Estimate, Clear, Merge, CalcEstimate, EstimateBias, GetAlpha, GetThreshold, Get, Reset, MIN_P, ELEM_BITS, ELEM_SHIFT, m_iP, m_iM, m_uMask, m_tStorage, iAccuracy]
  - path: src/hyperloglog.cpp
    symbols: [LinearCounting, RegistersNonPacked_c, Reset, g_dRawEstimateData, m_dValues, m_uMaxValue, iBitsPerBucket, iBuckets]
---

# HyperLogLogDense_T（默认 T=uint64_t、HASH=FarmHash_T、STORAGE=RegistersPacked_T）：精度 p 默认 14、assert 在 14..18；构造 m=1<<p 并给 storage 的每桶 6 位；Add 比散列高 p 位为桶号、再数余下位的前导零；Estimate 先 LinearCounting 判阈值再 CalcEstimate；另有两个寄存器存储 RegistersNonPacked_c（一桶一字节）与 RegistersPacked_T（位打包）

## 先讲个场景

Manticore 要做 **「基数估计」**（数一列里有多少个不同的值），用 **HyperLogLog**：**把每个值散列、按散列的前几位分到若干「桶」、每桶记「见过多少位前导零」。** **桶够多时、由这些计数估算基数。** **这一页看它的「稠密」实现：`HyperLogLogDense_T` 与两个寄存器存储。**


Manticore 要做「基数估计」（数一列里有多少个不同的值），用 HyperLogLog：把每个值散列、按散列的前几位分到若干「桶」、每桶记「见过多少位前导零」。

**桶够多时、由这些计数估算基数。**

**这一页看它的「稠密」实现：`HyperLogLogDense_T` 与两个寄存器存储。**

**下面看它们长什么样、方法怎么算。**

**下面进入正文。**

**再看文件位置**：**在 `src/hyperloglog.h` 与 `src/hyperloglog.cpp`**——**于是**一个头一个源码。

**再看这个类名**：**`HyperLogLogDense_T`**——**于是**它带 `Dense`（稠密）。

**下面继续正文。**

**再看它算的维度**：**是「不同值的个数」**——**于是**不是「出现次数」。

**它的桶数随精度变**——**于是**精度越高估得越准、占的内存也越多。

**下面进入正文。**
## 一句话职责

`hyperloglog.h` 里：**`HyperLogLogDense_T<T, HASH, STORAGE>`**（默认 `uint64_t` / `FarmHash_T` / `RegistersPacked_T`）——**精度 `iAccuracy` 默认 14**、构造时 `assert(14..18)`，**`m_tStorage(6, 1 << iAccuracy)`** 让 storage 每桶 **6 位**；**`Add`** 散列后取**高 `p` 位**当桶号、**前导零计数减 `p` 加 1** 写入；**`Estimate`** 先看有没有**空闲桶**（有就用 `LinearCounting` 判阈值）、否则 `round(CalcEstimate())`。 另有两个存储：**`RegistersNonPacked_c`**（一个桶一个 `uint8_t`）与 **`RegistersPacked_T`**（按位打包、每桶 `iBitsPerBucket` 位）。

## 机制是什么

### 两个存储

```
class RegistersNonPacked_c { ... CSphFixedVector<uint8_t> m_dValues; uint8_t m_uMaxValue; int m_iUsed; };
template <typename T=uint64_t>
class RegistersPacked_T { ... CSphFixedVector<T> m_dData; int m_iBitsPerBucket; int m_iNumBuckets; T m_uMask; int m_iUsed; };
```

**`NonPacked`**：注释说「一桶 6 位、用掉 8 位里的 6 位」——**于是**每个寄存器占一整字节、**于是**简单但浪费。 **`Packed_T`**：**把多个桶的 `iBitsPerBucket` 位塞进一个 `T`**——**于是**更省。 **两个都有：`Update(bucket, value)`（只往大改）、`Get(bucket)`、`GetNumUnused()`、`Reset()`**。 **`Update` 里**：**「新值大于旧值」才写**、**并且 `m_iUsed += !uStored`（从 0 变非零时已用计数加一）**。

### 稠密 HLL 的三个参数

```
template<typename T=uint64_t, typename HASH=FarmHash_T<T>, typename STORAGE=RegistersPacked_T<>>
class HyperLogLogDense_T {
    STORAGE m_tStorage; int m_iP; int m_iM; uint64_t m_uMask;
```

**`m_iP` 精度、`m_iM = 1 << m_iP` 桶数、`m_uMask = (1ULL << (64 - m_iP)) - 1`**——**于是**掩码是「除高 `p` 位以外的低位」。 **测试用的 `assert(iAccuracy >= MIN_P && iAccuracy <= 18)`**——**于是**精度只在 14..18 之间。 **`MIN_P = 14`**。

### `Add`

```
FORCE_INLINE void Add(const T & tValue) {
    uint64_t uHash = HASH::Hash(tValue);
    int iRegister = uHash >> (64 - m_iP);
    uint8_t uCount = (uHash ? GetLeadingZeroBits(uHash & m_uMask) : sizeof(uint64_t)*8) - m_iP + 1;
    m_tStorage.Update(iRegister, uCount);
}
```

**散列得 64 位** → **`iRegister = uHash >> (64 - m_iP)`（高 `p` 位）** → **`uCount` = 对 `uHash & m_uMask` 数前导零、减 `m_iP` 再加 1**（**特殊：`uHash == 0` 时数 64 位**）→ **`Update(iRegister, uCount)`**。 **于是**「每个值更新一个寄存器」。

### `Estimate`

```
uint64_t Estimate() const {
    int iV = m_tStorage.GetNumUnused();
    if ( iV ) { uint64_t uH = LinearCounting(iV, m_iM); if ( uH <= GetThreshold() ) return uH; }
    return (uint64_t)round(CalcEstimate());
}
```

**先 `GetNumUnused()`**——**非零（还有空桶）时用 `LinearCounting(iV, m_iM)`**——**若它不超过阈值（`GetThreshold()`）就返回它**。 **否则 `round(CalcEstimate())`**。 **「`LinearCounting`」在 `hyperloglog.cpp` 里：`-double(iM)*log(double(iV)/iM)`**——**于是**「空桶数 → 估计」。

### `GetThreshold` / `EstimateBias` / `CalcEstimate`

**阈值按 `p` 给**：**14→11500、15→20000、16→50000、17→120000、18→350000**。 **`EstimateBias`**：**在 `g_dRawEstimateData[m_iP - MIN_P]` 里 `lower_bound` 找最近的、取附近 6 个的 `dBias` 平均**——**于是**「用一张表修正偏差」。 **`CalcEstimate`**：**对每个寄存器的 `FastInversePow2` 求和、乘 `GetAlpha()*m_iM*m_iM`、若 `<= 5*m_iM` 就减偏差**。

<figure class="wiki-viz" data-viz="manticore-f37-hyperloglog-dense" data-kind="flow-chart" data-title="HyperLogLogDense_T：散列→取桶→更新那个桶的寄存器→估数"></figure>

## 数据结构长什么样

### 稠密 HLL 的四个成员

| 成员 | 类型 | 含义 |
|---|---|---|
| `m_tStorage` | `STORAGE` | 存放寄存器的存储（默认是 packed 版本） |
| `m_iP` | `int` | 精度（只允许取 14 到 18） |
| `m_iM` | `int` | 桶的数量，等于 `1 << p` |
| `m_uMask` | `uint64_t` | 低位掩码（低 64 减 p 位全一） |

**三个数 + 一个存储**——**于是**状态很少。 **「默认 `STORAGE = RegistersPacked_T<>`」**——**于是**默认是位打包的。

### 两个存储的成员

**`RegistersNonPacked_c`**：`CSphFixedVector<uint8_t> m_dValues`、`uint8_t m_uMaxValue`（= 长度减一？按 ctor 看是 `m_dValues.GetLength()-1`）、`int m_iUsed`。 **`RegistersPacked_T`**：`CSphFixedVector<T> m_dData`、`int m_iBitsPerBucket`、`int m_iNumBuckets`、`T m_uMask`（`(1<<bits)-1`）、`int m_iUsed`。 **于是**一个「一桶一字节」、一个「按位打包」。

### 那两张表

**`g_dRawEstimateData`（cpp 里）与 `g_dBiasData`（extern）**——**是两个 `vector<vector<double>>`**——**于是**「每组 p 一行」。 **于是** `m_iP - MIN_P` 作索引。


**读完这一节**：**一个 HLL 类带四个成员、两个存储各带四五个成员、两张表**——**于是**它的形状看得很清楚。

**「`MIN_P` 是 14」**——**于是**最小的那个精度就是 14。

**「`ELEM_BITS` 与 `ELEM_SHIFT`」**——**于是**打包存储里一个元素的位数与位移。

**再看那个 `STORAGE` 默认是什么**：**`RegistersPacked_T<>`**——**于是**模板参数 `<T=uint64_t>` 用默认。

**于是**默认存储是「位打包」。

**而 `HASH` 默认是 `FarmHash_T<T>`**——**于是**散列用 FarmHash。

**于是**「散列与存储都可以换」。

**再看「`m_uMask` 是怎么算的」**：**`(1ULL << (64 - m_iP)) - 1`**——**于是**掩码是低 `(64-p)` 位全一。

**于是** `uHash & m_uMask` 就留下「去掉高 p 位之后的低位」。

**于是**前导零是在这些低位里数。

**「`m_iM` 等于 `1 << m_iP`」**——**于是**桶数随精度指数增长。

**再看那个 `iAccuracy` 区间**：**`assert` 里是 14 到 18**——**于是**五个精度可用（14/15/16/17/18）。

**于是** `GetThreshold` 的 switch 正好五个分支。

**于是**「精度、阈值、原始估计表」这三者是互相对应的。

**再看那个「两个存储的构造参数」**：**`RegistersNonPacked_c(iBitsPerBucket, iBuckets)` 与 `RegistersPacked_T(iBitsPerBucket, iBuckets)`**——**于是**两个构造器各收「每桶位数」与「桶数」。

**于是** `Packed` 的构造函数里有 `(iBuckets*iBitsPerBucket + ELEM_BITS - 1) / ELEM_BITS`**——**于是**向上取整算元素个数。

**再看「这一段里两个存储的成员」**：**`NonPacked` 的 `m_dValues` 是 `CSphFixedVector<uint8_t>`**——**于是**一个字节一个桶。

**而 `Packed` 的 `m_dData` 是 `CSphFixedVector<T>`**——**于是**按 `T` 的位宽打包。

**于是**「两种编码、同一个语义」。

**再看 `Packed` 的打包方式**：**`iBitOffset = uint64_t(iBucket)*m_iBitsPerBucket`**——**于是**「桶号 × 每桶位数」得到位偏移。

**「`iIdx = iBitOffset >> ELEM_SHIFT`」**——**于是**得到「第几个元素」。

**于是**「桶 → 位偏移 → 元素下标」三步。

**再看 `Packed` 里那个 `m_uMask`**：**`(1 << iBitsPerBucket) - 1`**——**于是**掩码是「每桶位数个 1」。

**于是**`Update` 里取旧值时先 `>> iBitOffset` 再 `& m_uMask`。

**于是**「取出那几位」。

**再看「这两张表放在哪里」**：**`g_dRawEstimateData` 是 `hyperloglog.cpp` 里的常量**——**于是**它在 cpp 里定义。

**于是** `extern` 声明在头文件里。

**于是**「头里声明、源里定义」。

**于是** `HyperLogLogDense_T` 的模板里就能引用它们。

**再看「那两个 extern 的东西」**：**`g_dBiasData`**——**于是**偏差表也是「每组 p 一行」。

**于是**两张表的维度是一致的、各对一组精度。

**于是**按 `m_iP - MIN_P` 这个下标取行。
## 怎么实现的

### 为什么用 `GetLeadingZeroBits`

**HyperLogLog 的寄存器是「前导零个数加一」**——**于是**「见过越长的零串，越大」。 **代码里 `GetLeadingZeroBits(uHash & m_uMask) - m_iP + 1`**——**减去高 `p` 位、再加 1**。 **「`uHash == 0` 时用 64」**——**于是**全零不会引发未定义行为。 **于是**计数在一到某个上界之间。

### 为什么 `Update` 只往大改

**一个寄存器记的是「该桶见过的最长前导零」**——**于是**比旧的小就没意义、不改。 **「`m_iUsed += !uStored`」**——**于是**「从 0 变成非零」时已用数加一。 **于是** `GetNumUnused()` 就是「还没被用过的桶数」。

### 为什么还要 packed 版本

**`RegistersNonPacked_c` 一桶占一字节**——**于是**会用掉 8 位里的 6 位、浪费。 **`RegistersPacked_T` 把 `iBitsPerBucket` 位塞进 `T`**——**于是**省内存。 **「`Update` 里的跨界分支」**——**于是**一个寄存器的位跨两个 `T` 时**拆到两个元素里写**。 **于是**「`iBitOffset + bits <= ELEM_BITS` 时不出界」。

### 为什么先 `LinearCounting`

**桶还有很多没用时，HyperLogLog 的估法偏差大**——**于是**用「空桶数」做一个修正（线性计数）。 **「再判 `uH <= GetThreshold()`」**——**于是**只在小基数时用它。 **于是**「小基数走线性、大基数走 HLL」。

### 为什么 `EstimateBias`

**HLL 在小范围估计里有系统性偏差**——**于是**用「经验表」修正：**最近邻取平均**。 **于是** `g_dRawEstimateData` 与 `g_dBiasData` 两张表。

### 那个没启用的稀疏实现

**`#if 0` 里的 `HyperLogLogSparse_T`**——**于是**它未被编译、本页不提。


**再看那个 `GetAlpha`**：**`0.7213 / (1.0 + 1.079/m_iM)`**——**于是**它是 HLL 的 alpha 常数。

**于是** `CalcEstimate` 乘它。

**再看 `FastInversePow2`**：**按指数拼一个「2 的负次幂」的 double**——**于是**求和快。

**再看 `EstimateBias` 里那个 `lower_bound`**：**在原始估计数组里找第一个不小于 `fEstimate` 的位置**——**于是**得到「附近」。

**然后取前后各 6 个、按与 `fEstimate` 的差排序、平均偏差**——**于是**得到「估计值的偏差修正量」。

**再看 `CalcEstimate` 里的 `if (fE <= 5.0*m_iM)`**——**于是**只有在小范围时才减偏差。

**于是**大范围不减、小范围减。

**而 `GetAlpha` 是那个 `0.7213` 公式**——**于是**常数偏置修正。

**再看 `Merge` 那个循环**：**`for (int i = 0; i < m_iM; i++) m_tStorage.Update(i, tRhs.m_tStorage.Get(i))`**——**于是**逐桶取大。

**于是**「合并 = 每桶取最大值」。

**而 `Clear` 是 `Reset`**——**于是**全零、用于「重新开始计」。

**再看那个 `FastInversePow2(iExp)`**：**它用 union 把「指数位」写进 double 的位模式**——**于是**拼出 `2^(-iExp)`。

**于是**它算 `2^(-exponent)` 很快。

**于是** `CalcEstimate` 里求和用的是它。

**再看 `RegistersNonPacked_c` 的构造**：**`m_dValues(iBuckets)`、`m_uMaxValue(m_dValues.GetLength()-1)`、再 `Reset()`**——**于是**「最大值为桶数减一」（按代码字面）。

**于是** `Update` 里的 `assert(uValue<=m_uMaxValue)` 检查的就是这个。

**再看 `EstimateBias` 里那个 `std::pair<int,double> dNearest[NUM_NEIGHBOURS*2+1]`**——**于是**它存「下标 + 距离」的数组。

**于是**「取最近几项」这个操作是一个小数组排序。

**再看那句 `return fAvg/NUM_NEIGHBOURS;`**——**于是**偏差距是「六项平均」。

**于是**「不是取最近只一个、而是六个都算」。

**再看那个 `for (int i = 0; i < NUM_NEIGHBOURS; i++)`**——**于是**取 `dNearest` 数组的前 `6` 个、各加偏差。
## 一次操作里数据怎么变

**构造**：**`HyperLogLogDense_T(14)`** → `m_tStorage(6, 16384)` → `m_iP=14`、`m_iM=16384`、`m_uMask=(1<<50)-1` → **`assert(14<=p<=18)`**。 **于是**「按默认精度造一个、存储 16384 个 6 位寄存器」。

**`Add(v)`**：**散列 → 桶号（高 p 位）→ 数余下位前导零 → `Update`** → **存储里那个桶的寄存器变大**。 **于是**「一个值只影响一个桶」。

**`Estimate()`**：**看 `GetNumUnused()`** → **非零时 `LinearCounting`** → **不超过阈值就返回它** → **否则 `CalcEstimate`（alpha、幂倒数和、偏差修正）→ `round`**。 **于是**「小基数直接、大基数 HLL」。

**`Merge(tRhs)`**：**`assert(m_iP == tRhs.m_iP && m_iM == tRhs.m_iM)`** → **对每个桶 `Update(i, rhs.Get(i))`** → **于是**「两路估数的并集 = 逐桶取大」。 **于是**「合并精度必须相同」。

**`Clear()`**：**`m_tStorage.Reset()`** → 全零。 **于是**「清空重来」。


**下面按「构造 → Add → Estimate → Merge」走一遍。**

**先看构造**：**`m_tStorage(6, 1 << iAccuracy)`** → 默认 16384 个桶、每桶 6 位。

**再看 Add**：**散列 → 桶号 → 前导零计数 → `Update`**。

**再看 Estimate**：**先线性计数、再阈值、再 CalcEstimate**。

**最后 Merge**：**逐桶取大**。

**再看「线性计数什么时候生效」**：**空桶数 `iV` 非零、且 `uH` 不超过阈值**——**于是**才返回线性计数的结果。

**于是**桶还空很多时用它、否则走 HLL。

**再看一个具体数**：**精度 14 → `1 << 14` = 16384 个桶**——**于是**`m_tStorage(6, 16384)` 就是这个。

**于是**「每个桶存 6 位」、**总位数约 98304 位**。

**再看 `m_uMask` 的值**：**(1 << 50) - 1**——**于是**是低 50 位全一。

**再看 `Add` 里那个 `GetLeadingZeroBits(...) - m_iP + 1`**——**于是**前导零的计数值减去高 p 位那部分、再加 1。

**于是**「高 p 位是桶号、剩下位的零数才是计数」。

**于是**桶与计数来自同一个散列的不同位段。

**再看 `Update(iBucket, uValue)`**：**若新值大于旧值才写**——**于是**「取大」。

**于是**同一桶收到多次值时，只保留最大的前导零计数。

**再看 `Reset()`**：**把值向量的每个元素清零、`m_iUsed` 归零**——**于是**回到「一桶都没用」。

**于是** `GetNumUnused` 又变回全部桶数。

**再看 `Get(iBucket)`**：**算出位偏移、取出那几位**——**于是**它与 `Update` 是对称的。

**于是**「写的时候用什么算法、读的时候也用同一个」。

**再看 `Add` 里那个「`uCount` 最大多少」**——**于是**它受寄存器位宽限制。

**于是**「6 位的寄存器最大 63」——**于是**计数别太大。

**再看一眼那个 `round`**——**于是**它把 double 的四舍五入成整数。

**于是**返回值是整数估计。

**再看「`GetNumUnused()` 返回什么」**：**`m_dValues.GetLength()-m_iUsed`（NonPacked）或 `m_iNumBuckets-m_iUsed`（Packed）**——**于是**就是「总桶数减去已用桶数」。
## 关键取舍

- **默认精度 14、限定 14..18。** 桶数够；代价是「每桶 6 位 × 2^14 ≈ 98KB」（按估算）。
- **默认用 packed 存储。** 省位；代价是「`Update` 有跨界分支」。
- **两个存储并存。** 简单与省内存各有；代价是「代码两份」。
- **只提供 `Add`/`Estimate`/`Merge`/`Clear`。** 小接口；代价是「没有别的查询」。
- **`LinearCounting` 只在小基数用。** 简单；代价是「要 `GetThreshold` 表」。
- **偏差修正有表。** 经验修；代价是「大表」。
- **`Merge` 要求 `p` 相同。** 简单；代价是「不能混精度合并」。
- **`assert` 只在调试。** 快；代价是「发布版没检查」。
- **`#if 0` 的稀疏实现。** 未编译；代价是「没有稀疏存储」。


**把估数做成「一次返回一个 uint64」**——**于是**调用方拿来就用。

**用经验表做偏差修正**——**于是**估得更准；**代价是**要维护那两张表。

**把 `LinearCounting` 放外面（cpp 里）**——**于是**它不依赖模板类型。

**只提供稠密与打包两种存储**——**于是**稀疏的（`#if 0`）不启用。

**用 `uint8_t` 存寄存器值**——**于是**每桶计数最多 255。

**`GetThreshold` 的阈值用整数（`int` 返回里是 `double`）**——**于是**按精度直接给。

**恒用「取前 6 个最近邻」**——**于是**没有自适应；代价是「表要够密」。

**默认每个模板全用默认参数**——**于是**用法简单。

**用模板参数决定散列与存储**——**于是**可以在测试里换实现。
## 边界与常见误解

- **默认精度是 14。** 可到 18。**`MIN_P = 14`**。
- **精度越界会 `assert`。** 发布版可能不检查。
- **`Update` 只往大改。** 大值才写入。
- **`m_uMask` 是低位掩码。** `(1ULL << (64 - m_iP)) - 1`。
- **`Add` 里桶号取高 `p` 位。** `uHash >> (64 - m_iP)`。
- **`Merge` 要求两边精度相同。** `assert(m_iP == tRhs.m_iP && m_iM == tRhs.m_iM)`。
- **`Value` 为 0 的散列特殊处理。** 数 64 位。

- **`MIN_P` 是 14。** 最小精度。
- **`Clear()` 调的是 `Reset()`。** 它会把所有寄存器都重置成零。
- **`Merge` 是逐桶取大值。** 并不是把两桶相加起来。
- **默认存储是 packed。** `RegistersPacked_T<>`。
- **默认散列是 FarmHash。** `FarmHash_T<T>`。
- **线性计数只在有空桶且不超阈值时用。** 两个条件。
- **掩码是低 64 减 p 位全一。** `(1ULL << …) - 1`。
- **精度 14 时桶数 16384。** 每桶 6 位。
- **`m_uMask` 在 p=14 时是低 50 位全一。** 不是全 64 位。
- **精度只支持 14 到 18。** 五个值。
- **桶与计数来自同一散列不同位段。** 高 p 位是桶、余下位数零。
- **两个存储的构造参数一样。** 都是每桶位数与桶数。
- **`Update` 取大。** 同桶多值只保留最大。
- **`NonPacked` 一个字节存一个桶。** 用的是 `uint8_t`。
- **`Packed` 按 `T` 的位宽打包。** `T` 的位数由 `ELEM_BITS`。
- **`Reset` 后 `GetNumUnused` 等于总桶数。** 都零。
- **位偏移 = 桶号乘每桶位数。** `iBitOffset`。
- **元素下标是位偏移右移 `ELEM_SHIFT`。** `iIdx`。
- **`Get` 与 `Update` 对称。** 都是先算位偏移。
- **`Packed` 的掩码是每桶位数个 1。** `(1 << bits) - 1`。
- **6 位寄存器最大 63。** 所以计数有上界。
- **两张表在 cpp 里定义。** 头里只 `extern`。
- **返回值是整数估计。** `round` 过。
- **`GetNumUnused` 是总数减已用。** 两种存储一样。
- **两张表按 `m_iP - MIN_P` 取行。** 两者的一致。
## 源码落点

- [`RegistersNonPacked_c` 与 `RegistersPacked_T` 的 `Update`](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L88-L130)：`if ( uValue > uStored ) { m_iUsed += !uStored; ... }`。
- [`HyperLogLogDense_T` 的构造：精度与掩码](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L173-L180)：`HyperLogLogDense_T ( int iAccuracy=14 ) : m_tStorage ( 6, 1 << iAccuracy )`、`m_uMask ( ( 1ULL << ( 64-m_iP ) ) - 1 )`、`assert ( iAccuracy>=MIN_P && iAccuracy<=18 )`。
- [`Add`：桶号与前导零计数](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L182-L187)：`int iRegister = uHash >> ( 64 - m_iP );`、`uint8_t uCount = ( uHash ? GetLeadingZeroBits ( uHash & m_uMask ) : sizeof(uint64_t)*8 ) - m_iP + 1;`。
- [`Estimate`：先线性计数再阈值](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L189-L199)：`uint64_t uH = LinearCounting ( iV, m_iM ); if ( uH<=GetThreshold() ) return uH; return (uint64_t)round ( CalcEstimate() );`。
- [`Merge` 与 `Clear`](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L201-L210)：`assert ( m_iP==tRhs.m_iP && m_iM==tRhs.m_iM );`、`FORCE_INLINE void Clear() { m_tStorage.Reset(); }`。
- [`GetThreshold` 的五个值](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L217-L231)：`case 14: return 11500;` … `case 18: return 350000;`。
- [`EstimateBias` 的六邻平均化](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L233-L253)：`const int NUM_NEIGHBOURS = 6;`、`return fAvg/NUM_NEIGHBOURS;`。
- [`CalcEstimate` 与 `GetAlpha`](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.h#L211-L266)：`double GetAlpha() const { return 0.7213 / ( 1.0 + (1.079 / m_iM ) ); }`。
- [`LinearCounting` 的实现](/D:/opensource-repos/search/manticoresearch/src/hyperloglog.cpp#L16-L19)：`return -double(iM)*log ( double(iV)/iM );`。

## 参考

- [Manticoresearch 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/hyperloglog.h` 与 `src/hyperloglog.cpp`，本页所有符号的出处。
- [HyperLogLog in Practice（论文）](https://static.googleusercontent.com/media/research.google.com/en//pubs/archive/40671.pdf)：本页的 HLL、线性计数与偏差修正都是这一套。

## 与主核 / AI 的关系

这一页是 Manticoresearch 的 HyperLogLog 稠密实现：`HyperLogLogDense_T` 默认 14 位精度、16384 个桶、每桶 6 位寄存器（默认 packed 存储），`Add` 取散列高位当桶、数余下位前导零，`Estimate` 先线性计数判阈值再走 HLL 公式与偏差修正，`Merge` 要求两边精度相同。需要记住三条边界——精度限定 14..18、`Update` 只往大改、以及合并必须同精度。
