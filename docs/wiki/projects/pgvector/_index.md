---
project: pgvector
page_type: overview
display_name: pgvector
repo: https://github.com/pgvector/pgvector
license: NOASSERTION
language: C
stars: 23784
stars_as_of: 2026-11-23
refs:
  - path: src/vector.c
    symbols: [_PG_init]
  - path: src/halfvec.c
    symbols: [halfvec_in]
  - path: src/sparsevec.c
    symbols: [sparsevec_in]
  - path: src/bitvec.c
    symbols: [hamming_distance]
---

# pgvector

## 一句话职责

pgvector 的机制参考页：覆盖它在 6 个机制分组里的 30 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（30 篇 / 6 组）

### A 向量值类型与磁盘表示

- [vector：varlena 头加维度加 float 数组的可变长存储](a01-vector-varlena.md)
- [vector_in 的文本解析与最短十进制输出](a02-vector-in.md)
- [halfvec：半精度位型与编译期分派开关](a03-halfvec.md)
- [sparsevec：indices 在前 values 在后的紧凑布局](a04-sparsevec-indices.md)
- [稀疏距离的双指针归并](a05-topic05.md)

### B 距离函数、算子与 SQL 接入

- [四种稠密距离函数与 target_clones 分派](a06-target-clones.md)
- [向量算子与 btree 比较：先比值再比维度](a07-btree.md)
- [opclass：把距离算子注册成可排序的索引访问方法](a08-opclass.md)
- [负内积与 spherical 距离：为何用 ASC 排序](a09-spherical-a-s-c.md)
- [聚合状态：float8 数组上的 accum/combine/avg](a10-float8-accum.md)

### C IVFFlat 倒排索引

- [ivfflat 元页与 list 页的磁盘布局](a11-ivfflat-list.md)
- [蓄水池采样：与 ANALYZE 相同的取样逻辑](a12-a-n-a-l-y-z-e.md)
- [Elkan k-means：kmeans++ 初始化与上下界剪枝](a13-elkan-means.md)
- [ivfflat 构建：采样、排序与按 list 装页](a14-ivfflat-list-2.md)
- [probes 选择与最近 list 的最大堆](a15-probes-list.md)

### D HNSW 分层图索引

- [HnswElement 与 10 个 heaptids 的图节点布局](a16-hnsw-element-heaptids.md)
- [相对指针：共享内存构建时的地址重映射](a17-topic17.md)
- [hnsw 建图两阶段：内存图与落盘图](a18-hnsw.md)
- [HnswSearchLayer：候选堆、visited 与邻居剪枝](a19-hnsw-search-layer-visited.md)
- [迭代扫描：discarded 堆续扫与严格顺序](a20-discarded.md)
- [hnsw 清理：堆 TID 回收与图修复](a21-hnsw-t-i-d.md)

### E 量化、半精度与 CPU 分派

- [binary_quantize：符号位压成 bit 向量](a22-binary-quantize-bit.md)
- [bit 距离：Hamming 与 Jaccard 的 CPU 分派](a23-bit-hamming.md)
- [halfvec 距离：F16C 与 SVE2 函数指针分派](a24-halfvec-f16-c.md)
- [target_clones：一份 float 距离源码生成多 ISA 版本](a25-target-clones-float.md)

### F 构建维护、规划器与 KNN 执行

- [hnsw 并行构建：共享图与完成信号](a26-hnsw-2.md)
- [ivfflat 并行构建：共享排序与中心广播](b01-ivfflat.md)
- [GUC 与 reloption：probes、ef_construction 和列表数](b02-g-u-c-reloption.md)
- [代价估算：两种索引被规划器采用的门槛](b03-topic29.md)
- [KNN ORDER BY 从 SQL 到索引扫描的路径](b04-k-n-n-o-r-d-e-r.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/pgvector/pgvector`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pgvector 源码仓库](https://github.com/pgvector/pgvector)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pgvector 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
