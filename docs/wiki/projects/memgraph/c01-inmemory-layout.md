---
project: memgraph
feature: inmemory-layout
title: 顶点边属性的内存布局
page_type: feature
schema_version: 1
refs:
  - path: src/storage/v2/vertex.hpp
    symbols: [Vertex, EdgeTriple, PointerPack, kDeletedBit, kNonSeqDeltasBit]
  - path: src/storage/v2/property_store.hpp
    symbols: [PropertyStore, PropertyId, PropertyValue]
---
## 一句话职责

定义内存中「一个顶点、一条边、一组属性」到底占多少字节、字段怎么排、删除标记和 delta 链指针怎么塞进同一个字里，为 MVCC 与遍历算子提供统一的底层对象模型。

## 机制是什么

`src/storage/v2/vertex.hpp` 把顶点定义为一个紧凑结构：`const Gid gid` 是全局唯一标识；`labels` 是带 `DbAwareAllocator` 的 `small_vector<LabelId>`；`in_edges` 与 `out_edges` 都是 `Edges`，即 `small_vector<EdgeTriple, DbAwareAllocator<EdgeTriple>>`；`properties` 是 `PropertyStore`；`lock` 是 `mutable RWSpinLock`。`EdgeTriple = std::tuple<EdgeTypeId, Vertex *, EdgeRef>`，把邻接信息压成「类型 + 对端顶点指针 + 边引用」三元组，注释用 `kEdgeTypeIdPos = 0`、`kVertexPos = 1`、`kEdgeRefPos = 2` 固定了 tuple 位置。

最精巧的部分是 `delta_`：类型是 `utils::PointerPack<Delta, 2>`，用低两位打包两个 bit——`kDeletedBit = 0`、`kNonSeqDeltasBit = 1`——高 62 位放 delta 链指针。`deleted()` / `SetDeleted(bool)` 与 `has_uncommitted_non_sequential_deltas()` / `set_...` 都通过 `delta_.Get<k...Bit>()` / `Set<...>()` 访问，而 `delta()` / `SetDelta()` 用 `GetPtr()` / `SetPtr()` 取指针。构造函数还断言初始 delta 必须是 `DELETE_OBJECT` 或 `DELETE_DESERIALIZED_OBJECT`，保证新对象的版本链有合法起点。

头文件末尾的 `static_assert(sizeof(Vertex) == 80, "If this changes documentation needs changing")` 是硬契约：顶点必须是 80 字节，改了就得改文档。`static_assert(alignof(Vertex) >= 8)` 则保证指针对齐。`edge.hpp` 用同样思路但只需一个删除位：`PointerPack<Delta, 1>`。

## 怎么实现的

属性存储 `PropertyStore` 在 `src/storage/v2/property_store.hpp`。它用 `static_assert(std::endian::native == std::endian::little)` 限定小端架构；`GetProperty(PropertyId)`、`HasProperty`、`PropertySize` 的注释都明确标注时间复杂度 O(n)——属性是按紧凑缓冲顺序存放、查找时线性扫描，而不是哈希表。这样换取的是更小的内存占用与顺序访问局部性。

`CreateFromBuffer(std::string_view)` 允许从一个已有字节缓冲恢复 `PropertyStore`；`GetProperty(property, decoder)` 的注释说值若存在别处（如向量索引）会被解码返回——「ATM only vector index is handled this way」，把属性值外置到索引的场景写得很清楚。`ExtractPropertyValuesMissingAsNull` 有两个重载，第二个接受调用方提供的 `std::span<PropertyValue> out`，注释说「fixed-size buffer can be filled without a heap allocation」，这是索引扫描热路径上的零分配优化。

`Gid`、标签与属性 ID 都是强类型 ID（`id_types.hpp`），配合 `NameIdMapper` 把字符串名映射到整数 ID。这样顶点结构里不放字符串，比较与哈希都退化为整数操作。

## 关键取舍

**源码事实：** `Vertex` 被 `static_assert` 钉死在 80 字节；`PointerPack<Delta, 2>` 用两个低位同时存删除标记与非顺序 delta 标记；属性查找注释明确是 O(n)。

**架构推论：**

- 固定大小 + 低位打包把对象头压到极限，代价是新增标志位必须重新评估 80 字节契约。
- 邻接用 `small_vector` 而不是 `std::vector`，小度数顶点避免一次堆分配；大度数再退化为堆存储。
- 属性线性扫描牺牲单点查找速度，换取紧凑内存与顺序扫描友好——对图遍历「一次取多属性」更划算。
- 把 `const` 加到 `gid` 上，编译器能据此做常量传播，也防止遍历中误改身份。
- `DbAwareAllocator` 让内存能按数据库实例追踪与回收，为多租户内存限额打底。

**而有一处主核明显更强：** `engine/db/` 的顶点/边存放在带 slotted-page 的磁盘页里，页内偏移由 buffer pool 管理，布局变更不需要改动对象大小断言；Memgraph 的 80 字节布局对内存极友好，但与磁盘格式耦合更紧，agent 修改字段时必须同步维护这条静态断言。

## 源码落点

- `src/storage/v2/vertex.hpp`：`Vertex`、`EdgeTriple`、`PointerPack<Delta, 2>`、两个低位标记与 80 字节静态断言。
- `src/storage/v2/edge.hpp`：`Edge` 与 `PointerPack<Delta, 1>`，展示边只需一个删除位。
- `src/storage/v2/property_store.hpp`：`PropertyStore` 的 O(n) 查找注释、缓冲恢复与零分配重载。
- `src/storage/v2/id_types.hpp` / `name_id_mapper.hpp`：强类型 ID 与字符串名映射。

## 参考

- [Memgraph 存储架构博客](https://memgraph.com/blog/memgraph-storage-engine)
- [Small Vector 优化说明](https://llvm.org/docs/ProgrammersManual.html)

## 与主核 / AI 的关系

1. **把不变量写成断言**：`static_assert(sizeof(Vertex) == 80)` 把口头约定变成编译错误；agent 生成代码时也应为关键约束留下可执行检查，而非只写注释。
2. **低位打包要谨慎**：`PointerPack` 的两个 bit 同时承载删除与非顺序标记；agent 设计状态位时应集中管理位分配，避免多处硬编码不同步。
3. **小容器优先**：`small_vector` 让常见的小度数顶点零分配；agent 处理未知规模集合时优先考虑小数量内联、超阈值再扩容的模式。
4. **热路径避免分配**：`ExtractPropertyValuesMissingAsNull` 的 span 重载说明「调用方提供缓冲」是有效优化；agent 写批量处理接口时应提供零分配版本。
5. **对照 `engine/db/`**：主核用 slotted page + buffer pool 把布局与磁盘解耦，Memgraph 用固定布局换内存效率；agent 要根据「内存优先还是持久化优先」选择对象模型，而不是默认套一种。
