# -*- coding: utf-8 -*-
"""deepep 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。DeepEP 不是 KV 存储、不是向量索引，
也不是通用训练框架；它是面向 MoE 的**专家并行 all-to-all 通信库**。真正的主线是：
Python 侧 EPBuffer 把 NCCL communicator、对称内存、三段缓冲和双流事件包起来，
C++ 侧用 DeepJIT 在运行时按拓扑编译 dispatch / combine 内核，GPU 内核把每个
warp 当成一个 channel，用 NCCL Gin 的 QP 在 NVLink（scale-up）与 RDMA（scale-out）
两级域里搬 token；notify warp 先做全网格计数归约，数据 warp 再做 token 搬运，
combine 按 dispatch 保存的 handle 原路回收并归约。外围还有 LB 冗余专家、
Bucket 集合通信、Engram 远程取数、PP 相邻 rank 发送等实验原语。

源码锚点（实测自 D:\\opensource-repos\\ai-llm\\deepep，repo_scale 登记 8,944 行 / 56 文件，T0-微档）：
  deep_ep/buffers/ep.py                 968 行 —— EPBuffer / EPHandle / dispatch / combine / LB 原语
  deep_ep/buffers/bucket.py             541 行 —— BucketBuffer 与 BucketSession
  deep_ep/buffers/engram.py             173 行 —— EngramBuffer 多层 fetch
  deep_ep/buffers/pp.py                  76 行 —— PPBuffer send/recv
  deep_ep/buffers/allocator.py           36 行 —— meta 占位与一次性 materialize
  deep_ep/utils/event.py                106 行 —— EventOverlap 钩子与上下文管理器
  deep_ep/utils/envs.py                 282 行 —— 带宽探测、PCIe 检查、init_dist
  deep_ep/comm/handle.py                103 行 —— NCCL communicator 复用/自建
  csrc/buffers/ep.hpp                  1179 行 —— C++ EPBuffer、流控制、缓冲大小估算
  csrc/buffers/bucket.hpp               563 行 —— 多 Context BucketBuffer 与集合校验
  csrc/kernels/comm/context.cpp         325 行 —— Gin device communicator、窗口与域拆解
  csrc/kernels/comm/barrier.hpp          58 行 —— barrier 内核的 JIT 启动
  csrc/runtime/jit.hpp                   54 行 —— DeepJIT Config 与 EP_JIT_* flags
  deep_ep/include/deep_ep/impls/ep/dispatch.cuh            407 行 —— 直连 dispatch 内核
  deep_ep/include/deep_ep/impls/ep/hybrid_dispatch.cuh     674 行 —— 混合 dispatch 内核
  deep_ep/include/deep_ep/impls/ep/hybrid_combine.cuh      627 行 —— 混合 combine 内核
  deep_ep/include/deep_ep/impls/ep/lb_get_redundancy_mapping.cuh 544 行 —— LB 负载统计
  deep_ep/include/deep_ep/impls/engram/engram_fetch.cuh    257 行 —— 多层 RDMA get 与门铃
  deep_ep/include/deep_ep/impls/pp/pp_send_recv.cuh        236 行 —— PP 双槽与 TMA 分段
  deep_ep/include/deep_ep/comm/barrier.cuh                 251 行 —— NVLink/Gin barrier 与 QP 模式
  deep_ep/include/deep_ep/layout/ep/workspace.cuh          116 行 —— EPSignals 信号布局
  deep_ep/include/deep_ep/layout/ep/token.cuh              146 行 —— TokenLayout / BufferLayout
  以上为核心文件；全仓 .cuh 47 文件 / 7,740 行、.hpp 30 文件 / 4,157 行、
  .py 43 文件 / 6,342 行、.cpp 3 文件 / 406 行。README 说「Vanilla EP 只有
  dispatch/combine 两级 API」，源码实际把 FP8 SF、TMA 布局、LB、Bucket、
  Engram、PP 都做成了独立原语，清单按这些真实机制逐条拆页。

**与同域前序项目的对照**：
  - postgres 的 WAL / HeapTuple / MVCC 是事务存储词，DeepEP 一个都不用；
    DeepEP 的一致性来自 barrier、计数归约和 CUDA 事件，不来自事务日志。
  - aerospike 的 fabric / partition / XDR 是分布式 KV 词；DeepEP 的
    scaleout/scaleup 是 NCCL 团队拓扑，不是数据分片，也没有副本状态机。
  - DeepSpeed 的 ZeRO 分片与 Megatron-LM 的张量/流水并行是模型并行策略；
    DeepEP 只做 MoE 专家路由的 token 搬运，PPBuffer 只是相邻 rank 的原语，
    不是 Megatron 的流水线调度器。串词门禁按「带语境」规则处理这些词。
  - 可复用的只有图形状：postgres 的页布局 ≈ TokenLayout 的三段对齐；
    aerospike 的时序图 ≈ dispatch 的 notify/put/wait 往返。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单把跨 Python/C++/CUDA 三层、多次状态跃迁、失败模式多的 14 条列入 DEEP。
"""
# 深页白名单：跨三层、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "EPBuffer 初始化：专家并行通信缓冲的三段内存",
    "NCCL communicator 的复用与自建",
    "缓冲区容量估算与 resize 集体重分配",
    "dispatch 的 all-to-all notify warp 与 topk 去重",
    "全网格归约与 encode_decode_positive 计数传递",
    "混合模式三级缓冲与 channel 转发",
    "combine 的 scaleup/forward warp 与 channel 链表",
    "双流控制与 record_stream 的取舍",
    "gpu_barrier 的 NVLink 与 Gin 双后端",
    "lb_get_redundancy_mapping 的负载统计与重映射",
    "lb_prefetch_weights / lb_reduce_grads 的 NVLink 权重回收",
    "BucketSession 的临时分配与 staging 拷贝",
    "EngramBuffer 多层 RDMA fetch 与每层钩子",
    "PPBuffer 相邻 rank 双槽流水与 TMA 分段",
}

# (分组, [(特性, 用户能做什么, [(骨架, 图标题, 解决的卡点), ...]), ...])
GROUPS = [

    ("A 通信域与缓冲区生命周期", [
        ("EPBuffer 初始化：专家并行通信缓冲的三段内存",
         "开发者建一个 EPBuffer 就拿到 MoE all-to-all 所需的 workspace、dispatch/combine 缓冲和 LB 区，不必自己注册对称内存",
         [("struct-layout", "C++ EPBuffer 的三段地址边界",
           "让读者看到 num_workspace_bytes 先按 2 MB 对齐、buffer 落在 workspace 之后、lb_storage 是 buffer 尾段的 narrow 视图，从而理解 LB 区为什么能共享同一块 symmetric 内存"),
          ("graph-relate", "Python EPBuffer 到 C++ EPBuffer 到 Context 的持有链",
           "让读者看到 runtime.context 与 main_context 指向同一 Context、LB 计划只 materialize 到 lb_storage，从而理解 Python 层不需要自己管理设备指针"),
          ("sequence-diagram", "构造期从 communicator 到 barrier 的往返",
           "让读者看到先 get_nccl_comm_handle、再建 runtime、最后 torch.cuda.synchronize 与 group.barrier，从而理解初始化可见性为什么要等所有 rank 注册完窗口"),
          ("array-segments", "lb_storage 在整段 buffer 中的偏移",
           "让读者看到 from_blob 覆盖 num_buffer_bytes 加 num_lb_buffer_bytes 后再 narrow，从而理解 LB 张量为何能零拷贝指向对称内存")]),

        ("NCCL communicator 的复用与自建",
         "框架既能直接复用 PyTorch 进程组里的 communicator，也能在旧版本上自己 bootstrap 一个，调用方不用改代码",
         [("flow-chart", "三个分支决定 communicator 来自谁",
           "让读者看到缓存命中、_comm_ptr 复用、all_gather_object unique id 自建三条出口，从而理解关掉 EP_REUSE_NCCL_COMM 后为什么要重新 bootstrap"),
          ("graph-relate", "NCCLCommHandle 的 managed 标志与析构",
           "让读者看到 managed 为真时 __del__ 调 destroy_nccl_comm、复用时不调，从而理解 PyTorch 持有的 communicator 不会被误销毁"),
          ("sequence-diagram", "自建 communicator 的 unique id 分发",
           "让读者看到 get_local_nccl_unique_id 后 all_gather_object 到各 rank、再用 root 的 id 建域，从而理解为什么只认第 0 个 unique id"),
          ("state-diff", "复用与自建两种 handle 的生命周期差异",
           "让读者看到 managed 位与缓存键都不同、销毁责任随之变化，从而理解 force_new_comm 为什么不会污染已有组缓存")]),

        ("物理域与逻辑域：scaleout 与 scaleup 拆解",
         "同一批 rank 既能按物理 NVLink/RDMA 分组，也能按 hybrid 逻辑域分组，内核据此选择搬运路径",
         [("matrix-grid", "物理 RDMA/NVLink 与逻辑 scaleout/scaleup 的对照格",
           "让读者看到 hybrid 开启时两级一一对应、关闭时 scaleout 为 1 且 scaleup 等于 world，从而理解 allow_hybrid_mode 改的是通信层次而不是进程组大小"),
          ("struct-layout", "Context 里的 rank 索引字段",
           "让读者看到 rdma_rank_idx 等于 rank 除以 nvl_ranks、nvl_rank_idx 取余，从而理解一个全局 rank 如何拆成两级坐标"),
          ("flow-chart", "两个 domain size 查询的调用分叉",
           "让读者看到有 context 时直接读缓存字段、否则从 ncclTeamWorld 与 ncclTeamLsa 现算，从而理解热路径为什么不再查询集合通信"),
          ("space-scale", "一个 EP 组内 scaleup 与 scaleout 的 rank 切分比例",
           "让读者看到 num_ranks 恒为两者乘积，从而理解增加节点数会等比改变每层的 rank 数")]),

        ("缓冲区容量估算与 resize 集体重分配",
         "开发者可以先用 hint 算出字节数，运行中也能集体扩容；所有人都用同一份布局，不会出现半边 buffer",
         [("step-machine", "从 MoE 参数到 2 MB 对齐字节的推进",
           "让读者看到 num_topk 为零时按 32 估算、dispatch 与 combine 各算布局再取 max，从而理解容量估算为什么不依赖实际路由分布"),
          ("array-segments", "dispatch 三段布局与 combine 三段布局",
           "让读者看到 hybrid 下 scaleup_recv、scaleout_send、scaleout_recv 首尾相接，从而理解一次分配为何能覆盖两种通信阶段"),
          ("sequence-diagram", "resize 时新对称内存与窗口重注册的往返",
           "让读者看到先拷 workspace 与各段、再注册新窗口并注销旧窗口，从而理解 resize 为什么必须是集体操作"),
          ("state-diff", "resize 前后 buffer 与 lb_storage 指向的变化",
           "让读者看到张量视图重建而 Python 侧 num_bytes 同步更新，从而理解旧句柄为什么不能跨 resize 复用")]),

        ("BufferAllocator 的 meta 占位与一次性 materialize",
         "调用方先声明所有张量形状，构造 buffer 时它们一次性变成同一块 CUDA 存储上的视图",
         [("struct-layout", "allocations 列表里的 meta 张量与 offset",
           "让读者看到每块先按 alignment 对齐再记 offset、num_bytes 最后再对齐，从而理解形状相同的计划为何能给出稳定偏移"),
          ("step-machine", "从 allocate 到 materialize 的状态推进",
           "让读者看到 materialized 置位后 allocate 被拒绝、materialize 也只能调用一次，从而理解为什么运行中不能追加张量"),
          ("flow-chart", "传入 plan 还是字节数的分支",
           "让读者看到 EPBuffer 与 resize 都按 isinstance 判定并把 plan 接到 lb_storage，从而理解两种入口最终布局一致"),
          ("graph-relate", "meta 张量到 CUDA 视图的 swap_tensors 指向",
           "让读者看到 narrow 与 view 之后替换 meta 占位，从而理解调用方持有的张量引用为什么不需要重新赋值")]),
    ]),

    ("B EP dispatch：MoE token 的 all-to-all", [
        ("dispatch 的 all-to-all notify warp 与 topk 去重",
         "每个 token 按 topk 选专家后被拆到不同 rank，同一 token 的多个专家落在同 rank 时只发一份",
         [("arch-layers", "一个 block 内三类 warp 的依赖分层",
           "让读者看到 notify warp 只统计计数、scaleout/forward warp 只搬 token，从而理解两类 warp 为何用不同共享内存段"),
          ("flow-chart", "topk_idx 为 -1 与重复 rank 的分叉",
           "让读者看到 expert_count 对有效专家 atomicAdd、rank_count 经 ptx::deduplicate 去重，从而理解同 token 多专家落同 rank 只发一份"),
          ("space-scale", "共享内存中 rank_count 与 expert_count 的排布",
           "让读者看到两段长度分别是 kNumRanks 与 kNumExperts、按 notify 线程数对齐，从而理解专家数上限为何会卡住 channel 数"),
          ("collection-state", "每 SM notify 计数器的当前值",
           "让读者看到每个 global_warp_idx 只扫 stride 内的 token，从而理解多 SM 并行统计不会重复计数")]),

        ("全网格归约与 encode_decode_positive 计数传递",
         "各 SM 的局部计数先合成全网格计数，再用一个可编码整数发给所有 peer，接收方不必做第二次 reduction",
         [("step-machine", "从共享内存计数到 peer 可见计数的推进",
           "让读者看到 red_add 把高 32 位当到达计数、SM0 等到高位等于 kNumSMs 才编码写出，从而理解 GPU 端归约何时才算完成"),
          ("struct-layout", "notify_reduction 的 64 位高低半字",
           "让读者看到高半是 SM 到达数、低半是计数和，从而理解一次原子加就能同时传两种信息"),
          ("sequence-diagram", "rank 计数与 expert 计数向 peer 的 put 往返",
           "让读者看到 rank_count 走 put_value、expert_count 在 RDMA 场景走 bulk put，从而理解两种粒度为何用不同 put"),
          ("state-diff", "归约前后 workspace 计数字段的变化",
           "让读者看到 notify_reduction 被清零而 scaleup_rank_expert_count 写入编码值，从而理解下一次 dispatch 为何能复用同一缓冲")]),

        ("do_cpu_sync 与 do_expand 的接收计数布局",
         "训练要精确的 CPU 侧专家计数，解码用 GPU 侧前缀和；expand 模式还能给每个专家槽补齐对齐",
         [("matrix-grid", "do_cpu_sync × do_expand 的四种返回语义",
           "让读者看到 GPU 计数与 CPU 列表、expand 与非 expand 组合结果不同，从而理解 handle 为何同时保存 psum 与 list"),
          ("struct-layout", "EPHandle 中 psum 与 unaligned 计数字段",
           "让读者看到 psum_num_recv_tokens_per_expert 是前缀和、num_unaligned 是实际数，从而理解对齐空洞如何被识别"),
          ("trace-path", "非 expand 模式下 token 从源到接收槽的轨迹",
           "让读者看到 dst_buffer_slot_idx 指向槽位、recv_src_metadata 记录来源，从而理解 combine 如何按原路送回"),
          ("curve-plot", "expert_alignment 增大时有效 token 比例与 GEMM 效率的取舍",
           "让读者看到对齐越大空洞越多但 grouped GEMM 更规整，从而理解对齐值是折中而不是越大越好")]),

        ("直连模式 token 布局与 TMA 对齐",
         "一行 token 把 hidden、FP8 scale 和路由元数据按 TMA/RDMA 双重对齐排好， Gin 一次就能整行搬走",
         [("struct-layout", "TokenLayout 内 hidden、sf 与 metadata 三段",
           "让读者看到每段单独按 TMA 对齐、整行再按 RDMA 对齐，从而理解一次 gin.put 为什么能直接搬一行"),
          ("array-segments", "一行的 topk 索引、权重与源 token 布局",
           "让读者看到 metadata 字节数由 num_topk 与 with_metadata 决定，从而理解 topk 变化会改变整行步长"),
          ("graph-relate", "BufferLayout 到 rank buffer 与 channel buffer 的指向",
           "让读者看到 get_rank_buffer 与 get_channel_buffer 都在同一基址上做整数偏移，从而理解多级布局不需要额外描述符"),
          ("space-scale", "2 MB 对齐单元内 token 行数与槽位浪费",
           "让读者看到每 rank 容量固定为 num_max_tokens_per_rank，从而理解短 batch 仍按最大容量占位")]),

        ("混合模式三级缓冲与 channel 转发",
         "跨节点 token 先落到 scaleout 接收区，再由 forward warp 按 channel 分发到节点内 scaleup 区",
         [("layer-graph", "scaleup_recv、scaleout_send、scaleout_recv 三层缓冲",
           "让读者看到三段按指针首尾相接、forward warp 从 scaleout_recv 取数写 scaleup_recv，从而理解跨节点 token 为何要多一次中转"),
          ("sequence-diagram", "一次 scaleout 转发的往返",
           "让读者看到 notify warp 先发布计数、scaleout warp 发 token、forward warp 按 channel 再分发，从而理解 hybrid 延迟为何高于直连"),
          ("struct-layout", "token_metadata_at_forward 的维度与字段",
           "让读者看到形状是 channel × forwarded_token × (2+2*topk) 且含来源 rank 与目的槽位，从而理解缓存模式为何能跳过重新计算"),
          ("collection-state", "channel_linked_list 按 scaleup peer 的链表",
           "让读者看到每个 channel 对每个 peer 一个链头、combine 阶段按链回溯，从而理解 token 顺序不同也不必重排缓冲"),
          ("flow-chart", "num_channels_per_sm 的共享内存预算分叉",
           "让读者看到 notify 计数与 dispatch/combine token 大小共同限制 channel 数，从而理解相同 SM 数也可能分到不同 channel")]),

        ("FP8 dispatch 的 SF 打包与 TMA 列主序",
         "输入可以是 BF16 张量，也可以是 FP8 数据加 scale 的元组；接收方按同一元组类型解包",
         [("struct-layout", "FP8 token 与 SF 的字节排布",
           "让读者看到 elem_size 取 sizeof(__nv_fp8_e4m3)、num_sf_packs 用 ceil_div(hidden,32)，从而理解 SF 为什么能塞进主数据预算"),
          ("matrix-grid", "use_fp8_dispatch 与 use_tma_aligned_col_major_sf 的组合",
           "让读者看到两个开关分别影响缓冲区大小与 SF 布局，从而理解打开 FP8 还需匹配 scale 布局"),
          ("state-diff", "BF16 输入与 FP8 输入在 recv_x 类型上的差异",
           "让读者看到 recv_x 从张量变成数据与 SF 的元组，从而理解调用方为什么要按元组解包"),
          ("flow-chart", "sf 为 None 与 packed 时的 stride 分支",
           "让读者看到 dispatch 分别传 sf_ptr 与 stride 或空指针，从而理解 BF16 路径为何不会多一次拷贝")]),
    ]),

    ("C combine 与通信计算重叠", [
        ("combine 的 scaleup/forward warp 与 channel 链表",
         "专家算完后把输出按 dispatch 保存的元信息送回原 rank，并按路由权重归并到原始 token",
         [("graph-relate", "handle 中 recv_src_metadata、channel_linked_list 与 combine 输入的关系",
           "让读者看到 combine 用 dispatch 保存的链表定位每个 token 的目的，从而理解 combine 为什么不能脱离 handle 单独调用"),
          ("sequence-diagram", "combine 一次归约的 warp 往返",
           "让读者看到 scaleup warp 发数据、forward warp 跨 scaleout 回收，从而理解 combine 的路径是 dispatch 的镜像"),
          ("step-machine", "scaleup tail 的间歇发布推进",
           "让读者看到 kNumScaleupUpdateInterval 到点才 st_release_sys，从而理解频繁写 tail 的开销如何被摊薄"),
          ("state-diff", "combine 前后 scaleup_buffer 与接收缓冲的差异",
           "让读者看到尾部计数更新而 token 槽被消费，从而理解缓冲复用的边界")]),

        ("allow_multiple_reduction 与 rank 布局选择",
         "可以选择一次只归并一份再广播，也可以让多个 rank 各归并一部分，用流量换精度",
         [("matrix-grid", "allow_multiple_reduction 与 rank layout 的组合格",
           "让读者看到单次归约按 rank 布局、多次归约按 topk 槽布局，从而理解精度与流量为何可以互换"),
          ("struct-layout", "combine token 布局的 rank 维与 topk 维",
           "让读者看到 num_tokens_in_layout 取 min(num_ranks,num_topk) 或 num_topk，从而理解缓冲估算为何跟着模式变化"),
          ("flow-chart", "use_rank_layout 模板参数的推导分支",
           "让读者看到编译期由 min(num_ranks,topk) 决定布局，从而理解运行时不会再走这个分支"),
          ("curve-plot", "topk 增大时单次与多次归约的流量曲线",
           "让读者看到多次归约流量随 topk 上升、单次归约基本平缓，从而理解 allow_multiple_reduction 的取舍")]),

        ("deferred epilogue 与 EventOverlap 钩子",
         "先发起通信去做别的事，等到真正要结果时再在当前流上完成拷贝和确定性排序",
         [("step-machine", "从 dispatch 返回 EventOverlap 到 wait 的推进",
           "让读者看到 register_hook_after_wait 保存 finalize_dispatch、wait 时才做确定性排序，从而理解 epilogue 为什么能挪到当前流"),
          ("graph-relate", "EventOverlap 的 event、hook 与 extra_tensors",
           "让读者看到 hook 只在 current_stream_wait 触发一次并清空，从而理解重复 wait 不会重放 epilogue"),
          ("sequence-diagram", "延迟 epilogue 与计算流的等待关系",
           "让读者看到先发起通信再排队计算、wait 时只等一次事件，从而理解重叠窗口由调用方决定"),
          ("state-diff", "defer_epilogue 开关下返回值的差异",
           "让读者看到五元组变成单个 EventOverlap，从而理解调用方接口为何需要两套分支")]),

        ("双流控制与 record_stream 的取舍",
         "通信跑在 comm stream、epilogue 跑在当前流；用户可以选择逐张量 record_stream 或把引用挂在事件上",
         [("timeline-gantt", "comm stream 与 compute stream 的重叠时间线",
           "让读者看到 previous_event 让通信流等待已排队的计算，从而理解 allocate_on_comm_stream 为何成为硬性要求"),
          ("flow-chart", "async_with_compute_stream 与 EP_AVOID_RECORD_STREAM 的分支",
           "让读者看到要么对两条流 record_stream、要么把张量挂在 EventHandle 上，从而理解 CUDA Graph 捕获为何走后者"),
          ("graph-relate", "EventHandle、extra_tensors 与张量生命周期",
           "让读者看到张量引用由事件持有直到 wait，从而理解提前释放会让通信读到已回收内存"),
          ("state-diff", "开启 previous_event 前后的分配流差异",
           "让读者看到 setCurrentCUDAStream 切到 comm stream 再切回，从而理解分配所有权为何影响后续释放")]),
    ]),

    ("D 同步、QP 与超时", [
        ("gpu_barrier 的 NVLink 与 Gin 双后端",
         "同一套 barrier 接口在节点内走 NVLink 计数器、跨节点走 Gin 信号，内核不用自己判断介质",
         [("matrix-grid", "kIsScaleupNVLink 与 team 对应的 barrier 实现",
           "让读者看到 scaleup 选 nvlink_barrier、跨节点选 gin_barrier，从而理解同一接口为何能跑两种介质"),
          ("struct-layout", "BarrierSignals 的 phase 与 counter 字段",
           "让读者看到状态字低两位同时编码 phase 与 sign，从而理解无锁 barrier 如何区分轮次"),
          ("step-machine", "一次 NVL barrier 的阶段推进",
           "让读者看到先 red_add_rel_sys 到各 peer、再等信号等于 target 并推进 counter，从而理解 barrier 为什么不会误判上一轮"),
          ("sequence-diagram", "跨 rank 信号与 wait 的往返",
           "让读者看到 sm0 用 QP0 signal 到每个 rank 再逐个 wait_signal，从而理解只有部分 SM 参与也能完成全局同步")]),

        ("get_qp_mode 的 QP 分配与通道共享",
         "QP 数不够时多个 channel 轮转共享，notify warp 永远独占 QP0，控制路径不会被数据流量挤掉",
         [("matrix-grid", "SM 数与 QP 数的三种映射格",
           "让读者看到 QP 为 1 时全局共享、SM 不超过 QP 时每 SM 独占、否则按取模轮转，从而理解通道数变化时 QP 不会被超订"),
          ("flow-chart", "notify warp 与 data channel 的 QP 分叉",
           "让读者看到 notify 固定拿 QP0 且用 CTA 共享，从而理解控制通道为何不与数据通道抢占"),
          ("space-scale", "num_allocated_qps 在 notify 与 data channel 间的切分",
           "让读者看到 kQPStartIdx 预留一个 QP 给 notify，从而理解 hybrid 自动 QP 数为何比直连多"),
          ("trace-path", "一个 warp 从 sm_idx 到 qp_idx 的轨迹",
           "让读者看到 global_channel_idx 对可用 QP 数取模，从而理解同一通道跨轮次会换 QP")]),

        ("超时 stderr 与 trap 失败模式",
         "通信卡住时先打印哪一级 barrier、哪个 rank 超时，再给一秒窗口让日志落盘并陷入 trap",
         [("flow-chart", "timeout_while 到 ptx::trap 的分支",
           "让读者看到先留一秒打印窗口再 trap，从而理解超时日志为什么能完整落盘"),
          ("state-diff", "正常到达与超时两条路径上的信号状态",
           "让读者看到正常路径读到 target、超时路径仍停留旧值，从而理解诊断该看哪个字段"),
          ("collection-state", "多 rank 超时打印的缓冲窗口",
           "让读者看到每个线程只在 is_last_check 为真时打印，从而理解日志不会刷屏")]),

        ("GPU/CPU 超时周期与 sl_idx 服务级别隔离",
         "超时秒数换算成 GPU 时钟周期，RDMA 流量还能按服务级别走不同虚拟通道",
         [("struct-layout", "Context 中 timeout 周期与 Gin 请求字段",
           "让读者看到 num_gpu_timeout_cycles 由秒数乘时钟频率得到、reqs.ginTrafficClass 取 sl_idx，从而理解时间单位与网络优先级是两套配置"),
          ("matrix-grid", "EP_DEFAULT_RDMA_SL、sl_idx 与 EP_OVERRIDE_RDMA_SL 的优先级",
           "让读者看到 override 最后写入、sl_idx 居中，从而理解运维为何能一次覆盖代码内配置"),
          ("flow-chart", "EP_DISABLE_GIN 开启时的初始化分支",
           "让读者看到跳过 Gin 需求校验但仍保留 NVLink 路径，从而理解 RDMA 操作为何会直接不可用"),
          ("curve-plot", "虚拟 lane 竞争下服务级别对尾延迟的影响",
           "让读者看到高优先级流量受干扰更小，从而理解 sl_idx 是隔离手段而不是带宽开关")]),
    ]),

    ("E 负载均衡与 Bucket 集合通信", [
        ("lb_get_redundancy_mapping 的负载统计与重映射",
         "把热点专家复制到冗余槽前，先按对齐后的真实路由负载给每个 rank 重新分配专家编号",
         [("step-machine", "从 route 计数到 remapped_topk_idx 的推进",
           "让读者看到 lb_count_ordinal 先算块内序号、lb_count_prefix_and_publish 再转前缀和，从而理解重映射依据的是对齐后负载"),
          ("struct-layout", "block_expert_histogram 与 num_tokens_per_rank_expert",
           "让读者看到直方图按 expert × block 存、发布缓冲按 rank × expert 存，从而理解转置为何必须经过共享内存"),
          ("sequence-diagram", "跨 RDMA rank 的计数发布与到达序列",
           "让读者看到 gin.put 带 ncclGin_StrongVASignalInc、对方等 arrival_counter 达到 seq，从而理解异步发布如何被确认"),
          ("matrix-grid", "冗余槽 c 与 owner rank/local expert 的映射格",
           "让读者看到 [r,c] 存专家 id、负一表示空槽，从而理解 rank 自己的专家为何不能进自己的冗余槽")]),

        ("lb_prefetch_weights / lb_reduce_grads 的 NVLink 权重回收",
         "前向把原始专家权重推到冗余槽，反向把冗余槽的 FP32 梯度加回原专家，两边共用同一份映射",
         [("layer-graph", "原始专家权重、冗余槽与 LB 存储的分层",
           "让读者看到冗余张量必须来自 lb_storage、原始权重可用普通 CUDA 分配，从而理解两类存储为何不能混用"),
          ("sequence-diagram", "权重推送与梯度回收的往返",
           "让读者看到两者都用同一个 redundancy_mapping 且都是集体操作，从而理解前向与反向必须保持同一份映射"),
          ("state-diff", "reduce_grads 前后 expert_grads 的数值变化",
           "让读者看到它是累加而非覆盖，从而理解调用前为何要先初始化本地贡献"),
          ("flow-chart", "张量序列与单张量输入的归一化分支",
           "让读者看到 Python 层把单张量包成列表，从而理解多权重与 scale 能一起传")]),

        ("BucketBuffer 多通信域上下文与注册存储",
         "一张卡可以同时服务多个 CP/DP 组，所有集合操作读写同一块已注册的连续存储",
         [("arch-layers", "一个 BucketBuffer 到多个 Context 的持有关系",
           "让读者看到 contexts 向量按组建立、storage 指向 main_context 的 buffer，从而理解一张卡为何能同时服务多个组"),
          ("graph-relate", "context_idx、group 与 barrier_signals 的指向",
           "让读者看到每个 context 的 barrier_signals 落在 BucketWorkspace 的不同槽，从而理解组间同步为何互不干扰"),
          ("step-machine", "构造期校验 context id 一致性的推进",
           "让读者看到 ncclAllGather 收齐各组 rank 的 id 再断言相等，从而理解错配的组为何在初始化期就失败"),
          ("space-scale", "num_storage_bytes 在多个组之间的共享",
           "让读者看到所有 context 复用 main_context 的 symmetric_memory，从而理解存储预算为何只按最大需求算一次")]),

        ("BucketSession 的临时分配与 staging 拷贝",
         "会话内普通 PyTorch 张量也能传给 all_gather/reduce_scatter/all_reduce，退出会话后方法自动复原",
         [("step-machine", "进入 session 到退出的状态推进",
           "让读者看到 __enter__ 动态替换三种集合方法、__exit__ 删除，从而理解普通张量为何只在会话内可用"),
          ("flow-chart", "源张量是否注册的分支",
           "让读者看到未注册源会 _allocate 一块并排入 copy_tasks，从而理解会话外的张量为何不能直接通信"),
          ("graph-relate", "src_buffer、dst_buffer 与 hook 的指向",
           "让读者看到 _wrap_handle 把 hook 改写为先取回缓冲再 foreach_copy，从而理解结果何时对外部张量可见"),
          ("sequence-diagram", "一次未注册 all_reduce 的往返",
           "让读者看到先拷贝入桶、集体归约、wait 时再拷回，从而理解两次拷贝带来的额外延迟"),
          ("state-diff", "会话内外 send_recv 的可用性差异",
           "让读者看到会话把 send_recv 换成抛异常函数，从而理解点对点为何不纳入会话")]),
    ]),

    ("F 实验原语：Engram / PP / JIT", [
        ("EngramBuffer 多层 RDMA fetch 与每层钩子",
         "一次投入多层索引，RDMA 并行取回各层表项，调用方按层分别等待，不必等最慢层拖住所有层",
         [("layer-graph", "GPU fetch 区、CPU/GPU storage 与每层窗口",
           "让读者看到 storage_windows 按 RDMA peer 注册、fetched 在 GPU 缓冲里分层，从而理解多层表为何能一次发起"),
          ("sequence-diagram", "fetch indices 到每层 wait hook 的往返",
           "让读者看到返回的是每层一个 Callable 而不是一个总事件，从而理解调用方为何逐层等待"),
          ("struct-layout", "EngramIssueWarpLayout 的 peer/context/warp 分解",
           "让读者看到 peer_context_idx 由 issue_warp_idx 取模得到、num_peer_warps 决定活跃数，从而理解不同规模下 warp 不会空转"),
          ("flow-chart", "ncclGinOptFlagsAggregateRequests 与 doorbell 的分叉",
           "让读者看到 rings_doorbell 为真时才用默认 flag，从而理解批量请求如何减少门铃次数")]),

        ("PPBuffer 相邻 rank 双槽流水与 TMA 分段",
         "流水线相邻 rank 之间送张量时，用两个在途槽和分段 TMA 把大张量拆开搬运",
         [("struct-layout", "双槽缓冲的 local_idx 与 peer_idx",
           "让读者看到 get_pp_buffer_offset 对 next/prev 返回不同的两个编号，从而理解两侧为何对同一槽有不同称呼"),
          ("step-machine", "TMA 两阶段 fill/drain 的推进",
           "让读者看到先预取 kNumStages 个 stage、循环中等 mbarrier 再 store，从而理解大张量为何不占满共享内存"),
          ("timeline-gantt", "send 与 recv 在相邻 rank 上的重叠",
           "让读者看到在途槽按 num_max_inflight_tensors 复用，从而理解流水深度与显存占用如何互换"),
          ("state-diff", "一个槽从占用到释放的状态变化",
           "让读者看到 peer 消费后槽被归还，从而理解超出在途上限为何必须等待")]),

        ("deep_jit::Runtime 运行时编译与缓存",
         "安装时只编 host 扩展，GPU 内核在首次使用时按当前拓扑编译并落到缓存，换卡不必重编 wheel",
         [("arch-layers", "Python buffer 到 JIT 模板到 NVCC 的依赖方向",
           "让读者看到 csrc/kernels 只生成 std::format 源码字符串、编译交给 DeepJIT，从而理解安装期为何不需要目标 GPU"),
          ("struct-layout", "Config 中的 include 路径与编译 flag",
           "让读者看到 EP_NUM_TOPK_IDX_BITS 与 NCCL include 一起进 cache key，从而理解换 topk 宽度为何必须重编"),
          ("flow-chart", "NCCL 2.31 前后 device communicator 的分配分支",
           "让读者看到新版本按 props.devCommRuntimeVersionSize 分配、旧版本要求编译与运行版本完全相等，从而理解跨版本 wheel 为何必须重编"),
          ("sequence-diagram", "从 jit->compile 到 jit->launch 的往返",
           "让读者看到 std::format 先生成内核源码字符串、compile 返回句柄再交给 launch 带 grid/block 启动，从而理解运行时编译为何对调用方像普通内核")]),
    ]),
]


def totals():
    """按设计文档 §3.1 的页型字数公式累计。"""
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = len([1 for _, items in GROUPS for _, _, fs in items for _ in fs])
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }
