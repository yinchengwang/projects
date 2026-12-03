---
project: dgraph
feature: subgraph-join
title: SubGraph 展开、过滤与递归遍历
page_type: feature
schema_version: 1
refs:
  - path: query/query.go
    symbols: [ToSubGraph, ProcessGraph, expandSubgraph]
  - path: query/recurse.go
    symbols: [expandRecurse]
  - path: query/shortest.go
    symbols: [priorityQueue]
---
## 一句话职责

把解析出的查询树翻译成可执行的 SubGraph，并在执行期展开通配符、应用过滤/分页/递归与最短路径逻辑。

## 机制是什么

`query.ToSubGraph` 是解析与执行之间的桥梁：它先调用 `newGraph` 根据根节点别名、函数、过滤与指令构造 SubGraph 骨架，再用 `treeCopy` 把 `dql.GraphQuery` 的子节点、过滤树、数学树逐层复制进去。这个阶段会做一批静态约束：`newGraph` 校验参数名是否合法，遇到 `@cascade` 时先把分页参数保存下来留给后处理，禁用把 `uid` 当作属性名，并检查函数名是否合法。复制完成后，SubGraph 持有源函数、源 UID 列表、过滤子树与子节点，成为规划与执行的最小单元。

执行入口 `ProcessGraph` 按节点形态分派：根节点且源函数为 `uid` 时，直接把变量填充的 UID 列表作为结果，并按 `AfterUID` 做二分定位；属性为空的节点表示这是一棵纯过滤子树，用源 UID 的浅拷贝避免并发竞争；普通属性节点则调用 `createTaskQuery` 生成 `pb.Query`，经 `worker.ProcessTaskOverNetwork` 发给对应 group，收回 UID 矩阵、值矩阵、facet 矩阵与计数。遇到不存在的 tablet（`ErrNonExistentTabletMessage`）时设置 `UnknownAttr` 并构造空结果，而不是把整个查询打失败。

`expandSubgraph` 与 `expandRecurse` 处理两类“运行时才知道要查什么”的场景。`expand(_all_)` 先通过 `getNodeTypes` 找到节点的类型，再从类型定义取谓词列表；开启 ACL 时还要和 `AllowedPreds` 求交，最后为每个谓词复制出独立 SubGraph，并把已有过滤器递归复制进去。`expandRecurse` 则逐层执行：先处理根，再按层调用 `ProcessGraph`，用 `reachMap` 记录 `attr|fromUID|toUID` 三元组来避免重复遍历边；到达最大深度时主动清空 facet，避免返回没有对应节点信息的悬空 facet。最短路径走另一条路：`shortest.go` 的 `priorityQueue` 按代价出队，`queueItem` 同时记录成本与跳数，只有跳数未超限才继续扩展。

## 怎么实现的

`expandSubgraph` 的关键在于“复制而非共享”：每展开出一个谓词，就新建一个 SubGraph，复制父节点的读取时间戳、参数、父变量表与全部子节点，并检测是否与已有兄弟节点重复，重复则报 “Repeated subgraph”。这样展开后的每个分支都能独立执行，也不会ACL过滤互相串改。它还把 `expand(_all_)` 与 `_reverse_`/`_forward_` 区分开，后者只设置 `ExpandAll` 标记而不改变属性名。

`ProcessGraph` 的过滤子树分支刻意使用 `SrcUIDs.Uids` 的浅拷贝：注释明确说明每个过滤器用自己的拷贝，因此并发替换 `DestUIDs` 时不会产生数据竞争。这是典型的“以复制换简单并发模型”，避免为过滤器子树引入额外的锁协议。

递归遍历的 `reachMap` 也体现了取舍：默认递归禁止环，`allowLoop` 打开时才直接统计全部边；禁用环时每条边第一次访问就写入 map，后续再遇同一条边即过滤掉。路径上限由 `maxDepth` 控制，且到上限时清空 facet 的注释说明得很直接——否则会返回“没有节点信息却带 facet”的反直觉结果。最短路径则用 `sync.Pool` 复用路径切片，用 `errStop`/`errFacet` 两个哨兵错误区分“停止搜索”与“跳过这条边”。

从 `ToSubGraph` 到 `ProcessGraph` 再到三种特殊遍历，这条链把“静态树”与“动态展开”分开：普通节点走稳定的任务下发路径，只有 expand/recurse/shortest 这些需要额外状态的机制才引入专用逻辑。

## 关键取舍

**源码事实：**

- `ProcessGraph` 对过滤子树使用 `SrcUIDs.Uids` 的浅拷贝，避免并发替换 `DestUIDs` 时竞争。
- `expandSubgraph` 为每个展开谓词创建独立 SubGraph 并递归复制过滤器，同时检测重复兄弟。
- `expandRecurse` 用 `reachMap` 记录 `attr|fromUID|toUID` 去重边，到最大深度清空 facet。
- `shortest.go` 用 `sync.Pool` 复用路径切片，并用哨兵错误区分停止与跳边。

**架构推论：**

- 复制优于共享锁：在执行节点上复制小结构，换来过滤与展开分支的天然并行安全。
- 动态展开与常规查询分离，避免让每条普通查询都背负 expand/shortest 的元数据开销。
- 递归去重用边级键而非节点级键，保留“不同属性连接同一对节点”的多重语义。

**而有一处主核明显更强：** `engine/db/` 的 B-tree 游标（`src/index/btree_cursor.c`）与堆扫描（`src/storage/heap_scan.c`）把遍历状态封装成显式 cursor，遍历与过滤分层清晰；Dgraph 的 `ProcessGraph` 把分发、过滤、分页、结果矩阵填充堆在一个大函数里，虽然分支明确，但要为某个遍历形态单独加测试时切分点不如主核干净。让 agent 写可复用遍历器时，主核的 cursor 分层更值得参照。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `query/query.go` | `ToSubGraph` | GraphQuery 到 SubGraph 的翻译 |
| `query/query.go` | `ProcessGraph` | 按节点形态分派执行 |
| `query/query.go` | `expandSubgraph` | 通配符谓词展开 |
| `query/recurse.go` | `expandRecurse` | 分层递归与边去重 |
| `query/shortest.go` | `priorityQueue` | 最短路径代价队列 |

## 参考

- [Dgraph 官方文档：查询语法与函数](https://dgraph.io/docs/dql/query-syntax/)
- [Dgraph 源码：查询规划与执行](https://github.com/dgraph-io/dgraph/blob/master/query/query.go)
- [Dgraph 官方文档：递归查询](https://dgraph.io/docs/dql/query-syntax/recurse-query/)

## 与主核 / AI 的关系

`engine/db/` 把索引访问封装在 `src/index/btree_cursor.c` 的游标里，查询层只消费游标结果；Dgraph 的 `ProcessGraph` 同时承担分派、过滤与结果矩阵组装，耦合度更高。

给 agent 的启示：

1. 把静态树构造与动态展开分开，普通查询就不会为特殊模式付出元数据代价。
2. 并发安全优先靠复制小结构实现，比到处加锁更容易验证。
3. 递归去重要明确粒度：Dgraph 用 `attr|fromUID|toUID` 保留同一对节点的多属性边。
4. 为每个特殊模式（expand/recurse/shortest）建独立测试入口，避免大函数埋没边界。
5. 对照主核 cursor：能抽出显式遍历状态时，就把“怎么走”和“走时做什么”拆开。
