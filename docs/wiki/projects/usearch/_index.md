---
project: usearch
page_type: overview
display_name: USearch
repo: https://github.com/unum-cloud/usearch
license: Apache-2.0
language: C++
stars: 4391
stars_as_of: 2026-11-23
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [ram_index, insert, last_visible_id_]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [quads_ladder, highest_kit, u1x8_serial_quads_kit_t]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [maxsim]
  - path: include/usearch/utilities/nvme_device.hpp
    symbols: [io_queue_variant, nvme_executor]
  - path: python/usearch/lib.pyi
    symbols: [DenseIndex, Deferred]
---
## 一句话职责

「一个邻近图，横跨 RAM / VRAM / NVMe 的向量检索引擎」——用模板矩阵把稠密、序列、形状、地理等多模态索引与多种硬件驻留层统一到同一套图游走骨架上。

## 机制是什么

**USearch 的核心不是单一 HNSW 实现，而是「多维模态 × 多驻留层」的模板矩阵**。源码 tarball（v3.0.0-rc.1，650 文件、约 41.97 万行）里，`include/usearch/` 下有 `dense/`、`basic/`、`sequence/`、`shapes/`、`geospatial/` 五个模态目录，每个模态都有 RAM 索引、VRAM 索引与检查点/重分片设施。`include/` 独占 94 文件、14.18 万行，是绝对核心；`src/` 的 157 文件主要是各 CPU/GPU 能力层的特化变体。

**三个独有机制面**：

- **批处理即事务**：`ram_index::insert` 用一次 CAS 发放整批 ID、`await_turn_` 按序等待、`keyed_.publish` 与 `publish_` 紧邻——读者看到整批或什么都看不到；`size()` 一次原子加载 `last_visible_id_` 就是可见性水印。
- **能力阶梯 + 多标量量化**：`quads_ladder` / `highest_kit` 在编译期按 CPU 能力选距离核；`nk_dtype_of` 把 f16/bf16/e4m3/e5m2/i8/u8/u4x2/u1x8 映射到 NumKong dtype；`u1x8_serial_quads_kit_t` 的 `step_dimensions=128` 表明显式 1-bit 量化路径。
- **遍历即算子**：`a_fold` 概念让 `search` / `search_if` / `multiply` / `attend` / `maxsim` 共用同一 best-first 图游走，只在 fold 处分叉。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：A 图索引与事务插入（2 篇）、B 距离核与量化（2 篇）、C 检索与过滤遍历（2 篇）、D 持久化与驻留（2 篇）、E 绑定与调度（2 篇）。

**A 组讲「图怎么长」。** `a01-hnsw-graph` 讲 `insert()` 的 `dispense_ → wire_ → await_turn_ → publish_` 五步与「锁在邻居表首槽、独立缓存行」；`a02-capacity-growth` 讲 `geometry_t` 构造时冻结、`chunk_schedule<10,23>` 的幂次增长、零值默认配置与 `reserve` 的 claim/release 借还。

**B 组讲「距离怎么算」。** `b01-quantization-ladder` 讲 `nk_dtype_of` 映射表、`quads_ladder` / `highest_kit` 的能力阶梯，以及 f16(step 8)/i8·u8(step 16)/u1x8(step 128) 的量化粒度；`b02-simd-distance` 讲按能力特化的 kit 矩阵、`scan_scorer` 在 `quads_scorer` 与 `tiles_scorer` 间二分、度量从点积+范数推导。

**C 组讲「图怎么被用」。** `c01-filtered-search` 讲 `search_if` 的「导航不过滤、只过滤准入」、`predicate_fold` 四路批量谓词与 visited 记忆化、`scan_k` 精确回退；`c02-multi-vector-batch` 讲 `multiply` / `attend` / `maxsim` 三种 fold 与跨 shard 可合并的 softmax carry。

**D 组讲「数据怎么落盘」。** `d01-io-checkpoint` 讲 SafeGraphs 分片检查点的「头最后写」提交纪律、键列分块逐段拷贝、取消回调与加载后路由重置；`d02-nvme-residency` 讲 `io_queue_variant` 的 io_uring/SPDK/IOCP 自动探测、`nvme_reads_t` / `nvme_flight` 异步预取与 RAM/NVMe 分实现。

**E 组讲「用户怎么调用」。** `e01-python-binding` 讲 4231 行类型桩的完整 API 面、`on`/`deferred` 双接收器与 `_settled` 的 asyncio 友好轮询；`e02-cpp-sdk` 讲 RAII 句柄、接收器类型决定完成方式、arena 输出寿命与 host/device value_lookup trampoline。

**盘点范围**：650 文件 / 41.97 万行；`include/` 94 文件 14.18 万行、`src/` 157 文件 2.12 万行、`test/` 66 文件 3.47 万行、`python/` 16 文件 2.10 万行、`cpp/` 10 文件 5663 行；另有 c/rust/node/java/go/swift 等绑定。源码锚点 `usearch@3.0.0-rc.1`（codeload tarball，无 .git）。

- **v2 新增**：[`f01-basic.md`](f01-basic.md) —— 头文件即库：basic 层只依赖标准库，以及 basic 到 dense 的模态×驻留二维结构
- **v2 新增**：[`f02-best-first-walk.md`](f02-best-first-walk.md) —— best-first 图游走：results 升序缓冲与 frontier 距离堆双容器、按距离展开与提前停止判据
- **v2 新增**：[`f03-landmark-seeding.md`](f03-landmark-seeding.md) —— 随机起点、landmark 提示优先与 frontier 饥饿重开（visited 不清零）
- **v2 新增**：[`f04-neighbor-selector.md`](f04-neighbor-selector.md) —— keep_closest_t 最近优先与 keep_diverse_t 相对邻域剪枝、长边保留与补边
- **v2 新增**：[`f05-batch-transaction.md`](f05-batch-transaction.md) —— insert 批量事务：一次发放整段 ID、逐条接线不发布、按序等轮后一次水印推整批可见
- **v2 新增**：[`f06-visibility-watermark.md`](f06-visibility-watermark.md) —— 可见性水印：size 一次原子加载即切面，游走与键表共用同一边界
- **v2 新增**：[`f07-synchronization-contract.md`](f07-synchronization-contract.md) —— 同步契约：concurrent/immutable/exclusive 三档编译期裁剪锁与原子，共享互斥量快照认证违背即返回 contended_k

- **v2 新增**：[`f08-chunk-schedule-growth.md`](f08-chunk-schedule-growth.md) —— 容量增长：1024 行起步的倍增分块与 chunk_schedule 的覆盖策略
- **v2 新增**：[`f09-frozen-geometry.md`](f09-frozen-geometry.md) —— 冻结的几何：维度与连通度写进一行，构造后只读且与所有列共享同一把尺子
- **v2 新增**：[`f10-metric-reset-push-drain.md`](f10-metric-reset-push-drain.md) —— 度量概念：reset/push/drain 三步一轮，昂贵距离按自持暂存批量结算、满则排空再塞
- **v2 新增**：[`f11-dot-norm-derived-metrics.md`](f11-dot-norm-derived-metrics.md) —— 内积/角距/欧氏共用点积核，预存范数把每距离算术从 6×D 压到 2×D
- **v2 新增**：[`f12-shard-rotation-merge.md`](f12-shard-rotation-merge.md) —— 多 shard 索引：shard_set 轮转路由、跨片提交括号与按距离归并
- **v2 新增**：[`f13-numa-domain-binding.md`](f13-numa-domain-binding.md) —— 内存域绑定：带域分配器在分配时落页，执行器按拓扑给每线程定家，主场按域相等选择
- **v2 新增**：[`f14-refine-reachability-audit.md`](f14-refine-reachability-audit.md) —— refine 精修：七阶段重选邻居，锁内整行改写，开合两次审计修孤岛

- **v2 新增**：[`f15-health-reachability-audit.md`](f15-health-reachability-audit.md) —— health 可达性审计：单向抽根双向逐层扫描，非递归 Tarjan 找孤岛，只读给出 reachability_t

- **v2 新增**：[`f16-reshard-shard-pack-split.md`](f16-reshard-shard-pack-split.md) —— reshard 重分片：多源按行数装箱、单源按图局部切分，搬迁边重定位键跟随，每目标一轮 refine 接线

- **v2 新增**：[`f17-sample-roots-regions-projection.md`](f17-sample-roots-regions-projection.md) —— SAMPLE 抽样：配额翻倍抽根、贪心路径与区域半径铺点，展示点拟合/随机投影/经典缩放三种坐标

- **v2 新增**：[`f20-dtype-scalar-ladder.md`](f20-dtype-scalar-ladder.md) —— dtype_t 标量阶梯：从 f64 到 u1x8，dtype_bits 占位、packed_bytes 行宽与构造期 unsupported 拒绝分叉

- **v2 新增**：[`f21-nk-dtype-of.md`](f21-nk-dtype-of.md) —— nk_dtype_of：dtype_t 与 nk_dtype_t 双向 switch 映射，unknown 回落与 import_row 取数一次转换

- **v2 新增**：[`f22-quads-ladder.md`](f22-quads-ladder.md) —— 量化阶梯 quads_ladder：floor 加有序候选清单，highest_kit 编译期筛第一个命中，未编译档留空壳

- **v2 新增**：[`f23-mask-capability.md`](f23-mask-capability.md) —— highest_kit 与能力掩码的选核：只按显式掩码挑核、不探测机器，测试与基准可指定档位

- **v2 新增**：[`f24-i8-i32-compensation.md`](f24-i8-i32-compensation.md) —— i8 整数量化与 i32 累加补偿：行存 i8、累加用 i32 状态，预存 sum/sumsq 经八参数 finalize 减掉 VNNI 偏差

- **v2 新增**：[`f25-u1x8-bit-packing.md`](f25-u1x8-bit-packing.md) —— u1x8 位量化：每维一位、每字节八维，按位布尔运算与位计数替代浮点乘加，步长 128 与寄存器对齐

- **v2 新增**：[`f18-ram-cursor.md`](f18-ram-cursor.md) —— 外部游标：打开时二选一的存储顺序与广度优先、每节点一 bit 的 visited 位图、取页与 contended 失效

- **v2 新增**：[`f19-expansion-factor.md`](f19-expansion-factor.md) —— expansion_factor 零值按连通度两倍推导、查询游走的候选与半径随宽度变化、插入宽度改图而查询宽度只改本次

- **v2 新增**：[`f26-fp8-four-formats.md`](f26-fp8-four-formats.md) —— FP8 家族：四种八位浮点的指数/尾数取舍与软件仿真路径

- **v2 新增**：[`f27-bf16-f16-tradeoff.md`](f27-bf16-f16-tradeoff.md) —— bf16 与 f16：八位指数保范围与十位尾数保精度的取舍、往返溢出差异

- **v2 新增**：[`f29-norms-column-inline.md`](f29-norms-column-inline.md) —— 范数列：和与平方和两字段同列，前者用于补偿型 kit 的 finalize 偏差修正，后者把角距与欧氏收尾压成常数次算术；缺列时加载期从向量重算

- **v2 新增**：[`f30-quantized-rerank-compensation.md`](f30-quantized-rerank-compensation.md) —— 有损量化的召回补偿：量化索引按 expansion_factor 粗取，调用方 get 原始精度向量后重排截断；库内不重排、两次搜索间索引字节不动

- **v2 新增**：[`f31-quantization-tiers-memory-recall.md`](f31-quantization-tiers-memory-recall.md) —— 量化档位、内存与召回的三角取舍：f64→f32→bf16/f16→i8→i4x2→u1x8 每维位宽逐档减半，行内存线性降、召回随格点变粗下降、补偿算力把低档位收益拉回
- **v2 新增**：[`f32-quad-lane-distance-reuse.md`](f32-quad-lane-distance-reuse.md) —— 1-to-4 距离核：一次加载四次复用，查询片段与四个候选共享乘加，范数列完成距离换算

- **v2 新增**：[`f33-tiled-scan-batch-pack.md`](f33-tiled-scan-batch-pack.md) —— 16×16 tiled 扫描引擎：批量查询预打包、按配额流式扫描存储行、四路核完成度量换算

- **v2 新增**：[`f34-scan-scorer-quads-tiles.md`](f34-scan-scorer-quads-tiles.md) —— 扫描评分器：quads 与 tiles 的二分，编译期选具体实现，统一四列度量收尾、任务限额与阈值回调
- **v2 新增**：[`f35-cpu-class-dispatch.md`](f35-cpu-class-dispatch.md) —— CPU 类分派：类清单与父档、NumKong/StringZilla/ForkUnion 三张掩码、已编译且在档次上限内的变体表挑选
- **v2 新增**：[`f36-kernel-trampoline.md`](f36-kernel-trampoline.md) —— 内核 trampoline：`invoke_scores_` 一份流程编排加载、累加、四槽定型与度量换算，`invoke_under_target_` 按 kit 目标域让全链内联

- **v2 新增**：[`f38-neighbor-table-slot-zero.md`](f38-neighbor-table-slot-zero.md) —— 邻居表布局：首槽用哨兵、首边与释放写承担锁协议，正文读和重选写交错不承诺整行一致快照
- **v2 新增**：[`f39-visited-open-address-set.md`](f39-visited-open-address-set.md) —— 已访问集合：每线程上下文自持开放寻址哈希集，全一哨兵、标记前预留与能力分档
- **v2 新增**：[`f40-allocation-free-ram-sorts.md`](f40-allocation-free-ram-sorts.md) —— 无分配排序：固定四路网络、按键字节原地分组与堆选择，负载仍在上层预备
- **v2 新增**：[`f41-arena-growing-run-buffers.md`](f41-arena-growing-run-buffers.md) —— arena 与 growing_buffer：每线程一张 bump arena 按地址对齐切片，块只增不搬、倒回只留最宽块；growing_buffer 扩容则搬元素换地址
- **v2 新增**：[`f42-prefetch-cache-hints.md`](f42-prefetch-cache-hints.md) —— 预取与缓存提示：`object_prefetcher` 按 `line_bytes` 逐行递 `prefetch`/`promote`/`demote` 意图，`prefetches_k` 为假时整段编掉
- **v2 新增**：[`f43-narrow-scalar-mixed-arithmetic.md`](f43-narrow-scalar-mixed-arithmetic.md) —— i4x2 与 u4x2：两个四位数装进一个字节，四档套件只绑 NumKong 仿函数，解包与累加发生在 NumKong 的 `nk_dot_*` 里，累加器升到 i32
- **v2 新增**：[`f44-cross-isa-same-source.md`](f44-cross-isa-same-source.md) —— 跨指令集的同一份源码：`invoke_scores_` 只写一份，kit 常量定指令，`invoke_under_target_` 的 `requires` 与 `target` 把流程包进各自编译域
- **v2 新增**：[`f45-search-if-filter.md`](f45-search-if-filter.md) —— search_if：过滤只发生在候选的准入这一步，`predicate_fold::absorb` 先让 `contends_` 预筛再调 `ask_quad`，被拒节点照常展开，半径由匹配堆决定
- **v2 新增**：[`f46-predicate-cost-batch.md`](f46-predicate-cost-batch.md) —— 谓词代价分级与批量大小：`usearch_predicate_cost_t` 只有 cheap/expensive 两档，`predicate_of` 把回调装进 `cheap_predicate_t` 或按线程缓冲的 `expensive_predicate`，按一次调用的开销决定多久问一次
- **v2 新增**：[`f47-multiply-sparse-fold.md`](f47-multiply-sparse-fold.md) —— multiply：稀疏乘积折叠与输出预算；写完 span 后仍计准入，fold 是输出观察者，不是逐边乘法累加器
- **v2 新增**：[`f48-attend-online-softmax.md`](f48-attend-online-softmax.md) —— attend：在线 softmax 与跨分片注意力合并；同一最大与分母同步重标度，RAM 延续 carry，GPU 归一分支另行合并
- **v2 新增**：[`f49-maxsim-late-interaction.md`](f49-maxsim-late-interaction.md) —— maxsim：晚交互评分与多词行聚合；每查询词在文档词行中取最大，再跨查询词求和；走图提名与扫描各有范围
- **v2 新增**：[`f50-shared-key-multivector.md`](f50-shared-key-multivector.md) —— 共享键的多向量条目；每行独立节点，导出按行计而折叠按键聚合；`get` 的预算不等于命中数
- **v2 新增**：[`f51-key-width-uuid.md`](f51-key-width-uuid.md) —— 键宽与 128 位 UUID；统一键、整数尾部大端与单向宽化。
- **v2 新增**：[`f52-key-lookup-fanout.md`](f52-key-lookup-fanout.md) —— 键查找扇出；分片枚举、按预算回读、真实总数与导出槽分离。

## 关键取舍

**最重要的取舍是「模板矩阵替代单一实现」。** 模态 × 驻留层 × CPU/GPU 能力全部在编译期展开，热路径零虚调用；代价是代码量与编译时间巨大（`ram_index.hpp` 单文件 6849 行）。

**第二个取舍是「批处理原子性而非行级原子性」。** 一次 CAS 发一批 ID、一次水印发布整批；代价是小批可能被前面大批阻塞。

**第三个取舍是「有损量化 + 上层召回补偿」。** 类注释明确写「retrieve widely from the quantized index and rerank against the originals」——量化不是无损的。

**第四个取舍是「遍历即算子」。** 同一 `walk_` 支撑最近邻、过滤、稀疏乘积、注意力与 MaxSim，代价是 fold/rescoring 模板变多。

**与主核（多模态数据库内核）的关系**：两者在「批量可见性」「编译期/运行时路径选择」「提交点纪律」「异步 I/O 可观测性」「配置来源可查询」五个问题上同构，但主核明显更成熟——PG 有 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`VACUUM FULL`、`pg_settings.source`、`pg_stat_io`，而 USearch 的执行路径与 I/O 统计基本不可查询。

**与 AI 工程的关系**：其一，**批量写入用单一可见性水印**；其二，**量化与距离核绑定，损失由重排补偿**；其三，**过滤不破坏导航拓扑**；其四，**并行算子中间状态要可合并**；其五，**执行路径与资源状态要可观测**。

- **v2 新增**：[`f28-storage-query-scalar-dual.md`](f28-storage-query-scalar-dual.md) —— 存储标量与查询标量分离：入口把任意标量查询降到存储标量，出口按需 cast，中间全程同宽度算术

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `ram_index` / `insert` | RAM 图与批量事务插入 |
| `include/usearch/dense/types.hpp` | `geometry_t` / `search_config_t` | 冻结几何与配置结构 |
| `include/usearch/dense/ram_metric.hpp` | `quads_ladder` / `u1x8_serial_quads_kit_t` | 能力阶梯与 1-bit 量化 |
| `include/usearch/dense/ram_indexes.hpp` | `maxsim` | 多 token 批算子 |
| `include/usearch/dense/shard_checkpoints.hpp` | `save` / `load` / `finish` | 检查点提交纪律 |
| `include/usearch/utilities/nvme_device.hpp` | `io_queue_variant` | 异步 I/O 队列封装 |
| `python/usearch/lib.pyi` | `DenseIndex` / `Deferred` | Python 类型契约 |
| `cpp/usearch/dense_index.hpp` | `dense_index_t` / `on` / `deferred` | C++ 接收器模式 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)
- [NumKong 张量库](https://github.com/unum-cloud/numkong)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

USearch 与主核（多模态数据库内核）在五个核心问题上给出同构答案，但成熟度差距明显。

**「批量水印发布」对应主核的 MVCC 提交与 `pg_locks`**——两者都让一批写入对读者不可分割，但主核的锁等待与事务状态可查询。

**「编译期能力阶梯」对应主核的 `EXPLAIN ANALYZE` 算子选择**——同一接口多种物理实现，主核能报告实际选了哪条路径。

**「头最后写的检查点」对应主核的 WAL 与 `CHECKPOINT`**——提交点收敛到最后一步，主核还有崩溃恢复与进度查询。

**「异步 NVMe 队列」对应主核的 buffer pool 与 `pg_stat_io`**——都有慢介质隐藏延迟的机制，主核有块级 I/O 统计与等待事件。

**「Deferred 状态轮询」对应主核的 `pg_stat_activity`**——都能观察长操作状态，主核用可查询关系暴露。

对 agent 工程最直接的价值：批量写入要有单一可见性水印；有损优化要配上层补偿；过滤与导航分层；并行中间状态可合并；执行路径与资源状态必须可观测——PG 的可查询状态面是现成的设计模板。
- **v2 新增**：[`f53-clear-retired-shards.md`](f53-clear-retired-shards.md) —— 删除与清空：分片退休而非原地释放
- **v2 新增**：[`f54-fold-interface.md`](f54-fold-interface.md) —— 过滤与多向量共用的折叠接口：a_fold 消费、重评分侧与归约路径
- **v2 新增**：[`f55-safegraphs-file-layout.md`](f55-safegraphs-file-layout.md) —— SafeGraphs 文件：前缀、JSON 列与段内对齐，三层读前校验
- **v2 新增**：[`f56-shard-layouts.md`](f56-shard-layouts.md) —— 保存布局：按活跃分片数写 monolith 或 parts 加清单，盘面尾置与缓冲前缀
- **v2 新增**：[`f57-save-commit-point.md`](f57-save-commit-point.md) —— 保存计划：先写列数据，最后用头与清单提交
- **v2 新增**：[`f58-load-plan.md`](f58-load-plan.md) —— 加载计划：按 part 开分片与水印发布
- **v2 新增**：[`f59-checkpoint-interop.md`](f59-checkpoint-interop.md) —— 检查点跨驻留互通：一份文件三种开法
- **v2 新增**：[`f60-nvme-index.md`](f60-nvme-index.md) —— nvme_index：只读图的按块读取
- **v2 新增**：[`f61-io-queue-variant.md`](f61-io-queue-variant.md) —— io_queue_variant：同一套读请求，不同的运输工具
- **v2 新增**：[`f62-storage-walk.md`](f62-storage-walk.md) —— 存储游走：请求与完成的纯状态机
- **v2 新增**：[`f63-nvme-reshard.md`](f63-nvme-reshard.md) —— NVMe 重分片：把行换成新布局，把提交留给清单
- **v2 新增**：[`f64-blocking-files.md`](f64-blocking-files.md) —— 阻塞文件工具：偏移寻址与内存映射两种读法
- **v2 新增**：[`f65-manifest-atomic-replace.md`](f65-manifest-atomic-replace.md) —— 清单的原子替换：写满一份新文件，再用一次改名换名
- **v2 新增**：[`f66-vram-residency.md`](f66-vram-residency.md) —— VRAM 驻留：整张图放上显卡，查询向量传上去、结果读回来
- **v2 新增**：[`f67-checkpoint-residency-consistency.md`](f67-checkpoint-residency-consistency.md) —— 分片检查点在显存与磁盘上的一致性
- **v2 新增**：[`f68-checkpoint-version-refusal.md`](f68-checkpoint-version-refusal.md) —— 文件格式的版本与拒绝策略
- **v2 新增**：[`f69-c-abi-contract.md`](f69-c-abi-contract.md) —— C ABI：结构体、状态码与完成模式
- **v2 新增**：[`f70-python-typed-api.md`](f70-python-typed-api.md) —— Python 类型桩与完整 API 面
- **v2 新增**：[`f71-python-deferred-polling.md`](f71-python-deferred-polling.md) —— Python 延迟调用与协程友好轮询
- **v2 新增**：[`f72-javascript-native-addon.md`](f72-javascript-native-addon.md) —— JavaScript 原生附加模块与包装层
- **v2 新增**：[`f73-rust-cmake-binding.md`](f73-rust-cmake-binding.md) —— Rust crate：构建脚本驱动 CMake，接收器与竞技场约束输出所有权
- **v2 新增**：[`f74-shared-binding-contract.md`](f74-shared-binding-contract.md) —— 多语言绑定共享同一 C 契约，覆盖范围与错误出口各自核对
- **v2 新增**：[`f75-cpp-sdk-receivers.md`](f75-cpp-sdk-receivers.md) —— C++ SDK：接收器决定返回类型，输出窗口与竞技场的寿命分开
- **v2 新增**：[`f76-cmake-build-targets.md`](f76-cmake-build-targets.md) —— 构建目标：引擎头文件、C 接口与连接到预编译归档的 C++ 包装
- **v2 新增**：[`f77-protocol-model-checking.md`](f77-protocol-model-checking.md) —— 协议验证模型：Promela 与 GenMC 的参数化场景、断言与覆盖边界
- **v2 新增**：[`f78-layered-test-suite.md`](f78-layered-test-suite.md) —— 测试分层：依赖边界、见证、设备产物和语言绑定的行为检查
- **v2 新增**：[`f79-primitive-benchmarks.md`](f79-primitive-benchmarks.md) —— 基准套件：检索、图代数、内核与存储队列的各自口径
- **v2 新增**：[`f81-arrow-column-interchange.md`](f81-arrow-column-interchange.md) —— Arrow 列桥：输入借用、设备输出与关闭释放的生命周期
- **v2 新增**：[`f82-class-placement-ceilings.md`](f82-class-placement-ceilings.md) —— 硬件类放置：公共就绪类、上限与不能成立的布置分支
- **v2 新增**：[`f83-nvme-blocking-read-round.md`](f83-nvme-blocking-read-round.md) —— 阻塞读一轮：每个段的块覆盖、指针定位与回执收尾
- **v2 新增**：[`f85-uring-submit-abandon-policy.md`](f85-uring-submit-abandon-policy.md) —— 提交失败后的收尾：撤回未消费提交、清走已见完成与保留原错误
- **v2 新增**：[`f86-amd-submit-search-staging.md`](f86-amd-submit-search-staging.md) —— AMD 分片检索提交：校验形状与行距、贴暂存、启动游走、按行距二维写回，`attend` 只返回设备指针
- **v2 新增**：[`f87-ram-reshard-pack-and-split.md`](f87-ram-reshard-pack-and-split.md) —— RAM 重分片：目标数决定打包或拆分、关索引保证行数、拆分窗口与提交括号
- **v2 新增**：[`f88-sequence-alphabet-byte-similarity-tables.md`](f88-sequence-alphabet-byte-similarity-tables.md) —— 字节字母表：24×24 摊成 256×256、大小写折叠与归一、DNA 用最低位区分转换与颠换
- **v2 新增**：[`f89-sanitizer-abi-four-branches.md`](f89-sanitizer-abi-four-branches.md) —— 消毒器 ABI 垫片：三套实现同签名、只注解不创建、acquire/release 补回被遮挡的边、容器投毒窗口
- **v2 新增**：[`f90-shapes-codec-pose-pack-roundtrip.md`](f90-shapes-codec-pose-pack-roundtrip.md) —— 点云姿态与打包的往返、两个宽度一个形状、对齐断言、视图的静默截断
- **v2 新增**：[`f91-metal-walk-extents-and-counter-words.md`](f91-metal-walk-extents-and-counter-words.md) —— Metal 侧三个步幅、按并发路数均分的 walk_width、成对计数与补到偶数的对齐
- **v2 新增**：[`f92-world-private-and-world-mpi.md`](f92-world-private-and-world-mpi.md) —— world 接口的两种实现：单进程 barrier 直接返回、gather 是 memcpy；MPI 构造里 MPI_Init 与共享内存拆节点小组、barrier 是逻辑或全归约
- **v2 新增**：[`f93-yyjson-pin-and-mingw-toolchain.md`](f93-yyjson-pin-and-mingw-toolchain.md) —— yyjson 的 CMake 针脚（0.13.0 提交、EXCLUDE_FROM_ALL/SYSTEM、关安装、PIC、补别名）与 Windows x64 MinGW 交叉工具链（主机 clang、mingw-ar/ranlib、lld -static、FIND_ROOT_PATH）
- **v2 新增**：[`f94-ram-spawn-policy.md`](f94-ram-spawn-policy.md) —— usearch 的 ram_spawn.hpp：spawn 的几个重载、default_threads、spawn_near 与 NVMe 模板
- **v2 新增**：[`f95-python-keys-integers-bridge.md`](f95-python-keys-integers-bridge.md) —— USearch 的 python/usearch/keys.py：整数与 16 字节键互转
