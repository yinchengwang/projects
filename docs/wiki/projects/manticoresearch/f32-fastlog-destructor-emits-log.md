---
project: manticoresearch
feature: fastlog-destructor-emits-log
title: "两个靠析构函数发出输出的日志缓冲：一个在对象离开作用域时按级别打印，另一个把消息挂成单链表、由所属者统一打印或删除"
page_type: feature
schema_version: 2
refs:
  - path: src/std/fastlog.cpp
    symbols: [LogMessage_t, LocMessage_c, LocMessages_c, Append, Swap, Print, m_eLevel, m_dLog, m_pOwner, m_sMsgs, m_iMsgs, SafeDelete, sphLogf, StringBuilder_c, MsgList]
  - path: src/std/autoevent.cpp
    symbols: [EventWrapper_c, AutoEvent_T, SetEvent, InitializeConditionVariable, InitializeCriticalSection, DeleteCriticalSection, WakeConditionVariable, EnterCriticalSection, LeaveCriticalSection]
  - path: src/std/rand.cpp
    symbols: [sphSrand, sphAutoSrand, sphRand, g_dRngState]
---

# 两个靠析构函数发出输出的日志缓冲：一个在对象离开作用域时按级别打印，另一个把消息挂成单链表、由所属者统一打印或删除

## 先讲个场景

有两种「先攒后发」的做法，各有各的理由。

**第一种**：想用流式写法输出一句日志，比如 `Log() << "值=" << x`。**它要的是一个临时对象**——构造时拿到级别，析构时把攒下的内容发出去。于是「一句话」的生命周期就是那个临时对象的生命周期。

**第二种**：一段代码要攒一批消息、最后统一打印。**它要的是一个链表**——每条消息在对象析构时挂到链表上，等所属者决定什么时候打印。

这两种做法都在 `fastlog.cpp` 里。


第二层麻烦在**「很多句话要一起看」**：逐句输出的话顺序、上下文都可能被打散；若能攒成一批，就能一起打印、也能一起丢弃。

第三种情形是**进程号的取法因平台不同**：`rand.cpp` 里的自动播种（用时间与进程号）在两套系统上各写一份。

再补一句：这两层日志都靠「临时对象」做事，所以它们不能跨作用域存起来。
## 一句话职责

`LogMessage_t` 在析构时调 `sphLogf(m_eLevel, "%s", m_dLog.cstr())`。`LocMessage_c` 持一个所属者指针、析构时调 `m_pOwner->Append(m_dLog)`。`LocMessages_c` 是一条单链表 `m_sMsgs` 加计数 `m_iMsgs`，有 `Append`、`Swap`、`Print` 与一个逐个删除节点的析构。

## 机制是什么

### 析构函数做输出，是「临时对象」这个用法的核心

```
LogMessage_t::~LogMessage_t()
{
    sphLogf(m_eLevel, "%s", m_dLog.cstr());
}
```

**这一行是全部的输出逻辑**。`m_dLog` 是一个字符串构造器（`StringBuilder` 之类），流式写入的东西都进了它；析构时取 `cstr()` 传给 `sphLogf`。

**「为什么在析构而不是在某个 `flush()`」**：若在构造时写、或在某个显式调用时写，流式写法就无法「攒到行尾」。**而临时对象离开作用域的那一刻正是行尾。**

**这条做法的代价也在这里**：输出时机由「对象什么时候被销毁」决定。若把那个临时对象赋给一个变量、它就不会在行尾销毁——**行尾因此延后**。

<figure class="wiki-viz" data-viz="manticore-f32-fastlog-destructor" data-kind="flow-chart" data-title="一个日志缓冲在析构时才落地"></figure>

<figure class="wiki-viz" data-viz="manticore-f32-head-insert-order" data-kind="matrix-grid" data-title="头插法：后来的排在前面"></figure>

### 第二层：把消息挂到所属者的链表上

`LocMessage_c` 与 `LocMessages_c` 是一对：

```
LocMessage_c::~LocMessage_c() { m_pOwner->Append(m_dLog); }
```

**`LocMessage_c` 在析构时把自己缓冲的消息交给所属者**。而 `Append` 做的是：

```
auto pLeaf = new MsgList;
dMsg.MoveTo(pLeaf->m_sMsg);
pLeaf->m_pNext = m_sMsgs;
m_sMsgs = pLeaf;
++m_iMsgs;
```

**五步：分配一个节点、把缓冲里的内容「移」进节点、挂到表头、指向旧表头、计数加一。**

**`MoveTo` 这个词说明内容是被移动过去的而不是复制的**——于是那个临时对象里的缓冲被清空、内容原封不动到了节点里。**这条让「攒一句、挂一句」不产生额外的拷贝。**

**`pLeaf->m_pNext = m_sMsgs; m_sMsgs = pLeaf;`** 是**头插法**——于是最终链表的顺序与到达顺序**相反**。这一点在 `Print()` 里能看出来（它从头遍历）。


把这两层放在一起看，它们共享一个形状：**构造时攒、析构时发**。差别是**发给谁**——第一层发给日志系统、第二层发给一个所属者对象。

「析构时输出」这条做法有一个全局面的后果：**若程序在输出前崩了，那句日志就没了**。于是它适合「正常路径上要打的日志」，不适合「用来定位崩溃」。

之所以用两套（逐句发 vs 攒一批），看用途：**逐句发是「这条要立刻看到」、攒一批是「这些要一起看」**。

`autoevent.cpp` 里那两段 `AutoEvent_T<true>` 与 `<false>` 的 `SetEvent`——**一个是「唤醒别的等待者」、一个是「只设置不唤醒」**，由模板参数区分。
## 数据结构长什么样

### `LocMessages_c` 两个字段

| 字段 | 含义 |
|---|---|
| `m_sMsgs` | 链表头指针（`MsgList*`） |
| `m_iMsgs` | 节点计数 |

**`m_iMsgs` 与链表长度保持一致**——`Append` 里 `++`、`Swap` 里一起换。**它是给 `Print()` 的返回值用的**（`Print` 返回 `m_iMsgs`）。

### `MsgList` 是单向节点

```
struct MsgList { StringBuilder_c m_sMsg; MsgList * m_pNext; };
```

（名字由 `pLeaf->m_pNext` 与 `pLeaf->m_sMsg` 推得）**每个节点持一条消息的缓冲与一个下一节点指针**。

### `Swap` 换的是两样东西

```
void LocMessages_c::Swap(LocMessages_c& rhs) noexcept
{
    ::Swap(m_sMsgs, rhs.m_sMsgs);
    ::Swap(m_iMsgs, rhs.m_iMsgs);
}
```

**`noexcept` 说明这个函数保证不抛异常**——它只做两次交换、没有分配、没有可能失败的操作。**这条标注对「交换」这一类操作是合适的。**

**「两样东西一起换」是关键**：若只换链表头不换计数，`Print()` 的返回值就会错。**这条「同步换」与 `Append` 里「同步加」是一致的心智。**


### 两个层各持什么

第一层的 `LogMessage_t` 只持两样东西：**级别**（一个枚举）与**缓冲**（一个字符串构造器）。

第二层的 `LocMessage_c` 持**所属者指针 + 自己的缓冲**；而那个所属者 `LocMessages_c` 持**链表头 + 计数**。

**三类对象的职责可以这样记**：`LogMessage_t` 是「这句话」，`LocMessage_c` 是「这句话和它的收件人」，`LocMessages_c` 是「收件人的袋子」。

### `LogMessage_t` 的缓冲是成员、不是临时

**那个缓冲是成员变量而不是局部变量**——于是它活到析构那一刻。流式写入的每一段都进到它里面。**若把它写成局部变量，构造器一返回就没了。**

这条「缓冲必须是成员」也说明了为什么这个类型要有析构函数：**它的两个成员一个要在构造时设、一个要在析构时用**。

两个日志类型的析构函数都是定义在同一个文件里——**它们能访问的成员全靠头文件里的私有字段**，而这个文件里的函数只写逻辑。

`m_sMsgs` 与 `m_iMsgs` 两个成员都不带 `mutable`——**于是 `Print() const` 只能读它们**，而跟踪与删除分别由非 const 的方法去做。

`LogMessage_t` 的构造器只接一个 `BYTE`——**级别用一字节传**，在内部转成那个枚举。

`LocMessage_c` 的构造器接受一个 `LocMessages_c*`——**这条「所属者指针」是它的全部状态之一**，另一个是那个缓冲。

`LocMessages_c` 没有拷贝构造（`LocMessages_c` 的 `Swap` 存在但不意味着可拷贝）——**链表指针存有独占所有权，复制会双删**。

`LogMessage_t` 与 `LocMessage_c` 都不带虚函数——**它们不是多态基类，只是析构即发的值对象。**

`m_sMsgs` 的类型是 `MsgList*` 而非智能指针——**于是链表的所有权全靠析构里那一圈 `SafeDelete`**。
## 怎么实现的

### `Print()` 是遍历打印

```
int LocMessages_c::Print() const
{
    for (auto pHead = m_sMsgs; pHead; pHead = pHead->m_pNext)
        sphLogDebug("%s", pHead->m_sMsg.scstr());
    return m_iMsgs;
}
```

**它把每条消息用 `sphLogDebug` 打出来**（**注意级别是 Debug**，不是那个临时对象构造时记的级别）——**于是第二层的消息全都是 Debug 级别输出**，与第一层按 `LogMessage_t` 的级别分派不同。

**返回 `m_iMsgs`** ——于是调用方能知道打了多少条。

### 析构时逐个删除

```
for (auto pHead = m_sMsgs; pHead != nullptr; )
{
    auto pNext = pHead->m_pNext;
    SafeDelete(pHead);
    pHead = pNext;
}
```

**先取下一节点、再删当前、再前进**——这是单链表删除的标准顺序。**若先删再取 `pHead->m_pNext` 就会读已释放内存。**

`SafeDelete` 是仓库里的一个宏（delete 后置空）。


这段文件里没有 `printf`、没有 `std::cout`——**所有输出都经 `sphLogf`/`sphLogDebug` 这两个日志函数**。于是「级别」这件事有统一的入口。

`Print()` 里那句 `pHead->m_sMsg.scstr()`——**`scstr()` 给一个只读的 C 字符串指针**（`cstr()` 是可写的那个）。于是打印不修改缓冲。

`autoevent.cpp` 里那一段是 Windows 分支：`InitializeConditionVariable` 与 `InitializeCriticalSection` 两个初始化，`WakeConditionVariable` 一次唤醒——**每个操作系统各有一段实现**，这是 C++ 里跨平台同步的常见写法。

`LocMessages_c::Append` 里用 `new` 分配节点、而 `~LocMessages_c` 逐个 `SafeDelete`——**这条「谁分配谁释放」的配对在这个类里完整**。
## 一次操作里数据怎么变

设某处有一段代码用第二层：建一个 `LocMessages_c` 容器，之后每句日志用一个 `LocMessage_c` 临时对象。

第一句析构 → `Append` 新建节点、把缓冲移进节点、挂到表头、计数 1。第二句 → 挂到第一个节点前面、计数 2。**此时链表头是第二句、它 `m_pNext` 指向第一句。**

若调 `Print()`：从表头（第二句）→ 第一句，两次 `sphLogDebug`、返回 2。**打印的顺序与说话顺序相反。**

若某处调 `Swap(other)`：两边的链表头与计数一起换。**之后 `Print()` 返回的是对方那个数。**

若容器销毁：逐个 `SafeDelete` 三个节点（表头、它的 next、再 next）。**链表为空了。**

再看第一层的 `LogMessage_t`：构造时级别传给 `m_eLevel`；其中通过某个流式接口往 `m_dLog` 里写；析构时一行 `sphLogf` 打出去。**整条路径没有「什么时候刷新」的问题——析构就是刷新。**


第六条是「容器被 `Swap` 给了另一个」：两边连链表头带计数一起换。**于是此后谁的链表是谁的，全换了。**

第七条是「一个节点被 `Append` 进去两次」：不可能——每次 `Append` 都 `new` 一个新节点。**每条消息各占一个节点。**

第八条是「容器为空时 `Print()`」：`for` 的 `m_sMsgs` 为空指针、循环一次不进、返回 `m_iMsgs`（0）。**空容器打印零条、返回零。**

第九条是「`LocMessages_c` 的析构删到空链表」：`pHead` 从表头走到空指针，每个节点被 `SafeDelete`。**析构完成后链表为空。**

第十条是「`LogMessage_t` 在析构里要用的缓冲还没填」：`m_dLog` 是构造时就存在的一个空缓冲，`cstr()` 返回空串——于是 `sphLogf` 打一条空消息。**不崩。**

第十一条是「`sphSrand(种子)`」：`uSeed * 29943829 - 1` 连做五次把五个状态填满，再空转十九次 `sphRand()`。**先播种、再预热，这是 MWC 生成器常见做法。**

第十二条是「`g_dRngState` 的初值」：五个非零常数写死在文件里——**于是「没播种就直接用」也有一个确定的序列**（测试里可复现）。

第十三条是「多句连发」：每句各 `Append` 一次、计数逐次加一。

第十四条是「删除后仍 `Print`」：析构完成后调用会走到空指针或已删内存——**这条路径不安全**。
## 关键取舍

- **析构里输出。** 流式写法能攒到行尾；代价是输出时机绑在对象生命周期上。
- **`m_dLog` 是一个字符串构造器。** 流式追加；代价是析构前要保证它还在。
- **`LocMessage_c` 析构时交给所属者。** 调用方不必显式收尾；代价是所属者必须在它之后销毁。
- **头插法。** 不追尾指针；代价是打印顺序与到达顺序相反。
- **`m_iMsgs` 单独记。** `Print()` 有返回值；代价是它与链表长度要同步维护。
- **`MoveTo` 移动内容。** 不额外拷贝；代价是移动后原缓冲为空。
- **`Swap` 标 `noexcept`。** 承诺不抛；代价是将来加可能失败的步骤就要改。
- **`Print()` 一律用 Debug 级别。** 简单；代价是第二层无法表达「这条是警告」。
- **先取 next 再删。** 单链表删除的正确顺序；代价是写着要小心。


九条取舍的共同背景是**这是一段热路径上的日志代码**：一句日志要尽量便宜。于是「攒进节点、析构才发」这种做法被优先选择——代价是输出的时机不那么直观。
## 边界与常见误解

- **第一层的输出时机由「临时对象何时销毁」决定。** 赋给变量就延后。
- **第二层打印顺序与到达顺序相反。** 因为头插法。
- **第二层 `Print()` 一律是 Debug 级别。** 与第一层按级别分派不同。
- **`MoveTo` 之后原缓冲是空的。** 它不是复制。
- **`Swap` 必须同时换计数。** 否则 `Print()` 返回值会错。
- **析构删除链表要先取 `m_pNext`。** 不然读到已释放内存。
- **`LocMessage_c` 不能比它的所属者活得长。** 析构时会用那个指针。

- **每条消息各占一个节点。** `Append` 每次 `new` 一个。
- **`LogMessage_t` 的缓冲是成员。** 不是局部变量。
- **`Swap` 之后两边的链表与计数全换。**
- **空容器 `Print()` 返回 0。** 循环不进。
- **析构删完后链表为空。** `pHead` 走到空指针。
- **空缓冲的 `LogMessage_t` 析构照样打一条空消息。** 不崩。
- **没播种也有确定序列。** 五个初值写死。
- **`sphSrand` 播种后空转十九次。** 预热之后再取数。
- **`LogMessage_t` 的级别是 `BYTE` 传进来的。** 构造器转成枚举。
- **`LocMessages_c` 是「谁分配谁释放」。** `Append` 里 `new`、析构里 `SafeDelete`。
- **`LocMessages_c` 不宜拷贝。** 它持原始指针、复制会双删。
- **`sphAutoSrand` 用时间与进程号播种。** 它存在是为了「不必手工传种子」。
- **`AutoEvent_T` 的两个特化各是一套平台实现。** Windows 用条件变量与临界区。
- **两个日志类型都不是多态基类。** 无虚函数。
- **`m_sMsgs` 是原始指针。** 靠析构逐个删除。
## 源码落点

- [`LogMessage_t` 构造只记级别](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L15-L24)：构造器的 `m_eLevel((ESphLogLevel)uLevel)` 与析构里那一行 `sphLogf(m_eLevel, "%s", m_dLog.cstr())`。
- [`LocMessage_c` 析构交给所属者](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L26-L35)：`LocMessage_c(LocMessages_c* pOwner)` 与 `m_pOwner->Append(m_dLog)`。
- [`Append` 的五步](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L37-L44)：`new MsgList`、`dMsg.MoveTo(pLeaf->m_sMsg)`、两条指针赋值与 `++m_iMsgs`。
- [`Swap` 的两次交换](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L46-L51)：`noexcept`、`::Swap(m_sMsgs, rhs.m_sMsgs)`、`::Swap(m_iMsgs, rhs.m_iMsgs)`。
- [`Print` 的遍历与返回值](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L54-L59)：`for (auto pHead = m_sMsgs; pHead; pHead = pHead->m_pNext)`、`sphLogDebug`、`return m_iMsgs`。
- [析构逐个删除节点](/D:/opensource-repos/search/manticoresearch/src/std/fastlog.cpp#L61-L69)：先取 `pNext`、`SafeDelete(pHead)`、`pHead = pNext`。
- [自动事件：条件变量与临界区](/D:/opensource-repos/search/manticoresearch/src/std/autoevent.cpp#L20-L45)：`InitializeConditionVariable`/`InitializeCriticalSection`、`WakeConditionVariable`、进入与离开临界区的配对。
- [那个 MWC 状态的五个数](/D:/opensource-repos/search/manticoresearch/src/std/rand.cpp#L22-L39)：`g_dRngState[5]` 的初值、`sphSrand` 里 `uSeed = uSeed * 29943829 - 1` 的五行与随后十九次空转。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/std/fastlog.cpp`、`src/std/autoevent.cpp`、`src/std/rand.cpp`，本页所有符号的出处。
- [C++ 析构函数](https://en.cppreference.com/w/cpp/language/destructor)：本页只用它确认「临时对象在语句结束时销毁、从而触发析构」这条语义。

## 与主核 / AI 的关系

这是「把输出动作挂在析构上」的两种用法：一个把「一句话」变成一个临时对象、一个是把消息挂进所属者的链表。需要记住的三条边界是——头插法让打印顺序与到达相反、`Print()` 一律 Debug 级别、以及删除链表时要先取下一节点。把头插法当成「按顺序挂」，会在看日志时发现最早那条排在了最后。
