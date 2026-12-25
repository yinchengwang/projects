---
project: usearch
feature: class-placement-ceilings
title: "硬件类放置：上限约束、就绪设备与降级边界"
page_type: feature
schema_version: 2
refs:
  - path: src/classes.hpp
    symbols: [cpu_class_t, gpu_class_t, gpu_placement_t, parent_class_of, gpu_class_under_ceiling, pick_gpu_class, resolve_placement, numkong_capabilities_of, stringzilla_capabilities_of, cuda_class_k, hip_class_k]
  - path: include/usearch/utilities/types.hpp
    symbols: [gpu_device_t, gpu_devices_capacity_k, highest_kit, kit_compiled]
  - path: c/usearch/types.h
    symbols: [usearch_cpu_class_t, usearch_gpu_class_t, usearch_vram_options_t, usearch_gpu_devices_t, usearch_gpu_devices, usearch_executor_for_vram, usearch_executor_for_ram, usearch_nvme_options_t]
  - path: src/lib.hpp
    symbols: [pick_cpu_ceiling, cpu_ceiling_t, cpu_rung_fits, forkunion_capabilities_of, waiter_for_cpu_class, atomic_ref_for_cpu_class, cache_hints_for_cpu_class]
  - path: src/CMakeLists.txt
    symbols: [usearch_variants, usearch_setup_target, usearch_object_library]
---

# 硬件类放置：上限约束、就绪设备与降级边界

## 先讲个场景

同一发行版可带多种处理器和显卡的代码。应用可通过 `cpu_class_ceiling` 或 `gpu_class_ceiling` 限制所用档位，便于在不同主机上对照和验证。对 GPU，除了上限，还要选同一厂商的清单序号，并检查哪些类已经由驱动加载。多卡索引不能各取一张卡的最高类，而要在共同加载的类里选择；协调各分片时也不能把同一个序号的设备当作不同分片。因此这里要分三项输入：硬件允许的档、已加载的档、各调用实际选择的类。不同索引的执行器构造也各有入口，列出的显卡并不等于它会被按同样方式使用。测试应以单次解析的表、加载位与选项为边界，不把未实测的设备性能当成档位定义。下面先区分 CPU 上限、GPU 公共类和具体构建选项，再沿着 `resolve_placement` 看何时可以选择一个类或拒绝请求。

## 一句话职责

硬件类别把处理器、GPU 或存储执行器分成具名档位。类表和配置提供范围上限。回退可沿实际实现的父类关系进行；`resolve_placement` 对非法上界、越界序号、混厂设备或无法满足上限的公共加载集合返回失败，而不是改换默认设备或舍弃部分分片。

## 机制是什么

### 类名不由机器性能排序

父类关系由每类对应的分支给出；NVIDIA 与 AMD 分别属于不同的设备枚举，不能仅按名称相近或序号相邻就合并为一档。`parent_class_of` 决定 CPU 回退关系，GPU 的 `gpu_class_under_ceiling` 则沿该厂商的父级逐级检查上限。例如 `serial_k` 是 CPU 的便携档，苹果平台和高性能指令集档也有各自父级；这些表可同时出现，但并不表示同一发行包编入全部档位。能否选用仍要检查对应单元，不能把枚举列得更长当作性能排序的依据。

### 类上限限制可选择的档，不等于容器容量

CPU 的 `usearch_cpu_class_t` 限制允许执行哪些核。内存域绑定的执行器先用上限筛选主机能力，再把配置交给可用的实现。`classes.hpp` 比较目标能力、父链和已加载的类，不探测主机。GPU 的 `gpu_class_ceiling` 限制选择；厂商、序号与加载集合共同决定可选档。即使每个设备都能列出，也不允许只给其中一张使用更高的类。所选结果可由 `gpu_placement_t` 返回，后续入口再按该档与自己的支持表检查实现。上限本身不替代这些检查。

<figure class="wiki-viz" data-viz="usearch-placement-ceiling-matrix" data-kind="matrix-grid" data-title="三个输入轴：设备、已加载类与上限"></figure>

## 数据结构长什么样

| 表达 | 里面是什么 | 如何被使用 |
|---|---|---|
| `cpu_class_t` / `usearch_cpu_class_t` | 便携边、硬件生成档、若干尚未普遍发布的编译类以及未知值 | 表示功能族用于分类；C 辅助函数把命名码转成内部枚举，通用未知项为空意图。 |
| `gpu_class_t` / `usearch_gpu_class_t` | 厂商与设备代际；包括同一代的不同类型和专用存储通路相关档 | 位、父类、所属厂商不是同一件数；类是否由本轮发布则可从宏和加载清单继续做。 |
| `gpu_device_t` | vendor、vendor ordinal、architecture 主次、warp lanes、计算单元、内存与名称 | 这是对某设备的描述，不意味着代码能用名称匹配出精确可运行的类，也不是判断设备作者是否有性能优势。使用登记类型时还要区分实际厂商、设备序号和显卡系列。 |
| `usearch_vram_options_t` | USearch 序号表、计数、每分片容量、可设的 `gpu_class_ceiling` | 索引的 device 表只在该调用中读取；默认无限制不是要求全部厂商混合协作。 |
| `usearch_nvme_options_t` | 路径表、路径数、`cpu_class_ceiling` | 这里限制走图与提交所需的主机类；路径封装的是设备或目录，不是识别硬件的传输参数。 |
| `gpu_placement_t` | vendor、选出的 class、loaded 掩码、到序列表和位置范围的 span | 返回凭输入表与加载掩码构成的放置结论，不保留表项的复制版本。 |
| `highest_kit` / `kit_compiled` | 优先顺序、目标能力编译条件与 stub 判断 | 类之外的一层选核：即使类通过，缺某些成员或具体 kit 仍要在实例选择上受约束。 |

C 的 `usearch_gpu_devices_t` 同时给容量、实际总数和输出列。填充后返回实际设备清单，输出列容量只是缓冲区所能容纳的数量。调用者不能只知道可写得下几项，还必须看总计数，避免遗漏更后面的设备。`usearch_gpu_device_t` 是驱动报告的结构，字段齐全也并不会自动加载驱动。VRAM 执行器和 NVMe 执行器各有选项与流或路径的约定，名称很像不意味着可互相替代；设备能打印出的规格也不代表每一代核都已经编译和加载。具体能执行哪一档，还要看其生成和分派入口使用哪个能力表，不能由字段宽度决定。这里的主要使用是得到可运行、可验证的类范围，不是生成硬件排行或估算吞吐。

## 怎么实现的

<figure class="wiki-viz" data-viz="usearch-placement-family-tree" data-kind="graph-relate" data-title="代数关系图：NVIDIA 代际的路径并不经过 RTX 兄弟"></figure>

### 编译条件会随父级继承

`src/CMakeLists.txt` 调用 `usearch_cpu_class` 逐族描述父类、增量套件和所需标志。父类继承它的条件，新类再合并自己相对父新增的条件；未通过编译能力验算的类不会被多版本构建保留。某些实现按父类编译它的变体，因此枚举中有一个能力和一套源，并不表明其在产物里实际存在。单版本则选择受设置约束的一个编译类，无限制的多版本表不会照抄过来。这里的保守裁剪既可省编译单元，也让分派表与构建的可用类一致。

### 没有机器探测也能衔接库能力

`src/classes.hpp` 的 `numkong_capabilities_of` 和 `stringzilla_capabilities_of` 把具名类转成两个依赖各自的能力集。它们是编译时可以计算的查找表，桌面上同一个类不因一台旧主机启动而悄悄变低档。源码有显式的代际映射：Ada 接入此前的基础位，部分后来的独立指令族不直接出现在那条继承里；Apple GPU 档及 AMD CDNA 第三四代与第五代也不是只按大小做单调集合并。第五代从 ROCm 基础重新构链，显式降低到较旧策略可能失去它并不提供的计算类型。能力映射有逐代分支，不能把父亲链和全部 NumKong 位当作可以互证的同图。

### 设备厂牌、编号和类由清单给出

`gpu_device_t` 表示驱动回报的设备；`loaded` 是对应加载掩码。`pick_gpu_class` 按厂商定义的梯子逐档检查类和已加载位，只考虑满足上限的候选。目标库能力表说明想要选哪些算法，运行时加载位说明当前有哪些单元可用，二者分别由 `numkong_capabilities_of` 和加载记录取得。`resolve_placement` 先核上界本身及设备所属厂商与序号，再求公共加载位；缺失不随便用另一个卡或用硬件名称来替代。

### 多设备先求定型所需条件

GPU 放置流程用共同的 vendor 检查设备集合，不应将两张不同厂商的卡塞进同一份设备布局而认为全部可调度。逐设备取加载单元的交集，保证每张卡都具备所选类，随后在该交集下按上限找到一档。位置列表为空时，索引解析有默认设备零的回退；执行器在不同传参路径中会选择列出的第一个可用厂商等，不把两者一视同仁。类上限没有明确可满足的级别时，`resolve_placement` 返回的 `unknown_k` 可以作为无法运行的结果处理，而不是把初始化要求放宽为不必支持这些设备。这里的失败与硬件存在性无关：能列出 GPU，也不表示队列或对合成的类被编译。

主机执行器把线程分配到各内存域。`usearch_executor_for_ram` 交给构造器的是 `threads`、`scratch_limit` 和内存域等选项；在 `ram_spawn.hpp` 里，零线程先取 `default_threads`，非零则保留调用者所给定的数量。`spawn_near` 指定一个域，若该域没有本机可用的计算域，它返回参数错误；平铺执行器的 `caller_inclusive` 路径会从允许能力去掉把内存放到指定域的能力。线程数和内核选择要分别看各自的检查；类权限不会解决资源放置。

### 主机的暂存预算、类别与核选择

RAM 执行器的内存域表决定线程放在哪里；源码给出的默认线程数是八分之七，用以保留有序发布路径的余量，并不是所有场景固定的最佳值。零值取 `scratch_limit` 的默认配额，给每线程工作区设限；这个暂存用量与索引的分片容量不是同一笔账。所选主机类决定算法核，而工作区耗尽报内存错误，不是该核没有编译。普通 C 辅助函数也不接管调用线程与外层数据的同步。

### 原子引用与等待方式随核选择

例如 `shapes_ram_variant` 把 `waiter_for_cpu_class`、`atomic_ref_for_cpu_class` 的结果用作索引的等待与原子引用类型。`forkunion_capabilities_of` 将 CPU 类映射到依赖库的能力位；这描述同步和缓存操作的实现，不检查调用者的内存访问权限。

### 能列出的设备不自动成为可选择档位

`usearch_variants` 按算法、模态和后端分别列举编译单元。某 CPU 行缺了某个多版本类时，可回退到最近被列入该行的祖先；这里的祖先取自构建表的父类关系。GPU 也有按厂商定义的档位链，部分实现把设备代码打进随库加载的二进制。具体能否调用某成员还要检查实际支持表，例如同一 CPU 类不会自动补出程序没有编入的量化或比较核。`shapes_vram_nvidia_variant` 的梯子只有 Blackwell 与 Ampere，像这样的省略体现在各产品线的表里。

### 父链并不等于枚举顺序

例如显卡类 `nvidia_blackwell_k`、`nvidia_blackwellrtx_k` 和 `nvidia_hopper_k` 的父指向都是 `nvidia_ada_k`，并非逐个接着枚举的前项。`nvidia_blackwellrtx_k` 出现在同代别的产物表里，也不代表它是 `nvidia_blackwell_k` 的子节点。上限对照沿该家族的父链寻找，所以 RTX 的某类不能自动继承所有数据中心的 Blackwell 能力。`amd_cdna5_k` 则归回 ROCm 基础，而不是接到 CDNA4。这种不单调的图正是不能只用枚举大小判断的原因。

### 硬件类别与名校核表并不完全相同

类上限只筛选能用的核与实现，不检查外层并发协议。输入是否保持有效、调用期间是否同步，由相应入口和调用者约束。`numkong_capabilities_of`、`forkunion_capabilities_of` 等表回答的是代码选核，不是访问权限。

### 存储引擎需单独看平台路径

具体可使用哪一种存储类，仍要看平台和当前配置。引擎枚举包括阻塞读、Linux AIO、io_uring 的不同入口、SPDK 与 Windows I/O 环。未指定引擎时程序选择支持的实现，不一定得到某个最快的档；透传模式或用户态驱动需要指定并配置相符的路径，不符合要求的组合可能在初始化即被拒绝。主机线程和异步设备的等待策略也非一一对应，不能只因使用了同一个类别词就认为每条后端路径都可用。

<figure class="wiki-viz" data-viz="usearch-placement-flow" data-kind="flow-chart" data-title="一次放置的输入、拒绝与已解析输出"></figure>

### C 接口拒绝不匹配的放置请求

选择从同时满足上限与公共加载集合的类开始；如果只有更低的新档不满足上限，就不能选它。若上限内仍有可用的普通 REACHABLE 类，`resolve_placement` 返回该类，它的 `gpu_class` 可以不同于上限给出的最高档。找不到共同候选时返回 `unknown_k`。解析成功只代表这个选档条件成立，执行仍会检查成员或具体核的支持。

## 一次操作里数据怎么变

例如一个默认的新 GPU 放置请求，`resolve_placement` 将 `positions` 指向局部数组内的单个零，而不是改写选项的设备表。它读取该设备厂商，把 `loaded` 与这张卡加载的位相交。上限没有指定时，实际选择仍由 `gpu_ladder` 中的枚举优先顺序与可用的加载位共同决定；找到的 class 和位置区间随返回值一起给出，后续调用才去构造执行器。若表内序号越界、设备跨厂商、上限不合法，结果不带可用放置。

两个设备时则可先查 `vram.devices` 中每一项：只有每项的厂商和序号合法，`placement.loaded` 才得到交集。这个交集允许共同候选的选择，不允许把没有列进清单的卡算进来。若两张卡属于不同厂商，前一张的厂商已经写入结果后，第二张触发 `config_mismatch`，上层依调用约定处理。当前入口的这个分类错误不当作成功，也不必先把所有设备合成一组再校正所属厂商。当输入是跨厂商的一对设备时，拒绝发生在按上限选择具体类之前，所以不能用上限内还有某一张卡支持的档来掩盖这一不满足。

并行执行是否安全还取决于这次交集选择只针对清单里的设备。实际执行仍需看相应索引生成的成员以及多线程对数据的读写规则。例如 `dense_scratch::prepare` 在 RAM 路径调用 `reserve(0)` 清空各线程工作区的已用长度，再按 `executor.size()` 建立上下文。每个上下文拿到对应线程的 arena，它保留 `scratch_limit` 对应的容量和已有存储，供下一步继续使用。清理的不是容量，也不是设备中的原数据。与此同时，索引构造仍接收只对共同支持的类有效的选项，队列建立属于返回类之后的步骤。

`resolve_placement` 接收显式 `loaded` 掩码，不代表它会调用驱动重新探测或验证现场；涉及实际加载状态的调用仍须读对应入口。

因此，一次真实设备操作依次检查选档、成员与实际工作条件；它们不是同一个布尔值。这个 GPU 分支若随后创建队列或执行器失败，调用方仍需处理错误；解析选出的类不保证整个设备操作成功。

## 关键取舍

细分类便于按处理器选择实现，也允许在同一责任内限制所用核。代价是构建表、父链和设备加载状态要吻合，档位较低也不能证明某成员已经编入。拒绝混厂设备可避免错误布置，但不能替代数据或资源检查。多卡布置需确认共同支持的类；某组设备不满足时，要明确换设备或放宽约束，不自动忽略其中一张卡。

## 边界与常见误解

- **存在高版本类名称，不代表就编有该类单元。** 是否保留取决于构建条件与产物中的变体表；例如当前 ARM 类 `arm_wfe_k` 的注释明确 `no build compiles it yet`。不能只凭枚举项推断某个发行包具备对应实现。
- **不同家族的父类不同。** NVIDIA 的 Blackwell、Blackwell RTX 与 Hopper 都列 ADA 为父级；AMD CDNA5 的父级是 ROCm 基础。上界只检查该设备的父链，不把全部枚举项当作祖先。
- **矩阵形状与 GPU 档位分别描述数据和设备。** `tensor` 携带形状、标量和步长，GPU 类及设备条目携带厂商和代际。选到一档后，仍要按 `highest_kit` 的优先级检查具体编译实现和脚本中的可用成员。
- **参数校验不能代替设备操作。** `resolve_placement` 拒绝混厂、越界、无效上界和无可用公共类；上层是否降级、采用默认设备，仍需看入口本身。
- **存储引擎、CPU 类和线程数各自配置。** `usearch_nvme_class_t` 选择 I/O 引擎；`cpu_class_ceiling` 选择执行档；分片容量决定每片能存多少。这些字段不能证明并发协议正确。
**本轮只读源码，未启动 GPU、NVMe 或构建检查。** 上表与选档分支来自题目所涉实现，不是设备运行报告。

## 源码落点

对照 [CPU 分类及父类](D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L625-L637) 和 [C 的类枚举与 VRAM 配置](D:/opensource-repos/vector/usearch/c/usearch/types.h#L643-L732)、[GPU 选项与 NVME 选项](D:/opensource-repos/vector/usearch/c/usearch/types.h#L1105-L1158)。放置实现看 [GPU parent_class_of 与 ceiling](D:/opensource-repos/vector/usearch/src/classes.hpp#L639-L664)、[交集的入口](D:/opensource-repos/vector/usearch/src/classes.hpp#L714-L763)，以及 [设备事实与范围](D:/opensource-repos/vector/usearch/include/usearch/utilities/types.hpp#L1958-L1984)。整轮约定见 [C 执行器与 GPU 列表](D:/opensource-repos/vector/usearch/c/usearch/types.h#L1347-L1403)；生成和变体约束见 [src 构建父级与门槛](D:/opensource-repos/vector/usearch/src/CMakeLists.txt#L653-L721)。

## 参考

- [USearch 检出的分类实现](https://github.com/unum-cloud/usearch/tree/main/src) 用于核对给定类别、构建门控和边界，不按外品牌号猜可用性。
- [NumKong](https://github.com/ashvardanian/NumKong) 提供算术能力位和实际核表的来源；其整体支持上限不替代 USearch 的本地类选择。
- [ForkUnion](https://github.com/ashvardanian/ForkUnion) 提供可在特定原子引用、等待和调度族上观察的上游实现。

## 与主核 / AI 的关系

用同一模型离线验证和在线检索时，在不同处理器上将同一个发行包挑出不同高等级核，会让复现和诊断复杂。权重向量、过滤、任务并发以及图的读写方式，应结合顶层类范围、准确支撑这些操作的投影及现场实际核一起解释。从量化模型把少量数据放在显存可提高规模，硬件放置仍要对每张卡支持哪些指令及所有合作者共有的最低类负责。本项目描述这些配置和选择，而不是自动为更大的模型定出最佳 GPU 数或为业务吞吐担保。
