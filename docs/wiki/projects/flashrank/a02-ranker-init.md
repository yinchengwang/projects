---
project: flashrank
feature: ranker-init
title: Ranker 初始化与后端分派
page_type: feature
schema_version: 1
refs:
  - path: flashrank/__init__.py
    symbols: [Ranker, RerankRequest]
  - path: flashrank/Ranker.py
    symbols: [Ranker, listwise_rankers, llm_model, session]
---
## 一句话职责

同一个 `Ranker` 类按模型名分派到 GGUF 大模型后端或 ONNX cross-encoder 后端，并对外只暴露 `Ranker` 与 `RerankRequest` 两个符号。

## 机制是什么

**flashrank 的公共 API 面极小：`flashrank/__init__.py` 只有一行** `from .Ranker import Ranker, RerankRequest`。**没有 `Config` 的导出、没有子模块 re-export、没有版本变量**——用户 `from flashrank import Ranker, RerankRequest` 拿到全部能力。这跟 README 的「Getting started」示例完全对齐。

**`Ranker.__init__`（第 37–70 行）有四个参数**：`model_name`（默认 `default_model`）、`cache_dir`（默认 `default_cache_dir`）、`max_length=512`、`log_level="INFO"`。**前四个参数里没有任何类型校验**，全部直接落到属性上。初始化先做日志设置：`logging.basicConfig(level=getattr(logging, log_level.upper(), logging.INFO))`——**用 `getattr` 带默认值兜底，非法日志级别不会抛异常，而是退到 INFO**。

**然后做路径规划（第 51–55 行）**：`self.cache_dir = Path(cache_dir)`、`self.model_dir = self.cache_dir / model_name`、`model_file = model_file_map[model_name]`、`self.model_path = self.model_dir / model_file`、`self._prepare_model_dir(model_name)`。**注意 `model_file_map[model_name]` 是硬取键——传一个不在表里的模型名会直接 `KeyError`，没有友好报错**。这是「注册表即契约」的写法。

**最关键的是第 57–70 行的后端分派。**

```python
self.llm_model = None
if model_name in listwise_rankers:
    try:
        from llama_cpp import Llama
        self.llm_model = Llama(model_path=str(self.model_path),
                               n_ctx=max_length, n_threads=8)
    except ImportError:
        raise ImportError("Please install it using 'pip install flashrank[listwise]' ...")
else:
    self.session = ort.InferenceSession(str(self.model_path))
    self.tokenizer = self._get_tokenizer(max_length)
```

**`listwise_rankers` 在 `Config.py` 里只有一个元素：`{'rank_zephyr_7b_v1_full'}`**。命中就构造 `llm_model`（GGUF，走 `llama-cpp-python`），未命中就构造 `session` + `tokenizer`（ONNX，走 `onnxruntime`）。**`self.llm_model is not None` 后来就成了 `rerank` 里唯一的分支条件**——初始化时的这次判别决定了整条推理路径。

## 怎么实现的

**两个后端的状态完全不同。** ONNX 分支持有 `self.session`（`ort.InferenceSession`）与 `self.tokenizer`（`Tokenizer`）；LLM 分支持有 `self.llm_model`（`Llama`），**不创建 tokenizer，也不创建 session**。这两个分支的属性是互斥的——`rerank` 靠检查 `self.llm_model` 是否为空来判断走哪条路，而不是检查 `hasattr`。

**依赖获取是惰性的。** `from llama_cpp import Llama` 写在 `if` 分支内部而不是文件顶部。**这意味着默认安装（只装 5 个基础依赖）的用户 import flashrank 时不会因为缺 llama-cpp-python 而失败**——只有真的选了 `rank_zephyr_7b_v1_full` 才会触发导入。配合 `setup.py` 的 `extras_require={'listwise': ['llama-cpp-python==0.2.76']}`，形成「按需付费」的依赖布局。

**`n_ctx=max_length` 把分词上限直接传给 LLM。** README 里 listwise 示例写 `Ranker(model_name="rank_zephyr_7b_v1_full", max_length=1024)`，并注明「adjust max_length based on your passage length」——**因为 listwise 要把若干 passage 一次性塞进上下文，max_length 就是上下文窗口**。`n_threads=8` 是硬编码值，用户没有参数可调。

**`ImportError` 被重新包装。** 原生的「No module named llama_cpp」被替换成「Please install it using 'pip install flashrank[listwise]' to run LLM based listwise rerankers.」——**把「缺依赖」翻译成「怎么装」**，直接给出可执行命令。这是很小的代码，但对用户体验影响很大。

**`_prepare_model_dir(model_name)` 在两个分支之前调用。** 也就是说无论走哪条后端，模型文件都会先被惰性准备到 `self.model_path`。**初始化顺序是：日志 → 路径 → 下载检查 → 后端构造**，下载检查早于后端选择，保证 `Llama(...)` 或 `InferenceSession(...)` 拿到的 `model_path` 一定存在。

## 关键取舍

**源码事实：** `flashrank/__init__.py`（1 行）只有 `from .Ranker import Ranker, RerankRequest`；`Ranker.py` 的 `Ranker.__init__`（37–70 行）用 `model_file_map[model_name]` 硬取文件映射，用 `model_name in listwise_rankers` 分派：`llm_model = Llama(model_path=str(self.model_path), n_ctx=max_length, n_threads=8)` 或 `session = ort.InferenceSession(str(self.model_path))` + `_get_tokenizer(max_length)`；`listwise_rankers = {'rank_zephyr_7b_v1_full'}`（`Config.py` 第 8 行）。

**架构推论：** 「一行 `__init__.py`」把 API 面压到最小，内部重构余地大。

**架构推论：** 「集合成员判断」比继承体系便宜，但只能表达「是/不是 listwise」两种后端，加第三种要改分支。

**架构推论：** 「按需 import llama_cpp」让默认安装不背 4GB 依赖，`extras_require` 与分支导入是配套设计。

**架构推论：** 「`n_threads=8` 硬编码」牺牲了部署可调性，是「超轻量」定位下的简化。

**架构推论：** 「`model_file_map[model_name]` 硬取键」让拼错模型名直接 KeyError，注册表成了隐式契约。

**而有一处主核明显更强：** 主核的后端选择走 `TableAmRoutine` 这类函数指针表，**新增实现不需要改调用方代码**；flashrank 的分派是 `if model_name in listwise_rankers` 加两个互斥属性，**扩展性受限于 `rerank` 里的单分支**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/__init__.py` | `Ranker` | 对外导出的重排器类 |
| `flashrank/__init__.py` | `RerankRequest` | 对外导出的请求类 |
| `flashrank/Ranker.py` | `Ranker` | 初始化与后端分派主体 |
| `flashrank/Ranker.py` | `listwise_rankers` | 决定走 LLM 后端 |
| `flashrank/Ranker.py` | `llm_model` | GGUF 后端实例 |
| `flashrank/Ranker.py` | `session` | ONNX 推理会话 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [onnxruntime InferenceSession 文档](https://onnxruntime.ai/docs/get-started/with-python.html)

## 与主核 / AI 的关系

**同一类「按配置分派到不同执行后端」在主核里是 `TableAmRoutine` / `IndexAmRoutine`。** PG 用 `relam` 字段指向不同的访问方法实现，执行器不关心底层是 heap 还是 index；flashrank 的 `Ranker.__init__` 用 `model_name in listwise_rankers` 把同一个类岔到 `Llama` 或 `InferenceSession`。**差别是：PG 的分派是「接口 + 注册表」，flashrank 是「if + 两个实例字段」**。

**`__init__.py` 只导出两个符号，对应主核的 `pg_export` / 稳定 ABI。** 主核对外只暴露一组 `db_*` 稳定 API，内部实现可以自由重构；flashrank 对外只暴露 `Ranker` 与 `RerankRequest`，`Config` 里的 `model_file_map`、`hf_endpoint` 都是内部细节。**这是「小出口面」降低成本的同一招**。

**`ImportError` 提示对应主核的扩展加载失败处理。** `__init__` 里 listwise 分支 `except ImportError: raise ImportError("Please install it using 'pip install flashrank[listwise]'...")`——**把「缺依赖」翻译成「怎么装」**，这和 PG `LOAD` 扩展失败时给出 hint 的意图一致。区别在于 PG 用 elog 分级（ERROR/DETAIL/HINT），flashrank 只有一句异常文本。

**`n_ctx=max_length`、`n_threads=8` 是硬编码的运行时参数。** 主核里类似参数走 `pg_settings`（`shared_buffers`、`work_mem`），带 `source` 标注、可 `SET`、可 `EXPLAIN` 回看；flashrank 的 `n_threads=8` 写死在构造里，**用户无法在不改源码的情况下调整线程数**——这是轻量的代价。

对 agent 工程最直接的价值有五条。其一，**对外出口要小**：只导出用户真正需要的两个符号。其二，**后端分派可用一个集合驱动**：`listwise_rankers` 这种一行的判别比抽象工厂便宜得多。其三，**缺依赖要给可执行的修复提示**：把 ImportError 翻译成 pip 命令。其四，**运行时参数要暴露成配置**：硬编码线程数会限制部署调优。其五，**同一入口多后端要有统一的调用签名**：`rerank` 对两条路径返回同样的 `List[Dict]`，调用方无感。
