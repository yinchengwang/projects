---
project: rag_anything
page_type: overview
display_name: rag_anything
repo: https://github.com/HKUDS/RAG-Anything
license: MIT
language: Python
stars: 24907
stars_as_of: 2026-11-29
refs:
  - path: raganything/raganything.py
    symbols: [RAGAnything]
  - path: raganything/config.py
    symbols: [RAGAnythingConfig]
  - path: raganything/parser.py
    symbols: [MineruExecutionError]
  - path: raganything/parse_options.py
    symbols: [relevant_parser_kwargs]
---

# rag_anything

## 一句话职责

rag_anything 的机制参考页：覆盖它在 8 个机制分组里的 32 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（32 篇 / 8 组）

### A 入口、配置与提示词

- [RAGAnything 门面与初始化锁](a01-r-a-g-anything.md)
- [RAGAnythingConfig 与环境变量默认值](a02-r-a-g-anything-config.md)
- [模态处理器注册与可选依赖门控](a03-topic03.md)
- [提示词语言切换与实例级覆盖](a04-topic04.md)

### B 解析与格式路由

- [解析器注册表与 Bring-Your-Own-Parser](a05-bring-your.md)
- [扩展名路由、URL 下载与媒体直通](a06-u-r-l.md)
- [MinerU 命令执行、版本诊断与临时目录](a07-miner-u.md)
- [content_list_v2 页分组适配](a08-content-list-v2.md)

### C 内容规整与块切分

- [文本/多模态分离与页面区间映射](a09-topic09.md)
- [续表合并与表格正文规范化](a10-topic10.md)
- [OMML 公式抽取与 LaTeX 转换](a11-o-m-m-l-la-te-x.md)
- [token 预算截断与完整行保留](a12-token.md)

### D 摄取主链与状态

- [process_document_complete 的四阶段编排](a13-process-document-complete.md)
- [解析缓存指纹与失效判定](a14-topic14.md)
- [doc_status 状态同步与文本处理等待](a15-doc-status.md)
- [多模态批处理与逐个回退](a16-topic16.md)
- [文本插入与 track_id 追踪](a17-track-id.md)

### E 模态描述生成

- [ContextExtractor 上下文窗口](a18-context-extractor.md)
- [描述 JSON 的鲁棒解析与降级](a19-j-s-o-n.md)
- [图像模态描述与 base64 编码](a20-base64.md)
- [音频多 ASR 模式与分段合并](a21-a-s-r.md)
- [视频场景检测、双通道对齐与窗口规划](a22-topic22.md)

### F 图、归属与删除

- [模态 chunk_id 与实体落库](a23-chunk-id.md)
- [图合并的文档索引回补](a24-topic24.md)
- [级联删除与 legacy caption 恢复](a25-legacy-caption.md)

### G 查询

- [aquery 模式、回调与多模态上下文](a26-aquery.md)
- [VLM 增强查询的图片替换](b01-v-l-m.md)
- [多模态查询内容增强与引用抽取](b02-topic28.md)

### H 工程护栏与产物

- [批量解析的增量清单与原子写](b03-topic29.md)
- [回调事件与指标汇总](b04-topic30.md)
- [重试与熔断的状态机](b05-topic31.md)
- [Markdown 转 PDF 后端选择](b06-markdown-p-d-f.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/HKUDS/RAG-Anything`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [rag_anything 源码仓库](https://github.com/HKUDS/RAG-Anything)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。rag_anything 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
