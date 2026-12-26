---
project: manticoresearch
feature: task-flush-binlog-and-malloc-trim
title: "两个「排下自己」的周期任务：刷 binlog 的那个由 NextFlushTimestamp 给下次时间、排之前先问是否被打断、做完再递归排自己；malloc_trim 那个用固定周期、记一个上次时间戳、无 malloc_trim 的平台上是空实现"
page_type: feature
schema_version: 2
refs:
  - path: src/taskflushbinlog.cpp
    symbols: [ScheduleFlushBinlogNext, TaskManager, RegisterGlobal, ScheduleJob, sphInterrupted, Binlog, NextFlushTimestamp, Flush, IsFlushEnabled, PublishSystemInfo, StartRtBinlogFlushing]
  - path: src/taskmalloctrim.cpp
    symbols: [PerformMallocTrim, ScheduleMallocTrim, malloc_trim, TaskManager, RegisterGlobal, ScheduleJob, sphMicroTimer, DEFAULT_MALLOC_TRIM_PERIOD, HAVE_MALLOC_TRIM, iPad]
  - path: src/taskmalloctrim.h
    symbols: [DEFAULT_MALLOC_TRIM_PERIOD, ScheduleMallocTrim, PerformMallocTrim]
---

# 两个「排下自己」的周期任务：刷 binlog 的那个由 NextFlushTimestamp 给下次时间、排之前先问是否被打断、做完再递归排自己；malloc_trim 那个用固定周期、记一个上次时间戳、无 malloc_trim 的平台上是空实现

## 先讲个场景

后台要做些**周期性的事**：**把 RT 的 binlog 定期刷到盘上**；**定期让内存分配器把空闲的还回去**（`malloc_trim`）。**这两件都不是「有人请求才做」**——**它们自己按时间醒。**


第二层麻烦是**「谁来排下一次」**：不能靠人、得靠任务自己。

**两件事各看一小段。**

**一句话：两件后台的周期活。**


后台有些活是周期性的，没有人请求也会按时间自己醒。


这两件事在同一个进程里各排各的，互不干扰。


下面先看它们各自带着哪些状态，再看一次到点时发生什么。


一句话：一个按时间点、一个按固定周期，两个都在做完后重排自己。


这样就不必靠外部定时器一遍遍去催，任务到点后会自己续上。


两种活的性质各不相同，但都靠同一种方式续排，这点上是一样的做法。


这两种活都在后台跑，下面各看一小段代码即可。

**下面分两段看。**
## 一句话职责

`StartRtBinlogFlushing` 是一个启动函数：若 `Binlog::IsFlushEnabled()` 为假就返回；否则调私有的 `ScheduleFlushBinlogNext`。`ScheduleFlushBinlogNext` 注册一个全局任务、若 `sphInterrupted()` 就返回、否则 `TaskManager::ScheduleJob(任务号, Binlog::NextFlushTimestamp(), 回调)`——**回调里发一条系统信息、调 `Binlog::Flush()`、再递归调自己。** `ScheduleMallocTrim` 同理、但时间点是「上次 + 固定周期」、且整个文件被 `#if HAVE_MALLOC_TRIM` 包着、没有时给空实现。

## 机制是什么

### 刷 binlog 的那条链

```
static void ScheduleFlushBinlogNext () {
    static int iFlushBinlogTask = TaskManager::RegisterGlobal ( "Flush binlog", 1 );
    if ( sphInterrupted () ) return;
    TaskManager::ScheduleJob ( iFlushBinlogTask, Binlog::NextFlushTimestamp (), [ ]
    {
        auto pDesc = PublishSystemInfo ( "FLUSH RT BINLOG" );
        Binlog::Flush();
        ScheduleFlushBinlogNext();
    } );
}
```

**四步**：**登记一个全局任务**（函数里那个 `static` 变量、只在第一次初始化）、**打断检查**、**排下一个时间点**、**在回调里做三次事（发消息、刷、递归排）。**

**「`static int iFlushBinlogTask = TaskManager::RegisterGlobal("Flush binlog", 1)`」**——**在函数第一次跑时登记、之后复用那个号。** **于是**反复调用 `ScheduleFlushBinlogNext` 拿的是同一个任务。

**「`sphInterrupted()`」**——**一句「是否被打断」**——**是就直接 `return`、不再排。** **于是关机时这条链会自然断。**

**「`Binlog::NextFlushTimestamp()`」**——**下次该刷的时刻由 `Binlog` 自己算。** **于是「什么时候刷」不是这个文件定的、是 `Binlog` 定的。**

**回调里**：
- `PublishSystemInfo("FLUSH RT BINLOG")`——**发一条系统信息**（那条 `pDesc` 存在一会、作用域来管它的命）。
- `Binlog::Flush()`——**真正刷。**
- `ScheduleFlushBinlogNext()`——**再排下一次。** **于是**这条链是「做完再排自己」。

### 那个启动函数

```
void StartRtBinlogFlushing () {
    if ( !Binlog::IsFlushEnabled() ) return;
    ScheduleFlushBinlogNext ();
}
```

**先问「有没有开这个刷」**——**没开就直接返回**；**开了才排第一次。** **于是「启动」只做一次、后面靠递归自续。**

### 那个 `malloc_trim` 的任务

```
void ScheduleMallocTrim () {
    static int iMallocTrimTask = TaskManager::RegisterGlobal ( "malloc_trim(0) periodically", 1 );
    static int64_t iLastMallocTrimTimestamp = sphMicroTimer();
    TaskManager::ScheduleJob ( iMallocTrimTask, iLastMallocTrimTimestamp + DEFAULT_MALLOC_TRIM_PERIOD, [ ]
    {
        PerformMallocTrim ( 0 );
        iLastMallocTrimTimestamp = sphMicroTimer();
        ScheduleMallocTrim ();
    } );
}
```

**两个静态**：**任务号、上次的时间戳。** **排的时间点是「上次 + 固定周期」。** **回调里**：**做一次 trim(0)、把上次时间戳更新成现在、再排自己。**

**「`DEFAULT_MALLOC_TRIM_PERIOD = 30*60*1000000ll`」**（在 `taskmalloctrim.h`）——**三十分钟的微秒数**——**于是「每三十分钟一次」。** **那个时间戳由 `sphMicroTimer()` 给（微秒级的计时）。**

**「`PerformMallocTrim(0)`」**——**调 `malloc_trim(0)`**——**`0` 那个参数就是「要还多少」。** **于是把空闲内存尽量还回去。**

### 那个条件编译

```
#if HAVE_MALLOC_TRIM
    ... <malloc.h> ... TaskManager ...
#else
    int PerformMallocTrim ( size_t ) { return 0; };
    void ScheduleMallocTrim () {};
#endif
```

**没有 `malloc_trim` 的平台**——**两个函数给「什么都不做」的空实现**；**`PerformMallocTrim` 返 `0`。** **于是**调用方不需要写 `#if`。

<figure class="wiki-viz" data-viz="manticore-f35-flush-binlog-self-reschedule" data-kind="flow-chart" data-title="一个把自己再排一遍的定时任务"></figure>

<figure class="wiki-viz" data-viz="manticore-f35-malloc-trim-period" data-kind="matrix-grid" data-title="malloc_trim：固定周期加上次时刻，没有就空转"></figure>

### `start` 与 `schedule` 的调用关系

**`StartRtBinlogFlushing` 对外**；**`ScheduleFlushBinlogNext` 是文件内的 `static`（私有）**——**于是**只有第一次从外面进、之后靠回调里的递归。 **`ScheduleMallocTrim` 是公开的（头文件里有声明）**——**于是「谁来起第一次」由调用方。**


把这两层放在一起看，这一页的主题是**「两个自我续上的周期任务」**。

**那个 `Binlog::IsFlushEnabled()` 决定「启不启用」**——**于是可配置。**

**那个 `IsFlushEnabled` 是个查询**——**于是「开没开」由它回。**

**那个 `HAVE_MALLOC_TRIM` 是构建时宏**——**于是同一份代码在两种平台上编出两样。**

**那个 `TaskManager` 是任务管理器**——**于是「登记」与「排」都是它的方法。**

**那个 `Binlog` 是一个命名空间/类**——**于是它的方法在别处。**

**那个 `NextFlushTimestamp` 是「下一次刷的时刻」**——**于是不是「间隔」。**

**那个 `ScheduleJob` 收一个时间点、不收回调之外的东西**——**于是「到点」这个语义由它保证。**
## 数据结构长什么样

### 两个任务各两个 `static`

**刷 binlog：**`static int iFlushBinlogTask`（任务号）；**没有记时间戳。**
**trim：**`static int iMallocTrimTask` 与 `static int64_t iLastMallocTrimTimestamp`。

**于是**一个「由对象算下次时间」、一个「用固定周期加上次时间戳」。

### 那个 `TaskManager::RegisterGlobal(名字, 1)` 的第二个参数

**是 `1`**——**本页只按「传了个 1」说、不推断它是什么。** **两个任务都传 `1`。**

### 那个 `DEFAULT_MALLOC_TRIM_PERIOD` 的位置

**在 `taskmalloctrim.h`**——**一个 `constexpr int64_t`**——**于是「周期」是个编译期常量、不能在运行时调。**

### 那个 lambda

**回调都是一个 lambda**——**无参**——**被 `ScheduleJob` 接走。** **而它调的函数来自别的模块（`Binlog`、`TaskManager`）。**


### 那个「任务号」是什么

**`TaskManager::RegisterGlobal` 返回一个 `int`**——**于是那个号是一个整数。** **两个函数各自存一份。**

### `sphMicroTimer()` 的返回值是 `int64_t`

**按它在 `taskmalloctrim.cpp` 里的用法**：**赋给 `int64_t` 的 `iLastMallocTrimTimestamp`。** **于是时间戳是 64 位整数。**

### 那个 lambda 的捕获

**它捕获的是函数内的静态变量（按名）**——**于是在 lambda 里能读到、能改。** **于是「更新上次时间戳」才生效。**

**两个静态、一个 lambda、一个时间点。**

**一个任务号、一个时间戳、一段回调。**

**静态、引用、临时依次。**

**一个任务号。**

**一个时间戳。**

**两个文件各两点状态。**

**一个 lambda 一段。**

**一段代码里定义了两个函数、两个静态变量。**

**一个宏条件。**

**它没有结构体，只有函数与静态。**

**两段代码都在同一个源文件里。**

**任务号是 `int`、时间戳 `int64_t`。**


这两个文件加起来的形状很简单：一个任务号、一个时间戳、一段回调。


一个任务由「号码」标识，一个由「上次时刻」加固定周期决定下次。


那个回调是一段无参数的 lambda，只用到它所在函数里的静态变量。


那个静态任务号和静态时间戳，都放在函数体内、不在类里。


除了这两样，那个时间点是个马上要交给任务管理器的值，不是自己存着。


没有自定义结构体，也没有队列或容器，状态全在两个函数体内。


两个任务的状态就是这些，没有什么隐藏的数据结构或额外的容器。


读完这一段，再看下面一次到点时发生的那几步就明白了。


那单元里没有任何一个成员变量，也没有派生任何类型，只有自由函数。


所以这里要复习的就是那几个名字：任务号、时间戳、周期常量与回调。

**周期是 `constexpr int64_t`。**
## 怎么实现的

### 为什么「做完再排自己」而不是「先排再做完」

**若先排下一次、再去做那一摊、**且**那一摊自己出错**——**下次已经排上了、会继续。** **而「先做、做完再排」的话、**那一摊若崩了/返回了不调那个「排自己」**——**链就断了。** **本页只按代码的「最后一行才是重排」说这个顺序。

### 为什么 `sphInterrupted` 要在排之前问

**被打断时不要新排。** **若先排再看，就多了一次「会跑的」。**** **于是「先问再排」。

### 为什么 trim 用「上次 + 周期」而不是「现在 + 周期」

**若用 `sphMicroTimer() + 周期`，每一次「现在」都不同**——**链会漂。** **用「上次 + 周期」保持稳定的间隔。** **而那个「上次」会在回调里更新成现在。**

### 为什么 `#if` 的 else 给空

**没有 `malloc_trim` 时这个功能不存在**——**于是给「什么都不做」。** **那条 `HAVE_MALLOC_TRIM` 是构建时定的。**

### 本页不展开的

**`TaskManager::ScheduleJob` 的时间单位、`PublishSystemInfo` 干嘛、`Binlog::NextFlushTimestamp` 怎么算**——**本页都没读。**


**两个文件都不到四十行**——**加起来七十行左右。**

**那个 `ScheduleFlushBinlogNext` 在回调里直接调自己**——**于是递归是「异步的递归」、不是栈上的。**

**那个 `Include` 里没 `<functional>`**——**本页只按 lambda 直接传给 `ScheduleJob` 说。**

**那个 `sphMicroTimer` 是微秒计时**——**于是时间戳的单位是微秒。**

**那个 `ScheduleMallocTrim` 没有打断检查**——**本页只按代码里没有它说。**

**那个 `PublishSystemInfo` 来自 `searchdaemon.h`**——**于是这个文件依赖它。**

**那个 `if ( !Binlog::IsFlushEnabled() )` 只有一个条件**——**于是「开」才排。**

**那个 `static` 任务号在函数内**——**于是就是函数级单例。**
## 一次操作里数据怎么变

**启动**：`StartRtBinlogFlushing()` → 若 `IsFlushEnabled()` 为真 → `ScheduleFlushBinlogNext()` → 登记任务号（第一次）→ `sphInterrupted()` 为假 → `ScheduleJob(号, NextFlushTimestamp(), 回调)`。

**到点**：回调跑 → 发消息 → `Binlog::Flush()` → `ScheduleFlushBinlogNext()` → 若没被打断 → 再排一次。

**被打断**：`sphInterrupted()` 为真 → `ScheduleFlushBinlogNext` 立刻返回、不排。**于是链停。**

**trim 启动**：`ScheduleMallocTrim()` → 登记 → `iLastMallocTrimTimestamp = 现在` → 排「上次 + 30 分钟」。**到点**：`PerformMallocTrim(0)` → 更新时间戳成现在 → 再排。


**再看「`malloc_trim` 那个的第一次排」**：**`ScheduleMallocTrim` 被谁调？** **本页只按它公开、被调用方首次调。**

**一个细节**：**那个「上次时间」初值是 `sphMicroTimer()` 的读数**——**于是「第一次」的排点是「启动那一刻 + 周期」。**

**再看「两个任务在同一个进程里跑」**：**各自登记号码**——**于是我互不干扰。**

**一个细节是那个 `TaskManager::ScheduleJob` 的三个参数**——**任务号、时间点、回调。** **于是「排一次」就是这三样。**

**再看「`PublishSystemInfo` 那条消息」**——**它返回一个 `pDesc`**——**于是「系统信息」是个对象。** **本页不展开它的实现。**

**一个细节是那个 `pDesc` 只在回调里存活**——**于是它是临时变量。**

**再看「`Binlog::Flush()` 出错」**——**本页不展开**——**只按代码「调完它、再排自己」说。**

**一个细节是「`NextFlushTimestamp` 每次返回的值」**——**本页不推断。**

**再看「trim 的 `iLastMallocTrimTimestamp` 初值」**：**是函数第一次进入时的 `sphMicroTimer()` 读数**——**不是零。**

**一个细节是「那个静态时间戳是写进 lambda 作用域的」**——**于是「更新」才会对下次生效。**

**再看「`ScheduleMallocTrim` 被调两次」**：**两个静态是共享的**——**于是**第二次重排会用新的时间戳。**

**一个细节是那个 `RegisterGlobal` 第二次会怎样**——**由 `static` 的初始化语义**——**只第一次跑。**

**再看「`StartRtBinlogFlushing` 被多次调」**：**若已开，则每次都会 `ScheduleFlushBinlogNext` 一次**——**于是**可能多出一条链。**

**一个细节是那个 `static` 任务号在多次调下是同一个**——**于是**不会因为多调而多号。**

**再看「`PerformMallocTrim(4096)` 手动调」**：**只是转发给 `malloc_trim`**——**于是**参数原样。**


一次到点就是：做那件事，再把下次排上。


而「排上」这件事本身是交给任务管理器、由它在那时刻叫回来。

**一个细节是那个 `0`**——**回调里传的是 `0`**——**于是**“全还”。**
## 关键取舍

- **函数里的 `static` 任务号。** 第一次登记、之后复用；代价是「一个函数一个任务号」。
- **排之前问 `sphInterrupted`。** 关机不新排；代价是「多一次问」。
- **由 `Binlog::NextFlushTimestamp()` 定下次时间。** 不在这里算；代价是「这个文件不看不出来」。
- **做完再排自己。** 链自然；代价是「中间出错就断」。
- **trim 用固定周期常量。** 简单；代价是「不能运行时调」。
- **trim 用「上次 + 周期」。** 不漂；代价是「要记一个时间戳」。
- **`#if HAVE_MALLOC_TRIM` 包整个实现。** 跨平台；代价是「else 是空的」。
- **`PerformMallocTrim` 可单独调。** 带参数；代价是「它只是 `malloc_trim` 的转发」。


八条取舍的共同背景是**两个小的周期任务**。

**它没有 `std::function` 之类的堆分配**——**本页只按 lambda 直接传给 `ScheduleJob` 说。**

**那个 binlog 那条有 `sphInterrupted`、trim 那条没有**——**于是两条不完全对称。**

**那个 `PerformMallocTrim` 单独可调**——**于是外面也能手动 trim。**

**那个 `ScheduleMallocTrim` 是 `void`**——**于是没有「排成功没」。**
## 边界与常见误解

- **两个任务都是「做完再排自己」。** 最后一行是重排。
- **刷 binlog 的下次时间由 `Binlog` 算。** 这个文件不定义它。
- **trim 的周期是三十分钟。** `30*60*1000000` 微秒。
- **被打断就不排。** `sphInterrupted` 为真直接 return。
- **没有 `malloc_trim` 时两函数是空实现。** `#else` 分支。
- **`ScheduleFlushBinlogNext` 是 `static`。** 文件内私有。

- **trim 的第一次排点是「启动时刻 + 周期」。** 初值为启动读数。
- **任务号是 `int`。** 存静态。
- **两个任务各排各的。** 各登记自己的号。
- **`ScheduleJob` 收三样。** 号、时间点、回调。
- **`pDesc` 是临时变量。** 只在回调里。
- **`PublishSystemInfo` 返回一个对象。** 本页不展开。
- **`Flush` 出错本页不推断。** 只看调用顺序。
- **`NextFlushTimestamp` 的值本页不推断。** 由 `Binlog` 算。
- **trim 的上次时间初值是启动读数。** 不是零。
- **那个时间戳会被写回。** 下次从它加周期。
- **`static` 初始化只跑一次。** 重排时不会再登记。
- **那套登记靠语言语义。** 不是手工判断。
- **多调启动函数会多排。** 本页不推断会不会去重。
- **任务号只有一个。** 多调也同号。
- **手动 `PerformMallocTrim` 也是转发。** 参数原样。

- **两条链不完全对称。** 只有 binlog 那条有打断检查。


- **两条链的周期来源不同。** 一个由对象算、一个是常量。

- **回调里传的是 0。** 全还。
## 源码落点

- [`ScheduleFlushBinlogNext` 的三个静态部分与打断检查](/D:/opensource-repos/search/manticoresearch/src/taskflushbinlog.cpp#L17-L21)：`static int iFlushBinlogTask = TaskManager::RegisterGlobal ( "Flush binlog", 1 );`、`if ( sphInterrupted () ) return;`。
- [`ScheduleJob` 传 `Binlog::NextFlushTimestamp()` 与那个回调](/D:/opensource-repos/search/manticoresearch/src/taskflushbinlog.cpp#L22-L27)：`TaskManager::ScheduleJob ( iFlushBinlogTask, Binlog::NextFlushTimestamp (), [ ] { auto pDesc = PublishSystemInfo ( "FLUSH RT BINLOG" ); Binlog::Flush(); ScheduleFlushBinlogNext(); } );`。
- [`StartRtBinlogFlushing`：没开就不排](/D:/opensource-repos/search/manticoresearch/src/taskflushbinlog.cpp#L30-L36)：`if ( !Binlog::IsFlushEnabled() ) return;`、`ScheduleFlushBinlogNext ();`。
- [`#if HAVE_MALLOC_TRIM` 与 include](/D:/opensource-repos/search/manticoresearch/src/taskmalloctrim.cpp#L14-L18)：`#if HAVE_MALLOC_TRIM`、`#include <malloc.h>`。
- [`PerformMallocTrim` 只是转发](/D:/opensource-repos/search/manticoresearch/src/taskmalloctrim.cpp#L20-L23)：`int PerformMallocTrim ( size_t iPad ) { return malloc_trim ( iPad ); }`。
- [`ScheduleMallocTrim` 的两个静态与「上次 + 周期」](/D:/opensource-repos/search/manticoresearch/src/taskmalloctrim.cpp#L25-L33)：`static int64_t iLastMallocTrimTimestamp = sphMicroTimer();`、`iLastMallocTrimTimestamp + DEFAULT_MALLOC_TRIM_PERIOD`、`PerformMallocTrim ( 0 ); iLastMallocTrimTimestamp = sphMicroTimer(); ScheduleMallocTrim ();`。
- [`#else` 的空实现](/D:/opensource-repos/search/manticoresearch/src/taskmalloctrim.cpp#L35-L38)：`int PerformMallocTrim ( size_t ) {return 0;}; void ScheduleMallocTrim () {};`。
- [`DEFAULT_MALLOC_TRIM_PERIOD` 是三十分钟](/D:/opensource-repos/search/manticoresearch/src/taskmalloctrim.h#L15)：`constexpr int64_t DEFAULT_MALLOC_TRIM_PERIOD = 30*60*1000000ll;`。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/taskflushbinlog.cpp`、`src/taskmalloctrim.cpp` 与 `src/taskmalloctrim.h`，本页所有符号的出处。
- [`malloc_trim` 手册](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)：本页只用它确认「`malloc_trim(0)` 把空闲内存还回去」这条语义。

## 与主核 / AI 的关系

这一页是两个周期任务：刷 binlog 的那个由对象给下次时间、排之前问是否被打断、做完递归排自己；trim 那个用固定周期常量、记上次时间戳。需要记住的三条边界是——「先做再排」意味着中间出错链就断、trim 周期是编译期常量三十分钟、以及没有 `malloc_trim` 的平台给空实现。把第一条的理解反了，会以为任务在出错后还会继续。
