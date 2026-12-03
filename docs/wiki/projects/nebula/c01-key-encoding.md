---
project: nebula
feature: key-encoding
title: 点边与索引的 KV 键布局
page_type: feature
schema_version: 1
refs:
  - path: src/common/utils/NebulaKeyUtils.cpp
    symbols: [NebulaKeyUtils, tagKey, edgeKey, isValidVidLen, firstKey, lastKey]
  - path: src/common/utils/OperationKeyUtils.cpp
    symbols: [OperationKeyUtils, modifyOperationKey, deleteOperationKey, isModifyOperation, getOperationKey]
  - path: src/common/utils/IndexKeyUtils.cpp
    symbols: [IndexKeyUtils, encodeValues]
---

## 一句话职责

把点、边、标签、索引与系统标记编码成带分区前缀的字节键，让图语义能在 RocksDB 的字节序 KV 空间里用前缀扫描表达。

## 机制是什么

**图数据库落到 KV 引擎的核心问题是如何编码键**。NebulaGraph 的答案集中在 `src/common/utils/NebulaKeyUtils.cpp`：`NebulaKeyUtils` 是一组静态函数，把 `(partId, vIdLen, vId, tagId)` 编码成 tag 键，把 `(partId, vIdLen, srcId, type, rank, dstId, ev)` 编码成 edge 键。**所有键都以分区号开头**：`int32_t item = (partId << kPartitionOffset) | keyType`，类型位取自 `NebulaKeyType` 枚举（`kTag_`、`kEdge`、`kVertex`、`kSystem` 等）。分区前缀既是物理分片边界，也是 Raft 复制的粒度。

**VID 是定长填充的**。`tagKey` 在 `CHECK_GE(vIdLen, vId.size())` 后，将 vId 原字节追加，再用 `pad` 字符补足 `vIdLen - vId.size()`，最后追加 4 字节 `TagID`。`edgeKey` 同样把 srcId 与 dstId 分别补零到 `vIdLen`，中间插入 `EdgeType`、编码后的 `EdgeRanking` 与一个 `EdgeVerPlaceHolder` 字节。`isValidVidLen` 在进入写入前检查 src/dst 是否超长。**定长 VID 让同一 space 内所有点边键的布局可预测，扫描边界可以用 `firstKey` / `lastKey` 直接构造**。

**`firstKey` 与 `lastKey` 用极值字节界定扫描区间**：前者在前缀后追加 `\0`，后者追加 `\377`。存储侧据此构造 RocksDB 的 `prefix` / `range` 迭代器——**「前缀 + 哨兵字节」把图遍历变成 KV 范围扫描**。`systemCommitKey` / `systemPartKey` / `systemBalanceKey` 用 `kSystem` 类型加 `NebulaSystemKeyType` 子类型表达系统元数据。

**带索引写入用操作键做两阶段提交**。`src/common/utils/OperationKeyUtils.cpp` 的 `OperationKeyUtils` 定义 `modifyOperationKey` / `deleteOperationKey` / `isModifyOperation` / `isDeleteOperation` / `getOperationKey` / `operationPrefix`。写入先记录「我要修改哪个键」的操作键，随后再写真正的数据或索引键；恢复时扫描操作键即可判断哪些写入需要回滚或补做。**这是分布式 KV 上实现「多键原子写入」的经典解法**——RocksDB 自身的 WriteBatch 只保证单分区原子，跨索引键的一致性要靠上层协议。

**索引键由 `IndexKeyUtils` 负责**。`src/common/utils/IndexKeyUtils.cpp` 的 `encodeValues` 把一组 `Value` 编码成可比较的字节序列，同时检查地理类型约束（`DCHECK(!hasGeo || cols.size() == 1)`）。索引键把属性值按类型编码后拼接，使范围查询可以直接翻译成字节序比较。**「类型编码保持序关系」是索引可用的前提**。

## 怎么实现的

**tag 键的字节布局**（`NebulaKeyUtils::tagKey`）：4 字节 item（高位置分区号，低位置 `kTag_`）+ 定长 VID + 4 字节 TagID。为了兼容不同 VID 长度，`pad` 参数允许用非零字节填充，用于某些扫描场景区分「点本身」与「点上的 tag」。

**edge 键的字节布局**（`NebulaKeyUtils::edgeKey`）：4 字节 item（`kEdge` 类型）+ 定长 srcId + 4 字节 EdgeType + `encodeRank(rank)` 编码的 ranking + 定长 dstId + 1 字节 `EdgeVerPlaceHolder`。**src → type → rank → dst 的顺序让「按起点查所有出边」成为一次前缀扫描**，而反向边在写入时以反向 src/dst 再写一份，从而支持按终点查入边。

**前缀与区间工具**：`vertexPrefix(partId)` 只取 4 字节分区头；`edgePrefix` 系列在头部之后追加 VID 或 type；`firstKey` / `lastKey` 用 `\0` / `\377` 封闭区间。存储层的 `ScanVertexProcessor` / `ScanEdgeProcessor` 直接用这些边界调用 KV 迭代器。

**操作键的工作流**：`AddEdgesProcessor` 带索引写入时先 `deleteOperationKey(part)` 写一条删除标记，再逐条 `modifyOperationKey(part, key)` 记录将改的索引键；写入完成后清除操作键。宕机重启时若发现残留操作键，`Part::preProcessLog` / 清理流程据此回滚补偿。**操作键是「应用层 redo/undo 日志」，与 WAL 分工不同**：WAL 服务 Raft 复制，操作键服务跨键一致性。

**与值编码的分工**：`NebulaKeyUtils` 只管键，`src/codec/RowWriterV2.cpp` 按 schema 把属性写成值；`NebulaSchemaProvider` 提供字段类型与版本。**键决定「数据和谁相邻」，值决定「数据怎么解释」**。

## 关键取舍

**源码事实：** `src/common/utils/NebulaKeyUtils.cpp` 中 `tagKey` 用 `(partId << kPartitionOffset) | kTag_` 构造 4 字节头并补足 VID 长度；`edgeKey` 按 srcId、type、`encodeRank(rank)`、dstId、`EdgeVerPlaceHolder` 顺序追加；`firstKey` 追加 `\0`、`lastKey` 追加 `\377`；`isValidVidLen` 检查 src/dst 长度。`OperationKeyUtils.cpp` 提供 `modifyOperationKey`、`deleteOperationKey`、`isModifyOperation`、`getOperationKey`。`IndexKeyUtils.cpp` 的 `encodeValues` 检查地理类型与列数约束。

**架构推论：** 「分区号放最高位」让同一分区的数据在 KV 空间连续，扫描与迁移都以分区为单位——**分片边界与物理存储顺序一致，降低跨片代价**。

**架构推论：** 「定长 VID + 哨兵字节」让范围扫描不需要解析完整键，前缀比较即可——**编码设计直接决定遍历效率**。

**架构推论：** 「反向边双写」用空间换时间，避免每次反向遍历都做全表扫描——**图数据库的读写放大权衡在这里落地**。

**架构推论：** 「操作键补偿跨键一致性」说明底层 KV 的原子性边界不够时，应用层必须自己补协议——**不能假设 KV 的原子性等于图语义的原子性**。

**而有一处主核明显更强：** 主核 `engine/db/` 的 B-tree 索引由 `index/btree.c` 统一管理，键值类型由 catalog 定义，buffer pool 保证索引页与堆页在同一事务视图内一致；NebulaGraph 把编码规则散落在 `NebulaKeyUtils` / `IndexKeyUtils` / `OperationKeyUtils` 三组函数里，跨键一致性靠操作键补偿。对 agent 工程而言，**「键的编码规则应当集中且可测试」，否则每个消费者都可能按不同假设解析同一段字节**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/common/utils/NebulaKeyUtils.cpp` | `tagKey` / `edgeKey` | 点边键编码 |
| `src/common/utils/NebulaKeyUtils.cpp` | `isValidVidLen` / `firstKey` / `lastKey` | 长度校验与扫描边界 |
| `src/common/utils/OperationKeyUtils.cpp` | `modifyOperationKey` / `deleteOperationKey` | 跨键写入的补偿标记 |
| `src/common/utils/IndexKeyUtils.cpp` | `encodeValues` | 索引属性值编码 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 存储设计博客](https://nebula-graph.io/posts/nebula-graph-storage-design/)
- [RocksDB 前缀迭代器文档](https://github.com/facebook/rocksdb/wiki/Prefix-Seek)

## 与主核 / AI 的关系

主核 `engine/db/` 用 catalog 统一定义索引键类型，NebulaGraph 用一组静态编码函数把图元素拍扁成字节键。

**第一，键编码就是数据模型。** 主核的 B-tree 键由 catalog 描述，NebulaGraph 的 `edgeKey` 顺序决定「按起点查边」的效率；agent 的记忆与检索系统同样要先确定「按什么维度组织键」，否则后续查询无法高效。

**第二，前缀扫描对应检索路由。** `firstKey` / `lastKey` 把图遍历变成范围扫描；agent 的向量库分区与全文索引分片也应让「常见查询」落在连续存储上。

**第三，跨键一致性要显式补偿。** `OperationKeyUtils` 的操作键是应用层 redo/undo；agent 修改多个外部系统时同样需要补偿日志，不能依赖各系统的局部原子性。

**第四，编码规则必须集中。** 主核把类型定义收在 catalog，NebulaGraph 的编码集中在 utils 目录；agent 的消息与状态格式若散落各处，解析分歧几乎必然出现。

**第五，主核的类型绑定更早。** 主核 catalog 在写入前就校验键类型，NebulaGraph 靠 `CHECK_GE` 与 `isValidVidLen` 运行时检查；agent 若能在生成阶段约束字段类型，就能减少这类运行期断言。
