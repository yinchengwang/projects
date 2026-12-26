---
project: manticoresearch
feature: fnv64-three-variants-and-base64-padding
title: "同一件乘法在同一个文件里有三种写法：一个只为基准对照的移位相加、一个直接乘素数的现在版、一个读到零结尾的连续版；以及 Base64 末尾补几个等号的算法"
page_type: feature
schema_version: 2
refs:
  - path: src/std/fnv64.cpp
    symbols: [sphFNV64, sphFNV64_old_for_bench, sphFNV64cont, SPH_FNV64_SEED, FNV_64_PRIME, BYTE]
  - path: src/std/base64.cpp
    symbols: [DecodeBase64, EncodeBase64, DecodeBinBase64, EncodeBinBase64, CSphString, transform_width, binary_from_base64, base64_from_binary, trim_right_copy_if]
  - path: src/std/crc32.cpp
    symbols: [sphCRC32, CRC32_step, DWORD, BYTE]
---

# 同一件乘法在同一个文件里有三种写法：一个只为基准对照的移位相加、一个直接乘素数的现在版、一个读到零结尾的连续版；以及 Base64 末尾补几个等号的算法

## 先讲个场景

有一个 64 位哈希函数，每个字节做两步：**先异或**、**再乘一个素数**。这个素数 `0x100000001b3` 有个特性——可以拆成六个二的不同幂相加。于是「乘它」与「左移若干次再相加」在运行期完全等价。

**同一个文件里同时留了这两种写法**：一个叫 `_old_for_bench`（旧的、只为基准对照），一个是不带后缀的现在版。另有一个「读到零结尾」的连续版本 `sphFNV64cont`。

另一处是 Base64：编码后末尾要补几个 `=` 才对长度。**补几个**由输入长度模 3 的余数决定。


第二层麻烦在**「同一个哈希要适应两种输入」**：一段以零结尾的字符串（有终止符、不含零）、一段已知长度的二进制（可能含零）。前者不必给长度、后者必须给。

而这套编解码的「补位规则」对外是一个契约：任何按它的输出去解的一方，都假定末尾的等号个数是「使总长成为 4 的倍数」而补的。

第三层是**「同一段数据在不同函数里的清尾方式」**：文本版用 Boost 的复制式裁剪、二进制版用手写的弹出循环。
## 一句话职责

`fnv64.cpp` 里三个函数做同一件 FNV 哈希，只是「循环怎么停」与「一步怎么写」不同。`base64.cpp` 里四个函数各负责一个方向的编码或解码，**编码方向的末尾补 `(3 - 长度 % 3) % 3` 个 `=`**。

## 机制是什么

### 「移位相加」与「乘法」为什么等价

看那个素数 `0x100000001b3`：写成二进制是「**2 的 40 次方 + 2 的 8 次方 + 2 的 7 次方 + 2 的 5 次方 + 2 的 4 次方 + 2 的 1 次方 + 1**」。

于是 `hval *= 素数` 等于：

```
hval += (hval << 1) + (hval << 4) + (hval << 5) + (hval << 7) + (hval << 8) + (hval << 40);
```

**这六个左移项正是「把 `hval` 乘上素数的每一位那次」**。而 `hval` 自己（乘 1 那项）也加进去，所以总共是六项移位加一次自身加。

**用移位写的动机是「编译器当年不擅长把乘法识别成更便宜的指令」**。——注释原话「gcc optimization」。

**而现在版的注释说明这条已无意义**：

> 「in current reality there is no sense to use shift vs mul (clang will recognize and make multiplication anyway)」

于是现在版直接写 `hval *= FNV_64_PRIME;`，把移位公式留作注释被「划掉」（`//` 注释掉）。

**「旧写法留着而不是删掉」的理由就是那个函数名**——`_old_for_bench` 说明它专门用于基准对照。

<figure class="wiki-viz" data-viz="manticore-f31-fnv-three-variants" data-kind="flow-chart" data-title="两种 FNV 写法：移位相加与乘法"></figure>

### 三个版本的差别只在「怎么停」

| 函数 | 参数 | 循环终止条件 |
|---|---|---|
| `sphFNV64(s)` | 只要一个指针 | 转调 `sphFNV64cont(s, 种子)`，读到零 |
| `sphFNV64(s, iLen, uPrev)` | 指针 + 长度 + 上一值 | `for ( ; iLen>0; iLen-- )` |
| `sphFNV64cont(s, uPrev)` | 指针 + 上一值 | `while ( *p )` |

**带长度的版本能处理二进制数据**（里面可能有零字节）；**读到零的版本只能处理以零结尾的字符串**，但它不需要长度参数。

`uPrev` 这个参数在三处都出现——**它让哈希可以接续上一段**：把某段的输出当下一段的输入，两段连起来哈希与一次哈希相同（FNV 的这个性质来自「状态可累加」）。

### Base64 补几个等号

```
return sTmp.append((3 - sVal.size() % 3) % 3, '=').c_str();
```

**这一行是「补位」的全部**：输入长度模 3 的余数决定补几个 `=`。逐个取值看：

| 输入长度 % 3 | `(3 - 余数) % 3` | 补几个等号 |
|---|---|---|
| 0 | `(3 - 0) % 3 = 0` | 不补 |
| 1 | `(3 - 1) % 3 = 2` | 补两个 |
| 2 | `(3 - 2) % 3 = 1` | 补一个 |

**那个「再模 3」是必要的**：余数为 0 时 `3 - 0 = 3`，再模 3 得 0——**若不模，输入长度是 3 的倍数时会补 3 个等号、变成错的**。

<figure class="wiki-viz" data-viz="manticore-f31-base64-padding-table" data-kind="matrix-grid" data-title="余数与等号个数"></figure>


把这两层放在一起看，这一页的主题是**「同一算法在不同写法下如何保持等价」**：FNV 的三个版本对同一输入给同一结果，Base64 的补位公式对三种余数各给出正确个数。

「先异或再乘」这条顺序不能颠倒——若先乘再异或，算出的就不是 FNV。**这两个字节级的步骤顺序是算法定义的一部分**，不是可以写错的细节。
## 数据结构长什么样

### 六个函数全是借 Boost 的迭代器

`base64.cpp` 里所有的编码与解码都用 Boost 的 `archive::iterators`：

- **解码**：`transform_width<binary_from_base64<const_iterator>, 8, 6>` —— 每 6 位输入变 8 位输出；
- **编码**：`base64_from_binary<transform_width<const_iterator, 6, 8>>` —— 每 8 位输入变 6 位输出。

**`transform_width<源, 输出位宽, 输入位宽>` 这个模板把「位宽不同」的转换封装成一个迭代器**——于是「从 Base64 变二进制」只是一段范围构造。

于是两个函数都把「迭代器范围」直接传给 `std::string` 的构造器：`std::string(It(begin), It(end))`。**这是「把迭代器当数据」的典型写法——无需循环体。**

### 四个方向的两两形态

| 函数 | 输入 | 输出 | 方向 |
|---|---|---|---|
| `EncodeBase64` | `CSphString` | `CSphString` | 文本进、文本出 |
| `DecodeBase64` | `CSphString` | `CSphString` | 文本进、文本出 |
| `EncodeBinBase64` | 字节向量 | `CSphString` | 二进制进、文本出 |
| `DecodeBinBase64` | `CSphString` | 字节向量 | 文本进、二进制出 |

**「文本版」两进两出 `CSphString`，「二进制版」用 `VecTraits_T<BYTE>`/`CSphVector<BYTE>`。** 这条对称让「编解码一段文本」与「编解码一段二进制」各有专门入口。


### 三个哈希函数的输入形态

`fnv64.cpp` 里三个函数都以 `const void *` 接收数据——**不关心是字符串还是字节数组**。这条「通用指针」的签名让同一个哈希既能算字符串也能算结构体。

而「读到零」那个版本依赖「数据里有终止零」——**这条前提对字节数组不成立**（数组里可能有零、末尾也未必有零）。于是它只适合字符串。

### Base64 的「两种输入不同」

`EncodeBase64` 与 `EncodeBinBase64` 的差别在于输入的容器：前者用 `CSphString`（内部是 `std::string`）、后者用 `VecTraits_T<BYTE>`。**两者在实现里都被转成 `string_view` 或 `std::string` 的迭代器范围**——于是处理逻辑完全相同、只是入口类型不同。

`DecodeBinBase64` 的输出是一个 `CSphVector<BYTE>`——**它先 `Reserve` 一段容量**：`dDst.Reserve(dDst.GetLength() + ((sVal.size() + 2) / 3) * 4)`。

`crc32.cpp` 里两个函数的起始值写法不同：读到零版的 `~( (DWORD)0 )` 是「全一」的反，带长度版的 `~uPrevCRC` 是「上一值的反」。**两条都是「先把输入取反、再喂进步骤、最后取反回来」这条 CRC 的标准做法。**

四个 Base64 函数各返回「成功与否」的不同方式：两个 `Decode` 是 `bool`，两个 `Encode` 直接返回 `CSphString`——**编码没有失败路径**（任何字节序列都能编出来），所以不必返回布尔。

这条「有失败才要布尔」的对称让两个解码函数有返回值、两个编码函数只有结果。

三个文件都是「纯函数集合」——**没有任何类、没有成员状态**。于是它们可以被任意次调用而不必担心副作用。

三个文件导入的头也说明了它们的依赖：`ints.h` 提供位宽类型、`crc32.h` 提供步骤宏。
## 怎么实现的

### 空指针的那条防御

`sphFNV64cont` 里：

```
if ( !p )
    return uPrev;
```

**指针为空时返回「上一值」而不是报错**——于是「拿一个空指针来续」这件事退化为「什么都没加」。这条防御让调用方不必先判空。

**而带长度的 `sphFNV64(s, iLen, uPrev)` 没有这个判断**——它假定 `iLen` 与指针一致：`iLen` 为 0 时循环一次也不执行（返回 `uPrev`），但指针为空且 `iLen` 非零时会解引用空指针。**两条路径的防御不一样**。

### `catch (...)` 吞掉解码失败

`DecodeBase64` 与 `DecodeBinBase64` 都用 `try / catch (...)` 包住解码：

```
try { ... }
catch (...) { return false; }
return true;
```

**「捕获所有异常、换算成 `false`」**——于是「这段 Base64 不合法」这件事被表达成一个布尔返回值，而不是一个异常。

**这对调用方是一个简化**：两种失败（格式不对、长度不对）都只会得到 `false`。代价是**无法区分失败原因**。

### 二进制版的尾部清零

`DecodeBinBase64` 在解码之后多一段：

```
while ( dDst.GetLength() && dDst.Last()=='\0' )
    dDst.Pop();
```

**把结果末尾的零字节逐个弹出**——这是为「文本版解码会带出尾零」而做的清理。**文本版 `DecodeBase64` 里对应的是 `boost::algorithm::trim_right_copy_if(..., c=='\0')`**——两处做同一件事、写法一处用 Boost、一处用手写循环。


`crc32.cpp` 的两个 `sphCRC32` 与 FNV 的两个版本是同一个形状：**一个读长度、一个读到零**。而 CRC 还有一条 FNV 没有的做法：`uCRC = ~uPrevCRC` 起步、末尾 `~uCRC`——**两次取反**。这条「先取反、算完再取反」是 CRC 算法的标准步骤（让「初始全一」与「结果取反」成立）。

`EncodeBinBase64` 里那个 `std::string_view sVal { (const char *)dSrc.Begin(), (std::string_view::size_type)dSrc.GetLength() }`——**把一段 `BYTE` 数组包装成一个 `string_view`**，于是迭代器可以按字符逐个走。

`base64.cpp` 里有一个值得注意的细节：`DecodeBase64` 把 `boost::algorithm::trim_right_copy_if(...)` 的结果再 `.c_str()` 一次——**就是从 `std::string` 转成 `CSphString` 的构造路径**。那条 `trim_right_copy_if` 返回一个 `std::string`（`_copy` 是「返回新串」而不改原串）。
## 一次操作里数据怎么变

设 `EncodeBase64("hello")`。长度 5，模 3 得 2 → 补 `(3 - 2) % 3 = 1` 个 `=`。于是输出是 `aGVsbG8=`。

设输入长度 4（模 3 得 1）→ 补 `(3 - 1) % 3 = 2` 个 `=`。

设输入长度 3（模 3 得 0）→ 补 `(3 - 0) % 3 = 0` 个——**这里若写成 `3 - 余数` 而不模 3，会补 3 个**。

再看 `sphFNV64("abc", 3, 种子)`：循环三次（`iLen` 从 3 到 0），每次异或当前字节、乘素数，返回 64 位哈希。

`sphFNV64cont("abc", 种子)` 走 `while (*p)`，同样三次后遇到终止零退出——**两版对同一字符串给出同样结果**（前提是字符串以零结尾、且里面没有零）。

最后，空指针传给 `sphFNV64cont`：直接 `return uPrev`。


第六条是「`DecodeBase64("aGVsbG8=")`」：迭代器范围把 8 个输入字符按 6 位变 8 位换算回 5 个字节，再 `trim_right_copy_if` 去掉尾零、返回 `hello`。

第七条是「解码一个含非法字符的串」：`binary_from_base64` 的迭代器在遇到非法字符时可能抛异常——被 `catch (...)` 接住、返回 `false`。**这次调用不区分「非法字符」与「长度不对」两种失败。**

第八条是「`uPrev` 用来接续两段」：第一段算到一半停下，把当前哈希传出，第二段拿它当 `uPrev` 继续——**结果与把两段拼起来一次算相同**。

这条「可接续」的性质来自「状态就是一个 64 位值」——若哈希需要更多状态（比如带长度参数的表）就做不到。

第九条是「`sphFNV64("", 0, 种子)` 传长度零」：循环 `for ( ; iLen>0; iLen-- )` 一次也不执行、直接返回 `uPrev`（等于种子）。**空串的哈希就是种子本身。**

第十条是「`sphFNV64cont` 收到一个空字符串（首字节就是零）」：`while ( *p )` 立刻退出、同样返回种子。**两条路径对空输入一致。**

第十一条是「二进制数据里含零字节」：`DecodeBinBase64` 解出来的数组里若有零，末尾那圈弹出循环**只会弹出末尾连续的零**、中间的零保留——于是「数据里有零」与「尾部补零」被区分开。

第十二条是「`EncodeBinBase64` 编一段二进制」：把字节数组包成 `string_view`、走同一套 `base64_from_binary` 迭代器、再补等号。**与 `EncodeBase64` 的差别只有输入容器。**

第十三条是「`sphCRC32(s)` 读到零」：与 FNV 的读零版形状相同——`~( (DWORD)0 )` 起步、遇到零字节停、末尾取反。
## 关键取舍

- **同文件留三种写法。** 一个对照、两个实用；代价是读文件的人要分清哪个是「现役」。
- **旧写法用名标明用途。** `_old_for_bench` 让意图可见；代价是它仍是编译进二进制的代码。
- **读到零的版本 + 带长度的版本。** 两种输入都覆盖；代价是两者对空指针的防御不一致。
- **`uPrev` 让哈希可接续。** 分段可流式；代价是调用方要管住那个状态。
- **直接乘素数而不是移位相加。** 写法直观；代价是注释里那段移位公式不再是活代码。
- **用 Boost 迭代器而不是手写循环。** 代码短；代价是依赖 Boost、且位宽转换这个细节藏在模板里。
- **`catch (...)` 判失败。** 调用方只看布尔；代价是无法区分失败原因。
- **尾零清理两处写法不同。** 各用所在环境的惯用法；代价是读两处时要认出它们是一回事。


八条取舍的共同背景是**这是一组底层工具函数**：它们被各处反复调用，于是「微优化」「对照基准」「两种输入形态」这些事都值得单独处理。
## 边界与常见误解

- **`(3 - 长度 % 3) % 3` 里的第二个 `% 3` 不能省。** 长度是 3 的倍数时不补等号。
- **`sphFNV64cont` 对空指针返回上一值。** 带长度的版本没有这个判断。
- **读到零的版本不能处理含零字节的二进制。** 那会提前停。
- **`catch (...)` 把解码失败变成 `false`。** 无法区分原因。
- **旧写法是编译进二进制的。** 不是被注释掉或屏蔽掉的。
- **二进制解码后要清尾零。** 文本版用 Boost 的 `trim_right_copy_if`。
- **`uPrev` 让两段哈希与一段相同。** 这是 FNV 状态可接续的性质。

- **`binary_from_base64` 遇非法字符会抛、被 `catch (...)` 吞。** 结果是 `false`。
- **`CSphString` 与 `VecTraits_T<BYTE>` 两套入口各管文本与二进制。** 实现里都转成迭代器范围。
- **`uPrev` 让两段哈希等价于一段。** 因为状态只是一个 64 位值。
- **`sphFNV64(s)` 只是转调连续版。** 它没有自己的循环。
- **空输入的哈希就是种子。** 两个版本一致。
- **`EncodeBinBase64` 把字节数组包成 `string_view`。** 于是迭代器能按字符逐个走。
- **尾零清理只弹末尾连续的零。** 中间的零保留。
- **只有 `Decode` 两个函数返回布尔。** 编码没有失败路径。
- **三个文件都是纯函数集合。** 无成员状态、无副作用。
- **编码怎么回事与解码对称。** 两方向用同一套位宽变换。
## 源码落点

- [老的移位相加与注释](/D:/opensource-repos/search/manticoresearch/src/std/fnv64.cpp#L21-L41)：`sphFNV64_old_for_bench` 里那行六个左移的和、以及 `// gcc optimization` 注释。
- [现在版直接乘素数](/D:/opensource-repos/search/manticoresearch/src/std/fnv64.cpp#L44-L61)：`constexpr uint64_t FNV_64_PRIME = 0x100000001b3ULL`、`hval ^= ...` 与 `hval *= FNV_64_PRIME`、以及那句「no sense to use shift vs mul」。
- [读到零的连续版](/D:/opensource-repos/search/manticoresearch/src/std/fnv64.cpp#L64-L83)：`sphFNV64cont` 的 `if ( !p ) return uPrev;` 与 `while ( *p )` 循环。
- [读零版转调连续版](/D:/opensource-repos/search/manticoresearch/src/std/fnv64.cpp#L21-L24)：`sphFNV64(s)` 一行转调 `sphFNV64cont(s, SPH_FNV64_SEED)`。
- [补等号的那一行](/D:/opensource-repos/search/manticoresearch/src/std/base64.cpp#L44-L53)：`EncodeBase64` 的 `sTmp.append((3 - sVal.size() % 3) % 3, '=')`。
- [解码的 `catch (...)` 与尾零清理](/D:/opensource-repos/search/manticoresearch/src/std/base64.cpp#L23-L37)：`trim_right_copy_if(..., c=='\0')` 与 `catch (...) { return false; }`。
- [二进制版的两处](/D:/opensource-repos/search/manticoresearch/src/std/base64.cpp#L56-L84)：`DecodeBinBase64` 的 `while ( ... Last()=='\0' ) Pop` 与 `EncodeBinBase64` 的 `VecTraits_T<BYTE>` 输入。
- [CRC 的两个做法](/D:/opensource-repos/search/manticoresearch/src/std/crc32.cpp#L18-L36)：`~(DWORD)0` 起步、逐字节 `CRC32_step`、末尾取反；带长度版本的 `~uPrevCRC` 接续。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/std/fnv64.cpp`、`src/std/base64.cpp`、`src/std/crc32.cpp`，本页所有符号的出处。
- [FNV 哈希算法](https://en.wikipedia.org/wiki/Fowler–Noll–Vo_hash_function)：本页只用它确认「异或一个字节再乘素数」这条 FNV-1a 步骤。

## 与主核 / AI 的关系

这是「同一个哈希在同文件里留三种写法」的一组做法：一个基准对照、一个带长度、一个读到零；以及 Base64 末尾那个 `(3 - n % 3) % 3` 的补位公式。需要记住的三条边界是——第二个模 3 不能省、读到零的版本遇零字节会提前停、以及 `catch (...)` 把解码失败抹成布尔。把第一条漏掉，会在输入长度是 3 的倍数时得到末尾多三个等号的错误编码。
