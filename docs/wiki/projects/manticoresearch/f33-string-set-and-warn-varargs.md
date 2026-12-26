---
project: manticoresearch
feature: string-set-and-warn-varargs
title: "一个用布尔哈希表模拟的字符串集合：私有继承基类、只露几个口，中括号被改成「查」；以及一个带格式检查的告警函数与它的一个平台分支"
page_type: feature
schema_version: 2
refs:
  - path: src/std/stringhash.h
    symbols: [CSphStrHashFunc, Hash, CSphStrPtrHashFunc, GetHash, Equal, SmallStringHash_T, StringSet, Add, FindByKey, Delete]
  - path: src/std/stringhash.cpp
    symbols: [CSphStrHashFunc, Hash, sphCRC32, StringSet, Add, VecTraits_T]
  - path: src/std/sphwarn.h
    symbols: [sphWarn, format]
  - path: src/std/sphwarn.cpp
    symbols: [sphWarn, va_start, vfprintf, va_end]
  - path: src/std/string.cpp
    symbols: [CSphString, EMPTY, ToLower]
  - path: src/std/checks.cpp
    symbols: [sphAssert, MessageBox, __debugbreak, IDOK]
---

# 一个用布尔哈希表模拟的字符串集合：私有继承基类、只露几个口，中括号被改成「查」；以及一个带格式检查的告警函数与它的一个平台分支

## 先讲个场景

代码里要一个「字符串集合」——加进去、判断在不在。**没有单独写一套集合结构，而是继承一个现成的字符串哈希表**，把值固定成「真」。

另一个是告警：一个「像 `printf` 那样带可变参数、但输出前面自动加 `WARNING:`」的函数。**它在头文件里带一条编译器可检查的格式注解。**


第二层麻烦是**「告警要带格式」**：一个可变参数函数里若格式串与参数对不上，只有运行期才知道。

还有一处：**「六个口」这个数量本身就是一个信息**——需要遍历、需要长度、但不给它 `Add` 之外的写。

**这两件事的共同点：都不自己造引擎，借一个现成的。**

**一个借了哈希表、一个借了格式化输出。**

**这一页只讲这两个小工具怎么拼起来的。**

**一个把表伪装成集合、一个把输出伪装成一行。**

**两个都很短。**
## 一句话职责

`StringSet` **私有继承** `SmallStringHash_T<bool>`（即 `CSphOrderedHash<bool, CSphString, CSphStrHashFunc, 256>`），用 `using BASE::...` 只露 `Delete`/`Reset`/`GetLength`/`IsEmpty`/`begin`/`end`；`Add` 总是插「真」、`operator[]` 被改成「查」。`sphWarn` 用 `va_list` 转给 `vfprintf`，头里带 `__attribute__((format(printf, 1, 2)))`。

## 机制是什么

### 私有继承 + 选择性 `using`

```
class StringSet: private SmallStringHash_T<bool> {
    using BASE = SmallStringHash_T<bool>;
public:
    inline bool Add ( const CSphString& sKey ) { return BASE::Add ( true, sKey ); }
```

**`private` 继承让基类变成「实现细节」**——**外部看不到它是某个哈希表的子类，也不能调基类的方法**。

**而 `using BASE::Delete;` 这类声明把选中的基类方法重新变成公开的**——**于是「露哪几个」是显式列举的，不是「全都露」。**

**露出的六个**：`Delete`、`Reset`、`GetLength`、`IsEmpty`、`begin`、`end`，外加一个类型别名 `Iterator_c = BASE::Iterator_c`。

**`Add` 只传键、值固定为 `true`**——**`BASE::Add(true, sKey)` 那个第一个参数就是值。** **于是这个类没有「值」这个概念，只有「在不在」。**

**`inline` 标在类内定义的 `Add` 上**——**在 C++ 里类内定义的成员函数默认就是内联的，所以这个 `inline` 是冗余的（但它无害）。**

<figure class="wiki-viz" data-viz="manticore-f33-string-set-private-inheritance" data-kind="flow-chart" data-title="一个容器声明的微缩版"></figure>

<figure class="wiki-viz" data-viz="manticore-f33-warn-three-writes" data-kind="matrix-grid" data-title="告警函数的三句输出与一条编译期注解"></figure>

### `operator[]` 被改成「查」

```
inline bool operator[] ( const CSphString& sKey ) const {
    HashEntry_t* pEntry = FindByKey ( sKey );
    return pEntry ? pEntry->second : false;
}
```

**它的语义与标准容器完全不同**：标准 `map` 的 `operator[]` 是「取或建」，**这里的是「查、查到给那个真、查不到给假」**，并且是 `const` 的（不建）。

**于是 `sSet["foo"]` 得到一个布尔**——**这三行几乎就是「这个集合的全部对外语义」。**

**注意 `FindByKey` 是基类的、且在私有继承里仍可访问**（类内部能访问私有基类的成员）。

### `CSphStrHashFunc::Hash` 的一行

```
static int Hash ( const CSphString& sKey ) { return sKey.IsEmpty() ? 0 : sphCRC32 ( sKey.cstr() ); }
```

**空串得 0、非空得 CRC32**——**「空串硬编码为 0」让「空键」不必进那一遍 CRC。

**而它的返回类型是 `int`**——**不是 `DWORD`**（`sphCRC32` 返回的是 `DWORD`）。**于是这里有一次隐式窄化**（`DWORD` 到 `int`）。**对本页够用的结论是：哈希值是「有符号的那个宽度」。**

### `CSphStrPtrHashFunc` 把「按值」换成「按指针」

```
template <typename HashFunc = CSphStrHashFunc>
struct CSphStrPtrHashFunc : HashFunc {
    static int GetHash ( const CSphString* sKey ) { return HashFunc::Hash ( *sKey ); }
    static bool Equal ( const CSphString* sKey1, const CSphString* sKey2 ) { return *sKey1 == *sKey2; }
};
```

**它继承那个哈希函数（默认 `CSphStrHashFunc`）、然后加两个「按指针」的静态方法**——**解引用之后转给基类的 `Hash`。**

**这是「容器要的是 `GetHash`/`Equal` 这一对，而不是 `Hash`」的适配层**——**`Hash` 只有一个、`GetHash`/`Equal` 是那一对。**

**`~<template>` 的默认参数让「用另一个哈希函数」只需换模板参数。**

### `sphWarn` 的格式注解

```
void sphWarn ( const char* sTemplate, ... ) __attribute__ ( ( format ( printf, 1, 2 ) ) );
```

**`format(printf, 1, 2)` 告诉编译器「这个函数的第 1 个参数是格式串、可变参数从第 2 个开始」**——**于是 `sphWarn("%s", 42)` 会在编译期告警**（在支持的编译器上）。

**这是「把可变参数函数的错误从运行期提前到编译期」的做法**，代价是那段 `__attribute__` 只在 GCC/Clang 上生效（MSVC 不认）。

**而实现端只有五行**：`va_start` → 打 `"WARNING: "` → `vfprintf(stdout, sTemplate, ap)` → 打换行 → `va_end`。**`va_start` 与 `va_end` 成对**是必需的一对。

**注意它输出到 `stdout`、不是 `stderr`**——**于是「告警」与正常输出混在同一个流里。**


把这两层放在一起看，这一页的主题是**「小工具怎么少写」**：集合借哈希表、告警借 `printf` 引擎。

`sphWarn` 的 `va_list` 是 C 的可变参数机制——**它不检查类型**，所以 `format` 注解才重要。

`checks.cpp` 那个实现里 `MessageBox` 的按钮是「确定/取消」——**于是「点确定就退出」这条让断言成了一次询问。**

`StringSet` 的 `operator[]` 返回布尔值——**于是 `if (sSet["k"])` 这种写法就是「在不在」。**
## 数据结构长什么样

### `StringSet` 的两个构造都逐个 `Add`

```
StringSet ( std::initializer_list<const char *> dVals ) { for ( const char * sVal : dVals ) Add ( sVal ); }
StringSet ( const VecTraits_T<CSphString> & dVals ) { for ( const CSphString & sVal : dVals ) Add ( sVal ); }
```

**一个收「初始化列表里的 C 串」、一个收「容器里的 `CSphString`」**。**两者都逐个 `Add`**——**于是构造的开销与元素数成正比。**

**`StringSet() = default;`** 是第三个构造（默认构造）。**那条 `= default` 让「空集合」能直接构造。**

### `SmallStringHash_T` 是一个别名模板

```
template<typename T, int LENGTH = 256>
using SmallStringHash_T = CSphOrderedHash<T, CSphString, CSphStrHashFunc, LENGTH>;
```

**「小哈希」这个名字来自默认桶数 `256`**——**而 `LENGTH` 是模板参数、可改。** **`StringSet` 用的是默认的 256。**

### `CSphString::EMPTY` 是一个静态空串

`string.cpp` 开头：`char CSphString::EMPTY[] = "";`——**一个在文件里定义的静态字符数组**，给「空串」一个可指向的目标。

**于是「空 `CSphString`」不必每次自己造一个空串。** **而 `Hash` 的 `IsEmpty()` 就是判它是不是那个空的。**

### `ToLower` 是逐字符就地改

```
char * s = const_cast<char *> ( sVal.first );
for ( ; s<sEnd; s++ ) *s = (char)tolower ( *s );
```

**`Str_t` 是「指针 + 长度」的一对**；`const_cast` 把「只读的」转成可写的、然后就地改。**这是「传入的内容会被改」的一种做法**——调用方要自己保证那个缓冲可写。

**注意 `tolower` 是按「当前 locale」的**——**于是对非 ASCII 字节的行为依 locale 而定**（本页不展开那部分）。


### 三个类型名里的分工

`CSphStrHashFunc` 只有 `Hash`（一个）；`CSphStrPtrHashFunc` 有 `GetHash` 与 `Equal`（一对）；`SmallStringHash_T` 是「把它们捆在一起的那个容器类型」。**三层依次是一元、二元、容器。**

**这条「一元函数先有、二元接口后适配」的顺序**说明容器需要的不只是「把键算成数」、还需要「两个键是否相等」——**而 `Equal` 用的是 `CSphString` 的 `operator==`。**

### `StringSet` 露出的六个口各是什么

| 名字 | 作用 |
|---|---|
| `Delete` | 删一个键 |
| `Reset` | 清空 |
| `GetLength` | 元素数 |
| `IsEmpty` | 是否为空 |
| `begin`/`end` | 遍历 |
| `Iterator_c` | 迭代器类型别名 |

**没有露 `Add` 之外的写入口**——**`Add` 自己在 `public` 里，其余写入靠 `Delete`/`Reset`。**

**`StringSet` 的体积等于那个哈希表**——**它没有额外字段。**

**三个构造函数里两个逐元素 `Add`、一个是默认。**

### 一处「一层套一层」

`StringSet` 继承 `SmallStringHash_T<bool>`；`SmallStringHash_T` 是 `CSphOrderedHash<...>` 的别名；而 `CSphOrderedHash` 的参数里有 `CSphStrHashFunc`。**三层各在自己那一行。**

**`SmallStringHash_T` 那个默认 256 桶数**——**于是小集合不需要额外调参。**

### 为什么用「有序哈希」而不是无序

`CSphOrderedHash` 的名字里有「有序」——**它大概是「桶内按插入序或某种序存」的那种表。** **本页不展开它的内部结构**（那是另一组页的话题），只确认 `StringSet` 用它。

### `Hash` 与 `GetHash` 的签名不同

`Hash` 收 `const CSphString&`、返回 `int`；`GetHash` 收 `const CSphString*`、也返回 `int`。**一个按引用、一个按指针。**

**`StringSet` 不带任何显式数据成员。**

### 一句补充关于 `VecTraits_T`

`VecTraits_T<CSphString>` 是那个容器抽象的模板——**本页只确认那个构造收的是它。**

**一个别名、一个集合。**
## 怎么实现的

### `checks.cpp` 整个文件只在 Windows 的非发行构建里存在

```
#if _WIN32
#ifndef NDEBUG
void sphAssert ( ... ) { ... }
#endif // NDEBUG
#endif // _WIN32
```

**两层条件**：平台是 Windows **并且** 不是 `NDEBUG`（即调试构建）。**于是这个断言函数在 Linux 上根本没有实现**——**而头文件里那句 `sphAssert` 的宏可能落到别的实现上（通常是标准的 `assert`）**。**这条「实现与声明分平台」值得记**。

**实现里是「弹一个框」**：

```
if ( MessageBox ( NULL, sBuffer, "Assert failed! Cancel to debug.", MB_OKCANCEL | ... ) != IDOK )
    __debugbreak();
else { fprintf ( stdout, "%s", sBuffer ); exit ( 1 ); }
```

**点掉那个框（返回不是 `IDOK`）就 `__debugbreak()` 断到调试器**；**点「确定」则打一句、`exit(1)`。** **于是「断言失败」在 Windows 调试构建里是一个交互式选择**——**这与其他平台的「打一句就退出」不同。**

### `sphWarn` 实现里那三句的顺序

`fprintf(stdout, "WARNING: ")` → `vfprintf(stdout, sTemplate, ap)` → `fprintf(stdout, "\n")`。**三次调用、三次碰 `stdout`**——**于是多线程下这三段可能被别的线程的输出插进来**（本页只指出这个风险，不确认项目里是否有锁）。


`checks.cpp` 的头两个 `#include` 是 `checks.h` 与 `ints.h`，再是 `<cstdlib>` 与 `<stdio.h>`——**`MessageBox` 与 `__debugbreak` 来自平台头（在本文件里没有显式包含）。**

`sphAssert` 的缓冲区是 `char sBuffer[1024]`——**一个定长栈缓冲**；`_snprintf` 会截断。

`ToLower` 的循环没有判 `sVal.second`（长度）为零的情形——**零长度时起点等于终点、一次也不进循环。**

`sphWarn` 的实现里没有 `return`——**它总是 void。**
## 一次操作里数据怎么变

`StringSet`：`sSet.Add("foo")` → 基类 `Add(true, "foo")` → 键哈希 `sphCRC32("foo")` → 落到某个桶 → 返回「是否新加」。若是第二次加同一个词：`BASE::Add` 返回假（已存在）。

`sSet["foo"]` → `FindByKey` 找到 → 返回那个 `true`。`sSet["bar"]` → 没找到 → 假。

构造 `StringSet({"a","b","c"})`：三次 `Add`，得到三个键、值都是真。

`sphWarn("%d items", n)` → 编译期那条 `format` 注解检查格式与参数是否匹配 → 运行期打 `WARNING: ` → `%d` 被 `n` 替换 → 换行。

`ToLower` 传一个 `Str_t{"ABC", 3}`：三个字符各 `tolower` 成 `abc`；因为 `const_cast`，原缓冲被改了。

`sphAssert("x>0", "f.cpp", 12)`（Windows 调试）：拼一句 `f.cpp(12): assertion x>0 failed` 弹框；点取消断下、点确定打一句并 `exit(1)`。


第六条是「`StringSet` 加一个已经在里面的词」：`BASE::Add(true, sKey)` 返回假——**于是 `Add` 的返回值能用来判「是不是新加」。**

第七条是「`sSet` 是 `const` 的、去 `operator[]`」：它是 `const` 成员、不建键——**于是「查」在只读表上也能用。**

第八条是「往 `StringSet` 加一个空串」：`Hash` 给 0 → 落在 0 号桶附近。**空串也是一个合法键。**

第九条是「`ToLower` 在非 ASCII 字节上」：`tolower` 的行为依 locale——**于是「转小写」这件事在非 ASCII 上不保证一致。**

第十条是「`sphWarn` 收到一个空模板」：打 `WARNING: `、再打空、再换行——**出一行只有前缀的告警。**

第十一条是「`sphWarn` 的格式串含两个占位、但只给一个参数」：编译期告警（有 `format` 注解时）；**若编译不过这个检查、运行期行为未定**。

第十二条是「`StringSet` 的 `Delete` 删一个不存在的键」：基类的删除返回什么由那个表定义——**本页不展开它的返回值。**

第十三条是「`ToLower` 上一串已经全小写的」：每个字符 `tolower` 后不变——**于是它对幂等。**

第十四条是「同一个 `Str_t` 再 `ToLower` 一次」：结果不变。**这条与上一条同一件事。**

第十五条是「一个 `StringSet` 用 `begin`/`end` 遍历」：**逐键走一遍**；值都是真，所以遍历时「键」是唯一有用的信息。

第十六条是「`IsEmpty` 与 `GetLength()==0`」：两者语义一致。

第十七条是「`Hash` 与 `GetHash` 对同一个键」：前者得到 `sphCRC32` 的值、后者解引用后同一个值。**两条一致。**

第十八条是「`StringSet` 在构造时传入重复项」：两次 `Add` 同一个串 → 第二次返回假、**集合里仍只有一个**。
## 关键取舍

- **私有继承 + `using` 选择性公开。** 只露想要的；代价是每想多露一个要写一行。
- **`Add` 固定值为真。** 类里没有「值」概念；代价是基类还是那个布尔表。
- **`operator[]` 被改成「查」。** 与标准语义不同；代价是读代码的人容易误解。
- **空串哈希硬编码为 0。** 省一次 CRC；代价是「空键」与「哈希恰为 0 的非空键」撞在一起（CRC32 也可能给 0）。
- **`Hash` 返回 `int`。** 窄；代价是丢掉高位。
- **`CSphStrPtrHashFunc` 是一条适配层。** 容器要那一对；代价是多一层继承。
- **`format` 注解。** 编译期检查可变参数；代价是只在 GCC/Clang 生效。
- **`sphWarn` 输出到 `stdout`。** 简单；代价是与正常输出混流。
- **`sphAssert` 只在 Windows 调试构建里有实现。** 弹框可选；代价是平台间行为不同。


九条取舍的共同背景是**这是一批 `src/std` 下的通用小工具**：它们不带业务、只被别处调用。于是「少写、能复用」是第一目标。

再看 `StringSet` 的 `Add` 带着 `inline`——**在类内定义本来就是内联的，这个关键字多余。**
## 边界与常见误解

- **`StringSet` 的继承是私有的。** 外面看不出它是哈希表。
- **`operator[]` 是「查」、不是「取或建」。** 而且 `const`。
- **`Add` 的返回值是「是否新加」。** 第二次加同一个词给假。
- **空串的哈希是 0。** 硬编码。
- **`sphWarn` 输出到 `stdout`、不是 `stderr`。**
- **`format` 注解只在 GCC/Clang 上生效。** MSVC 不认。
- **`sphAssert` 在非 Windows 或 `NDEBUG` 下没有实现。** 消失在预处理里。
- **`ToLower` 会改传入的缓冲。** `const_cast`。

- **`Add` 返回「是否新加」。** 不是成败。
- **`Reset` 与 `IsEmpty` 都是引入的。** 不是自己写的。
- **空串是合法键。** 哈希给 0。
- **`tolower` 依 locale。** 非 ASCII 不保证。
- **空模板会出一条只有前缀的告警。** 不会报错。
- **格式不匹配只是编译期告警。** 有注解时才有。
- **`StringSet` 的体积等于基类。** 无额外字段。
- **`ToLower` 幂等。** 再转一次结果不变。
- **三个类型三层套。** 集合、容器别名、有序哈希。
- **遍历时只关心键。** 值恒为真。
- **`IsEmpty` 等价于长度为零。** 两个都露了。
- **`Hash` 与 `GetHash` 同一函数。** 一个按引用一个按指针。
- **`CSphOrderedHash` 的内部不在本页。** 只确认被用到。
- **构造时传入重复项不报错。** 集合只有一个。
- **`SmallStringHash_T` 的桶数默认 256。** 可调。
- **`VecTraits_T` 不是本页的重点。** 只确认那个构造收它。
- **`StringSet` 没有数据成员。** 全部状态在基类。
## 源码落点

- [`StringSet` 的私有继承与 `Add`](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.h#L41-L50)：`class StringSet: private SmallStringHash_T<bool>`、`using BASE = ...`、`return BASE::Add ( true, sKey )`。
- [`operator[]` 的三行与 `using` 清单](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.h#L52-L66)：`FindByKey` 与 `pEntry ? pEntry->second : false`、`using BASE::Delete; ...`、`Iterator_c`。
- [`CSphStrHashFunc::Hash` 的空串分支](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.cpp#L19-L22)：`sKey.IsEmpty() ? 0 : sphCRC32 ( sKey.cstr() )`。
- [`StringSet` 的两个构造函数](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.cpp#L26-L38)：两个 `for` 循环逐个 `Add`。
- [`CSphStrPtrHashFunc` 的适配](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.h#L25-L30)：`template <typename HashFunc = CSphStrHashFunc>`、`GetHash` 的 `*sKey`、`Equal` 的 `*sKey1 == *sKey2`。
- [`SmallStringHash_T` 的默认桶数](/D:/opensource-repos/search/manticoresearch/src/std/stringhash.h#L33-L35)：`template<typename T, int LENGTH = 256>`。
- [`sphWarn` 的格式注解](/D:/opensource-repos/search/manticoresearch/src/std/sphwarn.h#L15)：`__attribute__ ( ( format ( printf, 1, 2 ) ) )`。
- [`sphWarn` 的五句实现](/D:/opensource-repos/search/manticoresearch/src/std/sphwarn.cpp#L20-L29)：`va_start`、三句 `fprintf`/`vfprintf`、`va_end`。
- [`sphAssert` 的两层条件与弹框](/D:/opensource-repos/search/manticoresearch/src/std/checks.cpp#L18-L40)：`#if _WIN32` / `#ifndef NDEBUG`、`MessageBox`、`__debugbreak`、`exit(1)`。
- [`CSphString::EMPTY` 与 `ToLower`](/D:/opensource-repos/search/manticoresearch/src/std/string.cpp#L16-L27)：`char CSphString::EMPTY[] = "";`、`const_cast<char *> ( sVal.first )`、`*s = (char)tolower ( *s )`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/std/` 下 `stringhash.h`、`stringhash.cpp`、`sphwarn.h`、`sphwarn.cpp`、`string.cpp`、`checks.cpp`，本页所有符号的出处。
- [C++ 属性语法（`gnu::format`）](https://en.cppreference.com/w/cpp/language/attributes/format)：本页只用它确认「`format(printf, 1, 2)` 用来让编译器检查格式串与可变参数」这条语义。

## 与主核 / AI 的关系

这是「用现成容器拼出小工具」的一组做法：私有继承 + 选择性 `using` 让一个哈希表看起来像集合、`operator[]` 被改名成查、空串哈希硬编码；旁边一个告警函数靠属性注解把格式错误提到编译期。需要记住的三条边界是——`operator[]` 是查而不是取或建、空串的哈希是 0（可能与某些非空键撞上）、以及 `sphAssert` 在非 Windows 构建里根本没有实现。把第一条按标准容器理解，会在 `sSet["k"]` 处以为它顺手插入了一条。
