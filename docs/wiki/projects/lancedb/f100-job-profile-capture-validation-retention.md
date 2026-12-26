---
project: lancedb
feature: job-profile-capture-validation-retention
title: "诊断采集的快照校验：七个字段证明「同一次采集」，四类时长上限按种类分档，完成态必须带产物标号"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/job/profile.rs
    symbols: [validate_profile_id, FunctionProfileKind, maximum_duration, FunctionProfileStatus, FunctionProfile, same_capture, valid_for, FunctionProfileOptions, new, duration, session_slot, duration_seconds, validate, FunctionProfileWaitOptions, timeout, poll_interval]
---

# 诊断采集的快照校验：七个字段证明「同一次采集」，四类时长上限按种类分档，完成态必须带产物标号

## 先讲个场景

一次远程 Function 刷新作业跑得慢，运维想知道「到底卡在 Python 的哪个调用栈、有没有在等 GPU、内存是不是一直涨」。于是发起一次**诊断采集**——在某个 worker 的某个 Python 会话里录一段时间的 CPU 栈、CUDA 活动或内存分配。

采集是异步的：作业继续跑，采集有自己的一套状态（等待派发、录制中、完成、失败），有截止时间、有保留期，完成后还产出一个可以下载的产物。客户端拿到的是一个**快照结构**，里面有几个字段必须同时成立才可信——否则「这一次采集」和「上一次采集」会被混起来。


采集本身不改变数据，它只是「给一个正在跑的作业装一台临时摄像机」。价值在于事后：产物下载下来能在火焰图里看见热点，而作业本身早已结束。因此这套结构里最重要的不是采集内容，而是**身份**与**到期**——否则事后拿到的文件无法对应到某一次执行。
## 一句话职责

`profile.rs` 定义采集的三种证据类型（`FunctionProfileKind`）、四种状态（`FunctionProfileStatus`）、一个描述采集身份与保留信息的快照 `FunctionProfile`，以及三个选项结构（发起用 `FunctionProfileOptions`、等待用 `FunctionProfileWaitOptions`）。两个私有校验函数 `same_capture` 与 `valid_for` 决定「这份快照还能不能信」。

## 机制是什么

### 七个字段一起证明「这是同一次采集」

`same_capture` 逐项比较七个字段：`profile_id`、`job_id`、`worker_id`、`execution_epoch`、`session_slot`、`kind`、`duration_seconds`。

这七项缺一不可，因为它们分别回答「哪一次采集」「属于哪个作业」「在哪个 worker」「哪个执行世代」「worker 里的第几个 Python 会话」「录什么」「录多久」。只要有一项不一致，两份快照描述的就不是同一次采集——哪怕 `profile_id` 相同，也可能是同一个 worker 上被回收后重新发起的采集。

而 `valid_for(job_id, profile_id)` 是另一件事：它校验的是「这份快照**自身**是否自洽，以及它是否属于调用方期望的那个作业」。它检查 `job_id` 相等、`profile_id` 非空且不超过 256 字节、`worker_id` 同理、`duration_seconds` 有限且落在 `1.0..=上限`、以及**若状态是 `Complete` 则 `artifact_id` 必须存在且非空**。

两者分工很清楚：`same_capture` 判「两次快照是否同一采集」，`valid_for` 判「这一次快照是否可用」。前者用于缓存/去重，后者用于接受服务端返回值的入口处。

<figure class="wiki-viz" data-viz="lancedb-f100-profile-two-checks" data-kind="matrix-grid" data-title="两个校验各自看哪些字段：同一性七项与可用性六项"></figure>

### 时长上限按种类分档，默认值又和上限不同

`maximum_duration` 只有一行：`Duration::from_secs(if self == Self::Gpu { 5 } else { 30 })`。也就是说 GPU 采集最多 5 秒，CPU 与内存最多 30 秒。

而 `FunctionProfileOptions::duration_seconds` 在未指定时给出的默认值是另一个数：GPU 5 秒、其余 10 秒。于是 GPU 的「默认」正好等于「上限」，CPU/内存的「默认 10 秒」只是 30 秒上限的三分之一。

这条不一致是有意为之：GPU 内核活动的采样开销大、单次录制窗口短；CPU 栈采样可以录更久但仍不该无限延长。**「默认值」与「上限」是两个独立的旋钮**——一个是没填时用什么，一个是填了不能超过什么。

`validate` 还有一处顺序：先校验 `worker_id` 的长度（1 到 256 字节），再校验时长区间。两条错误信息都是 `Error::InvalidInput`。于是「worker 名字为空」与「时长超限」不会同时报，而是先报前者。

<figure class="wiki-viz" data-viz="lancedb-f100-profile-kind-limits" data-kind="layer-graph" data-title="三种证据类型的默认时长与上限，以及两条校验的先后"></figure>

## 数据结构长什么样

### 三个 `Option` 字段与状态的组合关系

`completed_at_millis`、`error`、`artifact_id` 三个字段各自的在场与否与 `status` 有约定，但源码只强制了一条：`Complete` 必须有非空 `artifact_id`。`Failed` 应有 `error`、`Pending`/`Capturing` 不应有 `completed_at_millis`，这两条只是语义上的应当，`valid_for` 不检查——也就是说「失败但没写原因」的快照会被接受，调用方需要自己容忍 `error` 为空。

### 快照的十四个字段分成三组

| 组 | 字段 | 作用 |
|---|---|---|
| 身份 | `profile_id`、`job_id`、`worker_id`、`execution_epoch`、`session_slot` | 这是哪一次采集 |
| 采集 | `kind`、`duration_seconds`、`status` | 录什么、录多久、现在到哪一步 |
| 时序与产物 | `requested_at_millis`、`deadline_at_millis`、`expires_at_millis`、`completed_at_millis`、`error`、`artifact_id` | 三个毫秒时刻、失败原因、产物标号 |

三个毫秒时刻是三种不同的「到期」：`deadline_at_millis` 是**未完成采集的服务器截止时间**（超过就该放弃），`expires_at_millis` 是**保留上界**（产物能取到什么时候），而 `completed_at_millis` 是**实际完成时刻**（可能不存在）。

注释里对 `expires_at_millis` 加了一句限定：「scratch 回收可能更早地把它删掉」。也就是说保留期是**上界而非承诺**——磁盘紧张时产物会被提前清理，而客户端看到的字段不会因此改变。

`error` 与 `artifact_id` 都是 `Option<String>`，它们的组合与 `status` 有关：`Failed` 时应有 `error`，`Complete` 时必须要有 `artifact_id`（这是 `valid_for` 唯一强制的一条状态绑定）。

### 三个选项结构，一个共用校验

`FunctionProfileOptions` 有三个字段：`kind`、`duration: Option<Duration>`、`session_slot: usize`。`new(kind)` 把 `duration` 置 `None`、`session_slot` 置 0；`duration(d)` 与 `session_slot(s)` 是链式设置。

`FunctionProfileWaitOptions` 只有两个字段：`timeout`（默认 60 秒）与 `poll_interval`（默认 2 秒）。注释写明「超时包含请求与等待，且**从不取消采集或作业**」——等待只是客户端的事，超时了服务端的工作照样继续。

`validate_profile_id` 与 `validate` 是两处几乎同形的长度检查：前者查 `profile_id` 1 到 256 字节，后者查 `worker_id` 同样区间。两处都写成「`is_empty()` 或 `len() > 256` 就报错」，用的是**字节长度**而不是字符数。

<figure class="wiki-viz" data-viz="lancedb-f100-profile-fields-three-groups" data-kind="state-diff" data-title="十四个字段的三组划分与状态绑定的唯一强制项"></figure>


`execution_epoch` 是一个 `i64` 而不是无符号。世代号在服务端由接受采集时**钉住**（注释用词是 pinned），于是同一份快照里「哪个 worker 的哪个世代」是固定的，不会因为后续重启而变——变了就说明这是另一次采集。

`session_slot` 是 `usize`，注释写「零是第一个会话」。一个 Function worker 里可以并存多个 Python 会话，采集必须指明录哪一个；选错会话的表现是「采集成功但内容与你关心的代码无关」，这类错误没有任何自动检测手段。

`kind` 在快照里是 `FunctionProfileKind` 而不是字符串，序列化用 `snake_case`。于是「采集类型」在网络上是 `cpu` / `gpu` / `memory` 三个短名，反序列化时按枚举匹配，不认识的值直接报错而不是变成「未知」——这与作业状态那一侧保留 `Unknown(String)` 的做法正好相反。
## 怎么实现的

### 「未知状态」不是「未知成败」

`FunctionProfileStatus` 只有四个变体：`Pending`、`Capturing`、`Complete`、`Failed`。没有 `Unknown`。注释说明理由：「与父作业的状态无关」——采集有自己的生命周期，父作业可能在跑、也可能已经结束，而采集只跟着自己的状态走。

`Pending` 的注释给了具体语义：**等待 Function supervisor 派发这次采集**。也就是说发起请求被接受之后到真正开始录制之间，存在一段不受客户端控制的等待。`Capturing` 是「录制选定的执行会话」。`Complete` 是「产物可以被取回，直到过期或 scratch 回收」。`Failed` 要去看 `error`。

于是「未完成」不是一个状态而是两个（`Pending` 与 `Capturing`），「已完成」也是一个状态（`Complete`）——失败是第三种完成方式。这条划分让 `artifact_id` 的存在性成为 `Complete` 的必要条件。

<figure class="wiki-viz" data-viz="lancedb-f100-profile-status-flow" data-kind="flow-chart" data-title="四种状态与实际流转：派发等待、录制、完成或失败"></figure>

### `is_none_or` 让「没指定」与「指定了同一个」通过同一条判断

`valid_for` 里有一处写法值得单看：`profile_id.is_none_or(|id| id == self.profile_id)`。它的语义是「调用方没有给期望的 `profile_id` 时通过，给了就必须相等」。用 `is_none_or` 而不是 `match` 或 `map_or`，省掉一层嵌套，也让这条「可选约束」与前面的「必填约束」写在同一串 `&&` 里。

同一串里还有两处不易注意的检查：`!self.profile_id.is_empty() && self.profile_id.len() <= 256` 与 worker 侧同样两条。**服务端返回的字段也要过客户端自己的长度校验**——不因为它是服务端给的信任它。

`duration_seconds` 用 `f64` 而不是整数，`valid_for` 先判 `is_finite()` 再看区间。这一步挡的是 `NaN` 与无穷：区间比较对 `NaN` 恒假，但不预先判有限会让「为什么这条记录没通过」变得难解释。


第七个场景是等待超时：`FunctionProfileWaitOptions` 默认 60 秒超时、2 秒轮询。若 60 秒内状态仍是 `Capturing`，等待返回超时，但**采集继续**——服务端不受影响。此时能用来判断下一步的是快照里的 `deadline_at_millis`：离它还有多久决定是否值得再等一轮。

于是「客户端超时」与「采集截止」是两个独立时钟，注释把这一点写得很明确：「超时包含请求与睡眠，且从不取消采集或作业」。
## 一次操作里数据怎么变

设一次 CPU 采集被发起：`FunctionProfileOptions::new(Cpu)`，`duration` 未设置、`session_slot` 为 0，`worker_id` 给定。`validate("w-1")` 先看 `worker_id` 长度通过，再看 `duration_seconds()`——未设置时默认 10 秒，`(1.0..=30.0).contains(10.0)` 成立，返回 `Ok`。

服务端接受后返回一份快照：`status = Pending`、`profile_id = "p-1"`、`job_id = "j-1"`、`worker_id = "w-1"`、`execution_epoch = 7`、`session_slot = 0`、`kind = Cpu`、`duration_seconds = 10.0`、`requested_at_millis` 与两个到期时刻都有值、`completed_at_millis = None`、`error = None`、`artifact_id = None`。

客户端调 `valid_for("j-1", Some("p-1"))`：`job_id` 相等、`profile_id` 非空且 9 字节、`profile_id` 与期望一致、`worker_id` 3 字节、`duration_seconds = 10.0` 有限且区间内、状态不是 `Complete` 所以不要求 `artifact_id`——全部通过。

派发之后状态变成 `Capturing`，其余字段不变。`valid_for` 依然通过——它不管状态从哪个变成哪个，只管状态与产物的一致性。

录制完成：`status = Complete`、`completed_at_millis = Some(...)`、`artifact_id = Some("a-1")`。此时 `valid_for` 的最后一条才开始生效：若服务端漏了 `artifact_id`，这份快照会被判无效——**客户端宁可认为「这次采集不能信」，也不接受一个「完成了但没有产物」的快照**。

最后换成 GPU 采集、调用方自己填 `duration(8秒)`：`validate` 里区间是 `(1.0..=5.0)`，`8.0` 不在其中，报「profile duration must be between 1 and 5 seconds」。若他不填，默认 5 秒刚好等于上限。

再看 `same_capture` 的一个具体用处：客户端轮询拿到的第二份快照与第一份比较，七项全同则是同一次采集、可以只更新状态相关字段；若 `execution_epoch` 变了（worker 重启导致的世代变化），即便 `profile_id` 相同也判为不同采集。


把上面几个场景合起来看，这套结构的核心是**两套时钟加一套身份**：采集截止（`deadline_at_millis`）、产物留存（`expires_at_millis`）、以及由七个字段共同定义的身份。三者任一错位，事后都会表现为「取不到产物」或「取到的不是这次」。


最后一组是把「同一次」与「可用」两条判断并排：`same_capture` 不看状态与产物，只看身份七项；`valid_for` 不看世代与采集类型，只看归属与自洽。于是两份快照可以「同一采集但一份无效」（服务端返回了缺产物的完成态），也可以「不同采集但各自有效」（同一作业上的两次采集）。这两条判断的独立性正来自字段选择的分工。
还有一个与保留期相关的具体时刻：采集完成之后 `expires_at_millis` 才开始有意义。在此之前它只是一个「预计能留到什么时候」的上界，因为产物还不存在。把「保留期」当成「从发起时刻起算的可用窗口」，会在采集耗时本身较长时算错。
## 关键取舍

- **七个字段全比而不是只比 `profile_id`。** 采集的身份由「何时何地」共同决定；代价是缓存命中率低（execution_epoch 变化就失效）。
- **时长上限按种类分档、默认值独立设定。** GPU 短而 CPU 长；代价是两套数要分别记忆，且 GPU 的默认正好等于上限。
- **`Complete` 必须带 `artifact_id`。** 让「完成了却取不到东西」在客户端就被拦下；代价是服务端必须保证这个字段的时序正确性。
- **状态不设 `Unknown`。** 四种状态各自有明确语义；代价是无法表达「服务端说了个我们不认识的值」——这一层留给了作业状态那一侧。
- **等待超时不取消服务端工作。** 客户端退出不影响采集；代价是调用方需要自己决定超时后是否还能取到产物（靠 `expires_at_millis`）。

## 边界与常见误解
- **`valid_for` 不检查 `Failed` 是否带 `error`。** 只强制 `Complete` 带 `artifact_id`；失败原因缺失被容忍。
- **`FunctionProfileWaitOptions` 的两个字段没有校验函数。** `poll_interval` 的「必须大于零」只写在文档注释里，代码不检查。

- **`expires_at_millis` 是保留上界，不是承诺。** 注释明写 scratch 回收可能更早删除产物。
- **`deadline_at_millis` 与 `expires_at_millis` 是两个时刻。** 前者管「未完成的采集」，后者管「已完成产物的留存」。
- **默认时长与上限不是同一个数（除 GPU 外）。** CPU/内存默认 10 秒、上限 30 秒；GPU 两者都是 5 秒。
- **长度校验用的是字节数。** 中文等多字节字符会更快触及 256 的上界。
- **`Pending` 期间客户端做不了任何事。** 派发等待发生在服务端 supervisor，`session_slot` 已选定但还没开始录制。

- **采集类型不认识就报错，不像作业状态那样保留原值。** 两处对「未知枚举值」的处理刻意不同。
- **两次校验可以给出「同一采集但无效」的组合。** 它们看的字段不同，结论可以不一致。
- **`valid_for` 的 `profile_id` 期望值是可选的。** 不传就只校验自身自洽，不校验是否是你期望的那一次。
- **`session_slot` 选错会话不会报错。** 采集会成功，只是录的不是你想看的那段代码。
- **`execution_epoch` 变了就意味着「另一次采集」。** 即使 `profile_id` 相同，`same_capture` 也判为不同。
## 源码落点

- [三种证据类型与上限](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L17-L36)：`FunctionProfileKind` 的三值与 `maximum_duration` 的 `if Gpu { 5 } else { 30 }`。
- [四种采集状态](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L38-L57)：`Pending` 的「等待 supervisor 派发」与 `Complete` 的「直到过期或 scratch 回收」。
- [快照的十四个字段](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L60-L97)：三组划分、三个毫秒时刻的差异、两个 `Option` 字段与状态的绑定。
- [两个校验](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L99-L124)：`same_capture` 的七项、`valid_for` 的六条与 `is_none_or`、`is_finite()` 的位置。
- [发起选项与共用校验](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L126-L180)：`new` 的三个默认、`duration_seconds` 的默认值分档、`validate` 的两条按顺序检查。
- [等待选项](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job/profile.rs#L182-L210)：60 秒超时与 2 秒轮询的默认，以及「从不取消采集」的注释。

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/job/profile.rs`，本页所有符号的出处。
- [Rust 标准库 `Option::is_none_or`](https://doc.rust-lang.org/std/option/enum.Option.html)：本页只用它确认「`None` 时返回 `true`、`Some` 时用谓词」这一语义。

## 与主核 / AI 的关系

这是「异步诊断动作的身份与到期」的一个具体建模：七个字段锁住「哪一次采集」，三个毫秒时刻分别管截止、留存与完成，一个状态绑定强制「完成必须产出」。需要记住的三条边界是——保留期是上界而不是承诺、默认时长与上限是两套数、以及 `Complete` 但缺 `artifact_id` 的快照会被客户端判为不可信。把这些弄混，会在「采完了却取不到产物」时误以为是权限或路径问题，而不是字段时序问题。
