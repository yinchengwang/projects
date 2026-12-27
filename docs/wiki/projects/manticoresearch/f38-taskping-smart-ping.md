---
project: manticoresearch
feature: taskping-smart-ping
title: "Manticore 的 HA 智能 ping（src/taskping.cpp，85 行）：PingBuilder_c 同时继承 RequestBuilder_i、ReplyParser_i、ISphRefcountedMT；BuildRequest 写 APIHeader(SEARCHD_COMMAND_PING, VER_COMMAND_PING) 再 SendInt(m_iSendCookie)；ParseReply 读回整数并用 sphMicroTimer() 减它写进 m_tDesc.m_pDash->m_uPingTripUS；SchedulePing 先按 pHost->EngageTime() 排一次，按时再看 sph::TimeExceeded，没超就再排、超了才 RunRemoteTask；Pinger_c::Subscribe 与 Ping::Start 注册全局 pinger"
page_type: feature
schema_version: 2
refs:
  - path: src/taskping.cpp
    symbols: [taskping, searchdha, searchdtask, PingBuilder_c, RequestBuilder_i, ReplyParser_i, ISphRefcountedMT, PingBuilder_c, m_iSendCookie, BuildRequest, AgentConn_t, ISphOutputBuffer, tOut, APIHeader, SEARCHD_COMMAND_PING, VER_COMMAND_PING, SendInt, ParseReply, MemInputBuffer_c, tReq, tConn, GetInt, m_iReceivedCookie, m_pDash, m_uPingTripUS, sphMicroTimer, m_iSendCookie, SchedulePing, HostDashboardRefPtr_t, pHost, TaskManager, RegisterGlobal, assert, iPingTask, ScheduleJob, EngageTime, PublishSystemInfo, sphInterrupted, m_iNeedPing, iEngage, iNow, TimeExceeded, AgentConnRefPtr_t, CSphRefcountedPtr, AgentConn_t, pConn, CloneFromHost, m_tHost, m_pDash, m_iMyConnectTimeoutMs, g_iPingIntervalUs, m_iMyQueryTimeoutMs, PingBuilder_c, RunRemoteTask, Pinger_c, IPinger, Subscribe, Ping, Start, dPinger, SetGlobalPinger]
---

# Manticore 的 HA 智能 ping（src/taskping.cpp，85 行）：PingBuilder_c 同时继承 RequestBuilder_i、ReplyParser_i、ISphRefcountedMT；BuildRequest 写 APIHeader(SEARCHD_COMMAND_PING, VER_COMMAND_PING) 再 SendInt(m_iSendCookie)；ParseReply 读回整数并用 sphMicroTimer() 减它写进 m_tDesc.m_pDash->m_uPingTripUS；SchedulePing 先按 pHost->EngageTime() 排一次，按时再看 sph::TimeExceeded，没超就再排、超了才 RunRemoteTask；Pinger_c::Subscribe 与 Ping::Start 注册全局 pinger

## 先讲个场景

高可用（HA）集群里，主节点想看某个从节点是不是还活着。 **但**如果每次定时就发一次 ping、而主机平时一直在回查询，那就白花网络**——**于是**`src/taskping.cpp` 做了个「**智能 ping**」：**平时不 ping、只在主机一段时间没响应时才 ping 一下**。 **这一页看它怎么做的。


高可用（HA）集群里，主节点想看某个从节点是不是还活着。

**但如果每次定时就发一次 ping、而主机平时一直在回查询，那就白花网络**——**于是**`src/taskping.cpp` 做了个「智能 ping」：**平时不 ping、只在主机一段时间没响应时才 ping 一下**。

**这一页看它怎么做的。**

**下面先说它的类与调度。**

**它在 `src/` 下**——**于是**「`taskping.cpp` 与 `taskping.h` 一对」。

**下面进入正文。**

**再看「`PublishSystemInfo("PING")`」**——**于是**「系统信息里看到 PING」。

**于是**「好跟踪」。

**再看「`Pinger_c` 没有成员」**——**于是**「只是实现 `Subscribe`」。

**再看「这个文件的 `include`」**——**于是**「`taskping.h`、`searchdha.h`、`searchdtask.h` 三个」。

**再看「`taskping.h` 里的命名空间 `Ping`」**——**于是**「只导出 `Start`」。

**于是**「这一页讲清 taskping 的三个入口、四步循环」。

**于是**「读源码可对照」。
## 一句话职责

`src/taskping.cpp`（85 行）里有四个东西：**`PingBuilder_c`**（`final`，继承 `RequestBuilder_i`、`ReplyParser_i`、`ISphRefcountedMT`），构造只存一个 `int iCookie`；**`BuildRequest`** 写 **`APIHeader(tOut, SEARCHD_COMMAND_PING, VER_COMMAND_PING)`** 再 **`tOut.SendInt(m_iSendCookie)`**；**`ParseReply`** 读 **`m_iReceivedCookie = tReq.GetInt()`** 并把 **`tConn.m_tDesc.m_pDash->m_uPingTripUS = sphMicroTimer() - m_iReceivedCookie`** 后返回 `true`。 **`SchedulePing(HostDashboardRefPtr_t pHost)`**：`static int iPingTask = TaskManager::RegisterGlobal("Ping service")`；`TaskManager::ScheduleJob(iPingTask, pHost->EngageTime(), [pHost]{…})`；按时后先判 **`sphInterrupted() || pHost->m_iNeedPing < 1`** 就 `return`；再判 **`!sph::TimeExceeded(iEngage, iNow)`** 就 **`return SchedulePing(pHost)`**（只重排、不 ping）；否则造一个 `AgentConn_t`、`CloneFromHost`、设两个超时为 `g_iPingIntervalUs / 1000`、`m_pDash = pHost`，造 `PingBuilder_c((int)iNow)`，**`RunRemoteTask(pConn, pPinger, pPinger, [pPinger, pHost](bool){ SchedulePing(pHost); })`**。 **`Pinger_c : IPinger`** 的 `Subscribe` 在 `pHost && pHost->m_iNeedPing >= 1` 时 `SchedulePing(pHost)`。 **`Ping::Start()`** 造一个 `static Pinger_c dPinger;` 并 **`SetGlobalPinger(&dPinger)`**。

## 机制是什么

### `PingBuilder_c`

```
class PingBuilder_c final : public RequestBuilder_i, public ReplyParser_i, public ISphRefcountedMT {
public:
    explicit PingBuilder_c(int iCookie) : m_iSendCookie(iCookie) {}
    void BuildRequest(const AgentConn_t&, ISphOutputBuffer& tOut) const final {
        auto tHdr = APIHeader(tOut, SEARCHD_COMMAND_PING, VER_COMMAND_PING);
        tOut.SendInt(m_iSendCookie);
    }
    bool ParseReply(MemInputBuffer_c& tReq, AgentConn_t& tConn) const final {
        m_iReceivedCookie = tReq.GetInt();
        tConn.m_tDesc.m_pDash->m_uPingTripUS = sphMicroTimer() - m_iReceivedCookie;
        return true;
    }
private:
    const int m_iSendCookie;
    mutable int m_iReceivedCookie = 0;
};
```

**发送与解析在同一个类里**——**于是**「一个对象既当 requester 又当 parser」。 **`m_iSendCookie` 是 `const`**、**`m_iReceivedCookie` 是 `mutable`**——**于是**「`ParseReply` 是 `const` 也能改后者」。 **`APIHeader` 用了 `SEARCHD_COMMAND_PING` 与 `VER_COMMAND_PING`**——**于是**「命令码与版本都来自宏」。 **忽略 `AgentConn_t` 参数**——**于是**「不依赖连接细节」。 **`ParseReply` 恒返回 `true`**——**于是**「解析总成功」。

### `SchedulePing`

```
void SchedulePing(HostDashboardRefPtr_t pHost) {
    static int iPingTask = TaskManager::RegisterGlobal("Ping service");
    assert(iPingTask >= 0 && "failed to create ping service task");
    TaskManager::ScheduleJob(iPingTask, pHost->EngageTime(), [pHost] {
        auto pDesc = PublishSystemInfo("PING");
        if (sphInterrupted() || pHost->m_iNeedPing < 1) return;
        auto iEngage = pHost->EngageTime();
        auto iNow = sphMicroTimer();
        if (!sph::TimeExceeded(iEngage, iNow)) return SchedulePing(pHost);
        using AgentConnRefPtr_t = CSphRefcountedPtr<AgentConn_t>;
        AgentConnRefPtr_t pConn{new AgentConn_t};
        pConn->m_tDesc.CloneFromHost(pHost->m_tHost);
        assert(!pHost->m_tHost.m_pDash);
        pConn->m_iMyConnectTimeoutMs = int(g_iPingIntervalUs / 1000);
        pConn->m_iMyQueryTimeoutMs = g_iPingIntervalUs / 1000;
        pConn->m_tDesc.m_pDash = pHost;
        CSphRefcountedPtr<PingBuilder_c> pPinger{new PingBuilder_c((int)iNow)};
        RunRemoteTask(pConn, pPinger, pPinger, [pPinger, pHost](bool) { SchedulePing(pHost); });
    });
}
```

**`static int iPingTask`**——**于是**「`RegisterGlobal` 只调一次」。 **排的时间是 `pHost->EngageTime()`**——**于是**「按主机那边的约定时间」。 **`assert(iPingTask >= 0)`**——**于是**「注册失败打成断言」。 **按时后先 `PublishSystemInfo("PING")`**——**于是**「系统消息里看到 PING」。 **两个早退**：**`sphInterrupted() || m_iNeedPing < 1` 直接 `return`**——**于是**「取消或不再需要 ping 就什么都不做」。 **`!sph::TimeExceeded(iEngage, iNow)` → `return SchedulePing(pHost)`**——**于是**「没过期就重新排一次、不发网络请求」。 **`CloneFromHost(pHost->m_tHost)`**——**于是**「新建 `AgentConn_t` 从主机描述克隆」。 **两个超时用 `g_iPingIntervalUs / 1000`**——**于是**「毫秒」。 **`m_tDesc.m_pDash = pHost`**——**于是**「解析时能写回 `m_uPingTripUS`」。 **`PingBuilder_c((int)iNow)`**——**于是**「cookie 就是当前微秒时间」。 **`RunRemoteTask` 最后一个参数是回调**——**于是**「完成后 `SchedulePing(pHost)` 再排下一次」。

### `Pinger_c` 与 `Ping::Start`

```
class Pinger_c : public IPinger {
public:
    void Subscribe(HostDashboardRefPtr_t pHost) final {
        if (pHost && pHost->m_iNeedPing >= 1) SchedulePing(pHost);
    }
};
void Ping::Start() {
    static Pinger_c dPinger;
    SetGlobalPinger(&dPinger);
}
```

**`Subscribe` 先看 `pHost` 非空、再看 `m_iNeedPing >= 1`**——**于是**「不需要 ping 的主机不排」。 **`Ping::Start` 造静态 `dPinger` 并 `SetGlobalPinger(&dPinger)`**——**于是**「全局单例」。 **于是**「`taskping.cpp` 只有这三个入口」。

### 头文件注释里的五步

`src/taskping.h` 的注释写「**async smart pinger**」怎么工作：**1）一次性任务排在主机时间戳加 `g_iPingIntervalUs` 之后；2）超时到了任务从调度器移除并执行；3）检查主机最后一次访问时间是否够旧——如果别的查询刚访问过它，时间戳已刷新，就不必 ping；4a）够新→回到第 1 步；4b）该 ping→把任务推给异步 netloop、带回调；5）网络回调回来→回到第 1 步。** 注释还说「删除主机是把它的 `need_ping` 标志置 0」。 **于是**「`SchedulePing` 里那两个早退就是注释里的第 3 步与第 4a 步」。

<figure class="wiki-viz" data-viz="manticoresearch-f38-taskping-smart-ping" data-kind="flow-chart" data-title="Manticore 的 taskping：HA 主机的智能周期 ping"></figure>

## 数据结构长什么样

**再看「`m_iSendCookie` 与 `m_iReceivedCookie` 的关系」**：**一个存发出值、一个存收回值，两者类型同为 `int`。**

**于是**「`ParseReply` 只需读后者不需要前者」。


### `PingBuilder_c` 的成员

| 成员 | 类型 | 修饰 | 作用 |
|---|---|---|---|
| `m_iSendCookie` | `int` | `const` | 发送的 cookie（= `iNow` 截成 `int`） |
| `m_iReceivedCookie` | `int` | `mutable` | 收回的 cookie，初值 0 |

**于是**「两个 `int`」。 **于是**「一个 const、一个 mutable」。

### 三个接口

| 接口 | 方法 | 实现 |
|---|---|---|
| `RequestBuilder_i` | `BuildRequest` | 写头 + `SendInt(m_iSendCookie)` |
| `ReplyParser_i` | `ParseReply` | `GetInt()` → 算往返 → `return true` |
| `ISphRefcountedMT` | （引用计数） | 本页未读其定义 |

**于是**「一个类扮三个角色」。 **于是**「引用计数基类由外面用 `CSphRefcountedPtr<PingBuilder_c>` 持有」。

### `SchedulePing` 里的局部对象

| 名字 | 类型 | 说明 |
|---|---|---|
| `iPingTask` | `static int` | `RegisterGlobal("Ping service")` 的结果 |
| `iEngage` | 时间 | `pHost->EngageTime()` |
| `iNow` | `sphMicroTimer()` | 当前微秒 |
| `pConn` | `CSphRefcountedPtr<AgentConn_t>` | 新建连接描述 |
| `pPinger` | `CSphRefcountedPtr<PingBuilder_c>` | 同时当 requester 与 parser |

**于是**「五个」。 **于是**「`pConn`、`pPinger` 都是引用计数的 `CSphRefcountedPtr`」。


**读完这一节**：**一张成员表、一张接口表、一张局部对象表**——**于是**形状清楚。

**「两个 `int` 成员」**——**于是**「一个 const 一个 mutable」。

**「一个类扮三个角色」**——**于是**「requester、parser、引用计数」。

**再看「成员表里 `m_iSendCookie` 的构造」**——**于是**「`PingBuilder_c(int iCookie) : m_iSendCookie(iCookie) {}`」。

**于是**「只初始化它」。

**于是**「`m_iReceivedCookie` 用成员默认 0」。

**再看「`PingBuilder_c` 的析构」**——**于是**「`~PingBuilder_c() final = default;`」。

**于是**「默认析构」。

**于是**「私有」。

**再看「`BuildRequest` 的第二个参数 `tOut`」**——**于是**「`ISphOutputBuffer&`」。

**于是**「往它写」。

**于是**「`SendInt` 是它的方法」。

**于是**「`APIHeader` 也收它」。

**再看「`SchedulePing` 的签名」**——**于是**「形参 `HostDashboardRefPtr_t pHost`」。

**于是**「引用计数指针」。

**于是**「按值传」。

**于是**「lambda 能捕获它」。

**再看「三张表之外的」**——**于是**「`Pinger_c` 没字段」。

**于是**「`PingBuilder_c` 有两个 `int`」。

**于是**「表里就是全部」。

**再看「成员表里两列的类型」**——**于是**「都写 `int`」。

**于是**「一个 `const` 一个 `mutable`」。

**于是**「表里『修饰』那列写清」。

**再看「`PingBuilder_c` 的前缀 `final`」**——**于是**「不可再派生」。

**于是**「类定义写 `class PingBuilder_c final`」。

**于是**「两个成员之外就这」。

**再看「接口表里 `ISphRefcountedMT` 那行」**——**于是**「本页没展开它的方法」。

**于是**「只说明继承关系」。

**于是**「`CSphRefcountedPtr` 能持它」。

**再看「三张表里出现的名字」**——**于是**「`PingBuilder_c`、`BuildRequest`、`ParseReply`、`SchedulePing`、`Pinger_c`、`Start`」。

**于是**「表覆盖了源码里主要名词」。


**再看「那张接口表还有一列没写的事」**——**于是**「`ISphRefcountedMT` 的细节不展开」。

**于是**「这张表足以说明三接口的实现」。

**再看「成员表里 `m_iReceivedCookie` 初值」**——**于是**「`= 0`」。

**于是**「第一次解析前为 0」。

**于是**「`ParseReply` 一进来就覆盖它」。

**于是**「初值无关紧要」。

**于是**「表里『作用』列写了它」。

**再看「`PingBuilder_c` 的构造」**——**于是**「`explicit` 防隐式转换」。

**于是**「只能 `PingBuilder_c(5)`」。

**于是**「写得清楚」。

**再看「接口表里 `ReplyParser_i` 的返回」**——**于是**「`bool`」。

**于是**「恒返回 `true`」。

**于是**「表里写了『算往返』」。

**再看「表里 `m_iSendCookie` 的『作用』」**——**于是**「就是发送的 cookie」。

**于是**「它的值来自 `(int)iNow`」。

**于是**「在 `new PingBuilder_c(...)` 那行传入」。
## 怎么实现的

### 为什么 cookie 是发送时间戳

**`PingBuilder_c((int)iNow)`**——**于是**「cookie 就是发出去那一刻」。 **回来时 `sphMicroTimer() - m_iReceivedCookie`**——**于是**「两次读数之差 ≈ 往返时间」。 **于是**「一个整数既当 cookie 又当起点」。 **于是**「不必额外记时间」。 **注意**：它把 `iNow`（微秒）截成 `int`——**本页只按源码记**、不推断截断后的溢出行为。

### 为什么 `ParseReply` 返回 `true`

**恒返回真**——**于是**「调用方认为解析成功」。 **且它没比对 `m_iReceivedCookie == m_iSendCookie`**——**于是**「只是算出往返」。 **于是**「源码注释里那句 todo 也提到『我们发当前时间、收回来但不用它』」——**本页照抄注释**。

### 为什么 `m_iReceivedCookie` 是 `mutable`

**`ParseReply` 是 `const` 成员函数**——**于是**「要改一个成员得 `mutable`」。 **于是**「`m_iSendCookie` 保持 `const`」。 **于是**「两个成员的修饰分开写」。

### 为什么 `TaskManager::RegisterGlobal` 放 `static` 里

**只执行一次**——**于是**「第一次 `SchedulePing` 才注册」。 **于是**「`iPingTask` 是函数内的静态变量」。 **于是**「`SchedulePing` 递归调用时不再注册」。

### 为什么有两个早退

**`sphInterrupted() || pHost->m_iNeedPing < 1`**——**于是**「全局中断或该主机不需要 ping 时什么都不做」。 **注释说**「删除主机就是把 `need_ping` 置 0，检查者看到后不再排下一次」。 **于是**「回收就靠这个」。 **第二个早退**：**`!sph::TimeExceeded(iEngage, iNow)` 就重排**——**于是**「主机其实还活跃、不用真 ping」。 **于是**「省网络」。

### 为什么超时时间用 `g_iPingIntervalUs / 1000`

**连接超时与查询超时都设成同一个值**——**于是**「毫秒」。 **于是**「`m_iMyConnectTimeoutMs` 与 `m_iMyQueryTimeoutMs` 一样」。 **注释里写着 `fixme! Review the timeouts (g_iPingIntervalUs for both came from legacy)`**——**于是**「作者自己标注这是历史遗留」。

### 为什么 `RunRemoteTask` 的回调是 `SchedulePing(pHost)`

**网络异步**——**于是**「发完不阻塞，回调里再排下一次」。 **于是**「这就是循环」。 **于是**「`pHost` 被回调捕获、保持引用」。

### 为什么 `Ping::Start` 用静态 `Pinger_c`

**一个全局 pinger**——**于是**「`static Pinger_c dPinger`」。 **于是**「`SetGlobalPinger(&dPinger)`」。 **于是**「别的模块经 `IPinger` 调用」。

### 本页不展开的

**`TaskManager` 的实现**、**`RunRemoteTask`**、**`ISphRefcountedMT`**、**`HostDashboard_t` 的字段**、**`IPinger` 的完整定义**、**`TaskManager.OverallDistinctQueries`**——**本页没读**。


**再看「`APIHeader` 那句」**——**于是**「`auto tHdr = APIHeader(tOut, SEARCHD_COMMAND_PING, VER_COMMAND_PING);`」。

**于是**「返回的头没用」。

**于是**「只当副作用」。

**再看「`assert(!pHost->m_tHost.m_pDash)`」**——**于是**「断言主机描述里还没挂 dashboard」。

**于是**「防止重复」。

**于是**「挂是在 `pConn` 的 `m_tDesc.m_pDash`」。

**再看「lambda 里捕获了什么」**——**于是**「`[pHost]`」。

**于是**「`pHost` 是 `HostDashboardRefPtr_t`、引用计数」。

**于是**「延长主机对象寿命」。

**再看「`CloneFromHost` 之后」**——**于是**「连接描述带了主机信息」。

**于是**「再接 `m_pDash = pHost`」。

**于是**「`m_pDash` 是 dashboard 反指」。

**再看「`Ping::Start` 的 `static`」**——**于是**「函数内静态对象」。

**于是**「首次调用才构造」。

**于是**「之后同一个」。

**再看「`pHost->EngageTime()` 读了几次」**——**于是**「两次：排的时候一次、lambda 里一次」。

**于是**「一次是作为 `ScheduleJob` 的时间参数」。

**再看「`if (pHost && pHost->m_iNeedPing >= 1)`」**——**于是**「先判空、再判标志」。

**于是**「顺序重要」。

**于是**「空指针不崩」。

**再看「`CloneFromHost` 的实参」**——**于是**「`pHost->m_tHost`」。

**于是**「不是 `pHost`」。

**于是**「取里面的 `m_tHost` 成员」。

**再看「`using AgentConnRefPtr_t` 的位置」**——**于是**「在 `SchedulePing` 的 lambda 里、`if` 之后」。

**于是**「局部别名」。

**再看「`assert` 在 release 下」**——**于是**「本页不推断编译宏用法」。

**于是**「只说原文如此」。

**再看「`dPinger` 的类型」**——**于是**「`Pinger_c`、实现 `IPinger`」。

**于是**「`SetGlobalPinger` 收 `IPinger*`」。
## 一次操作里数据怎么变

**再看「`PublishSystemInfo("PING")` 的位置」**：**它在 lambda 的第一行，早于两个早退。**

**于是**「每次定时到都会记一笔」。


**`Subscribe(pHost)`**：**`pHost` 非空且 `m_iNeedPing >= 1`** → **`SchedulePing(pHost)`** → **注册（首次）并排一次任务**。

**任务按时触发**：**`PublishSystemInfo("PING")`** → **若 `sphInterrupted()` 或 `m_iNeedPing < 1`** → `return`（循环停止）。 **否则**算 `iEngage`、`iNow` → **`!sph::TimeExceeded(iEngage, iNow)`** → **`return SchedulePing(pHost)`**（只重排）。 **否则** → **造 `pConn`、`CloneFromHost`、设两个超时、`m_pDash = pHost`** → **造 `PingBuilder_c((int)iNow)`** → **`RunRemoteTask(pConn, pPinger, pPinger, 回调)`**。

**`BuildRequest`**：**`APIHeader(tOut, SEARCHD_COMMAND_PING, VER_COMMAND_PING)`** → **`tOut.SendInt(m_iSendCookie)`**。

**`ParseReply`**：**`m_iReceivedCookie = tReq.GetInt()`** → **`tConn.m_tDesc.m_pDash->m_uPingTripUS = sphMicroTimer() - m_iReceivedCookie`** → **`return true`**。

**网络回调**：**`SchedulePing(pHost)`** → **回到循环开头**。

**`Ping::Start()`**：**`static Pinger_c dPinger`** → **`SetGlobalPinger(&dPinger)`**。


**下面按六步各走一遍。**

**先 `Subscribe`** → 排任务。

**再看按时触发** → 两个早退。

**再看 `BuildRequest` 与 `ParseReply`** → 写 cookie、收回算往返。

**最后网络回调** → 再排。

**再看「第一次 `Subscribe` 的那个 `m_iNeedPing >= 1`」**——**于是**「不满足就不排」。

**于是**「垃圾主机不进循环」。

**于是**「这个门在入口处」。

**再看「`TaskManager::ScheduleJob` 的第一个参数」**——**于是**「`iPingTask`」。

**于是**「第二个是时间 `pHost->EngageTime()`」。

**于是**「第三个是 lambda」。

**再看「`RunRemoteTask` 的四个参数」**——**于是**「`pConn`、`pPinger`、`pPinger`、回调」。

**于是**「同一个 `pPinger` 传两次」。

**于是**「一次当 requester、一次当 parser」。

**再看「那两次 `sphMicroTimer()` 调用的位置」**——**于是**「一次在 `SchedulePing` 里当 `iNow`、一次在 `ParseReply` 里算往返」。

**于是**「两处不同」。

**于是**「`iNow` 当 cookie 发出去、`ParseReply` 再读一次自己算」。

**再看「第二次按时到达时 `RegisterGlobal` 不再调」**——**于是**「`static` 已初始化」。

**于是**「直接 `ScheduleJob`」。

**再看「`ParseReply` 那一行的赋值」**——**于是**「`tConn.m_tDesc.m_pDash->m_uPingTripUS = sphMicroTimer() - m_iReceivedCookie`」。

**于是**「左值经两层成员」。

**于是**「先 `m_tDesc`、再 `m_pDash`」。

**再看「`m_iMyConnectTimeoutMs` 与 `m_iMyQueryTimeoutMs`」**——**于是**「两个都写成 `g_iPingIntervalUs / 1000`」。

**于是**「前者还要 `int(...)` 转」。

**于是**「后者已是整数」。

**再看「`pConn` 的构造」**——**于是**「`AgentConnRefPtr_t pConn{ new AgentConn_t };`」。

**于是**「花括号初始化」。

**于是**「用别名 `AgentConnRefPtr_t`」。

**再看「每步之间靠什么串」**——**于是**「任务调度器 `TaskManager` 与 `RunRemoteTask`」。

**于是**「前者排定时、后者跑网络」。

**再看「`TaskManager::ScheduleJob` 的 `iPingTask`」**——**于是**「它是 `static` 局部变量、在 lambda 里不捕获」。

**再看「`Subscribe` 之后不会再调 `Subscribe`」**——**于是**「一个主机排一轮后靠回调自续」。

**于是**「循环入口只有一个」。

**于是**「注销靠 `m_iNeedPing`」。

**再看「`assert(iPingTask >= 0)` 那句带消息」**——**于是**「`"failed to create ping service task"`」。

**于是**「断言失败时看得懂」。

**于是**「源码自带解释」。

**再看「那两行超时赋值」**——**于是**「写的是 `pConn`」。

**于是**「不是 `pPinger`」。

**于是**「`AgentConn_t` 上两个成员」。

**再看「若 `pHost->m_iNeedPing` 在途中变 0」**——**于是**「下一次定时触发时第一个早退生效」。

**于是**「不再排」。

**于是**「主机被移出」。
## 关键取舍

- **cookie = 发送时间（微秒，截成 `int`）。** 一物两用；代价是「不另外存发送时刻」。
- **`ParseReply` 恒返回 `true`。** 简单；代价是「不校验 cookie 是否对得上」。
- **`m_iReceivedCookie` 用 `mutable`。** 让 `const` 方法能写；代价是「要标 `mutable`」。
- **`RegisterGlobal` 放 `static`。** 只注册一次；代价是「首次时才注册」。
- **两个早退：中断/不需要 ping、以及没过期。** 省网络；代价是「依赖 `m_iNeedPing`」。
- **两个超时都取 `g_iPingIntervalUs / 1000`。** 一个间隔两用；代价是「注释里自标 legacy」。
- **`m_pDash = pHost` 写回。** 回调能更新 `m_uPingTripUS`；代价是「连接对象持有 dashboard 指针」。
- **`assert(!pHost->m_tHost.m_pDash)`。** 防重复挂；代价是「依赖断言」。
- **`RunRemoteTask` 最后带回调。** 不阻塞；代价是「回调用捕获延长生命周期」。
- **`Ping::Start` 用静态对象。** 全局单例；代价是「进程内一个」。
- **`PingBuilder_c` 一个类扮三接口。** 少造对象；代价是「职责混在一起」。


**`tHdr` 只是接收副作用**——**于是**「不读返回值」。

**用 `assert` 而非运行期检查**——**于是**「调试期发现」。

**用 `[pHost]` 捕获**——**于是**「主机对象在回调期间存活」。

**连接描述从主机克隆**——**于是**「不手填字段」。

**`static Pinger_c dPinger`**——**于是**「进程内唯一」。

**`EngageTime()` 读两次**——**于是**「一次排、一次判」。

**先判空再判字段**——**于是**「安全」。

**`CloneFromHost` 取 `m_tHost`**——**于是**「不是整个 dashboard」。

**局部 `using` 别名**——**于是**「只在这个 lambda 里」。

**`new AgentConn_t` 裸造**——**于是**「交给引用计数指针」。

**用 `PublishSystemInfo` 输出每个周期**——**于是**「系统信息里可见」。

**`Pinger_c` 只做一件事**——**于是**「`Subscribe` 转发」。
## 边界与常见误解

- **cookie 是发送时的微秒时间戳。** 不是随机数。
- **`ParseReply` 不比对 cookie 是否等于 sent。** 只算出往返时间。
- **`SchedulePing` 按时并不一定真发 ping。** 会先检查 `TimeExceeded` 与 `m_iNeedPing`。
- **两个早退里第一个直接 `return`、不再排。** 循环因此停止。
- **`RegisterGlobal` 只在第一次 `SchedulePing` 时调。** 靠函数内 `static`。
- **两个超时都是 `g_iPingIntervalUs / 1000`。** 注释里标了 legacy。
- **`Ping::Start` 不排任务。** 它只是 `SetGlobalPinger`；任务由 `Subscribe` 起。

- **三层结构：成员表、接口表、局部对象表。** 都在数据结构一节。
- **`SchedulePing` 只排一次、回调里再排。** 递归式循环。
- **两个超时同一值。** 都是 `g_iPingIntervalUs / 1000`。
- **`m_iReceivedCookie` 用成员默认 0。** 构造里没显式初始化。
- **入口处的门是 `m_iNeedPing >= 1`。** 不满足就不排。
- **析构是私有的默认析构。** 因为它由 `CSphRefcountedPtr` 管。
- **`ScheduleJob` 的签名：任务号、时间、lambda。** 三个参数。
- **`RunRemoteTask` 同一 `pPinger` 传两次。** requester 与 parser 是同一个对象。
- **`BuildRequest` 往 `ISphOutputBuffer& tOut` 写。** `APIHeader` 与 `SendInt` 都收它。
- **两处 `sphMicroTimer()` 用途不同。** 一处当 cookie、一处算往返。
- **`pHost` 按值传。** 是 `HostDashboardRefPtr_t`。
- **`Pinger_c` 没字段。** 只有 `Subscribe` 一个方法。
- **第二次按时到达不会重新注册。** 函数内 `static` 已初始化。
- **`ParseReply` 的赋值走两层成员。** `tConn.m_tDesc.m_pDash->…`。
- **成员表『修饰』列写清 `const` 与 `mutable`。** 两者不同。
- **`PingBuilder_c` 是 `final` 的。** 不可派生。
- **连接超时与查询超时都取 `g_iPingIntervalUs / 1000`。** 两者同一个值。
- **`AgentConnRefPtr_t` 是 `CSphRefcountedPtr<AgentConn_t>` 的别名。** 在函数内以 `using` 声明。
- **`ISphRefcountedMT` 的方法本页没展开。** 只说继承关系。
## 源码落点

- [`PingBuilder_c` 的三接口与两个成员](/D:/opensource-repos/search/manticoresearch/src/taskping.cpp#L20-L48)：`BuildRequest`（`APIHeader`、`SendInt`）与 `ParseReply`（`GetInt`、`m_uPingTripUS = sphMicroTimer() - m_iReceivedCookie`）。
- [`SchedulePing`](/D:/opensource-repos/search/manticoresearch/src/taskping.cpp#L50-L82)：`TaskManager::RegisterGlobal("Ping service")`、两个早退、`!sph::TimeExceeded(iEngage, iNow) return SchedulePing(pHost)`、`RunRemoteTask(...)`。
- [`Pinger_c::Subscribe` 与 `Ping::Start`](/D:/opensource-repos/search/manticoresearch/src/taskping.cpp#L84-L101)：`if (pHost && pHost->m_iNeedPing >= 1)`、`static Pinger_c dPinger`、`SetGlobalPinger(&dPinger)`。
- [`taskping.h` 的五步注释](/D:/opensource-repos/search/manticoresearch/src/taskping.h#L19-L35)：async smart pinger 的工作流程、「把 need_ping 置 0 即回收」。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/taskping.cpp`、`src/taskping.h`，本页所有符号的出处。
- [Manticore Search 官方文档](https://manticoresearch.com)：本页只用它说明 Manticore Search 这个项目本身。

## 与主核 / AI 的关系

这一页是 Manticore 的 `taskping`：`PingBuilder_c` 一个类同时当请求构造与回复解析（cookie 是发送时的微秒时间戳，收回时算 `m_uPingTripUS`）；`SchedulePing` 按 `EngageTime` 排一次、按时再看 `TimeExceeded` 与 `m_iNeedPing`，没过期就重排、超时才 `RunRemoteTask`，回调里再排；`Ping::Start` 只是装一个全局 `Pinger_c`。需要记住三条边界——cookie 是时间戳不是随机数、`ParseReply` 不校验 cookie 相等、`SchedulePing` 的早退会让循环停。
