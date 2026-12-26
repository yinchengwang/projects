---
project: typesense
feature: option-and-exectime-utility
title: "一个手写的「结果」类型与一个计时小工具：Option<T> 用布尔 is_ok 区分成功（只带值）与失败（只带错误码与一句话），get 不检查状态；ExecTime 用类内的静态起点与 log 把一段微秒耗时写进日志"
page_type: feature
schema_version: 2
refs:
  - path: include/option.h
    symbols: [Option, value, is_ok, error_msg, error_code, ok, get, error, code, uint32_t, string]
  - path: include/exectime.h
    symbols: [ExecTime, begin, start, log, duration_cast, microseconds, high_resolution_clock, now, LOG, INFO, string]
---

# 一个手写的「结果」类型与一个计时小工具：Option<T> 用布尔 is_ok 区分成功（只带值）与失败（只带错误码与一句话），get 不检查状态；ExecTime 用类内的静态起点与 log 把一段微秒耗时写进日志

## 先讲个场景

很多地方要「给一个结果、或者给个错误」——**没有 `std::optional` 那么多函数，也不想用异常。** **于是有个手写的 `Option<T>`。**

另一些地方想**量一段操作花了多久**——**一个静态起点 + 一句日志**就够了。


第二层麻烦是**「要量的是微秒级」**：毫秒太粗。**

**两样各看一小段。**


代码里常常要「给一个结果、或者给一个错误」，又不想用异常，于是有了一个手写的小结果类。


另一种常见的需求是量一量某段操作花了多少微秒，于是有个计时小类。


两样工具都在头文件里，下面把它们各自的东西看一遍。


这页要讲的都是很小的类型，但边界处的那几条纪律仍然值得记牢。


这类选择在代码库的小工具里很常见：要么成功要么给出原因。


它们都很短，但每个边界上都有一条容易被忽视的纪律，值得我们逐条点出来。

**一句结束：一个结果类、一个计时器。**
## 一句话职责

`Option<T>`（默认 `T = uint32_t`）：四个字段 `value`、`is_ok`、`error_msg`、`error_code`；构造函数三个（值 / 码与句 / 拷贝），**默认构造被 `= delete`**；访问器 `ok()`、`get()`、`error()`、`code()`。`ExecTime` 里的成员全是静态：一个 `begin` 时刻、`start()` 记现在、`log(operation)` 把「距 begin 多少微秒」写进日志。

## 机制是什么

### `Option` 的四个字段

```
T value; bool is_ok; std::string error_msg; uint32_t error_code{};
```

**一个值、一个「成没成」的标记、一句错误信息、一个错误码。** **于是**成功与失败在同一对象里各占一半字段。

**「`uint32_t error_code{}`」**——**用花括号给了一个默认零值**——**于是**它总是被初始化。 **而 `value` 就没写默认值（`T` 可能是没有默认构造的类型）。**

### 三个构造函数

```
explicit Option() = delete;
explicit Option(const T & value): value(value), is_ok(true) {}
Option(const uint32_t code, const std::string & error_msg): is_ok(false), error_msg(error_msg), error_code(code) {}
```

**默认构造被删掉**——**于是**必须说明是「给一个值」还是「给一个错」。 **第一个是 `explicit`**——**于是**不能隐式地从 `T` 转成 `Option<T>`。

**成功那条**：`value(value), is_ok(true)`——**只初始化那两样**。
**失败那条**：`is_ok(false), error_msg(error_msg), error_code(code)`——**不初始化 `value`**。

**「失败构造不碰 `value`」**——**于是**在失败对象上调 `get()` 会得到一个未初始化的 `T`（或默认构造的）。 **本页只按代码里没有初始化它说。**

**那个拷贝构造是手写的**——**逐字段赋值**。 **而**赋值运算符在代码里没有看到。

### 访问器互不检查

```
bool ok() const { return is_ok; }
T get() const { return value; }
std::string error() const { return error_msg; }
uint32_t code() const { return error_code; }
```

**`get()` 直接返回 `value`、不看 `is_ok`**——**于是**「先看 `ok()` 再取」是调用方的责任。 **`error()` 与 `code()` 同样不看状态**（成功时它们是空串与 0）。

**四个访问器都是 `const`**——**于是**能从 `const` 对象上调。

### `ExecTime`：一个静态起点

```
class ExecTime {
    inline static std::chrono::time_point<std::chrono::high_resolution_clock> begin;
public:
    static void start() { begin = std::chrono::high_resolution_clock::now(); }
    static void log(std::string operation) {
        long long int timeMicros = std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::high_resolution_clock::now() - begin).count();
        LOG(INFO) << "Time taken for " << operation << ": " << timeMicros << "us";
    }
};
```

**`begin` 是 `inline static`**——**于是**整个程序只有一个（内联变量、头文件里定义也不重）。 **所有 `ExecTime` 的调用共用这一个起点。**

**`start()`**：把 `begin` 设成「此刻」（`high_resolution_clock::now()`）。
**`log(operation)`**：算「现在 − begin」、转成微秒、写一条 `INFO` 日志：`Time taken for <操作>: <数>us`。

**「`log` 不重置 `begin`」**——**于是**要量下一段得再调一次 `start()`。 **而且「两次 `log` 之间」量的是「从同一个起点起」。**

<figure class="wiki-viz" data-viz="typesense-f50-option-two-states" data-kind="flow-chart" data-title="一个布尔加一个值的「结果」类型"></figure>

<figure class="wiki-viz" data-viz="typesense-f50-exectime-static-begin" data-kind="matrix-grid" data-title="一个静态时刻：记下起点、再读一次差"></figure>


把这两层放在一起看，这一页是两个独立的小工具：一个结果类型、一个计时类。**

**那个 `explicit` 只管第一个构造**——**于是**值不能隐式转、而错误那条不标。**


下面按字段、构造、访问器的顺序看这个结果类，再看那个计时器的两个方法。

**那个 `LOG(INFO)` 是一个宏**——**于是**它不像函数。**
## 数据结构长什么样

### `Option<T>` 的默认模板参数

**`template <typename T=uint32_t>`**——**于是**不写类型就是 `Option<uint32_t>`。 **而错误码固定是 `uint32_t`（不随 T 变）。**

### `Option` 的字段互不排斥

**一个对象里四个字段都在**——**成功时 `error_msg` 是空串、`error_code` 是 0；失败时 `value` 未初始化。** **于是**「成功」与「失败」不是两个不同类型、是一个类型的两态。

### `ExecTime` 没有实例状态

**`begin` 是静态、方法也是静态**——**于是**没有「一个计时器对象」、只有一个共享起点。 **本页不推断有没有多线程保护。**

### 那个 `time_point<high_resolution_clock>`

**`begin` 的类型**——**一个时钟的时刻**。 **与 `now()` 相减得一个 `duration`**——**再 `duration_cast<microseconds>` 转成微秒。**


### 那个拷贝构造做的是浅拷贝逐字段

**对 `error_msg` 是 `std::string` 的赋值拷贝、对 `value` 是 `T` 的赋值**。 **于是**两份互相独立。**

### 那个 `Option` 的字段可见性

**四个字段都是 `private`**——**于是**外面只能经访问器拿。 **`value` 与 `is_ok` 不写成 public。**

### `ExecTime` 的 `begin` 也是 private

**它前面没有 `public:`、所以默认是 `private`**——**于是**外面看不到它、只能经 `start`/`log` 用。**

**四个字段、四个访问器、三个构造。**

**一个计时类、一个静态时刻。**

**`Option` 的四个字段都是私有。**


它只有几个字段与几个短方法，计时那个则只有一个静态时刻。


那两个类型都不复杂：结果类四个字段、计时类一个静态起点，各自没有别的状态。


这几个字段相互独立、没有联合体，也没有额外指针；那个静态时刻是唯一的跨对象共享。


那个模板参数与那个固定的错误码类型，正是成功半边与失败半边在类型上的不对称。


下面把这两个类型的样子与各自要做的事再分开说清。


四个字段里只有成功那一半是随模板变的，错误那一半永远是一个整数与一句话。


而计时那边什么都不带，只靠类里的那个静态时刻与两个静态方法来工作。


两个类的成员都在私有区，外面的代码只能拿到 `ok`、`get` 这类访问器和两个静态方法。


还有一点值得提醒：那个 `value` 没有花括号默认初始化，与错误码不同。


看完这几个字段与访问器，就能明白为什么调用方必须先看状态、再取值了。


这一节到此，下面看一次调用里各个字段怎么变。


这两个类型远看简单，细看却有几个不对称的地方，比如模板参数只管一半字段。


两个类型加起来一共五个字段，数量非常少，但每一个都有它自己的用途，没有多余的。

**`ExecTime` 的 `begin` 也是私有。**
## 怎么实现的

### 为什么默认构造 `= delete`

**不让人造一个「既没值也没错」的 `Option`。** **于是**必须选一种构造。 **那条 `explicit` 也防止 `T` 被隐式转成 `Option`。**

### 为什么成功构造不写 `error_msg` 与 `error_code`

**默认构造的 `std::string` 是空串、`uint32_t error_code{}` 已给零**——**于是**成功时 `error()` 给空、`code()` 给 0、自然。 **本页按这两样在成功对象上是「空」与「0」说。**

### 为什么 `get()` 不检查

**为了简单**——**一个 `T get() const` 直接返回。** **代价是**失败对象上取 `value` 是「未初始化」。

### 为什么 `begin` 用 `inline static`

**头文件里定义一个静态成员**——**C++17 的 `inline static`** 允许这样写。 **于是**不用在 `.cpp` 里另定义。

### 本页不展开的

**谁用 `Option` 或 `ExecTime`**、**`LOGGER` 的宏怎么展开**——**本页都没读。**


**两个头文件加起来不到六十行**——**都很短。**

**那个 `high_resolution_clock` 是 C++ 的三种时钟之一**——**于是**它给一个时刻。**

**那个 `duration_cast` 是 `std::chrono::duration_cast`**——**于是**它做浮点转。**
## 一次操作里数据怎么变

**`Option<uint32_t> o(42)`**：`value = 42`、`is_ok = true` → `ok()` 真、`get()` 42。

**`Option<uint32_t> e(400, "bad")`**：`is_ok = false`、`error_msg = "bad"`、`error_code = 400` → `ok()` 假、`error()` "bad"、`code()` 400。

**在失败对象上 `get()`**：返回未初始化的 `value`。 **于是**「先看 `ok()`」。

**`ExecTime::start()` → 做点事 → `ExecTime::log("op")`**：算出「现在 − begin」的微秒数、写日志。 **再 `log("op2")`**：从同一个 `begin` 起算、数比上次大。


**再看「拷贝一个 Option」**：`Option<uint32_t> b = a;` → 逐字段拷 → 两份各自独立（对 `string` 是深拷）。**

**一个细节是「那个 `timeMicros` 的类型」**：**`long long int`**——**于是**是 64 位有符号整数。**

**再看「`Option` 的 `error_code` 成功时为 0」**：**因为那个花括号初始化**——**于是**不用显式赋。**

**一个细节是那个 `error_msg`**：**成功时被默认构造为「空串」**——**于是** `error()` 给空。**

**再看「`ExecTime` 没 `start` 就 `log`」**：**`begin` 是默认的时刻值**——**于是**那差无意义。 **本页只按 `begin` 是静态默认初值说。**


下面把成功、失败与拷贝几种情形各走一遍。


两个工具在一起各看一段：成功与失败对象各长什么样，以及两次计时相差多少。


其中成功与失败那两条构造路径各只初始化自己那半边，不会把另一半也置上。


量时间那一边则只有两条路：起点记下、日志读出，中间的事不关它的事。


至于拷贝那份对象，因为 `string` 会被复制，改一份的句子不会连累另一份。


两次调用之间不管跑了多少步骤，日志里都只写一个从起点起算的累计微秒数。


如果你只在成功对象上取 `get`，拿到的一定是构造时交进去的那个值。


而在一次完整的计时里，只有两个动作：先记下起点，随后在日志里打出一行耗时。


不过这些例子都只是按代码字面推的，本页并没有真的编译或运行过。


先写一段成功构造，再写一段失败构造，最后看计时怎么记。


若你用一个非零的 `T` 去构造，那个 `is_ok` 就会如实变成真。


失败那一半同样只需两步：把错误码与那句话填进构造，状态就变成假。


最后顺带说一句：拷贝构造虽然是手写的，但行为和编译器生成的并无不同。


说白了，一份成功对象里只关心里面那个值，其余三样都按默认值处理。


而失败那一边反过来，值本该不成立，错误却总是齐有一套。


举个例子，`Option<uint32_t> o(42)` 之后 `ok()` 为真、`get()` 为 42，而 `error()` 是空的。

**一个细节是「那个 `log` 的实参 `operation` 按值收」**：**一个 `std::string`、按值传入**——**于是**它被拷一份。**
## 关键取舍

- **一个类型两种状态。** 简单；代价是「失败对象的 `value` 不成立」。
- **默认构造删掉。** 必须选一种；代价是「不能晚点再设值」。
- **成功构造 `explicit`。** 不隐式转；代价是「要写类型名或 `static_cast`」。
- **`get()` 不检查。** 简单；代价是「调用方负责先 `ok()`」。
- **错误码固定 `uint32_t` 与一句 `string`。** 可以返回原因；代价是「成功也带一个空串对象」。
- **四个字段同在一个类里。** 好拷贝；代价是「没关系」。
- **`ExecTime` 全是静态。** 用起来短；代价是「全局一个起点」。
- **`inline static` 定义在头文件。** 不用 `.cpp`；代价是「所有翻译单元共享」。
- **`log` 不重置 `begin`。** 能多次 log；代价是「要再量自己 start」。



两者都不引入新的头文件依赖，只用到标准库与那个日志接口。


若是 `Option<uint32_t> e(400, "bad")`，则 `ok()` 为假且错误码是 400。

九条取舍的共同背景是**两处极短的通用帮助代码**。**
## 边界与常见误解

- **默认构造是 `= delete`。** 不能 `Option<T> o;`。
- **`get()` 不检查状态。** 失败对象上取是未初始化。
- **成功时 `error()` 空、`code()` 0。** 不保证它们有意义。
- **`ExecTime` 的起点全局一个。** `inline static`。
- **`log` 不重置 `begin`。** 要量下一段得再 `start()`。

- **拷贝构造逐字段拷贝。** 《string》是深拷。**
- **`ExecTime::begin` 是 private 的静态成员。** 外面读不到。**
- **成功时 `error_code` 为 0。** 那个默认初始化给的。**
- **成功时 `error_msg` 是空串。** `string` 默认构造。**
- **没调 `start` 时 `begin` 是默认值。** 差的数无意义。**

- **`Option` 没有赋值运算符。** 只有拷贝构造。


- **失败路径不碰 `value`。** 读它之前必须先看 `ok()`。


- **成功对象上调 `error()` 给空。** `code()` 给零。


- **拷贝出来的对象互相独立。** 字串是深拷。


- **两次 `log` 用的是同一个起点。** 不是增量。


- **只能在 `ok()` 为真时才取 `get`。** 否则会读到垃圾值。


- **`ExecTime` 只有两个动作。** 记起点、打日志。


- **本节只是静态推断。** 未编译。


- **先看状态、再取东西，是唯一的纪律。** 类型本身不替你检查。


- **`is_ok` 在成功构造后一定为真。** 由构造函数保证。


- **失败时错误码与一句话都有。** 两个构造实参。


- **计时器不是对象。** 全是静态成员与两个静态方法。


- **`ExecTime` 只有两个静态方法。** 一个记起点、一个打日志。


- **那个模板参数默认为 `uint32_t`。** 不写类型就是 32 位无符号整数。


- **那四个访问器都不检查状态。** `get`、`error`、`code` 都直接返回字段。

- **`log` 的 `operation` 按值。** 拷一份。**
## 源码落点

- [`Option` 的默认模板参数与四个字段](/D:/opensource-repos/search/typesense/include/option.h#L4-L14)：`template <typename T=uint32_t> class Option`、`T value; bool is_ok; std::string error_msg; uint32_t error_code{};`。
- [默认构造被删与成功构造](/D:/opensource-repos/search/typesense/include/option.h#L18-L21)：`explicit Option() = delete;`、`explicit Option(const T & value): value(value), is_ok(true) {}`。
- [失败构造：只设 is_ok、error_msg、error_code](/D:/opensource-repos/search/typesense/include/option.h#L23-L27)：`Option(const uint32_t code, const std::string & error_msg): is_ok(false), error_msg(error_msg), error_code(code)`。
- [手写的拷贝构造](/D:/opensource-repos/search/typesense/include/option.h#L29-L34)：逐字段 `value = obj.value; is_ok = obj.is_ok; error_msg = obj.error_msg; error_code = obj.error_code;`。
- [四个访问器都不检查状态](/D:/opensource-repos/search/typesense/include/option.h#L36-L47)：`bool ok() const { return is_ok; }`、`T get() const { return value; }`、`std::string error() const { return error_msg; }`、`uint32_t code() const { return error_code; }`。
- [`ExecTime` 的静态 `begin` 与 `start()`](/D:/opensource-repos/search/typesense/include/exectime.h#L7-L13)：`inline static std::chrono::time_point<std::chrono::high_resolution_clock> begin;`、`begin = std::chrono::high_resolution_clock::now();`。
- [`log` 算微秒并写日志](/D:/opensource-repos/search/typesense/include/exectime.h#L15-L20)：`duration_cast<std::chrono::microseconds>(now() - begin).count()`、`LOG(INFO) << "Time taken for " << operation << ": " << timeMicros << "us";`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/option.h` 与 `include/exectime.h`，本页所有符号的出处。
- [`std::chrono::duration_cast` 文档](https://en.cppreference.com/w/cpp/chrono/duration/duration_cast)：本页只用它确认「把时长转成另一个精度（这里是微秒）」这条语义。

## 与主核 / AI 的关系

这一页是两个通用小工具：`Option<T>`（一个成功/失败两态的「结果」类型，`get()` 不检查状态）与 `ExecTime`（一个静态起点加 `log`）。需要记住的三条边界是——默认构造被删、失败对象上 `get()` 拿到未初始化的 `value`、以及 `ExecTime::log` 不重置起点。把第二条当成「会抛异常」，会静默读到垃圾值。
