---
project: usearch
feature: sanitizer-abi-four-branches
title: "给自家锁与扁平容器接上消毒器的 ABI：三套实现共用一个签名，线程侧只注解不创建，地址侧把容量余量重新投毒"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/sanitizers.hpp
    symbols: [compiled_with_thread_sanitizer_k, compiled_with_address_sanitizer_k, annotate_lock_started, annotate_lock_acquired, annotate_try_lock_started, annotate_try_lock_acquired, annotate_try_lock_refused, annotate_unlock_started, annotate_unlock_finished, annotate_lock_shared_started, annotate_lock_shared_acquired, annotate_acquire, annotate_release, assert_no_locks_held, annotate_container]
---

# 给自家锁与扁平容器接上消毒器的 ABI：三套实现共用一个签名，线程侧只注解不创建，地址侧把容量余量重新投毒

## 先讲个场景

这个仓的并发原语是**自己写的**（不是 `std::mutex`）。于是线程消毒器（TSan）看不见它们——它只知道标准库的锁。结果是：两个线程真的发生了竞争，TSan 也不报，因为没有任何被它认识的同步原语参与。

同一套代码里还有一个自己管理的扁平容器：一块内存、一个已用前缀、一段容量余量。地址消毒器（ASan）能把「越出分配范围」抓住，但**「越出已用前缀、还在分配范围之内」这类容器溢出它抓不住**——那在法律地址范围内。

这两个问题都不能靠改锁或改容器来解决。解法是在锁与容器里**插入几行注解调用**，让消毒器知道发生了什么。而这几行注解必须在四种构建配置下都能编译：只有 TSan、只有 ASan、两者都没有、以及（理论上）两者都有。


第三层麻烦在**容器注解的顺序契约**。ASan 的容器注解不是「告诉我现在用了多少」，而是一组有先后要求的操作：在容量余量上构造对象前必须先解除投毒、在销毁对象前必须先投毒、在把内存归还分配器前必须恢复完整可寻址。**顺序错一步，报告就会指向错误的地方**，或者干脆静默。
## 一句话职责

`sanitizers.hpp` 把十四个注解函数在四种配置下各定义一次，**签名完全一致**：TSan 配置下转发到 `sanitizer/tsan_interface.h`，ASan 配置下只有容器注解转发到 `common_interface_defs.h`、其余为空，都不开时全部为空。另有两个 `inline constexpr bool _k` 常量告知当前配置。

## 机制是什么

### 两种探测宏必须分两层写

```
#if defined(__SANITIZE_THREAD__)
#define USEARCH_SANITIZE_THREAD 1
#elif defined(__has_feature)
#if __has_feature(thread_sanitizer)
#define USEARCH_SANITIZE_THREAD 1
#endif
#endif
```

GCC 直接定义 `__SANITIZE_THREAD__` / `__SANITIZE_ADDRESS__`；Clang 则用 `__has_feature`。于是探测必须写两种形式。

**而 `__has_feature` 那一支必须嵌套成两层 `#if`**。注释把原因写得很具体：**「GCC 13 没有 `__has_feature`，而写成一行 `defined(__has_feature) && __has_feature(...)` 在那里是硬编译错误——右操作数照样会被解析，尽管 `&&` 本身会短路。」**

这是一条预处理器的与运行期短路**行为不同**的事实：`&&` 在 `#if` 里不短路求值，未定义宏的 `__has_feature(...)` 会被当成语法错误。嵌套三层 `#if` 是唯一安全写法。

最后无论走哪条，都归一成 `0` 或 `1`：

```
#if !defined(USEARCH_SANITIZE_THREAD)
#define USEARCH_SANITIZE_THREAD 0
#endif
```

于是下面的分支只需要判真假，不必再关心是哪种编译器。

<figure class="wiki-viz" data-viz="usearch-f89-sanitizer-four-branches" data-kind="flow-chart" data-title="三套实现同一组签名"></figure>

### 线程侧：只注解，不创建

TSan 的锁注解 ABI 有「创建/销毁」这一对（`__tsan_mutex_create` / `__tsan_mutex_destroy`），但这份实现**刻意不用**。注释给了两条理由：

- **「一个未宣告的锁在 `pre_lock` 时把它的标志传进去就够了」**——也就是说 `pre_lock` 的第二个参数（flags）已经足够描述这把锁的性质，不需要预先注册；
- **「跳过创建能让锁类型在所有配置下保持平凡可析构（trivially destructible）」**——若加了 create/destroy，锁就得有真正的析构逻辑，而这会改变锁类型的所有权性质。

第二条是真正的动机：**平凡可析构的锁可以按值存进任何容器、可以随对象一起消失而不需要专门清理**。为了诊断能力而牺牲这条性质不值得。

每个动作被拆成**开括号 + 关括号**两半：

| 动作 | 开 | 关 |
|---|---|---|
| 阻塞加锁 | `annotate_lock_started` → `pre_lock(addr, 0)` | `annotate_lock_acquired` → `post_lock(addr, 0, 0)` |
| 试加锁 | `annotate_try_lock_started` → `pre_lock(addr, TRY_LOCK)` | `annotate_try_lock_acquired` 或 `annotate_try_lock_refused` |
| 解锁 | `annotate_unlock_started` → `pre_unlock(addr, 0)` | `annotate_unlock_finished` → `post_unlock(addr, 0)` |
| 共享加锁 | `annotate_lock_shared_started` → `pre_lock(addr, READ_LOCK)` | `annotate_lock_shared_acquired` |
| 共享解锁 | `annotate_unlock_shared_started` → `pre_unlock(addr, READ_LOCK)` | `annotate_unlock_shared_finished` |

**试加锁有两条「关」**，分别对应成功与拒绝：拒绝时 flags 多一个 `__tsan_mutex_try_lock_failed`。这条区分让 TSan 知道「这次没拿到锁」，于是不会以为这个线程持有它。

注释特别强调**「括号内的原子操作会被 TSan 忽略」**——这正是开头那个问题的来源，也是下一段要处理的事。

### `annotate_acquire` / `annotate_release`：把被遮掉的那条边补回来

括号内的原子被忽略，于是**「无锁探针读到某个值、与解锁的释放写构成 happens-before」这条边会静默消失**。注释说得很直接：「一个把裸 acquire 读与解锁的 release 配成对的 happens-before 边——也就是那套可认证探针的全部机制——会静默消失」。

补救办法是 `__tsan_acquire` / `__tsan_release` 这一对原始注解。用法有严格顺序要求：**`annotate_release` 必须在解锁括号打开之前调用，绝不能在括号之内**。因为在括号内调用会被忽略——这正是要绕过的东西。

这条顺序约束的措辞（「Call @c annotate_release before an unlock bracket opens, never inside one.」）是整份文件里最需要记住的一条。


把这四层放在一起看，这份头文件的形状就清楚了：**它是一份 ABI 转译表**——把本仓自定义的十个锁动作与一个容器动作，翻译成两种消毒器各自认识的调用。而「四种配置」只是这张表的四份实现。
## 数据结构长什么样

### 三种配置下各有多少个空函数

| 配置 | 非空函数 | 空函数 | 容器注解 |
|---|---|---|---|
| 仅 TSan | 15（全部锁注解 + acquire/release + 断言） | 1（`annotate_container`） | **必须为空** |
| 仅 ASan | 1（`annotate_container`） | 14（其余全部） | 转发到 ASan |
| 都没有 | 0 | 15 | 为空 |

**TSan 分支里 `annotate_container` 必须留空**，理由写在注释里：**「`libtsan` 不导出这个动词」**——若在 TSan 配置下调用它，链接会失败。而两种消毒器**不能同时开**（注释：「两个编译器都拒绝组合这两个消毒器」），所以不需要处理「两者都有」的情形。

地址侧的 `annotate_container` 有一句前置判断：`if (storage_begin == storage_end) return;`——**零容量分配直接跳过**，因为 ASan 的注解函数对空区间没有意义，且某些实现会因此报错。

它的注释把契约写全了：「`storage_begin` 与 `storage_end` 张成一个自有分配，已用前缀在 `old_used_end` 结束并移到 `new_used_end`。在余量上构造之前要先解除投毒，在投毒之前要先析构，在内存归还分配器之前要恢复完整可寻址。」

<figure class="wiki-viz" data-viz="usearch-f89-container-poison-window" data-kind="matrix-grid" data-title="投毒窗口的三条顺序"></figure>


### 两个常量只用来分流断言或日志

`compiled_with_thread_sanitizer_k` 与 `compiled_with_address_sanitizer_k` 是 `inline constexpr bool`。它们的存在是为了让上层代码能写 `if constexpr` 分支——比如「在 TSan 构建里额外跑一次 `assert_no_locks_held`」。

这两个常量在三种配置下的取值是 `(true, false)`、`(false, true)`、`(false, false)`——**没有 `(true, true)` 这个组合**，因为两种消毒器不能同时开。于是「都开着」这一格是空的，而代码里也无需为此写分支。

注意它们与预处理宏并存：宏在头文件内部用于选实现，常量对外用于写 `if constexpr`。**同一份信息有两种形态，供两种用法。**

### 十四个签名没有返回值

所有注解函数都返回 `void` 并标 `noexcept`。**没有返回值是必要的**：注解的语义是「告诉工具一件事」，没有任何结果可以让调用方分支。

`noexcept` 也是必要的：这些调用出现在锁与容器的热路径上，若它们可能抛出，调用方就得处理异常——而锁的实现通常本身不抛。**把 `noexcept` 写进签名，等于向调用方保证「这几行不会改变异常行为」**，于是插入注解不影响原有的异常安全分析。

空实现的参数全部省略名字（`inline void annotate_lock_started(void*) noexcept {}`）——**省掉参数名避免了「未使用参数」警告**，在 `-Wunused-parameter` 加 `-Werror` 的构建里这是必须的。

还有一处细节：三个分支里**函数定义的顺序与名字完全一致**。这让人能按行号横向对比三份实现——TSan 分支的第 66 行与 ASan 分支的某个空函数、以及末分支的对应空函数，一眼就能看出哪个动作在哪套配置里是实的。**顺序一致不是排版习惯，而是可对比性。**
## 怎么实现的

### 调用点不必写任何条件

这是这份垫片最重要的效果。锁的实现里可以无条件写：

```
annotate_lock_started(this);
... 原子操作 ...
annotate_lock_acquired(this);
```

在三种配置下都能编译，在两种「不开消毒器」的配置下这些调用是空函数、**可以被编译器完全内联掉，运行时零成本**。

对比另一种做法：在每个调用点写 `#if USEARCH_SANITIZE_THREAD` 把注解包起来。那样会有三个后果：**锁的实现文件被预处理条件切得支离破碎**、新增一个注解要改所有调用点、以及**忘记加条件的调用在无消毒器构建里编译失败**（因为函数不存在）。

**「用空函数代替条件编译」是这类垫片的标准价值**，它的代价是所有调用点在语义上被「污染」——读锁的实现时要记得那几行是诊断用的。

### `annotate_lock_started` 的注释比实现长

`annotate_lock_started` 的实现是一行 `__tsan_mutex_pre_lock(mutex_address, 0u)`，而它的注释是一整句：「Opens the bracket of a blocking @c lock; the verb's own atomics are ignored until the matching @c annotate_lock_acquired.」

**这条注释是「调用方应当把注解放在哪里」的说明，不是实现说明。** 它告诉写锁的人：这对注解要**夹住**原子操作，而不是放在前后无所谓。

同样的情形出现在 `annotate_try_lock_*` 三兄弟上：注释明说「the flags must match this opening」——**开括号时传的 flags 与关括号时必须一致**，否则 TSan 会认为这是一对不匹配的注解。这条约束在代码里没有任何检查。

## 一次操作里数据怎么变

设一次阻塞加锁。线程调用 `annotate_lock_started(addr)`：TSan 收到 `pre_lock(addr, 0)`，记下「这个线程即将尝试这把锁」。接着锁自己的原子操作执行——**这些被 TSan 忽略**。然后 `annotate_lock_acquired(addr)`：`post_lock(addr, 0, 0)`，TSan 记下「这个线程持有它」。

期间若有别的线程同时进入，TSan 在 `pre_lock` 处就能看到同一地址的冲突，**竞态报告里会指名这把锁**，而不是「未知同步原语」。这就是幂等加注解的全部收益。

再看一次试加锁失败：`annotate_try_lock_started(addr)` 传 `TRY_LOCK`，原子操作返回 false，于是调 `annotate_try_lock_refused(addr)` 传 `TRY_LOCK | TRY_LOCK_FAILED`。**TSan 据此知道「这次没拿到」**，因此不认为该线程持有锁；若漏掉这条而走了 `acquired` 分支，TSan 会以为这把锁被两个线程同时持有，产生假阳性。

再看无锁探针：线程 A 用 `acquire` 读到一个值，随后发现某个线程 B 解锁了。若没有 `annotate_release` / `annotate_acquire`，**TSan 看不到「A 看到了 B 写的值」这条边**，于是 A 之后读到的数据可能被误报为与 B 的写入数据竞争。补救方法是在 B 解锁**之前**调 `annotate_release(addr)`、在 A 的探针**旁边**调 `annotate_acquire(addr)`。

最后看 ASan 侧：容器的一次 `push` 把已用前缀从 `old_end` 推到 `new_end`。调用 `annotate_container(begin, end, old_end, new_end)` 后，**`new_end` 到 `end` 这段被重新投毒**——于是任何越过 `new_end` 的读都会报成「容器溢出」，而不是「读到了仍属本分配的内存」。若把这段余量归还分配器之前忘了「恢复完整可寻址」，ASan 会在释放时报告一块仍被投毒的内存。


第六个场景是「`assert_no_locks_held` 的调用时机」：它报的是「调用线程仍持有任何被注解的锁」。注释说它服务于「并发套件的情景尾部检查」——**每个测试场景结束时调一次，确保没有测试把锁带出去**。

这条断言只在 TSan 构建下才有实体；其余配置下它是空函数，于是同一行调用在常规构建里不存在。**「测试代码写了检查、但检查只在特定构建生效」是这个仓有意接受的一处不对称**：CI 里会跑消毒器构建，所以检查并不缺席。
## 关键取舍

- **三套空/实现在同一组签名下。** 调用点零条件；代价是读实现时要记得某些调用是诊断用的。
- **探测宏写成嵌套三层 `#if`。** 兼容没有 `__has_feature` 的编译器；代价是多两层缩进。
- **线程侧不创建/销毁锁。** 锁类型保持平凡可析构；代价是每把锁在 `pre_lock` 里靠 flags 自我介绍。
- **TSan 分支里容器注解必须是空函数。** 否则链接失败（`libtsan` 不导出）；代价是两种消毒器不能同时用。
- **`annotate_acquire`/`release` 提供原始边。** 补回被括号遮掉的 happens-before；代价是调用位置有严格顺序（必须在括号外）。
- **零容量分配直接跳过容器注解。** 避免对空区间注解；代价是调用方要保证其余情形参数正确。

## 边界与常见误解

- **`#if` 里的 `&&` 不短路。** 未定义宏的 `__has_feature(...)` 会被当语法错误，必须嵌套。
- **括号内的原子对 TSan 不可见。** 这正是需要 `annotate_acquire`/`release` 的原因。
- **`annotate_release` 必须在解锁括号打开之前调。** 在括号内调会被忽略。
- **试加锁的两条「关」必须与开括号的 flags 匹配。** 代码不做检查。
- **TSan 分支的容器注解是空的，因为 `libtsan` 不导出它。** 不是遗漏。
- **两种消毒器不能同时开。** 两个编译器都拒绝组合。
- **容器注解是有顺序契约的。** 构造前解投毒、析构前投毒、归还前恢复。

- **两个常量不存在「都为真」的组合。** 因为两种消毒器不能同时开。
- **`assert_no_locks_held` 在非 TSan 构建里是空函数。** 这行检查只在消毒器构建生效。
- **所有注解都是 `void` 且 `noexcept`。** 它们不改变异常行为，也不返回值。
- **三个分支的函数顺序完全一致。** 便于横向对比哪套配置里哪个动作是实的。
- **空实现省掉参数名。** 在 `-Wunused-parameter` 加 `-Werror` 的构建里这是必须的。
- **`annotate_lock_started` 必须与 `annotate_lock_acquired` 成对。** 只开不关会让 TSan 以为这次加锁从未完成。
- **共享侧的 flag 与独占侧不同。** 读锁用 `READ_LOCK`，混淆两者会让 TSan 把读读冲突当写写冲突报。
## 源码落点

- [两种探测宏的嵌套写法](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L28-L53)：`__SANITIZE_THREAD__` 与 `__has_feature(thread_sanitizer)` 两条路径，以及「`&&` 右操作数照样被解析」那条注释。
- [归一成 0 或 1](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L44-L54)：两个 `#if !defined(...)` 的兜底定义。
- [线程分支的开头](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L61-L66)：`compiled_with_thread_sanitizer_k = true` 与 `annotate_lock_started` 的一次 `pre_lock`。
- [试加锁的三兄弟](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L73-L87)：`annotate_try_lock_started` 的 `TRY_LOCK`、`acquired` 与 `refused` 的差异（后者多一个 `TRY_LOCK_FAILED`）。
- [解锁与共享侧](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L89-L113)：`annotate_unlock_started` 的注释「release 发生在开括号处」与四对共享侧注解的 `READ_LOCK` flag。
- [补回被遮挡的边](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L115-L126)：`annotate_acquire` / `annotate_release` 两行与「never inside one」的顺序约束。
- [断言与 TSan 侧的容器空函数](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L128-L132)：`assert_no_locks_held` 与「`libtsan` 不导出这个动词」。
- [ASan 侧的容器注解](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L148-L157)：`if (storage_begin == storage_end) return;` 与 `__sanitizer_annotate_contiguous_container` 四个参数。
- [都不开时的十五个空函数](/D:/opensource-repos/vector/usearch/include/usearch/utilities/sanitizers.hpp#L159-L179)：全部 `noexcept` 空体与两个 `false` 常量。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/utilities/sanitizers.hpp`，本页所有符号的出处。
- [ThreadSanitizer 的互斥量注解接口](https://github.com/llvm/llvm-project/blob/main/compiler-rt/include/sanitizer/tsan_interface.h)：本页只用它确认「`__tsan_mutex_pre_lock` / `post_lock` / `acquire` / `release` 这组函数与 flags 常量存在」这条事实。

## 与主核 / AI 的关系

这是「用空函数垫片把诊断设施接进自家原语」的一个具体做法：四种构建配置共用一套签名、调用点无条件编译、无消毒器时零成本。需要记住的三条边界是——括号内的原子对 TSan 不可见因此需要显式的 acquire/release、`annotate_release` 必须放在解锁括号之外、以及 TSan 分支的容器注解必须为空因为库不导出它。把第一条忽略，会在自家锁上做出一条「看起来有注解、实际仍漏报」的诊断链。
