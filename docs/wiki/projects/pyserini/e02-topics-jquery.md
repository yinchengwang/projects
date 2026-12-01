---
project: pyserini
feature: topics-jquery
page_type: feature
schema_version: 1
title: Topics / Qrels 读取与 Java 桥接
refs:
  - path: pyserini/search/_base.py
    symbols: [get_topics, get_qrels, get_qrels_file, JTopicReader, _download_and_cache, _parse_topics]
  - path: pyserini/pyclass.py
    symbols: [autoclass, JString, JArrayList]
---
## 一句话职责

`pyserini/search/_base.py` 从固定 commit 的远端 eval 仓定位 topics/qrels 元数据、把资源缓存到本地，再用 Java `TopicReader` 解析成 Python 字典；`pyserini/pyclass.py` 提供统一的 JNI 桥接入口。

## 机制是什么

**评测资源是「远程登记 + 本地缓存」。** `EVAL_COMMIT = '5a26fd8d1a9e8408ae9a2606e95852312f1e0062'`、`EVAL_BASE_URL = f'https://raw.githubusercontent.com/castorini/eval/{EVAL_COMMIT}/'`——**固定 commit 保证可复现**。四个元数据文件：`topics.json` / `topics-aliases.json` / `qrels.json` / `qrels-aliases.json`，另有本地别名文件 `local-topics-aliases.json` / `local-qrels-aliases.json`（作为包资源打包）。`_load_mapping()` 用 `urlopen` 读远端 JSON，`_apply_aliases(mapping, aliases)` 把别名指向 canonical 条目；`_load_qrels_mapping()` / `_load_topics_mapping()` 再叠加本地别名——**远端登记可本地补充**。

`get_topics(collection_name)` 的完整链路：查 `_get_topics_mapping()`（全局懒加载），找不到 `raise ValueError(f'Topic {collection_name} Not Found')`；取 `topic['path']`，`_download_and_cache(f'{TOPICS_BASE_URL}{topics_file}', topics_file, _get_topics_cache_path())`；最后 `JTopicReader.getTopicsWithStringIdsFromFileWithTopicReaderClass(str(target_path), topic['reader_class'])`——源码注释吐槽 "Yes, this is an insanely ridiculous method name."。`get_qrels_file()` / `get_qrels()` 走 QRELS_BASE_URL 类似路径。

**缓存落盘是原子的。** `_download_and_cache()` 若 `target_path.exists()` 直接返回；否则在 cache 目录下建 `NamedTemporaryFile(prefix=..., suffix='.tmp', delete=False)`，`urlretrieve(url, temp_path)` 后 `temp_path.replace(target_path)`，`finally: temp_path.unlink(missing_ok=True)`——**先写临时文件再 replace，避免半截文件被当缓存**。

`_parse_topics()` 把 Java Map 转成 Python dict：`for topic in topics.keySet().toArray()`，若 `topic.isdigit()` 则 `topic_key = int(topic)` 否则保留字符串；内层遍历每个 key 取 `topics.get(topic).get(key)`。这样数字 topic id 变 int、非数字（如 TREC-Covid 的非数值 id）保持字符串。**`get_qrels()` 同样对 qid 与 docid 做 isdigit 判断，数字转 int**。

## 怎么实现的

`pyserini/pyclass.py` 是 Java 桥接的根：先 `from ._jvm import configure_classpath, is_jvm_already_running_error, suppress_jvm_startup_stderr`，再从环境变量 `ANSERINI_CLASSPATH` 或包内 `resources/jars/` 找 jar，调 `configure_classpath(anserini_root)`；若 JVM 已启动导致异常且不是 `is_jvm_already_running_error(e)` 就重抛。随后 `with suppress_jvm_startup_stderr(): from jnius import autoclass`，定义 `JString` / `JFloat` / `JInt` / `JPath` / `JPaths` / `JList` / `JArrayList` / `JHashMap` 并从 `__all__` 导出。**下游模块一律 `from pyserini.pyclass import autoclass`，不直接 import jnius**——注释写 "Module for hiding Python-Java calls via Pyjnius"。

`get_bright_excluded_ids(index_path)` 是特例：BRIGHT 数据集的 aops/leetcode/theoremqa-questions 子集按 query 排除特定 docid，用 `datasets.load_dataset` 从 Hugging Face 取映射，注释提醒 "Call this once before the search loop to avoid rate limits."——**这是远端资源读取的另一条路径**。

## 关键取舍

**源码事实：** `pyserini/search/_base.py`（273 行）`EVAL_COMMIT = '5a26fd8d1a9e8408ae9a2606e95852312f1e0062'`、`EVAL_BASE_URL = f'https://raw.githubusercontent.com/castorini/eval/{EVAL_COMMIT}/'`；`_download_and_cache()` —— `temp_path.replace(target_path)` 与 `temp_path.unlink(missing_ok=True)`；`get_topics()` 注释 —— "Yes, this is an insanely ridiculous method name."。`pyserini/pyclass.py` docstring —— "Module for hiding Python-Java calls via Pyjnius"，`JHashMap = autoclass('java.util.HashMap')`。

**架构推论：** 其一，固定 commit 的 eval 仓让「同一 topics/qrels 名字永远指向同一内容」，是可复现研究的基石。其二，临时文件 replace 的缓存写法是教科书式的原子落盘。其三，把 JNI 细节收进 `pyclass` 一个模块，让上层只认 `autoclass` 和 J* 别名——**桥接层是深模块**。

**而有一处主核明显更强：** 主核的 catalog 本身就在库内，`pg_settings.source` 能区分默认值/配置文件/会话设置；`get_topics()` 的映射来自远端 JSON + 本地别名两层叠加，但**运行时无法查询「这个 topic 名最终解析到哪个文件版本」**——元数据来源不可回读。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pyserini/search/_base.py` | `get_topics` | topics 定位、缓存、Java 解析 |
| `pyserini/search/_base.py` | `get_qrels_file` / `get_qrels` | qrels 定位与读取 |
| `pyserini/search/_base.py` | `JTopicReader` | Java TopicReader 别名 |
| `pyserini/search/_base.py` | `_download_and_cache` | 原子落盘缓存 |
| `pyserini/search/_base.py` | `_parse_topics` | Java Map → Python dict |
| `pyserini/pyclass.py` | `autoclass` | JNI 桥接统一入口 |

## 参考

- [Pyserini 源码：search/_base.py](https://github.com/castorini/pyserini/blob/main/pyserini/search/_base.py)
- [castorini/eval 数据仓库](https://github.com/castorini/eval)
- [Pyjnius 文档](https://pyjnius.readthedocs.io/)

## 与主核 / AI 的关系

**其一，固定 commit 即快照。** `EVAL_COMMIT` 把远端资源钉到一个不可变版本，对应主核 catalog 中的版本化元数据——**评测资源要能按版本复现**。

**其二，原子落盘对应 WAL。** `temp_path.replace(target_path)` 保证缓存不出现半截文件，与主核 WAL 的原子提交同构——**缓存写入不能留下不完整状态**。

**其三，别名解析要可查。** topics/qrels 两层别名映射最终指向 canonical 文件，但运行时没有像 `pg_settings.source` 的来源视图——**ID 解析链要能查询**。

**其四，桥接层是深模块。** `pyclass` 把 jnius/JVM 启动细节收在一处，对应主核 L3 `query/spi` 层隔离外部模态——**外部运行时依赖要单点封装**。

**给 agent 的五条启示**：1）**资源地址钉版本**——URL 带 commit，别用 latest；2）**缓存写临时文件再 replace**——避免读到半截资源；3）**别名解析要留痕**——记录别名→canonical→文件路径；4）**JNI/JVM 细节单点封装**——上层只用一个 `autoclass`；5）**特例数据要显式隔离**——BRIGHT 的排除表单独加载并提醒调用时机。
