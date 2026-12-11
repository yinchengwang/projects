---
project: deepep
page_type: overview
display_name: deepep
repo: https://github.com/deepseek-ai/DeepEP
license: MIT
language: Cuda
stars: 10484
stars_as_of: 2026-11-29
refs:
  - path: deep_ep/buffers/ep.py
    symbols: [EPHandle]
  - path: deep_ep/buffers/bucket.py
    symbols: [BucketSession]
  - path: deep_ep/buffers/engram.py
    symbols: [EngramBuffer]
  - path: deep_ep/buffers/pp.py
    symbols: [PPBuffer]
---

# deepep

## 一句话职责

deepep 的机制参考页：覆盖它在 6 个机制分组里的 26 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（26 篇 / 6 组）

### A 通信域与缓冲区生命周期

- [EPBuffer 初始化：专家并行通信缓冲的三段内存](a01-e-p-buffer.md)
- [NCCL communicator 的复用与自建](a02-n-c-c-l-communicator.md)
- [物理域与逻辑域：scaleout 与 scaleup 拆解](a03-scaleout-scaleup.md)
- [缓冲区容量估算与 resize 集体重分配](a04-resize.md)
- [BufferAllocator 的 meta 占位与一次性 materialize](a05-buffer-allocator-meta.md)

### B EP dispatch：MoE token 的 all-to-all

- [dispatch 的 all-to-all notify warp 与 topk 去重](a06-dispatch-all.md)
- [全网格归约与 encode_decode_positive 计数传递](a07-encode-decode-positive.md)
- [do_cpu_sync 与 do_expand 的接收计数布局](a08-do-cpu-sync-do-expand.md)
- [直连模式 token 布局与 TMA 对齐](a09-token-t-m-a.md)
- [混合模式三级缓冲与 channel 转发](a10-channel.md)
- [FP8 dispatch 的 SF 打包与 TMA 列主序](a11-f-p8-dispatch.md)

### C combine 与通信计算重叠

- [combine 的 scaleup/forward warp 与 channel 链表](a12-combine-scaleup.md)
- [allow_multiple_reduction 与 rank 布局选择](a13-allow-multiple-reduction-rank.md)
- [deferred epilogue 与 EventOverlap 钩子](a14-deferred-epilogue.md)
- [双流控制与 record_stream 的取舍](a15-record-stream.md)

### D 同步、QP 与超时

- [gpu_barrier 的 NVLink 与 Gin 双后端](a16-gpu-barrier-n-v-link.md)
- [get_qp_mode 的 QP 分配与通道共享](a17-get-qp-mode.md)
- [超时 stderr 与 trap 失败模式](a18-stderr-trap.md)
- [GPU/CPU 超时周期与 sl_idx 服务级别隔离](a19-g-p-u-c-p-u.md)

### E 负载均衡与 Bucket 集合通信

- [lb_get_redundancy_mapping 的负载统计与重映射](a20-lb-get-redundancy-mapping.md)
- [lb_prefetch_weights / lb_reduce_grads 的 NVLink 权重回收](a21-lb-prefetch-weights-lb-reduce-grads.md)
- [BucketBuffer 多通信域上下文与注册存储](a22-bucket-buffer.md)
- [BucketSession 的临时分配与 staging 拷贝](a23-bucket-session-staging.md)

### F 实验原语：Engram / PP / JIT

- [EngramBuffer 多层 RDMA fetch 与每层钩子](a24-engram-buffer-r-d-m-a.md)
- [PPBuffer 相邻 rank 双槽流水与 TMA 分段](a25-p-p-buffer-rank.md)
- [deep_jit::Runtime 运行时编译与缓存](a26-deep-jit-runtime.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/deepseek-ai/DeepEP`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [deepep 源码仓库](https://github.com/deepseek-ai/DeepEP)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。deepep 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
