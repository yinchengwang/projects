---
project: manticoresearch
feature: sphinxversion-product-banner
title: "Manticore 的 src/sphinxversion.cpp（36 行）：#ifndef BANNER_TAG 默认空串否则空格加 BUILD_TAG；GIT_TIMESTAMP_ID 默认 000101；VERNUMBERS 默认 7.7.7（注释说已弃用）；PRODUCT_VERSION = VERNUMBERS SPH_GIT_COMMIT_ID @ GIT_TIMESTAMP_ID BANNER_TAG；PRODUCT_NAME = Manticore PRODUCT_VERSION；PRODUCT_BANNER_TEXT 三行版权；导出 szMANTICORE_VERSION/NAME/BANNER/BANNER_TEXT 与 szGIT_COMMIT_ID/szGIT_BRANCH_ID/szGDB_SOURCE_DIR"
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxversion.cpp
    symbols: [gen_sphinxversion, BUILD_TAG, BANNER_TAG, GIT_TIMESTAMP_ID, VERNUMBERS, PRODUCT_VERSION, SPH_GIT_COMMIT_ID, PRODUCT_NAME, PRODUCT_BANNER_TEXT, Sphinx, Manticore, PRODUCT_BANNER, szMANTICORE_VERSION, szMANTICORE_NAME, szMANTICORE_BANNER, szMANTICORE_BANNER_TEXT, szGIT_COMMIT_ID, szGIT_BRANCH_ID, szGDB_SOURCE_DIR, SPH_GIT_COMMIT_ID, GIT_BRANCH_ID, GDB_SOURCE_DIR]
---

# Manticore 的 src/sphinxversion.cpp（36 行）：#ifndef BANNER_TAG 默认空串否则空格加 BUILD_TAG；GIT_TIMESTAMP_ID 默认 000101；VERNUMBERS 默认 7.7.7（注释说已弃用）；PRODUCT_VERSION = VERNUMBERS SPH_GIT_COMMIT_ID @ GIT_TIMESTAMP_ID BANNER_TAG；PRODUCT_NAME = Manticore PRODUCT_VERSION；PRODUCT_BANNER_TEXT 三行版权；导出 szMANTICORE_VERSION/NAME/BANNER/BANNER_TEXT 与 szGIT_COMMIT_ID/szGIT_BRANCH_ID/szGDB_SOURCE_DIR

## 先讲个场景

Manticore 启动时要打印版本与版权横幅。 **版本串「版本号 加 提交号 加 @ 时间戳 加 构建标签」在哪拼**——**于是**有 `src/sphinxversion.cpp`（36 行）。 **它把四个宏拼成 `PRODUCT_VERSION`、加个产品名 `PRODUCT_NAME`、再配三行版权文本，最后导出成几个 `const char *` 全局字符串**。


Manticore 启动时要打印版本与版权横幅。

**版本串「版本号 加 提交号 加 @ 时间戳 加 构建标签」在哪拼**——**于是**「有 `src/sphinxversion.cpp`（36 行）」。

**它把四个宏拼成 `PRODUCT_VERSION`、加个产品名 `PRODUCT_NAME`、再配三行版权文本，最后导出成几个 `const char *` 全局字符串**。

**下面先说表。**

**它在 `src/` 下**——**于是**「与 `indexfilebase.cpp`、`searchdssl_stub.cpp` 同目录」。

**下面进入正文。**

**再看「版权头：GPL」**——**于是**「Manticore、Andrew Aksyonoff、Sphinx Technologies」。

**再看「本文件没有 `namespace`」**——**于是**「全局名前缀 `sz`」。

**再看「文件末尾没换行注释」**——**于是**「最后一个导出是 `szGDB_SOURCE_DIR`」。

**再看「版权头里的年份 2017-2026」**——**于是**「Manticore Software LTD」。

**再看「文件无 `#pragma once`」**——**于是**「它是 `.cpp`」。

**再看「本文件没有函数定义」**——**于是**「只有宏与常量指针」。

**再看「文件里没有 `static`」**——**于是**「七个导出都是外部链接」。

**再看「这个文件属于 Manticore，历史可追溯到 Sphinx」**——**于是**「文件名仍是 `sphinxversion`」。

**再看「这个文件里没有 `#ifdef __cplusplus`」**——**于是**「它就是 C++ 源文件」。

**再看「本文件被引用的方式」**——**于是**「`#include` 它的头、或 `extern` 它的导出」。
## 一句话职责

- **`#include "gen_sphinxversion.h"`**——**于是**「生成的版本头」。
- **三个兜底**：`#ifndef BUILD_TAG` → `#define BANNER_TAG ""`，否则 `BANNER_TAG` 为 `" " BUILD_TAG`；`#ifndef GIT_TIMESTAMP_ID` → `"000101"`；`#ifndef VERNUMBERS` → `"7.7.7"`（注释说已弃用、数字现由 `sphinxversion.h` 定义）。
- **`PRODUCT_VERSION`** = `VERNUMBERS " " SPH_GIT_COMMIT_ID "@" GIT_TIMESTAMP_ID BANNER_TAG`
- **`PRODUCT_NAME`** = `"Manticore " PRODUCT_VERSION`
- **`PRODUCT_BANNER_TEXT`**：三行 `"Copyright …"`（Andrew Aksyonoff、Sphinx Technologies、Manticore Software LTD）
- **`PRODUCT_BANNER`** = `PRODUCT_NAME PRODUCT_BANNER_TEXT`
- **七个导出**：`szMANTICORE_VERSION`、`szMANTICORE_NAME`、`szMANTICORE_BANNER`、`szMANTICORE_BANNER_TEXT`、`szGIT_COMMIT_ID`、`szGIT_BRANCH_ID`、`szGDB_SOURCE_DIR`

## 机制是什么

### 三个兜底宏

```
#ifndef BUILD_TAG
#define BANNER_TAG ""
#else
#define BANNER_TAG " " BUILD_TAG
#endif

#ifndef GIT_TIMESTAMP_ID
#define GIT_TIMESTAMP_ID "000101"
#endif

#ifndef VERNUMBERS
    #define VERNUMBERS    "7.7.7"
#endif
```

**没定义 `BUILD_TAG` 时 `BANNER_TAG` 是空串**——**于是**「空宏」。 **定义了就是「空格加它」**——**于是**「`" " BUILD_TAG` 字符串相邻拼接」。 **`GIT_TIMESTAMP_ID` 没定义时默认 `"000101"`**。 **`VERNUMBERS` 没定义时默认 `"7.7.7"`**——**于是**「源码注释说这行已弃用、数字现由 `sphinxversion.h` 定义」。

### `PRODUCT_VERSION` 的拼接

```
#define PRODUCT_VERSION  VERNUMBERS " " SPH_GIT_COMMIT_ID "@" GIT_TIMESTAMP_ID BANNER_TAG
```

**六段相邻的字符串字面量/宏**——**于是**「C 预处理器把它们粘成一个」：**`VERNUMBERS`**、**空格**、**`SPH_GIT_COMMIT_ID`**、**`@`**、**`GIT_TIMESTAMP_ID`**、**`BANNER_TAG`**。 **于是**「形如 `VERNUMBERS commit@timestamp`」。 **`SPH_GIT_COMMIT_ID` 与 `GIT_BRANCH_ID` 等宏不在本文件定义**——**于是**「来自 `gen_sphinxversion.h`」。

### 产品名与横幅

```
#define PRODUCT_NAME  "Manticore " PRODUCT_VERSION
#define PRODUCT_BANNER_TEXT  "\nCopyright (c) 2001-2016, Andrew Aksyonoff\n" \
    "Copyright (c) 2008-2016, Sphinx Technologies Inc …\n" \
    "Copyright (c) 2017-2026, Manticore Software LTD …\n\n"
#define PRODUCT_BANNER  PRODUCT_NAME PRODUCT_BANNER_TEXT
```

**`PRODUCT_NAME` 是产品名加版本**。 **`PRODUCT_BANNER_TEXT` 用反斜杠续行粘三段版权、前后各带换行**。 **`PRODUCT_BANNER` = 名字紧接文本**。

### 七个导出

```
const char * szMANTICORE_VERSION = PRODUCT_VERSION;
const char * szMANTICORE_NAME = PRODUCT_NAME;
const char * szMANTICORE_BANNER = PRODUCT_BANNER;
const char * szMANTICORE_BANNER_TEXT = PRODUCT_BANNER_TEXT;
const char * szGIT_COMMIT_ID = SPH_GIT_COMMIT_ID;
const char * szGIT_BRANCH_ID = GIT_BRANCH_ID;
const char * szGDB_SOURCE_DIR = GDB_SOURCE_DIR;
```

**四个 `szMANTICORE_*`** 和 **三个 `szGIT_*`／`szGDB_*`**。 **每个是 `const char *` 全局变量**——**于是**「别处 `extern` 引用」。

<figure class="wiki-viz" data-viz="manticoresearch-f39-sphinxversion-product-banner" data-kind="flow-chart" data-title="Manticore 的 sphinxversion.cpp：把版本串拼成 PRODUCT_VERSION 与六个导出字符串"></figure>

## 数据结构长什么样

**再看「导出变量的命名里 `sz` 前缀」**：**七个都以 `sz` 开头，后面是 `MANTICORE` 或 `GIT`/`GDB`。**


**再看「宏表与导出表之间的对应」**：**`PRODUCT_VERSION` 对应 `szMANTICORE_VERSION`，`PRODUCT_NAME` 对应 `szMANTICORE_NAME`。**

**于是**「一个宏对应一个导出」。


**再看「表里 `VERNUMBERS` 那一行的写法」**：**定义前多了几个空格做对齐，语义与别的宏一样。**


**再看「七个宏的排列顺序」**：**先是三个兜底宏，接着 `PRODUCT_VERSION`、`PRODUCT_NAME`、`PRODUCT_BANNER_TEXT`、`PRODUCT_BANNER`。**

**于是**「从零件到成品」。


### 宏表

| 宏 | 定义 |
|---|---|
| `BANNER_TAG` | `""` 或 `" " BUILD_TAG` |
| `GIT_TIMESTAMP_ID` | 默认 `"000101"` |
| `VERNUMBERS` | 默认 `"7.7.7"`（已弃用） |
| `PRODUCT_VERSION` | 版本 空格 提交 `@` 时间戳 标签 |
| `PRODUCT_NAME` | `"Manticore "` 加版本 |
| `PRODUCT_BANNER_TEXT` | 三行版权 |
| `PRODUCT_BANNER` | 名字 加 文本 |

**于是**「一共七个宏」。 **于是**「前三个是兜底、后四个是成品」。

### 七个导出字符串

| 变量 | 值 |
|---|---|
| `szMANTICORE_VERSION` | `PRODUCT_VERSION` |
| `szMANTICORE_NAME` | `PRODUCT_NAME` |
| `szMANTICORE_BANNER` | `PRODUCT_BANNER` |
| `szMANTICORE_BANNER_TEXT` | `PRODUCT_BANNER_TEXT` |
| `szGIT_COMMIT_ID` | `SPH_GIT_COMMIT_ID` |
| `szGIT_BRANCH_ID` | `GIT_BRANCH_ID` |
| `szGDB_SOURCE_DIR` | `GDB_SOURCE_DIR` |

**于是**「一共七个 `const char *` 导出」。 **于是**「前四个是拼出来的、后三个直接转来自生成头」。

### 版权文本的三行

**第一行**：`Copyright (c) 2001-2016, Andrew Aksyonoff`。 **第二行**：`Copyright (c) 2008-2016, Sphinx Technologies Inc`（带网址）。 **第三行**：`Copyright (c) 2017-2026, Manticore Software LTD`（带网址）。 **文本前后各有一个换行**。 **于是**「`PRODUCT_BANNER_TEXT` 以 `\n` 开头、以 `\n\n` 结尾」。


**读完这一节**：**一张宏表、一张导出表、一段版权三行**——**于是**形状清楚。

**「七个宏」**——**于是**「前三个兜底、后四个成品」。

**「七个 `const char *`」**——**于是**「前四个拼的、后三个直出」。

**再看「宏表里 `BANNER_TAG` 那一行」**——**于是**「定义写 `""` 或 `" " BUILD_TAG`」。

**于是**「两个分支、二选一」。

**再看「`GIT_TIMESTAMP_ID` 那行」**——**于是**「默认 `"000101"`」。

**于是**「一共六位的日期串」。

**再看「宏表里 `VERNUMBERS` 那行」**——**于是**「默认 `"7.7.7"`、注明已弃用」。

**于是**「三段版本号」。

**再看「导出表里 `szMANTICORE_NAME` 那行」**——**于是**「值 `PRODUCT_NAME`」。

**于是**「前四个都是 `szMANTICORE_*`」。

**再看「导出表里 `szGIT_COMMIT_ID` 那行」**——**于是**「值 `SPH_GIT_COMMIT_ID`」。

**于是**「`szGIT_BRANCH_ID` 值 `GIT_BRANCH_ID`」。

**于是**「`szGDB_SOURCE_DIR` 值 `GDB_SOURCE_DIR`」。

**再看「版权三行段」**——**于是**「第一行 2001-2016 Andrew Aksyonoff」，**「第二行 2008-2016 Sphinx Technologies」，**「第三行 2017-2026 Manticore Software LTD」。

**于是**「三行各自带年份区间」。

**于是**「前后各带换行」。

**再看「导出表前四行与后三行的区别」**——**于是**「前四行值是本文件宏，后三行来自生成头」。

**于是**「后三行没有经过拼接」。

**再看「宏表里 `PRODUCT_BANNER` 那行」**——**于是**「值『名字 加 文本』」。

**于是**「字符串相邻拼接」。

**再看「`PRODUCT_NAME` 那行」**——**于是**「`"Manticore "` 加版本」。

**于是**「带空格」。

**再看「宏表列头」**——**于是**「宏、定义两列」。

**于是**「导出表也有两列」。

**于是**「两张表各有七行内容」。

**再看「七个导出有七个边界」**——**于是**「前四个是 `szMANTICORE_`、后三个是 `szGIT_` / `szGDB_`」。

**于是**「命名各自成组」。

**再看「`szGDB_SOURCE_DIR` 在导出表最后一个」**——**于是**「七个里排第七」。

**于是**「它不是 `GIT_` 前缀」。

**再看「宏表第三行 `VERNUMBERS` 旁的注释」**——**于是**「那行注释说 `This line is deprecated`」。

**于是**「源码里留着、但不该依赖」。
## 怎么实现的

### 为什么都套 `#ifndef … #endif`

**构建系统可能在编译命令行给这些宏**——**于是**「`#ifndef` 只在没给时兜底」。 **于是**「`VERNUMBERS`、`GIT_TIMESTAMP_ID`、`BANNER_TAG` 都可被外部定义覆盖」。 **于是**「源码单独看也能编」。

### 为什么 `BANNER_TAG` 前要加空格

**`BANNER_TAG` 拼在版本串末尾**——**于是**「不然标签会和前一段粘一起」。 **于是**「`" " BUILD_TAG`」。 **于是**「没标签时不加空格」。

### 为什么 `VERNUMBERS` 注释说已弃用

**注释原文**：`This line is deprecated and no more used. Leaved here for a while.`、`numbers now to be defined via sphinxversion.h`。 **于是**「本文件的 `#ifndef VERNUMBERS` 只是保底」。 **于是**「正常构建不该走到它」。

### 为什么 `PRODUCT_BANNER_TEXT` 用续行

**三段版权太长**——**于是**「反斜杠续行」。 **于是**「每段末尾带 `\n`」。 **于是**「拼成一整串」。

### 为什么导出成 `const char *` 全局

**别的翻译单元要读版本**——**于是**「`const char *` 外部可见」。 **于是**「`szGIT_COMMIT_ID` 来自 `SPH_GIT_COMMIT_ID` 宏」。 **于是**「它们不在本文件定义」。

### 本页不展开的

**`gen_sphinxversion.h` 的内容**、**`PRODUCT_BANNER` 被谁打印**、**`sphinxversion.h` 里的版本号定义**、**`BUILD_TAG` 的来源**——**本页没读**。


**再看「文件第一行是 `#include "gen_sphinxversion.h"`」**——**于是**「生成的版本头」。

**于是**「前面没有任何 `#include` 别的」

**于是**「C++ 也没用到」

**再看「`#ifndef BUILD_TAG` 的 `#else` 分支」**——**于是**「`#define BANNER_TAG " " BUILD_TAG`」。

**于是**「空格是字面量」。

**再看「`GIT_TIMESTAMP_ID` 的 `#ifndef` 只有 `#endif`、没 `#else`」**——**于是**「已有就保留」。

**于是**「没定义才给默认」。

**再看「`szMANTICORE_VERSION` 的类型」**——**于是**「`const char *`」。

**于是**「其余六个同类型」。

**再看「`PRODUCT_BANNER_TEXT` 定义末尾的 `\n\n`」**——**于是**「两行换行」。

**于是**「排版留白」。

**再看「`szGDB_SOURCE_DIR` 的命名」**——**于是**「前两个是 `GIT`、这个是 `GDB`」。

**于是**「它是给调试器用的源码目录」。

**于是**「本页照源码说名，不推断用途」。

**再看「`#include "gen_sphinxversion.h"` 后紧跟 `#ifndef BUILD_TAG`」**——**于是**「头文件里可能定义了 `BUILD_TAG` 也可能没有」。

**于是**「两路都兜底」。

**再看「`PRODUCT_VERSION` 里 `"@"` 字面量」**——**于是**「提交号与时间戳之间是一个 `@`」。

**于是**「不是空格」。

**再看「`PRODUCT_BANNER_TEXT` 的行尾续行符」**——**于是**「三行字面量在预处理后连成一行」。

**于是**「但每行内部保留了 `\n`」。

**再看「`BUILD_TAG` 未定义时的 `#else` 分支」**——**于是**「本分支不展开」。

**于是**「仅凭 `#ifndef` 判断」。

**再看「生成头里可能定义的 `BTAG`」**——**于是**「本页只认到 `BUILD_TAG` 这个名字」。

**于是**「不推断其它宏」。
## 一次操作里数据怎么变

**再看「这七个导出的值全部编译期确定」**：**`PRODUCT_VERSION` 与 `PRODUCT_BANNER` 都是宏展开出的字符串常量。**

**于是**「运行时读它不执行任何代码」。


**预处理**：`#include "gen_sphinxversion.h"` → 宏 `SPH_GIT_COMMIT_ID`、`GIT_TIMESTAMP_ID`、`VERNUMBERS` 等就位或落到兜底。

**拼版本**：`PRODUCT_VERSION` → `VERNUMBERS`、空格、提交号、`@`、时间戳、`BANNER_TAG` 相邻字面量粘成一串。

**拼名字**：`"Manticore " PRODUCT_VERSION` → `PRODUCT_NAME`。

**拼横幅**：`PRODUCT_NAME PRODUCT_BANNER_TEXT` → `PRODUCT_BANNER`。

**导出**：七个 `const char *` 各指向上面某个宏或生成头里的字符串。

**运行期读**：别处 `extern const char * szMANTICORE_VERSION;` 拿到那一串。


**下面按六步各走一遍。**

**先预处理** → `#include "gen_sphinxversion.h"`。

**再拼版本** → `PRODUCT_VERSION`。

**再拼名字与横幅** → `PRODUCT_NAME`、`PRODUCT_BANNER`。

**再导出** → 七个 `const char *`。

**运行期读** → 别处 `extern` 取到。

**再看「拼版本那步的六段」**——**于是**「版本、空格、提交号、@、时间戳、标签」。

**于是**「相邻字面量粘成一串」。

**于是**「拼接的顺序固定、不可调换」。

**再看「拼名字那步」**——**于是**「`"Manticore " PRODUCT_VERSION`」。

**于是**「注意 `Manticore` 后面有个空格」。

**于是**「然后接版本串」。

**再看「拼横幅那步」**——**于是**「`PRODUCT_NAME PRODUCT_BANNER_TEXT`」。

**于是**「名字直接接文本」。

**于是**「中间没分隔符」。

**再看「导出那步」**——**于是**「七个 `const char *` 全局指针」。

**于是**「各自指向上面的宏」。

**于是**「没有运行期拼接」。

**再看「运行期读那步的 `extern`」**——**于是**「本页没读调用方，只说别处可引用」。

**于是**「类型 `const char *`」。

**再看「预处理时展开顺序」**——**于是**「`PRODUCT_VERSION` 展开成字面量串」。

**于是**「`PRODUCT_NAME` 引用它」。

**于是**「`PRODUCT_BANNER` 再引用两者」。

**再看「七个导出在运行前就定好」**——**于是**「不是函数、不接收参数」。

**于是**「读它只是读一个指针」。

**于是**「它的内容在编译期折叠」。

**再看「`PRODUCT_VERSION` 的最终形态」**——**于是**「形如『版本号 提交号@时间戳 标签』的一行文本」。

**于是**「如果在启动日志看到这一行，就是它」。

**再看「`szGIT_COMMIT_ID` 与 `szGIT_BRANCH_ID` 的区别」**——**于是**「一个提交号、一个分支名」。

**于是**「都来自生成头」。

**于是**「都可能被拼进版本串、也可能不」。

**再看「横幅的最终形态」**——**于是**「名字加三行版权文本」。

**于是**「打印出来先是产品名那一行文本、后面跟着版权三行」。
## 关键取舍

- **`#ifndef` 兜底而不是强制定义。** 可单独编；代价是「可能静默用默认值」。
- **版本串四段相邻拼接。** 一处看清；代价是「宏展开后才是长字面量」。
- **`BANNER_TAG` 带前导空格。** 不粘；代价是「没标签时为空串」。
- **时间戳默认 `000101`。** 兜底；代价是「不是真实日期」。
- **`VERNUMBERS` 默认 `7.7.7` 但注明弃用。** 兼容旧构建；代价是「可能过时」。
- **版权文本用续行。** 易读；代价是「每行都要反斜杠」。
- **导出 `const char *` 而不是返回函数。** 简单；代价是「全局可变指针」。
- **`szGIT_*`、`szGDB_*` 直出生成宏。** 不加工；代价是「值取决于生成头」。


**只 include 一个生成头**——**于是**「不依赖别的头文件」。

**空分支给 `""`**——**于是**「不用 `NULL`」。

**`GIT_TIMESTAMP_ID` 只给默认不覆盖**——**于是**「尊重外部定义」。

**七个全是 `const char *`**——**于是**「类型全都一致、都是全局指针」。

**横幅文本末尾留两个换行**——**于是**「打印后空一行」。

**专门导出 `szGDB_SOURCE_DIR` 给调试器**——**于是**「本页只说它存在」。

**先 include 再兜底**——**于是**「生成头可覆盖默认」。

**用 `@` 分隔提交号与时间戳**——**于是**「易辨认」。

**续行是源码层面的书写、换行是字符串内容**——**于是**「两者别混」。

**三个非版本串的导出单独列名**——**于是**「含义不混」。

**保留已弃用行**——**于是**「旧的构建仍可编」。
## 边界与常见误解

- **`VERNUMBERS` 在本文件只是兜底默认值。** 注释说它已弃用、实际上的数字由 `sphinxversion.h` 定义。
- **`BANNER_TAG` 要么是空串、要么是以空格开头。** 不是直接 `BUILD_TAG`。
- **`PRODUCT_BANNER_TEXT` 前后带换行。** 以 `\n` 开头、`\n\n` 结尾。
- **七个导出里四个 `szMANTICORE_*`、三个是 git/gdb 相关的。** 别数错。
- **`SPH_GIT_COMMIT_ID`、`GIT_BRANCH_ID`、`GDB_SOURCE_DIR` 不在本文件定义。** 来自 `gen_sphinxversion.h`。

- **三张表：宏表、导出表、版权三行。** 形状写得清楚。
- **七个宏里前面的那三个是兜底。** `BANNER_TAG`、`GIT_TIMESTAMP_ID`、`VERNUMBERS`。
- **七个导出里后三个直出生成宏。** `szGIT_COMMIT_ID` 等。
- **`BANNER_TAG` 定义两分支。** 空串或空格加 `BUILD_TAG`。
- **版本串六段顺序固定。** 版本、空格、提交、`@`、时间戳、标签。
- **`Manticore` 后面带一个空格。** 写法是 `"Manticore " PRODUCT_VERSION`。
- **前四个导出都是 `szMANTICORE_*` 前缀。** 后三个是 `szGIT_*`/`szGDB_*`。
- **`PRODUCT_BANNER` 是名字直接接文本、中间没有分隔符。** 文本自身以换行开头。
- **后三个导出值都是生成头里的宏。** `SPH_GIT_COMMIT_ID`、`GIT_BRANCH_ID`、`GDB_SOURCE_DIR`。
- **三行版权各带年份区间。** 2001、2008、2017 起。
- **导出是运行前就定好的字符串。** 没有运行期拼接。
- **后三行导出值来自生成头、没经过拼接。** 前四行是本文件宏拼的。
- **本页没读调用方。** 只说别处可 `extern` 引用。
- **`PRODUCT_BANNER` 是相邻字面量拼接。** 由预处理器做。
- **展开顺序：版本 → 名字 → 横幅。** 后引用前。
- **提交号与时间戳之间是一个 `@`。** 不是空格。
- **导出是全局指针，读它不做事。** 内容编译期就折叠好了。
- **`PRODUCT_BANNER_TEXT` 的三行字面量预处理后连成一串。** 但内部保留 `\n`。
- **导出命名各自成组。** 四个 `szMANTICORE_`、后三个是 `szGIT_`/`szGDB_`。
- **`szGIT_COMMIT_ID` 与 `szGIT_BRANCH_ID` 都来自生成头。** 一个提交、一个分支。
- **`szGDB_SOURCE_DIR` 在导出表里排第七、不是 `GIT_` 前缀。** 前缀是 `GDB_`。
- **`VERNUMBERS` 旁的注释说它已弃用。** 源码里留着、但不该依赖。
- **本页只认到 `BUILD_TAG` 这个名字。** 不推断生成头里其它宏。
## 源码落点

- [`#include "gen_sphinxversion.h"` 与三个兜底](/D:/opensource-repos/search/manticoresearch/src/sphinxversion.cpp#L12-L27)：`BANNER_TAG`、`GIT_TIMESTAMP_ID`、`VERNUMBERS`。
- [`PRODUCT_VERSION`、`PRODUCT_NAME`、`PRODUCT_BANNER_TEXT`](/D:/opensource-repos/search/manticoresearch/src/sphinxversion.cpp#L29-L34)：相邻字面量拼接、三行版权、续行。
- [七个导出](/D:/opensource-repos/search/manticoresearch/src/sphinxversion.cpp#L36-L44)：`szMANTICORE_VERSION`…`szGDB_SOURCE_DIR`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/sphinxversion.cpp`，本页所有符号的出处。
- [Manticore Search 官方文档](https://manticoresearch.com/docs/)：本页只用它说明 Manticore 这个项目本身。

## 与主核 / AI 的关系

这一页是 Manticore 的 `src/sphinxversion.cpp`：三个 `#ifndef` 兜底宏（`BANNER_TAG`、`GIT_TIMESTAMP_ID`、`VERNUMBERS` 已弃用）；`PRODUCT_VERSION` 把 `VERNUMBERS`、空格、`SPH_GIT_COMMIT_ID`、`@`、`GIT_TIMESTAMP_ID`、`BANNER_TAG` 粘成一串；`PRODUCT_NAME` 加 `Manticore ` 前缀、`PRODUCT_BANNER_TEXT` 是三行版权、`PRODUCT_BANNER` 是两者相拼；最后导出七个 `const char *`。需要记住三条边界——**`VERNUMBERS` 只是兜底默认值、已弃用**、**`BANNER_TAG` 要么空要么带空格**、**版权文本前后带换行**。
