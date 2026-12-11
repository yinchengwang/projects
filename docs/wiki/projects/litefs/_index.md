---
project: litefs
page_type: overview
display_name: litefs
repo: https://github.com/superfly/litefs
license: Apache-2.0
language: Go
stars: 4925
stars_as_of: 2026-11-29
refs:
  - path: db.go
    symbols: [NewDB]
  - path: store.go
    symbols: [NewStore]
  - path: litefs.go
    symbols: [init]
  - path: client.go
    symbols: [ReadStreamFrame]
---

# litefs

## 一句话职责

litefs 的机制参考页：覆盖它在 6 个机制分组里的 28 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（28 篇 / 6 组）

### A FUSE 文件系统与节点路由

- [FUSE 挂载与只读保护](a01-f-u-s-e.md)
- [根节点虚拟文件路由](a02-topic02.md)
- [数据库文件节点与页对齐写](a03-topic03.md)
- [WAL 帧写入与页数据拦截](a04-w-a-l.md)
- [内核页缓存失效](a05-topic05.md)

### B SQLite 锁语义与 HALT

- [SQLite 锁字节映射](a06-s-q-lite.md)
- [RWMutex 与 GuardSet 升级降级](a07-r-w-mutex-guard-set.md)
- [写锁获取与阻塞诊断](a08-topic08.md)
- [CKPT 与隐式锁冲突防护](a09-c-k-p-t.md)
- [HALT 锁与副本远程写事务](a10-h-a-l-t.md)

### C 事务转发与 LTX 生成

- [CommitWAL：把 WAL 事务封成 LTX](a11-commit-w-a-l-w-a-l.md)
- [CommitJournal：回滚日志模式下的事务封装](a12-commit-journal.md)
- [LTX 文件原子落盘](a13-l-t-x.md)
- [ApplyLTXNoLock：应用事务并推进数据库状态](a14-apply-l-t-x-no-lock.md)
- [滚动校验和](a15-topic15.md)

### D 租约、选主与交接

- [Leaser/Lease 接口与 Consul 会话抢占](a16-leaser-lease.md)
- [租约续期、降级与故障切换](a17-topic17.md)
- [主备角色切换与 Recover](a18-recover.md)
- [集群 ID 门禁](a19-topic19.md)
- [租约交接 Handoff 与主备换位](a20-handoff.md)

### E HTTP 复制协议

- [HTTP 服务端点路由](a21-h-t-t-p.md)
- [流帧协议与读取](a22-topic22.md)
- [副本位置定位与快照回退](a23-topic23.md)
- [分块传输与 LZ4 压缩](a24-l-z4.md)

### F 副本、代理与可观测

- [副本 LTX 流处理与脑裂防护](a25-l-t-x-2.md)
- [HTTP 代理的读一致性与写重定向](a26-h-t-t-p-2.md)
- [延迟监控与可观测](b01-topic27.md)
- [长期备份流与 LTX 保留策略](b02-l-t-x-3.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/superfly/litefs`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [litefs 源码仓库](https://github.com/superfly/litefs)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。litefs 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
