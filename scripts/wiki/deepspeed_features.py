# -*- coding: utf-8 -*-
"""DeepSpeed 的特性清单与图规划（wiki v2）。

**这份文件与 pgmq_features.py / TransformerEngine 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。DeepSpeed 不是推理服务、不是单个
算子库、也不是通用并行训练框架——它是「把训练塞进显存」的那一层：ZeRO 把
优化器状态、梯度、参数按数据并行组切开，混合精度把主权重留在 fp32 而把
计算放到 fp16/bf16，通信层把散碎梯度合成桶再 reduce-scatter，量化把权重压
到 8/4 bit，offload 把优化器状态和分片推到 CPU/NVMe，推理侧则用注入 +
CUDA graph + 分块 KV cache 跑前向。卡点集中在参数状态机三态跃迁、分片对齐
与 padding、桶容量与 reduce-scatter 的编码、动态 loss scale 的迟滞、量化
分组与 bit 位打包、KV cache 块分配器，以及检查点里「分片态如何落盘与还原」。

源码锚点（实测自 D:\\opensource-repos\\ai-llm\\DeepSpeed，202,554 行 / 994 文件，
T2-中档）：
  deepspeed/runtime/zero/partition_parameters.py          2,524 行 —— Init/参数
      分片、ZeroParamStatus 三态、_partition_param、_all_gather、
      GatheredParameters、量化分片与 _reduce_scatter_gradient
  deepspeed/runtime/zero/partitioned_param_coordinator.py   721 行 —— 前反向
      参数预取/释放、ZeRoTraceMode 轨迹缓存、InflightParamRegistry
  deepspeed/runtime/zero/parameter_offload.py               682 行 ——
      DeepSpeedZeRoOffload、Stage-3 hook 装配、持久化参数阈值
  deepspeed/runtime/zero/stage_1_and_2.py                 4,273 行 ——
      DeepSpeedZeroOptimizer、ipg_buckets、fp32 单分区、弹性检查点状态
  deepspeed/runtime/zero/stage3.py                        4,681 行 ——
      DeepSpeedZeroOptimizer_Stage3、partition_grads、分片 allgather
  deepspeed/runtime/zero/config.py                          448 行 ——
      DeepSpeedZeroConfig 全部默认值与 overlap_comm 推导
  deepspeed/runtime/zero/offload_states.py                  113 行 —— exp_avg /
      exp_avg_sq 的 offload 与 reload
  deepspeed/runtime/zero/tiling.py                          296 行 —— TiledLinear
  deepspeed/runtime/fp16/fused_optimizer.py                 557 行 —— FP16_Optimizer
      与 unscale_and_clip_grads
  deepspeed/runtime/fp16/loss_scaler.py                     360 行 ——
      DynamicLossScaler / CreateLossScaler
  deepspeed/runtime/comm/coalesced_collectives.py           143 行 ——
      reduce_scatter_coalesced、all_to_all_quant_reduce
  deepspeed/runtime/engine.py                             6,368 行 ——
      DeepSpeedEngine、backward/step、save_checkpoint/load_checkpoint
  deepspeed/runtime/activation_checkpointing/checkpointing.py 1,264 行 ——
      partition_activations 与连续缓冲
  deepspeed/ops/fp_quantizer/quantize.py                    178 行 —— FP_Quantize
  deepspeed/inference/engine.py                             659 行 —— InferenceEngine
      与 CUDA graph 捕获
  deepspeed/inference/quantization/utils.py                 292 行 —— 推理侧
      Quantizer/DeQuantizer 与 uint4 打包
  deepspeed/inference/v2/engine_v2.py                       268 行 ——
      InferenceEngineV2 的 put/query/can_schedule
  deepspeed/inference/v2/ragged/kv_cache.py                 205 行 —— BlockedKVCache
  deepspeed/inference/v2/ragged/blocked_allocator.py        105 行 —— 块分配器
  deepspeed/inference/v2/ragged/sequence_descriptor.py      280 行 —— 序列的
      KV 块生命周期
  deepspeed/module_inject/replace_module.py                 720 行 ——
      generic_injection 与注入策略
  deepspeed/module_inject/auto_tp.py                       1,241 行 ——
      ReplaceWithTensorSlicing 与 strided_copy 的权重切片

**与同域前序项目的对照**：
  - TransformerEngine 是**算子层**：它替换 nn.Linear 与注意力，量化和 FP8
    GEMM 都在算子内部完成，不理解优化器、不理解数据并行。DeepSpeed 是**编排
    层**：它不动算子形状，改的是「参数在哪张卡上、什么时候 gather、梯度怎么
    归约」。两者都会出现量化，但 TE 的量化单位是权重张量本身，DeepSpeed 的
    量化单位是「按 group_size 分组的分片」，且只在推理与 ZeRO-3 非训练参数上
    开启，这是源码事实（quantized_nontrainable_weights）。
  - Megatron-LM 的切分对象是**层内张量与层序列**，DeepSpeed 的切分对象是
    **优化器状态与参数副本**；DeepSpeed 不做层内的 head 切分与层间的激活
    中转，所以清单里不用 Megatron 的并行词，也不写它们。
  - 前序的向量/存储项目全部不相关；可复用的只有图的形状：faiss 的
    `space-scale` ≈ 这里三份显存的分片比例，leveldb 的写缓冲 ≈ 这里的
    ipg_buckets，memcached 的 slab 分配 ≈ 这里的 BlockedAllocator 块链表。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "ZeRO 三阶段：从优化器状态分片到参数分片",
    "ZeroParamStatus 三态与 ds_tensor 分片张量",
    "_partition_param：对齐、切分与 free_param 释放",
    "GatheredParameters 上下文与修改者 rank",
    "前反向参数预取与释放的协调器",
    "前反向轨迹缓存与失效",
    "ipg_buckets 的类型分桶与容量上限",
    "reduce_scatter 与 use_multi_rank_bucket_allreduce 的选择",
    "overlap_comm：归约与反向计算重叠",
    "fp16_groups 与 fp32_groups_flat 的主权重关系",
    "动态 loss scale 的窗口、迟滞与延迟切换",
    "fp16_groups 与 fp32_groups_flat 的主权重关系",
    "reduce_scatter_coalesced 的交织批处理",
    "all_to_all_quant_reduce：qgZ 的两级通信",
    "FP_Quantize：分组、位宽与尾数位",
    "优化器状态的 CPU offload 与回装",
    "参数 offload 到 NVMe 的三态与换入换出",
    "激活检查点与分片激活",
    "InferenceEngine 的注入与权重加载",
    "InferenceEngineV2 的 ragged 批与可调度性检查",
    "BlockedKVCache 的块布局与分配器",
    "DeepSpeedEngine 的 backward 与 step 编排",
    "检查点：分片落盘与还原路径",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A ZeRO 分片与参数状态机", [
        ("ZeRO 三阶段：从优化器状态分片到参数分片",
         "用户只改配置里的 stage 数字，就能把优化器状态、梯度、参数逐级按数据并行组切开，用通信换显存",
         [("space-scale", "优化器状态、梯度、参数三份显存的分片比例",
           "让读者看到 ZeRO-1 只切优化器状态、ZeRO-2 再切梯度、ZeRO-3 连参数一起切，从而理解档位提升省下的是显存而付出的是集合通信"),
          ("matrix-grid", "stage × 分片对象的三行两列对照",
           "让读者看到前两档参数仍是全量副本、第三档每个 rank 只留 1/N，从而理解 ZeRO-3 每次前向都要 allgather 而 ZeRO-1/2 不需要"),
          ("flow-chart", "DeepSpeedZeroConfig.stage 决定实例化哪个优化器类",
           "让读者看到 stage 取值在初始化时就把路径分到 stage_1_and_2 或 stage3，从而理解一次训练里不能中途换档")]),

        ("ZeroParamStatus 三态与 ds_tensor 分片张量",
         "同一个 torch Parameter 在不同 rank 上装的内容不同；框架用一个状态字段判断「现在能不能算」，用户不用手动 gather",
         [("struct-layout", "Parameter 上挂的 ds_tensor、ds_numel、ds_status",
           "让读者看到 ds_tensor 只有 1/N 元素、ds_numel 记的是全量长度、ds_status 记 AVAILABLE 或 NOT_AVAILABLE 或 INFLIGHT，从而理解一个参数同时有两套长度语义"),
          ("state-diff", "allgather 前后 ds_status 与 param.data 的差异",
           "让读者看到 gather 时 ds_status 从 NOT_AVAILABLE 经 INFLIGHT 走到 AVAILABLE、param.data 从空张量换成全量视图，从而理解「可用」是被显式标记的状态而不是靠 data 空不空推断"),
          ("step-machine", "fetch 到使用到 release 之间 ds_status 的推进",
           "让读者看到每次 release 都把 param.data 换成 torch.empty(0) 再回到 NOT_AVAILABLE，从而理解显存回收是状态机的一步而不是等 GC")]),

        ("分片对齐与 padding",
         "参数元素数除不尽卡数时不会报错：框架先补齐到可整除，再按 rank 切，代价是每张卡多留一点空位",
         [("curve-plot", "padding 比例随 ds_numel 与 world_size 余数的变化",
           "让读者看到余数为零时不补、否则补到整除，从而理解小参数被放大到接近 world_size 倍是每卡固定开销的一部分"),
          ("struct-layout", "flat 参数补齐成 aligned_size 后的分区边界",
           "让读者看到 partition_size 是 aligned_size 整除 world_size、start 是 partition_size 乘 rank，从而理解每个 rank 的偏移是算出来的而不是分配来的"),
          ("flow-chart", "start 与 end 落在 ds_numel 内外的两条拷贝分支",
           "让读者看到末尾 rank 只拷 elems_to_copy 个元素、其余留空，从而理解 padding 区不是垃圾数据而是零填充位")]),

        ("_partition_param：对齐、切分与 free_param 释放",
         "训练开始时框架把每个参数切成 1/N 并丢掉本地那份全量拷贝，之后每次前向再临时拼回来",
         [("step-machine", "_partition_param 从算 aligned_size 到 free_param 的推进",
           "让读者看到它先建空分片、再 narrow 出本 rank 的区间拷进去、最后 free_param 把 param.data 清空，从而理解分片是「拷完就丢原件」而不是「原地裁剪」"),
          ("state-diff", "分片前后 param.data 与 ds_tensor 的元素数",
           "让读者看到 param.data 变 0 元素、ds_tensor 拿到 partition_size 个元素，从而理解模型的显存占用从全量变成 1/N 就发生在这一步"),
          ("trace-path", "首次分片与已分片早退的路径分岔",
           "让读者看到已存在 ds_tensor 且未被更新时直接 return，从而理解重复调用 _partition 不会把分片再切一次"),
          ("flow-chart", "NVMe 目标设备下的换出分支",
           "让读者看到 final_location 是 nvme 时走 param_swapper 的 swap_out_and_release，从而理解分片可以不在显存里")]),

        ("GatheredParameters 上下文与修改者 rank",
         "用户要在 forward 之外动权重（初始化、检查、逐层分析）时开一个上下文，用完自动分片回去",
         [("step-machine", "GatheredParameters 进入与退出的对称推进",
           "让读者看到进入时 allgather、退出时 _partition_params 还原，从而理解上下文管理器不是拷贝而是同一份存储的收放"),
          ("matrix-grid", "modifier_rank 取 None、取本 rank、取他 rank 的三种行为",
           "让读者看到只有指定 rank 的修改会被广播、None 时要求调用方自己保证一致，从而理解多 rank 同时改会被静默覆盖"),
          ("sequence-diagram", "上下文内读取与释放后再次读取的往返",
           "让读者看到退出后 ds_status 回到 NOT_AVAILABLE、再读要重新 gather，从而理解缓存不能跨上下文持有")]),

        ("持久化参数阈值：小参数不分片",
         "LayerNorm、bias 这类小张量反复 gather 很不划算；框架可以按元素数阈值把它们常驻显存",
         [("curve-plot", "param_persistence_threshold 与常驻显存占比的取舍",
           "让读者看到阈值调大时更多小参数留下、显存占用上升但通信次数下降，从而理解这是一个显存换通信的旋钮"),
          ("flow-chart", "mark_persistent_parameters 的两道判定",
           "让读者看到 ds_numel 小于阈值且累加后不超过模型阈值才置 ds_persist，从而理解常驻不是无限制的"),
          ("state-diff", "ds_persist 为真与为假时 release 的行为差异",
           "让读者看到常驻参数跳过分片、分片参数回空张量，从而理解同一份权重在两种策略下生命周期不同")]),
    ]),

    ("B ZeRO-3 的预取、释放与粒度控制", [
        ("前反向参数预取与释放的协调器",
         "ZeRO-3 不是「用到才 gather」这么简单：它在每层进入前就预取、在离开后立刻释放，避免显存峰值把所有层的参数都堆在卡上",
         [("sequence-diagram", "前向里 fetch_sub_module 与 release_sub_module 的交替",
           "让读者看到进入子模块取参数、离开子模块放参数是成对的，从而理解任意时刻显存里只有少数几层的全量参数"),
          ("timeline-gantt", "allgather 流与计算流在时间轴上的重叠",
           "让读者看到 allgather 跑在独立流上、计算不必等它全部完成，从而理解 overlap_comm 打开时通信被藏在计算后面"),
          ("collection-state", "inflight 注册表里在途参数的集合",
           "让读者看到 InflightParamRegistry 只装 ds_status 为 INFLIGHT 的参数、重复加入会报错，从而理解在途集合是并发正确性的守卫"),
          ("flow-chart", "prefetch 预算与最大并发 fetch 事件的两道闸",
           "让读者看到 prefetch_bucket_sz 决定预取多少元素、ongoing fetch 事件超过上限就等，从而理解预取不是无限的，否则显存与主线程内存都会爆")]),

        ("前反向轨迹缓存与失效",
         "第一个 iteration 走一遍图记下「哪层用哪些参数」，之后照着记录预取，不再每次重新推断",
         [("step-machine", "ZeRoTraceMode 在 RECORD 与 COMPLETE 与 INVALID 之间的推进",
           "让读者看到第一次是 RECORD、成功后冻结成 COMPLETE、图对不上就 INVALID 并清空结构，从而理解轨迹是可失效的缓存而不是永久事实"),
          ("flow-chart", "trace_prologue 里模块 ds_id 对不上的失效分支",
           "让读者看到期望模块与实际模块不一致立即 _invalidate_trace，从而理解动态控制流会自动退回逐次推断"),
          ("collection-state", "被冻结的 submodule 序列与 param 序列",
           "让读者看到 __submodule_order 与 __param_order 被转成 tuple 冻结、每个参数记 step_id_last_used_at，从而理解释放时机是查表得到的"),
          ("matrix-grid", "编译态与 eager 态下是否录制轨迹",
           "让读者看到 is_compiling 为真时 record_module 直接返回，从而理解 torch.compile 下轨迹由编译器接管")]),

        ("Leaf module 粒度与分片阈值",
         "把哪些模块当成「一个取参数的单位」决定显存峰值与通信次数；框架可以按参数量阈值自动挑叶子层",
         [("tree-ops", "模块树上 z3_leaf_module 的判定与标记路径",
           "让读者看到被选中的模块给每个参数打上 ds_z3_leaf_module、其子模块不再单独登记，从而理解粒度是把子树折叠成一个整体"),
          ("matrix-grid", "粒度阈值 × 显存峰值与通信次数的对照格",
           "让读者看到粒度越粗峰值越高、粒度越细通信越碎，从而理解 zero_module_granularity_threshold 不是越大越好"),
          ("step-machine", "fast_sharding_for_leaf_module 打开后的取参路径",
           "让读者看到叶子模块一次性取全量参数、不再按子模块拆开，从而理解它换的是取参速度而不是显存占用")]),

        ("Stage-3 hook 装配与 forwards 栈",
         "框架不改模型代码，靠 forward pre-hook、post-hook 与 backward hook 在正确时机取放参数",
         [("sequence-diagram", "FWD_MODULE_STACK 的压栈与出栈配合取放",
           "让读者看到 pre-hook 把模块压栈、post-hook 出栈并顺便释放输出里的分片参数，从而理解栈深度就是当前嵌套层数"),
          ("flow-chart", "输出类型不同时的参数收集分支",
           "让读者看到 tensor、list/tuple、dict 三种输出都要被翻一遍找出分片参数，从而理解用户自定义 forward 的返回值形态会影响释放是否彻底"),
          ("state-diff", "destroy 前后 hook 与栈条目的差异",
           "让读者看到 destroy 移除 hook 并把栈里自己的条目摘掉、且只摘一次，从而理解重复 destroy 不会误删新引擎的条目")]),

        ("TiledLinear：把大线性层切块按需取",
         "超宽的全连接层一次 gather 也装不下；TiledLinear 把它切成若干 tile，算一块取一块",
         [("struct-layout", "in_parts 与 out_parts 的 CSR 式分区数组",
           "让读者看到分区是长度 parts+1 的边界数组、parts[p] 到 parts[p+1] 是一块，从而理解偏移不用累加就能算"),
          ("matrix-grid", "out_splits × in_splits 的 tile 网格",
           "让读者看到每个格子是一个独立 Linear、只有最后一行带 bias，从而理解切块改变的是取参顺序而不是数学结果"),
          ("curve-plot", "tile 数量与吞吐、显存的双向取舍",
           "让读者看到块越多显存越低但 kernel 越小、并行度与算术强度都下降，从而理解官方注释里的「尽量少切」")]),

        ("分片梯度归约：_reduce_scatter_gradient",
         "ZeRO-3 的梯度也不全量存在每个 rank 上：反向后直接 reduce-scatter，只留下自己负责的那一片",
         [("step-machine", "reduce_scatter 输入列到输出分片的推进",
           "让读者看到先把各 rank 的完整梯度堆成输入列表、再取自己那一列作为输出，从而理解归约与切分在同一次集合通信里完成"),
          ("space-scale", "归约前完整梯度与归约后分片的体积比",
           "让读者看到归约后每 rank 只留 1/N，从而理解 ZeRO-3 的梯度显存也被省掉了"),
          ("flow-chart", "量化权重参与归约时的分支",
           "让读者看到带 ds_quant_scale 的参数走量化路径、其余走普通路径，从而理解两条路径不能混在同一个桶里")]),

        ("stage3 的梯度分桶与 partition_grads",
         "ZeRO-3 也按桶攒梯度，但桶是按通信 dtype 分开的，且每个桶独立归约、独立释放",
         [("collection-state", "ipg_buckets 按 comm dtype 分成的若干桶",
           "让读者看到桶的键是通信 dtype 而不是参数分组，从而理解同一层的 fp16 与 fp32 参数会落进不同的桶"),
          ("step-machine", "reduce_independent_p_g_buckets_and_remove_grads 的推进",
           "让读者看到桶满才触发归约、否则只把梯度挪进桶，从而理解归约不是每个参数一次而是一桶一次"),
          ("flow-chart", "分区只含 padding 时的早退分支",
           "让读者看到 partition_numel 乘 rank 已超出 ds_numel 就直接把 grad 置 None，从而理解空分片不参与归约")]),
    ]),

    ("C ZeRO-1/2 的梯度分桶与梯度累积", [
        ("ipg_buckets 的类型分桶与容量上限",
         "梯度一产生就拷进连续缓冲，攒够一个桶再发一次集合通信；桶的大小直接决定峰值显存与包数",
         [("collection-state", "一个桶装了什么：buffer、params、elements、process_group",
           "让读者看到桶里有连续缓冲、参数清单、已用元素数与通信组四项，从而理解桶既能拼大包又不许跨组混装"),
          ("flow-chart", "放不下时的两条分支：换桶还是拆桶",
           "让读者看到剩余容量不够就先把当前桶发掉、再开新桶，从而理解 contiguous_gradients 只是在容量够时才走连续路径"),
          ("curve-plot", "reduce_bucket_size 与包数、峰值显存的关系",
           "让读者看到桶越大包越少但缓冲区越占显存，从而理解官方默认 5e8 元素这个量级是权衡结果")]),

        ("reduce_scatter 与 use_multi_rank_bucket_allreduce 的选择",
         "默认用 reduce-scatter 让每个 rank 只拿自己那片平均后的梯度；模型小、卡多时改用跨 rank 合并的 all-reduce",
         [("matrix-grid", "reduce_scatter 与否 × 桶大小是否过小的选择格",
           "让读者看到片小到通信几乎全是延迟时 all-reduce 更划算，从而理解这个开关不是「哪个更省带宽」而「哪个更省延迟」"),
          ("space-scale", "allreduce 后人人全量、reduce-scatter 后人人 1/N 的体积对比",
           "让读者看到二者省下的是归约结果的重复副本，从而理解 ZeRO-1 的梯度显存收益就来自这一步"),
          ("step-machine", "allgather_partitions 在 step 末尾把更新后的参数拼回去",
           "让读者看到更新只发生在分片上、拼回全量发生在 step 末尾，从而理解「分片更新、全量使用」的边界在 step")]),

        ("overlap_comm：归约与反向计算重叠",
         "反向算一层就发一层梯度，通信藏在下一层的计算时间里；代价是多占一点显存换速率",
         [("timeline-gantt", "反向计算与集合通信在时间轴上的重叠窗口",
           "让读者看到每层的通信窗口被后一层的计算盖住，从而理解重叠率取决于层间计算量是否够长"),
          ("flow-chart", "overlap_comm 未显式配置时按 stage 推导默认值",
           "让读者看到 None 时由校验器推出 stage==weights 才为真，从而理解 ZeRO-1/2 默认不开重叠"),
          ("state-diff", "重叠模式下未完成通信的桶与已释放缓冲区",
           "让读者看到缓冲区要等通信完成才能复用、框架用事件队列排队，从而理解重叠不是把通信变成免费的")]),

        ("contiguous_gradients 与连续梯度缓冲",
         "把散落在各参数上的梯度先写进一块连续内存，避免反向期间显存碎片累积",
         [("space-scale", "连续缓冲与各参数梯度切片的位置关系",
           "让读者看到每段梯度在缓冲里有一段固定偏移、用 narrow 切出来，从而理解连续化只是换了存放位置"),
          ("flow-chart", "容量不够时退回逐参数归约的分支",
           "让读者看到 bucket.elements 加参数数超过容量就走非连续路径，从而理解连续化是可退化的优化"),("state-diff", "置 None 前后参数 grad 与桶缓冲的内容",
           "让读者看到梯度挪进桶后立即把 param.grad 置 None，从而理解重叠期间梯度只存在于桶里")]),

        ("梯度累积边界 is_gradient_accumulation_boundary",
         "一次 step 覆盖若干个 micro-batch；只有最后一个 micro-batch 才触发归约与更新，其余只本地累加",
         [("step-machine", "micro_steps 计数到边界的推进",
           "让读者看到判断是 (micro_steps + 1) 整除 gradient_accumulation_steps，从而理解边界的判定不用额外状态位"),
          ("flow-chart", "托管与非托管两种累积模式的分叉",
           "让读者看到 managed_gradient_accumulation 为假时边界只在 step 内部为真，从而理解用户自己管累积时归约被推迟到 step"),
          ("sequence-diagram", "backward 里 loss 除以累积步数再反传的往返",
           "让读者看到 loss 在反传前就被 scale_wrt_gas 除掉，从而理解梯度平均发生在反传里而不是归约后")]),

        ("fp32 单分区与主权重",
         "ZeRO-1/2 只在每张卡上留自己那一份 fp32 主权重，优化器更新的就是这一份",
         [("struct-layout", "single_partition_of_fp32_groups 与 param_groups 的接线",
           "让读者看到优化器的 param_groups 被换成单分区张量的视图，从而理解优化器根本不知道自己在管一个分片"),
          ("space-scale", "全量 fp32 权重与单分区权重在显存里的比例",
           "让读者看到优化器状态与主权重一起被压到 1/N，从而理解 ZeRO-1 省的最大一块其实在这里"),
          ("flow-chart", "elastic_checkpoint 下把各分区拼回全量的分支",
           "让读者看到分区态先 flatten 对齐再切回本 rank，从而理解换卡数续训靠的是重切而不是重训")]),
    ]),

    ("D 混合精度与 loss scaling", [
        ("fp16_groups 与 fp32_groups_flat 的主权重关系",
         "模型参数是半精度、优化器更新的是 fp32 主权重；每次 step 要把半精度梯度汇到 fp32、再把结果写回半精度。混合精度的核心就是这两套权重并存",
         [("graph-relate", "fp16_groups、fp32_groups_flat 与优化器参数组的指向",
           "让读者看到半精度分组与 fp32 平坦张量一一对应、优化器只认后者，从而理解两套权重必须同步更新"),
          ("step-machine", "一次 step 里梯度扁平化、更新、写回的顺序",
           "让读者看到先把各参数梯度 flatten 进 fp32 平坦张量的 grad、更新后用 _unflatten_dense_tensors 写回半精度，从而理解主权重是唯一真值"),
          ("state-diff", "step 前后 fp16 参数与 fp32 主权重的数值来源",
           "让读者看到 fp16 那份只是 fp32 的投影、梯度不留在 fp16 里，从而理解半精度参数不承担累积误差")]),

        ("动态 loss scale 的窗口、迟滞与延迟切换",
         "fp16 的梯度容易下溢；把 loss 先放大再反传，溢出就跳过这一步并缩小倍率，连续平稳则逐步放大——这就是延迟缩放",
         [("step-machine", "DynamicLossScaler.update_scale 的加减推进",
           "让读者看到溢出时按 scale_factor 缩小、平稳且窗口整除时放大，从而理解倍率是在上下试探而不是单调变化"),
          ("curve-plot", "scale_window 与 cur_scale 锯齿的关系",
           "让读者看到窗口越长放大越慢但越稳、窗口越短越贴边也越容易溢出，从而理解锯齿振幅由窗口决定"),
          ("flow-chart", "cur_hysteresis 大于 1 时只减迟滞而不动倍率",
           "让读者看到首次溢出先消耗迟滞、迟滞用尽才真正缩小，从而理解迟滞是防抖而不是额外的安全阈"),
          ("matrix-grid", "consecutive_hysteresis 开与关在平稳期的行为对照",
           "让读者看到开启后每次平稳都回满迟滞、关闭后只在放大时才回满，从而理解两种策略的溢出响应速度不同")]),

        ("溢出检测与跳过更新",
         "检测到 inf 或 nan 就整步跳过：不更新参数、只缩小倍率，并在日志里说明是哪一步",
         [("flow-chart", "has_overflow 命中后 _skip_invalid_grad_norm 的短路",
           "让读者看到溢出就在算 norm 之前返回，从而理解跳过的不是反传而是更新"),
          ("state-diff", "溢出步与正常步前后优化器状态的差异",
           "让读者看到溢出步的 exp_avg 与 exp_avg_sq 不变、只有 cur_scale 变了，从而理解跳过是真正的零副作用"),
          ("sequence-diagram", "rank0 记录日志与各 rank 同步跳过的往返",
           "让读者看到倍率是全局一致的状态、日志只在 rank0 打，从而理解各 rank 必须同时跳否则权重会分叉")]),

        ("unscale_and_clip_grads 与 combined_scale",
         "裁剪与反缩放可以合成一个乘数：把「除以 loss scale」和「按全局范数裁剪」写成一个 combined_scale",
         [("struct-layout", "combined_scale 的两个来源：cur_scale 与 clip 比值",
           "让读者看到先按 total_norm 除以 cur_scale 与 clip_grad 的比值算出 clip、大于 1 才替换，从而理解未超阈值时不裁剪"),
          ("curve-plot", "全局范数越过 clip_grad 时 combined_scale 的跳变",
           "让读者看到阈值之下乘数是 1 除以 cur_scale、之上再乘 clip 比值，从而理解裁剪与反缩放在同一次乘法里完成"),
          ("state-diff", "反缩放前后平坦梯度缓冲的数值量级",
           "让读者看到梯度被统一除以 combined_scale、不需要单独保留未缩放副本，从而理解省掉了一次全量遍历")]),

        ("CreateLossScaler：只有 fp16 才缩放",
         "bf16 与 fp32 的指数范围够大，不需要 loss scaling；框架仍造一个空缩放器让调用方代码统一",
         [("matrix-grid", "fp16 动静态 × bf16 与 fp32 的缩放策略格",
           "让读者看到只有 dtype 为 half 且开动态时才拿到 DynamicLossScaler、否则倍率恒为 1，从而理解 bf16 路径上没有缩放开销"),
          ("flow-chart", "静态 scale 与动态 scaling 的分派",
           "让读者看到静态时直接用给定值、动态时要求参数齐全，从而理解混用会在初始化时报错而不是训练中途"),
          ("state-diff", "两种缩放器的 loss_scale 取值来源",
           "让读者看到静态缩放器的倍率是常量、动态的是可变的 cur_scale，从而理解只有后者需要 update_scale")]),

        ("loss_scaler_profile 与精度档位默认值",
         "不同精度档位有各自的初始倍率与窗口默认值；选错会让训练前期频繁溢出或长期缩不上去",
         [("matrix-grid", "精度档位 × init_scale 与 scale_window 的默认值格",
           "让读者看到档位决定初值与窗口而不是用户逐个填，从而理解 profile 是一组预设而非单个开关"),
          ("curve-plot", "初始倍率过高时前若干步的溢出密度",
           "让读者看到初值越接近上限前期跳过越多，从而理解默认初值取的是「宁可先溢出几次」的激进端")]),
    ]),

    ("E 通信优化与集合通信", [
        ("reduce_scatter_coalesced 的交织批处理",
         "把多个张量的 reduce-scatter 合成一次调用：先按 rank 把各张量的分片交错拼进一块缓冲，再一次性发出去",
         [("array-segments", "交错缓冲里 rank 与张量的排布顺序",
           "让读者看到外层循环是 rank、内层是张量，从而理解交错是为了让每个 rank 收到的连续段正好是它要的分片"),
          ("step-machine", "分片、补齐、拼接、预除、归约、切回的顺序推进",
           "让读者看到先 div_(world_sz) 预除再做 reduce-scatter，从而理解平均发生在归约前而不是归约后"),
          ("flow-chart", "单张量且能整除时免去一次拼接的分支",
           "让读者看到这时直接用原张量的视图当缓冲，从而理解快路径省的是那一次内存分配"),
          ("space-scale", "padding 元素在交错缓冲中的占比",
           "让读者看到除不尽的张量要补到 chunk 边界、补的部分也参与通信，从而理解对齐是有带宽代价的")]),

        ("all_to_all_quant_reduce：qgZ 的两级通信",
         "跨节点归约不必传 fp16：先把梯度量化成 int4，只在节点内 all-to-all、节点间只传量化结果与 scale",
         [("sequence-diagram", "两次 all_to_all_single 的往返",
           "让读者看到第一次走 local 组、第二次走 global 组，从而理解两级通信的组是按 rank 的节点内外位置算出来的"),
          ("space-scale", "fp16 全量传输与 int4 加 scale 的带宽比",
           "让读者看到量化把传输量降到约四分之一、scale 只占很小一块，从而理解 qgZ 的收益全在跨节点那一段"),
          ("flow-chart", "元素数不能被两倍 world_size 整除时的回退",
           "让读者看到除不尽就退回 reduce_scatter_coalesced 并打警告，从而理解这是形状约束而不是性能选择"),
          ("matrix-grid", "一维张量、可整除二维张量与不可整除张量的分派格",
           "让读者看到一维直接走普通归约、二维才进量化路径，从而理解 qgZ 只对二维梯度生效")]),

        ("通信 dtype 与 sort_dtypes",
         "桶按通信 dtype 分组，而 dtype 的顺序要稳定，否则同一份配置在不同 rank 上分桶顺序不同就会卡死",
         [("graph-relate", "参数 dtype、comm dtype 与桶键的对应",
           "让读者看到桶键取自 sort_dtypes 后的稳定顺序，从而理解 dtype 排序是为了跨 rank 一致"),
          ("flow-chart", "keep_in_fp32 参数的通信 dtype 提升分支",
           "让读者看到被要求留 fp32 的参数用 fp32 通信而不是模型 dtype，从而理解精度敏感层不会因通信被降精度")]),

        ("通信后端的进程组封装",
         "框架把所有集合通信收进一个 comm 模块，既可用 NCCL 也可替换后端，调用方不必直接依赖 torch.distributed",
         [("arch-layers", "deepspeed.comm 到各集合原语的封装层",
           "让读者看到后端选择、超时、allgather_fn 与 reduce_scatter_fn 都在这一层收敛，从而理解换后端不改训练代码"),
          ("sequence-diagram", "init_distributed 到首次集合通信的往返",
           "让读者看到进程组在建引擎之前就绪、之后各子系统共用一个组，从而理解组是全局资源不是每模块私有")]),

        ("分片 allgather 的 dtype 与量化取舍",
         "把分片拼回全量时按通信 dtype 拷贝；若分片本身是量化的，还要先反量化再拼",
         [("flow-chart", "带 ds_quant_scale 与不带的两条 gather 路径",
           "让读者看到量化分片先 dequantize 再 view 成全量、普通分片直接拷，从而理解反量化发生在 gather 期间"),
          ("state-diff", "gather 前后分片缓冲与全量张量的 dtype",
           "让读者看到全量张量用的是参数自身 dtype、分片缓冲可能是低比特，从而理解两者不能直接字节拷贝")]),
    ]),

    ("F 量化：低精度权重与激活", [
        ("FP_Quantize：分组、位宽与尾数位",
         "训练侧量化用浮点格式而不是定点：每个 group_size 个元素共享一组尺度，位宽决定尾数位多少",
         [("struct-layout", "量化输出张量每组的字节数与尾部 scale 区",
           "让读者看到每组占 group_size 乘 q_bits 除以 8 再加 4 字节，从而理解 scale 是每组附带而不是全局一个"),
          ("matrix-grid", "q_bits 取 8、12、6、4 时对应的 q_mantisa_bits",
           "让读者看到位宽一变尾数位就跟着变、且只支持这四档，从而理解位宽不是任意值而是编译期模板参数"),
          ("flow-chart", "_validate_shape 的三道校验",
           "让读者看到 group_size 必须为正、CUDA 实现还要求能被 8 整除、元素数必须整除 group_size，从而理解形状不对在量化前就报错"),
          ("step-machine", "量化的分块与 meta 模式的切分推进",
           "让读者看到 meta 模式下把输出按 group_size 切成 data 与 scale 两段，从而理解尺度可以和量化值分开存")]),

        ("推理侧 int8 与 int4 的非对称量化",
         "推理时按组算 min/max 做非对称定点量化，int4 直接把两个 4 bit 值塞进一个字节",
         [("step-machine", "amin/amax 到 scale 到 clamp 到 uint8 的推进",
           "让读者看到 scale 由 q_range 除以动态范围得到、再减 min 乘 scale 后四舍五入，从而理解反量化必须同时带 scale 与 min"),
          ("space-scale", "int8 与 int4 相对 fp16 的体积比",
           "让读者看到 int4 是 fp16 的四分之一、int8 是二分之一，从而理解推理显存的主要收益来自权重位宽"),
          ("array-segments", "两个 4 bit 值打包进一个 uint8 的位布局",
           "让读者看到高四位来自偶数下标、低四位来自奇数下标，从而理解解包必须按同样的奇偶顺序取"),
          ("flow-chart", "group_dim 与 group_size 是否满足 CUDA 快速路径的判定",
           "让读者看到只有分组在最后一维、能被 8 整除且 dtype 为 half 才走定制 kernel，从而理解其余情况退到逐元素实现")]),

        ("ZeRO-3 的量化权重与非训练参数",
         "ZeRO-3 可以把不参与训练的参数按分片量化存，省的是常驻显存；带 ds_quant_scale 的分片在 gather 时反量化",
         [("flow-chart", "requires_grad 为假且开关打开才量化的分支",
           "让读者看到只有非训练参数进量化、训练参数保持原 dtype，从而理解量化权重与梯度更新不能共存"),
          ("state-diff", "量化分片与普通分片的属性差异",
           "让读者看到量化分片多出 ds_quant_scale、且 shape 与元素数不再等价，从而理解读取时不能按 numel 直接反推")]),

        ("注入侧的分组量化 GroupQuantizer",
         "推理注入时可以在替换模块的同时把权重就地量化，尺度按组拼成一张小表存在参数旁边",
         [("struct-layout", "量化权重的 scale 表与权重张量的并排布局",
           "让读者看到 scale 被 reshape 成 num_groups 行、并在并行切分处额外存了两段子尺度，从而理解张量并行切分需要各自的尺度"),
          ("flow-chart", "q_int8 关闭或非 qkv 时的直通分支",
           "让读者看到这时只包一层无梯度 Parameter、scale 留空，从而理解同一套注入代码能跑未量化模型"),
          ("tree-ops", "generic_policies 逐策略匹配后替换子模块的路径",
           "让读者看到策略按顺序试匹配、命中即替换并返回，从而理解注入是策略链而不是硬编码类名")]),

        ("量化与 offload 的交互",
         "分片既可能被量化也可能被推到 CPU 或 NVMe，两者叠加时先反量化再换入，顺序错了就会拿到垃圾",
         [("sequence-diagram", "换入、反量化、gather 的先后往返",
           "让读者看到换入发生在 gather 之前的 _ensure_availability_of_partitioned_params 里，从而理解反量化所需的 scale 必须和分片一起落在目标设备"),
          ("matrix-grid", "量化开否 × offload 目标的两两组合格",
           "让读者看到四种组合里只有「量化加 NVMe」需要额外的尺度搬运，从而理解组合不是正交的")]),
    ]),

    ("G offload、激活检查点与显存", [
        ("优化器状态的 CPU offload 与回装",
         "Adam 的 exp_avg 与 exp_avg_sq 是参数量的两倍，把它们放 CPU 上，只在 step 时拷进拷出",
         [("step-machine", "offload_adam_states 建缓冲、拷贝、换指针的推进",
           "让读者看到它给每个 state 建一个带后缀的 offload 缓冲、拷完把 data 指过去，从而理解原地替换靠的是改 data 而不是换对象"),
          ("cache-hierarchy", "参数、梯度、exp_avg 在显存与内存之间的搬动",
           "让读者看到只有参数与梯度必须上卡、两个动量可以在内存里待着，从而理解 offload 省的是优化器那块"),
          ("flow-chart", "pin_memory 打开时先拷进页锁定缓冲的分支",
           "让读者看到锁定内存让非阻塞拷贝真正异步，从而理解不加 pin 的版本其实在同步等")]),

        ("参数 offload 到 NVMe 的三态与换入换出",
         "zeRO-3 的参数分片可以落在 NVMe 上；框架给分片一个独立的状态位与最终位置标记，按需换入",
         [("state-diff", "分片在 AVAILABLE、NOT_AVAILABLE、INFLIGHT 三态下的位置",
           "让读者看到 ds_tensor.status 与 ds_tensor.final_location 是两个独立字段，从而理解「在哪」与「能不能用」是两个维度"),
          ("sequence-diagram", "swap_in、计算、swap_out_and_release 的往返",
           "让读者看到换入后会 synchronize_reads 再参与 gather，从而理解异步读需要一次显式同步点"),
          ("curve-plot", "NVMe 换入换出频率与吞吐的取舍",
           "让读者看到分片越小换得越勤、带宽成为瓶颈，从而理解 NVMe offload 适合参数大到显存彻底装不下的场景")]),

        ("激活检查点与分片激活",
         "不存全部激活、只存重算需要的少数张量；再把这些张量按卡切开，让每张卡只留 1/N。activation_checkpointing 把「重算」与「分片」叠在一起",
         [("flow-chart", "is_activation_to_checkpoint 的两道判定",
           "让读者看到只有浮点张量且元素数超过 mp_size 且没被标记跳过才参与分片，从而理解小张量不值得切"),
          ("step-machine", "partition_activations 里偏移与计数的推进",
           "让读者看到每处理一个张量就把对应缓冲的下标加一，从而理解分片激活是按层顺序写入的"),
          ("matrix-grid", "非浮点张量、小浮点张量与够大的浮点张量的处理格",
           "让读者看到前者原样透传、后两者才走分片，从而理解返回列表长度不等于分片数")]),

        ("连续检查点缓冲与页预填充",
         "分片后的激活按层写进一块大缓冲以省掉碎片；但新分配的页要先写一遍零，否则拷贝时会在缺页上等",
         [("space-scale", "连续缓冲里各层的槽位与 data_offsets 指针",
           "让读者看到每个张量位置有一串按层排列的槽、偏移逐个推进，从而理解重算时能按同样顺序读回"),
          ("flow-chart", "缓冲未建与已建的初始化分支",
           "让读者看到第一次用时按 num_layers 建满，从而理解缓冲是按层数一次分配到底的"),
          ("sequence-diagram", "先写零页再拷贝的往返",
           "让读者看到代码按 PAGESIZE 步长逐页写零，从而理解这段看似多余的写入是在提前触发缺页")]),

        ("激活 offload 到 CPU",
         "除了不存激活，还可以把要存的那一份挪到内存；代价是重算前要多一次回传",
         [("cache-hierarchy", "激活在显存、内存与重算之间的位置变化",
           "让读者看到 cpu_checkpoint 为真时分区落在 CPU、反向前再取回，从而理解它换的是重算的带宽而不是显存"),
          ("matrix-grid", "显存检查点、CPU 检查点、连续 CPU 检查点三者对照",
           "让读者看到三者只在存放位置与缓冲形态上不同，从而理解它们共享同一套分区逻辑"),
          ("curve-plot", "激活 offload 比例与吞吐的关系",
           "让读者看到回传量越大吞吐掉得越快，从而理解该按层选择性开启")]),

        ("分片显存的观测与 OOM 定位",
         "模型装不下时要知道是哪一份涨的：框架提供按模块与按参数的显存与状态打印",
         [("space-scale", "参数、梯度、优化器状态、激活四份显存在一次 step 内的占比",
           "让读者看到四份峰值出现在不同时刻而不是同一时刻，从而理解峰值显存取决于最不利的那一瞬"),
          ("trace-path", "see_memory_usage 在分片前后的打点轨迹",
           "让读者看到每个参数分片前后各打一次、日志带 ds_id 与 shape，从而理解定位靠的是对照差值而不是绝对值")]),
    ]),

    ("H 推理引擎：注入、CUDA graph 与 v2 KV cache", [
        ("InferenceEngine 的注入与权重加载",
         "推理时不用改模型代码：按策略把 Linear 换成融合算子，再把检查点里的权重按 TP 切片拷进去",
         [("arch-layers", "InferenceEngine 到 generic_injection 到策略层的依赖",
           "让读者看到引擎只负责装配、替换细节全在注入层，从而理解同一引擎能服务不同模型族"),
          ("sequence-diagram", "load_model_with_checkpoint 的递归加载往返",
           "让读者看到按层策略表命中就拷、否则递归下去，从而理解加载不是整张 state_dict 一次 copy"),
          ("flow-chart", "qkv 融合权重与非融合权重的分派",
           "让读者看到键名含 query_key_value 时走 strided_copy、否则走普通 copy，从而理解融合权重要按三段交错切"),
          ("state-diff", "meta 张量在加载前后的形态",
           "让读者看到 meta 设备上的权重先被换成普通空张量再拷贝，从而理解直接 copy 到 meta 会静默丢数据")]),

        ("TP 切片与 strided_copy",
         "权重按输出维或输入维切给不同 rank；qkv 融合权重还要按 q、k、v 三段分别切再交错拼回",
         [("array-segments", "融合 qkv 权重按三段切分的区间",
           "让读者看到 strided_copy 先按 num_splits 切成 qkv 三段、每段再按 rank 切，从而理解为什么用带步长的拷贝"),
          ("flow-chart", "目标维度与源维度相同时的直接拷贝分支",
           "让读者看到同维时只做一次 reshape 拷贝并透传 scale，从而理解非融合权重不必走三段交错"),
          ("matrix-grid", "src 与 dst 的二维与三维形状分派格",
           "让读者看到二维与三维走不同的赋值路径，从而理解全连接与注意力的权重布局不能共用一条分支")]),

        ("CUDA graph 的捕获与回放",
         "把整个前向捕获成 CUDA graph 再回放，省掉每步的 kernel 启动开销；代价是输入形状必须固定。cuda_graph 只服务推理的静态形状路径",
         [("step-machine", "预热、捕获、回放的推进",
           "让读者看到先在同一流上跑几次预热、再在捕获上下文里跑一次、之后每次只拷输入再 replay，从而理解图捕获必须在预热之后"),
          ("flow-chart", "局部图与全局图的两条分支",
           "让读者看到模块内部自己开了图时引擎不再整体捕获，从而理解两种粒度不能嵌套"),
          ("state-diff", "回放前后 static_inputs 与 static_output 的关系",
           "让读者看到回放只拷输入、输出始终是同一块静态张量，从而理解拿到的是视图不是新张量")]),

        ("InferenceEngineV2 的 ragged 批与可调度性检查",
         "新版推理把整批拉平成一条 token 序列，每次先干跑一遍判断显存够不够，再真正 put。这里的 KV cache 是按块预留的",
         [("flow-chart", "can_schedule 的四种失败出口",
           "让读者看到序列数、批 token 数、KV 块数、引擎跟踪数各自有独立失败码，从而理解拒绝原因不是笼统的一个 false"),
          ("step-machine", "put 里建序列描述、分配 KV、前向、回收的推进",
           "让读者看到前向之后先 post_forward 更新元数据再 maybe_free_kv，从而理解回收依据的是更新后的计数"),
          ("collection-state", "一次 can_schedule 里 free_blocks 的递减过程",
           "让读者看到每加一条序列就扣掉它要的块、扣成负数前就返回失败，从而理解检查是模拟而不是预占"),
          ("state-diff", "占位序列描述与真实序列描述的字段差异",
           "让读者看到未知 uid 先用占位描述算需求、调用后才落成真实描述，从而理解查询不产生副作用")]),

        ("BlockedKVCache 的块布局与分配器",
         "kv_cache 预先切成固定大小的块，按块预留；BlockedAllocator 用一条侵入式链表串起空闲块",
         [("struct-layout", "六维 cache 张量各维的含义",
           "让读者看到维度依次是缓存组、块数、块内长度、键值、头数、头维度，从而理解块是最小分配单位而不是 token"),
          ("collection-state", "空闲链表里 _head 与 _blocks 的指向",
           "让读者看到 _blocks 存的是下一个空闲块的编号、分配时把该位置写成 -1，从而理解分配与释放都是链头操作"),
          ("flow-chart", "请求块数超过 free_blocks 时的拒绝分支",
           "让读者看到先判数量再动手，从而理解失败不会留下半分配状态"),
          ("step-machine", "释放时先校验全部块再改链表的推进",
           "让读者看到逐个检查越界与重复释放，全部通过才真正挂回链表，从而理解批量释放是原子的")]),

        ("DSSequenceDescriptor 的 KV 生命周期",
         "每条序列自己记住已经看过多少 token、占了多少块；前向前后各推进一次元数据",
         [("step-machine", "pre_forward 与 post_forward 对 seen_tokens 的推进",
           "让读者看到前向之前累加本次 token 数、之后按用量决定扩块或回收，从而理解元数据推进发生在前向两侧"),
          ("space-scale", "已分配块数、块内剩余容量与最大上下文的预算",
           "让读者看到块数与块内余量共同决定还能放多少 token，从而理解容量是块粒度上的向下取整"),
          ("flow-chart", "扩块与回收的两个分支",
           "让读者看到要扩就向分配器要新块、要收就把整块还回去，从而理解块内零散余量不会被压缩")]),

        ("推理侧的量化和 CUDA graph 组合限制",
         "量化的权重形状与未量化不同，图和量化都要求形状固定；两条路径交叉时最容易踩坑",
         [("matrix-grid", "量化开否 × CUDA graph 开否的可行性格",
           "让读者看到某些组合被明确拒绝、其余组合才有快速路径，从而理解限制来自 kernel 的静态形状假设"),
          ("flow-chart", "量化设置按元组还是标量解析的分支",
           "让读者看到元组形式才带 mlp 额外分组，从而理解同一个参数位置能表达两种量化粒度")]),
    ]),

    ("I 训练引擎、检查点与配置", [
        ("DeepSpeedEngine 的 backward 与 step 编排",
         "用户只调 engine.backward 与 engine.step，训练引擎在里面完成 loss 缩放、梯度归约、更新与统计",
         [("sequence-diagram", "backward 到 step 的往返",
           "让读者看到 backward 里做 loss 除以累积步数与缩放、step 里做边界判定与更新，从而理解两段的职责边界"),
          ("step-machine", "step 内部从边界判定到 _take_model_step 的推进",
           "让读者看到非边界直接跳过更新、边界才走到模型更新与监控写事件，从而理解累积期间 step 是空转的"),
          ("flow-chart", "no_sync 上下文里调 step 的拒绝分支",
           "让读者看到它直接断言失败，从而理解累积区的语义不允许混入更新")]),

        ("配置体系：DeepSpeedZeroConfig 与 stage 枚举",
         "所有调参都从一个 JSON 进来，被解析成带默认值与别名的配置对象；写错名字会在初始化时报",
         [("struct-layout", "DeepSpeedZeroConfig 里 stage、桶大小与 offload 三类字段",
           "让读者看到 reduce_bucket_size 与 allgather_bucket_size 默认都是 5e8、overlap_comm 默认是空占位，从而理解默认值是在校验期推导出来的"),
          ("flow-chart", "overlap_comm 为空时按 stage 推导默认值的分支",
           "让读者看到只有 stage 为 weights 才推成真，从而理解默认值随档位变化"),
          ("matrix-grid", "字段名与别名的对应格",
           "让读者看到 stage3_prefetch_bucket_size 是 prefetch_bucket_size 的别名，从而理解老配置不改名也能跑")]),

        ("检查点：分片落盘与还原路径",
         "ZeRO 的分片态不能直接存成普通 state_dict；保存时按 rank 各存一份，load_checkpoint 还原时按卡数重切",
         [("step-machine", "save_checkpoint 从分片序列化到写 latest 文件的推进",
           "让读者看到先写各 rank 的分片、最后才更新 latest，从而理解中途失败不会让 latest 指向半个检查点"),
          ("flow-chart", "Universal 检查点与旧分片格式的分派",
           "让读者看到有 checkpoint_folder 就走 Universal 路径、否则读旧格式，从而理解两种格式的还原逻辑不同"),
          ("tree-ops", "弹性还原时把各分区拼回再重切的路径",
           "让读者看到先用 flatten 拼成全量、再按当前 world_size 重切，从而理解换卡数续训不改数据只改切法"),
          ("state-diff", "保存前后 fp32 主权重与优化器动量的落盘形态",
           "让读者看到落盘的是分片后的平坦张量而不是原始参数形状，从而理解不能直接喂给普通 torch 加载")]),

        ("优化器状态的分片与对齐因子",
         "分片不是简单按元素等分：要按通信对齐因子取整，否则不同卡数的检查点互不兼容",
         [("struct-layout", "alignment 由对齐因子乘 world_size 得到的分区边界",
           "让读者看到对齐后再切、切出来每片长度一致，从而理解对齐是为了让集合通信按固定块起步"),
          ("matrix-grid", "张量态与非张量态 state 的处理格",
           "让读者看到非张量状态被当作各 rank 相等只留第一份，从而理解 step 计数这类标量不参与分片")]),

        ("监控、计时与吞吐",
         "框架在 step 边界写损失、学习率与 loss scale，并用吞吐计时器按边界报告速度",
         [("timeline-gantt", "一次 step 内各计时器的区间",
           "让读者看到反传、归约、更新各有独立计时器、只在边界汇总，从而理解吞吐数字是分段拼出来的"),
          ("flow-chart", "monitor 关闭时跳过写事件的分支",
           "让读者看到关闭后连 fp32 监视副本都不算，从而理解监控本身有开销")]),

        ("ZeRO 档位与 offload 的组合矩阵",
         "档位、参数 offload、优化器 offload 三个开关不是任意组合都成立；配错在初始化就报错",
         [("matrix-grid", "stage × 参数 offload × 优化器 offload 的可行性格",
           "让读者看到参数 offload 只在 stage 3 有效、优化器 offload 在 1/2/3 都可以，从而理解组合的边界来自各自能切的对象"),
          ("flow-chart", "关闭梯度范数计算时的三条前置校验",
           "让读者看到关掉范数计算就不许开裁剪、不许开 ZenFlow、不许开优化器 offload，从而理解这三者都依赖全局范数"),
          ("curve-plot", "offload 程度与吞吐、可训模型规模的双向取舍",
           "让读者看到 offload 越多能训的越大但每步越慢，从而理解它是规模与速度的连续旋钮而不是布尔开关")]),
    ]),
]


def totals():
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }


if __name__ == "__main__":
    print(totals())
