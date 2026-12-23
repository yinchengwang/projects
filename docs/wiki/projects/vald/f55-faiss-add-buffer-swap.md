---
project: vald
feature: faiss-add-buffer-swap
title: addVecs 缓冲与 removeBuffered：用尾部交换摘掉尚未入索引的向量
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [faiss, CreateIndex, removeBuffered, Insert, Update, delete]
  - path: pkg/agent/core/faiss/service/faiss_test.go
    symbols: [stubCore, Test_faiss_CreateIndex_deleteBuffered, Test_faiss_CreateIndex_newestWins, Test_faiss_CreateIndex_skipsNaNOrInfVector]
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Add, Remove, faiss]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [RangePopInsert, RangePopDelete, PushInsert, PushDelete]
  - path: pkg/agent/internal/kvs/kvs.go
    symbols: [BidiMap, Set, Get, Delete]
---
# addVecs 缓冲与 removeBuffered：用尾部交换摘掉尚未入索引的向量

## 先讲个场景

用户刚提交三条向量，服务成功接收后还没达到训练门槛。之后他删了其中一条，如果删除只按业务编号找到映射并从映射移除，这块本地浮点缓冲仍存着旧向量和标签。训练和 Add 真正完成后，一个没有任何 UUID 指向的标签留在近似索引里，查询逆映射便可能丢掉它。`removeBuffered` 把这个风险直接挡在未加索阶段：查找目标编号，以尾部元素填补空位，同步缩短 ID 和浮点数组。它不是新的搜索引擎，也不承诺任意业务并发下像数据库一样隔离；理解它能正确处理什么，要先看夹在两个队列与核心间的缓冲区。还要弄清谁维护映射与编号、谁保留数据段，以及下一次建索引能否从旧长度恢复正确配对。一个看似简单的空位回填，关系到之后待加向量与标签是否还能对应，也关系到没进入索引的数据能否被下层删除。

## 一句话职责

`removeBuffered` 在 Faiss 服务持有 `cimu` 时，从 `addIds` 对应的 `addVecs` 分段中摘出一个精确编号，采用 swap-remove 保持两条数组对齐并返回是否命中；它用于删除和替换旧标签，不改变已经加入核心的向量。如果被删的那条还没加入核心，没被本地数组摘除的旧浮点段可能在训练后被送去加索。若只通过 UUID 逆映射小心地过滤查询结果，代价是底层留下漂移的无主标签；若直接返回每个内部标签，就无法解释它们从哪里来。下文沿着数组中的目标编号，区分删除当前待加对象、删除已入索引对象与替换旧版本，观察谁搬了数据、谁清长度以及为什么未命中仍能找到另一条路径。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-buffer-layout" data-kind="array-segments" data-title="同一 dim 宽的浮点段：addIds[i] 对应 addVecs[i*dim:(i+1)*dim]"></figure>

**逻辑上一行记录，物理上两条平行数组。** `addIds []int64` 每格一个待加标签，`addVecs []float32` 每连续 `dim` 个 float 为一段。两条数组不是行优先的记录表，也不是把索引写进每一段里。对第 i 个标签，向量切片的左右边分别按 `i*f.dim` 和 `(i+1)*f.dim` 定，目标是让它们始终配对，而非让数组保持插入顺序。`addLen` 是这个缓冲条数的镜像；它不单独承载向量内容，也不能只改它来假装删除一个条目。

**命中意味着只调整本地缓冲。** 删除阶段先从 `kvs.Delete(uuid)` 取得其内部 `oid`，再把 `int64(oid)` 交给 `removeBuffered`。返回真时，该服务层写入不调用 `core.Remove`。插入阶段发现旧 UUID 项目还在时，先 `kvs.Set` 指向新项目，再用替换前的 `ooid` 尝试摘除。只有本地没有这个标签，才把旧项目交给底层。这样，一个被替换但从未真正加索的旧标签与已经入索引的旧标签就进入不同路径。

<figure class="wiki-viz" data-viz="vald-faiss-buffer-delete-diff" data-kind="state-diff" data-title="删除确认前后的两路：缓冲命中与底层 Remove"></figure>

**摘之后顺序改变，标签意义不变。** 其余条目的虚空位被最后一个元素补上；被搬来的 ID 和向量一起刷新到 i。既不重排前面的范围以保序，也不向 C 发删除或重新编号。调用者必须用新的物理下标查逻辑项目，绝不能在摘除后保留旧切片长度或不匹配的遍历位。如果原目标是末尾，源段与目标段相同，搬动不改变它，直接截短该位置即可。

## 数据结构长什么样

先看两组有不同用途的数据。`kvs` 的 `BidiMap` 负责把 UUID 和对象编号在两边互查，保存时间戳并约束业务查找；缓冲不提供同样的字典功能，只保存待加的那一批。查询某个 UUID 现在指向何处时，应去映射看；排除一个已经失去映射的编号是否会混进这个批次，才要按标签扫这段数组。把两者角色分清，就不会为一次删除误解为什么先改映射、再找浮点段。

以 `dim=2` 和三条待加记录为例，逻辑内容是 `(a, [a0,a1])`、`(b, [b0,b1])`、`(c, [c0,c1])`。底层分别看到 `addIds=[A,B,C]` 与连续 float `[a0,a1,b0,b1,c0,c1]`，`addLen=3`。目标 A 的向量不是切片中数字 A，而是在索引零处两段浮点之间；为了摘除两块数组都需要改变，只删 `addIds[0]` 会使第零段向量本来是 b 却在第一个标签的位置上变成 C，留下错配。

| 被删标签位置 | 搬来的标签 | 浮点范围实际变化 | 应理解为 |
| --- | --- | --- | --- |
| i=0，摘 A | 新 `addIds[0]=C` | 以 `c0,c1` 写回 `[a0,a1]`，裁去尾段 `[c0,c1]` | C 的项目随段搬到零位，不是 C 的标签变成 A |
| i=1，摘 B | 新 `addIds[1]=C` | 以 `c0,c1` 覆盖 `[b0,b1]`，裁到尾标 2 之前 | 前段 a 保持不变，C 从末位填补 |
| i=2，摘 C | 原地取 C 作为源 | 把尾段复制到自身再裁短 | 有效段仅剩 a、b；无需别处找替代项 |
| 没有命中 | 不搬 | float 与 ID 长度都不改；若输入结构不满足对齐，也不会扫描 | 不是读到一次失败就应继续强行修剪 |

有效不变量是 `len(addVecs) == len(addIds)*dim` 且 `addLen` 表示有效条数。函数用 `for i, id := range f.addIds` 扫描，第一个匹配即处理。若同一标签意外重复出现，它只去掉一个条目，不提供“按所有重复项全删”的接口约定；通常正常写入由唯一项目、KVS 和留号逻辑维持配对关系。最后一个条目被搬走后，底层数组可能保留原来的容量，长度才是本缓冲的有效范围。这里的 `len` 不表示底层是否已经扩容，也不是给上层按 ID 查找的接口；要按 UUID 查询，应将 `kvs` 得到的 oid 与 `addIds` 匹配，再以匹配位置切分浮点池。

目前两个数组由同一个锁下的处理流程更新。训练调用只取有效的 `addVecs` 和 `addIds`，没有重新编号或移除非有效容量。暂停一次训练或删一条记录，不需要推导所有缓冲记录的顺序，只需要确认新长度、ID 与最后一段浮点之间仍然对应。表中作为日志和断点调试的形态，是把内存里那条连续片段摊开来看，不意味着磁盘上永久存了两份独立 SQL 行。

## 怎么实现的

### 调用之前，两数组要能对应

`removeBuffered` 入口先检查 `dim>0` 以及浮点数组长度是否恰好等于 ID 条数乘 dim；不满足则返回假。它不修复、不报警，也不截取最长公共有效长度。这样，向原缓冲区使用段操作前不会对空维或越界作猜测。扫描自身不另加锁，注释约定必须持 `cimu`；CreateIndex 在锁内处理删除、插入与训练应用，才把同类可变数组始终当作有序可变对象。只从测试里单独构造数组然后调用它，并不能证明其他入口得到同步保证。

### 一个标签对应一段连续复制

命中时先算 `last := len(addIds)-1`。把末尾 ID 抄到当前 i，按最后一个有效 ID 之后的切片缩短 ID 数组；然后 `copy` 末段 `addVecs[last*dim:]` 到当前段 `addVecs[i*dim:(i+1)*dim]`，再把浮点数组切到 `last*dim`。有重叠加无重叠都利用切片复制，目标终点是 i 段的末尾。因为目标只收到末段开头的 dim 个源元素，后截短浮点数组、再搬前一段都会让必要源数据消失。这里顺序在源码上明确了谁是搬运源，谁先缩短。

### 两个数组同步缩短

浮点数组以 `last*dim` 结束，既能排除刚被搬走的末段，也维持新长度恰好为 `last` 条乘 dim。ID 数组用同一个 `last`，所以即便向量格式随配置变化，也只多一处乘 dim，不会冒出一处 `last-1`。最后 `addLen.Add(-1)` 同步用于轻量初筛的条数；它在操作后减一，而不是在操作前递减。若函数没命中，三处都不应被修改。删除缓冲条目并非为了保存磁盘，函数只改内存视图；`kvs` 的去向由调用它的阶段掌握。

<figure class="wiki-viz" data-viz="vald-faiss-buffer-swap" data-kind="step-machine" data-title="先换标签，再搬末尾的浮点段，最后缩短长度"></figure>

### 删除阶段：先认出本地记录

`CreateIndex` 的删除阶段用 `RangePopDelete` 按时间处理排队删除。回调先确认索引中记录的时间戳是否比删除新，若是则跳过；否则调用 `kvs.Delete(uuid)`，只有拿到的 `oid` 才会送去 `removeBuffered`。返回真就算这次缓冲删除已经落实，直接结束该项处理；返回假则查 `core.Remove(1, []int64{int64(oid)})`。这种情况下 `Remove` 出错时服务把该 `oid` 记回 `fmap`，不靠虚拟的缓冲命中掩盖底层问题。测试 `Test_faiss_CreateIndex_deleteBuffered` 使用只记录 `removed` 的 `stubCore`，验证一个尚未训练缓冲中的 UUID 删除后不会调用核心 Remove，余项 b、c 的向量仍各配自己的 oid。

### 插入阶段：替换旧对象也需摘出

新增项时，先检查是否有时戳不低于插入的现存项；是则丢弃插入。若是新项且非有限值检查通过，服务把新向量和新编号压入本地两数组，登记 `kvs`，编号递增。此时若同名 UUID 原来已有映射，就摘掉旧 `ooid`。本地摘除失败时才尝试底层删除，避免把仍待加索的旧对象留在核心或错误的映射关系里。`Test_faiss_CreateIndex_newestWins` 涵盖较新或较旧删除、插入与时间戳结案，并检查原地更新须先从缓冲移除旧项目，不能让旧向量与新映射共存。它测试的是服务保证的结果，不是任意并发瞬间每条写入都会成功。

### 检查空和坏输入的顺序

对崩溃或异常，需要分清两个边界。`removeBuffered` 在尺寸不满足时返回假，因而不等于输入目标一定已经入了 Faiss。`CreateIndex` 在插入入口先用 `algorithm.HasNaNOrInf` 拒掉 NaN/Inf，见 `Test_faiss_CreateIndex_skipsNaNOrInfVector`；它们不进缓冲也不进映射。先前已经存在于缓冲中的数据不应被这项新批次检查隐含追溯，对后续核心 Add 失败仍应处理错误，而不是把校验当成万能的预留。

### 空缓冲与未命中并非同种过程

删除 `kvs` 键后，若输入对齐的正常缓冲不含 oid，函数只会扫描并返回假，没有顺序重排。删除成功由 `kvs.Delete` 返回决定；本地没有对应标签时，就走核心删除路径。这里必须区分删除一个已加入索引的对象与删除一个在缓冲但尚未加入的对象。只改了 kvs 的空映射、只剩核心状态、或还存在多个缓冲元素，都是不同情况；不能拿缓冲区非空就直接推断每个待增向量都还在映射里有主。

## 一次操作里数据怎么变

先看只有两条记录、摘第一条的情况。`addIds=[A,B]`，浮点数组按顺序装下 A 与 B 各 dim 个值。若 Before 的流程新学到标签 A，先换头部：末 ID B 被抄进格零，ID 切片被缩成只剩 B。原先格零段装着 A 的浮点，而末段是 B；从末段复制给格零，再截去尾部，真实内容为 B 的标签和整段 B 向量。假如两处交换不同步，训练调用的条数取自有效浮点长度，段与 ID 数一旦失调，就会破坏后续判断。只有把大小、ID、向量与 `addLen` 视为同一个删动作的结果，也只有同一删动作把这些变化全部完成，才不必担心旧位置造成误配对。

若此时删除的是根本不存在的 `D`，映射拒绝时不会自动把缓冲改回插入顺序，也不会为 D 分配一个新的空槽。它先发现映射不存在或查不到本地编号，必要时才拿已存在的编号交给下层删除。紧接着新插入的 X 被追加到目前两个有效槽之后，追加编号为新的计数，旧重复标签的替换则再完成一次摘除。于是两次操作中的“末位”分别只是当时的末位，无法用固定下标跨操作引用。

把三条原始数据变成同一组物理数组后，假设 `A` 处在第零格，`B` 处在第一格，`C` 在末格。一次已落实删除给出编号 B。服务先把 UUID 从映射摘出并得到 B，`removeBuffered` 发现 `addIds[1]==B`。它先将最后标签 C 移到格 1，再把 `addVecs[2*dim:3*dim]` 抄进 `addVecs[1*dim:2*dim]`，最后把两个长度分别缩到 2 与 2*dim，计数从 3 减为 2。结果是 `addIds=[A,C]`、`addVecs=[a0,a1,c0,c1]`，无须让 A 或 C 换身份，也无需调用 `core.Remove`。B 的原始内容只能从别的数据源找回，缓冲已不再保有有效条目。

续表：若下一轮仍是未训练且未达门槛，这两个条目留着。若训练和 Add 均成功，服务清空整个缓冲，从而无法再次命中旧编号。若这次删除号仅在已经 Add 过的索引里，函数不命中，核心要删除对应标签，本地仍待加的 A、C 不动。同一次插入若把 A 替换为新项目，追加 A′ 后 `removeBuffered` 摘的是旧 A 而非新的 A′；摘旧项后，新 A′ 在尾部继续拥有配对向量。这里先摘旧项、后追加新向量；追加后新 A′ 和旧 A 在数组短暂同行，再由摘除清除旧段。

## 关键取舍

- **常数次复制换删除成本。** 不必将中间全部元素左移，只搬一段和同一尾部标签；代价是破坏插入次序。该顺序不是搜索排序的输入，训练和 Add 只读取当前标签与对应浮点段。
- **按固定宽度切片换一个简单数组。** 单格 ID 让扫描与编号比较直接，但每条浮点段都需算下标。选这种平铺可以让 C 原生 Add 连续接收数组；增长时需保留两条数组的相同条数。
- **仅本地摘除换两次路径分派。** 命中不把已不存在于核心的编号传给 Remove，不命中则交给 Faiss 已有操作；语义要靠改写 `kvs` 与调用时机的正确组合继承。
- **调用者持锁。** `removeBuffered` 本身小而快，没有在内部再加一把锁，避免依赖调用者已持锁时的重复获取；风险是将其暴露给不遵从锁约定的新调用路径时会破坏同步，应作为内部操作使用。

## 边界与常见误解

- **清单的路径名称需要纠正。** 清单写“未命中交给底层 Remove”，源码实际是删除阶段先尝试从 `kvs` 取得 oid，`removeBuffered` 命中就跳过；未命中才交给核心。插入替换旧映射也一样：只有 `removeBuffered` 未找到旧标签才移除已经入索引的老对象。这里不是业务删除先交给 Remove、失败后才检查缓冲。
- **它不是批量、排序或全清空接口。** 入口扫描找第一个 oid，不按一组 ID 逐项删除；没有 tail truncate，因为尾部只有一个元素可回填。成功 Add 之后的整体清空由 CreateIndex 设为 nil，不是反复调用这一函数。
- **交换不是重编号。** 搬走的 ID 保留值，只换其物理位置；搜索对象的 UUID 仍按 KVS 映射。若为了保持数组顺序而另外维护上层切片索引，必须重建，或 slice helper 应按值而非位置查询。
- **物理尾部不等于逻辑值最好。** 近来一次交换后的顺序、距末尾多少条，不会成为训练或查询优先级；检查两者是否对应应读取同一版本，不要交叉两次操作的长度与切片。 最近一次 swap 后的顺序、距末尾多少条，不会成为训练或查询优先级，也没有排序隔离保证。浮点切片覆盖后被裁掉的内容不再属于有效长度。

## 源码落点

| 路径与符号 | 对应动作 |
| --- | --- |
| `pkg/agent/core/faiss/service/faiss.go`：`faiss`、`removeBuffered` | 缓冲类型、尺寸检查、查找、换尾及计数变动 |
| `pkg/agent/core/faiss/service/faiss.go`：`CreateIndex` | 删除阶段查缓冲再 Remove；替换追加后摘旧；成功 Add 清整批 |
| `pkg/agent/core/faiss/service/faiss_test.go`：`Test_faiss_CreateIndex_deleteBuffered`、`Test_faiss_CreateIndex_newestWins` | 验证配对保留、未命中才调底层与替换旧标签 |
| `internal/core/algorithm/faiss/faiss.go`：`Add`、`Remove` | 实际加删索使用的标签与浮点池 |
| `pkg/agent/internal/vqueue/queue.go`：`RangePopInsert`、`RangePopDelete` | 交给回调的时间戳顺序、删除落实后弹出的范围 |

## 参考

- [Faiss 服务的缓冲与建索引实现](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)
- [缓冲删除和 newest-wins 的测试](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss_test.go)
- [Faiss 核心 Add/Remove](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/faiss.go)
- [构建索引消费的插入删除队列](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/vqueue/queue.go)

## 与主核 / AI 的关系

对需要增量维护的检索服务，摘掉特意送入但未达到可见门槛的向量，能减少无主标签和无谓的近似查询结果。RAG 应用则应把已排队、待加索和可查三个阶段分别展示，训练成功后删掉旧版本时也应核对剩余向量段与当前业务 ID 相符；不要把“写请求已返回”或“已训练”误读为所有待加数据都已经提交。缓冲结构支持这种分层可观察性，但统计和过滤仍需来自上层。本文是服务内实现细节，不自动让模型输出有更可靠的依据。
