---
project: usearch
feature: yyjson-pin-and-mingw-toolchain
title: "两段 CMake：yyjson 的针脚（钉 0.13.0 提交、EXCLUDE_FROM_ALL 与 SYSTEM、关掉它自己的安装、强制位置无关并能补一条命名空间别名）与 Windows x64 的 MinGW 交叉工具链（clang 编译、mingw-ar/ranlib、-fuse-ld=lld、静态链接）"
page_type: feature
schema_version: 2
refs:
  - path: cmake/yyjson.cmake
    symbols: [YYJSON_INSTALL, FetchContent, yyjson, GIT_REPOSITORY, GIT_TAG, EXCLUDE_FROM_ALL, SYSTEM, POSITION_INDEPENDENT_CODE, TARGET, add_library, ALIAS]
  - path: cmake/toolchain-x86_64-mingw-llvm.cmake
    symbols: [CMAKE_SYSTEM_NAME, CMAKE_SYSTEM_PROCESSOR, find_program, CMAKE_C_COMPILER, CMAKE_CXX_COMPILER, CMAKE_AR, CMAKE_RANLIB, CMAKE_C_COMPILER_TARGET, CMAKE_CXX_COMPILER_TARGET, CMAKE_EXE_LINKER_FLAGS_INIT, CMAKE_SHARED_LINKER_FLAGS_INIT, CMAKE_MODULE_LINKER_FLAGS_INIT, CMAKE_FIND_ROOT_PATH, CMAKE_FIND_ROOT_PATH_MODE_PROGRAM, CMAKE_FIND_ROOT_PATH_MODE_LIBRARY, CMAKE_FIND_ROOT_PATH_MODE_INCLUDE, CMAKE_FIND_ROOT_PATH_MODE_PACKAGE]
---

# 两段 CMake：yyjson 的针脚（钉 0.13.0 提交、EXCLUDE_FROM_ALL 与 SYSTEM、关掉它自己的安装、强制位置无关并能补一条命名空间别名）与 Windows x64 的 MinGW 交叉工具链（clang 编译、mingw-ar/ranlib、-fuse-ld=lld、静态链接）

## 先讲个场景

一个 C++ 库要从网络拉一个 JSON 依赖、又要在 Linux 上用 clang 交叉编出 Windows 的二进制。**于是要有两段 CMake：一段钉依赖、一段钉工具链。**


一个 C++ 库要从网络拉一个 JSON 依赖、又要在 Linux 上用 clang 交叉编出 Windows 的二进制。

**这是两个构建问题：依赖怎么取、工具链怎么配。** **于是**有两段很短的 CMake。

这两个场景彼此不相关——一个是依赖怎么取进来，另一个是编某个平台。** **于是分成两段 CMake 看。**

**它们各只有十几到二十几行，读起来很快。**

**先看依赖那一段，因为它更常见。**

先把两个问题摆出来：一是**依赖从哪里来、装在哪儿**；二是**目标平台不是本机时用什么工具**。

**这两个问题在真实的项目里几乎每个都要回答一次。**

**下面分两段引用源码，各自很短。**

**下面先看依赖那一段的每一行。**

**一句话收束：一段管依赖怎么取，一段管目标平台怎么编。**

**这两件都是每个 C++ 工程绕不开的事。**
## 一句话职责

`cmake/yyjson.cmake`：`FetchContent_Declare(yyjson … GIT_TAG 6447536… # 0.13.0 EXCLUDE_FROM_ALL SYSTEM)` → `MakeAvailable` → 设 `POSITION_INDEPENDENT_CODE ON` → 如无 `yyjson::yyjson` 目标就 `add_library(… ALIAS yyjson)`；开头 `set(YYJSON_INSTALL OFF)`。`cmake/toolchain-x86_64-mingw-llvm.cmake`：设 `CMAKE_SYSTEM_NAME Windows`、`CMAKE_SYSTEM_PROCESSOR x86_64`；`find_program` 找 `clang`/`clang++`/`x86_64-w64-mingw32-ar`/`ranlib`；设两种 `*_COMPILER_TARGET x86_64-w64-windows-gnu`；链接器 `-fuse-ld=lld`，可执行加 `-static`；`CMAKE_FIND_ROOT_PATH` 与四个 `*_MODE_*`。

## 机制是什么

### `yyjson.cmake` 的一整段

```
set(YYJSON_INSTALL OFF)
FetchContent_Declare(
    yyjson
    GIT_REPOSITORY https://github.com/ibireme/yyjson.git
    GIT_TAG 6447536015f3d600f3d65323b10976103b337ca7 # 0.13.0
    EXCLUDE_FROM_ALL SYSTEM
)
FetchContent_MakeAvailable(yyjson)
set_property(TARGET yyjson PROPERTY POSITION_INDEPENDENT_CODE ON)
if (NOT TARGET yyjson::yyjson)
    add_library(yyjson::yyjson ALIAS yyjson)
endif ()
```

**五步**：**关掉它自己的安装**、**声明**、**拉进来**、**设位置无关**、**必要时补别名**。

**「`YYJSON_INSTALL OFF`」**——**注释说它的目标要「落到项目自己的库与模块里」**——**于是打包安装时不应该把它的头文件、归档与 CMake 配置一并装出去。**

**「`EXCLUDE_FROM_ALL`」**——**于是**不编进 `all` 目标、**只有链接它的目标才编**。 **「`SYSTEM`」**——**于是**它的头被当作系统头（警告不报）。 **两个是同一行里给的「选项」。**

**「`set_property(TARGET yyjson PROPERTY POSITION_INDEPENDENT_CODE ON)`」**——**于是**它编出的是位置无关的代码、可以进到共享库。

**「`if (NOT TARGET yyjson::yyjson)`」**——**先看有没有那个带命名空间的目标。** **注释说 yyjson 自己的构建没声明带命名空间的名字、而先取到它的父工程可能加过。** **于是**没有才 `add_library(yyjson::yyjson ALIAS yyjson)`——**补一条别名**。 **于是**下游用 `yyjson::yyjson` 引它、无论谁取过都行。

### 工具链的前半

```
set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR x86_64)

find_program(CMAKE_C_COMPILER clang REQUIRED)
find_program(CMAKE_CXX_COMPILER clang++ REQUIRED)
find_program(CMAKE_AR x86_64-w64-mingw32-ar REQUIRED)
find_program(CMAKE_RANLIB x86_64-w64-mingw32-ranlib REQUIRED)
```

**目标是 Windows、处理器是 x86_64。** **四个工具各用 `find_program(… REQUIRED)` 找**——**于是**找不到就报错。 **编译器是主机上的 `clang` 与 `clang++`**（不是 `x86_64-w64-mingw32-gcc`）**——**于是**「用主机的 clang 编 Windows」。 **归档与 `ranlib` 用 MinGW 的**。**

### 目标三元组

```
set(CMAKE_C_COMPILER_TARGET x86_64-w64-windows-gnu)
set(CMAKE_CXX_COMPILER_TARGET x86_64-w64-windows-gnu)
```

**两个都设成 `x86_64-w64-windows-gnu`**——**于是**clang 以「Windows 的 GNU ABI」为目标。 **于是**头文件与库来自 MinGW-w64。

### 链接器的三个标志

```
set(CMAKE_EXE_LINKER_FLAGS_INIT "-fuse-ld=lld -static")
set(CMAKE_SHARED_LINKER_FLAGS_INIT "-fuse-ld=lld")
set(CMAKE_MODULE_LINKER_FLAGS_INIT "-fuse-ld=lld")
```

**可执行：`-fuse-ld=lld -static`**；**共享库与模块：只有 `-fuse-ld=lld`**。 **于是**可执行文件静态链接、Windows 上跑不需要 MinGW 的 DLL；共享库不加 `-static`。

**「`_INIT` 后缀」**——**于是**这是「初始值」，用户可以在命令行追加或覆盖。

### 查找根路径

```
set(CMAKE_FIND_ROOT_PATH /usr/x86_64-w64-mingw32)
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
```

**根路径指向 MinGW 的安装位置。** **程序查找 `NEVER`**（就用主机上的工具）**；库、头、包都是 `ONLY`**（只在那个根里找）。 **于是**「用主机的编译器、找目标是 Windows 的东西」。

<figure class="wiki-viz" data-viz="usearch-f93-yyjson-pin" data-kind="flow-chart" data-title="yyjson 的 CMake 针脚：只给要它的目标、别装到旁边"></figure>

<figure class="wiki-viz" data-viz="usearch-f93-mingw-toolchain" data-kind="matrix-grid" data-title="工具链文件：主机 clang、MinGW 归档、目标查找"></figure>

## 数据结构长什么样

### `yyjson.cmake` 没有普通变量

**只有那个 `YYJSON_INSTALL` 的 `set(... OFF)`**——**其余全是命令**。 **于是**这是一个「动作脚本」、不是「定义变量的文件」。

### 工具链文件里四种变量

**`CMAKE_SYSTEM_*`**（目标系统）、**`CMAKE_*_COMPILER`**（工具）、**`*_FLAGS_INIT`**（链接器标志）、**`CMAKE_FIND_ROOT_PATH*`**（查找根）。 **于是**四组各管一层。

### 那四个「模式」变量

**`PROGRAM` 是 `NEVER`**——**另外三个是 `ONLY`**。 **于是**「程序用主机的、库/头/包用目标的」。


**工具链这边的问题：谁来找、从哪找**——**于是**有 `CMAKE_FIND_ROOT_PATH` 与四个模式。

**还有一处容易混的是 `FIND_ROOT_PATH_MODE_PROGRAM NEVER`**——**于是**「用主机的编译器、找目标的库」。

**整个文件只有设置、没有宏或函数**——**于是**它是一个「被 `include` 进来的配置」。

**`yyjson.cmake` 里那句 `set(YYJSON_INSTALL OFF)` 是一个缓存的还是普通的？**——**本页按字面是普通变量。**

**`EXCLUDE_FROM_ALL` 与 `SYSTEM` 写在 `Declare` 的最后一行**——**于是**它们是「选项」不是「值」。

**`POSITION_INDEPENDENT_CODE` 是一个目标的属性**——**于是** `set_property(TARGET … PROPERTY …)` 给它设。

**这一段的结构很简单：一个 `if` 与两个 `set` 的反面。**

**`yyjson.cmake` 首行是注释，说明它为什么只给要它的目标。**

**工具链那个是惯用的模板**——**于是**四个 `CMAKE_FIND_ROOT_PATH_MODE_*` 一行一个。

**两者都没有函数、没有 `foreach`**——**于是**只是「声明与设置」。

**这两个文件都可以看作「一堆设置语句」。** **没有函数、没有循环、没有条件分支除了那个别名判断。**

**工具链里 `find_program` 是「找工具」的设置方式**——**于是**它把结果写到相应变量里。

**`CMAKE_EXE_LINKER_FLAGS_INIT` 这组变量是 CMake 的约定名**——**于是**不用自己造。

**`CMAKE_SYSTEM_NAME` 与 `CMAKE_SYSTEM_PROCESSOR` 两个值决定交叉编译的「类别」。**

**这些变量没有一个是运行时数据**——**于是**它们全是 configure 阶段的「设置」。

**`yyjson` 本身是一个 CMake 目标**——**于是** `TARGET` 那种写法才成立。

**那个 `ALIAS` 是 CMake 的一个目标种类**——**于是**它不是「另一个库」。

**读完这一节再看下面，就不会把这些变量名与它们的值混起来。**

**那几个 `FIND_ROOT_PATH_MODE_*` 都是字符串值**——**于是** `ONLY`、`NEVER` 只是字面量。

**还有一个容易混的名字：`EXCLUDE_FROM_ALL` 看起来像函数、其实是参数**。

**`SYSTEM` 同理。**

**这些设置里有一半是「路径」、一半是「标志」**——**于是**读的时候要分清。

**`CMAKE_AR` 与 `CMAKE_RANLIB` 都是工具路径**——**于是**它们的值是找到的程序。

**`CMAKE_C_COMPILER_TARGET` 是一个三元组串**——**于是**不是路径。

**于是结构上就是：一组名字由 CMake 约定的变量，各自的值为路径、路径、三元组、标志串或查找模式。**

**没有自定义的数据结构。**
## 怎么实现的

### 为什么钉提交号而不是标签

**提交号不可变、标签可以移动**——**注释里把 `0.13.0` 写在提交后面当「人读的名字」。** **于是**可复现。

### 为什么要 `YJSON_INSTALL OFF`

**它的对象会落脚到本项目自己的库与模块里**——**于是**不该单独再装一份。 **于是**打包的人只会看到本项目的东西。

### 为什么补别名要 `if (NOT TARGET …)`

**`add_library(... ALIAS ...)` 对一个已存在的别名再调会报错**——**于是**先判断。 **于是**别处取过、加过，就不会重复。

### 为什么可执行才加 `-static`

**注释说二进制要能在一个没有 MinGW DLL 的 Windows 上跑。** **共享库静态链接没有意义**——**于是**那个标志只给了 EXE。

### 本页不展开的

**谁 `include` 这两个 cmake 文件**、**`usearch_setup_target` 怎么用它们**——**本页都没读。**


**下面说几个「为什么这么写」的问题。**

**第一个：为什么不用系统自带的 `fmt` 之类的依赖**——**本页只说 yyjson 这一段，其它依赖见别的文件。**

**`yyjson` 的构建本身可能把它的安装规则定义出来**——**于是**先关了它。

**为什么共享库不加 `-static`**：**静态链接是「把一切打进可执行」的事**——**共享库本身就是要被动态链接的。**

**那三条链接器标志是分三种目标给的**——**于是**可执行多一个 `-static`。

**工具链没有设 `CMAKE_SYSROOT`**——**于是**它用的是 `CMAKE_FIND_ROOT_PATH`。

**为什么要给两个编译器都设目标三元组**：**一个给 C、一个给 C++**——**于是**两个都得写。

**为什么 `ranlib` 也要换**：**归档索引的生成要认识目标平台的格式**——**于是**用它自己的。

**`FetchContent` 的 `Declare` 只是「声明」**——**于是**要再 `MakeAvailable` 才真正拉。

**`declare` 里的 `GIT_REPOSITORY` 是仓库地址**——**本页只按它给出**。
## 一次操作里数据怎么变

**配一个「带 JSON 支持」的构建**：`YYJSON_INSTALL` 变 OFF → `FetchContent_Declare` 记下仓库与提交 → `MakeAvailable` 取源码并建 `yyjson` 目标 → 设它位置无关 → 若没有 `yyjson::yyjson` 就建一个别名 → **之后链接 `yyjson::yyjson` 的目标才会编它**。

**配一个交叉编译构建**（用那个工具链文件）：`CMAKE_SYSTEM_NAME = Windows` → 四个 `find_program` 给出工具路径 → 编译器目标三元组设好 → 链接器标志设置好 → 查找模式设成「程序主机、其余目标」。

**主机上没有 `clang`** → `find_program(... REQUIRED)` 在 configure 阶段报错。


**于是「配一次」要做的事就是：声明订阅、拉下来、设属性、补别名。**

**如果只配一个不链接 yyjson 的目标**——**`EXCLUDE_FROM_ALL` 会让它不被编**。

**若是拉取失败**（无网络）——**本页不推断会怎么错**。

**先看 `YYJSON_INSTALL` 这个变量的初值**——**在文件第一行就被设成 OFF。** **于是**之后没人改它。

**再看那个 alias 的判断**：**若上游已经建过 `yyjson::yyjson`、这个 `if` 为假、于是不再加。**

**交叉工具链那边**：**配一次之后 `CMAKE_C_COMPILER` 等都被缓存**——**于是**下一次不再找。

**若是 `FetchContent` 的 `MakeAvailable` 被反复调**——**本页不推断是否幂等。**

**若是项目里有多个目标链接 `yyjson::yyjson`**——**于是**那一刻它才会被编。

**若是交叉编译只编可执行**——**于是**那个 `-static` 生效。

**若是编共享库**——**于是**只有 `-fuse-ld=lld`。

**再说一种配置顺序**：**先 include 工具链文件、再 configure**——**于是**那些变量一开始就都有值。

**若是主机上只有 `clang` 没有 `lld`**——**本页不推断会不会在 configure 时就报错**。

**若是那个 `TARGET yyjson` 不存在**（没拉成功）——**`set_property` 会报错。**

**若是已有 `yyjson` 但没命名空间**——**于是**补别名那条会走到。

**这几个变量在 configure 时被读、在 build 时被用**——**于是**「配一次」与「编一次」是两阶段。

**例如那个 `-static` 只是可执行的初始值**——**于是**它不会出现在共享库的链接里。

**若是用了 `-D CMAKE_TOOLCHAIN_FILE=...` 换工具链**——**于是**这些变量从该文件起效。

**若是不用它、直接用本机的编译器**——**于是**这个文件不参与。

**于是「配一次」与「编一次」是两阶段，前者设值、后者用这些值。**
## 关键取舍

- **钉提交号。** 可复现；代价是「要人工换提交」。
- **只用 `EXCLUDE_FROM_ALL`。** 不拖累整个工程；代价是「只有链接的目标会编」。
- **`SYSTEM`。** 依赖头警告不报；代价是「自己的头警告照常」。
- **关掉 `YYJSON_INSTALL`。** 打包干净；代价是「不能单独装它」。
- **强设位置无关。** 可进共享库；代价是「对象不能用非 PIC」。
- **补命名空间别名前先查目标。** 安全；代价是「多一次判断」。
- **用主机 clang 编目标。** 不装整套交叉编译器；代价是「要 MinGW 的头、CRT 与 libstdc++」。
- **归档工具用 MinGW 的。** 主机 `ar` 对别的架构写不出 COFF 索引（注释说）；代价是「多两个 `find_program`」。
- **可执行加 `-static`。** 目标机无需 MinGW DLL；代价是「体积大、共享库不加」。


这些取舍放在一起看，就是「项目内取依赖、目标间不互相拖」的均衡。

**那四个查找模式的设置**——**于是**「只搜目标的、不搜主机的」只在库与头。

**那个 `POSITION_INDEPENDENT_CODE` 设的是 yyjson 这个目标**——**于是**它会被编成 PIC。

**那个 `/usr/x86_64-w64-mingw32` 是写死的路径**——**于是**只适用于装了 MinGW 的那台 Linux。

**那个提交号是一个四十位哈希**——**于是**人读不了、但有注释标版本。

**那三个 `*_FLAGS_INIT` 是给初始值的**——**于是**用户还可以在命令行覆盖。

**整个工具链文件没有 `CMAKE_BUILD_TYPE` 之类的设置**——**于是**那是别的文件的事。

**这套写法把「取依赖」与「用依赖」分开了**——**于是**不链接它的目标就不用编它。
## 边界与常见误解

- **`EXCLUDE_FROM_ALL` 与 `SYSTEM` 是同时给的。** 一行里两个选项。
- **别名是「没有时才加」。** `if (NOT TARGET …)`。
- **按注释，可执行静态、共享库不静态。** 只有 EXE 的链接标志带 `-static`。
- **`PROGRAM` 的查找模式是 `NEVER`。** 另外三个是 `ONLY`。
- **`find_program` 都带 `REQUIRED`。** 找不到就在 configure 时报错。

- **工具链那文件只给编译器与标志。** 不提供库。
- **网络失败的行为本页不推断。** 只看声明与拉取两步。
- **`YYJSON_INSTALL` 被设一次。** 就在文件开头。
- **别名只在需要时加。** 不重复加。**
- **工具路径会被缓存。** configure 一次就记住。
- **共享库不加 `-static`。** 只有可执行加。
- **`MakeAvailable` 的幂等性本页不推断。** 只看调用一次。
- **多个目标链接也只编一次。** 同一个目标。
- **`set_property` 要求目标存在。** 没拉成功就报错。
- **缺 `lld` 时何时报错本页不推断。** 只按设置了标志说。
- **没有别名时补一条。** 有就跳过。
- **这些变量都在 configure 阶段设置。** 不是运行时。
- **`ALIAS` 不是另一个库。** 是「别名」。
- **工具链文件只通过 `CMAKE_TOOLCHAIN_FILE` 生效。** 不传就不参与。**
- **`ONLY`、`NEVER` 只是字符串。** 直接写的字面量。
- **`EXCLUDE_FROM_ALL` 只是选项。** 不是函数。
- **`SYSTEM` 也是选项。** 写在声明里。
- **设置里既有路径也有标志。** 要看变量名。
- **三元组是字符串。** 不是路径。
## 源码落点

- [`yyjson.cmake`：关掉安装与声明、拉取](/D:/opensource-repos/vector/usearch/cmake/yyjson.cmake#L4-L13)：`set(YYJSON_INSTALL OFF)`、`GIT_TAG 6447536015f3d600f3d65323b10976103b337ca7 # 0.13.0`、`EXCLUDE_FROM_ALL SYSTEM`、`FetchContent_MakeAvailable(yyjson)`。
- [`yyjson.cmake`：位置无关与补别名](/D:/opensource-repos/vector/usearch/cmake/yyjson.cmake#L14-L17)：`set_property(TARGET yyjson PROPERTY POSITION_INDEPENDENT_CODE ON)`、`if (NOT TARGET yyjson::yyjson) { add_library(yyjson::yyjson ALIAS yyjson) }`。
- [`toolchain-x86_64-mingw-llvm.cmake`：目标系统与四个工具](/D:/opensource-repos/vector/usearch/cmake/toolchain-x86_64-mingw-llvm.cmake#L12-L19)：`set(CMAKE_SYSTEM_NAME Windows)`、`find_program(CMAKE_C_COMPILER clang REQUIRED)`、`find_program(CMAKE_AR x86_64-w64-mingw32-ar REQUIRED)`。
- [编译器目标三元组](/D:/opensource-repos/vector/usearch/cmake/toolchain-x86_64-mingw-llvm.cmake#L21-L22)：`set(CMAKE_C_COMPILER_TARGET x86_64-w64-windows-gnu)`、`set(CMAKE_CXX_COMPILER_TARGET x86_64-w64-windows-gnu)`。
- [三个链接器标志](/D:/opensource-repos/vector/usearch/cmake/toolchain-x86_64-mingw-llvm.cmake#L24-L27)：`CMAKE_EXE_LINKER_FLAGS_INIT "-fuse-ld=lld -static"`、`CMAKE_SHARED_LINKER_FLAGS_INIT "-fuse-ld=lld"`、`CMAKE_MODULE_LINKER_FLAGS_INIT "-fuse-ld=lld"`。
- [查找根与四个模式](/D:/opensource-repos/vector/usearch/cmake/toolchain-x86_64-mingw-llvm.cmake#L29-L32)：`set(CMAKE_FIND_ROOT_PATH /usr/x86_64-w64-mingw32)`、`CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER`、`LIBRARY/INCLUDE/PACKAGE ONLY`。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`cmake/yyjson.cmake` 与 `cmake/toolchain-x86_64-mingw-llvm.cmake`，本页所有符号的出处。
- [`FetchContent` 文档](https://cmake.org/cmake/help/latest/module/FetchContent.html)：本页只用它确认「`Declare` + `MakeAvailable` 从仓库取依赖」这条语义。

## 与主核 / AI 的关系

这一页是两段 CMake 的「针脚」：一段钉 yyjson 的提交、只给需要的目标编、关掉它自己的安装并补命名空间别名；一段是 Linux 主机上用 clang 交叉编 Windows x64 的工具链文件。需要记住的三条边界是——`EXCLUDE_FROM_ALL` 和 `SYSTEM` 一起开、别名只在 `NOT TARGET` 时才加、以及只有可执行的链接标志带 `-static`。
