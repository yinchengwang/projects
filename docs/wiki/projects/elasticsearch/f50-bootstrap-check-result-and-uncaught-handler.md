---
project: elasticsearch
feature: bootstrap-check-result-and-uncaught-handler
title: "一个启动检查的结果：一个只有一个字符串的记录、成功是唯一的那一个实例、读消息前要断言它是失败；以及一个未捕获异常处理器：是 Error 才致命、五个退出码加一个兜底、用 halt 绕过关闭钩子"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java
    symbols: [BootstrapCheck, BootstrapCheckResult, SUCCESS, success, failure, isSuccess, isFailure, getMessage, check, alwaysEnforce, referenceDocs, BootstrapContext, Objects, requireNonNull, ReferenceDocs]
  - path: server/src/main/java/org/elasticsearch/bootstrap/ElasticsearchUncaughtExceptionHandler.java
    symbols: [ElasticsearchUncaughtExceptionHandler, logger, uncaughtException, isFatalUncaught, onFatalUncaught, onNonFatalUncaught, halt, InternalError, OutOfMemoryError, StackOverflowError, UnknownError, IOError, SuppressForbidden, finally]
---

# 一个启动检查的结果：一个只有一个字符串的记录、成功是唯一的那一个实例、读消息前要断言它是失败；以及一个未捕获异常处理器：是 Error 才致命、五个退出码加一个兜底、用 halt 绕过关闭钩子

## 先讲个场景

节点启动时要做一串「检查」（比如权限、内存、文件描述符）。**每一条检查要么过、要么不过并给一句话。**
节点启动要过一串检查，每一条要么过、要么不过并给一句话。


**另一件**：一个线程抛了一个**没人接的异常**。**若是「错误」（`Error`）、就得让整个进程停下来**——**还得知道「为什么」与「用什么退出码」。**


第二层麻烦是**「一个变成非致命的线程异常怎么办」**：`Exception` 只记一笔、`Error` 才停。

**两者都发生在进程的生命周期两端，一段在启、一段在崩。**

**另一个里判异常致不致命，后面一节逐个讲它的退出码与停机方式。**

**下面分三段来看：结果、接口、处理器。**

**下面按「结果记录」「检查接口」「未捕获异常处理器」三个层次往下讲。**

一句话概括这两个文件：一个讲「检查过不过」，一个讲「异常致不致命」。
## 一句话职责

一句话：一个结果记录与一个接口，外加一个未捕获异常处理器。

`BootstrapCheck` 是接口：一个 `check(BootstrapContext)` 返回 `BootstrapCheckResult`、一个默认 `alwaysEnforce()` 返回 `false`、一个 `referenceDocs()`。`BootstrapCheckResult` 是一个只有一个 `String message` 的记录；成功是那个 `SUCCESS` 单例（`message == null`），失败要消息非空。`ElasticsearchUncaughtExceptionHandler` 实现 `Thread.UncaughtExceptionHandler`：`Throwable` 若 `instanceof Error` 才走致命路、否则只记日志；致命路在 `finally` 里按类型 `halt`。

## 机制是什么

### `BootstrapCheckResult` 只有一个字段

```
public record BootstrapCheckResult(String message) {
    private static final BootstrapCheckResult SUCCESS = new BootstrapCheckResult(null);
```

**一个记录、一个 `String message`**——**而成功就是那个 `null`。** **「成功」是唯一的一个实例（`SUCCESS`），而不是「每次 `new` 一个」**——**于是它可以用 `==` 判。**

### 三个读法与两个构造

| 成员 | 做什么 |
|---|---|
| `success()` | 返回那个 `SUCCESS` 单例 |
| `failure(message)` | `requireNonNull(message)` → 新建一个 |
| `isSuccess()` | `this == SUCCESS`（引用比较） |
| `isFailure()` | `isSuccess() == false` |
| `getMessage()` | 断言失败、返回 `message` |

**「`isSuccess()` 用的是引用比较 `this == SUCCESS`」**——**于是只有那个单例算成功。** **而 `failure(null)` 被 `requireNonNull` 挡住**——**于是「一个消息为空的失败」构造不出来。** **这两条加起来让「成功 ⟺ `message == null`」成为不变量。**

**`getMessage()` 里两条断言**：`assert isFailure(); assert message != null;`——**于是「在成功上读消息」在开着断言时会失败。** **而 `failure()` 的 `requireNonNull` 是运行期检查（不是断言）、总是生效。**

**`isFailure()` 写成 `isSuccess() == false`**——**于是它与 `isSuccess` 互补、不会再判一次。**

<figure class="wiki-viz" data-viz="es-f50-uncaught-handler-halt-codes" data-kind="flow-chart" data-title="未捕获的异常：致命就停、不致命就记"></figure>

<figure class="wiki-viz" data-viz="es-f50-bootstrap-result-shapes" data-kind="matrix-grid" data-title="启动检查的结果：一个单例，一种字符串"></figure>

### 接口上的三个方法

**`check(BootstrapContext context)`**——**每个检查干这个。** **返回那个记录。**
**`alwaysEnforce()`**——**一个 `default` 方法、默认 `false`**——**于是「通常不强制」。**
**`referenceDocs()`**——**返回 `ReferenceDocs`**——**于是每条检查都带一份文档指向。**

### 那个处理器的分叉

```
public void uncaughtException(Thread thread, Throwable t) {
    if (isFatalUncaught(t)) {
        try { onFatalUncaught(thread.getName(), t); }
        finally { ... halt(...) }
    } else { onNonFatalUncaught(thread.getName(), t); }
}
```

**`isFatalUncaught(t)` 就一句 `t instanceof Error`**——**于是「`Throwable` 里是 `Error` 的那种」才致命；`Exception` 不算。**

**致命路**：**先调 `onFatalUncaught`**（打一条 `fatal error in thread [名字], exiting`）→**在 `finally` 里 `halt`。** **那条 `finally` 的注释说：若上面那条通知自己失败了、至少还能用退出码说明是哪类错误。**

**非致命路**：**一条 `uncaught exception in thread [名字]`**、**没有 halt。**

### 那个退出码表

| 类型 | 退出码 |
|---|---|
| `InternalError` | 128 |
| `OutOfMemoryError` | 127 |
| `StackOverflowError` | 126 |
| `UnknownError` | 125 |
| `IOError` | 124 |
| 其它 | 1 |

**「五个专用码加一个兜底」**——**而它们都是 `instanceof` 的链式判断。** **于是「哪个先匹配」取决于 `catch` 式的顺序。** **本页只按代码确认这六个分支存在。**

**注意「顺序」**：**`InternalError` 先判、`OutOfMemoryError` 其次、……`IOError` 最后、再兜底。** **若某个类型是前面某个的子类、会被前面先抓住。** **本页只列这个顺序、不判断继承关系。**

### `halt` 而不 `exit`

```
// we halt to prevent shutdown hooks from running
Runtime.getRuntime().halt(status);
```

**那句注释明说「为了不让关闭钩子运行」。** **于是「停进程」是硬的**——**那五个退出码是留给「外面看」的。**

**`halt` 与 `uncaughtException` 都带 `@SuppressForbidden`**——**于是它们绕过了那个项目的「禁用某方法」的规则（`exit`、`halt` 之类）。** **属性上的 `reason` 写了理由。**


把这两层放在一起看，这一页的主题是**「启动与崩溃时的两种判定」**：检查过不过、异常致不致命。

**那五个专用码都是递减的（128、127、126、125、124），然后兜底 1。**

**那句日志消息是「fatal error in thread [名字], exiting」**——**带方括号的那个线程名**。

**那个 `isSuccess() == false` 的写法与本页别处的 `!` 相反**——**本页按代码原样说。**

**那个 `BootstrapCheck` 接口在 `common.ReferenceDocs` 里引了一个文档枚举**——**于是「文档指向」是类型化的。**

**那个 `BootstrapCheckResult` 是「嵌套在接口里的记录」**——**于是外面写 `BootstrapCheck.BootstrapCheckResult`。**

**那个 `check` 方法收的是 `BootstrapContext`**——**于是「检查要的上下文」是单独的一个类型。**
## 数据结构长什么样

先说结论：「启动检查的结果」只有成功与一句消息两种形态；「未捕获异常处理器」是一个按类型分六档停机的类。

这一页要记的是：一个结果记录（成败靠那个单例），一个三方法的接口，和一个把错误分六档停机的处理器。

结果只有一个字符串，接口三方法，处理器一个类。

两个文件各自都只有一点类型，彼此没有继承的层次，读起来很短。

### 那个记录只有一个组件

**`record BootstrapCheckResult(String message)`**——**一个字符串。** **而 `SUCCESS` 是一个 `private static final` 的常量、`new` 一个 `message` 为 `null` 的它。**

**于是「结果」只有「成功」与「一条消息」两种形态。** **没有任何别的字段（没有代码、没有级别）。**

### 那个 `if/instanceof` 链是「分类」而不是「层级」

**六个分支各对一个异常类型**——**它们不是一层层往下传的（不像 `catch` 有层次）**——**是并列的「若是这个 → 停 128；若是那个 → 停 127」。** **而最后那个 `else` 是「都不是 → 停 1」。**

### 「日志器」与「方法拆开」

**那个类里只有两个日志方法**（`onFatalUncaught` 与 `onNonFatalUncaught`）——**都是 `void`、都用那个 `logger`。** **于是「记日志」与「决定停不停」分开。**

### 一个抽象基类以外的接口

**`BootstrapCheck` 是接口（不是类）**——**于是「一条检查」可以纯函数式地写。** **而 `BootstrapCheckResult` 是嵌在接口里的一个记录**——**于是「结果类型」是接口的一部分。**


### `SUCCESS` 与 `failure` 那两个构造

**`SUCCESS` 是常量（`private static final`）**、**`failure(message)` 是静态工厂**——**于是成功只有一种来源、失败每次新建。**

### 那个 `BootstrapCheck` 接口的三方法

**`check` 是抽象的、`alwaysEnforce` 有默认、`referenceDocs` 是抽象的**——**于是「每条检查必须说明它指向哪份文档」。**

### 那个处理器的两个 `void` 方法

**`onFatalUncaught` 与 `onNonFatalUncaught` 都是 `void`、都只打日志**——**于是「停不停」由外层决定、不在这两个方法里。**

**一个记录、一个接口、一个处理器类。**

**那个处理器只覆盖一个方法 `uncaughtException`。**

**一个字符串组件、一个常量、三个静态工厂与读法。**

**记录支持按值比较（Java 记录默认）。**

**结果有三种操作：判、取消息、以及两个静态工厂。**

**一个记录、三个读法、两个静态工厂。**

**结果就那样，接口就那样。**

**几句话能说完的形状。**

**记录、接口、处理器这三个各自都不超过六十行。**
- **一个结果、一个接口、一个处理器。** 三样都不超过六十行。

## 怎么实现的

### 为什么成功用「唯一实例」

**`this == SUCCESS` 是「是不是那个成功」**——**而不是「`message == null`」的判法。** **于是「一个 `message` 为空的 `failure`」**若**能造出来、那它会不认——**而 `failure()` 的 `requireNonNull` 又挡住了这种构造。** **两条合起来才是「成功」。

### 那个 `getMessage()` 的两条断言

**第一条是「必须在失败上读」；第二条是「那个消息不为空」。** **于是「读消息」这件事对成功实例不合法。** **而「断言」在运行时可能被关掉——**于是它只是「该失败」的语义、不是强制的运行期检查。

### 那个 `alwaysEnforce()`

**它是一个 `default` 方法、返回 `false`**——**于是「通常的检查可以被某种方式放过」。** **本页只从「默认假」这一事实说，不展开「谁来用这个值」。**

### 为什么那个处理器「致命就 halt」

**从方法名与日志可见**：**「致命错误」意味着「这个线程崩了、进程也不该继续」。** **而「非致命」只是记一笔。** **那条 `finally` 让「日志打不出来」也不妨碍停进程。**


**那个处理器是包内可见的（没有 `public`）**——**于是它只在包里。**

**`halt` 那个方法自己也带了 `@SuppressForbidden`**、理由写「intentionally halting」。

**两个日志方法各自构一个字符串再 `logger.error(message, t)`**——**于是那条异常本身也随日志。**

**那个接口没有别的成员**——**于是「一条检查」就这三样：检查本身、是否强制、文档。**

**`ElasticsearchUncaughtExceptionHandler` 实现 `Thread.UncaughtExceptionHandler`**——**于是能被 `Thread.setUncaughtExceptionHandler` 之类接受。**

**那个 `BootstrapCheckResult.isFailure()` 是 `isSuccess() == false`**——**于是它是 `isSuccess` 的反面。**
## 一次操作里数据怎么变

**一次检查成功**：`check(ctx)` 返回 `SUCCESS` → `isSuccess()` 为真（引用相等）→ 调用方放行。**若这时 `getMessage()` 被调、`assert isFailure()` 会失败。**

**一次检查失败**：`failure("memory lock check failed")` → `requireNonNull` 通过 → 得一个新记录 → `isSuccess()` 假 → `getMessage()` 返那条消息。

**一个线程抛了 `OutOfMemoryError`**：`uncaughtException(thread, t)` → `isFatalUncaught` 为真（它是 `Error`）→ `onFatalUncaught` 打「fatal error in thread [name], exiting」→ `finally` 里 `halt(127)`。**关闭钩子不会跑。**

**一个线程抛了 `RuntimeException`**：`isFatalUncaught` 为假 → `onNonFatalUncaught` 打「uncaught exception in thread [name]」→ **进程继续。**


**另一条：一个线程抛了 `StackOverflowError`**——**`instanceof Error` 为真** → 打日志 → `finally` 里 `halt(126)`。

**还有一个线程抛了 `IOException`**——**它不是 `IOError`（`IOException` 是异常、`IOError` 是错误）**——**于是 `isFatalUncaught` 为假、走非致命路、**不 halt**。** **这条区别很容易混。**

**再来一条：一个线程抛了 `InternalError`**——**`isFatalUncaught` 真** → `onFatalUncaught` → `halt(128)` → **关闭钩子不跑。**

**若一个线程抛的是 `AssertionError`**——**它也是 `Error`**——**于是致命，但不在五个专用码里** → 兜底 `halt(1)`。

**再一个是 `UnknownError`**：致命 → `halt(125)`。**而 `IOError`**：致命 → `halt(124)`。**两者都是 `Error`、各走自己那个分支。**

**一个 `ClassCastException`**——**不是 `Error`** → 非致命 → 只记日志。**而 `OutOfMemoryError`** → 127。

**一个检查返回 `success()` 之后，调用方拿到的就是那个单例**——**两次调用 `success()` 拿到的是同一个对象**。**而两次 `failure(...)` 各是一个新对象**——**即便消息一样也不相等（记录默认按字段比、同串会相等）。**

**本页只按 `success()` 返回那个常量说，记录的比较语义交给 Java 规范。**

**再看一条：一个线程抛出的 `Error` 的子类不在那五档里**——**兜底 `halt(1)`**。

**而那个 `finally` 里那段 `if/else if`**——**每个分支调一次 `halt`**——**于是只会停在一个码上。**

**那些 `onFatalUncaught` 与 `onNonFatalUncaught` 两个方法**——**都被拆出来为的是让子类能覆盖**（本页按它们是可覆盖的实例方法说）。

**那个 `getMessage()` 的两条断言**——**在 `-ea` 下会抛 `AssertionError`**——**于是「在成功上读消息」不是静默的。**

**一个 `BootstrapCheckResult` 被序列化？**——**记录可序列化与否取决于组件**——**本页不展开。**

**一条「检查」被跑完**：**它的 `check(ctx)` 里拿到 `BootstrapContext`、返回一个 `BootstrapCheckResult`**——**于是「过不过」就由那个返回值说。**

**再一条：`onFatalUncaught` 与 `onNonFatalUncaught` 被覆盖之后**——**本页的默认实现只管打日志**。

**还有一条：`halt` 被调用时 status 是零以外的**——**于是外面能按那个数字认出是哪类错误。**
## 关键取舍

- **成功是一个单例。** 能用 `==` 判、省一个判空；代价是「两个 `message` 都为空的不同实例」不认成功。
- **失败要 `requireNonNull`。** 挡住「消息为空的失败」；代价是调用方必须给一句非空话。
- **`getMessage` 里两条断言。** 语义清楚；代价是运行时断言可能被关。
- **`isFailure` 写成 `isSuccess() == false`。** 互补、不另判；代价是只多一层调用。
- **检查是接口、`alwaysEnforce` 默认假。** 大多数不强制；代价是「强制的那些要点名」。
- **`check` 返回一个记录而不是抛异常。** 能统一收集；代价是调用方要逐个看 `isSuccess`。
- **致命判断就是 `instanceof Error`。** 一条规则；代价是「Error 就致命」不可细调。
- **用 `finally` 保证 halt。** 日志失败也停；代价是那一步永远会执行。
- **五个专用退出码加兜底。** 外面能认出是哪类错；代价是顺序与继承关系要留意。
- **`halt` 而不是 `exit`。** 绕过关闭钩子；代价是别的东西不能借钩子收尾。


十条取舍的共同背景是**这两处都属于「出错时怎么收场」的代码**。

**`onFatalUncaught` 与 `onNonFatalUncaught` 是两个 `protected` 级别？** 本页只按它们是包内可见的实例方法说。

**它没有单独的「错误码」字段**——**于是失败只有一句话、没有类别。**
## 边界与常见误解

- **`isSuccess()` 是引用比较。** 只有那个单例算成功。
- **`getMessage()` 读前要断言是失败。** 成功上读会炸（断言开着时）。
- **`isFatalUncaught` 就是 `instanceof Error`。** `Exception` 不致命。
- **致命路在 `finally` 里 halt。** 日志失败也停。
- **退出码五档：128/127/126/125/124，兜底 1。** 按 `instanceof` 链顺序。
- **用 `halt`、不是 `exit`。** 关闭钩子不会跑。
- **两个方法都带 `@SuppressForbidden`。** 属性上写了理由。
- **`alwaysEnforce` 默认 `false`。** 通常不强制。

- **`IOException` 不是 `IOError`。** 前者不致命。
- **`StackOverflowError` 退出码 126。** 是 Error。
- **`AssertionError` 也是 Error。** 致命、但走兜底 1。
- **`InternalError` 给 128。** 专用码里最大的那个。
- **`ClassCastException` 不致命。** 它是异常。
- **`UnknownError` 与 `IOError` 各自一个码。** 125 与 124。
- **两次 `success()` 是同一个对象。** 两次 `failure` 不同对象。
- **记录的相等按字段比。** 同消息的失败可能相等。
- **不在五档里的 Error 走兜底 1。**
- **`finally` 里只会调一次 `halt`。** 五个 `else if` 互斥。
- **开着断言时，成功上读消息会抛 AssertionError。**
- **两个日志方法是可覆盖的实例方法。** 能被子类改。
- **本页不展开记录的序列化。** 只看它的组件。
- **检查「过不过」由那个返回值说。** 就是 `isSuccess`。
- **`halt` 的退出码外面看得到。** 用来认错。
- **被覆盖的两个日志方法由子类定。** 默认只打日志。
- **这些东西都是「小类型 + 小方法」。** 各自不到六十行。

## 源码落点

- [`BootstrapCheckResult` 那个记录与 `SUCCESS` 单例](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java#L19-L26)：`record BootstrapCheckResult(String message)`、`SUCCESS = new BootstrapCheckResult(null)`、`success()`。
- [`failure()` 的 `requireNonNull` 与 `isSuccess()` 的引用比较](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java#L26-L36)：`Objects.requireNonNull(message)`、`this == SUCCESS`、`isSuccess() == false`。
- [`getMessage()` 的两条断言](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java#L36-L41)：`assert isFailure(); assert message != null;`。
- [接口的三个方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java#L45-L58)：`check(BootstrapContext)`、`default boolean alwaysEnforce() { return false; }`、`referenceDocs()`。
- [`uncaughtException` 的分叉与 `finally`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/ElasticsearchUncaughtExceptionHandler.java#L20-L42)：`if (isFatalUncaught(t))`、`try { onFatalUncaught(...) } finally { ... halt(...) }`、`else { onNonFatalUncaught(...) }`。
- [那五个退出码与兜底 1](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/ElasticsearchUncaughtExceptionHandler.java#L27-L40)：`InternalError → 128`、`OutOfMemoryError → 127`、`StackOverflowError → 126`、`UnknownError → 125`、`IOError → 124`、`else → 1`。
- [`isFatalUncaught` 就一句 `instanceof Error`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/ElasticsearchUncaughtExceptionHandler.java#L45-L47)：`static boolean isFatalUncaught(Throwable e) { return e instanceof Error; }`。
- [两个日志方法与 `halt`（含注释）](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/bootstrap/ElasticsearchUncaughtExceptionHandler.java#L49-L62)：`fatal error in thread [...]`、`uncaught exception in thread [...]`、`// we halt to prevent shutdown hooks from running`、`Runtime.getRuntime().halt(status);`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/bootstrap/BootstrapCheck.java` 与 `ElasticsearchUncaughtExceptionHandler.java`，本页所有符号的出处。
- [`Runtime.halt` 参考](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/lang/Runtime.html)：本页只用它确认「`halt` 不运行关闭钩子」这条语义。

## 与主核 / AI 的关系

这一页讲两件「启动与崩溃」的事：一条启动检查的结果类型（成功是一个唯一实例、读消息前要断言是失败），以及一个未捕获异常处理器（是 `Error` 才致命、按类型给五个退出码、用 `halt` 绕过关闭钩子）。需要记住的三条边界是——`isSuccess()` 是引用比较、`isFatalUncaught` 就是 `instanceof Error`（`Exception` 不致命）、以及 `halt` 不跑关闭钩子。把最后一条当成 `exit`，会在别的组件指望钩子收尾时发现什么都没执行。
