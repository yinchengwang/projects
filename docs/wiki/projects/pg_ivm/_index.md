---
project: pg_ivm
page_type: overview
display_name: pg_ivm
repo: https://github.com/sraoss/pg_ivm
license: NOASSERTION
language: C
stars: 1515
stars_as_of: 2026-11-29
refs:
  - path: pg_ivm.c
    symbols: [_PG_init]
  - path: createas.c
    symbols: [makeIvmAggColumn]
  - path: matview.c
    symbols: [ivm_visible_in_prestate]
  - path: subselect.c
    symbols: [inline_cte]
---

# pg_ivm

## 一句话职责

pg_ivm 的机制参考页：覆盖它在 6 个机制分组里的 30 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（30 篇 / 6 组）

### A 创建、定义与目录

- [create_immv 从 SQL 文本到 IMMV 的两阶段创建](a01-create-immv-s-q-l.md)
- [视图定义的限制检查在解析期拦下不支持的形态](a02-topic02.md)
- [rewriteQueryForIMMV 给隐藏列腾出目标列位置](a03-rewrite-query-for-i-m-m-v.md)
- [pg_ivm_immv 目录：IMMV 的注册、查询与摘除](a04-pg-ivm-immv-i-m-m-v.md)
- [StoreImmvQuery 与 restore 路径的注册时机](a05-store-immv-query-restore.md)

### B 触发器与变更捕获

- [在每张基表上成对安装前后维护触发器](a06-topic06.md)
- [转换表经 tuplestore_copy 落到 TopTransactionContext](a07-tuplestore-copy-top-transaction-context.md)
- [IVM_immediate_before：快照与锁在改表前就位](a08-i-v-m-immediate-before.md)
- [after 触发器配对计数与最后一次才推进维护](a09-after.md)
- [IVM_prevent_immv_change 挡住对 IMMV 的直接写入](a10-i-v-m-prevent-immv-change-i-m-m-v.md)

### C delta 计算

- [get_prestate_rte 把基表 RTE 重写成前态子查询](a11-get-prestate-rte-r-t-e.md)
- [register_delta_ENRs 把转换表挂进查询环境](a12-register-delta--e-n-rs.md)
- [calc_delta 用后态减前态算出视图增量](a13-calc-delta.md)
- [ivm_visible_in_prestate 用语句前快照裁决可见性](a14-ivm-visible-in-prestate.md)
- [无默认等号类型在集合运算前转文本](a15-topic15.md)

### D delta 应用与记账

- [apply_delta 把 old/new 增量落到 IMMV](a16-apply-delta-old.md)
- [count/sum/avg 的增量公式与隐藏列](a17-count-sum.md)
- [min/max 删除极值后回表重算](a18-min-max.md)
- [DISTINCT 视图用 __ivm_count__ 记录多重度](a19-d-i-s-t-i-n-c-t-ivm-count.md)
- [CreateIndexOnIMMV 为增量维护挑唯一键](a20-create-index-on-i-m-m-v.md)

### E 复杂查询形态

- [聚合函数白名单只放行五种内置函数](a21-topic21.md)
- [EXISTS 子查询改写成 LATERAL 加 HAVING](a22-e-x-i-s-t-s-l-a-t-e-r-a-l.md)
- [外连接归一化成 Term 的 bag union](a23-term-bag.md)
- [dangling 元组在删除与插入时双向维护](a24-dangling.md)
- [CTE 在维护前被内联成子查询](a25-c-t-e.md)

### F 刷新、并发与运维

- [refresh_immv 走堆交换而不是逐行更新](a26-refresh-immv.md)
- [lastivmupdate 与快照判定并发维护冲突](b01-lastivmupdate.md)
- [事务回调与子事务清理维持 hash entry 一致](b02-hash-entry.md)
- [restore_immv 与 pg_dump/pg_upgrade 的元数据恢复](b03-restore-immv-pg-dump.md)
- [get_immv_def 与规则反解重建视图定义](b04-get-immv-def.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/sraoss/pg_ivm`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pg_ivm 源码仓库](https://github.com/sraoss/pg_ivm)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pg_ivm 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
