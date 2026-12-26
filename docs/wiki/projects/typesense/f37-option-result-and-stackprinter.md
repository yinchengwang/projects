---
project: typesense
feature: option-result-and-stackprinter
title: "一个「要么值、要么错误」的模板包装：成功只设值、失败只设码与话，默认构造被删掉；以及一个把崩溃堆栈经外部命令符号化的帮手"
page_type: feature
schema_version: 2
refs:
  - path: include/option.h
    symbols: [Option, ok, get, error, code, value, is_ok, error_msg, error_code]
  - path: include/stackprinter.h
    symbols: [StackPrinter, getexepath, sh, bt_sighandler, backtrace, backtrace_symbols, popen, pclose, fgets, linux_address_re, addr2line, atos]
---

# 一个「要么值、要么错误」的模板包装：成功只设值、失败只设码与话，默认构造被删掉；以及一个把崩溃堆栈经外部命令符号化的帮手

## 先讲个场景

Typesense 的函数要能「成功返回一个 `bool`、失败说清为什么」。**它没有用错误码直接返回**——用一个模板 `Option<T>`：成功装着那个 `T`，失败装着「一个码与一句话」。

**另一个是崩溃时打堆栈的帮手**：类型里没有任何状态，两个静态方法、一个信号处理函数。


第二层麻烦是**「服务崩了怎么知道崩在哪」**：要拿调用栈、还要把它翻成能读的位置。

第三种情形是**「崩溃时想拿到可读的源码位置」**——单靠 `backtrace_symbols` 不够。

再补一句：这两件事一个管「可预期的失败」、一个管「没预料到的崩溃」。

再补一个常见用法：一个函数失败后，调用方给它自己的返回值套一层 `Option`。

还有一处：一个把「值或码」装起来的小类型，名字叫 `Option`。

两个小工具、两种失败。

一个在正常返回里、一个在信号处理器里。

两种都不走异常路径。
## 一句话职责

`Option<T>`（默认 `T = uint32_t`）四个字段：`value`、`is_ok`、`error_msg`、`error_code`；两个构造入口（从值、从码与话）、一个手写拷贝构造；四个只读访问器。`StackPrinter` 有三个 `static` 方法：`getexepath`（读 `/proc/self/exe`）、`sh`（用 `popen` 跑一条命令）、`bt_sighandler`（打堆栈）。

## 机制是什么

### 两个构造入口、一个被删掉的

```
explicit Option() = delete;
explicit Option(const T & value) : value(value), is_ok(true) {}
Option(const uint32_t code, const std::string & error_msg) : is_ok(false), error_msg(error_msg), error_code(code) {}
```

**默认构造被 `= delete` 掉了**——于是「什么都不给就造一个」不成立。**一个 `Option` 总是从「值」或从「错误」两条之一造出来。**

**成功那一支只设 `value` 与 `is_ok`**——**`error_msg` 与 `error_code` 走默认**：`std::string` 默认空、`error_code{}` 被值初始化为 0。

**失败那一支只设 `is_ok`、`error_msg`、`error_code`**——**`value` 没被设**（`T` 若没有默认构造，这一支甚至不能编译成立——这暗示 `T` 是有默认值的类型）。**所以失败对象里的 `value` 是不可依赖的。**

**`explicit` 只标在默认构造与「从值」那个上**——「从错误」那个没有 `explicit`。**于是「两个参数」永远不会被隐式转换触发**（隐式转换只考虑单参）。

<figure class="wiki-viz" data-viz="typesense-f37-option-two-paths" data-kind="flow-chart" data-title="一个「要么值、要么错误」的模板类"></figure>

<figure class="wiki-viz" data-viz="typesense-f37-stackprinter-two-stages" data-kind="matrix-grid" data-title="崩溃之后：取栈、翻符号、退场"></figure>

### 访问器不检查成功与否

```
bool ok() const { return is_ok; }
T get() const { return value; }
```

**四个访问器都 `const`、都直接返回字段**——**`get()` 不检查 `is_ok`**。**于是「先看 `ok()` 再决定取不取 `get()`」是调用方的责任**。

**这条在 C++ 里是「契约式」做法**：若调用方在失败对象上 `get()`，得到的是没被设过的 `value`（对 `bool` 是未定的）。**它不抛、不 assert。**

### 拷贝构造是手写的

```
Option(const Option &obj) { value = obj.value; is_ok = obj.is_ok; error_msg = obj.error_msg; error_code = obj.error_code; }
```

**四行逐一赋值**——**这本来可以由编译器默认生成**（全是可直接拷贝的成员），手写一遍没有功能上的差别。**一个可能的理由**是：`error_code{}` 带默认成员初始化，手写拷贝构造不影响它。**但这段手写本身是「多出来的」**——它对外行为与默认的拷贝构造一样。

**没有移动构造、没有赋值运算符的声明**——**于是拷贝赋值会由编译器生成**（`std::string` 可赋值）。**「拷贝构造手写 + 拷贝赋值默认」这一对并存**是这里的真实形态。


把这两层放在一起看，这一页的主题是**「错误与崩溃两种不祥的分流」**：`Option` 处理预期之内的失败、`StackPrinter` 处理意外崩溃。

`bt_sighandler` 里那句正则 `linux_address_re` 与 `regex_search`——**只是从符号串里抠地址**、不做校验。

`bt_sighandler` 里那个 `#if __linux__` 与 `#elif __APPLE__`——**两套平台分支各算一套地址清单**。

`bt_sighandler` 里循环 `for (i = 1; i < bt_size; i++)`——**从 1 起，跳过第 0 层（那是信号处理函数自己）。**
## 数据结构长什么样

### `Option` 四个字段的初值

| 字段 | 类型 | 初值 |
|---|---|---|
| `value` | `T` | 无初始化（任一构造未设它时） |
| `is_ok` | `bool` | 无初始化（任一构造里被显式设） |
| `error_msg` | `std::string` | 默认空 |
| `error_code` | `uint32_t` | 0（带 `{}`） |

**`error_code{}` 那个大括号让它有初值**——**`error_msg` 是 `std::string`、默认构造即空**。**而 `value` 与 `is_ok` 没有成员初值**——它们靠两个构造各自设。

**于是四种字段有两套初始化方式**：靠构造器显式设（前两个）、靠成员默认（后两个）。

### 错误码是 `uint32_t`、值默认是它

**模板参数的默认值是 `uint32_t`**——于是 `Option<>` 等价于 `Option<uint32_t>`。而 `error_code` 是一个**独立的** `uint32_t`（不随模板变）。**这两个「四字节无符号」被分开**：一个是成功装的值、一个是失败的类别码。

**`is_ok` 是一个 `bool`，而不是「值是否为空」之类的间接表示**——它显式存在。

### `StackPrinter` 没有实例状态

它只有三个 `static` 方法、没有成员字段——**这个类只起一个命名空间的作用**。**文件顶部的注释说它只用于 Mac、Linux 用 `backward.hpp`**——于是这个帮手是「一个平台的一份 ids」。


### 模板默认参数与那个不随模板变的码

`template <typename T = uint32_t> class Option`——**默认值让 `Option<>` 与 `Option<uint32_t>` 等价**。

**而 `error_code` 是 `uint32_t` 写死的**，与 `T` 无关。**于是「成功时的值」与「失败时的码」是两种类型**——一个是模板参数、一个是固定四字节。

### `is_ok` 为何是一个独立布尔

可以用「值是否非零」之类的办法省掉它，但这里**显式存一个 `bool`**。**于是「值为 0 的成功」与「失败」可以分开**——一个成功返回 `false` 的 `Option<bool>` 不会与失败混淆。

**这条「显式标记」也把「默认构造被删」衬托出来**：既然总有一个显式的成功/失败标记、就不该有一个「都没设」的状态。

`Option` 是一个 `class` 不是 `struct`——**四个字段都在 `private:` 里**，外面只能经那四个访问器读。

`Option` 的头文件只 `#include <stdint.h>` 与它自己——**但它用了 `std::string` 而 `#include <string>` 没写**。**这是一处「靠别处的头文件间接包含」的写法**。

`Option` 的 `get()` 按值返回 `T`——**于是每次取都拷贝一份**（对 `bool` 或 `uint32_t` 无成本）。

### 一个值对象，不是一个句柄

**`Option` 不持有指针、不带所有权**——它是一个值对象，四个字段都是值成员。**于是它可以按值拷贝、按值返回。**

**`StackPrinter` 三个方法都是静态的、没有 `this`。**

`StackPrinter` 两个方法的入参是字符串——**它不持有任何配置**。

而 `StackPrinter` 那个名字也在说明它只负责打印、不负责采集。
## 怎么实现的

### `bt_sighandler` 是整段的重点

```
void *bt[1024];
bt_size = backtrace(bt, 1024);
bt_syms = backtrace_symbols(bt, bt_size);
```

**先取最多 1024 层的返回地址、再取它们的符号字符串**。**然后按平台做两件事**：

- **Linux**：用一个正则 `\[(.+)\]` 从每行里抠出方括号里的地址，拼成一串；再执行 `addr2line -e <自己的可执行路径> -f -C <那串地址>`。
- **Mac**：按空格切每行、取第 3 段、拼起来；再执行 `atos -p <pid> <那串>`。

**「先用 `backtrace` 拿符号、再拿地址去外部命令翻成源码位置」是两段式**——`backtrace_symbols` 给的常是「模块名 + 偏移」，要 `addr2line`/`atos` 才知道「哪个文件第几行」。

**最后 `exit(-1)`**——**处理完是直接退出，不是 `_exit` 或 forgetting**。

### `sh` 用 `popen` 跑命令、把输出读回来

```
std::shared_ptr<FILE> pipe(popen(cmd.c_str(), "r"), pclose);
```

**用 `shared_ptr` 的第二个参数 `pclose` 当自定义删除器**——**这是「离开作用域自动关管道」的 RAII 写法**。**若 `popen` 失败则抛 `std::runtime_error("popen() failed!")`**。

**读的时候每次 `fgets(buffer.data(), 128, pipe.get())` 最多取 128 字节**——**窗口很小**。**还有一个「每隔一行跳过」的怪写法**：

```
if (bt_num++ % 2 == 1) { result += optional_space + buffer.data(); } else { result += buffer.data(); }
```

**偶数次（0、2、4……）不跳、奇数次在 Linux 上前面加一个空格**——**代码的效果是「奇数次插一个空格」而不是「跳过一行」**。**这条按代码看是「每两行前面补个空格」**。**注意它对「跳过」的意图与实现不一致**。

**`optional_space` 只有 Linux 才设成 `" "`**——于是「奇数次前加空格」只在 Linux 发生；Mac 上什么也不加。

### `getexepath` 用 `readlink` 读一个虚拟路径

```
char result[PATH_MAX];
ssize_t count = readlink("/proc/self/exe", result, PATH_MAX);
return std::string(result, (count > 0) ? count : 0);
```

**`/proc/self/exe` 是一个指向可执行文件的符号链接**——`readlink` 读它的目标。**`count > 0 ? count : 0` 那一句是「读失败就返回空串」**。**注意 `result` 没有被清零、只把前 `count` 个字节构造成 `string`——若失败、`count <= 0` 时长度给 0，不读那个未初始化数组。**

**这条「`readlink` 不返回一 NUL 结尾的串」**——于是 `std::string(result, count)` 那个带长度的构造是正确的用法。**若误用不带长度的构造就会读到未初始化内存。**


`bt_sighandler` 里那句 `LOG(ERROR) << "Typesense crashed..."`——**先记一句「崩了」再逐层打。** 后面「Generating detailed stack trace...」也是一句日志。

`sh` 里那个 `bt_num` 计数器初值为 0——**它在每次读到一行后自增**。

`sh` 的 `while (!feof(pipe.get()))`——**「先查 EOF 再读」的写法在 C 里是有名的易错**；这里「先 `feof`、再 `fgets`、判结果」两层都做了。

`sh` 里那个 `if (!pipe) throw std::runtime_error("popen() failed!")`——****管道没开成时也就没有可读的东西，于是直接抛。****
## 一次操作里数据怎么变

先看 `Option`。设一个函数在某条路径上返回 `Option<bool>(true)`：调「从值」那个构造 → `value = true`、`is_ok = true`，另两个默认。调用方 `ok()` 得真 → `get()` 得 `true`。

若是失败：构造那段 `Option<bool>(500, "Error while fetching the next API key id from the store.")` → `is_ok = false`、`error_msg` 是那句、`error_code = 500`。调用方若 `ok()` 得假；之后若要看原因就 `code()` 与 `error()`。**若它错误地调了 `get()`，会读到一个没被设的 `bool`。**

若有人试图 `Option<bool> x;`——**编译不过**：默认构造被删。

再看 `StackPrinter`。崩溃信号进来→ `bt_sighandler` 拿 1024 层返回地址 → `backtrace_symbols` → 逐层打日志、同时按平台抠出「地址」拼成串 → 执行外部命令（Linux 用 `addr2line`、Mac 用 `atos`）→ 把命令输出打出来 → `exit(-1)`。

若 `popen` 返回空 → 抛异常（在那个函数里没能处理这个异常就会被 `std::terminate` 带走）。


第六条是「把 `Option<T>` 作为返回值」：它可拷贝 → 返回按值 → 调用方得到一份独立的对象。**手写的拷贝构造让这条成立。**

第七条是「在失败对象上调 `error()`」：得那句话；`code()` 得那个号。**这两个字段在失败支里被设过。**

第八条是「用 `Option` 的返回值去构造另一个 `Option`（转传错误）」：从 `load_op` 取 `code()` 与 `error()` 再构造 `Option<bool>(load_op.code(), load_op.error())`——**错误码与错误话被原样转给上层**。

第九条是「`Ok` 的那一步要往下取 `get()`」：成功时 `get()` 是那个 `bool`。**但它不检查 `ok()`、调用方要自己先判。**

第十条是「拷贝一个失败的 `Option`」：四个字段照抄 → 拷贝件也是失败、也有同样的码与话。**手写拷贝构造把 `value` 也拷了，即使它没被设。**

第十一条是「`Option<uint32_t>` 的价值为一个编号」：成功时 `get()` 那编号。**这是 `T` 的默认值，最常见的一种用法。**

第十二条是「对成功对象调 `error()`」：得空串；`code()` 得 0。**成功时那两样是默认值。**

第十三条是「对一个 `Option<T>` 调 `ok()` 两次」：它只读字段、没有副作用。**两次结果一样。**

另外，`Option<T>` 作为返回值可以直接就地构造——**不需要「先建一个默认的、再赋值」。**

第十四条是「`Option<bool>` 从 `false` 值构造」：`is_ok=true`、`value=false`——**它是一个成功。**

第十五条是「失败对象的 `ok()` 为假」：于是调用方走失败支、不会去 `get()`。

第十六条是「`Option` 的 `code()` 在成功时为 0」——**于是失败码 0 也能被表达。**
## 关键取舍

- **成功用值、失败用码与话。** 两条信息不混在一个类型里；代价是 `T` 与错误码是两套。
- **`get()` 不检查 `ok()`。** 简单；代价是调用方要先判。
- **默认构造被删。** 不存在「没有立场」的 `Option`；代价是某些容器/数组不能直接用 `Option<T>`。
- **失败构造不设 `value`。** 简单；代价是失败对象里的 `value` 是不可读的。
- **拷贝构造手写。** 四行；代价是与默认行为相同（多写的）。
- **`is_ok` 显式存。** 直接读；代价是一个 `bool` 的空间。
- **堆栈处理用外部命令。** 能翻出源码位置；代价是依赖 `addr2line`/`atos` 存在、且会产生进程。
- **`sh` 用 `shared_ptr` 配 `pclose` 当删除器。** 自动关管道；代价是每读一块只有 128 字节。


八条取舍的共同背景是**这是 C++ 里的错误处理**：没有异常（至少这条路径上没用）也没有 `std::optional`——于是自己造一个 `Option`。

另有一条：**`Option` 的头文件不含 `<string>` 与 `<cstdint>`**（只有 `<stdint.h>`）——于是它依赖使用处的 include 顺序。

而 `StackPrinter` 的「只用于 Mac」那句——**它提示这段代码在 Linux 上并不会被走**（另有 `backward.hpp`）。
## 边界与常见误解

- **`Option` 没有默认构造。** 被 `= delete`。
- **`get()` 不看 `is_ok`。** 失败对象上的 `value` 没被设。
- **「从错误」那个构造不设 `value`。** 所以失败对象只能读 `code()`/`error()`。
- **拷贝构造是手写的。** 四行逐一赋值。
- **`StackPrinter` 的注释说只用于 Mac。** Linux 走 `backward.hpp`。
- **`sh` 的「每两行」处理实际是「奇数次前补空格」。** 不是跳过一行。
- **`getexepath` 用带长度的 `std::string` 构造。** 因为 `readlink` 不加 NUL。

- **值为 `false` 的成功与失败不同。** 靠那个 `is_ok` 分开。
- **`Option<>` 等价于 `Option<uint32_t>`。** 模板默认参数。
- **错误能原样转传。** 取 `code()` 与 `error()` 再构造。
- **`get()` 直接返回字段。** 不检查、不抛。
- **拷贝会连 `value` 一起拷。** 即使失败支没设它。
- **`Option<uint32_t>` 是最常见的实例。** 模板默认参数。
- **成功对象的 `error()` 是空串、`code()` 是 0。** 默认值。
- **`ok()` 只读。** 没有副作用。
- **`Option` 按值返回 `T`。** 于是取一次就拷贝一份。
- **`Option<bool>(false)` 是成功。** 值是 `false`、但标记为真。
- **失败时 `ok()` 为假。** 调用方走失败支。
- **失败码可以是 0。** 与「成功时的 0」靠 `ok()` 区分。
- **`StackPrinter` 没有实例成员。** 三个都静态。
- **`Option` 是值对象。** 不含指针。
- **`StackPrinter` 只打印、不采集。** 采集交给 `backtrace`。
- **`Option` 的失败码是独立四字节。** 不随模板变。
- **`stackprinter.h` 把 `backtrace` 那两样当作可用的。** 头文件自己包含了 `execinfo.h`。
- **`sh` 把一行最多读 128 字节。** 更长的行会被截断成几次读。
- **`bt_sighandler` 从第 1 层开始打。** 跳过第 0 层自己。
## 源码落点

- [`Option` 四个字段与默认构造](/D:/opensource-repos/search/typesense/include/option.h#L5-L16)：`T value; bool is_ok; std::string error_msg; uint32_t error_code{};` 与 `explicit Option() = delete;`。
- [两个构造入口](/D:/opensource-repos/search/typesense/include/option.h#L18-L22)：`Option(const T & value): value(value), is_ok(true) {}` 与 `Option(const uint32_t code, const std::string & error_msg): is_ok(false), ...`。
- [手写的拷贝构造](/D:/opensource-repos/search/typesense/include/option.h#L24-L29)：四行逐一赋值。
- [四个访问器](/D:/opensource-repos/search/typesense/include/option.h#L31-L45)：`ok()`、`get()`、`error()`、`code()` 都 `const`。
- [`sh` 的管道与每行处理](/D:/opensource-repos/search/typesense/include/stackprinter.h#L16-L41)：`popen(cmd.c_str(), "r"), pclose`、`runtime_error`、`fgets(buffer.data(), 128, pipe.get())`、`bt_num++ % 2 == 1`。
- [`bt_sighandler`：取栈、正则、外部命令](/D:/opensource-repos/search/typesense/include/stackprinter.h#L43-L89)：`backtrace(bt, 1024)`、`linux_address_re("\\[(.+)\\]")`、`addr2line`/`atos`、`exit(-1)`。
- [`getexepath` 用 `readlink` 读 `/proc/self/exe`](/D:/opensource-repos/search/typesense/include/stackprinter.h#L8-L12)：`PATH_MAX` 缓冲、`count > 0 ? count : 0`、`std::string(result, ...)`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/option.h`、`include/stackprinter.h`，本页所有符号的出处。
- [C++ 默认构造文档](https://en.cppreference.com/w/cpp/language/default_constructor)：本页只用它确认「`= delete` 的默认构造使该类型不能无参构造」这条语义。

## 与主核 / AI 的关系

这是「一个值或一个错误」的小模板，加上一个进程级的崩溃堆栈帮手。需要记住的三条边界是——`get()` 不检查成功与否、失败对象里的 `value` 没被设、以及 `StackPrinter` 那个注释声明它只用于 Mac。把第一条当成「失败也是空值」，会在一个失败的 `Option<bool>` 上取到一个不确定的 `bool`，而它的分支会不可预期地走。
