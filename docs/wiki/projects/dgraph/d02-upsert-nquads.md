---
project: dgraph
feature: upsert-nquads
title: upsert 块与 N-Quads 边展开
page_type: feature
schema_version: 1
refs:
  - path: dql/parser_mutation.go
    symbols: [ParseMutation, parseUpsertBlock]
  - path: dql/mutation.go
    symbols: [TypeValFrom, ParseUid]
  - path: query/mutation.go
    symbols: [ApplyMutations, ExpandEdges]
---
## 一句话职责

解析 upsert 块中的 query/mutation/fragment 操作，把 N-Quads 值转换成带类型的 DirectedEdge，并在执行前做通配符展开与 UID 分配。

## 机制是什么

upsert 是 Dgraph 把“先查后写”放进一次请求的机制。`dql/parser_mutation.go` 的 `ParseMutation` 先运行 `lexTopLevel` 状态机并验证结果，再按首个词法项分派：若命中 `itemUpsertBlock` 就进 `parseUpsertBlock`；若是 `{` 则按普通 mutation 块解析；其余视为语法错误。 upsert 块内部允许三类操作：`query { ... }`、`mutation @if(...) { ... }` 与 `fragment ...`。`parseUpsertBlock` 强制块内必须恰好有一个 query 操作，并记录每个 mutation 的 `@if` 条件文本写入 `mu.Cond`。

N-Quads 是 Dgraph 的数据交换形态。每条 NQuad 含 subject、predicate、object（UID 或值）、namespace、lang 与 facet。`dql/mutation.go` 的 `TypeValFrom` 把 API 层 `api.Value` 转成内部 `types.Val`：bytes/int/str/bool/double/geo/bigfloat/datetime/password/vfloat32/default 各有对应 TypeID；`byteVal` 再按 `types.Marshal` 转成存储字节。`ToEdgeUsing` 用 subject/object 字符串解析 UID 或查 `newToUid` 映射得到真实 UID，UID 对象走 `CreateUidEdge`，值对象走 `CreateValueEdge`；`*` 谓词删除用 `ToDeletePredEdge`，它要求主客体都是 `*`。

执行侧 `query/mutation.go` 的 `ApplyMutations` 先把 N-Quads 展开成 `pb.DirectedEdge`，再经 `checkIfDeletingAclOperation` 做 ACL 保护检查，最后调用 `worker.MutateOverNetwork` 按谓词所属 group 分发。`ExpandEdges` 处理通配符：普通谓词直接加命名空间前缀；`*` 谓词则先取节点类型再展开成类型谓词列表，并与 `AllowedPreds` 求交。展开时会跳过反向边（`~` 前缀），因为它由索引维护而不是直接写入。

## 怎么实现的

`parseUpsertBlock` 用状态机处理操作序列：`queryFound` 防止多个 query，`condText` 保存 mutation 的 `@if(...)` 条件，fragment 收集到内部 map 供后续变量替换。解析器要求 mutation 块写在单个大括号内，块尾之后若还有非 EOF 词法项就报错，避免请求里混入多余内容。

`ParseUid` 用 `strconv.ParseUint(xid, 0, 64)` 解析 UID，0 值视为非法；无法解析的字符串被当作 XID，由 `toUid` 在 `newToUid` 映射中查找，找不到就报 “UID not found/generated for xid”。`AssignUids` 先从变更里抽取空白节点，再向 Zero 请求一段 UID（`pb.Num` 的 `Num_UID` 类型），按分配区间递增填回映射。

`ToDirectedEdges` 明确“先删后设”的顺序：遍历每个 mutation 时先处理 `Del` 再处理 `Set`，因为同一请求里删除和写入的顺序会影响结果。facet 在写入前经 `SortAndValidate` 规范化。谓词级删除（`* p *`）被拒绝，要求走 alter 接口，避免把 schema 级操作伪装成普通变更。

`ExpandEdges` 里有一段详细注释记录过 bug：galaxy 模式下目标命名空间来自边而不是请求上下文，旧代码丢弃了 `x.AttachNamespace` 的返回值，导致 `getNodeTypes` 读错命名空间。现在通过为每个边派生 `edgeCtx` 修复，并用 `nodeTypesForEdge` 变量间接调用以便测试。这说明命名空间上下文在变更路径里是一等公民。

## 关键取舍

**源码事实：**

- upsert 块强制恰好一个 query 操作，mutation 的 `@if` 条件写入 `mu.Cond`。
- `TypeValFrom` 覆盖多种值类型，vfloat32 单独走 `VFloatID`。
- `ToDirectedEdges` 明确先删后设，facet 写入前 `SortAndValidate`。
- `ExpandEdges` 为 galaxy 模式下每条边派生独立 namespace context，并留下可测试的间接调用点。

**架构推论：**

- 把查-写合并到一次请求，减少客户端往返，也把条件判断留在服务端。
- N-Quads 作为中立交换格式，使批量导入与在线 mutation 共享同一转换链。
- 命名空间从上下文显式派生，避免多租户场景下的静默串写。

**而有一处主核明显更强：** `engine/db/` 的写入路径把 WAL 记录构造与 heap 应用分开（`src/wal/`、`src/storage/heap.c`），事务边界在 `src/txn/txn.c` 显式传递；Dgraph 从 N-Quads 解析到边展开再到网络分发，跨 `dql/`、`query/`、`worker/` 三个包且用隐式上下文传递 namespace。让 agent 追踪一次写请求时，主核的分层更容易定位问题。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `dql/parser_mutation.go` | `ParseMutation` | 变更/upsert 入口分派 |
| `dql/parser_mutation.go` | `parseUpsertBlock` | query/mutation/@if 解析 |
| `dql/mutation.go` | `TypeValFrom` | API 值到内部类型值 |
| `dql/mutation.go` | `ParseUid` | UID/XID 解析 |
| `query/mutation.go` | `ApplyMutations` | 边展开、ACL 检查与网络分发 |
| `query/mutation.go` | `ExpandEdges` | 通配符与命名空间边展开 |

## 参考

- [Dgraph 官方文档：upsert 块](https://dgraph.io/docs/dql/mutations/upsert-block/)
- [Dgraph 官方文档：RDF N-Quads 格式](https://dgraph.io/docs/dql/mutations/nquads/)
- [Dgraph 源码：N-Quads 转换](https://github.com/dgraph-io/dgraph/blob/master/dql/mutation.go)

## 与主核 / AI 的关系

`engine/db/` 的写路径把 WAL 构造与 heap 应用分层，xid 显式传参；Dgraph 的变更跨解析、展开、网络分发三层，namespace 依赖上下文隐式传递。主核的显式边界更便于定位问题。

给 agent 的启示：

1. 查-写合并要保留条件文本（如 `@if`），让服务端在同一事务内裁决。
2. 中立交换格式（N-Quads）能让导入与在线写共享转换链，减少重复实现。
3. 同一请求内先删后设的顺序要写进代码注释，避免后来者误改。
4. 多租户场景要从边派生 context，别复用请求级 context；并留下可测试的间接调用点。
5. 对照主核：把 WAL 记录构造与应用分开，让“写什么”和“怎么写”各自可测。
