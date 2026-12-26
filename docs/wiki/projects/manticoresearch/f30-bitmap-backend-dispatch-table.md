---
project: manticoresearch
feature: bitmap-backend-dispatch-table
title: "位图的十个操作做成一张函数表：进程启动时按 CPU 特性选一次，热路径里只剩一次指针解引用"
page_type: feature
schema_version: 2
refs:
  - path: src/std/bitmap/bitmap.h
    symbols: [Backend_e, Count_fn, CountBinary_fn, Binary_fn, Operations_t, GetOperations, Count, CountAnd, CountOr, CountXor, CountAndNot, And, Or, Xor, AndNot, m_eBackend, m_szName, m_fnCount, m_fnCountAnd]
  - path: src/std/bitmap/bitmap_backend.h
    symbols: [g_tGeneric, g_tPopcnt, g_tSSSE3, g_tAVX2, g_tAVX512]
  - path: src/std/bitmap/bitmap_kernels.h
    symbols: [Op_e, Combine, ScalarCount, ScalarTraits_t, CountWords, BinaryWords, MakeOperations]
  - path: src/std/bitmap/bitmap_popcnt.cpp
    symbols: [PopcntTraits_t, Count]
  - path: src/std/bitmap/bitmap_generic.cpp
    symbols: [g_tGeneric, MakeOperations]
  - path: src/std/bitmap/bitmap_dispatch.cpp
    symbols: [GetOperations]
---

# 位图的十个操作做成一张函数表：进程启动时按 CPU 特性选一次，热路径里只剩一次指针解引用

## 先讲个场景

位图运算（按位与、或、异或、与非，以及带计数的变体）在检索里是热路径：一个查询要算几百次。这些操作各有多种实现——纯标量、带人口计数指令、带 SSE/AVX2/AVX512 向量指令。若每次调用都判一次「这台机器支持什么」，判断本身的成本就会与运算本身相当。

常见做法是**在热路径里写 `if (hasAVX512())`**。这条写法的问题不只是慢：它把「选哪个实现」这件事分散到了每个调用点，于是**一处判断写错就会让整条路径用错后端**，而且没法从外部观察当前在用哪个。

这里的做法相反：**十个操作打包成一张不可变的函数表，进程启动时按 CPU 特性选一次，之后热路径直接解引用**。


还有一层麻烦在**链接**。模板函数与内联辅助函数若具有外部链接，链接器会把不同指令集翻译单元里的同名实例**合并成一份**——于是标量路径可能执行到向量指令，在没有该指令的机器上崩溃。这类问题不会在编译期报，也不会在测试机上出现，只在特定 CPU 上崩。

这段代码的应对是 `namespace {}`，并用一句注释说明它是必需的而不是排版习惯。
## 一句话职责

`Operations_t` 是一个结构体，承载一个后端标识、一个名字和十个函数指针；`GetOperations()` 返回**进程级选定**的那张表的引用；`GetOperations(Backend_e)` 是给基准与测试用的旁路，按枚举取某一张表且**不改变全局选择**。`bitmap.h` 里那十一个 `inline` 包装函数（`Count`、`CountAnd`、`And` 等）把「取表再直调」压成一次调用。

## 机制是什么

### 十个动作平铺在一张结构体里

`Operations_t` 的字段分成三组：

| 组 | 字段 | 签名 |
|---|---|---|
| 单输入计数 | `m_fnCount` | `uint64_t(const DWORD*, size_t)` |
| 双输入计数 | `m_fnCountAnd` / `Or` / `Xor` / `AndNot` | `uint64_t(const DWORD*, const DWORD*, size_t)` |
| 双输入写入 | `m_fnAnd` / `Or` / `Xor` / `AndNot` | `void(DWORD*, const DWORD*, const DWORD*, size_t)` |

**计数与写入分成两族**，因为它们的返回类型与语义不同：计数只读入参、返回一个数；写入把结果落到第一个参数。若强行合并成「都返回 void 再取计数」，写入路径就得多一次读。

三个函数指针类型别名（`Count_fn`、`CountBinary_fn`、`Binary_fn`）让结构体声明保持可读。**它们是裸函数指针而不是 `std::function`**——因为表是编译期常量的、且要在热路径上零开销调用。

### 选序写在注释里：AVX512 → AVX2 → POPCNT → SSSE3 → 通用

`GetOperations()` 的注释把策略与两条限制写在一起：

- **「Thread-safe, immutable dispatch table, selected once per process.」**——线程安全、不可变、每进程选一次；
- **「Preference: AVX512, AVX2, POPCNT, SSSE3, generic.」**——从宽到窄；
- **「Benchmark specific backends before tuning this policy for a workload.」**——**这条说明选序是启发式的而不是实测最优的**。作者明确建议「先测再调」；
- **「Non-x86-64 targets use generic.」**——非目标架构一律通用。

最后一条在编译期就生效：`bitmap_backend.h` 声明了五个 `extern const Operations_t`，而各后端的 `.cpp` 只在对应编译选项下参与构建。于是非 x86 平台上只有 `g_tGeneric` 一个符号存在。

**「从宽到窄」这个顺序是一个明确的赌注**：假设更宽的指令集一定更快。对位图这类纯位运算通常成立，但对短输入（比如只有一两个 64 位字）宽指令的准备成本可能超过收益。注释里那句「先测再调」正是承认这条赌注。

<figure class="wiki-viz" data-viz="manticore-f30-bitmap-dispatch-table" data-kind="flow-chart" data-title="启动时探一次，之后直调"></figure>

### 契约写在一个注释段里，比任何类型都严格

`Operations_t` 上面的那段注释规定了七条：

- **「Lengths are in 32-bit words, NOT bits or bytes.」**——单位是 32 位字，不是位也不是字节；
- **「All bits are significant; callers must mask unused bits in the last word.」**——最后一个字的未用位**不会被忽略**，调用方自己要屏蔽；
- **「Buffers need only DWORD alignment, with no extra padding.」**——只需四字节对齐，不需要额外填充；
- **「Zero-length calls allow null pointers.」**——零长度允许空指针；
- **「Output may equal either input; other partial overlaps are not supported.」**——输出可与任一输入重合，但**其他部分重叠不支持**；
- **「AND-NOT always means left & ~right.」**——与非的语义固定。

**第 2 条是最容易被忽略的一条。** 若调用方不屏蔽最后一个字的未用位，`Count` 会把那些并不存在的位也数进去——结果偏大而不报错。把这条写在契约里（而不是在实现里兜底）意味着**实现可以省掉屏蔽的那几条指令**，代价是调用方必须自己负责。

**第 5 条同样关键**：允许「输出即左输入」意味着向量化实现可以**原地累积**而不必先拷贝；而「其他部分重叠不支持」让实现不必处理跨字对齐的复杂情形。


把这四层放在一起看，这份实现的骨架是：**契约在上（十个动作 + 七条约束）、表在中（五个编译期常量）、模板在下（一包原语 + 两个循环）、链接边界在最外（匿名命名空间）**。四层各管一件事，没有一层承担两件事。

顺带一提，`Backend_e` 枚举的五个取值顺序与选序顺序一致（GENERIC、POPCNT、SSSE3、AVX2、AVX512 里除 GENERIC 外从窄到宽）。**枚举顺序与选序顺序相反**——枚举从慢到快，选序从快到慢。读代码时这两处顺序不一致，是唯一容易看错的地方。
## 数据结构长什么样

### 一个结构体、两个入口、十一个包装

`bitmap.h` 的公开面只有三样：`Operations_t`（数据形状）、`GetOperations()`（进程级入口）、`GetOperations(Backend_e)`（旁路入口，返回 `const Operations_t *`，**取不到时返回 `nullptr`**）。其余十一个函数都是 `inline` 的一行包装：

```
inline uint64_t Count ( const DWORD * pWords, size_t nWords )
{ return GetOperations().m_fnCount ( pWords, nWords ); }
```

**这十一个包装的存在是为让调用方不必知道后端机制**——它们看起来像普通函数，写起来与不用函数表时完全一样。若没有它们，每个调用点都要写 `GetOperations().m_fn...`，于是「函数表」这件事会渗到全部使用处。

返回 `nullptr` 的那个旁路入口注释说「nullptr when not compiled or unsafe on this CPU/OS」——**两种取不到的理由**：没编译进去，或这台机器不安全。后一条说明**「安全」的判定放在这里而不是在调用方**。

<figure class="wiki-viz" data-viz="manticore-f30-kernel-template-shape" data-kind="layer-graph" data-title="模板参数是「一包向量」，不是一条指令"></figure>

### `bitmap_kernels.h` 的模板参数是一个「向量宽度包」

后端不是靠手写指令实现的，而是**同一套模板对不同向量宽度各实例化一次**。`ScalarTraits_t` 给出模板需要的八个原语：

| 原语 | 标量实现 |
|---|---|
| `Vec_t` | `uint64_t` |
| `WORDS` | `2`（一个向量等于两个 32 位字） |
| `Zero()` | `0` |
| `Load/Store` | `memcpy` 一次搬 8 字节 |
| `Apply<OP>` | 由 `Combine<OP>` 按位算 |
| `Count(u)` | `ScalarCount` 的 SWAR 位计数 |
| `Add(a,b)` | `a+b` |
| `Sum(u)` | `u` |

**`CountWindows` 与 `BinaryWords` 这两个模板函数只认这套接口**，不认具体指令。于是新增一个后端 = 新增一个 `Traits` 结构体，**模板代码一行不用改**。

标量实现的 `Count` 用的是流行的 SWAR 算法（先两两计数、再四四、再字节，最后一次乘法把字节和搬到高位）。**这段算法在标量表与向量表里是同一份**——向量版本每个 lane 各跑一次，再由 `Add`/`Sum` 收拢。

`Constant` 里的 `WORDS = 2` 与 `Vec_t = uint64_t` 是绑定的：**一个向量装两个 32 位字**。向量后端里这个值变成 4、8、16，而模板的循环条件 `nWords-i>=T::WORDS` 自动跟着变。


### 为什么后端表是 `extern const` 而不是单例对象

五个后端各是一个**翻译单元（.cpp）里定义的全局常量**，头文件只写 `extern const` 声明。于是「哪个后端存在」这件事由**参与构建的源文件**决定，而不是由运行期注册决定。

这条形态带来两个后果。其一是**编译期裁剪**：非 x86 平台上那四个 `.cpp` 不参与构建，符号根本不存在，于是 `GetOperations` 里的探测代码也必须用条件编译裁掉，否则链接失败。其二是**没有任何初始化顺序问题**：常量表在编译期成形，进程启动时就已经可用，不需要「先注册再使用」的时序。

对比一个运行期注册表（比如把后端塞进 `std::map`）：那样新增后端不必改选序代码，但每个进程都要跑一遍注册、且「某个后端没注册上」会变成运行期问题。**这里选了相反的一侧：改选序代码是为了换来「不存在即编译失败」。**

`bitmap_dispatch.cpp`（130 行）是这一页唯一没有逐行展示的文件，但它承担了**「探测 + 选序」**这件事：五个后端的可用性判断与 `GetOperations()` 的首次返回。**选序逻辑本身不在头文件里**，所以头文件只承诺「选一次」，不承诺「怎么选」。
## 怎么实现的

### `PopcntTraits_t` 只改了一个原语

`bitmap_popcnt.cpp` 里的 `PopcntTraits_t` 继承 `ScalarTraits_t`，**只覆写 `Count`**：

```
static Vec_t Count ( Vec_t u ) {
#if defined(_MSC_VER)
    return __popcnt64(u);
#else
    return __builtin_popcountll(u);
#endif
}
```

其余七个原语全部继承标量版。**这就是「模板参数是一包原语」的收益**：一个后端与另一个后端可能只差一个函数。

两个编译器的内建函数不同（`__popcnt64` 与 `__builtin_popcountll`），所以这里有一处 `#if`。**这处条件编译是必要的，而不是可避免的**——因为两者都在头文件外、无法用统一重载解决。

`g_tPopcnt` 的定义是一行：

```
const bitmap::Operations_t bitmap::detail::g_tPopcnt = MakeOperations<PopcntTraits_t>( bitmap::Backend_e::POPCNT, "popcnt" );
```

`MakeOperations` 是 `constexpr` 的，于是**整张表在编译期就成形**——没有运行期构造，也没有初始化顺序问题。

### `namespace { ... }` 不是排版习惯

`bitmap_kernels.h` 的注释说得很硬：**「Internal linkage is essential: no template instantiation or inline helper from one ISA translation unit may be substituted for another at link time.」**

这段话解释了一个真实的风险：若这些模板与辅助函数是外部链接的，**链接器可能把 AVX512 翻译单元里的 `CountWords<T>` 实例与标量翻译单元里的同名实例合并**——于是标量路径在运行时执行 AVX512 指令，在没有该指令的机器上崩溃。**`namespace {}`（内部链接）让每个翻译单元拥有自己的一份实例。**

这条注释是整份代码里唯一一处直接说明「为什么这里必须是 `namespace {}` 而不能是别的」的地方。它把一条隐蔽的链接层风险变成了读代码能看到的话。

## 一次操作里数据怎么变

设一次 `CountAnd(pLeft, pRight, 300)` 在 AVX512 机器上。

`CountAnd` 是 `inline` 包装 → `GetOperations()` 返回 `g_tAVX512` 的引用（**第一次调用时完成选序，之后直接返回**）→ 取 `m_fnCountAnd` → 调 `CountWords<Avx512Traits_t, Op_e::AND>`。

该函数先按 `T::WORDS`（比如 16 个 32 位字）为步长跑主循环：`Load` 两侧各一个向量、`Apply<AND>`、`Count` 得每个 lane 的位数、`Add` 累加。然后对剩下的不足一个向量的字走标量尾部：`Combine<AND>` 后 `ScalarCount`。

**尾部循环是必须的**：300 不是 `T::WORDS` 的整数倍，余下的字只能走标量路径。这条设计让「向量宽度不同」这件事只影响主循环的步长，不影响正确性。

再看一次 `And(pDst, pLeft, pRight, 8)` 且 `pDst == pLeft`：契约允许「输出即左输入」，于是 `BinaryWords` 里 `T::Load(pLeft+i)` 与 `T::Store(pDst+i, ...)` 指向同一块内存——**向量版本必须先 Load 完两侧再 Store 一次**，不能边读边写。模板的实现正好是「先算完再 Store」，于是原地安全。

最后看 `GetOperations(Backend_e::AVX512)` 在一台不支持 AVX512 的机器上：返回 `nullptr`，**而全局选择仍然是 AVX2**。这条旁路的意义是「测某个后端在这台机器上否可用」，不是「切换到它」。


第六个场景是「短输入」：`Count(pWords, 1)` 只有两个字。`T::WORDS` 是 2（标量）、4/8/16（向量），于是主循环 `nWords-i>=T::WORDS` 一次都不进，**全部落到标量尾部**。

这意味着**在极短输入上向量后端没有任何优势**——它照样要走标量循环。而选序是进程级的、不按输入长度变化，于是「短输入占主导」的工作负载会得到与标量相同的性能，却付了函数表间接调用的成本。这正是注释里那句「先测再调」的实际含义。

第七个场景是「四个计数变体共享同一模板」：`CountAnd`、`CountOr`、`CountXor`、`CountAndNot` 的差别只有一个 `Op_e` 模板参数。于是**四个函数指针指向四个不同的实例化**，而代码里只有一份模板。

这条形态的收益是「加一个位运算只需要加一个枚举值」，代价是**每个 Op 都生成一份完整代码**——四个二元计数加四个二元写入加一个单输入计数，等于九份实例化乘以五个后端。**二进制体积是这条设计的主要成本。**
## 关键取舍

- **十操作打包成一张不可变表。** 热路径零判断；代价是所有后端必须实现全部十个动作。
- **进程启动时选一次。** 一致且可观察；代价是无法按调用规模切换后端。
- **选序从宽到窄且是启发式。** 通常更快；代价是对短输入可能不是最优（注释建议先测）。
- **契约要求调用方屏蔽最后一个字的未用位。** 实现可省指令；代价是误用会静默得到偏大的计数。
- **原地运算支持「输出即左输入」。** 可原地累积；代价是不支持其他部分重叠。
- **模板只认一包原语。** 新增后端只加一个 `Traits`；代价是原语集合一旦定下就难改。
- **内核放在匿名命名空间里。** 避免跨翻译单元合并实例；代价是每个单元各一份代码。

## 边界与常见误解

- **长度单位是 32 位字，不是位或字节。** 传错会让越界读发生在离现场很远的地方。
- **最后一个字的未用位不会被自动屏蔽。** 调用方不处理就会得到偏大的计数。
- **输出可以等于左输入，但不能与输入部分重叠。** 其他重叠不被支持。
- **零长度允许空指针。** 这是契约里明确允许的。
- **`GetOperations(Backend_e)` 返回 `nullptr` 有两种理由。** 没编译进去、或这台机器不安全。
- **匿名命名空间是功能性的。** 去掉它可能导致链接器把不同 ISA 的实例合并。
- **非 x86 平台只有 `g_tGeneric`。** 其余后端在编译期就不存在。

- **短输入走不到向量主循环。** 全部落到标量尾部，与通用后端等价。
- **后端表是编译期常量、由构建参与决定存在与否。** 不是运行期注册。
- **每个位运算与每个后端各生成一份代码。** 九份实例化 × 五后端，体积是这条设计的主要成本。
- **`COPY` 用 `if constexpr` 跳过第二个输入。** 单输入计数因此不必传 `nullptr` 以外的任何东西。
- **`Backend_e` 枚举从慢到快、选序从快到慢。** 两处顺序相反，是唯一容易看错的地方。
## 源码落点

- [契约与表结构](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap.h#L22-L50)：`static_assert(sizeof(DWORD)==4)`、三个函数指针类型、`Operations_t` 的十一字段与那段七条契约注释（单位、未用位、对齐、空指针、重叠、与非语义）。
- [进程级入口与旁路](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap.h#L52-L62)：`GetOperations()` 的「选序 + 线程安全 + 先测再调 + 非 x86 用通用」，以及 `GetOperations(Backend_e)` 的两种 `nullptr` 理由。
- [十一个内联包装](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap.h#L64-L100)：`Count` 到 `AndNot` 的一行转发。
- [五个后端符号](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap_backend.h#L12-L18)：`g_tGeneric` … `g_tAVX512` 的五个 `extern const`。
- [模板的「一包原语」](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap_kernels.h#L14-L42)：`namespace {}` 的链接警告、`Combine<OP>` 的四个 `if constexpr`、`ScalarCount` 的 SWAR 位计数、`ScalarTraits_t` 的八个原语与 `WORDS = 2`。
- [两个模板函数与常量表构造](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap_kernels.h#L44-L90)：`CountWords` 的主循环与标量尾部、`COPY` 的 `if constexpr` 跳过第二输入、`BinaryWords`、`constexpr MakeOperations`。
- [只覆写一个原语的后端](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap_popcnt.cpp#L14-L24)：`PopcntTraits_t : ScalarTraits_t` 与两个编译器的内建函数。
- [通用后端的一行定义](/D:/opensource-repos/search/manticoresearch/src/std/bitmap/bitmap_generic.cpp#L10-L11)：`g_tGeneric = MakeOperations<ScalarTraits_t>(GENERIC, "generic")`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/std/bitmap/` 下的 `bitmap.h`、`bitmap_backend.h`、`bitmap_kernels.h`、`bitmap_dispatch.cpp` 与各后端 `.cpp`，本页所有符号的出处。
- [Aggregate Magic / SWAR 位计数算法](https://graphics.stanford.edu/~seander/bithacks.html#CountBitsSetParallel)：本页只用它确认「先两两、再四四、再字节、最后一次乘法搬到高位」这条位计数步骤。

## 与主核 / AI 的关系

这是「把分派成本从热路径挪到启动期」的一个具体做法：十个操作压成一张不可变表、进程级选一次、调用方通过内联包装看不到这层机制。需要记住的三条边界是——长度单位是 32 位字、最后一个字的未用位要调用方自己屏蔽、以及内核必须放在匿名命名空间里否则链接器可能合并不同 ISA 的实例。把第二条当成「实现会兜底」，会在一个不整除的输入上得到偏大的计数，而且不会报错。
