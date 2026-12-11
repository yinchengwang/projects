---
project: ejdb
page_type: overview
display_name: ejdb
repo: https://github.com/Softmotions/ejdb
license: MIT
language: C
stars: 1485
stars_as_of: 2026-11-29
refs:
  - path: src/ejdb2.c
    symbols: [jb_jbl_create_empty_object]
  - path: src/ejdb2_internal.h
    symbols: [iwrc]
  - path: src/ejdb2.h.in
    symbols: [iwrc]
  - path: src/jql/jql.c
    symbols: [MFCTX]
---

# ejdb

## 一句话职责

ejdb 的机制参考页：覆盖它在 6 个机制分组里的 40 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（40 篇 / 6 组）

### A 打开、文件与集合元数据

- [单文件嵌入式引擎与 ejdb_open 生命周期](a01-ejdb-open.md)
- [metadb / nrecdb 与 c. / i. 元数据键](a02-metadb-nrecdb.md)
- [集合按名创建、索引加载与 iwhmap 缓存](a03-iwhmap.md)
- [集合删除与逻辑库销毁](a04-topic04.md)
- [集合重命名与元数据指针](a05-topic05.md)
- [只读打开、文件锁与 WAL 开关](a06-w-a-l.md)

### B 文档存储与 JSON 表示

- [binn 紧凑文档与 jbl 借用视图](a07-binn-jbl.md)
- [jbl_node 树与延迟转换](a08-jbl-node.md)
- [put 的 handler 钩子与索引联动](a09-put-handler.md)
- [id_seq 自增主键与显式 id](a10-id-seq.md)
- [get 的视图所有权移交](a11-get.md)
- [patch / apply 的 JSON patch 合并](a12-patch-apply.md)
- [upsert 零命中插入与 count 聚合](a13-upsert-count.md)

### C 索引定义与键构造

- [ejdb_ensure_index 的模式位校验](a14-ejdb-ensure-index.md)
- [索引 KV 的 VNUM64 / REALNUM / COMPOUND 标志](a15-v-n-u-m64-r-e-a-l-n-u-m.md)
- [三种 ikey 构造与类型强制转换](a16-ikey.md)
- [数组多值索引与 compound 复合键](a17-compound.md)
- [唯一索引冲突与回滚补偿](a18-topic18.md)
- [索引删除与元数据清理](a19-topic19.md)

### D JQL 查询语言

- [jqp 语法树与 JQL 四段管道](a20-jqp-j-q-l.md)
- [占位符绑定与引用计数](a21-topic21.md)
- [`*` `**` 路径节点与深度遍历](a22-topic22.md)
- [表达式算子与动态类型转换](a23-topic23.md)
- [and / or / not 与 provisional 状态](a24-and-not.md)
- [apply / upsert / del 的修改段](a25-apply-upsert.md)
- [投影的 include / exclude / join 标记](a26-include-exclude.md)

### E 索引选择与扫描

- [jbi_selection 的候选收集与选择](b01-jbi-selection.md)
- [操作符权重与 IN 数组阈值](b02-topic28.md)
- [orderby 兼容与 SORTER 决策](b03-orderby-s-o-r-t-e-r.md)
- [唯一索引扫描器的 EQ / IN / 范围路径](b04-topic30.md)
- [非唯一复合键扫描与重复 id 去重](b05-topic31.md)
- [PK / 全表扫描器与 inverse](b06-inverse.md)
- [explain 日志与 COLLECTOR 标记](b07-explain-c-o-l-l-e-c-t-o-r.md)

### F 结果、锁与服务层

- [jbi_consumer 的 skip / limit / step 协议](b08-jbi-consumer-skip.md)
- [jblbuf 扩容与孤儿索引项](b09-jblbuf.md)
- [sorter 内存收集与 refs / docs](b10-sorter-refs.md)
- [溢出临时文件与映射读取](b11-topic37.md)
- [多字段排序与比较失败兜底](b12-topic38.md)
- [双层读写锁与 WAL 锁拦截器](b13-w-a-l-2.md)
- [HTTP / WebSocket 入口与在线备份](b14-h-t-t-p-web-socket.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/Softmotions/ejdb`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [ejdb 源码仓库](https://github.com/Softmotions/ejdb)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。ejdb 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
