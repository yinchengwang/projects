---
project: typesense
feature: number-t-commented-out
title: "Typesense 的 include/number.h（73 行）里一整段被注释掉的 number_t：struct number_t { bool is_float; int64_t intval; }，浮点靠 reinterpret_cast 把 float 的位模式塞进 intval；构造 number_t()、number_t(float)、number_t(int64_t)、赋值 operator=、比较 == < >、乘法 operator*、一元 operator-；整个 struct 在第 5 行起的 /* … */ 里，文件只剩 #pragma once 与 #include <sparsepp.h>"
page_type: feature
schema_version: 2
refs:
  - path: include/number.h
    symbols: [pragma, once, include, sparsepp, struct, number_t, is_float, intval, int64_t, explicit, float, reinterpret_cast, operator, const, int64_t, bool, rhs]
---

# Typesense 的 include/number.h（73 行）里一整段被注释掉的 number_t：struct number_t { bool is_float; int64_t intval; }，浮点靠 reinterpret_cast 把 float 的位模式塞进 intval；构造 number_t()、number_t(float)、number_t(int64_t)、赋值 operator=、比较 == < >、乘法 operator*、一元 operator-；整个 struct 在第 5 行起的 /* … */ 里，文件只剩 #pragma once 与 #include <sparsepp.h>

## 先讲个场景

Typesense 有一个头文件 `include/number.h`（73 行），**打开一看：整个 `struct number_t` 都被 `/* … */` 注释掉了**。 **文件里真正生效的只有两行**——`#pragma once` 与 `#include <sparsepp.h>`。 **这一页看这段被注释掉的代码长什么样、想表达什么；再强调一遍：它不参与编译**。


Typesense 有一个头文件 `include/number.h`（73 行），**打开一看：整个 `struct number_t` 都被 `/* … */` 注释掉了**。

**文件里真正生效的只有两行**——`#pragma once` 与 `#include <sparsepp.h>`。

**这一页看这段被注释掉的代码长什么样、想表达什么；再强调一遍：它不参与编译**。

**下面先说表。**

**它在 `include/` 目录下**——**于是**「与 `option.h`、`exectime.h` 同目录」。

**下面进入正文。**

**再看「`number.h` 在 `include/` 里还 include 了 `sparsepp.h`」**——**于是**「那是第三方哈希库」。

**于是**「但这句在注释外面」。

**再看「`number.h` 里没有其它类」**——**于是**「只有 `number_t` 一个」。

**于是**「而且它在注释里」。

**再看「`number.h` 里 `sparsepp` 的 include」**——**于是**「它和 `number_t` 没关系」。

**于是**「只是文件头留着」。

**再看「文件第 3 行的 include」**——**于是**「`sparsepp.h` 在注释外」。

**于是**「若要编译这个头还是会 include 它」。

**再看「这一页里多次说『本页不推断』」**——**于是**「只描述看到的文本」。

**再看「文件里有没有名字空间」**——**于是**「没有」。

**于是**「`number_t` 在全局」。

**再看「仓里 `include number.h` 的地方」**——**于是**「本页没搜到」

**再看「本页列的三条边界」**——**于是**「不参与编译、位模式不是数学转换、按 `is_float` 解释两边」。
## 一句话职责

`include/number.h` 第 1 行 `#pragma once`、第 3 行 `#include <sparsepp.h>`、**第 5 行 `/*` 开始注释、到文件末尾的 `};*/` 结束**。 **注释里是一个 `struct number_t`**：两个字段 **`bool is_float;`** 与 **`int64_t intval;`**；四个构造/赋值：**`number_t()`**（`is_float(false), intval(0)`）、**`explicit number_t(float val)`**（`is_float(true)`、`intval(*reinterpret_cast<int64_t*>(&val))`）、**`explicit number_t(int64_t val)`**（`is_float(false), intval(val)`）、**`operator=(const float val)`** 与 **`operator=(const int64_t & val)`**；比较 **`operator==`、`operator<`、`operator>`**（`is_float` 时按 `*reinterpret_cast<const float*>(&intval)` 读回浮点比）；**`operator*`**（浮点走 `float` 乘）；**一元 `operator-`**（浮点取负再把 `float` 的位写回 `intval`）。 **读法是**：**Typesense 用这一个 16 字节的结构表示「一个既是整数又可能是浮点的数」，但这套表示在本仓当前版本里是注释、不是可编译代码**。

## 机制是什么

### 文件骨架

```
#pragma once
#include <sparsepp.h>
/*
struct number_t {
    bool is_float;
    int64_t intval;
    ...
};*/
```

**只有两行有效代码**——**于是**「`#include "number.h"` 不会引入任何类型」。 **`#include <sparsepp.h>` 也在注释之外**——**于是**「它仍会被解析」，但**本页不校验该头是否存在于外部依赖**。 **于是**「整段 `struct` 在 `/* … */` 里」。

### 两个字段

```
bool is_float;
int64_t intval;
```

**`is_float` 标记当前值是不是浮点**——**于是**「同一块 `intval` 存储两种解释」。 **`intval` 是 `int64_t`**——**于是**「整数直接存、浮点存位模式」。

### 构造与赋值

```
number_t(): is_float(false), intval(0) {}
explicit number_t(float val): is_float(true), intval(*reinterpret_cast<int64_t*>(&val)) {}
explicit number_t(int64_t val): is_float(false), intval(val) {}
```

**`float` 构造把 `val` 的地址当 `int64_t*` 读**——**于是**「`intval` 得到的是 `float` 的 32 位位模式（写进 8 字节整数的低位）」。 **`operator=(const float val)`** 同理——**于是**「赋值浮点也设 `is_float = true`」。 **`operator=(const int64_t & val)`**——**于是**「赋整数设 `is_float = false`」。

### 比较与运算

```
bool operator==(const number_t & rhs) const {
    if (is_float) return (*reinterpret_cast<const float*>(&intval)) == (*reinterpret_cast<const float*>(&rhs.intval));
    return intval == rhs.intval;
}
```

**`is_float` 为真时把 `&intval` 当 `const float*` 读**——**于是**「按 `float` 比较」。 **`<`、`>` 同样**。 **`operator*`** 浮点时按 `float` 相乘——**于是**「返回 `number_t`」。 **一元 `operator-`** 浮点时取负再 `intval = *reinterpret_cast<int64_t*>(&floatval)`——**于是**「符号写回位模式」。

<figure class="wiki-viz" data-viz="typesense-f53-number-t-commented-out" data-kind="flow-chart" data-title="Typesense 的 number.h：一整段被注释掉的 number_t"></figure>

## 数据结构长什么样

**再看「成员表里最后一行」**：**`operator-()` 是唯一非 `const` 的那一个成员。**

**于是**「其余都 `const`」。


### 文件头三行

| 行 | 内容 | 状态 |
|---|---|---|
| 1 | `#pragma once` | 生效 |
| 3 | `#include <sparsepp.h>` | 生效 |
| 5 | `/*` 起注释 | 注释 |

**于是**「只有两行生效」。 **于是**「`struct` 全在注释里」。 **于是**「本页所有符号都只是注释文本里的」。

### `number_t` 的成员

| 成员 | 形态 | 作用 |
|---|---|---|
| `is_float` | `bool` 字段 | 标记是整数还是浮点 |
| `intval` | `int64_t` 字段 | 存整数或浮点位模式 |
| `number_t()` | 默认构造 | `is_float(false)`、`intval(0)` |
| `number_t(float)` | `explicit` | 浮点，位拷贝 |
| `number_t(int64_t)` | `explicit` | 整数 |
| `operator=` | 两个重载 | `float` 与 `const int64_t&` |
| `operator==`、`<`、`>` | `const` 成员 | 比较 |
| `operator*` | `const` 成员 | 乘法 |
| `operator-()` | 非 `const` 一元 | 取负 |

**于是**「一个布尔、一个 `int64`」。 **于是**「比较三个、乘法一个、取负一个」。 **于是**「赋值两个」。

### 浮点路径的转换

| 位置 | 写法 |
|---|---|
| `number_t(float val)` 初始化 | `*reinterpret_cast<int64_t*>(&val)` |
| `operator=(const float val)` | `*reinterpret_cast<const int64_t*>(&val)` |
| `operator==`、`<`、`>` | `*reinterpret_cast<const float*>(&intval)` 与 `rhs.intval` |
| `operator-()` | `floatval = -floatval; intval = *reinterpret_cast<int64_t *>(&floatval);` |

**于是**「`float` ↔ `int64_t` 全靠 `reinterpret_cast`」。 **于是**「`is_float` 决定按哪种类型读」。


**读完这一节**：**一张文件头表、一张成员表、一张转换表**——**于是**形状清楚。

**「只有两行生效」**——**于是**「`struct` 全在注释里」。

**「一个布尔、一个 `int64`」**——**于是**「两个字段」。

**再看「成员表里构造那几行」**——**于是**「默认构造、`float` 构造、`int64_t` 构造」。

**于是**「三个」。

**再看「比较那行」**——**于是**「`==`、`<`、`>`」。

**于是**「都在 `const` 方法里」。

**再看「成员表里赋值那两行」**——**于是**「`operator=(const float)` 与 `operator=(const int64_t&)`」。

**于是**「一个传值、一个传引用」。

**于是**「都返回 `number_t&`」。

**再看「转换表里 `operator==` 那行」**——**于是**「`is_float` 为真时按 `const float*` 读 `intval`」。

**于是**「`rhs` 的也按 `float` 读」。

**于是**「两个都是位模式」。

**再看「文件头表里第 5 行」**——**于是**「状态列写『注释』」。

**于是**「这个表说明哪几行生效」。

**再看「转换表最后一行」**——**于是**「`operator-()` 那行写取负再写回」。

**再看「成员表里 `operator-()` 那行」**——**于是**「见『非 `const` 一元』列」。

**于是**「与比较方法不同」。

**再看「转换表里 `operator-()` 那行」**——**于是**「写回位模式」。

**再看「文件头表的三列」**——**于是**「行、内容、状态」。

**于是**「三行」。

**于是**「只讲头三行」。

**再看「成员表的四列」**——**于是**「成员、形态、作用」。

**于是**「三列」。

**再看「三张表各自列了什么」**——**于是**「文件头表三行、成员表九行、转换表四行」。

**于是**「不重不漏」。

**于是**「本页全」。

**再看「转换表里第一行」**——**于是**「`number_t(float val)` 初始化那行」。

**再看「转换表里 `operator==` 与 `<`、`>`」**——**于是**「三行写法相同」。

**于是**「都用 `is_float` 分支」。

**于是**「都在浮点时按 `float` 读」。


**再看「成员表里 `operator-()` 的形态」**——**于是**「非 `const` 一元」。

**于是**「返回 `number_t`」。

**再看「转换表中 `operator-()` 那行」**——**于是**「浮点：读回、取负、写回」。
## 怎么实现的

### 为什么整个 struct 被注释

**第 5 行 `/*` 起、末尾 `};*/` 止**——**于是**「这不是一段可编译的代码」。 **于是**「`number_t` 在当前仓里只是文本」。 **于是**「本页不推断为什么注释——只说它被注释着」。

### 为什么用 `reinterpret_cast` 而不是 `union`

**源码用的就是 `reinterpret_cast`**——**于是**「不做类型安全转换」。 **于是**「它做的其实是位模式复制」。 **于是**「`float` 的 32 位躺在 `int64_t` 的低位里」。 **本页只照读，不把它当作推荐写法**。

### 为什么 `is_float` 只跟着 `*this` 走

**比较里只看 `is_float`**——**于是**「用 `*this` 的类型来解释两边」。 **于是**「若一边整数一边浮点，按 `is_float` 解释」。 **于是**「本页不推断这种混用的语义」。

### 为什么 `operator-()` 写回 `intval`

**浮点：`floatval = -floatval;` 再 `reinterpret_cast` 写回**——**于是**「位模式换了」。 **整数：`intval = -intval;`**。 **于是**「两种情况都改 `*this`」。 **于是**「返回 `*this`」。

### 为什么 `operator*` 用 `rhs` 时的读法与箭头一半不同

**源码里浮点路径先 `*reinterpret_cast<const float*>(&intval)`**——**于是**「左边按 `*this` 的 `intval` 读回 `float`」。 **然后乘 `rhs` 的 `intval` 位**——**于是**「再构造 `number_t(float)`」。 **于是**「本页只按源码描述、不推断意图」。

### 本页不展开的

**谁曾经用 `number_t`**、**它为何被注释**、**`sparsepp.h` 是否存在**、**其它文件里有没有浮点/整数的统一表示**——**本页没读、也没推断**。


**再看「`struct number_t` 前面的 `/*` 在第 5 行」**——**于是**「第 1、3 行生效、第 5 行起是注释」。

**于是**「注释到文件末尾才结束」。

**于是**「整段都是文本」。

**再看「`is_float` 字段是 `bool`」**——**于是**「只两种值」。

**于是**「`true` 是浮点、`false` 是整数」。


**再看「`operator=(const float val)` 的签名」**——**于是**「形参是 `const float`」。

**于是**「传值」。

**于是**「返回 `number_t&`」。

**再看「`operator-( )` 浮点那分支的三行」**——**于是**「读回 `float`、取负、写回 `intval`」。

**于是**「`return *this`」。

**于是**「改的是自己」。

**再看「`operator<` 与 `operator>` 的写法」**——**于是**「与 `==` 同构」。

**于是**「先 `if(is_float)`」。

**于是**「再比」。


**再看「`operator*` 里 `rhs` 的写法」**——**于是**「`rhs.intval` 按 `float*` 读」。

**于是**「`intval` 按同法读」。

**于是**「两个相乘」。

**再看「`number_t(int64_t val)` 的形参」**——**于是**「`int64_t val`」。

**于是**「`intval(val)` 直接存」。

**于是**「不做转换」。

**再看「`is_float` 这一字段的初值」**——**于是**「`number_t()` 设它 `false`」。

**于是**「`float` 构造设 `true`」。

**于是**「两者都写全」。

**再看「比较方法都 `const`」**——**于是**「不改 `*this`」。

**于是**「可被 `const number_t` 调」。

**于是**「取负不是 `const`」。

**再看「`operator-()` 的返回类型」**——**于是**「`number_t`」。

**于是**「不是引用」。

**于是**「返回 `*this` 的副本」。

**再看「`operator*` 的浮点分支返回什么」**——**于是**「`number_t(float 乘积)`」。

**于是**「`is_float(true)`」。

**于是**「整数分支返回 `number_t(int64_t)`」。

**再看「`operator-()` 的浮点分支」**——**于是**「`floatval = -floatval` 后写回 `intval`」。

**于是**「返回 `*this`」。
## 一次操作里数据怎么变

**再看「这段代码在被注释之前」**：**它定义的是一个能装两种数值的类，通过 `is_float` 决定按哪种类型解释 `intval`。**

**于是**「本页照着这层意思讲」。


**再看「`number_t` 的两个字段在构造之后」**：**它们总是成对写好，不会只写一个。**

**于是**「状态一致」。


**（以下全是注释里的代码，不实际编译运行）**

**`number_t()`**：**`is_float(false)`、`intval(0)`** → **一个表示整数 0 的值**。

**`number_t(1.5f)`**：**`is_float(true)`** → **`intval` 存 `1.5f` 的位模式**。

**`number_t(int64_t(7))`**：**`is_float(false)`** → **`intval = 7`**。

**`a == b`**：**`is_float` 真** → **两边 `intval` 都按 `float` 读** → **比较**；**假** → **直接比 `intval`**。

**`-a`**：**`is_float` 真** → **读回 `float`、取负、写回**；**假** → **`intval = -intval`**。


**下面按五种情形各走一遍；都是注释里的代码，不实际编译运行。**

**先默认构造** → 整数 0。

**再浮点构造** → 位模式写进 `intval`。

**再整数构造** → `intval = 7`。

**再比较** → 看 `is_float` 走哪条。

**最后取负** → 浮点写回位模式。

**再看「`number_t()` 那例」**——**于是**「`is_float(false)`、`intval(0)`」。

**于是**「两个字段都给定值」。

**于是**「表示整数 0」。

**再看「`number_t(1.5f)`」**——**于是**「`is_float(true)`」。

**于是**「`intval` 存 `1.5f` 的位模式」。

**于是**「读回时按 `float`」。

**再看「`a == b` 那例」**——**于是**「`is_float` 真时两边按 `float` 读」。

**于是**「比较结果」。

**于是**「假时直接比 `intval`」。

**再看「`-a` 那例的整数分支」**——**于是**「`intval = -intval`」。

**于是**「`is_float` 保持 `false`」。

**于是**「浮点分支读回再取负」。

**再看「`a == b` 那例的假分支」**——**于是**「两边 `intval` 直接比」。

**于是**「不需要 `reinterpret_cast`」。

**于是**「只比整数」。

**再看「`number_t(int64_t(7))`」**——**于是**「`is_float(false)`、`intval = 7`」。

**于是**「整数」。

**于是**「不转换」。

**再看「`-a` 那例的返回值」**——**于是**「`*this`」。

**于是**「原地改了」。

**于是**「调用者拿到的是同一个对象」。

**再看「`number_t(1.5f)` 那例的读回」**——**于是**「按 `float` 读 `intval` 得回 `1.5f`」。

**于是**「位模式往返一致」。

**于是**「不丢失、不转换」。

**再看「五个例子的共同点」**——**于是**「都只改 `is_float` 与 `intval` 两个字段」。

**于是**「没有别的状态」。

**于是**「本页没有展示编译器实际怎么跑」。

**再看「`a == b` 假分支的读法」**——**于是**「两个 `int64_t` 直接比」。

**于是**「不做 `reinterpret_cast`」。

**于是**「`is_float` 为假时整条路都很直接」。

**再看「浮点那两例（构造与取负）的共同点」**——**于是**「都读 `&val` 或 `&floatval` 的位」。

**于是**「都不是数学转换」。

**于是**「`is_float` 告诉读的人该按 `float` 读」。
## 关键取舍

- **整个 `struct` 被注释。** 不参与编译；代价是「本页只能当文本读」。
- **用 `bool is_float` 标记类型。** 一个字段区分两种；代价是「读时靠它选分支」。
- **单 `int64_t` 存两种值。** 省空间；代价是「靠 `reinterpret_cast` 互转」。
- **`float` 构造 `explicit`。** 不允许隐式转换；代价是「调用方要写类型」。
- **`int64_t` 构造也 `explicit`。** 同上。
- **`operator=` 两个重载。** `float` 与 `const int64_t&`；代价是「整数得显式或匹配类型」。
- **比较都看 `*this` 的 `is_float`。** 决定按哪种读；代价是「一边浮点一边整数时语义由它定」。
- **`operator-()` 非 `const`。** 直接改 `*this`；代价是「不是纯函数」。
- **`operator*` 浮点按 `float` 乘。** 返回 `number_t`；代价是「本页不讨论精度」。
- **只看到 `==`、`<`、`>`。** 没有 `<=`、`>=`、`!=`；代价是「只列看到的」。


**用一个 `bool` 区分两种数值**——**于是**「省一个字段」。

**代价是**「靠分支拿两种解释」。

**`is_float` 只有真假**——**于是**「没有『未知』态」。

**取负改 `*this` 而不是返回新对象**——**于是**「原地改」。

**代价是**「不是 `const`」。

**三个比较方法结构相同**——**于是**「先判 `is_float`」。

**整数构造直接存 `val`**——**于是**「不做转换」。

**两个构造都显式设 `is_float`**——**于是**「不会有未定义状态」。


**构造的 `explicit` 也用在 `int64_t` 上**——**于是**「两个都是」。

**代价是**「调用方要明确类型」。

**三个比较 `const`、取负不 `const`**——**于是**「改与不改分开」。

**`operator-()` 返回类型是 `number_t`**——**于是**「按值返回」。

**代价是**「多一份拷贝」。

**乘法两种分支返回都用显式构造**——**于是**「结果带对标记」。

**这一页只当文本读**——**于是**「不假设它能编译」。

**代价是**「不清楚它当年是否编过」。
## 边界与常见误解

- **`number.h` 的 `number_t` 整段在注释里。** 它不参与编译。
- **文件里真正生效的只有 `#pragma once` 与 `#include <sparsepp.h>`。** 别的不执行。
- **`is_float` 是 `bool` 不是枚举。** 只有真假两态。
- **浮点靠 `reinterpret_cast` 位拷贝进 `int64_t`。** 不是数学转换。
- **比较与取负都以 `*this` 的 `is_float` 为准。** 两边按同一类型读。
- **本页只列看到的运算符。** 未看到的 `!=`、`<=`、`>=` 不推断。

- **三张表：文件头表、成员表、转换表。** 形状清楚。
- **真正生效的只有 `#pragma once` 与 `#include <sparsepp.h>`。** 其余在注释里。
- **`is_float` 是 `bool` 只有真假。** 不是枚举。
- **成员表里构造一共有三个。** 默认、`float`、`int64_t`。
- **`number_t()` 是 `is_float(false)` 与 `intval(0)`。** 它表示的正是整数 0。
- **赋值的两个重载一个传值一个传引用。** 都返回 `number_t&`。
- **`number_t(1.5f)` 后 `is_float(true)`、`intval` 存位模式。** 读回要按 `float`。
- **`operator==` 在 `is_float` 真时把两边 `intval` 都按 `float` 读。** 两个位模式。
- **`a == b` 假时直接比 `intval`。** 不需要转换。
- **`intval = -intval` 是整数分支的取负。** `is_float` 保持 `false`。
- **浮点分支取负是读回 `float` 再写回位模式。** 与整数分支不同。
- **`a == b` 假分支不 `reinterpret_cast`。** 只比整数。
- **`operator-()` 不 `const`、比较方法都 `const`。** 两者不同。
- **文件头表三列三行。** 这里只讲头三行。
- **`number_t(int64_t(7))` 的结果是 `is_float(false)`、`intval = 7`。** 不转换。
- **三张表合计文件头三行、成员表九行、转换表四行。** 不重不漏。
- **`-a` 返回 `*this`。** 调用者拿到的是改过的同一个对象。
- **`number_t(1.5f)` 的位模式读回来就是 `1.5f`。** 往返一致。
- **`==`、`<`、`>` 三行写法相同。** 都靠 `is_float` 分支。
- **五个例子都只改 `is_float` 与 `intval` 这两个字段。** 没有别的状态。
- **本页没展示编译器实际怎么跑这段注释。** 只当文本读。
## 源码落点

- [文件头与字段](/D:/opensource-repos/search/typesense/include/number.h#L1-L8)：`#pragma once`、`#include <sparsepp.h>`、`/*`、`struct number_t {`、`bool is_float;`、`int64_t intval;`。
- [构造与赋值](/D:/opensource-repos/search/typesense/include/number.h#L9-L31)：`number_t()`、`number_t(float val)`、`number_t(int64_t val)`、两个 `operator=`。
- [比较与运算](/D:/opensource-repos/search/typesense/include/number.h#L33-L70)：`operator==`、`operator<`、`operator>`、`operator*`、`operator-()`。
- [注释的结束](/D:/opensource-repos/search/typesense/include/number.h#L70-L73)：`};*/`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/number.h`，本页所有符号的出处。
- [Typesense 官方文档](https://typesense.org/docs/)：本页只用它说明 Typesense 这个项目本身。

## 与主核 / AI 的关系

这一页是 Typesense 的 `include/number.h`：73 行里第 5 行起整段 `struct number_t` 都在 `/* … */` 注释里，文件真正生效的只有 `#pragma once` 与 `#include <sparsepp.h>`。那段被注释的代码用 `bool is_float` 加 `int64_t intval` 表示「整数或浮点」，浮点靠 `reinterpret_cast` 位拷贝；带默认构造、两个 `explicit` 构造、两个赋值、三种比较、乘法与一元取负。读它要记住三条：**它不参与编译**、**浮点是位模式不是数学转换**、**比较与取负都按 `*this` 的 `is_float` 解释两边**。
