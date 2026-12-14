---
project: usearch
feature: synchronization-contract
title: 同步契约：并发、不可变、独占三档
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [synchronization_t, concurrent_k, immutable_k, exclusive_k, shared_mutex, snapshot_t, snapshot, unlocked, generation_unit_k, lock_shared, try_lock]
  - path: include/usearch/basic/ram_index.hpp
    symbols: [fold_walk_, fold_walk_below_, copy_neighbors_, watermark_, watermark_order_k, snapshot_admission_t, locked_k, contended_k, search, link, clear]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [search_typed, synchronization_ceiling_k, ram_cursor]
  - path: include/usearch/dense/types.hpp
    symbols: [search_config_t, synchronization]
---

# 同步契约：并发、不可变、独占三档

## 先讲个场景

同一个查询函数，被三种完全不同的调用方使用。第一种是线上服务：几十个线程一边插入一边搜索，谁也不能停，查询必须和写者共处。第二种是离线批处理：数据已经全部导入，此后只读，调用方愿意用自己的加载协议保证「没人再写」，希望查询路径上的锁与原子全部消失。第三种是单线程建库：整个进程里只有一个线程碰索引，连读都是自己发起的，任何锁、任何原子.load 都是纯粹的浪费。

如果只写一套「最安全」的实现，第三种调用方就得为永远不存在的并发付钱：每展开一个节点都要拿一次锁、拷贝一次邻居表；每次取水印都要 acquire 加载。如果为每种场景各写一份实现，三份代码会逐渐分叉，行为差异变成 bug 温床。usearch 的做法是把「这个调用运行在哪种并发环境」提升为**第一个模板参数** `synchronization_t`：调用方在编译期声明 concurrent / immutable / exclusive 三档之一，编译器据此决定保留锁、裁掉锁、甚至裁掉原子读。声明不是礼貌性的提示——库会用共享互斥量的一次无等待探测**验证**声明，发现有人违反就返回 `contended_k`，而不是静默给出可能错的结果。

这一页讲清三档分别承诺什么、编译器具体裁掉了什么、认证探测怎么工作，以及声明错了会发生什么。

<figure class="wiki-viz" data-viz="usearch-sync-contract-matrix" data-kind="matrix-grid" data-title="三档契约与加锁、探测、报错行为的对应矩阵"></figure>

## 一句话职责

`synchronization_t` 是调用方对「本次操作周围有没有别的读写者」的编译期声明：concurrent 档假设任意读写并存，保留节点锁与水印的 acquire 加载，不做认证；immutable 档保证没有写者，邻居表按普通内存读、节点锁编译掉，但入口出口各做一次共享互斥量探测来证明承诺；exclusive 档保证连读者都没有，锁、认证探测与原子读全部裁掉，是最快但责任最重的档。三档共享同一份游走代码，靠 `if constexpr` 分支在编译期定型。

## 机制是什么

### 它解决什么

**把同步开销从运行时决定变成编译期决定。** 节点锁是否拿（`locked_k = synchronization_ == concurrent_k`）、水印用 acquire 还是 relaxed（`watermark_order_k`）、要不要做入口出口探测，全都是编译期常量。concurrent 档的代码路径保留全部保护；另两档的相关分支被编译器整段删除，生成的机器码里没有锁指令、没有栅栏，甚至没有那次原子加载。这不是配置开关——配置是运行时改一个字段，这里是编译期生成不同的函数实例。

**让「性能声明」可被验证。** 调用方说「没有写者」，库不能无条件相信：说谎的调用方会让普通内存读到正在被改写的邻居表。immutable 与 exclusive 档因此在游走前后各做一次 `shared_mutex::snapshot()` 无等待探测：入口确认互斥量空闲、水印稳定，出口再确认代次没变、水印没变。任何写者进入过（代次变化）、仍在写（unique 位或 holder 计数非零）、或有批次已发放未发布，都判为 `contended_k`。这是**检测**，不是内存安全保证——普通读取确实可能撞上正在 regrow 的邻居表，库只是保证不会把这种结果当成功返回。

**给不同驻留层一个统一的上限契约。** 每个索引类用 `synchronization_ceiling_k` 声明它「最强能认证到哪一档」：dense RAM 是 concurrent（可写），NVMe 索引是 immutable（图不可变，只读），其他 VRAM 类按内核能力取 concurrent 或继承图的上限。调用方声明的档位不能超过索引上限，否则契约本身不成立。

### 它不解决什么

它不提供内存安全层面的隔离：声明 immutable 却真的有写者时，plain 读取与 regrow 的邻居表竞争属于未定义行为，探测只是在事后把它判成失败，不能挽回已经发生的撕裂读。它不把写者挡在外面：探测是只读快照，不拿锁、不阻塞，写者照常运行，只是代次变化会让认证失败。它不改变水印语义：三档看到的水印都是「以下已发布」，只是 concurrent 用 acquire 配对发布，另两档用 relaxed 信任调用方已经同步过。它也不跨操作记忆：每次查询各自探测、各自认证，上一次成功不代表下一次成功。

### 上下游是谁

- **声明入口**：`synchronization_t` 枚举在 `utilities/types.hpp`；`search_config_t::synchronization` 让配置对象也能携带它，dense 层再把它传给 `search_typed` 的模板参数。
- **游走实现**：`basic::ram_index::search` / `search_if`  Template 首参缺省 concurrent，转发到 `fold_walk_`，后者按档分两条路径。
- **认证工具**：`shared_mutex::snapshot()` 一次原子加载返回 `{generation, holders, unique}`，`unlocked()` 判空闲；`watermark_()` 比对水印与发放器。
- **裁锁点**：`copy_neighbors_` 的 `locked_k` 决定节点锁；`ram_cursor` 与 `search_typed` 的 `watermark_order_k` 决定内存序。
- **上限声明**：各索引类的 `synchronization_ceiling_k` 规定允许的最高档。

## 数据结构长什么样

三档枚举只占一个 `u32_t`，但每一档都对应一整套编译期分支：

| 档位 | 承诺 | 节点锁 | 水印加载 | 认证探测 | 违反后果 |
|---|---|---|---|---|---|
| `concurrent_k` | 任意读写可并存 | 保留（每展开一节点短暂持有） | acquire | 不做 | 靠锁保证安全 |
| `immutable_k` | 读者可在，写者不可 | 编译掉 | relaxed | 入口出口各一次 | `contended_k` |
| `exclusive_k` | 连读者都没有，独占 | 编译掉 | relaxed | 入口出口各一次 | `contended_k` |

认证的核心是一枚 64 位的共享互斥量字。`shared_mutex::word` 把信息打包成三段：高 41 位是 `generation`（每次 shared 或 unique 获取都步进一格），中间 1 位是 unique 位，低 22 位是 holder 计数（Linux 的 `PID_MAX_LIMIT` 限定同时持有者远低于这个上限）。`snapshot_t` 把一次原子加载拆成三个字段，`unlocked()` 就是「holder 为 0 且 unique 位为 0」。

```cpp
enum class synchronization_t : u32_t {
    concurrent_k,   // 任意 reader & writer 可并存，安全默认
    immutable_k,    // 读者可在，无 mutator：邻居表按普通内存读，锁分支编译掉
    exclusive_k,    // 独占，连读者都没有
};
```

为什么代次放在最高位？因为代次步进时进位会直接溢出离开这个词，holder 与 unique 位不受影响；于是 shared 侧可以是一次盲加（加一个 holder 再步进一格），只有 unique 侧需要 compare-exchange。一个词承载三种状态，让探测只需一次一致快照——若代次单独放一个词，两次加载之间可能刚好有一次完整的获取释放被漏掉。

<figure class="wiki-viz" data-viz="usearch-sync-contract-certify-flow" data-kind="flow-chart" data-title="认证探测失败时的 contended 返回分叉"></figure>

### concurrent 档为什么不做认证

这一档本来就假设写者存在，节点锁与水印 acquire 配对足以处理正常竞争，没有「承诺」需要验证。认证探测是为另两档准备的——它们靠调用方声明换来零锁零栅栏，必须有个便宜的手段防止声明与事实不符。而且认证探测本身是 wait-free 的（一次原子加载），即使做了也不增加竞争开销，只是没有意义。

### immutable 与 exclusive 的差别在哪

两者在**读路径**上完全一样：都把节点锁编译掉、都用 relaxed 加载水印、都做入口出口探测。差别在**写路径与其他协议的认证范围**：`insert`、`link`、`unlink` 这类 mutator 用 `static_assert` 拒绝 immutable 档（「认证不可变与接线矛盾」），但允许 exclusive 档——因为独占意味着调用方自己就是唯一线程，可以在建库时安全地接线。`clear` 这类 stop-the-world 操作要求 unique 侧 try-lock，也需要调用方独占来保证 readers 已退出。简言之：immutable 是「只读索引」，exclusive 是「单线程掌控一切」。

### 水印序如何随档位变化

`search_typed` 与 `ram_cursor` 各自定义了一个 `watermark_order_k`：concurrent 档是 `acquire`，另两档是 `relaxed`。游标构造时用它加载水印，存进 `visible_count_`。对 concurrent 档，acquire 与发布侧的 release 配对，保证看到水印推进就看到整批写入；对另两档，调用方已经用自己的同步把一切排好序，原子加载只承担「读一个数」的职责，不需要栅栏。

## 怎么实现的

### 第一步：调用方声明，模板参数定型

`search` 的签名把契约放在第一个模板参数：`template <synchronization_t synchronization_ = concurrent_k, ...>`。配置对象 `search_config_t` 也有一个 `synchronization` 字段，缺省 concurrent，让「通过配置表达」与「通过模板表达」两条路都能到达同一个模板参数。dense 层的 `search_typed` 同样把契约作为首参，再往下转给 `search_below_`。同一个函数体因此编译出三份实例，各自的内核码完全不同。

### 第二步：concurrent 档走经典路径

`fold_walk_` 的 `if constexpr (concurrent_k)` 分支直接在函数入口对 `last_visible_id_` 做一次 acquire 加载，把得到的值交给 `fold_walk_below_`。游走中每展开一个节点，`copy_neighbors_` 因 `locked_k = true` 而调用 `node.lock()` / `node.unlock()`，在锁内把邻居表拷入 staging，再释放锁去算距离——度量调用永不在锁内。这条路径不使用共享互斥量探测，因为写者的存在本就是预期，锁与水印配对已经足够。

### 第三步：immutable/exclusive 档进入认证分支

else 分支先调 `shared_mutex_.snapshot()` 得到 `entry_probe`；若 `!unlocked()` 立即返回 `contended_k`。接着调 `watermark_()`：它同时加载水印与发放器，只有两者相等才成功——若发放器跑在水印前面，说明有批次已发放未发布，同样返回 `contended_k`。准入检查通过后，用这个水印调用 `fold_walk_below_`。两个检查合起来证明「入口时刻既没有写者在场，也没有未发布的批次」。

### 第四步：plain 复制邻居表

`fold_walk_below_` 一路走到 `copy_neighbors_`，此时 `locked_k = false`：`if constexpr` 把 `node.lock()` / `node.unlock()` 整段裁掉，邻居表按普通内存读进 staging。没有原子、没有锁、没有 CAS，只有一次 memcpy 风格的逐项拷贝。这就是声明「没人写」换来的实际收益——热路径上最频繁的邻居表读取不再有任何同步指令。

### 第五步：出口再认证，双侧配对

游走返回后，认证分支执行 `atomic_thread_fence(acquire)`，然后取 `exit_probe = shared_mutex_.snapshot()`。若退出探测不空闲、代次与入口不同、或水印不再等于入口快照，就把状态改写成 `contended_k`。代次比较是关键：一次写者获取在游走开始与结束之间发生又结束，holder 计数会回到零，只有代次变化能察觉。acquire 栅栏与 `lock_shared` 里的 release 栅栏配对，保证「读到写者写出的邻居表」这件事能被出口探测的重载观察到。已经排好名的候选仍返回给调用方，但状态是失败，结果不应被信任。

### 第六步：游标走同一套档位

`ram_cursor` 也带契约模板参数，`watermark_order_k` 同样按 concurrent 取 acquire、否则取 relaxed。构造时加载一次水印到 `visible_count_`，`refresh()` 用同一个序重读。`seek` 拒绝任何大于等于 `visible_count_` 的节点，`follow` 只走 staged 邻居。于是独占档的游标扫描全程没有原子栅栏，代价是它必须自己保证扫描期间没人发布或清空——这正是 exclusive 的承诺。

### 第七步：上限契约防止越界声明

每个索引类有 `synchronization_ceiling_k`：dense `ram_index` 是 concurrent，NVMe 索引是 immutable（图只读，不参与在线写入）。若调用方声明的档位强于上限，例如对一个 immutable-only 的 NVMe 图声明 concurrent，索引根本没有实现那个档的写入路径，契约不成立。上限成员让编译器或上层可以在实例化前拦下这种声明。

### 第八步：为何必须有上限而非任意声明

一个容易忽略的点是「声明」与「实现能力」必须对齐，否则认证探测再严密也验证不了一个根本不存在的路径。NVMe 索引的图在构建后不可变，它只实现了只读的并发查询，没有在线写入路径；这类索引把 `synchronization_ceiling_k` 设为 immutable，意思是「你最多只能认证到没有写者这一档」。若上层硬要给它声明 concurrent，代码里不存在对应的 mutator 让探测去比对，水印与发放器虽仍可查，却没有人维护「并发写」的承诺——探测会成功，但那个成功不覆盖它声称覆盖的场景。上限就是把这类「声明了却没人负责」的组合在编译期拦住。

### 第九步：三档如何共用一份游走主体

值得注意的是三档并没有三份游走算法。`fold_walk_` 只在入口出口与水印加载处按档分叉，真正的最近邻搜索逻辑——best-first 展开、距离堆、提前停止——三档共用同一个 `fold_walk_below_`。档位改变的只是三件事：要不要拿节点锁、水印用哪种内存序、要不要入口出口认证。这种「同一算法骨架 + 少量编译期开关」的结构，保证了三档的搜索结果在正确实现下完全一致：差异只在同步开销与对违背声明的反应，不在召回或排序。

进一步展开这层共用关系：在 `fold_walk_below_` 内部，种子采样、landmark 抽取、`frontier` 距离堆、`visited` 去重、每轮的距离半径收缩，全部是无条件执行的同一段代码；`synchronization_` 只在两个位置出现——一是传给 `search_around_<synchronization_>` 决定展开节点时是否 `copy_neighbors_` 拿锁，二是决定是否执行入口出口的认证括号。换句话说，三档的差异被严格限制在「怎么读邻居表」和「怎么证明没被写」这两个点上。搜索策略本身——先展开最近候选、批量评分、按半径提前停止——在三档之间逐字相同。这解释了为什么认证失败时 `search_result_t` 里仍然有排名好的候选：算法确实跑完了，只是结果的可信度被认证标记否决，调用方据此决定丢弃。

### 第十步：把声明当成一种可验证的 API 契约

从 API 设计角度看，这套机制把一个原本隐式的运行时假设变成了显式的、可检查的编译期参数。传统的「调用方负责外部同步」往往只写在文档里，一旦有人违反，错误以数据竞争或撕裂读的形式暴露，极难定位。usearch 的做法是：让声明进入函数签名（首模板参数，重载按档实例化），让实现按声明裁剪同步，再用一次 wait-free 探测主动验证声明。违反者得到的不是难以复现的崩溃，而是一个明确的 `contended_k` 状态。

### 第十一步：裁锁带来的开销节省落在哪里

把同步开销拆开看，才能理解零锁档究竟省掉了什么。一次 concurrent 档的查询，每展开一个节点就调用一次 `copy_neighbors_`，而该函数在 `locked_k=true` 时先 `node.lock()`：这是一次 `fetch_test_and_set_bit` 的原子读改写在节点状态字上，竞争时还伴随 `wait_t` 的忙等通知；拷贝完再 `node.unlock()` 的 release 清位。一个 best-first 游走展开几百个节点，就是几百次原子操作加上同样数量的 acquire/release 栅栏。认证档把这段整段裁掉后，邻居表拷贝退化成普通的结构体数组遍历——没有任何缓存行被独占获取，也没有任何原子读改写把节点状态字所在缓存行拽成 Modified 状态。水印这边同样：concurrent 档的 `acquire` 加载与发布侧 `release` store 配对，即便没有竞争也要走原子的获取语义；另两档的 `relaxed` 加载在 x86 上就是一个普通 mov。两处节省叠加，才是「单线程构建拿到的性能不是配置出来的」这句话的实物基础——它来自编译期删掉的指令，不是运行时某个开关调出来的。

### 第十二步：代价——三次原子加载与一次栅栏仍在

不过要说清边界：认证档并非真正「零同步」。入口 `snapshot()`、出口 `snapshot()` 各是一次 acquire 原子加载，中间还有一次 `atomic_thread_fence(acquire)`；`watermark_()` 再读水印与发放器两个原子字。也就是说一次认证查询至少要做五次原子读取和一次栅栏——固定开销，与图规模无关。对一个只展开十几个节点的小查询，这点固定开销可能比省下来的节点锁还多；只有展开节点数足够大时，裁掉每节点锁的收益才超过认证本身的成本。这正是三档取舍的真实形状：immutable/exclusive 不是无条件更快，而是把「随图规模增长」的同步成本换成「固定不变」的认证成本，大图才划算。

### 第十三步：写路径同样按档裁剪

同步契约不只作用在查询上。`insert` 的接线阶段在 `wire_` 里用 `node_t::wire()` 把状态字 release 存成 `wired_k`，让别的批次的游走可以提前接纳这个节点；其后 `back_link_` 反连邻居时，对每个目标节点调用 `back_link_one_`，后者同样带 `synchronization_` 模板参数，在 concurrent 档拿节点锁、在 exclusive 档直接改。`link` 与 `unlink` 这两个手工接线入口更明确：它们用 `static_assert` 拒绝 immutable 档（「认证不可变与接线矛盾」），并把 `locked_k` 设为档位判定——concurrent 拿锁、exclusive 不拿。也就是说，独占档的快不止在查询，建库时的每一条反连都省掉了一次原子拿锁。整个索引从插入到查询被同一档契约贯穿，这是「单线程构建拿到性能」能成立的另一个前提。

### 第十四步：档位不对时的诊断路径

调用方拿到 `contended_k` 后该怎么定位？源码在每处拒绝点都带了上下文字符串：`clear` 区分「mutator 持有共享互斥量」与「已发放批次未发布」，`refine` 系列会说明是哪个源或目标分片在忙。查询侧的认证失败没有细分原因，但把两个探测点分开——入口失败意味着调用时就有写者，出口失败意味着查询期间有写者进入过——已经足以区分「调用时机不对」与「并发真的发生了」。配合 `watermark_()` 返回的水印值，调用方可以打印出「在可见边界 100 处认证失败」这样的诊断，而不是一句含糊的冲突错误。这种可诊断性不是附赠品：认证机制引入的失败模式必须有对应的解释通道，否则使用者只能靠猜。把入口失败、出口失败与水印边界值三者合起来看，调用方就能区分「调用时机撞上写者」「查询期间进来写者」与「批次尚未发布」三类不同情形，分别对应重试、改声明与等待发布三种处置。

<figure class="wiki-viz" data-viz="usearch-sync-contract-timeline" data-kind="timeline-gantt" data-title="写者持锁与两类读者的等待时间轴"></figure>

## 一次操作里数据怎么变

以 immutable 档一次查询、期间有一个写者短暂插入为例：

| 步 | 查询线程 | 写者线程 | 共享互斥量字 | 查询状态 |
|---|---|---|---|---|
| 0 | `entry_probe=snapshot()` → unlocked，代次 g | 空闲 | g / 0 holder | 继续 |
| 1 | `watermark_()` → visible=发放器=100 | 空闲 | g / 0 | 继续 |
| 2 | `copy_neighbors_` plain 读节点 42 | 此刻进入共享侧接边 | g+1 / 1 holder | 已读到普通内存 |
| 3 | finish walk，`fence(acquire)`，`exit_probe` | 写者退出共享侧 | g+2 / 0 holder | 代次已变 → `contended_k` |
| 4 | 返回 `{results, contended_k}` | 已发布新批次 | g+2 / 0 | 调用方丢弃结果 |

若写者全程不出现，代次停在 g，水印不变，第 3 步探测通过，返回 `success_k`。注意第 2 步确实发生了 plain 读与写者接边的交叠——认证机制没有阻止它，只是让结果被标记为失败。这正是「检测而非内存安全」的准确含义。

### 并发档的同一段流程

换成 concurrent 档，第 0、1 步没有探测，直接 acquire 加载水印 100；第 2 步 `copy_neighbors_` 会先 `node.lock()`，若写者正持有该节点就通过 `wait_t` 忙等其释放，再在锁内拷贝，随后解锁。第 3 步没有出口探测。结果是：concurrent 档在写者存在时**成功**（因为锁保证了拷贝一致），immutable 档在同一场景下**失败**（因为承诺被违反）。两档的正确性来源完全不同：一个靠锁的排他，一个靠探测的证伪。

### 独占档的构建期路径

exclusive 档用于单线程建库：调用方自己按顺序调 `insert`，每个节点在锁被编译掉的情况下接线，因为不可能有别人竞争。查询也在同一线程里发，`entry_probe` 与 `exit_probe` 都看到空闲且代次不变。此刻认证探测是纯开销，但代价只是两次原子加载——换来的是「如果有人误把索引共享给别的线程，声明立刻失效而不是悄悄出错」。若连这点开销都不想要，上层可以用不认证的接口，但那已不在本页三档之内。

### 探测与水印的相对次序

入口探测必须先于水印加载：若先读水印再探测，写者可能在两者之间进入又退出，水印读到的可能是它发布后的值，而探测看到空闲，导致一次本该失败的查询被误判成功。源码顺序是 snapshot → watermark_ → walk → fence → snapshot，两次探测夹住整个游走，把「代次变化」与「水印变化」都纳入证据链。

## 关键取舍

**零锁性能 vs 声明责任。** immutable/exclusive 把热路径上的锁与栅栏全部裁掉，换来的性能是实在的；代价是调用方必须对「有没有写者」作出正确声明，错了就拿到 `contended_k`，更糟的情况（plain 读撞上写）只能是未定义行为被事后判失败。

**检测 vs 预防。** 认证探测是 wait-free 的只读快照，不阻塞写者、不拿锁，开销固定且极小；但它只能证伪不能预防。若改成拿锁来认证，就能预防撕裂读，但那会退回到 concurrent 档的开销，零锁档也就没有意义了。

**编译期分支 vs 运行时开关。** 三档靠模板与 `if constexpr` 实现，热路径没有档位判断的运行时成本；代价是同一个函数体编译三份，代码体积与编译时间翻倍——这与 usearch 整个「模板矩阵」的设计哲学一致。

**内存序强度 vs 信任级别。** concurrent 档用 acquire 配对 release，安全但每次加载都带栅栏语义；另两档用 relaxed，把同步责任交给调用方。水印字段本身不变，变的只是读取它的序。

**代次位数 vs 回绕风险。** 共享互斥量字把 41 位给代次，源码注释算过：在两次探测之间回绕需要连续饱和获取数天，实践中不会发生。用位宽换探测的可靠性，是这枚字的设计前提。

## 边界与常见误解

**误解一：以为 immutable 档只是「不加锁的 concurrent」。** 不是。它还要求水印与发放器相等、入口出口代次不变，并把水印加载降成 relaxed。它验证的是「世界静止」这个更强的前提，而不是简单地跳过锁。

**误解二：以为 exclusive 档与 immutable 档在查询路径上有区别。** 查询路径上两者完全一样——都裁锁、都 relaxed、都探测。差别在写路径：mutator 拒绝 immutable 但允许 exclusive，因为独占调用方可以自己接线。

**误解三：以为认证失败会阻塞或重试。** 不会。`snapshot()` 是 wait-free 的一次加载，失败就返回 `contended_k`，由调用方决定重试；库内部不等待、不阻塞写者。

**误解四：以为 `contended_k` 意味着结果为空。** 游走已经把候选排好名放进 context，`search_result_t` 里 count 与 telemetry 都有值，只是状态标记失败。调用方若忽略状态直接用结果，等于绕过认证。

**误解五：以为声明错了最多是慢一点。** 不是。immutable/exclusive 下的邻居表是普通内存读，若真有写者正在 regrow，读到的是撕裂数据，属于未定义行为；探测只在出口把它标记为失败，不能保证过程安全。

**误解六：以为 `synchronization_ceiling_k` 是运行时检查。** 它是编译期常量，规定索引最强能认证到哪一档；调用方越过上限声明更强的档，契约本身不成立，需要上层在实例化前约束。

**误解七：以为三档会改变水印本身。** 水印字段与发布纪律三档共用，变的只是读取它的内存序与是否认证。可见性语义在所有档位上一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/types.hpp` | `synchronization_t` / `concurrent_k` / `immutable_k` / `exclusive_k` | 三档契约的定义 |
| `include/usearch/utilities/types.hpp` | `shared_mutex` / `snapshot_t` / `snapshot` / `unlocked` | 无等待探测与 64 位状态字 |
| `include/usearch/basic/ram_index.hpp` | `fold_walk_` / `watermark_` | 认证分支与水印发放器比对 |
| `include/usearch/basic/ram_index.hpp` | `copy_neighbors_` / `locked_k` | 节点锁的编译期裁剪 |
| `include/usearch/dense/ram_index.hpp` | `search_typed` / `watermark_order_k` | 水印加载的档位相关内存序 |
| `include/usearch/dense/types.hpp` | `search_config_t` / `synchronization` | 配置对象携带契约 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`utilities/types.hpp` 中 `synchronization_t` 与 `shared_mutex`、`basic/ram_index.hpp` 中 `fold_walk_` 的认证分支。
- [C++ `if constexpr` 参考](https://en.cppreference.com/w/cpp/language/if)：编译期分支如何整段消除不取用的代码。
- [C++ 内存序参考](https://en.cppreference.com/w/cpp/atomic/memory_order)：acquire/release 与 relaxed 的区别。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：并发调用与批量可见性的官方说明。

## 与主核 / AI 的关系

主核用事务隔离级别与锁管理器表达「读到什么程度的一致状态」，对照这一页，五条工程启示：

1. **把并发环境提升为编译期契约。** 调用方最清楚自己周遭有没有并发，让声明驱动代码生成，比运行时猜测更精确也更省。
2. **零开销档必须有证伪手段。** 认证探测用一次 wait-free 加载验证强承诺；任何以「调用方保证」为前提的快路径都应配一个便宜的违背检测。
3. **检测与预防要说清楚。** `contended_k` 是事后判失败而非事前阻止撕裂读；文档里把这条边界写明，比给出虚假的安全感更重要。
4. **一个字承载多个状态要能一次快照。** 共享互斥量把代次、unique、holder 打包，探测只读一次就得到一致视图，避免多字段读取的时序缝隙。
5. **上限契约防止越界声明。** 每个组件声明自己支持的最强档，让「声明」与「能力」在编译期就能对齐，而不是运行到一半才发现契约不成立。
