---
project: rabbitmq_server
page_type: overview
display_name: rabbitmq_server
repo: https://github.com/rabbitmq/rabbitmq-server
license: NOASSERTION
language: JavaScript
stars: 13986
stars_as_of: 2026-11-29
refs:
  - path: deps/rabbit/src/rabbit_channel.erl
    symbols: [init, handle_method]
  - path: deps/rabbit/src/rabbit_queue_type.erl
    symbols: [deliver]
---

# rabbitmq_server

## 一句话职责

rabbitmq_server 的机制参考页：覆盖它在 7 个机制分组里的 41 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（41 篇 / 7 组）

### A 协议入口与信道

- [连接帧读取与握手分派](a01-topic01.md)
- [AMQP 0-9-1 帧到信道的分派与状态机](a02-a-m-q-p.md)
- [AMQP 1.0 会话、链路信用与 outcome](a03-a-m-q-p-outcome.md)
- [权限缓存与主题级鉴权](a04-topic04.md)
- [消费者注册与信道跟踪](a05-topic05.md)
- [通道生命周期与 writer 背压](a06-writer.md)

### B 交换机、路由与绑定

- [exchange 声明与类型注册](a07-exchange.md)
- [topic exchange 的通配符匹配](a08-topic-exchange.md)
- [direct、fanout 与 headers 类型族](a09-direct-fanout.md)
- [binding 的 Khepri 路径与事务创建](a10-binding-khepri.md)
- [路由表投影与热路径匹配](a11-topic11.md)
- [默认 exchange 与 direct reply-to](a12-exchange-direct.md)

### C 队列类型与经典队列

- [rabbit_queue_type：行为、上下文与 action](a13-rabbit-queue-type-action.md)
- [classic queue 的声明与进程监督](a14-classic-queue.md)
- [队列 leader 定位与放置策略](a15-leader.md)
- [backing queue 契约与消息状态迁移](a16-backing-queue.md)
- [classic queue 索引 v2 与 store v2](a17-classic-queue-2.md)
- [优先级队列：每优先级一个 BQ](a18-topic18.md)

### D 复制、仲裁与流

- [quorum queue 的 Ra 状态机与副本](a19-quorum-queue.md)
- [rabbit_fifo 命令与消息生命周期](a20-rabbit-fifo.md)
- [quorum 优先级、延迟消息与 DLX](a21-quorum-d-l-x.md)
- [stream queue 的 offset、读取与预取缓冲](a22-stream-queue.md)
- [single active consumer 与消费者协调](a23-single-active.md)
- [队列成员变更与元数据修复](a24-topic24.md)

### E 确认、投递与背压

- [publisher confirm 的序列号账与合并](a25-publisher-confirm.md)
- [消费 ack、nack 与 requeue](a26-ack-nack.md)
- [rabbit_limiter：prefetch、credit 与恢复队列](b01-rabbit-limiter-prefetch.md)
- [资源告警的全簇传播与发布停止](b02-topic28.md)
- [磁盘与内存水位监控](b03-topic29.md)
- [消费者超时与连接数限制](b04-topic30.md)

### F 元数据、策略与持久化

- [Khepri 元数据树、事务与投影](b05-khepri.md)
- [vhost 生命周期与默认对象](b06-vhost.md)
- [policy 合并与参数校验](b07-policy.md)
- [definitions 导入与启动编排](b08-definitions.md)
- [feature flags 的同步与升级门槛](b09-feature-flags.md)

### G 存储、死信与运维

- [rabbit_msg_store 的文件布局与 flying 状态](b10-rabbit-msg-store-flying.md)
- [msg_store GC 与文件压缩](b11-msg-store.md)
- [死信 exchange 与循环检测](b12-exchange-2.md)
- [经典队列镜像的移除与仲裁队列迁移](b13-topic39.md)
- [指标、统计与诊断入口](b14-topic40.md)
- [启动步骤与节点监控](b15-topic41.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/rabbitmq/rabbitmq-server`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [rabbitmq_server 源码仓库](https://github.com/rabbitmq/rabbitmq-server)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。rabbitmq_server 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
