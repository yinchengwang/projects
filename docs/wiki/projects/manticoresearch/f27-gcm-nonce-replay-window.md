---
project: manticoresearch
feature: gcm-nonce-replay-window
title: "AES-GCM 的 12 字节 nonce：方向位、启动号与滑动窗口如何在集群两端各自防重放"
page_type: feature
schema_version: 2
refs:
  - path: src/auth/gcm_nonce.h
    symbols: [Nonce_t, SetDirection, SetAgentId, IsMaster, GetAgentId, Pack, Unpack, NonceGenerator_i, NonceValidator_i, GetNonceGen, GetNonceValidator]
  - path: src/auth/gcm_nonce.cpp
    symbols: [NonceGenerator_c, NonceValidator_c, Pack, Unpack, DIR_MASK, AGENT_ID_MASK, Generate, Validate, AgentState_t, ValidateCounter, SetCounterInWindow, ShiftBitmapLeft, SetCounterNewWindow]
---

# AES-GCM 的 12 字节 nonce：方向位、启动号与滑动窗口如何在集群两端各自防重放

## 先讲个场景

集群节点之间要加密通信，AES-GCM 要求每次加密使用一个从未用过的 nonce；一旦重复，同一密钥下的安全性直接失效。nonce 不能只靠随机：随机 96 位在大量消息下会碰撞，且两端的时钟没有共享。

Manticore 的做法是把 12 个字节切成四段有明确语义的字段：最高位记消息方向，接着 31 位记对端编号，中间 32 位记「本次进程启动的编号」，最低 32 位记一个单调递增的计数器。发送方保证同一启动号下的计数器只增不复用；接收方为每个对端保存一个启动号、一个最高计数器与一张 256 位的重放窗口位图。于是「同一个 nonce 出现两次」在两种情形下都会被拒绝：启动号比记录旧，或计数器落在窗口内且对应的位已被置起。

这三段信息还解决了另一个问题：请求与响应会走同一对节点，若不带方向就无法区分「我发出去的」与「你发回来的」。方向位让同一个计数器在两个方向上互不干扰。

Manticore 的做法是把 12 个字节切成四段有明确语义的字段：最高位记消息方向，接着 31 位记对端编号，中间 32 位记「本次进程启动的编号」，最低 32 位记一个单调递增的计数器。发送方保证同一启动号下的计数器只增不复用；接收方为每个对端保存一个启动号、一个最高计数器与一张 256 位的重放窗口位图。于是「同一个 nonce 出现两次」在两种情形下都会被拒绝：启动号比记录旧，或计数器落在窗口内且对应的位已被置起。

## 一句话职责

`Nonce_t` 是打包与解包的结构：三个 32 位字段拼接成 12 字节，方向与对端编号共享第一个字。`NonceGenerator_i` 的实现 `NonceGenerator_c` 持有启动号与原子计数器，`Generate` 取一次 `fetch_add` 后打包。`NonceValidator_i` 的实现 `NonceValidator_c` 用一把互斥锁加一张以对端编号为键的有序哈希表，为每个对端维护 `m_uLastBootId`、`m_uLastCounter` 与 `m_tReplayWindow`。

## 机制是什么

### 方向位与对端编号挤在同一个字里

`Nonce_t` 只有三个成员：`m_uDirAgentId`、`m_uBootId`、`m_uCounter`。第一个成员用掩码把两件事拼在一起：`DIR_MASK = 0x80000000` 取最高位表示方向，`AGENT_ID_MASK = 0x7FFFFFFF` 取低 31 位表示编号。`SetDirection` 只在需要时置位或清位，`SetAgentId` 先保留方向位再写入编号。于是「先设方向再设编号」与「先设编号再设方向」都安全：两次写入操作的是不同的位。

`Pack` 与 `Unpack` 都用 `htonl` / `ntohl` 做一次网络序转换，再按 4 字节一段 `memcpy`。源码在文件头留了一条 `FIXME` 说明本可以复用已有的输入输出缓冲区抽象来做字节序转换——这条注释确认了实现选择「自带一小段转换」而不是接入框架。

<figure class="wiki-viz" data-viz="manticore-f27-nonce-layout" data-kind="layer-graph" data-title="12 字节的位域切分：方向位、对端编号、启动号与计数器"></figure>

### 启动号是「时间 24 位加随机 8 位」

`NonceGenerator_c` 构造时把 `m_uCounter` 置为 1，并算出一个 32 位启动号：取当前微秒计时除以一百万得到秒数，减去 `1556668800`（2019 年 5 月 1 日零点的基准）后取低 24 位作为高段，再取 `rand() & 0xFF` 作为低 8 位，拼成 `boot_id = [24 bits TIME | 8 bits RANDOM]`。计数器从 1 开始而不是 0，于是「全零启动号加全零计数」的 nonce 不会被正常路径生成。

这条构造方式给出两个性质：同一台机器在不同时刻重启会得到不同的启动号（秒级时间不同），而同一秒内重启靠 8 位随机区分。注释「generate monotonic unique boot_id using time-based ratchet and rand」交代了意图，也暴露了边界：同一秒内两次重启且随机值相同，启动号就会重复。

<figure class="wiki-viz" data-viz="manticore-f27-nonce-validate" data-kind="flow-chart" data-title="接收方的四段判定：解包、方向、启动号比较、计数器窗口"></figure>

## 数据结构长什么样

### 每个对端一份状态，窗口是 256 位

| 对象 | 字段 | 本页关注的边界 |
|---|---|---|
| `Nonce_t` | `m_uDirAgentId`、`m_uBootId`、`m_uCounter` | 三个 32 位字段；第一个字含方向位与 31 位编号。 |
| `AgentState_t` | `m_uLastBootId`、`m_uLastCounter`、`m_tReplayWindow` | 窗口大小固定为 256 位；`AgentState_t` 构造时把第 0 位置起。 |
| `NonceValidator_c` | `m_tLock`、`m_hStates` | 有序哈希表容量 1024，以对端编号为键；所有访问在锁内。 |

`AgentState_t` 的两个构造函数分工明确：`AgentState_t(uBootId, uLastCounter)` 用于「新建或换启动号」，它清空窗口并把第 0 位置起，表示「当前最高计数器已被见过」；默认构造函数不碰窗口内容，只在某些复制/初始化路径上使用。这个细节决定了「换启动号后第一次验证一定成功」——因为新状态把最新计数已经标记为「已见」。

`m_tReplayWindow` 的类型是 `BitVec_T<DWORD, REPLAY_WINDOW_SIZE>`，底层按 DWORD 分字，`ShiftBitmapLeft` 里显式按 `BITS_PER_DWORD = 32` 计算字移与位移，说明位图不保证内存对齐到某个硬件宽度，移位要靠手写的跨界搬运。

`NonceValidator_c` 的状态表是 `CSphOrderedHash<AgentState_t, DWORD, IdentityHash_fn, 1024>`：键是对端编号，哈希函数是恒等映射，容量写死 1024。用恒等哈希意味着键本身就是桶索引的输入，不需要再做一次散列；这也解释了为什么 `Validate` 里能直接用 `m_hStates(uAgentId)` 取值——查表与插入都按同一个编号进行，没有二级映射。

状态表的容量 1024 是一个硬上界：对端数量超过它时的行为由容器本身决定，代码没有在此处做「表满则拒绝」的判断。对一个集群的 agent 数量而言这个上限足够大，但它不是可配置项。

`AgentState_t` 的三个成员都在同一个结构里，因此「读启动号、比计数器、改位图」这三步在同一把锁内完成，不会出现「先看到新启动号、却用旧窗口验证」的撕裂。位图容量 256 是编译期常量 `REPLAY_WINDOW_SIZE`，`ShiftBitmapLeft` 与 `ValidateCounter` 都引用它，任何一处改动都要同时照顾另一处。

位图的存储规模由 256 位与 DWORD 字长共同决定：`ShiftBitmapLeft` 里算出 `iStorageSize = (256 + 32 - 1) / 32`，正好 8 个字。这个表达式按通用写法写着而不是直接写 8，说明它按「窗口大小可能被改为非 32 倍数」的假设编写——而实际常量是 32 的倍数，不整除那半句永远不会生效。

### 三份数据在验证路径上的读法

`Validate` 只从 nonce 里读出三样东西：方向（来自最高位）、对端编号（来自低 31 位）、启动号与计数。它不看消息内容、不看时间戳，也不看密钥。因此「验证」在这个模块里的含义非常窄：它只回答「这个 nonce 是否在允许的重放窗口内」。

## 怎么实现的

### 判定顺序：方向、启动号、计数器

`Validate` 的顺序是：`Unpack` 失败直接报「failed to unpack nonce」；方向的 `IsMaster()` 与期望的 `bIsMaster` 不同就报「invalid message direction」；取锁后按键查状态。

状态不存在时直接插入 `AgentState_t(uBootId, uCounter)` 并返回成功——首次见到某对端就建立基线，不做任何比较。存在时按启动号分三支：比记录新则整体替换状态并接受；比记录旧则报「received stale boot_id」；相等才继续比计数器。

计数器分支的顺序很关键：先判「比记录大」，是则 `SetCounterNewWindow` 把窗口左移差值、把第 0 位置起、更新最高值；否则才进入 `ValidateCounter` 检查窗口内的乱序允许。

### 窗口左移只搬需要搬的位

`ShiftBitmapLeft(iShift)` 处理三种情形：位移大于等于 256 就直接清空整个窗口；恰好是 32 的整数倍时只做一次 `memmove` 把整字搬走；否则逐字从高位往低位处理，把「本字左移」与「上一字高位补位」拼起来。循环结束后把被搬出去的低位整字清零。

`SetCounterNewWindow` 用 `uCounter - m_uLastCounter` 作为位移量，把新计数位置 0 置起，再更新 `m_uLastCounter`。这样「最高计数总在第 0 位」，而「更早的计数在位图中按差值偏移」。`SetCounterInWindow` 只置位不更新最高值——它处理的是「比最高值小的乱序消息」。

`ValidateCounter` 的两条拒绝理由分别对应两种攻击：差值不小于窗口大小报「counter is too old」，位已被置起报「replay detected」。两者都在锁内执行，且断言 `uCounter <= m_uLastCounter`，说明这个函数只在「不高于最高值」的前提下被调用。

## 一次操作里数据怎么变

设主节点与两个对端通信，主节点启动号 `B1`，计数器从 1 开始。第一条发往对端 7 的消息用 nonce `(master, 7, B1, 1)`。对端 7 的验证者没有记录，插入状态并接受。之后主节点继续发 `(master, 7, B1, 2)、3、4…`：每一条都落在「计数更大」分支，窗口左移一位、第 0 位置起。

若某条消息因为网络重传第二次到达，nonce 与之前完全相同：启动号相等，计数器不大于当前最高值，进入 `ValidateCounter`，差值在窗口内且对应位已置——报「replay detected」。若攻击者把一条很旧的（差值 300）消息重投，则先被「too old」拦下，位图甚至没有被查询。

若主节点重启，启动号变成 `B2 > B1`，第一条消息的计数器又是 1。对端看到启动号更大，直接整体替换状态并接受；旧启动号下的所有 nonce 从此一律被判为过期。这里没有「保留旧窗口」的过渡期——一次重启就让旧编号作废。

若主节点时钟倒退导致启动号变小（例如从 `B2` 变成 `B1`），对端会报「received stale boot_id」并拒绝；它不区分「真过期」与「时钟不准」，因为 nonce 里没有可校验的时间戳。

再看一个窗口临界值的例子：最高计数为 1000，某个重传的计数是 744。差值 256 恰好等于窗口大小，`ValidateCounter` 的第一个判断 `(m_uLastCounter - uCounter) >= REPLAY_WINDOW_SIZE` 成立，报「too old」；如果重传的是 745，差值 255 落在窗口内，接着查位图第 255 位——若那条消息此前被接受过，该位已置，报「replay detected」。两个数字只差一，但落到不同分支，这说明窗口是左闭右开的：位移 0 到 255 在窗口内，256 已在窗口外。

三个字段还有一个组合性质：启动号相同、计数相同、方向相同、对端相同时，nonce 字节完全一致。方向位与对端编号共用第一个字，因此「对端 7 发出的」与「发往对端 7 的」在字节层面靠最高位区分，其余 31 位可能相同。这正是为什么方向要单独占一位而不是挑一个字段值——两个方向上的计数器各自独立递增，却要在同一个对端编号下并存。

## 关键取舍

- **启动号用时间加随机，而不是持久化计数器。** 省掉一份必须可靠落盘的启动计数；代价是同一秒内重启且随机碰撞时启动号可能重复，源码的两处 `FIXME`（一处关于计数器溢出后应换启动号、一处关于复用缓冲区抽象）说明作者知道这里仍有未处理边界。
- **窗口固定 256 位，不做自适应。** 位图与移位逻辑都按常量算，实现简单、内存可控；代价是乱序超过 256 的消息一律被当作「太旧」拒绝，即使它并未被重放。
- **首次见到的对端无条件接受。** 没有基线可比时插入状态并返回成功，避免冷启动失败；代价是攻击者若能抢在真实对端之前发一条消息，就能把基线钉在自己选的启动号与计数上。
- **整个验证过程串行在一把锁内。** 状态表与位图都不需要细粒度并发；代价是集群规模大、消息密集时这把锁会成为瓶颈。

## 边界与常见误解

- **方向位与对端编号不是两个独立字段。** 它们共享 `m_uDirAgentId` 一个 32 位字，读取时必须用掩码分开；把 `m_uDirAgentId` 整个当作编号会得到带符号位的大数。
- **「启动号更大就接受」不检查计数器是否为 1。** 换启动号后即使收到的计数很小也会被接受，因为状态被整体替换；这意味着同一启动号下「从 0 开始重放」不会被拦，只要启动号真的更新过。
- **窗口淘汰的是「位置」而不是「消息」。** 位图不保存任何消息内容，无法区分「重放的同一条」与「两条恰好同计数」；后者在正确实现下不会发生，但代码没有为此做额外校验。
- **线索都在 nonce 内，验证不查密钥。** 这个模块只判断 nonce 是否落在允许的重放窗口内，加密是否成功、密钥是否匹配由别处负责；把它当成完整的认证机制会高估它覆盖的范围。
- **窗口大小不可配置。** 256 是编译期常量，`ValidateCounter` 与 `ShiftBitmapLeft` 都按它计算；把「调大窗口以容忍更大乱序」当成运维参数会落空。
- **启动号只增不减的比较是单向的。** 对端只认「更大的启动号」，没有回退机制；若两个节点的时间基准差异较大，启动号的大小顺序可能与真实启动先后相反。

## 源码落点

- [位域定义与打包接口](/D:/opensource-repos/search/manticoresearch/src/auth/gcm_nonce.h#L15-L54)：12 字节切分注释、`Nonce_t` 三个字段与生成器/验证器接口。
- [打包与方向掩码](/D:/opensource-repos/search/manticoresearch/src/auth/gcm_nonce.cpp#L79-L129)：`Pack`/`Unpack` 的字节序转换、`DIR_MASK` 与 `AGENT_ID_MASK` 的读写。
- [启动号构造与生成](/D:/opensource-repos/search/manticoresearch/src/auth/gcm_nonce.cpp#L135-L170)：计数从 1 起、`[24 位时间 | 8 位随机]` 的拼法、`fetch_add` 取计数。
- [验证的状态机](/D:/opensource-repos/search/manticoresearch/src/auth/gcm_nonce.cpp#L176-L229)：解包、方向、首见建基线、启动号三支、计数窗口分支。
- [窗口的判定与移位](/D:/opensource-repos/search/manticoresearch/src/auth/gcm_nonce.cpp#L231-L317)：`ValidateCounter` 的两条拒绝、`SetCounterInWindow`、`ShiftBitmapLeft` 的三种情形与清零。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/auth/gcm_nonce.{h,cpp}`，本页符号出处。
- [NIST SP 800-38D：GCM 的 IV 唯一性要求](https://csrc.nist.gov/pubs/sp/800/38/d/final)：解释为何 nonce 重复会导致安全性失效；本页只把它作为背景前提，具体实现细节仍以本地源码为准。

## 与主核 / AI 的关系

节点间加密的 nonce 设计决定了「重放一条旧消息」是否会被接受。对依赖检索集群结果一致性的流程而言，这一点比加密算法本身更直接：一旦重放窗口失效，攻击者可以把过期的检索结果或命令重新注入。把 nonce 当成纯随机数、或把启动号当成可信时间戳，都会得出错误的安全结论。
