---
project: chroma
feature: exponential-backoff
title: ExponentialBackoff 退避重试：用吞吐余量补偿停机损失
page_type: feature
schema_version: 2
refs:
  - path: rust/wal3/src/backoff.rs
    symbols: [ExponentialBackoff, throughput_ops_sec, reserve_capacity, start, next, next_capped, RandomState, hash_one, MANTISSA_DIGITS]
  - path: rust/wal3/src/lib.rs
    symbols: [ThrottleOptions, throughput, headroom, From]
  - path: rust/wal3/src/writer.rs
    symbols: [garbage_collect_phase3_delete_garbage, exp_backoff, delete_paths_in_batches]
  - path: rust/wal3/src/gc.rs
    symbols: [Garbage, load]
  - path: rust/wal3/src/interfaces/s3/mod.rs
    symbols: [uncached_snapshot_load]
  - path: rust/wal3/src/interfaces/repl/manifest_manager.rs
    symbols: [next_capped]
---

# ExponentialBackoff 退避重试：用吞吐余量补偿停机损失

## 先讲个场景

写入方以每秒两千次操作的名义速率向对象存储发请求，预留了每秒一千五百次操作的余量专门给重试。某一刻存储侧限流，一批请求返回 429。如果所有客户端都固定睡一百毫秒再重试，它们会在同一个时刻一起醒来、一起再次撞上限流——这就是重试风暴：本想缓解拥塞，结果把恢复窗口也压垮了。

Chroma 的 WAL3 不这么做。它构造一个 `ExponentialBackoff`，每次失败时调 `next()` 拿一个等待时长。这个时长不是固定值，也不是经典的一、二、四、八秒：它正比于"从构造这个退避器到现在已经过去的时间"乘以吞吐与余量之比，再乘一个随机因子。于是失败得越久，重试间隔越长；而不同客户端因为构造时刻与随机哈希不同，醒来时刻彼此错开。文件头注释把这套算法的基础洞察写成一句积分关系：停机期间损失的吞吐量，必须小于恢复期间留出的余量吞吐量对时间的积分。

这一页拆三件事：`ExponentialBackoff` 三个字段各自承担什么、`next()` 如何把"已流逝时间"变成带抖动的等待、以及 `next_capped` 为什么在复制路径上必须把退避截断到十秒。

<figure class="wiki-viz" data-viz="chroma-eb-struct" data-kind="struct-layout" data-title="ExponentialBackoff 的三个字段与 next、next_capped 的计算链"></figure>

## 一句话职责

`ExponentialBackoff` 是一个无状态计算器的有状态外壳：它记住构造时刻 `start`，用 `next()` 把"已流逝时间 × 吞吐/余量 × 随机因子"换算成一段等待时长，让恢复期留出的容量积分补偿停机期损失、同时用随机化打散并发重试；`next_capped` 在此基础上加一个上限，供对延迟敏感的路径使用。

## 机制是什么

### 核心洞察：停机损失要用恢复余量还债

文件头注释用一张 ASCII 图描述了一条时间轴：左边是正常运行，中间是停机区间 D，右边是恢复区间 H。停机的吞吐量损失是 `t_D * T_N`（停机时长乘名义吞吐），恢复期能拿出来还债的容量是 `t_R * T_H`（恢复时长乘预留余量）。要让系统吸收这次停机，前者必须不超过后者：

```
t_D * T_N <= t_R * T_H
t_R = t_D * T_N / T_H
```

这里的关键不是公式本身，而是分母的选择。若用名义吞吐作分母，`t_R = t_D`，意味着"停多久补多久"，恢复期没有任何额外余量用于偿还，系统只是回到原点。用预留余量作分母，`t_R` 被放大 `T_N / T_H` 倍：默认配置下两千除以一千五，约一点三三倍——停机一秒，需要约一点三三秒的恢复期来还债。这多出来的三分之一就是被 `next()`  sleep 掉的等待时间，它不是浪费，而是把请求速率主动压到名义吞吐以下，给系统留出追赶空间。

### 三个字段：一个比率、一个起点

```rust
#[derive(Clone, Debug)]
pub struct ExponentialBackoff {
    throughput_ops_sec: f64,
    reserve_capacity: f64,
    start: Instant,
}
```

`throughput_ops_sec` 是名义吞吐，`reserve_capacity` 是预留余量，`start` 是构造时刻。注意没有"当前重试次数"字段——退避时长不由第几次重试决定，而由绝对流逝时间决定。这是它与传统指数退避最大的差别：重试得越晚，等待窗口越宽，而不是"第 n 次固定睡 2 的 n 次方秒"。`Clone` 让调用方可以把同一个退避器克隆到多个批次里，共享同一个 `start`——克隆出去的实例从原始构造时刻算起，不会重置等待窗口。

### next() 的两段计算：放大窗口，再随机取整

`next()` 先算恢复窗口：`elapsed.as_micros() as f64 * throughput_ops_sec / reserve_capacity`，转成 `Duration`。 elapsed 取自 `self.start.elapsed()`，随调用时刻单调增长。然后它用 `RandomState::new()` 造一个哈希器，对 `Instant::now()` 做 `hash_one`，取低五十三位（`0x1fffffffffffff`）映射到 `[0, 1)` 的 `ratio`，最后把窗口乘这个比率得到最终等待。两段分开的意义是：第一段决定"最长可以等多久"（随停机时长线性增长），第二段决定"这次实际等多久"（在该窗口内均匀采样）。随机化是防重试风暴的关键——两个客户端即使经历了完全相同的停机时长，因为采样时刻不同，得到的 `Instant::now()` 哈希值不同，等待时长就不同。

### next_capped：给延迟敏感路径的上限

```rust
pub fn next_capped(&self, max: Duration) -> Duration {
    let backoff = self.next();
    if backoff > max { max } else { backoff }
}
```

它先调 `next()` 再与 `max` 取最小。复制模式的清单管理器在重试时统一用 `next_capped(Duration::from_secs(10))`——等待再长也不超过十秒。为什么这里要封顶？因为复制模式的可用性依赖快速故障切换，等二十秒才重试下一个副本会让法定写入迟迟达不成。而 GC 删除路径用的是不带封顶的 `next()`，但自己加了另一层保护：单次退避超过六百秒就截断到六百秒，总耗时超过六百秒就放弃。两处都是"在通用退避之上叠加业务侧上限"，只是上限值不同。

### 上下游是谁

- **上游**：`ThrottleOptions` 经 `impl From<ThrottleOptions> for ExponentialBackoff` 转成退避器，取 `throughput` 与 `headroom` 两个字段；默认 2000 与 1500 对应一点三三倍的放大系数。
- **下游**：所有会碰到对象存储限流或冲突的路径——`Garbage::load` 读垃圾文件、`uncached_snapshot_load` 读快照、phase 3 批量删除对象、复制模式的清单写入——都在失败时 `sleep(exp_backoff.next())`。
- **邻居**：`write_quorum` 处理的是副本间的法定数量，与本页无关；`CursorStore` 用 ETag 做乐观并发，冲突时也需要重试，但它自己管理重试次数，不直接调这个退避器。

<figure class="wiki-viz" data-viz="chroma-eb-flow" data-kind="flow-chart" data-title="一次限流失败后 next 与 next_capped 的分叉：重试、封顶与放弃"></figure>

## 数据结构长什么样

### 结构体与默认值

```rust
#[derive(Clone, Debug)]
pub struct ExponentialBackoff {
    throughput_ops_sec: f64,
    reserve_capacity: f64,
    start: Instant,
}

let exp_backoff = ExponentialBackoff::new(1_000.0, 100.0);
```

构造参数是 `impl Into<f64>`，所以整数字面量能直接传。`new` 把两个速率存进去、`start` 设为 `Instant::now()`。字段都是私有的，外部只能通过 `next` 与 `next_capped` 读取计算结果——这保证了比率与起点不会被中途改写。

| 字段 | 类型 | 语义 | 谁写它 |
|---|---|---|---|
| `throughput_ops_sec` | `f64` | 名义吞吐（次/秒） | `new`，或从 `ThrottleOptions::throughput` 转换 |
| `reserve_capacity` | `f64` | 预留余量（次/秒），作退避倍率的分母 | `new`，或从 `ThrottleOptions::headroom` 转换 |
| `start` | `Instant` | 退避窗口的起点 | `new` 里取当前时刻，之后只读 |

### 一次 next() 的四步换算

| 步 | 计算 | 代码落点 | 结果量纲 |
|---|---|---|---|
| 1 | `elapsed = self.start.elapsed()` | `next()` 第一行 | `Duration` |
| 2 | `elapsed.as_micros() * throughput / reserve` | `recovery_window` | 微秒整数转 `Duration` |
| 3 | `RandomState::new().hash_one(Instant::now())`，取低 53 位除以 `1 << MANTISSA_DIGITS` | `random`、`ratio` | `[0,1)` 的 f64 |
| 4 | `recovery_window * ratio` | 返回值 | `Duration` |

`MANTISSA_DIGITS` 是 f64 尾数位数 53，用 `1u64 << 53` 作分母正好把低 53 位均匀映射到 `[0,1)`。注释专门写了"单位会抵消"：吞吐与余量都是次/秒，比值无量纲，所以拿微秒数去乘不会留下奇怪的量纲。

### ThrottleOptions 到退避器的转换

`ThrottleOptions` 有四个字段：`batch_size_bytes`（默认 6400 万）、`batch_interval_us`（默认 10 万微秒）、`throughput`（默认 2000）、`headroom`（默认 1500）。`impl From<ThrottleOptions> for ExponentialBackoff` 只取后两个，转成 f64 传给 `new`。注释说明 throughput 约是 S3 允许速率的五分之七，留出 headroom 是为了在限流时还有余量可退。

| 配置 | 默认值 | 对退避的影响 |
|---|---|---|
| `throughput` | 2000 | 恢复窗口的放大分子 |
| `headroom` | 1500 | 恢复窗口的放大分母 |
| `throughput / headroom` | 约 1.33 | 停机 1 秒 → 恢复窗口约 1.33 秒 |
| 构造为 `new(1000.0, 100.0)` 时 | 比值 10 | 停机 1 秒 → 恢复窗口约 10 秒，压力更大 |

### 四个调用点的上限策略

| 调用点 | 用法 | 上限 |
|---|---|---|
| `Garbage::load`（`rust/wal3/src/gc.rs`） | `exp_backoff.next()` | 无内置上限，但失败三次就返回错误 |
| `uncached_snapshot_load`（`rust/wal3/src/interfaces/s3/mod.rs`） | `exp_backoff.next()` | 无内置上限 |
| phase 3 `delete_paths_in_batches`（`rust/wal3/src/writer.rs`） | `exp_backoff.next()` + 手工截断 | 单次 600 秒，总耗时 600 秒 |
| 复制模式清单管理器 | `exp_backoff.next_capped(Duration::from_secs(10))` | 单次 10 秒 |

同一套算法在不同路径配不同上限，是因为它们对延迟的敏感度不同：读清单与快照可以慢慢退避（反正有重试次数或总时长兜底），复制写入却要在秒级内切换或报错。

### Clone 的语义

`#[derive(Clone, Debug)]` 让 `exp_backoff.clone()` 把三个字段原样复制，`start` 不会被重置为克隆时刻。phase 3 的 `delete_paths_in_batches` 每批都传一个克隆进去，所以第二批的退避窗口从整个删除任务开始时算起，而不是从第二批开始时算起。这保证了长任务越往后退避越保守——越到后面越不该高频重试把存储压垮。

### 没有保存的状态意味着什么

`ExponentialBackoff` 只保存三个字段，不保存"上次等了多久""连续失败几次""当前在第几轮重试"。这些状态全在调用方：`Garbage::load` 用局部 `retries` 计数，`uncached_snapshot_load` 用循环次数，phase 3 用 `start.elapsed()` 的总时长。这种划分带来两个后果。其一，退避器可以被安全地跨任务克隆、跨线程传递（`f64` 与 `Instant` 都是 `Copy`），不存在共享可变状态需要加锁。其二，同一时刻的两次 `next()` 调用会得到近似但不同的值——因为窗口只取决于 `elapsed`，随机性来自调用瞬间的 `Instant::now()` 哈希，而不是内部计数器推进。这与传统指数退避"第 n 次等待必须大于第 n-1 次"的性质完全不同，也让"重试次数"这个概念在退避器层面根本不存在。

### 字段可见性与测试

三个字段都是私有的，外部模块只能构造与调用 `next`/`next_capped`。测试代码在同文件的 `mod tests` 里，因此能直接读 `backoff.start`、`backoff.throughput_ops_sec`、`backoff.reserve_capacity`。`ceiling(backoff)` 辅助函数用 `start.elapsed().mul_f64(throughput / reserve)` 算出"此刻 `next()` 的理论上界"，然后连续三次断言 `backoff <= ceiling`。注释特别解释为什么不能用固定上界：退避窗口本身就是流逝时间，机器负载高时调度慢，被断言的值也随之变大——固定阈值会在慢机器上产生假失败。测试随后睡十秒，采样一百次 `next()`，断言平均值大于十秒（倍率 10 时，随机比率的期望是 0.5，窗口约 100 秒，平均值约 50 秒，远大于十秒）。这两个断言分别锁住"上界随 elapsed 增长"与"长期平均值确实体现倍率"两条性质。

<figure class="wiki-viz" data-viz="chroma-eb-curve" data-kind="curve-plot" data-title="恢复窗口随 elapsed 线性放大，随机因子把重试时刻打散成一条抖动带"></figure>
## 怎么实现的

### 第一步：从 ThrottleOptions 构造

`ExponentialBackoff::new(throughput, reserve)` 把两个速率转 f64 存进去，`start` 取 `Instant::now()`。生产路径通常不直接写数字，而是从 `ThrottleOptions` 经 `From` 转换——这样退避倍率与对象存储准入配置共用一份真值，改配置时两处一起变。

### 第二步：失败后先判断是否可恢复

文件头注释给的范式是：`try_some_operation().await` 返回 `Err(e)` 时，先看 `e.is_recoverable()`。可恢复才 `sleep(exp_backoff.next())` 后继续循环，不可恢复直接 `return Err(e)`。这个分支不在 `ExponentialBackoff` 内部——它只负责"等多久"，"要不要等"由调用方决定。把这两个判断分开，让同一个退避器能服务限流、冲突、网络抖动等不同语义的错误。

### 第三步：算恢复窗口

`next()` 读 `self.start.elapsed()`，把微秒数转 f64，乘 `throughput_ops_sec / reserve_capacity`，强转 u64 后包成 `Duration`。这里有一个刻意的设计：倍率随绝对时间增长，而不是随重试次数增长。一个运行了十秒的退避器，即使这是第一次重试，也会得到约十三秒的窗口——因为它假设"这十秒里系统一直在停机"，恢复期需要同样长的时间还债。

### 第四步：用哈希做均匀随机

`RandomState::new()` 每次调用都造一个新的随机状态（HashMap 的默认哈希种子），`hash_one(Instant::now())` 把当前时刻哈希成 u64。取低五十三位、除以 `1 << 53`，得到 `[0,1)` 内的比率。用时间作哈希输入的好处是不用维护随机数生成器状态；代价是极端情况下两次调用落在同一纳秒会得到相同值——实际上 tokio 的时钟精度与调用间隔足以让这种碰撞可以忽略。

### 第五步：乘上随机因子返回

最终等待是 `Duration::from_micros((recovery_window.as_micros() as f64 * ratio) as u64)`。若 `ratio` 接近零，等待接近零——这意味着有些客户端几乎立刻重试，正好探测系统是否已恢复；若接近一，则等满恢复窗口。这种"从零到上限均匀采样"的策略，让重试时刻在时间轴上铺开，而不是聚成一团。

### 第六步：next_capped 的封顶

`next_capped(max)` 调完 `next()` 后比较，超过就返回 `max`。复制模式清单管理器在多处用它，统一封顶十秒。注意封顶只截单次等待，不截总重试次数——循环仍会继续，只是每次最多等十秒。这与 GC 删除路径的"单次 600 秒 + 总 600 秒"两种上限形成对照。

### 第七步：GC 删除路径的双重上限

phase 3 的 `delete_batch` 闭包里，存储错误先记日志，然后检查 `start.elapsed() > Duration::from_secs(600)`——超过就返回 `StorageError`，不再重试。否则取 `exp_backoff.next()`，若它大于 600 秒就截断到 600 秒，再 `sleep`。这两个 600 秒作用不同：前者是任务的硬截止，后者是单次睡眠的上限，避免一次 sleep 跨过截止时间太久。

### 第八步：有界重试的配对

`Garbage::load` 的循环用一个 `retries` 计数器，每次非 `NotFound` 错误后 `next()` + `sleep`，计数超过三次就返回错误。`uncached_snapshot_load` 同样有重试上限。这些上限与退避器配合：退避器决定每次等多久，调用方决定最多等几次。没有后者，一个持续失败的请求会无限重试；没有前者，重试会密集轰炸存储。

<figure class="wiki-viz" data-viz="chroma-eb-trace" data-kind="trace-path" data-title="一次限流错误从 Garbage::load 走到 sleep 再重新读文件的实际轨迹"></figure>

## 一次操作里数据怎么变

假设退避器在 t0 构造，参数为 `new(1000.0, 100.0)`（倍率 10），随后发生一次限流，调用方在 t0+100ms 首次调 `next()`。

| 步 | 时刻 | `elapsed` | 恢复窗口（`elapsed × 10`） | 随机比率 | 实际等待 |
|---|---|---|---|---|---|
| 1 | t0 | 0 | 0 | — | — |
| 2 | t0+100ms | 100ms | 1000ms | 0.3 | 300ms |
| 3 | t0+400ms（首次重试又失败） | 400ms | 4000ms | 0.7 | 2800ms |
| 4 | t0+3200ms（再次失败） | 3200ms | 32000ms | 0.1 | 3200ms |
| 5 | t0+6400ms（四次失败，达上限） | 6400ms | 64000ms | — | 返回错误 |

看第 3 步与第 4 步：第 3 步的等待 2800ms 比第 2 步的 300ms 长近十倍，但第 4 步反而只等 3200ms——因为随机比率从 0.7 掉到 0.1。这正是"窗口放大 + 随机采样"与"固定指数 1/2/4/8"的区别：上界单调增长，实际值不单调。这个非单调性有好处：某个客户端恰好采样到很小的比率时可以快速重试，探测系统是否已恢复，而不会被硬性拖到八秒。

另一个客户端若在 t0+100ms 也失败，但采样比率是 0.9，它的等待是 900ms，与上面那个 300ms 的客户端错开六百毫秒。两个客户端在 t0+1000ms 与 t0+1900ms 分别重试，不会再同时撞上限流。这就是"短时抖动不演变成重试风暴"的机制落点——不是靠某个"防爆开关"，而是靠每次 `next()` 都从当前窗口独立采样。

把参数换成默认的 `From<ThrottleOptions>`（倍率约 1.33），同样的 t0+100ms 首次失败只得到约 133ms 的窗口，采样后等待更少。这说明倍率的选择直接影响恢复节奏：留的余量越大（`headroom` 越高），倍率越小，重试越快，但恢复期还债的力度也越弱。

再看一个跨任务的差异。客户端 A 在 t0 构造退避器，运行一小时后遇到第一次限流；客户端 B 在同一秒遇到同一限流，但它的退避器是两分钟前才构造的。A 的 `elapsed` 约一小时，恢复窗口被放大到约一点三三小时（默认倍率），单次等待可能长达几十分钟——这对一个只想快速恢复的在线请求显然过长。B 的 `elapsed` 只有两分钟，窗口短得多，能更快重返存储。这不是 bug，而是"退避器生命周期应与故障窗口相当"这一隐含契约的体现：长驻进程不应复用一个构造了很久的退避器，否则早期正常运行的时长也被算进恢复债务。phase 3 的做法是每次调用 `garbage_collect_phase3_delete_garbage` 时现构造一个 `exp_backoff`，使 `start` 与任务起点对齐；但同一任务内多个批次克隆共享它，让等待随任务进度增长。

最后看 `next_capped` 如何改变这条轨迹。若上表的调用点换成复制模式清单管理器，每次等待都被截到十秒：第 3 步的 2800ms 不变，第 4 步的 3200ms 也不变；但若某次采样命中 32000ms 的窗口且比率为 0.9，原始等待 28800ms 会被截成 10000ms。截断让复制写入的最坏延迟有界——法定写入不必为一个慢副本等太久，可以更快切到下一个副本或报失败。代价是若存储真的需要更长的恢复期，截断后的重试会提前撞上仍不可用状态，多消耗几次请求。这是延迟敏感路径与吞吐导向路径在退避策略上的根本分歧。

## 关键取舍

### 用流逝时间而不是重试次数作自变量

传统指数退避的第 n 次等待是固定的 2 的 n 次方秒；这里的窗口正比于从构造起的绝对时间。好处是"停机多久就还多久的债"直接由公式保证，不需要猜测重试次数与停机时长的对应关系；代价是长跑进程里一个新建的退避器若经历短暂失败，第一次等待就可能很长——因为它把从构造时刻起的整个正常运行期都算进了 `elapsed`。

### 用哈希时间而不是维护随机状态

`RandomState::new().hash_one(Instant::now())` 无需在结构体里放 RNG 状态，`Clone` 也简单。代价是每次都要新建哈希器、做一次哈希，比读一个伪随机数生成器略贵——相对于一次对象存储往返，这点开销可以忽略。

### 随机比率放在 `[0,1)` 而不是固定中值

允许等待短至零，让部分重试能立刻探测恢复；代价是少数客户端可能几乎不后退，在极端拥塞下多打几次请求。整体上仍比同步重试风暴好得多，因为采样是独立均匀的。

### 封顶放在调用方而不是结构体

`ExponentialBackoff` 只有 `next_capped` 这一处通用封顶，业务侧（600 秒总截止、10 秒复制上限）各自定义。好处是同一个退避器能适配延迟敏感度不同的路径；代价是上限散落在多个调用点，改一处不影响另一处，阅读代码时要逐个确认。

## 边界与常见误解

**误解一：以为这是经典的 1/2/4/8 秒指数退避。** 不是。等待窗口正比于从 `start` 起流逝的时间乘吞吐/余量比率，再乘随机因子；实际等待不单调递增。

**误解二：以为 `next()` 每次都返回相同值。** 每次都用 `Instant::now()` 重新哈希采样，同一时刻的两个调用者也会因为构造时间不同而得到不同窗口。这正是防重试风暴的关键。

**误解三：以为 `Clone` 会重置退避窗口。** 不会。`#[derive(Clone)]` 原样复制 `start`，克隆出的实例从原始构造时刻算起。长任务里批量克隆共享同一个起点，越往后等待越保守。

**误解四：以为 `next_capped` 限制了总重试次数。** 它只截单次等待。重试次数由调用方的循环与计数器决定——`Garbage::load` 是三次，GC 删除是总时长 600 秒。

**误解五：以为倍率越大越好。** 倍率 `throughput / reserve` 越大，恢复期还债越猛，但重试也越慢。`new(1000.0, 100.0)` 的倍率是 10，远大于默认的 1.33；选错参数会让系统恢复迟钝。

**误解六：以为随机因子是固定的哈希值。** `RandomState::new()` 每次调用都新建，种子来自系统随机源，同一个 `Instant` 在不同调用中也会得到不同哈希——不存在"某个时刻固定对应某个退避值"。

**误解七：以为 `ThrottleOptions` 的批大小与批间隔也参与退避。** 不参与。`From` 转换只取 `throughput` 与 `headroom`；`batch_size_bytes` 与 `batch_interval_us` 用于攒批，是另一条路径。

**误解八：以为退避器判断错误是否可恢复。** 它不判断。文件头注释的范式里，`e.is_recoverable()` 由调用方检查，退避器只在被告知"要重试"时提供等待时长。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/wal3/src/backoff.rs` | `ExponentialBackoff` | 三字段退避器，模块头注释写明积分洞察 |
| `rust/wal3/src/backoff.rs` | `next` | 算恢复窗口、哈希随机采样、返回等待时长 |
| `rust/wal3/src/backoff.rs` | `next_capped` | 在 `next()` 之上加单次上限 |
| `rust/wal3/src/backoff.rs` | `MANTISSA_DIGITS` | f64 尾数位数，作随机比率的归一化分母 |
| `rust/wal3/src/lib.rs` | `ThrottleOptions` | 提供 throughput 与 headroom 两个配置旋钮 |
| `rust/wal3/src/lib.rs` | `From` | 把 `ThrottleOptions` 转成退避器 |
| `rust/wal3/src/gc.rs` | `Garbage::load` | 读垃圾文件失败时退避重试，三次上限 |
| `rust/wal3/src/interfaces/s3/mod.rs` | `uncached_snapshot_load` | 快照读取失败时退避重试 |
| `rust/wal3/src/writer.rs` | `delete_paths_in_batches` | 删除失败时退避，单次与总时长双重 600 秒上限 |
| `rust/wal3/src/interfaces/repl/manifest_manager.rs` | `next_capped` | 复制模式统一封顶十秒 |

## 参考

- [Chroma 官方源码仓库](https://github.com/chroma-core/chroma)：`rust/wal3/src/backoff.rs` 中本页所有符号的出处，以及模块头的积分洞察原文。
- [AWS：指数退避与抖动](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/)：为什么固定退避会导致重试风暴，以及随机抖动的一般做法。
- [Rust Instant 文档](https://doc.rust-lang.org/std/time/struct.Instant.html)：`Instant::now()` 与 `elapsed()` 的单调时钟语义。

## 与主核 / AI 的关系

主核的后台重试多用固定间隔或简单的次数退避，因为故障域单机、恢复可预测。Chroma 的退避器把"吞吐余量"直接编码进等待公式，面向对象存储这种共享、多租户、限流不可预测的故障域。对照这一页，五条工程启示：

1. **把容量预算写进重试公式。** 等待时长不是拍脑袋的常数，而是"停机损失 ÷ 预留余量"的显式结果。agent 设计重试时，先定义系统的容量预算，再从预算推导等待，比调常数更可解释。

2. **随机化是并发安全的低成本手段。** 每次独立采样让重试时刻铺开，不需要分布式协调。agent 编排多个并行任务的重试时，加入抖动比试图让它们排队更简单也更稳健。

3. **区分"等多久"与"要不要等"。** 退避器只算时长，可恢复性由调用方判断。给 agent 设计工具重试机制时，把决策与计算分成两个模块，比塞进一个函数更容易测试与复用。

4. **上限要贴着业务语义放。** 复制写入十秒、GC 删除六百秒，同一算法因路径而异。agent 用通用组件时，业务侧上限应显式写在调用点，不要指望通用组件内置一个"合适"的默认值。

5. **测量起点决定退避强度。** `start` 是构造时刻而非失败时刻，长跑任务的等待会随时间放大。agent 若是长驻进程，要明确退避器的生命周期——频繁新建会丢失历史信息，永不重建则会越等越久。
