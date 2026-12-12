---
project: rag_anything
feature: r-a-g-anything
title: RAGAnything 门面与初始化锁：一个对象、一把协程锁、两条初始化路径
page_type: feature
schema_version: 2
refs:
  - path: raganything/raganything.py
    symbols: [RAGAnything, _ensure_lightrag_initialized, _initialize_lightrag, _initialization_lock, close]
  - path: raganything/config.py
    symbols: [RAGAnythingConfig, custom_prompts, entity_types]
  - path: raganything/parser.py
    symbols: [get_parser, check_installation, SUPPORTED_PARSERS]
  - path: raganything/processor.py
    symbols: [ProcessorMixin, process_document_complete]
  - path: raganything/query.py
    symbols: [QueryMixin, aquery]
  - path: raganything/batch.py
    symbols: [BatchMixin, process_folder_complete]
---

# RAGAnything 门面与初始化锁：一个对象、一把协程锁、两条初始化路径

## 先讲个场景

你要做一个文档问答服务：用户上传 PDF，服务端把它解析成文本块和图片、表格、公式，再把这些东西塞进知识图谱和向量库，最后对外提供问答。这条链路上有三个完全不同的活儿——**解析**（谁把 PDF 变成结构化内容）、**编排**（哪些块走文本通道、哪些块要调视觉模型写描述）、**存储与检索**（谁维护向量、图、文档状态）。如果让业务代码自己攒，第三件事会吃掉你八成的工期：向量库要连、图库要连、文档状态要连，还要保证它们初始化顺序正确、并发调用不会各建一套。

RAG-Anything 的分工很干脆：**存储和检索整个交给 LightRAG，本仓只做前两件事**。所以它的主类是这样一个东西——一个 `@dataclass`，构造参数里放着「模型函数」和「配置」，身上挂着三个 Mixin 提供查询、处理、批量的方法，而所有持久化状态都藏在它持有的那个 `lightrag` 字段背后。

于是初始化变成一个尴尬的时刻。`RAGAnything` 可以被构造在任何地方：模块导入时、FastAPI 的启动钩子里、一个 CLI 的 `main` 里。构造的时候没有事件循环，可 `LightRAG.initialize_storages()` 是个协程。更麻烦的是**并发**：服务刚起来，十个请求同时进来，每个都调一次「确认存储就绪」的方法。如果这十次调用各自跑一遍初始化，你就会得到十个互相覆盖的存储句柄、十次重复的 `initialize_pipeline_status`、以及若干「缓存对象建了一半」的中间态。任何一个请求在中间态里读一次 `parse_cache`，拿到的就是一个 `initialize()` 还没跑完的对象。

这一页讲的就是这个尴尬时刻怎么被处理掉：一个**只构造不初始化**的门面，一把**挂在实例上的协程锁**，和两条**入口不同、失败点也不同的初始化路径**。看懂之后你会明白三件很容易看反的事：为什么这把锁是 `asyncio.Lock` 而不是 `threading.Lock`；为什么「解析器没装」这个错误不在构造期报而在第一次使用时报；以及为什么初始化失败之后，同一个对象**还能再试一次**。

## 一句话职责

`RAGAnything` 是一个只持有引用、不持有存储的门面：构造期只做不需要 `await` 的事（读配置、取解析器实例、注册 `atexit`、建工作目录、拼提示词链），把「建 LightRAG、建两个 KV 缓存、按配置装模态处理器」全部推迟到第一次真正用到的时候，并由实例上的 `_initialization_lock` 把这段推迟的工作串行化，保证并发的调用方要么看到「全都就绪」，要么拿到一个 `{"success": False, "error": ...}` 的字典——不存在「存储建好一半」的可见窗口。

## 机制是什么

### 它解决什么

**一、把「构造」和「就绪」拆成两个时刻。** 构造器里能做的都是同步小事：`RAGAnythingConfig()` 读环境变量、`get_parser(name)` 取一个解析器对象、`os.makedirs` 建工作目录、`ChainMap` 拼提示词。凡是需要 `await` 的（连存储、连图库、初始化文档状态）一律推后。这样调用方可以在一个没有事件循环的上下文里先把对象建好、放进依赖注入容器，等真正处理文档时再让它自己完成初始化。

**二、让并发调用只付一次初始化的代价，而且不暴露中间态。** 九个内部调用点（`process_folder_complete`、`process_documents_with_rag_batch`、`process_document_complete`、`process_document_complete_lightrag_api`、`insert_content_list`、`_process_multimodal_content`、`adelete_by_doc_id`、`_execute_multimodal_query`、`_execute_vlm_query`）都会先调 `_ensure_lightrag_initialized()`。这个方法体只有两行：拿到锁，进 `_initialize_lightrag()`。锁把「第一个调用方跑到一半」和「第二个调用方进来」隔开，第二个调用方必须等第一个把 `parse_cache`、`multimodal_status_cache`、`modal_processors` 三样东西都填完，才可能看到它们。

**三、失败可以被重试，而不是把对象判死。** 解析器安装检查失败时，`_parser_installation_checked` 保持 `False`，下次调用会**重新检查**；缓存初始化抛异常时，`parse_cache` 保持 `None`（赋值发生在 `await parse_cache.initialize()` 之后），下次调用会**重新建**。这两处「先完成再赋值」的写法，是这个类能从失败里爬出来的全部原因。

### 它不解决什么

- **不做跨实例的互斥**。`_initialization_lock` 是 `field(default_factory=asyncio.Lock, init=False)`，每个 `RAGAnything` 实例一把。两个 `RAGAnything` 包同一个 `LightRAG` 对象时，它们会在各自的锁里同时调 `initialize_storages()`。这条不变量靠调用方遵守「一个 LightRAG 只配一个门面」。
- **不做进程级或线程级的互斥**。`asyncio.Lock` 只在**一个事件循环**内有效。多线程各跑一个事件循环、或多进程各建一套存储，这层完全管不到——它默认「同一份工作目录在同一时刻只被一个进程使用」，跨进程的锁在 LightRAG 的更下层。
- **不校验模型函数本身可不可用**。它只检查「传没传」：`llm_model_func` 与 `embedding_func` 为空就返回错误字典，但一个签名错误、base_url 写错、key 过期的函数会一路通过，直到真的被调用时才抛。
- **不负责关闭顺序之外的清理**。`close()` 只是把 `finalize_storages()` 塞进事件循环；文件、临时目录、解析产物的回收不在这条路径上。
- **不缓存「已初始化」这个结论**。除了解析器那个布尔标志和几个 `is None` 判断，它没有一个 `_initialized` 标志位。已初始化之后再调，走的仍是完整函数体，只是每条分支都因为「已经不为 None」而跳过。

### 上下游是谁

- **上游**：业务代码构造它。传 `config`（不传就现造一个，见 `RAGAnythingConfig` 的环境变量默认值），传三个模型函数，或者反过来直接传一个已经建好的 `lightrag` 实例。`lightrag_kwargs` 是留给自建路径的透传口。
- **下游**：`LightRAG` 提供四类存储（KV、向量、图、文档状态）与 `initialize_storages()`；`get_parser()` 提供解析器实例；`ImageModalProcessor` 等六个处理器把多模态块翻成文字描述再交给 LightRAG。
- **邻居**：`QueryMixin`、`ProcessorMixin`、`BatchMixin` 三个 Mixin 是方法的来源，它们自己**不含任何存储字段**——查询的向量、图的节点、文档状态，全在 `self.lightrag` 上。这条分工决定了「门面很薄」：一个方法之所以能跨三个文件调用，是因为状态只有一个出口。

<figure class="wiki-viz" data-viz="raganything-facade-layers" data-kind="arch-layers" data-title="门面、三个 Mixin 与 LightRAG 的依赖层：方法在 Mixin，状态在 lightrag"></figure>

## 数据结构长什么样

### dataclass 字段分成四组

`RAGAnything` 是用 `@dataclass` 声明的，字段的顺序就是 `__init__` 的签名顺序，分四组：

| 组 | 字段 | 谁来填 |
|---|---|---|
| 外部依赖 | `lightrag`、`llm_model_func`、`vision_model_func`、`embedding_func`、`asr_model_func` | 构造时传，全部可空 |
| 配置 | `config`、`lightrag_kwargs` | 构造时传；`config` 为空则现造 |
| 运行期状态 | `modal_processors`、`context_extractor`、`parse_cache`、`multimodal_status_cache`、`callback_manager` | `init=False`，初始化时填 |
| 初始化簿记 | `_parser_installation_checked`、`_initialization_lock` | `init=False`，一个布尔、一把锁 |

`init=False` 是这张表里最要紧的一列：它意味着这七个字段**不接受构造参数**，只能由类自己往里写。所以「存储就绪」这件事没有外部后门——调用方无法在构造时塞一个半成品 `parse_cache` 进来，唯一的写入点是 `_initialize_lightrag()`。

### 那把锁的真实身份

```python
_initialization_lock: asyncio.Lock = field(
    default_factory=asyncio.Lock, init=False, repr=False
)
```

三处细节值得逐个看。**`asyncio.Lock` 而不是 `threading.Lock`**：因为被保护的那段代码里全是 `await`（`initialize_storages`、`initialize_pipeline_status`、两个 KV 存储的 `initialize`），而 `threading.Lock` 一旦被某个协程持有，持有期间事件循环还在跑别的任务，其他协程一 `acquire` 就把**整个线程**堵死——那不是等待，是停止调度。`asyncio.Lock` 的 `acquire` 是协程，等待时把控制权交回事件循环，所以阻塞的是这一个调用方，不是整个进程。

**`default_factory` 而不是直接赋值**：`asyncio.Lock()` 如果写成类属性或默认值，会在类定义时求值一次，被所有实例共享。`default_factory` 保证每个实例拿到自己的锁——这正是「不跨实例互斥」那条边界的来源。

**`asyncio.Lock` 会绑定事件循环**。标准库的实现里，锁在第一次 `acquire` 时记下当时正在运行的 loop，之后从另一个 loop 再 `acquire` 会抛 `RuntimeError: ... is bound to a different event loop`。这条性质有一个非常实际的后果：用 `asyncio.run()` 跑一次、再 `asyncio.run()` 跑第二次，同一个 `RAGAnything` 对象在第二次就会炸——不是代码写错了，是锁记着上一个已经关掉的 loop。构造在循环之外是安全的（`default_factory` 只造对象、不碰 loop），**跨 `asyncio.run` 复用同一个实例是不安全的**。

### 两个 KV 缓存是 LightRAG 的存储，不是本仓的

```python
parse_cache = self.lightrag.key_string_value_json_storage_cls(
    namespace="parse_cache",
    workspace=self.lightrag.workspace,
    global_config=self.lightrag.__dict__,
    embedding_func=self.embedding_func,
)
await parse_cache.initialize()
self.parse_cache = parse_cache
```

这段是理解「门面不持有存储」的关键。`parse_cache` 的**类型**来自 `lightrag` 实例上的 `key_string_value_json_storage_cls`——用哪个后端（内存字典、JSON 文件、Redis、Postgres）由 LightRAG 的配置决定，本仓不知道也不关心。它只知道：需要一个 KV，namespace 叫 `parse_cache`，工作区跟随 `lightrag.workspace`，`global_config` 直接把 `lightrag.__dict__` 递进去，嵌入函数用当前实例的 `embedding_func`。

`multimodal_status_cache` 同构，只是 namespace 换成 `multimodal_status`。两个缓存的用途完全不同：前者存「这个文件解析过的结果」以跳过重复解析，后者存「这个文档的多模态部分处理到哪了」。它们都挂在 `RAGAnything` 上而不是 `LightRAG` 上，因为它们是**编排层**的状态，LightRAG 不该知道解析缓存这种东西。

注意赋值顺序：`await ... .initialize()` 在前，`self.parse_cache = parse_cache` 在后。中间抛异常时，`self.parse_cache` 仍是 `None`。这不是风格问题，见后面第九步。

### 一条实例级提示词链

```python
self._custom_prompts = dict(self.config.custom_prompts or {})
validate_custom_prompts(self._custom_prompts)
base_prompts = (
    prompt_templates_for_language(self.config.prompt_language)
    if self.config.prompt_language
    else PROMPTS
)
self._instance_prompts = ChainMap(self._custom_prompts, base_prompts)
```

`ChainMap` 的两层含义很直白：查一条模板时先看 `_custom_prompts`，没有再落到 `base_prompts`。`base_prompts` 这里有个分叉——`prompt_language` 为 `None` 时直接用模块级 `PROMPTS`（它是可被全局切换的对象），不为 `None` 时调 `prompt_templates_for_language()` 拿一份**私有快照**（它把英文基础模板与目标语言模板合成一个新字典）。这解释了一个容易误解的行为：**设了 `prompt_language` 的实例不会被别处的全局语言切换影响，没设的会**。

`_instance_prompts` 随后被逐个塞进处理器的同名属性（`processor._instance_prompts = self._instance_prompts`），所以实例级覆盖能一路传到视觉描述、表格描述、公式描述这些真正拼 prompt 的地方。

<figure class="wiki-viz" data-viz="raganything-init-paths" data-kind="state-diff" data-title="预置 lightrag 与自建 lightrag 两条路径：同一把锁下，检查项与失败点都不同"></figure>

## 怎么实现的

### 第一步：`__post_init__` 只做不需要 `await` 的事

dataclass 的 `__init__` 把字段按声明顺序填好（`init=False` 的字段用 `default_factory` 填，所以 `_initialization_lock` 在这里就已经存在），然后调 `__post_init__`。这个方法做的事按顺序是：

1. `config` 为空则 `RAGAnythingConfig()`——注意这一步会**读环境变量**，所以「同一个进程里两次构造可能拿到不同配置」这件事是真的，如果中间有人改了 `os.environ`。
2. `self.working_dir = self.config.working_dir`。单独抽一个字段出来，是因为后面 LightRAG 的构造参数里也要用它。
3. 如果 `lightrag` 已给：从它身上继承 `llm_model_func`、`embedding_func`（仅在本地为 `None` 时），然后调 `_configure_entity_types()` 把 `config.entity_types` 写进 `lightrag.addon_params`。
4. `self.logger = logger`——直接用 LightRAG 的 logger，本类不配置日志。
5. `self.doc_parser = get_parser(self.config.parser)`。**这一步会抛异常**：`get_parser` 对不认识的解析器名直接 `raise ValueError`。所以「解析器名字拼错」是构造期就报的错。
6. `atexit.register(self.close)`。注意它在第 5 步之后——`get_parser` 抛异常时不会注册，解释器退出时也就不会去调 `close()`。
7. `os.makedirs(self.working_dir)`（不存在时），然后打一串配置日志。
8. 拼提示词链（上一节那段）。

这八步里没有一步需要 `await`，所以整个构造过程可以在任何上下文里完成。这就是「只构造不初始化」的落地方式：**把所有异步依赖推到后面，构造期只留下一串同步的、失败即抛的准备动作**。

### 第二步：解析器名字在构造期验，装没装留到第一次 `await`

`get_parser()` 只负责**按名字造对象**：`mineru` 给 `MineruParser()`、`docling` 给 `DoclingParser()`、`paddleocr` 给 `PaddleOCRParser()`，其余名字查自定义注册表，查不到就抛。它**不检查这个解析器背后那个二进制/包装没装**——那是 `check_installation()` 的活。

两者被刻意分在两个时刻：

- **名字错** → 构造期 `ValueError`。调用方立刻知道，栈里写得很清楚。
- **没装** → 第一次 `_ensure_lightrag_initialized()` 时返回 `{"success": False, "error": ...}`。这是一个**运行时数据错误**，不是编程错误。

为什么要分开？因为「装没装」取决于运行环境，而构造可能发生在构建配置的单元测试里。把环境探测放进构造器，会让「只想检查配置对不对」的测试也被迫装 MinerU。分开之后，`check_parser_installation()` 提供了一个只读的探测入口，`verify_parser_installation_once()` 提供了一个会抛异常的强制入口，两者都不污染构造期。

### 第三步：`_ensure_lightrag_initialized` 只有两行

```python
async def _ensure_lightrag_initialized(self):
    """Ensure LightRAG instance is initialized, create if necessary"""
    async with self._initialization_lock:
        return await self._initialize_lightrag()
```

这两行是整个并发生效的地方，有三点必须看清。

**一、锁的范围是整个初始化，不是某一步。** `async with` 从进入 `_initialize_lightrag()` 一直持有到它返回，中间跨了若干个 `await`（可能要连远程向量库，几十毫秒到几十秒）。所以初始化期间其他调用方在锁上排队，这是有意的：只有这样才能保证「别人看得见的状态只有两种，全没有和全有」。

**二、它是协程锁，可重入性为零。** `asyncio.Lock` 不可重入：持有者再次 `acquire` 会永久等下去。现在安全，因为 `_initialize_lightrag` 及其调用的 `_initialize_processors`、`_create_context_extractor` 都不回手调 `_ensure_lightrag_initialized`。但这个不变量没有任何断言保护，将来谁在处理器初始化里加一句 `await self._ensure_lightrag_initialized()`，就是一个只在并发下才出现的死锁。

**三、返回的是字典，不是抛异常。** 所有失败路径都 `return {"success": False, "error": error_msg}`，连最外层的兜底 `except Exception` 也是。这带来一个统一的调用约定：九个调用点都写成 `if not init_result or not init_result.get("success"): raise RuntimeError(...)`（或者返回自己的失败结构）。好处是「初始化失败」永远是一个可以被转译的数据；代价是**调用方必须每次都检查**，忘了检查就会拿着一个 `None` 的 `parse_cache` 往下跑。

### 第四步：`_initialize_lightrag` 的四道闸门

它比外面那两行长得多，但结构是四段顺序执行的闸门，任何一段返回就结束：

1. **解析器闸门**：`_parser_installation_checked` 为 `False` 时调 `doc_parser.check_installation()`；失败就把错误文案交给 `_parser_installation_error_message()` 组装并返回。这个 helper 会优先用解析器自己的 `installation_error`（比如 MinerU 版本不支持这种具体原因），没有才用默认的「请 pip install」。
2. **预置分支闸门**：`self.lightrag is not None` 就整段走预置路径（第五步），无论这个 `lightrag` 是构造时传的，还是上一次自建失败时留下的。
3. **必需函数闸门**：两条 `is None` 检查，分别对应 `llm_model_func` 和 `embedding_func`，都是返回错误字典而不是抛。
4. **自建分支**：建 `LightRAG`、设实体类型、初始化存储、建两个缓存、装处理器（第六步）。

外层还包了一个 `try/except Exception`，兜住任何没被内层捕获的意外，转成 `"Unexpected error during LightRAG initialization: ..."`。

<figure class="wiki-viz" data-viz="raganything-init-lock" data-kind="step-machine" data-title="锁里的十步：每步只改一个字段，赋值永远发生在 await 之后"></figure>

### 第五步：预置分支先补存储，再补缓存

预置分支的写法值得逐句读，因为它是**幂等**的样板：每一件事都用「已经是好的就不做」的条件包起来。

```python
if self.llm_model_func is None and hasattr(self.lightrag, "llm_model_func"):
    self.llm_model_func = self.lightrag.llm_model_func
if self.embedding_func is None and hasattr(self.lightrag, "embedding_func"):
    self.embedding_func = self.lightrag.embedding_func
```

**继承放在最前面，因为缓存要用它。** 下面建 `parse_cache` 时传的是 `embedding_func=self.embedding_func`，如果这里没先补上，缓存就拿不到嵌入函数。

```python
if (not hasattr(self.lightrag, "_storages_status")
        or self.lightrag._storages_status.name != "INITIALIZED"):
    await self.lightrag.initialize_storages()
    await initialize_pipeline_status(workspace=self.lightrag.workspace)
```

这一段是本页最该被记住的几行。它读的是 `lightrag` 的**私有属性** `_storages_status`，并把它当成「存储是否就绪」的判据。两条判断缺一不可：`hasattr` 挡住老版本/替身对象没有这个属性的情况，`.name != "INITIALIZED"` 挡住「建了对象但没初始化」的情况。`initialize_pipeline_status` 从 `lightrag.kg.shared_storage` 里**在函数内部才 import**——这是一个刻意的延迟导入，让模块加载期不依赖那个子包一定存在。

再往下是两个缓存的 `if ... is None` 与处理器的 `if not self.modal_processors`。这四组条件连起来构成一个完整的不动点：**重复调用时，每一组都为假，函数只做几次属性访问就返回 `{"success": True}`**。这就是「没有 `_initialized` 标志位也能幂等」的实现方式——用「资源是否存在」代替「有没有初始化过」这个布尔。

### 第六步：自建分支先校验，再建实例，再逐层补

自建分支的骨架是：

1. 两个必需函数检查（`llm_model_func` 与 `embedding_func` 各一条 `is None`），失败返回错误字典。
2. `lightrag_params = {"working_dir": ..., "llm_model_func": ..., "embedding_func": ...}`。
3. `lightrag_params.update(self.lightrag_kwargs)`。**用户透传的参数在后，所以它可以覆盖前三个默认值**，包括 `working_dir`。
4. 打一行日志，把 `lightrag_params` 里**可调用的和敏感的两个键**（`llm_model_kwargs`、`vector_db_storage_cls_kwargs`）滤掉再打。这个过滤不是洁癖：`llm_model_kwargs` 里常常躺着 api_key。
5. `self.lightrag = LightRAG(**lightrag_params)`。
6. `self._configure_entity_types()`、`await self.lightrag.initialize_storages()`、`await initialize_pipeline_status(workspace=self.lightrag.workspace)`。
7. 建两个缓存（与预置分支同一段代码，复制而非抽取）。
8. `self._initialize_processors()`。
9. 返回成功。

**第 5 步与第 6 步之间是整条路径上最脆的窗口**：`self.lightrag` 已经被赋成一个真实的 `LightRAG` 对象，但它的存储还没初始化、缓存还是 `None`、处理器还是空的。如果第 6 步抛异常，内层 `except` 会返回错误字典——**而 `self.lightrag` 保持非 `None`**。下一次调用时，第 4 步的闸门看到 `self.lightrag is not None`，于是走**预置分支**，靠 `_storages_status.name != "INITIALIZED"` 重新初始化存储，然后补两个缓存和处理器。

这条「失败后自动改道」的链路是这个类最不显眼、但最救命的性质：它把「自建路径失败」和「预置路径未初始化」收敛到同一段补救代码上。也正因为如此，`_storages_status` 这个私有属性成了整个重试机制的支点——LightRAG 哪天改了这个属性名，重试就会静默地重跑一遍 `initialize_storages()`。

### 第七步：两条路径的收敛点是缓存与处理器

把两条路径并排看，会看到一个清晰的不对称：

| 项 | 预置分支 | 自建分支 |
|---|---|---|
| 模型函数 | 从 `lightrag` 继承（仅本端为 `None`） | 必须先传，否则直接失败 |
| 存储初始化 | 条件式：`_storages_status` 不是 `INITIALIZED` 才做 | 无条件做 |
| 实体类型 | 构造期若预置则已设 | 建完实例立刻设 |
| 两个缓存 | `is None` 才建 | 无条件建 |
| 处理器 | `not modal_processors` 才装 | 无条件装 |
| 失败返回文案 | `Failed to initialize pre-provided LightRAG instance` | `Failed to initialize LightRAG instance` |

**失败点的差异值得说透。** 预置分支不会因为「没传模型函数」而失败——那两个值可以从 `lightrag` 身上继承；它的 `try` 从存储初始化一直包到处理器安装，所以失败可能来自存储连不上、两个缓存的 `initialize()` 抛异常、或者处理器初始化炸。它的文案里写着 `pre-provided`，排查时应该去看那个外部传进来的 `LightRAG` 配置和它所连的后端。自建分支的失败面更宽：可能缺函数（早期返回，连 `try` 都没进）、可能 `LightRAG(...)` 构造炸、可能 `initialize_storages()` 连不上、也可能后面几步出问题；它的文案不带 `pre-provided`。

两个错误文案的差别不是措辞洁癖，是**排查方向的分岔**：看到 `pre-provided` 就去查调用方传进来的那个实例；看不到就去查 `lightrag_kwargs` 和 `working_dir`。

### 第八步：`_initialize_processors` 按配置装键

这一段是「编排层」这个词最具体的落点。它先确定三个「有效函数」：

```python
effective_llm_func = self.llm_model_func or getattr(self.lightrag, "llm_model_func", None)
effective_vision_func = self.vision_model_func or effective_llm_func
```

`vision_model_func` 为空就退化成 `llm_model_func`——这是一个「单模型也能跑」的默认值，代价是视觉描述的质量完全取决于那个文本模型的看图能力。

然后是 ASR 模式的归并：如果用户直接给了 `asr_model_func`，而 `config.asr_mode` 是空或 `local`，就把有效模式改写成 `custom`；再交给 `_resolve_asr_mode()` 复核，不在 `SUPPORTED_ASR_MODES` 里就抛 `ValueError`。这个 `raise` 是这一段里唯一**不返回错误字典**的地方——它在 `_initialize_lightrag` 的 `try` 里，会被捕成 `Failed to initialize ...`。

接着建上下文抽取器：

```python
self.context_extractor = self._create_context_extractor()
```

`_create_context_extractor()` 要求 `self.lightrag` 非空（否则抛 `ValueError`），并从 `self.lightrag.tokenizer` 取分词器。所以**处理器依赖 LightRAG 的 tokenizer**，这也是它必须排在存储初始化之后的原因。

最后按配置往 `self.modal_processors` 里塞键：`image`、`table`、`equation`、`audio`、`video`，以及**无条件**的 `generic`。音频和视频两个键有额外的依赖门控（`audio_deps_available` / `video_deps_available`），缺依赖时只打一条 warning，不塞这个键——于是那些块会落到 `generic` 上。这就是「缺可选依赖时降级而不是崩」的实现点。

收尾一句循环把 `_instance_prompts` 分发给每个处理器，然后打三行日志（处理器清单、上下文配置）。**注意这行日志会再调一次 `_create_context_config()`**，它只读 `config`，不碰 lightrag，纯开销。

### 第九步：失败之后为什么还能重试

三处「先完成、再赋值」的写法构成了可重试性：

```python
if not self.doc_parser.check_installation():
    return {"success": False, "error": error_msg}
self._parser_installation_checked = True
```

```python
await parse_cache.initialize()
self.parse_cache = parse_cache
```

```python
await multimodal_status_cache.initialize()
self.multimodal_status_cache = multimodal_status_cache
```

如果把 `_parser_installation_checked = True` 写在检查之前，第一次「没装」就会被永久记住，装完之后同一个对象也再也起不来；如果把 `self.parse_cache = parse_cache` 写在 `await ... initialize()` 之前，那么初始化失败会留下一个「存在但没就绪」的缓存对象，而下一轮的 `if self.parse_cache is None` 会为假——于是这个坏缓存被永久采用，所有读它的地方都会撞上 `storage used before initialization`。

这两条正是仓库里 `tests/test_initialization_lifecycle.py` 钉住的行为：缓存初始化失败一次之后，第二次调用必须重跑那个 namespace 的 `initialize()`（断言调用计数从 1 变 2），并且最终两个缓存都可用、处理器只装一次（`calls["processors"] == 1`）。**「失败可重试」不是注释里的承诺，是一条有测试守着的语义。**

### 第十步：自建分支半途失败会留下什么

把第六步的失败点逐个列出来，看每个失败点之后对象长什么样：

- **`LightRAG(...)` 构造本身抛**：`self.lightrag` 还是 `None`，什么都没留下。下次重跑自建分支。
- **`initialize_storages()` 抛**：`self.lightrag` 非空但未初始化，两个缓存 `None`，处理器空。下次走预置分支，靠 `_storages_status` 补救。
- **`parse_cache.initialize()` 抛**：lightrag 已就绪，`parse_cache` 仍 `None`，`multimodal_status_cache` 还 `None`（它排在后面），处理器空。下次走预置分支，跳过存储，从缓存那一步重来。
- **`multimodal_status_cache.initialize()` 抛**：`parse_cache` 已赋值，第二个缓存 `None`。下次走预置分支，只补第二个缓存。
- **`_initialize_processors()` 抛**（比如 ASR 模式非法）：前四个都就绪，只有 `modal_processors` 空。下次走预置分支，只补处理器。

**注意最后一行**：`_initialize_processors()` 在自建分支里是**无条件**调用的，而预置分支里是 `if not self.modal_processors`。所以「处理器装到一半抛异常」这件事会留下一个**部分填充**的字典——`self.modal_processors = {}` 是在函数开头就赋的，之后逐个 `if` 往里塞。抛异常时字典里可能已经有 `image`、`table` 但没有 `generic`。下一轮预置分支看到 `modal_processors` 非空，就**不会**重装。

这是本页唯一一处「重试语义不完整」的地方，也是最容易被忽略的：其余几处失败留下的痕迹都能被 `is None` 或 `_storages_status` 判出来，只有这一个会因为「字典非空」被判为已完成。真要修，得把赋值也挪到函数末尾（先攒一个局部字典再整体赋给字段），或者用一个独立的 `_processors_ready` 布尔。

### 第十一步：`close()` 的三条分支与 `atexit`

```python
loop = asyncio.get_running_loop()   # 没有运行中的 loop 就抛 RuntimeError
if loop is not None and loop.is_running():
    loop.create_task(self.finalize_storages())
else:
    if loop is not None:
        loop.close()
        asyncio.set_event_loop(None)
    asyncio.run(self.finalize_storages())
```

注释里写了三种场景：在运行中的 loop 里（比如 FastAPI 的 shutdown 钩子）、线程里没有 loop（典型的 `atexit`）、以及 loop 存在但已经关掉（`atexit` 竞态）。

**但当前实现只覆盖前两种。** `asyncio.get_running_loop()` 的语义是「返回当前线程正在运行的 loop，否则抛 `RuntimeError`」——它**永远不会**返回一个已关闭的 loop。所以 `loop` 只可能是「正在运行的」或 `None`，`else` 分支里那个 `if loop is not None: loop.close()` 在当前 Python 上是不可能进入的死代码。第三条场景被写进了注释，但代码里走不到。

真正起作用的分叉只有两条：**有运行中的 loop 就 `create_task`**（不等待，把收尾交给事件循环），**没有就 `asyncio.run`**（自己起一个、跑完、关掉）。`asyncio.run` 那条路径是 `atexit` 时刻的默认路径，也是为什么这里要包一层 `try/except Exception: pass`——解释器退出期间 `stdout`/`stderr` 可能已经关闭，任何日志调用都可能连锁抛异常。

还有一个容易被忽略的生命周期事实：`atexit.register(self.close)` 把**实例方法**注册进了进程级回调表，这等于让解释器持有一个强引用。所以 `RAGAnything` 对象在被 `atexit` 注册之后不会因为引用计数归零而被回收——它的回收时机是解释器退出时（此刻 `close` 被调用）或者 `atexit.unregister`。**「构造了这个对象」和「这个对象能被 GC」是两件事**，长驻进程里反复构造它会在 `atexit` 表里堆回调。

<figure class="wiki-viz" data-viz="raganything-close-loop" data-kind="flow-chart" data-title="close 的分叉：有运行中 loop 就 create_task，没有就 asyncio.run；注释里的第三种场景实际走不到"></figure>

### 第十二步：为什么这把锁不能是 `threading.Lock`

把这个问题摊开看：被保护的区域里有 `await`。假设用的是 `threading.Lock`：

1. 协程 A 拿到线程锁，走进 `await self.lightrag.initialize_storages()`，此时它把控制权交回事件循环。
2. 事件循环调度协程 B，B 调 `_ensure_lightrag_initialized()`，尝试 `lock.acquire()`。
3. `threading.Lock.acquire()` 是**阻塞调用**，它不让出控制权——整个线程停在这里，事件循环也跟着停。
4. 协程 A 永远等不到「`initialize_storages` 完成」这个事件被处理，因为它需要事件循环才能继续。

结果不是「B 等 A」，而是**双方永久互等**。这是把阻塞锁用在协程里的标准死法。`asyncio.Lock` 之所以对，是因为它的 `acquire()` 是协程：拿不到锁时把当前任务挂起、把控制权交回循环，A 才有机会继续跑到释放锁的那一刻。

反面也有一个坑：`asyncio.Lock` 只在单线程单循环里成立。如果有人在 `ThreadPoolExecutor` 里各跑一个 `asyncio.run` 去处理文档，两个线程各自拿到的是**不同的锁对象**（实例不同）或者同一个锁对象在**不同的 loop** 上（触发 `bound to a different event loop`）。这个类没有为多线程场景做任何安排，它的并发模型是「一个事件循环、多个任务」。

## 一次操作里数据怎么变

拿一个真实的服务启动画面走一遍：FastAPI 启动，构造一个 `RAGAnything`，随后两个请求几乎同时到达（请求甲 `process_document_complete`，请求乙 `aquery_with_multimodal`）。

起点的对象状态：`lightrag=None`、`parse_cache=None`、`multimodal_status_cache=None`、`modal_processors={}`、`_parser_installation_checked=False`、`_initialization_lock` 已存在但从未 `acquire`。

| 步 | 谁 | 动作 | 锁 | `lightrag` | `parse_cache` | `modal_processors` | 标志位 |
|---|---|---|---|---|---|---|---|
| 0 | 启动 | 构造，`__post_init__` 取解析器、注册 atexit、建目录、拼提示词 | 空闲 | `None` | `None` | `{}` | `False` |
| 1 | 甲 | 调 `_ensure_lightrag_initialized`，`acquire` 成功 | 甲持有 | `None` | `None` | `{}` | `False` |
| 2 | 甲 | 解析器检查通过 | 甲持有 | `None` | `None` | `{}` | `True` |
| 3 | 甲 | 必需函数检查通过，`LightRAG(**params)` | 甲持有 | 实例 | `None` | `{}` | `True` |
| 4 | 甲 | `initialize_storages` 挂起（连后端） | 甲持有 | 实例（未就绪） | `None` | `{}` | `True` |
| 5 | 乙 | 调 `_ensure_lightrag_initialized`，`acquire` 阻塞 | 甲持有 | 实例（未就绪） | `None` | `{}` | `True` |
| 6 | 甲 | 两个缓存 `initialize` 完成并赋值 | 甲持有 | 实例（就绪） | 对象 | `{}` | `True` |
| 7 | 甲 | `_initialize_processors` 按配置装键 | 甲持有 | 实例（就绪） | 对象 | 若干键 | `True` |
| 8 | 甲 | 返回 `{"success": True}`，释放锁 | 空闲 | 实例（就绪） | 对象 | 若干键 | `True` |
| 9 | 乙 | 醒来拿到锁，走预置分支，四组条件全为假 | 乙持有 | 实例（就绪） | 对象 | 若干键 | `True` |
| 10 | 乙 | 返回 `{"success": True}`，释放锁 | 空闲 | 未变 | 未变 | 未变 | `True` |

四点值得留意。**第 4 步到第 8 步之间，乙看得到的是一个「有 `lightrag` 但没存储」的对象**——如果它绕过锁直接读 `self.lightrag`，就会撞上未初始化的存储。锁的价值正是让「观察」这件事只能发生在第 9 步之后。**第 3 步之后 `lightrag` 字段就不再是 `None` 了**，这是「重试会改道」的物证。**第 9 步不是空转**：它真的重新跑了一遍闸门，只是四组条件全为假；每次调用都有一次完整的函数调用开销和一次锁获取，这是「用资源存在性代替初始化标志」的代价。**第 7 步是「先清空再逐个填」**，所以它对别人是原子的（字典是同一个对象，赋值不换引用），但对自己不是——填到一半抛异常，留在字段里的是部分状态（见第十步）。

### 为什么锁必须先于一切判断

如果把「`parse_cache` 已经不是 `None` 了，直接返回」这种快速路径放到锁外面，会得到一个看起来更快、实际会崩的实现：甲在第 6 步刚完成 `parse_cache.initialize()` 还没走到 `self.parse_cache = parse_cache`，乙在锁外看到 `parse_cache is None` → 决定自己也建一个 → 两个缓存对象连到同一个 namespace 上，后写的覆盖先写的。锁必须在判断之前，判断必须在锁内。

### 为什么 `_parser_installation_checked` 要放进锁里

解析器检查本身很快（一次 `importlib` 或一次 `subprocess --version`），看起来没必要占锁。但它**会写** `_parser_installation_checked`，而写在锁外意味着两个协程可能同时通过检查、同时置真、同时往下走——虽然后面还有锁，重复的 `subprocess` 调用是纯粹的浪费。更重要的是它和第 2 步的失败路径绑定：检查失败要返回错误，而返回错误必须发生在锁内，否则「有人正在初始化」和「我告诉你解析器没装」两种答案会同时出现。

### 一次查询请求的完整代价

这里有一处容易看漏的不对称：**纯文本的 `aquery` 不调 `_ensure_lightrag_initialized()`**。它里面的 `_execute_text_query` 只做一句 `if self.lightrag is None: raise ValueError(...)`，然后直接把请求交给 `self.lightrag.aquery`。也就是说，如果你只调 `aquery` 而从不处理文档，存储永远不会被初始化——报出来的错是那句「No LightRAG instance available」。

真正拿锁的是两条多模态查询：`aquery_with_multimodal` 内部的 `_execute_multimodal_query`、`aquery_vlm_enhanced` 内部的 `_execute_vlm_query`，两者第一件事都是 `await self._ensure_lightrag_initialized()`。所以**「每个查询都要过一次锁」这句话只对多模态查询成立**。代价是这些请求在锁上排一个极短的队（未争用时 `asyncio.Lock.acquire` 只做一次标志位判断，不走调度），队列长度等于并发数；如果初始化函数体哪天被加了一句 `await`，这个队就会从「微秒级」变成「毫秒级」。

## 关键取舍

### 取舍一：初始化推迟到第一次使用，而不是构造时完成

代价是**错误被发现的时间点被推后**。构造成功不代表能跑：解析器没装、`llm_model_func` 没传、后端连不上，全都要等第一次处理文档才暴露。在长驻服务里这通常表现为「启动成功、第一个请求 500」。

换成构造时初始化会怎样：构造器必须变成 `async`，调用方必须在事件循环里 `await RAGAnything.create(...)`，CLI 脚本和同步测试都得包一层 `asyncio.run`。**用「错误晚发现」换「构造器保持同步」，这个交换的代价最终落在运维上**——所以实践上应该在服务启动钩子里主动调一次 `_ensure_lightrag_initialized()`，把晚发现的错误提前。

### 取舍二：一把实例级协程锁，而不是一层全局或跨进程的锁

代价是同进程里两个门面包同一个 `LightRAG` 时（比如一个服务同时挂了「文档入库」和「管理后台」两个入口，各自 new 了一个 `RAGAnything`），`initialize_storages()` 会被调两次。`asyncio.Lock` 管不到这个，因为它按实例分配。

换成模块级单例锁会怎样：多个工作区（`workspace` 不同）的实例会被无谓地串行化，初始化一个慢后端会卡住所有其他工作区的启动。**用「一个实例一把锁」换掉「跨实例串行」，代价是把「一个 LightRAG 只配一个门面」这条约束留给调用方**，而它没有写在构造器的任何检查里。

### 取舍三：失败返回字典，而不是抛异常

代价是每个调用点都必须显式检查，忘了就是 `AttributeError: 'NoneType' object has no attribute ...`，而且报错位置离真正原因（初始化失败）很远。仓库里九个调用点有四种不同的处理方式：抛 `RuntimeError`、返回 `False` 并把文档状态标成失败、打日志后静默返回、返回一个带 `status: "failed"` 的字典。

换成抛一个专用异常会怎样：调用方可以靠 `try/except` 一处兜住，也不容易忘。但那会让「初始化失败」变成控制流异常，而它在批处理里是**可预期的常见情形**（一个目录里混了扫描件、解析器少装一个组件）。**用「必须检查返回值」换「不把预期失败做成异常」，代价是类型系统帮不上忙。**

### 取舍四：读 LightRAG 的私有属性 `_storages_status` 判断就绪

代价是**跨库耦合到一个下划线开头的字段**。LightRAG 改这个属性名，判断会退化成 `not hasattr(...)` 恒真，于是每次调用都重跑 `initialize_storages()`——功能上可能还能过，但每次请求都多一次存储初始化尝试，而且日志会被刷满。

换成在 `RAGAnything` 上自己维护一个 `_storages_ready` 布尔会怎样：不依赖外部实现细节，但会丢掉一个真实能力——**预置路径能识别「调用方传进来的 LightRAG 自己已经初始化过了」**。自己维护布尔就只能知道「我有没有初始化过它」，不知道「它是不是本来就绪」。**用「耦合一个私有属性」换「能复用外部实例的既有状态」，这是预置入口存在的意义本身。**

### 取舍五：`atexit` 注册实例方法

代价是对象被进程级回调表强引用，无法提前回收，长驻进程里反复构造会在表里堆积。换成 `weakref` 回调会怎样：对象可以被正常回收，但 `close()` 就不保证在解释器退出时被调用（对象可能早就没了），收尾逻辑（`finalize_storages` 要刷缓存）会静默丢失。**用「生命周期被延长到进程结束」换「退出时一定有人收尾」**，对一个持有存储连接的门面来说，这个方向是对的。

## 边界与常见误解

**误解一：以为 `_initialization_lock` 是 `threading.Lock`，或者以为它保护的是线程安全。** 它是 `field(default_factory=asyncio.Lock, init=False, repr=False)`，一把协程锁，每个实例一把，只在**单个事件循环内**生效。它保证的是「并发任务不会看到半初始化的存储」，不保证多线程安全。多线程各跑一个 `asyncio.run` 时，同一个对象会在第二次触发 `bound to a different event loop`——这是标准库 `asyncio.Lock` 的循环绑定行为，不是本仓的 bug。

**误解二：以为构造 `RAGAnything` 就等于连上了存储。** 构造期只做同步准备：读配置、`get_parser`、注册 `atexit`、建工作目录、拼提示词链。`lightrag` 字段在构造完成后仍然是 `None`（除非你传了一个）。任何「构造完就查 `rag.parse_cache`」的代码都会拿到 `None`。

**误解三：以为解析器名字错和解析器没装是同一个错误。** 名字错是构造期 `ValueError`（`get_parser` 抛的），因为它在 `__post_init__` 里；没装是第一次 `_ensure_lightrag_initialized()` 返回的 `{"success": False}`，因为 `check_installation()` 由 `_initialize_lightrag` 调。两者的排查方向完全不同：前者改配置字符串，后者装依赖。另外有两个**只读/强制**入口也能摸到同一个探测：`check_parser_installation()` 返回布尔而不改标志位，`verify_parser_installation_once()` 失败时抛 `RuntimeError`——三个口子对同一个事实给出三种失败形态，别把它们混成一套错误处理。

**误解四：以为初始化失败一次，这个对象就废了。** 大多数失败点都可以重试，靠的是「先完成再赋值」（`_parser_installation_checked` 在检查之后置真、两个缓存在 `initialize()` 之后才赋给字段）。**但有一处例外**：`_initialize_processors()` 在自建分支里是无条件调用，`self.modal_processors = {}` 在函数开头清空后逐个填；如果填到一半抛异常，字典非空，下一轮预置分支的 `if not self.modal_processors` 就为假，不会重装。这是唯一一个「部分状态被判为完成」的地方。

**误解五：以为「预置 lightrag」和「自建 lightrag」走同一段代码。** 两条路径是两段并列的代码，共用两个缓存的构造方式（复制而非抽取），但检查项、失败文案、初始化顺序都不同。最实际的差别在失败文案：带 `pre-provided` 的错误来自外部传进来的实例，不带的是本仓自建时炸的。

**误解六：以为 `lightrag_kwargs` 只能补充参数。** `lightrag_params` 先装三个默认值，再 `update(self.lightrag_kwargs)`，所以透传的参数**覆盖**默认值——包括 `working_dir`、`llm_model_func`、`embedding_func`。写 `RAGAnything(..., lightrag_kwargs={"working_dir": "/tmp/x"})` 会让存储落到 `/tmp/x`，而 `self.working_dir` 仍然是 `config.working_dir`。两个路径就此分叉，`atexit` 收尾时用的是 `lightrag` 里那个。

**误解七：以为 `close()` 里的三条分支都活着。** `asyncio.get_running_loop()` 只返回**正在运行**的 loop，否则抛 `RuntimeError`，所以 `loop` 只可能非空（运行中）或 `None`。`else` 分支里那句 `if loop is not None: loop.close()` 走不到，注释里描述的「loop 存在但已关闭」那个竞态在当前实现下不会进入这段代码。真正生效的只有「`create_task`」和「`asyncio.run`」两条。

**误解八：以为 `prompt_language` 只影响新建的处理器。** `_instance_prompts` 是一个 `ChainMap(self._custom_prompts, base_prompts)`，`base_prompts` 在 `prompt_language` 为 `None` 时是模块级 `PROMPTS` 对象本身（**引用**，会被全局切换影响），非 `None` 时是 `prompt_templates_for_language()` 返回的**新字典快照**（不受影响）。所以两个实例的行为可能不同，取决于构造时 `prompt_language` 传没传。

**误解九：以为 `update_prompts()` 会重建提示词链。** 它只做 `self._custom_prompts.update(custom_prompts)`——而 `ChainMap` 的第一层就是这个字典对象本身，所以改动立刻生效，不需要重建。但已经在跑的处理器拿到的是同一个 `_instance_prompts` 引用，所以它们也立刻看到新模板；这一点是「实例级覆盖会影响在途请求」，不是「只影响之后新建的」。

**误解十：以为 `modal_processors` 里一定有 `generic`。** 正常装完一定有（无条件创建），但如果 `_initialize_processors()` 在创建 `generic` 之前抛了异常（比如 ASR 模式非法、或 `context_extractor` 建失败），字典里可能只有前面几个键。读这份字典的代码不能假设 `"generic" in modal_processors`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `raganything/raganything.py` | `RAGAnything` | dataclass 门面：四组字段、三个 Mixin、`__post_init__` 的同步准备 |
| `raganything/raganything.py` | `_initialization_lock` | 实例级 `asyncio.Lock`，整个初始化期间持有 |
| `raganything/raganything.py` | `_ensure_lightrag_initialized` | 两行：拿锁、进 `_initialize_lightrag` |
| `raganything/raganything.py` | `_initialize_lightrag` | 四道闸门、两条路径、六处失败返回 |
| `raganything/raganything.py` | `close` | `create_task` / `asyncio.run` 两条分支与兜底 `except` |
| `raganything/config.py` | `RAGAnythingConfig` | 每个字段的 `default_factory` 在实例化时读环境变量 |
| `raganything/config.py` | `custom_prompts` | 实例级提示词覆盖的第一层，不进环境变量 |
| `raganything/config.py` | `entity_types` | 写进 `lightrag.addon_params`，默认 `None` |
| `raganything/parser.py` | `get_parser` | 构造期按名字造解析器，未知名字抛 `ValueError` |
| `raganything/parser.py` | `check_installation` | 第一次 `await` 时才调的安装探测 |
| `raganything/parser.py` | `SUPPORTED_PARSERS` | `mineru` / `docling` / `paddleocr` 三个内置名字 |
| `raganything/processor.py` | `ProcessorMixin` | 处理方法的来源，自身不含存储字段 |
| `raganything/processor.py` | `process_document_complete` | 调用初始化并把失败落到 `doc_status` |
| `raganything/query.py` | `QueryMixin` | 查询方法来源；纯文本查询只查 `lightrag` 非空，不拿锁 |
| `raganything/query.py` | `aquery` | 文本查询入口：`lightrag` 为空直接 `ValueError`，不走初始化闸门 |
| `raganything/query.py` | `aquery_with_multimodal` | 多模态查询入口，内部 `_execute_multimodal_query` 先拿锁 |
| `raganything/batch.py` | `BatchMixin` | 批量方法来源，`_ensure_lightrag_initialized` 在这里只有占位声明 |
| `raganything/batch.py` | `process_folder_complete` | 批量入口，初始化失败直接抛 `RuntimeError` |

## 参考

- [RAG-Anything 官方仓库](https://github.com/HKUDS/RAG-Anything)：本文所有符号的出处，`raganything/` 下六个模块覆盖了门面、配置、解析器与三个 Mixin。
- [LightRAG 官方仓库](https://github.com/HKUDS/LightRAG)：`LightRAG`、`initialize_storages`、`initialize_pipeline_status`、`key_string_value_json_storage_cls` 的真实定义处，门面持有的全部存储都在这里。
- [Python asyncio 同步原语文档](https://docs.python.org/3/library/asyncio-sync.html)：`asyncio.Lock` 的语义与「绑定事件循环」的说明，是第三步与第十二步的依据。
- [Python dataclasses 文档](https://docs.python.org/3/library/dataclasses.html)：`field(default_factory=...)`、`init=False`、`__post_init__` 的求值时机，解释了锁为何按实例分配。
- [MinerU 官方仓库](https://github.com/opendatalab/MinerU)：默认解析器背后的执行引擎，`check_installation()` 与 `installation_error` 的判定对象。

## 与主核 / AI 的关系

主核（`engine/db/`）没有这个概念——它的初始化是「打开文件 + 回放日志」，同步、单线程、失败即 `db_open` 返回错误码。对照这一页，五条工程启示：

1. **把「构造」和「就绪」分开，是一个可测试性决策，不是风格。** 这里构造期不需要事件循环，所以「配置对不对」可以在纯同步测试里验；「后端连不连得上」留给集成测试。给 agent 设计带外部依赖的组件时，先问一句「构造能不能不 `await`」，答案往往决定了下游所有测试的形态。
2. **锁的范围要盖住「状态可见性」的边界，而不是「关键的那一行」。** `_ensure_lightrag_initialized` 把整段初始化包进锁，代价是初始化期间排队，换来的是「别人只能看到全无或全有」。如果只锁赋值那一行，中间态就会漏出去。
3. **重试的可行性由「先完成、再赋值」保证。** 三处赋值顺序不是随手写的，它决定了失败之后对象能不能自己爬起来。AI 生成这类代码时最常犯的错，就是把标志位写在动作之前——那会让一次瞬时失败变成永久失败。
4. **「条件式补救」比「一次成功」更难写，也更有价值。** 预置分支里四组 `is None` / `not modal_processors` 构成一个不动点，让「自建失败后改道预置」这条链路成立。代价是有一处（处理器字典）在部分填充时会被误判为完成——**用「资源是否存在」代替「初始化标志」，就要接受「存在但不完整」这种状态**。
5. **跨库读私有字段是一笔要记账的债。** `_storages_status.name != "INITIALIZED"` 让门面能识别外部实例的就绪状态，但它把两个库的版本绑在了一起。写这类代码时应该在同一个位置留一条注释，说明「这个字段没了会怎样」，否则下一次升级时没人知道该改哪里。
