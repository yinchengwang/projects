---
project: usearch
feature: amd-submit-search-staging
title: "AMD 分片的检索提交：先校验形状与行距，再把查询与输出都借到设备暂存区"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/vram_amd_index.hpp
    symbols: [vram_amd_index, submit_search_, submit_multiply_, submit_attend_, stage_walk_, launch_walk_, kernel_table_of, hip_dense_kernel_speller_t, hip_resident_blocks]
---

# AMD 分片的检索提交：先校验形状与行距，再把查询与输出都借到设备暂存区

## 先讲个场景

在 GPU 上做多查询批量检索时，最容易被忽略的不是内核算得快不快，而是「谁把数据搬到设备上」以及「什么时候能把缓冲区借出去」。若调用方传进来的是主机内存里的查询矩阵和结果矩阵，实现必须先把它们拷到设备暂存区，内核才有的读；若结果矩阵本就在设备内存，最后那一步就不该是一次设备到主机的回读。

USearch 的 AMD 分片把这件事拆成三段：一个提交函数先按行数与列数校验形状、按行距校验布局，再把查询与输出都贴到同一段暂存区里；随即按预先选好的内核表启动一次图游走；最后用带行距的二维拷贝把设备上的编号与距离写回调用方给的矩阵。提交函数返回时只表示「已排队」，真正完成要靠上下文排空。

## 一句话职责

`vram_amd_index::search` 把调用转发给 `core_`，`core_` 的 `submit_search_` 完成全部提交工作：拒绝非游走式遍历、空批次直接成功、检查结果矩阵的行数与列数是否够用、检查行距是否至少一个紧凑行宽；随后算 `gpu_walk_breadth(expansion_factor, count)` 作为扩展宽度，用 `kernel_table_of(context)` 取按设备选定的内核表，调 `stage_walk_` 把查询、heads 与输出贴进暂存区，再 `launch_walk_` 启动，最后两次 `copy_2d_async` 把编号与（可选）距离写回。

## 机制是什么

### 提交与完成是两件事

`submit_search_` 的注释写得很直白：查询、heads、两个输出和上下文在上下文排空之前都必须保持存活，跨上下文时绝不能共享同一块缓冲区。这解释了为什么提交函数不能自己释放任何东西：它把「这次检索用到这一批内存」的承诺交给调用方，只用「已排队」作为返回值的一部分。`search` 的默认 `completion` 是阻塞，但阻塞发生在 `core_.search` 的完成阶段，不在这个提交函数里。

`expected<search_result_t>` 在成功时携带 `config.count` 这一个字段，没有别的进度信息。于是「这一批做完了没有」不能从返回值推断；要判断完成，只能靠上下文（`traversal_context_t`）的排空或阻塞等待。

<figure class="wiki-viz" data-viz="usearch-f86-amd-submit-flow" data-kind="flow-chart" data-title="校验形状与行距、贴给暂存区、启动游走、二维写回四步；失败在每一步都有独立状态码"></figure>

### 三步校验各有独立失败码

第一条是 `config.traversal != traversal_t::walk_k` 就返回 `unsupported_k`：这个厂商没有扫描式遍历，只有图游走。注释在文档里对 `search`、`multiply`、`attend` 都重复了这句「a scan is asked, which this vendor has none of」。

第二条是形状：结果编号矩阵的行数必须等于查询行数、列数不小于 `count`；若调用方也要距离，距离矩阵得满足同样的条件。不满足时 `config_mismatch_k`。第三条是行距：编号矩阵的行距字节数不得小于 `count * sizeof(node_id_t)`，距离同理，否则 `unsupported_layout_k`。这两条把「形状对但内存排布错」单独区分出来，因为写回是按行距做的，行距不够就无法安全地按列覆盖。

<figure class="wiki-viz" data-viz="usearch-f86-amd-search-checks" data-kind="matrix-grid" data-title="四条输入条件与三个状态码：遍历方式、形状、行距、是否有距离"></figure>

## 数据结构长什么样

### 提交的对象是一段被切成两半的暂存

`stage_walk_` 返回的结构里有一个 `outputs` 指针，提交函数把它按字节切成两段：前 `ids_bytes = queries_count * config.count * sizeof(node_id_t)` 当作设备上的编号区，后面接着距离区（若需要）。于是内核写入的是一段连续内存，编号在前、距离在后，两者的长度由同一批参数算出。

| 量 | 由什么算 | 用在哪里 |
|---|---|---|
| `expansion` | `gpu_walk_breadth(config.expansion_factor, config.count)` | 传给 `stage_walk_`，决定游走展开的候选宽度 |
| `results_count` | `queries_count * config.count` | 编号区的元素数 |
| `ids_bytes` | `results_count * sizeof(node_id_t)` | 编号区长度，也是距离区在暂存中的起点偏移 |
| `distances_bytes` | 需要距离时 `results_count * sizeof(distance_t)`，否则 0 | 追加在编号区之后 |

注释里有一句「`The outputs may be wider than the count`」：编号矩阵的列数可以大于 `count`，而内核只写前 `count` 列；写回时用的是 `copy_2d_async(..., config.count * sizeof(...), config.count * sizeof(...), queries_count, ...)`，两端宽度都取 `count`，目标行距取调用方给的行距。这一分离让分片索引可以把多个分片的结果写进同一张结果矩阵的不同列区段。

`kernel_table_of(context)` 是另一个独立步骤：它按上下文所在设备解析出这张分片的核函数表，取不到就原样返回失败。也就是说内核选择发生在提交时，不在构造时；同一对象在不同设备上提交，可以拿到不同的表。

`hip_dense_kernel_speller_t` 把「动词 × 槽位档」拼成一个下标，`launch_` 就用这个下标去查 `kernels.functions[...]`；辅助的 `hip_resident_blocks<capability_k, vector_dtype_>(kernel, slots)` 则按该档的 launch bounds 报出每个计算单元上能常住多少个块。于是「一批查询用几个块、几个 warp、多少共享内存」不是提交时临时决定，而是由编译期能力档与运行期设备的多处理器数量相乘得到。

`vram_amd_index` 自身只是转发壳：`search`、`multiply`、`attend`、`plan_refine`、`refine` 等模板方法都把参数原样交给 `core_`，类型别名（`scalar_t`、`distance_t`、`search_config_t`）也全部取自 `core_t`。真正的提交逻辑在 `vram_amd_kernels` 里，分片结构只负责暴露一致对外接口，并保留 `api()`、`extensions()` 两个运行期句柄。因此想确认「某个动词有没有主机回读」，必须读 `submit_*_` 的实现，而不能从分片对外签名推断。

暂存区的容量是按「结果条数 × 单个元素宽度」累加得出的，不按调用方矩阵的行距计算：调用方可以给更大的行距把结果写进更宽的矩阵，但暂存侧永远只按 `count` 列留够位置，多出来的列由写回的二维拷贝负责跳着填。

距离区是否分配只取决于距离矩阵的第 0 维：若它为 0，`wants_distances` 为假，暂存里连那段空间都不会留，写回时也只做一次拷贝。这意味着「要距离就不要行距」这类组合会在形状检查处被拆开判断——编号矩阵不合格先报错，距离矩阵不合格同样报错，两者都不合格时报的仍是同一个 `config_mismatch_k`。

## 怎么实现的

### 暂存、启动、写回的顺序不能重排

提交函数的四步是严格顺序的：形状与行距校验 → 取内核表 → 贴暂存并启动游走 → 二维写回。前三步任何一步失败都提前返回，且不留下「已贴一半」的状态：`stage_walk_` 返回 `expected`，失败时提交函数直接返回其 `status`，不会去调启动。

写回用的是 `copy_2d_async`，源宽度恒为 `count * sizeof(...)`，目的行距是调用方矩阵的行距。两次拷贝（编号、距离）在同一流上依次排队，因此排空后两份输出同时就绪；若调用方只要编号，距离那次拷贝整段不执行，`wants_distances` 由距离矩阵的第 0 维是否为 0 判断。

`submit_multiply_` 与 `submit_search_` 的结构几乎一样，差别在暂存布局多了一段「计数」：编号与乘积之后还追加 `rows_count * sizeof(u32_t)` 用于每条记录的已评分数，写回时编号与乘积各做一次二维拷贝、计数做一次一维拷贝。它用的展开宽度是 `core.non_zero_expansion_factor(config)`，与检索的 `gpu_walk_breadth` 不是同一个函数，说明两种动词对上游参数的解释各自独立。

`submit_attend_` 又是另一种排布：它先为每条 token 的「第一个 head」构造一个视图，再走 `stage_walk_`，暂存里按 `blocks * (outputs_bytes + rows_count * sizeof(softmax_state_t)) + exported_bytes` 预留——输出行在前，每个 token 的 softmax 携带状态紧随其后，末尾再留出「出站时再转换标量」所需的额外字节。它还会把每 warp 的额外 scratch 加进 `scratch_bytes_per_warp`，并在启动前把 `missed_` 计数器清零。这条路没有把结果拷回主机：返回的是设备上的输出指针 `device_outputs`，注释说明分片索引会把其他分片的结果汇集到后续的暂存区。三个动词因此并不共享同一套写回策略。

<figure class="wiki-viz" data-viz="usearch-f86-amd-staging-layout" data-kind="state-diff" data-title="编号区、距离区与计数区的相对位置，以及在设备或主机结果矩阵时的回读差异"></figure>

### 过滤检索直接拒绝

`search_if` 在 `vram_amd_index` 上的文档只说一句：过滤检索被拒绝，因为主机上的谓词无法在内核游走中运行；状态码固定为 `device_k`。这与 CPU 层「过滤搜索先扫描再回退」的语义完全不同：GPU 层的游走是整段内核，没有可以插入主机回调的位置。提交函数里也没有为谓词留任何暂存空间。

### 驻留块数由能力档与设备宽度相乘

`resident_blocks_(kernel, slots)` 把 `hip_resident_blocks<capability_k, vector_dtype_>` 的结果原样转发：给定内核与槽位档，返回每个计算单元上能常驻的块数。`launch_insert_` 就是用 `core.device_.multiprocessor_count * resident_blocks_(insert_k, candidate_slots)` 算出插入的网格宽度，让每一波次都排在同一张设备上，且未超出设备可并发的块数。检索路径不直接算这个乘积，但 `launch_walk_` 用的是同一张按档组织的函数表，因此「一趟游走要占多少块」同样取决于编译期能力档。

## 一次操作里数据怎么变

设调用方一次传 4 条查询、`config.count = 8`、结果矩阵每行 16 列（行距是 16 个编号宽度），并要求距离。校验通过：行数 4 匹配，列数 16 ≥ 8，两个行距都不小于 8 个元素宽。`expansion` 由展开因子与 `count` 算出；暂存区按 `4 * 8` 条结果分配编号区与距离区。启动游走后，编号写在前 8 列、距离写进距离区。

若结果矩阵本就在设备内存，最后那次 `copy_2d_async` 是设备到设备，主机侧看不到任何结果字节；提交函数读不到结果，只能凭上下文排空后由调用方去读。若结果矩阵在主机内存，这次拷贝就是一次设备到主机的批量回读，`blocking` 的完成语义才让调用方在返回后安心读它。

把 `count` 改成 16、矩阵列数仍是 16 时，校验照旧通过，暂存区扩大一倍；若矩阵列数只有 8，则 `config_mismatch_k` 在形状检查就拦下，暂存与内核表都不会被触碰。这三组情形的差异只在主机侧一次整数比较，却决定了后续是「正常写回」还是「提前返回」。

```text
查询 4 × count 16 × 列 16  → 通过，暂存 64 条结果
查询 4 × count 16 × 列 8   → config_mismatch_k（列数不足 count）
查询 4 × count 8  × 列 16  → 通过，写满前 8 列，后 8 列不动
```

若把行距改成 8 个编号宽度，校验通过但内核只能写满 8 列，剩余 8 列保持调用方原值；这解释了为什么行距校验用的是「不小于 `count`」而不是「等于」。若调用方把 `config.traversal` 设成扫描，提交第一步就返回 `unsupported_k`，此时暂存区尚未分配，内核表也没有取。

再看 `attend`：设一次传 6 条 token、`head_count = 3`，则 `rows_count % head_count == 0` 才通过；第一 head 视图是「从 `queries.start` 起、每 3 行为一组、行距乘以 3」的部分视图。暂存按块数 ×（输出行字节 + 每条 token 的 softmax 状态字节）再加额外出站字节分配，启动前把 `missed_` 归零。与检索不同，它不把结果拷回主机，而是返回设备上的输出指针，交给分片索引在后续暂存里拼接——这也是它需要「额外出站字节」的原因。若 `head_count` 为 0 或不能整除行数，报的是 `shape_mismatch_k`，而不是形状类的 `config_mismatch_k`。

## 关键取舍

- **把校验前移到提交，而不是交给内核。** 形状与行距在主机侧一次算清，失败立即返回具体状态码；代价是提交函数要重复一套与内核相同的形状假设，任何一侧改动都要同步。
- **输出先贴到暂存区再写回。** 内核不直接写调用方的矩阵，而是写暂存，再用带行距的二维拷贝对齐目标。这允许目标行距大于 `count`、允许分片共享一张结果矩阵的不同列区段；代价是多一次拷贝与一段暂存内存。
- **只在提交时选内核表。** 内核表绑定上下文所在设备，同一索引对象可在不同设备上提交。代价是构造时不校验设备能力，第一次提交才可能因为取不到表而失败。

## 边界与常见误解

- **返回成功不等于结果可读。** 提交只表示已排队；`search_result_t` 只带 `count`，没有进度。要读结果必须先让上下文排空，否则拿到的可能是内核尚未写完的缓冲。
- **输出在设备上时不存在主机回读。** 那一步反而变成设备到设备拷贝，主机侧不出现结果字节；把「提交函数返回」当成「结果已在主机」会读到旧数据。
- **过滤检索在这条路径上没有「回退」选项。** `search_if` 固定返回 `device_k`，不是暂时不支持某个谓词类型，而是主机谓词无法进入内核游走这一结构限制。
- **三个动词的写回策略并不统一。** 检索与乘法把结果用二维拷贝写回调用方矩阵，`attend` 只返回设备上的输出指针；把「提交即写回」推广到全部动词，会误以为注意力算子也有主机侧结果。
- **状态码与原因不是一对一。** 同一个 `unsupported_k` 既可能是「要求扫描式遍历」，也可能是「查询或 heads 的标量无法在设备上转换」；`unsupported_layout_k` 既可能是行距不够，也可能是查询或 head 行距过紧。只看状态码无法定位是哪一条校验拦下的，需结合调用参数判断。

## 源码落点

- [分片类型与对外转发](/D:/opensource-repos/vector/usearch/include/usearch/dense/vram_amd_index.hpp#L829-L935)：`vram_amd_index` 如何把 `search`、`multiply`、`attend`、`plan_refine` 转发给 `core_`，以及 `key_of`、`find_each` 的可见性约定。
- [检索提交的三段校验与暂存](/D:/opensource-repos/vector/usearch/include/usearch/dense/vram_amd_index.hpp#L483-L538)：`submit_search_` 的遍历方式、空批次、形状、行距校验，以及暂存切分与两次二维写回。
- [乘法的提交与计数区](/D:/opensource-repos/vector/usearch/include/usearch/dense/vram_amd_index.hpp#L540-L582)：`submit_multiply_` 的暂存布局与三次写回，`non_zero_expansion_factor` 的另一种展开口径。
- [过滤检索的拒绝](/D:/opensource-repos/vector/usearch/include/usearch/dense/vram_amd_index.hpp#L1101-L1111)：`search_if` 的状态码注释与转发位置。

## 参考

- [USearch 源码：AMD 分片索引](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/vram_amd_index.hpp)：本页依据的源码位置；未在本机编译该头，未在 AMD GPU 上运行。
- [USearch 的 VRAM 索引说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/README.md)：设备索引的分层与厂商差异；本页只用它做交叉核对，不引用未验证的性能数字。

## 与主核 / AI 的关系

把多查询检索搬到 GPU 时，一次「提交成功」只买到了排队位，不买到可读结果：主机与设备的内存归属决定了最后那一步是设备内拷贝还是回读。对依赖检索结果的模型流程，这意味着必须在排空之后才认为数据可用，并且不能用提交返回值判断可见性。过滤、扫描这类无法进入内核游走的语义在这条路径上是被明确拒绝的，而不是静默降级。
