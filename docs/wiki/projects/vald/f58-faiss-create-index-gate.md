---
project: vald
feature: faiss-create-index-gate
title: Faiss 的 CreateIndex：删、缓冲、训练门槛与 Add 四段推进，小批量写先暂存
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [faiss, CreateIndex, CreateAndSaveIndex, update, delete, insert, removeBuffered, resetTrainState]
  - path: pkg/agent/core/faiss/service/faiss_test.go
    symbols: [Test_faiss_CreateIndex_doesNotApplyInsertsAfterPartialDeletes, Test_faiss_CreateIndex_skipsNaNOrInfVector, newBufferingFaiss, doneDuringDeletePhaseCtx]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [RangePopInsert, RangePopDelete]
  - path: pkg/agent/internal/kvs/kvs.go
    symbols: [BidiMap, Get, Set, Delete]
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Train, Add]
---
# Faiss 的 CreateIndex：删、缓冲、训练门槛与 Add 四段推进，小批量写先暂存

## 先讲个场景

用户往一个刚起来的 Faiss 节点里不断写入向量，每条插入只进了接收队列；节点定时或由外部触发一次建索引。第一轮只来了三五条，远不足以让 IVF 的粗量化器与乘积量化码本收敛出有意义的结果；如果服务层非要把它们压进正式索引，训练失败之后每轮都会原地打转。现在的做法是把这几条先放进一块内存缓冲里：本轮能做的删除照常做，缓冲照做，但没到训练门槛就**不调用** `Train`，也只会在已经训练过的前提下才把缓冲交给 `Add`。于是同一条“建索引”路径可能出现两种结局——有的轮次只把数据攒在内存里，有的轮次跨过门槛，训练成功后立刻把攒下的整批向量加入核心。这一页沿着 `CreateIndex` 从进门到收尾的四个阶段，看每个阶段在什么前提动作、什么条件下停下、停下来之后哪些状态留下来等下一轮继续。

## 一句话职责

`CreateIndex` 是 Faiss 服务层的建索引驱动：它按固定次序跑删除队列、把插入队列落进本地缓冲、按训练门槛决定是否 `Train`、只在 `isTrained` 为真且缓冲非空时调用 `Add` 并清空缓冲，最后把执行次数加一；未到门槛的轮次也正常返回，缓冲原样留给下一轮。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-create-machine" data-kind="step-machine" data-title="删除相、插入缓冲、训练门槛、加向量：四步推进与停止点"></figure>

把 `CreateIndex` 的主体按语句顺序摊开，就是一条没有回退的流水线。它先确认确实有未提交的工作，再做一次只允许一个执行者的登记；等待没有别的建索引与保存在跑之后，拿 `cimu` 并把 `indexing` 置真。之后依次是：从删除队列按时间戳弹出待删项；从插入队列按时间戳弹出待插项写入缓冲与 `kvs`；拿缓冲条数与 `max(nlist, 2^m) × minPointsPerCentroid` 比较决定是否 `Train`；最后在 `isTrained && len(addVecs)>0` 时 `Add`。四段之间没有“回流”：本轮没训练成功的缓冲不会被这一轮再处理，只能等下一次调用从第一段重新走起。

“先删后插、缓冲、训练、Add”这个次序之所以对，根子在 Faiss 服务层维护的两套编号上。删除队列里的编号已在 `kvs` 映射和（或）核心里有对应标签；插入队列里的新向量要先在本地注册一个内部标签、写进映射，才可能在后面的阶段被训练与加索。若先处理插入再处理删除，更新事件的两半就该以“插入已生效、删除还在队列里”的状态离开本轮，后续再做删除时映射里的时间戳已经属于新对象，删除相会把旧标签的移除当成过时动作而跳过，旧标签就长期留在核心里并占用查询结果位。按删除在前，删除半先摘掉旧标签，插入半再挂上新标签。每一段内部也是一个完整的小流程：删除相一项有三种去向（跳过、摘缓冲、删核心），插入相先查重再筛坏值再追加并登记映射，训练相只有“过门槛且成功”才会翻转标志，加向量相只在标志为真时动核心。下面先看这些判断依赖哪些状态，再逐段读实现。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-faiss-create-states" data-kind="arch-layers" data-title="同一批向量在建索引过程中的位置：队列、待加缓冲、kvs、核心索引"></figure>

`CreateIndex` 动到的状态分布在四个容器与一组标量里。下表按“状态放在哪、谁写它、进入核心前后是什么样、什么时候清空”四列把它们排开；读这张表时可以拿一条 UUID 从左往右对照，看它在每个位置留下的是 UUID、内部编号还是向量本身。两条队列 `vq` 各有插入与删除两个子队列；本地缓冲是 `addVecs`（浮点池，每 `dim` 个一类）、`addIds`（与之一一对应的 `int64` 标签）与 `addLen`（条数的原子镜像）；`kvs` 是 UUID 与内部编号之间的双向映射；核心里已经训练的索引拿着另一批 `int64` 标签。`cimu` 在写入流程中保护的是缓冲数组的改写；`fmu` 保护 `fmap`（删除失败、待重试的编号表）；`icnt` 是插入时下一个要分配的内部编号。状态的另一个维度是 `indexing` 与 `saving` 两个原子标志：前者为真期间 `Search` 与写请求都在入口被拒绝，所以 `CreateIndex` 持有的这段互斥不是靠调用方自觉，而是由其他入口主动让路。下表把某一时刻各处的形态放在一起，帮助理解“缓冲里有没有、训练没训练过、核心里有没有”是三个独立的问题。

| 状态的位置 | 谁写它 | 进入核心前 | 进入核心后 | 回退或清空时机 |
| --- | --- | --- | --- | --- |
| `f.vq` 插入子队列 / 删除子队列 | `InsertWithTime`、`delete` 等写入口 | 待处理 | 处理完弹出 | 确认应用后弹出；取消或出错可能留下 |
| `addVecs`、`addIds`、`addLen` | 插入相追加、删除相 `removeBuffered` 摘除 | 有值 | `Add` 成功后置空或归零 | `Add` 成功后整体清空；失败或不足门槛保留 |
| `f.kvs` | 插入相 `Set`、删除相 `Delete` | 已登记新 UUID | 仍在 | 删除成功即时摘掉；`Set` 覆写旧标签前先摘旧项 |
| 核心 `f.core` 的索引 | `Train` 设定量化器，`Add` 追加 | 未含此批 | 含此批 | 只经 `core.Remove` 摘除 |
| `isTrained`、`trainSize` | `Train` 成功后 | 假 | 真，记录样本数 | 仅 `load` 时 `resetTrainState` 清零 |
| `nocie` | `CreateIndex` 每次成功返回前 `Add(1)` | — | — | 不递减；`SaveIndex` 看它判断是否需落盘 |

`addLen` 的用途是先于锁做一次廉价的“有没有活干”的判断：入口处不取 `cimu`，直接读 `IVQLen + DVQLen + addLen.Load()`，为零就返回 `ErrUncommittedIndexNotFound`。真正进入主体之后会重新计算一次，此刻用 `len(addVecs)/dim` 代替 `addLen` 来数缓冲（两处都以条数为单位），同样为零也返回同一错误；在此之前还会检查 `ctx.Err()`，已取消的上下文不让本轮启动。这个区分很关键：判断“空不空”用的是每轮开头读到的长度，之后对缓冲的追加不会回头改写这个判断。

## 怎么实现的

### 前置：空检查与单执行者登记

函数一开始用 `vq.IVQLen() + vq.DVQLen() + int(addLen.Load())` 算 `ic`，为零直接返回 `ErrUncommittedIndexNotFound`。非零则 `wf := f.wfci.Add(1)` 做一次占位：若加完大于一，说明已有另一个 `CreateIndex` 在跑或排队，本次把计数减回去（`Add(^uint64(0))`）并返回 nil——**并发的第二次调用被静默忽略**。占位者随后进入等待循环，只要 `IsIndexing() || IsSaving()` 就 `runtime.Gosched()` 并每 100 毫秒醒一次看上下文；等待结束或取消都把 `wfci` 减回。取消时返回 `ctx.Err()`。占位者和等待者都退出后计数清零，才允许下一个调用进入。

### 加锁与二次空检查：与 Remove/Save 串行

等完空闲状态，函数才 `f.cimu.Lock()` 并 defer 解锁；紧接着 `f.indexing.Store(true)` 并 defer 置假，另有 `defer f.gc()` 在按配置启用主动 GC 时触发一次回收。此时记下 `now := time.Now().UnixNano()` 作为本轮时间基准。然后**再次**计算 `ic = vq.IVQLen() + vq.DVQLen() + len(f.addVecs)/dim`，若为零返回 `ErrUncommittedIndexNotFound`；若 `ctx.Err()` 非空直接返回。两份检查之间有等待的间隔，期间别的轮次可能把队列与缓冲都消费完了，所以锁内要复查一次，且必须用实际缓冲长度而不是可能滞后的 `addLen`。`cimu` 同时也被删除、插入等写入口持有，因此从这里开始到返回，缓冲与映射只由本轮改写。`length` 与 `addLen`、`icnt`、`nocie` 这些计数都不是记录本身：它们可以帮助判断“是否有活干”或“是否需要落盘”，但真相分别在队列、两条缓冲数组和核心索引里；阅读时每遇到一个 if 条件，先确认它读的是哪一个。还有一个容易忽略的对应关系：`addVecs` 的长度始终是 `len(addIds) * dim`，训练与加向量的条数都靠 `len(addVecs)/dim` 推出；`addIds[i]` 与 `kvs` 中某个 UUID 指向的编号相等，而 `kvs` 里的编号类型是 `uint32`、缓冲里的是 `int64`。摘掉缓冲条目、替换旧映射、把缓冲写进核心，三件事都靠这组对应关系对齐；一旦哪一步只改了一边，后续按长度算出的条数或逆映射就会指向不存在的标签。

`addLen` 还有一层容易混淆的地方：它记录的是当前尚在缓冲中的条数，由插入相的追加加一、删除相摘除时减一、加向量成功后归零共同维持；它不是“本轮新追加了多少条”，也不是“一共写进来过多少条”。用 `addLen` 做入口初筛只能回答“现在缓冲里是不是有东西”，真正的门限判断用的是浮点池长度除以维数。至于 `nocie`，它记录的是已完成的建索引执行次数，与上面的条数毫无关系，只被保存路径用来判断是否有新的代次值得写盘。最后，`icnt` 在每次插入相对新条目登记时递增，删除时不会回退，因此某些内部编号已经不在任何映射或缓冲里；这种“编号留下了但没人引用”的状态是正常的，`max(f.Len(), icnt)` 在查询路径上的保守其实是针对它。

因此“数据形状”不是一张静态的表，而是一套由各阶段共同维持的配对关系：队列里的每一项带着 UUID、时间戳和（插入时的）向量；缓冲里的每一格只看得到编号与浮点，不看得到 UUID；`kvs` 反过来记着 UUID 到编号与时间戳。一个人按 UUID 提问“它现在在哪”，答案可能是在插入队列、在待加缓冲、在核心索引，或者根本不在。建索引四段恰好就是把这三种位置之间的迁移登记下来。

### 删除相：按时间戳弹出，三种去向

第一段用 `f.vq.RangePopDelete(ctx, now, callback)` 遍历删除子队列中时间不晚于 `now` 的项，回调对每项做三件事之一。若 `f.kvs.Get(uuid)` 还在且它的时间戳 `kts` 晚于这次删除的时间戳 `dts`，说明有更新的对象，跳过删除（回调返回 false，该项不弹出，留在队列里）。否则调用 `f.kvs.Delete(uuid)` 取回旧编号 `oid`；取不到说明对象本来就不在，记一条告警后视同处理完。取到了就把 `dcnt` 加一：先尝试 `f.removeBuffered(int64(oid))`；如果这个标签正躺在尚未加入核心的缓冲里，就地摘除，**不调用** `core.Remove`。不在缓冲里才 `f.core.Remove(1, []int64{int64(oid)})` 从核心删；如果核心返回错误，服务把该 `uuid → oid` 记入 `fmap` 供后续（例如 invalid 文件的写出）追踪，回调仍返回 true 让队列前进，不会因为个别底层失败把整段删除卡死。

`RangePopDelete` 在上下文取消时会提前停止，所以这一段结束后要检查 `skipped := ctx.Err()`。`dcnt` 为零而上下文已取消时，函数直接把它返回，删除、插入、训练都不做。已有删除被应用时则只跳过下一段插入——原因在注释里写明：删除只应用了一半时再应用插入，会把某次 `Update` 的插入半提前灌进映射，删除半还在队列里，之后就可能把刚写入的新映射删掉或把旧标签留成孤儿。测试 `Test_faiss_CreateIndex_doesNotApplyInsertsAfterPartialDeletes` 构造了先删后插的成对更新，用 `doneDuringDeletePhaseCtx` 在删除相中途取消，断言插入队列一条不减、旧映射未被新编号覆盖；再用一个活的上下文调一次 `CreateIndex`，队列清空，每条 UUID 得到新时间戳与对应缓冲向量。

### 插入相：先去看有没有更新的，再筛掉坏向量，最后才落缓冲

没有取消时进入 `f.vq.RangePopInsert(ctx, now, callback)`。对每一项：若 `kvs.Get(uuid)` 命中且现有时间戳 `kts >= timestamp`，这次插入不比已登记的更新，跳过（返回 true 弹出）。否则用 `algorithm.HasNaNOrInf` 检查向量，含 NaN/Inf 的记告警并跳过，不进缓冲也不进映射。通过后依次 `addVecs = append(addVecs, vector...)`、`addIds = append(addIds, int64(f.icnt))`、`addLen.Add(1)`，再 `f.kvs.Set(uuid, uint32(f.icnt), timestamp)` 并 `atomic.AddUint64(&f.icnt, 1)`。若这一 `Set` 是覆盖一个已经存在的旧对象（`exists` 为真且拿回了旧编号 `ooid`），还要先尝试 `removeBuffered(int64(ooid))` 摘掉缓冲里的旧标签，未命中才 `core.Remove`。最后在 `fmu` 下如果 `fmap` 里有这个 `uuid` 就删掉，因为较新的插入已使旧的待删记录失去意义。

这一段的缓冲是“追加”，不是“替换整个缓冲”：上一轮没到门槛留下的条目仍在 `addVecs/addIds` 里，`addLen` 是之前的计数加本批。多条被跳过的项（过旧、NaN/Inf）只让缓冲增长得更慢，不会出错。`Test_faiss_CreateIndex_skipsNaNOrInfVector` 验证坏向量既不进缓冲也不进映射，同一批的有效向量不受影响。

### 训练门槛：max(nlist, 2^m) 与每质心最少样本数

插入相之后计算 `max := f.nlist` 与 `int(math.Pow(2, float64(f.m)))` 中的较大者，再与 `minPointsPerCentroid`（值为 39）相乘得到所需条数。条件 `!f.isTrained.Load() && len(f.addVecs)/f.dim >= max*minPointsPerCentroid` 为真才调用 `f.core.Train(len(f.addVecs)/f.dim, f.addVecs)`，训练的样本就是**整个当前缓冲**，包括之前若干轮暂存下来的。`Train` 返回 nil 后把 `isTrained` 置真，并将 `trainSize` 设为 `len(f.addVecs)/f.dim`。返回错误则记日志并把错误返回给调用方——训练没有成功，这一轮到此结束。

<figure class="wiki-viz" data-viz="vald-faiss-create-skip" data-kind="flow-chart" data-title="未到门槛：跳过 Add，缓冲原样留到下一轮"></figure>

满足这个门槛的典型情形有两种：核心里一条都还没有，且此前轮次攒下的缓冲加上本轮新插入首次跨过门槛；或者训练在后来的轮次里始终没成功，缓冲不断增大直至再次尝试。它不包括“已经训练过了所以直接训练”这种情况——`!f.isTrained.Load()` 已经把它排除。未训练的缓冲越多，单次训练要消化的样本也越多，训练调用本身是同步的、发生在 `cimu` 与 `indexing` 之内，因此跨过门槛的那一轮恰好是阻力最大的那一轮。若 `Train` 因数据原因失败，错误直接返回，缓冲保留；下一次成功插入后到达这里，仍会用更大的整批缓冲再试。

条件为假的原因有三种，代码没有区分：还没训练且不够条数、已经训练过（无论条数多少）都是正常路径，第三种是 `dim` 配置异常导致除法结果克制得比门槛还小或归零。最终效果都是不调用 `Train`。没到门槛时函数不会在这里返回错误：它继续到下一段，只是下一段的条件也不成立，于是走到函数末尾 `f.nocie.Add(1)`、返回 `skipped`（正常为 nil）。这意味着一次没训练任何东西的 `CreateIndex` 也是一次成功的执行，计数加一。

### 加向量：条件满足才把整批送进核心

紧接着是 `if f.isTrained.Load() && len(f.addVecs) > 0`。`isTrained` 是本轮稍早（或以前某轮）训练成功后置真的，所以同一轮里刚训练的缓冲会立刻进入 `f.core.Add(len(f.addVecs)/f.dim, f.addVecs, f.addIds)`。`Add` 返回 nil 后，`f.addVecs = nil`、`f.addIds = nil`、`f.addLen.Store(0)` 一并重置，日志里记下 `ntotal`。若 `Add` 返回错误，`return err` 之前的这些清空都不会执行：整批缓冲留待下一次重试，但要注意 `icnt` 在插入相已经前进，映射与缓冲的旧对应关系没有被撤销，下一次再调 `Add` 前还可能追加新的缓冲，导致失败批次与新批次一起发送。

### 收尾：代次计数与返回值

训练、加向量两段只要没有返回错误，流程就会落到 `f.nocie.Add(1)`，然后 `return skipped`。`nocie` 是给 `SaveIndex` 判断是否需要把这一代写盘用的信号：没到门槛的一轮也会让它加一，因此保存路径能注意到这一轮的删除或映射变化。`skipped` 只在删除相中途取消且已有删除被应用时非 nil；此时函数已经完成了训练/加向量（如有），返回值却是 `context.Canceled` 一类的错误。`CreateAndSaveIndex` 会把这一错误放行（与 `ErrUncommittedIndexNotFound`、`DeadlineExceeded` 一样特判）而不调用 `SaveIndex`；被推迟的保存留到之后成功的 `CreateIndex` 或调用方再次触发。

### 锁与并发：indexing 标志让查询避开建索引窗口

从 `f.cimu.Lock()` 到返回，`indexing` 一直是真。`Search` 的入口第一句便检查 `f.IsIndexing()`，为真时立刻返回 `errors.ErrCreateIndexingIsInProgress`，所以普通查询不会看到缓冲正被改写、核心正被 `Train`/`Add` 修改的半成品状态。`insert` 最终只是把写请求压入 `vq` 的插入子队列（`PushInsert`），`delete` 压入删除子队列，本身都不触碰缓冲。`From`/`GetObject` 走 `memstore` 读 `kvs` 与 `vq`，所以处于“已从队列弹出但还在缓冲”的条目，能按 UUID 查到，却不会被 `Search` 命中。`Exists` 调用的 `memstore.Exists(f.kvs, f.vq, uuid)` 同时覆盖映射与队列，所以刚写完还没来得及建索引的 UUID 在它看来同样存在。等待循环在加锁之前检查 `IsIndexing() || IsSaving()`，说明一个新 `CreateIndex` 不会在前一轮已置 `indexing` 之后、释放 `cimu` 之前挤进来；唯一值得推敲的窗口是另一个调用已经通过了等待检查，但还没走到 `indexing.Store(true)`——这段时间由 `cimu` 的互斥与锁内复查的空判断兜住，后者会看到工作已被前一个消费而返回。

### 队列与缓冲：容量从哪来

两条队列在 `vq` 里各自带锁与内部存储，`IVQLen`/`DVQLen` 只报条数，不保证与本轮时间基准对齐；缓冲不需要预留容量，`append` 与切片缩短让它随写入与摘除伸缩，被摘掉的尾部槽位只是留在底层数组里不再计入长度。`RangePopDelete` 与 `RangePopInsert` 的契约是“回调返回 true 才从队列弹出该项”，所以跳过（时间戳不新、坏向量、kvs 查无此项）的项不会留在队列里重复出现，而因取消提前结束的项全部保留。理解这三点——队列弹出、缓冲伸缩、回调返回值——比记住任何一个字段名更能解释为什么下一轮看到的队列与缓冲长度会是这样。

### 训练相与加向量相拆成两段读

训练段只做一件事：条件成立时用整批缓冲调用 `core.Train(nb, addVecs)`，成功就翻转 `isTrained` 并记下 `trainSize`。加向量段也只做一件事：`isTrained` 为真且缓冲非空时调用 `core.Add(nb, addVecs, addIds)`，成功就清空三条缓冲状态。两段相邻但没有合并成一个“够门槛就训练并加入”的封装，是因为 `isTrained` 在两者之间被读写：训练段之后立刻重新读它，而不是沿用训练前的值；这样“本轮 Train 成功”会立刻让加向量段成立，而“本轮 Train 失败”在返回错误前不会走到加向量段。读代码时把这当成一次显式的状态传递，就能明白为什么同一轮里能 Train 后马上 Add，而单独走到加向量段时又不需要再次训练。

### 异常出口与 `skipped` 的传播

函数里 `return err` 的位置有三类：`Train` 失败、`Add` 失败、以及删除相后“已取消且已有删除被应用”时最终返回 `skipped`。前两类是实打实的错误，调用方应按失败处理并可以重试；第三类返回的是 `context.Canceled` 或其他上下文错误，但它已经完成了部分删除、乃至可能的训练与加向量，属于“有进展但被中断”。对这种返回值的处理不在 `CreateIndex` 内部，而在调用它的路径：`CreateAndSaveIndex` 把上下文错误当作“建索引结束，不必保存”放行，后续的 `SaveIndex` 会被跳过——已经应用的删除与新增核心向量要等到下一次成功触发或外部显式保存才落到磁盘。因此看到取消错误不等于本轮毫无效果，只表示这一轮的引用位置与持久化会分两步前进。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-faiss-create-matrix" data-kind="matrix-grid" data-title="已训练状态、缓冲有无、取消后是否已有删除应用，三种条件的组合"></figure>

设想一个刚完成初始化、还没训练的空 Faiss 服务，`nlist` 与 `m` 使门槛为 6 条。第一轮开始前用户写入 3 条并删除 1 条（原先没有这条，删除只入队）。调 `CreateIndex`：入口读到插入队列 3、删除队列 1，非空，占位成功、等空闲后加锁。删除相处理那条删除，`kvs.Get` 未命中，告警后弹出；`dcnt` 为 0。接着插入相把 3 条依次追加：`addIds` 得到 0、1、2，`addVecs` 有 3 段，`addLen=3`，`kvs` 里是三个 UUID 到各自编号，`icnt=3`。门槛判断 `len(addVecs)/dim = 3 < 6`，不调用 `Train`。加向量条件 `isTrained` 为假，不调用 `Add`。收尾 `nocie` 加一，返回 nil。谱面上：核心仍是空索引，训练状态仍为假，但这 3 条已不在插入队列里，而在缓冲中。`IVQLen` 变零、`DVQLen` 变零，`addLen` 为 3。

第二轮开始前用户再写 3 条（这轮不删）。入口读 `IVQLen=3`、`addLen=3`，非空。加锁、置 `indexing`，时间基准更新；删除子队列为空，`dcnt=0`、无取消，进入插入相追加这 3 条：`addIds=[0,1,2,3,4,5]`、缓冲 6 段、`addLen=6`、`icnt=6`。门槛判断 `6 >= 6` 成立，`core.Train(6, addVecs)` 用全部 6 条训练；成功后 `isTrained=true`、`trainSize=6`。紧接着加向量条件成立，`core.Add(6, addVecs, addIds)` 把这 6 条放进核心；成功后 `addVecs=nil`、`addIds=nil`、`addLen=0`，`nocie` 再加一，返回 nil。两轮共用同一条路径，区别只在门槛判断的结果；第一批用来训练和加入的，是第二轮时缓冲里的全部 6 条，而不是只送了 3 条。

第三轮，用户更新其中一条：`update` 先调用 `f.delete(uuid, t, true)` 把删除压入删除子队列，再把时间戳加一调用 `f.insert(uuid, vec, t, false)` 压入插入子队列（`t` 为最大整数时会在删除发生前就被拒绝）。本轮删除相里 `kvs.Get` 命中的对象时间戳早于这次删除，于是 `Delete` 返回旧编号，`removeBuffered` 找不到（它已在核心），调用 `core.Remove` 删旧；插入相里新时间戳比现存新，追加新编号到缓冲、`kvs.Set` 把 UUID 指向新编号，然后 `icnt` 加一；旧编号已从映射消失，`exists` 为假所以不会再尝试删旧。阈值判断 `!isTrained` 为假，跳过 `Train`；`isTrained` 为真且缓冲非空，`Add` 只提交新的一条，清空缓冲，`nocie` 加一。如果同一轮里插入相的新向量是 NaN，它被筛掉：映射仍指旧对象、旧对象已删，于是这个 UUID 查不到了——这是过滤与更新组合时的后果，应由上层按校验拒绝不合法的更新，而不是依赖建索引路径补救。

再看取消：假设第二轮删除相刚删除一个旧编号后 `ctx` 就到期了。`RangePopDelete` 提前停，`dcnt` 为 1，`skipped` 非空。插入相被整段跳过，更新里配套的“新插入”仍留在队列。但此前已有的缓冲（比如第一轮留下的 3 条）仍会经过门槛与加向量：到门槛则训练并加入，未到则原样保留。收尾 `nocie` 加一让这轮已应用的删除与可能的 `Add` 能被保存；函数返回 `context.Canceled`。下一轮用新的上下文时，删除相从剩余删除继续，插入相会把之前留在队列的“新插入”加上这期间的新写入一并处理。

## 关键取舍

- **把数据留在缓冲而不是硬塞进核心。** 未到门槛直接跳过 `Train`/`Add` 并保留缓冲，使得小批量写入可以积累多轮才触发一次训练；代价是这些条目的 UUID 已在 `kvs` 里可查、`Exists` 返回真，但搜索不到它们，应用必须把“已接收”与“可检索”分开。
- **训练门槛用两条下界中较大者乘 39。** `max(nlist, 2^m) × 39` 保证每个粗量化质心大致有足够训练样本，两种索引结构（IVFPQ 的倒排列表数与 PQ 码本数）都覆盖；代价是门槛之外的轮次全部要等下去，且门槛按 `len(addVecs)/dim` 整数除，维数异常时会悄悄算成零。
- **删除在插入之前，且取消后不补做插入。** 这个固定顺序让成对更新保持“先摘旧标签、再挂新标签”；取消时宁可不处理插入也要保住这个不变式，删除已应用的效果则靠仍然执行收尾来保存。
- **清空只在 `Add` 成功后。** 成功返回就重置 `addVecs/addIds/addLen`，不允许同一批重复加入；失败返回就原样保留，让下一次重试，但重试时可能面对的是已被追加过新内容的更大批次。
- **`indexing` 置真期间不对外搜索。** 用拒绝查询换一致性：`Search` 不等待建索引，而是立刻返回正在索引的错误。这一窗口能随着批量变大而变长，尤其门槛跨过后 `Train` 与 `Add` 都在其中。

## 边界与常见误解

- **“先删后插”不等于两段都一定执行。** 上下文在删除相中途取消时有已应用删除时插入相会被跳过；入口处 `ctx.Err()` 非空则本轮连删除都不开始。删除数为零且上下文已取消时函数直接返回取消错误，不留任何计数变化。
- **没到门槛的 `CreateIndex` 不是失败也不是空操作。** 它返回 nil 并让 `nocie` 加一：删除、映射与缓冲里的追加都已落实，只是没有新向量进入核心与训练状态。`ErrUncommittedIndexNotFound` 只在入口读到的三项与锁内复查都为零时出现。
- **NaN/Inf 与旧时间戳被跳过，但它们的“从队列里消失”并不表示包含它们的更新已完整应用。** 修好向量或提交更新的调用方需要重新插入；建索引路径把它们当噪声丢弃。
- **`Add` 成功后缓冲是整体清空，不是把已提交的部分剪掉。** 成功即全部入核心；失败则一条都不清，包括此前轮次留在缓冲里、早已被训练过的那些——它们会在下一次重试时与新追加的一起再次送入 `Add`。
- **核心 Add 的参数是缓冲里的内部编号，不是 UUID。** `addIds` 存的是 `int64(f.icnt)`，与 `kvs.Set(uuid, uint32(f.icnt), timestamp)` 配对；逆映射回 UUID 由查询路径关心。
- **并发的第二次 `CreateIndex` 被直接忽略而非排队执行。** `wfci` 占位后的并发者返回 nil，它并没有自己的轮次；工作要等后续的调用（例如定时器下一次触发）才会被处理。

## 源码落点

| 路径与符号 | 对应动作 |
| --- | --- |
| `pkg/agent/core/faiss/service/faiss.go`：`CreateIndex` | 入口空检查、占位等待、加锁、删除相、插入相、训练门槛、加向量与清空、收尾计数 |
| `pkg/agent/core/faiss/service/faiss.go`：`removeBuffered` | 删除相与插入相摘除缓冲中的旧标签，尾部交换并同步 `addLen` |
| `pkg/agent/core/faiss/service/faiss.go`：`CreateAndSaveIndex` | 建索引后对未提交索引、取消、超时放行保存，其余错误返回 |
| `pkg/agent/core/faiss/service/faiss_test.go`：`Test_faiss_CreateIndex_doesNotApplyInsertsAfterPartialDeletes`、`Test_faiss_CreateIndex_skipsNaNOrInfVector`、`newBufferingFaiss`、`doneDuringDeletePhaseCtx` | 取消后不应用插入且下一轮继续、坏向量过滤、测试夹具与取消时机 |
| `pkg/agent/internal/vqueue/queue.go`：`RangePopDelete`、`RangePopInsert` | 按时间戳弹出、取消时提前停止的队列遍历 |
| `internal/core/algorithm/faiss/faiss.go`：`Train`、`Add` | 核心训练与加入，成功/失败如何体现为 error |

## 参考

- [Faiss 服务的 CreateIndex](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)
- [建索引与缓冲的测试](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss_test.go)
- [处理插入删除的 vqueue](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/vqueue/queue.go)
- [Faiss 核心的 Train 与 Add](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/faiss.go)

## 与主核 / AI 的关系

对增量写入为主的向量检索服务来说，建索引必须承受“写入速率不均匀”的现实：一批批小写入积累、某一次触发时集中训练与加索。这一页展示的是用内存缓冲加训练门槛把这个过程分成可重复步骤的实现，以及删除、更新与取消在步骤边界上的处理方式。对 RAG 等线上应用，可借鉴的是把“接收”“待训练”“已可检索”三态在监控中分开，并知道一轮 `CreateIndex` 成功并不代表本轮插入都已可查。A02 页覆盖索引结构与量化原理，这一页只讲服务层如何按时序与门槛驱动它们。
