---
project: pgroonga
page_type: overview
display_name: pgroonga
repo: https://github.com/pgroonga/pgroonga
license: NOASSERTION
language: C
stars: 763
stars_as_of: 2026-11-29
refs:
  - path: src/pgroonga.c
    symbols: [IndexInfo]
  - path: src/pgrn-wal.c
    symbols: [PGrnWALData_]
  - path: src/pgrn-jsonb.c
    symbols: [pgroonga_match_script_jsonb]
  - path: src/pgrn-options.c
    symbols: [void]
---

# pgroonga

## 一句话职责

pgroonga 的机制参考页：覆盖它在 7 个机制分组里的 42 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（42 篇 / 7 组）

### A 扩展入口与索引方法

- [pgroonga_handler 与索引访问方法注册](a01-pgroonga-handler.md)
- [索引创建：sources 表与词典的装配](a02-sources.md)
- [索引构建回调与批量插入](a03-topic03.md)
- [行写入与列值转换](a04-topic04.md)
- [策略号与操作符族映射](a05-topic05.md)
- [索引选项与词典类型](a06-topic06.md)
- [max_record_size 与记录大小更新](a07-max-record-size.md)

### B 查询语法与条件构建

- [match 操作符与 pgroonga_match_text](a08-match-pgroonga-match-text.md)
- [query 语法与 pgroonga_query_text](a09-query-pgroonga-query-text.md)
- [regexp 搜索与规范化](a10-regexp.md)
- [prefix 与 prefix_rk 搜索](a11-prefix-prefix-rk.md)
- [similar/semantic 搜索与向量列](a12-similar-semantic.md)
- [script 条件与表达式构建](a13-script.md)
- [condition 条件树与函数下推](a14-condition.md)

### C 扫描、排序与打分

- [索引扫描与 PGrnScanOpaque 生命周期](a15-p-grn-scan-opaque.md)
- [搜索条件到 Groonga 表达式的构建](a16-groonga.md)
- [排序与 range search 边界](a17-range-search.md)
- [score 收集与 pgroonga_score](a18-score-pgroonga-score.md)
- [custom scan 计划与执行](a19-custom-scan.md)
- [并行扫描与 DSM 初始化](a20-d-s-m.md)
- [sequential search 函数族](a21-sequential-search.md)

### D 分词、规范化与关键词工具

- [pgroonga_tokenize 分词器](a22-pgroonga-tokenize.md)
- [pgroonga_normalize 与 normalizer 设置](a23-pgroonga-normalize-normalizer.md)
- [query_expand 同义词扩展](a24-query-expand.md)
- [query_extract_keywords 与 keywords 表](a25-query-extract-keywords-keywords.md)
- [query_escape、command_escape 与 escape 系列](a26-query-escape-command-escape.md)
- [highlight_html、snippet_html 与 match_positions](b01-highlight-html-snippet-html.md)

### E JSONB 全文检索

- [JSONB 索引的三表结构](b02-j-s-o-n-b.md)
- [JSONB 值插入与分类型词典](b03-j-s-o-n-b-2.md)
- [JSONB 搜索条件构建](b04-j-s-o-n-b-3.md)
- [match_script_jsonb 与 JSONB 函数族](b05-match-script-jsonb-j-s-o-n-b.md)

### F WAL、crash safer 与恢复

- [WAL 写入与批量插入记录](b06-w-a-l.md)
- [WAL 自定义资源管理器与启动期 redo](b07-w-a-l-redo.md)
- [crash safer 后台 worker](b08-crash-safer.md)
- [crash safer 共享状态表与版本兼容](b09-crash-safer-2.md)
- [standby maintainer 与 wal applier](b10-standby-maintainer.md)
- [WAL SQL 函数族](b11-w-a-l-s-q-l.md)

### G 运维、诊断与权限

- [pgroonga_vacuum 与未用表清理](b12-pgroonga-vacuum.md)
- [可写性开关 pgroonga_is_writable/set_writable](b13-pgroonga-is-writable-set-writable.md)
- [行级安全 RLS 检查](b14-r-l-s.md)
- [list_broken_indexes 与 physical_table_names](b15-list-broken-indexes-physical-table-names.md)
- [alias 与 index status](b16-alias-index.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/pgroonga/pgroonga`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pgroonga 源码仓库](https://github.com/pgroonga/pgroonga)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pgroonga 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
