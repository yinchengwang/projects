---
project: vald
feature: gateway-broadcast
title: 网关广播与镜像同步
page_type: feature
schema_version: 1
refs:
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [Gateway, BroadCast, BroadCastSlice, DoMulti, NextRotateOffset, BroadCastKind, broadCastWith]
  - path: pkg/gateway/mirror/service/mirror.go
    symbols: [Mirror, registers, Connect, isSelfMirrorAddr, connectedOtherMirrorAddrs]
---
## 一句话职责

管理 agent 的 gRPC 地址集合，提供轮转子集广播与写全量校验，并用 mirror 把变更同步到其它网关。

## 机制是什么

**`Gateway` 接口把「地址从哪来」与「请求怎么打出去」分开**。实现 `gateway` 持有 `grpc.Client`（支持主客户端与只读副本客户端 `clientForKind`），`GetAgentCount`/`Addrs` 从 discoverer 更新的地址集读，`BroadCast`/`BroadCastSlice`/`DoMulti` 是三种发送形态。

**第一个独有机制是「写操作的目标快照固定」**。`BroadCast` 的注释写明：写操作开始前先 `targets = g.client.GetAddrs(fctx)` 固定目标列表——广播过程中 discoverer 可能更新地址，若某个 agent 中途移出列表却没收到写，它日后重新加入会带回本应删除的对象。代价是**主动缩容的 agent 也会被报 unreached，调用方可以重试**。读操作则用实时地址集合。

**第二个独有机制是「轮转子集与 carrier 池化」**。`NextRotateOffset(total)` 用原子rrIdx 给出 `[0,total)` 的轮转起点；`BroadCastSlice` 用 `RangeSliceConcurrent(fctx, addrs, offset, count, -1, cb)` 只打一个环形切片，遇到 read replica 客户端则退回全量 `RangeConcurrent`（read replica 的 DNS 名与 pod IP 不同）。`broadcastCarrier`/`doMultiCarrier` 从 `sync.Pool` 复用，回调里记录 `c.ran[addr]` 与 `c.ferr`。

**第三个独有机制是「写必须覆盖全部目标」**。`broadCastWith` 在 `kind == WRITE` 时检查每个目标是否真的执行了回调（agent 无健康连接或请求在发送前被拒都会缺失），补上 `codes.Unavailable` 的 `ferr` 再用 `errors.JoinMap` 汇总；读操作只关心是否有结果，不强制全覆盖。

## 怎么实现的

`broadCastWith` 从 `getBroadcastCarrier` 取复用 carrier，`RangeConcurrent`/`RangeSliceConcurrent` 并发调用每个 agent 的回调；`RangeConcurrent` 在返回前已 join 所有 worker，所以 `c.ran`/`c.ferr` 无需加锁读取。`BroadCastSlice` 用 `offset %= n` 处理负偏移，`count > n` 时截断。

`DoMulti` 把 `num` 限制到 `[0, len(addrs)]`，`limitInt == len(addrs)` 时不轮转，否则轮转起点；`RangeSliceConcurrent(..., limitInt, limitInt, ...)` 的第四参 `limitInt` 同时作为并发上限，`visitFn` 收集前 `limit` 个成功响应。

`mirror` 服务是网关间的一致性层：`Mirror` 接口含 `Start`、`Connect`、`Disconnect`、`MirrorTargets`；`registers` 把其它 mirror/gateway 地址注册进客户端，`connectedOtherMirrorAddrs` 排除自身。`isSelfMirrorAddr` 与 `isGatewayAddr` 判断地址类型，`Connect` 建立镜像连接并加入目标列表——**让一个网关收到的写能传播到其它网关的 agent 集合**。

## 关键取舍

**源码事实：** `pkg/gateway/lb/service/gateway.go`（453 行）的 `BroadCast`（第 302 行）注释原文「The agents a write has to reach are fixed before the broadcast」，代价注释「an agent removed on purpose (a scale-down) during the broadcast is reported as unreached too」。`broadCastWith`（第 244 行）在 `kind == WRITE` 时对未触及的地址写入 `codes.Unavailable`（第 283–295 行）。`NextRotateOffset`（第 329 行）用 `g.rrIdx.Add(1) - 1` 取模。

**架构推论：** 「写固定目标、读跟随拓扑」把写的一致性与读的可用性分开，**是 CAP 取舍在广播层的具体化**。

**架构推论：** 「轮转子集」让每个请求的 agent 组合不同，**长期看覆盖全部副本且常态成本更低**。

**架构推论：** 「carrier 池化」减少每次广播的分配，**与搜索聚合的 tracker 池化同一风格**。

**架构推论：** 「mirror 传播」把单网关视图扩展成集群视图，**但自地址过滤是必要的防环措施**。

**而有一处主核明显更强：「集群成员视图与写入确认要可查询」。** vald 的地址来自 discoverer 且只在代码里体现；PG 有 `pg_stat_replication`、`pg_locks`、`pg_settings.source` 可查成员与复制状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/gateway/lb/service/gateway.go` | `Gateway` / `BroadCastKind` | 广播接口与读写类型 |
| `pkg/gateway/lb/service/gateway.go` | `BroadCast` / `BroadCastSlice` | 全量与轮转子集广播 |
| `pkg/gateway/lb/service/gateway.go` | `broadCastWith` / `NextRotateOffset` | 执行回调与轮转偏移 |
| `pkg/gateway/lb/service/gateway.go` | `DoMulti` | 限量多目标请求 |
| `pkg/gateway/mirror/service/mirror.go` | `Mirror` / `registers` | 网关间镜像注册 |

## 参考

- [Vald 源码：网关广播服务](https://github.com/vdaas/vald/blob/main/pkg/gateway/lb/service/gateway.go)
- [Vald 源码：mirror 服务](https://github.com/vdaas/vald/blob/main/pkg/gateway/mirror/service/mirror.go)
- [gRPC 负载均衡文档](https://grpc.io/docs/guides/load-balancing/)
- [PostgreSQL 复制状态文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

网关广播与主核（多模态数据库内核）在「**写操作必须覆盖哪些节点、读操作可以容忍哪些缺失**」这个问题上同构——而 PG 的复制与锁视图是成熟答案。

**「写固定目标快照」在主核里有精确对应：`pg_stat_replication` 与两阶段提交的参与者列表。** 参与者一旦确定就不能因成员变化而漏写，**vald 用固定地址列表实现，PG 用复制槽与事务状态实现**。

**「轮转子集」在主核里有对照：并行扫描的块分配与 `COPY` 的批量并行。** 请求被均匀分散到不同节点，**避免热点**。

**「写必须全覆盖检查」在主核里有教科书级对应：`pg_locks` 与 `VACUUM FULL` 的排他性要求。** 少一个参与者就不能声称完成，**PG 把锁等待暴露成可查询状态**。

**「mirror 自地址过滤」在主核里有对照：`pg_settings.source` 的配置来源与 loopback 防护。** 防止自己同步回自己，**是分布式系统的基本防环纪律**。

**「carrier 池化」在主核里有对照：buffer pool 的固定页框。** 热路径对象复用，**是零分配纪律的一部分**。

**对 agent 的启示极其重要**：**agent 向多个后端/工具并发写入时必须固定参与者集合并校验全覆盖**。**vald 的 `codes.Unavailable` 补漏是现成模板**。但**「成员视图、写入确认、复制状态要可查询」**——PG 的 `pg_stat_replication` 是现成参考，vald 只做到日志与指标。

对 agent 工程最直接的价值有五条。其一，**「写固定参与者」**：成员变化不破坏一次写操作。其二，**「轮转子集」**：分散负载且长期覆盖全副本。其三，**「缺失即失败」**：写操作不能默默少打一个节点。其四，**「防环过滤」**：镜像/同步必须排除自身。其五，**「成员可查询」**：集群视图要有统一查询面。
