---
project: rag_anything
feature: r-a-g-anything-config
title: RAGAnythingConfig 与环境变量默认值：三十七个字段，一种取值顺序
page_type: feature
schema_version: 2
refs:
  - path: raganything/config.py
    symbols: [RAGAnythingConfig, __post_init__, mineru_parse_method]
  - path: raganything/raganything.py
    symbols: [RAGAnything, get_config_info, _create_context_config, _initialize_processors]
  - path: raganything/modalprocessors.py
    symbols: [ContextConfig, ContextExtractor, _truncate_context]
  - path: raganything/processor.py
    symbols: [process_document_complete, _process_multimodal_content_batch_type_aware]
  - path: raganything/parse_options.py
    symbols: [relevant_parser_kwargs, PARSER_CACHE_KWARGS]
  - path: raganything/batch.py
    symbols: [process_folder_complete, max_concurrent_files]
---

# RAGAnythingConfig 与环境变量默认值：三十七个字段，一种取值顺序

## 先讲个场景

你接手一个已经跑起来的文档问答服务，第一件事通常不是读代码，而是找到「它到底把东西存哪儿了」。`working_dir` 是 `./rag_storage` 还是 `/data/rag`？`parser` 用的是 `mineru` 还是 `docling`？图片到底处理没处理？这三个问题的答案可能分别来自三个地方：代码里的默认值、部署时写进 `docker-compose.yml` 的环境变量、以及某个同事在启动脚本里 `export` 的一行。

RAG-Anything 面对的就是这个局面。它的配置类 `RAGAnythingConfig` 有**三十七个字段**，从工作目录、解析器名字、五个模态开关，一直到上下文窗口、ASR 口令、批量并发数和图谱抽取模式。其中**三十五个字段**的默认值不是常量，而是一句 `field(default_factory=lambda: get_env_value("ENV_KEY", 常量, 类型))`。这句话的含义是：**默认值在实例化的那一刻才被计算**，计算方式是「先看环境变量，没有再退回常量」。

这个设计带来一串很容易看反的后果。你在模块导入时导出一遍环境变量、之后再 `export` 一次，两个 `RAGAnythingConfig` 会拿到不同的解析器；你在 `.env` 里写了一行 `ENABLE_IMAGE_PROCESSING=`（等号后面空着，`docker-compose` 里非常常见的写法），图片处理会被**关掉**，而默认值本来是开的；你把 `SUPPORTED_FILE_EXTENSIONS` 写成 JSON 数组的样式，会得到一个以 `["pdf"` 开头的畸形扩展名，因为它走的是逗号切分而不是 JSON 解析；而 `PARSER=nonsense` 这种明显的错别字，配置对象本身**不会报错**，它会安安静静地存下这个字符串，直到被塞进 `RAGAnything` 的构造器，才由解析器工厂抛出来。

这一页只讲配置这一层：字段怎么分组、默认值从哪来、取值顺序是什么、每一个默认值最终落到哪个使用点、以及哪些错误会在这里被放过。上一页讲的初始化锁不在本页范围内——配置是同步的、纯数据的，它连一个 `await` 都没有。

## 一句话职责

`RAGAnythingConfig` 是一个「只会取值、不会校验」的纯数据容器：它用 dataclass 声明三十七个字段，用 `default_factory` 把其中三十五个绑到「环境变量优先、常量兜底」的取值函数上，在实例化瞬间把当前进程环境快照进字段，然后把「这个值合不合法、该不该用」的判断全部推给下游的使用点——于是配置对象永远构造成功，错误永远在别处出现。

## 机制是什么

### 它解决什么

**一、把「默认值」从代码常量变成运行期快照。** 如果写成 `working_dir: str = "./rag_storage"`，那么这个默认值在类定义时就固定了，环境变量要么在构造之后被手工覆盖，要么根本没机会参与。写成 `default_factory` 之后，`RAGAnythingConfig()` 的每一次调用都会重新跑一遍取值函数，于是同一进程里先构造的实例和后构造的实例可以拿到不同配置。仓库里 `tests/test_config_environment.py` 把这个行为钉死成契约：先设 `MAX_CONCURRENT_FILES=2` 构造一个，再改成 `3` 构造第二个，两个实例分别是 2 和 3；显式传 `max_concurrent_files=7` 的第三个实例是 7。

**二、让「部署参数」和「代码」解耦，而不引入配置文件格式。** 没有 YAML、没有 TOML、没有 ini，只有环境变量。好处是容器编排、CI、`.env` 三处都能直接注入；代价是**没有类型系统保护**——环境变量永远是字符串，必须靠 `get_env_value` 的第三个参数做转换，而转换失败时的行为是「打一条 warning 然后退回默认值」，不是抛异常。

**三、把「哪些开关需要显式打开」用默认值编码成约定。** 五个模态开关的默认值不是齐平的：图片、表格、公式默认 `True`，音频、视频默认 `False`。这不是随手写的，而是依赖重量级的差异——图片和表格只需要一个模型函数，音频要 `faster-whisper`，视频要场景检测加视频解码加 ASR 三套依赖。默认值本身就是一份「装了就能用」的声明。

### 它不解决什么

- **不做任何校验**。`parser` 写错、`asr_mode` 写错、`context_mode` 写错、`multimodal_kg_extraction_mode` 写错，配置对象一律照收。四类错误的爆发点各不相同：`parser` 在 `RAGAnything.__post_init__` 的 `get_parser()` 抛 `ValueError`；`prompt_language` 写错也在构造期抛（`prompt_templates_for_language` 查不到语言就抛）；`asr_mode` 要等到 `_initialize_processors()`；`multimodal_kg_extraction_mode` 最宽松，只在处理多模态内容时打一条 warning 然后**回退到 legacy**，不抛。
- **不读配置文件**。唯一被读的文件是 `.env`，而且读它的不是配置类，是 `raganything.py` 模块顶层的 `load_dotenv(dotenv_path=".env", override=False)`——也就是说 `.env` 在**模块导入**时就被塞进 `os.environ`，之后所有配置实例看到的都已经是合并后的环境。`override=False` 意味着真实环境变量优先于 `.env`。
- **不缓存整个进程的环境快照**。它缓存的是「实例化那一瞬间的环境」。之后改 `os.environ` 对已存在的实例无效——字段里存的是值，不是取值器。
- **不回溯来源**。实例上没有任何字段记录「我这个值是环境变量给的还是默认值给的」。想知道某个值从哪来，只能去读那个字段对应的环境变量名，或者反过来查 `get_config_info()` 的输出——而它只覆盖部分字段（后面有专节）。
- **不处理跨进程一致性**。两个进程用同一个 `WORKING_DIR` 但不同的 `PARSER`，配置层完全不知道，也不打算知道。

### 上下游是谁

- **上游**：`os.environ`（含 `.env` 合并结果）和构造参数。两者相遇的地方是 dataclass 生成的 `__init__`：显式传了参数就不进 `default_factory`，没传才去读环境。
- **下游**：`RAGAnything.__post_init__`（取 `working_dir`、`parser`、`prompt_language`、`custom_prompts`、`entity_types`）；`_initialize_processors()`（五个模态开关、ASR 五件套、两个 token 预算）；`_create_context_config()`（上下文七件套）；`processor` 与 `batch` 里的解析默认值与并发数；`processor_cache` 里的缓存键材料。
- **邻居**：取值函数 `get_env_value` 与 `parse_bool_setting` 都不在 rag-anything 里，而在 LightRAG 的 `lightrag.utils`。这是本仓唯一一处「配置语义依赖上游库」的地方——布尔值的合法拼写表、list 的 JSON 解析、非有限浮点数的拒绝，全都在那边定义。RAG-Anything 只是调用方。

<figure class="wiki-viz" data-viz="raganything-config-fields" data-kind="struct-layout" data-title="三十七个字段的七组排布：三十五个走 default_factory，两个是裸 field"></figure>

## 数据结构长什么样

### 三十七个字段分成七组

`RAGAnythingConfig` 是 `@dataclass`，字段按声明顺序分成七组，源码里用注释分隔：

| 组 | 字段数 | 代表字段 | 环境变量前缀 |
|---|---|---|---|
| 目录 | 1 | `working_dir` | `WORKING_DIR` |
| 解析器 | 7 | `parse_method`、`parser_output_dir`、`parser`、`display_content_stats`、`mineru_backend`、`mineru_vlm_url`、`mineru_source` | `PARSE_METHOD`、`OUTPUT_DIR`、`PARSER`、`MINERU_*` |
| 多模态开关 | 6 | `enable_image_processing`、`enable_table_processing`、`merge_continued_tables`、`enable_equation_processing`、`enable_audio_processing`、`enable_video_processing` | `ENABLE_*`、`MERGE_CONTINUED_TABLES` |
| ASR | 5 | `asr_mode`、`asr_model`、`asr_api_key`、`asr_base_url`、`asr_language` | `ASR_*` |
| 批量 | 3 | `max_concurrent_files`、`supported_file_extensions`、`recursive_folder_processing` | `MAX_CONCURRENT_FILES` 等 |
| 上下文 | 8 | `context_window`、`context_mode`、`max_context_tokens`、`max_table_tokens`、`max_modal_content_tokens`、`include_headers`、`include_captions`、`context_filter_content_types` | `CONTEXT_*`、`MAX_*_TOKENS`、`INCLUDE_*` |
| 杂项 | 7 | `content_format`、`multimodal_kg_extraction_mode`、`max_parallel_modal_items`、`use_full_path`、`prompt_language`、`custom_prompts`、`entity_types` | `CONTENT_FORMAT` 等 |

这张表最该记住的是**最后一组的最后两个字段**：`custom_prompts` 与 `entity_types` 是裸的 `field(default=None)`，压根不读环境变量。理由很实在——一个是模板字典，一个是字符串列表，环境变量表达不了嵌套结构。想用它们只能在代码里传参。这也解释了为什么 `env.example` 里找不到它们对应的键。

### `default_factory` 是全部机关的所在

同一份文件里两种写法并存：

```python
working_dir: str = field(
    default_factory=lambda: get_env_value("WORKING_DIR", "./rag_storage", str)
)
custom_prompts: dict[str, str] | None = field(default=None)
```

差别不在「能不能被覆盖」，在**求值时机**。`default=None` 在类定义时求值一次，所有实例共享同一个 `None`；`default_factory=lambda: ...` 在每次实例化时求值，所以每次都能看到一个最新的 `os.environ`。dataclass 生成的 `__init__` 里，只有参数**没传**时才调用 factory——这一句就是整个优先级顺序的实现：显式参数 > 环境变量 > 常量。

因此「给默认值加环境变量支持」在这个类里是一个机械动作：把常量换成 `get_env_value("KEY", 常量, 类型)` 包一层。三十五个字段都是这么来的，剩下两个因为结构复杂而留在外面。

### 三个不走「字符串直转」的字段

绝大部分字段的类型转换是 `str`、`int`、`bool` 三选一，但有三个字段的构造方式特殊，值得单独看。

**`supported_file_extensions` 与 `context_filter_content_types` 走的是「先取字符串、再自己切分」**：

```python
supported_file_extensions: list[str] = field(
    default_factory=lambda: [
        x.strip()
        for x in get_env_value("SUPPORTED_FILE_EXTENSIONS", ".pdf,.jpg,...", str).split(",")
    ]
)
```

注意第三个参数是 `str` 而不是 `list`。`get_env_value` 本身**支持** `list` 类型（走 `json.loads` 并校验结果是数组），但这两个字段都没用它，而是拿字符串 `.split(",")` 再 `strip()`。后果是可预测的：环境变量写 `SUPPORTED_FILE_EXTENSIONS=.pdf,.txt` 正常；写成 JSON 数组 `["pdf","txt"]` 会得到两个畸形元素 `["pdf"` 与 `"txt"]`，随后匹配文件后缀时永远不命中。默认值本身也值得注意：代码里是**三十三个**扩展名，而 `env.example` 的注释只列了**二十七个**，少了 `wma`、`aac`、`opus`、`m4v`、`flv`、`wmv` 六个。

**`max_parallel_modal_items` 是 `int | None`，默认 `None`**。`get_env_value("MAX_PARALLEL_MODAL_ITEMS", None, int)`：环境变量没设就返回 `None`（不是转换失败），设了才转 `int`。这个 `None` 有语义——它表示「跟随 LightRAG 的 `max_parallel_insert`」，而不是「并发为 0」。使用点会做三级兜底：`None` 就取 `lightrag.max_parallel_insert`，再不行取 2，最后 `max(x, 1)` 夹到至少 1。

**两个 token 预算默认都是 `0`**：`max_table_tokens` 与 `max_modal_content_tokens`。`0` 不是「预算为零、什么都不给」，而是「不做预算裁剪」——`truncate_table()` 的第一行就是 `if budget <= 0: return body`。这是一个危险的反向约定：调小到 0 等于关掉保护，而不是收紧保护。

### 一处改名：`context_filter_content_types` 到 `filter_content_types`

配置里的字段叫 `context_filter_content_types`，但它被搬进 `ContextConfig` 时换了个名字：

```python
return ContextConfig(
    context_window=self.config.context_window,
    context_mode=self.config.context_mode,
    max_context_tokens=self.config.max_context_tokens,
    include_headers=self.config.include_headers,
    include_captions=self.config.include_captions,
    filter_content_types=self.config.context_filter_content_types,
)
```

`ContextConfig` 的这一项在 `__post_init__` 里还有一层兜底：为 `None` 时置为 `["text"]`。所以「只给文本做上下文」这个默认值出现在**两个地方**——配置侧的 `"text"` 字符串切分成 `["text"]`，和 `ContextConfig` 侧的 `None` 兜底。任一侧被改成空都会落到同一语义上，但如果有人把配置侧改成 `""`，切分结果是 `[""]`，一个空字符串元素，既不是 `None` 也不等于 `["text"]`，`_matches_filter` 会全部判假，上下文静默变空。

<figure class="wiki-viz" data-viz="raganything-config-modal-matrix" data-kind="matrix-grid" data-title="五个模态开关的默认值与前置依赖：默认值本身就是一份安装声明"></figure>

## 怎么实现的

### 第一步：取值优先级只有三层，且第一层不留痕

`RAGAnythingConfig(max_concurrent_files=7)` 这样的调用里，dataclass 生成的 `__init__` 直接 `self.max_concurrent_files = 7`，`default_factory` 根本不会被调用。所以优先级是刚性的三层：

1. **显式构造参数**——命中即用，不读环境，不做类型转换（传 `"7"` 字符串进去，字段里就是字符串 `"7"`，不会有任何提示）。
2. **环境变量**——`default_factory` 里 `get_env_value` 命中 `os.getenv(KEY)`。
3. **代码常量**——环境变量不存在（`os.getenv` 返回 `None`）时返回的那个值。

关键点是第 1 层**不做类型检查**。dataclass 不校验类型注解，配置类也没有 `__post_init__` 校验，所以 `RAGAnythingConfig(max_concurrent_files="7")` 会安静地存下一个字符串，直到批量处理里那句 `if max_workers < 1:` 拿字符串和整数比较，抛 `TypeError`。这是「纯数据容器」的必然代价。

### 第二步：环境变量在实例化那一刻被快照，之后改环境无效

`get_env_value` 的实现是同步的一次 `os.getenv` 加一次转换，没有缓存、没有订阅。所以实例化之后再 `os.environ["PARSER"] = "docling"`，已有实例的 `parser` 仍然是旧值；下一个新实例才会看到 `docling`。

这条性质有一个反直觉的推论：**.env 的加载时刻不是配置的构造时刻，而是模块的导入时刻**。`raganything.py` 顶层那句 `load_dotenv(dotenv_path=".env", override=False)` 在 `import raganything` 时就执行完了，之后你构造一百个配置对象都不会再碰 `.env` 一次。所以「改了 `.env` 但没重启进程」在长驻服务里是彻底无效的，只有重启（重新导入）才会生效。

### 第三步：类型转换失败一律退回默认值，只有布尔值有明确的合法拼写表

`get_env_value` 的四条分支决定了失败行为：

- **`str`**：`value_type(value)` 就是 `str(value)`，永不失败。
- **`int`**：`int("abc")` 抛 `ValueError`，被捕获；**非空白**的值打一条 warning 说明「不是合法的 int，用默认值」，**空白**的值（`MAX_CONTEXT_TOKENS=` 这种）静默退回默认值。这个「空白安静、非空白报警」的分界很实用：`.env` 里的空值是常态，拼写错误才该吵。
- **`bool`**：不调用 `bool(value)`（那会把 `"false"` 变成 `True`），而是走 `parse_bool_setting()`，把值 `strip().lower()` 后查两张词表——真值是 `true/1/yes/t/on`，假值是 `false/0/no/f/off/`（最后那个空串是词表成员）。**两张表都没命中**才打 warning 并退回默认值，比如 `ture`。
- **`float`**：转换成功之后还有一道 `math.isfinite` 检查，`nan`/`inf` 一律退回默认值。这个分支在本配置类里没有被用到，但视频处理器会用同一函数读四个浮点参数。

布尔分支里最要紧的一格是**空串**：它在假值词表里，所以 `KEY=` 的解析结果是 `False`，**不是**默认值。于是五个默认 `True` 的开关（`display_content_stats`、`enable_image_processing`、`enable_table_processing`、`enable_equation_processing`、`include_headers`、`include_captions`、`recursive_folder_processing`）只要在环境里留一个空值，就会从开变成关。默认 `False` 的字段（音频、视频、`use_full_path`、`merge_continued_tables`）空值无害，因为结果与默认一致。

### 第四步：`__post_init__` 只做一件事，处理一个遗留别名

配置类的 `__post_init__` 短得可以直接背下来：读一次 `MINERU_PARSE_METHOD`，如果它有值、并且 `PARSE_METHOD` 没设（或设成空），就把 `self.parse_method` 改成遗留值，并抛一条 `DeprecationWarning`（`stacklevel=2`，指回调用方）。

三个细节值得注意。**一是判据用 `not get_env_value(...)` 而不是 `is None`**，所以 `PARSE_METHOD=`（空值）会被判成「没设」，遗留变量在这种情况下胜出。**二是只在 `PARSE_METHOD` 缺席时生效**，两者都设时新名字赢，这是正确的迁移方向。**三是它只改字段值、不改实例的其他部分**——`parse_method` 已经不再参与别的字段的推导，所以这次覆盖没有连带效果。

配套的兼容接口是 `mineru_parse_method` 这个 `property`：getter 和 setter 都抛 `DeprecationWarning`，分别代理到 `self.parse_method` 的读写。它存在的唯一理由是让旧代码 `config.mineru_parse_method = "ocr"` 还能跑。

### 第五步：默认值最终落到六个使用点

配置本身没有行为，它的价值全在「谁读它」。按读取位置分，三十七个字段流向六个地方：

| 使用点 | 读哪些字段 | 读的时机 |
|---|---|---|
| `RAGAnything.__post_init__` | `working_dir`、`parser`、`prompt_language`、`custom_prompts`、`entity_types` | 门面构造期（同步） |
| `_initialize_processors()` | 五个模态开关、`asr_*` 五件套、`max_table_tokens`、`max_modal_content_tokens` | 第一次初始化 LightRAG 时（异步） |
| `_create_context_config()` | `context_window`、`context_mode`、`max_context_tokens`、`include_headers`、`include_captions`、`context_filter_content_types` | 同上，且每次打日志时重新调一次 |
| `processor` 的解析方法 | `parser_output_dir`、`parse_method`、`display_content_stats`、`mineru_backend`、`mineru_vlm_url`、`mineru_source`、`content_format` | 每次解析文档 |
| `batch` 的批量方法 | `max_concurrent_files`、`supported_file_extensions`、`recursive_folder_processing`、`parser`、`parser_output_dir`、`parse_method` | 每次批量调用 |
| `processor_cache` | `parser`、`parse_method`、`merge_continued_tables`、`use_full_path` | 生成缓存键 / 文件引用时 |

这张表能回答一个常见困惑：**为什么改了配置却像没生效**。`enable_image_processing` 只在处理器初始化时读一次，处理器字典建好之后再把它改 `False`，图片仍然会被处理，因为 `modal_processors["image"]` 已经存在且没人移除。同理 `max_table_tokens` 在 `TableModalProcessor` 构造时被当作参数传进去存成实例属性，之后改配置不影响那个实例。

### 第六步：三个「默认值不在配置类里」的例外

有些看起来像是配置项的默认值，其实根本不在 `RAGAnythingConfig` 上，而是在使用点现读环境变量：

- **视频的四个参数**：`VIDEO_MIN_SCENE_DURATION`（5.0）、`VIDEO_MAX_SCENES`（50）、`VIDEO_SCENE_THRESHOLD`（27.0）、`VIDEO_MAX_WINDOWS`（100），都在 `_initialize_processors()` 里直接 `get_env_value` 读，然后作为构造参数传给 `VideoModalProcessor`。好处是这几个值不值得进配置类的公开面；代价是想查「视频参数默认多少」必须读那个方法，`get_config_info()` 里也看不到。
- **ASR 的降级链**：配置里的 `asr_model`/`asr_api_key`/`asr_base_url`/`asr_language` 默认都是空字符串 `""`，而 `_initialize_processors()` 传给处理器时统一写成 `self.config.asr_model or None`——把空串归一成 `None`。真正的默认值发生在 `AudioModalProcessor` 内部：本地模式退回 `WHISPER_MODEL`（默认 `base`），在线模式退回 `whisper-1`；密钥退回 `ASR_API_KEY` 再退 `OPENAI_API_KEY`；地址退回 `ASR_BASE_URL` 再退 `OPENAI_BASE_URL` 再退 OpenAI 官方地址。**「空字符串」在这里是一个哨兵，表示「让下游自己决定」**。
- **`content_format` 的大小写**：默认值是 `minerU`（大写 U），它被当作 `set_content_source()` 的格式提示传给处理器，而那个函数里比较的是精确字符串 `"minerU"`。写成 `mineru` 不会报错，只会掉进自动探测分支——行为大概率一样，但语义上已经不是同一条路径了。

<figure class="wiki-viz" data-viz="raganything-config-env-chain" data-kind="flow-chart" data-title="一次取值的判定链：显式参数、环境变量、常量三层，以及四条失败回退"></figure>

## 一次操作里数据怎么变

场景：一个容器化部署的服务启动，`docker-compose.yml` 里写了五个环境变量，其中两个是空的。进程导入 `raganything`，`.env` 被合并进环境，然后业务代码构造配置、构造门面。

起点的环境：`WORKING_DIR=/data/rag`、`PARSER=docling`、`ENABLE_IMAGE_PROCESSING=`（空）、`MAX_CONCURRENT_FILES=4`、`MAX_CONTEXT_TOKENS=abc`、`.env` 里有一条 `MERGE_CONTINUED_TABLES=true`（真实环境没设）。

| 步 | 动作 | 环境交互 | 结果字段 | 备注 |
|---|---|---|---|---|
| 0 | `import raganything` | 读 `.env`，`MERGE_CONTINUED_TABLES` 进环境（`override=False`） | 尚未构造 | 只发生一次 |
| 1 | `RAGAnythingConfig()` | 逐个 `os.getenv` | `working_dir="/data/rag"` | 环境命中 |
| 2 | 同上 | `PARSER` 命中 | `parser="docling"` | 环境命中 |
| 3 | 同上 | `ENABLE_IMAGE_PROCESSING` 命中空串 | `enable_image_processing=False` | **空串判假，不是默认值 True** |
| 4 | 同上 | `MAX_CONCURRENT_FILES` 命中 | `max_concurrent_files=4` | `int("4")` 成功 |
| 5 | 同上 | `MAX_CONTEXT_TOKENS=abc` | `max_context_tokens=2000` | 转换失败，warning，退回默认 |
| 6 | 同上 | `MERGE_CONTINUED_TABLES` 命中（来自 `.env`） | `merge_continued_tables=True` | `.env` 与环境同权 |
| 7 | 同上 | 其余三十一个字段未命中 | 各自默认值 | 无环境交互 |
| 8 | `__post_init__` | 读 `MINERU_PARSE_METHOD` 空 | `parse_method` 不变 | 遗留别名未生效 |
| 9 | `RAGAnything(config=cfg)` | 无 | 门面持有该实例 | 配置对象被引用，不是复制 |
| 10 | 门面 `__post_init__` | `get_parser("docling")` | `doc_parser` 实例 | 解析器名字在这里才被校验 |
| 11 | 同上 | `os.makedirs("/data/rag")` | 目录就绪 | 不存在才建 |

四点值得留意。**第 3 步与第 5 步失败的方式完全不同**：一个静默判假，一个打 warning 退回默认——因为布尔值有空串词表，整数没有。**第 6 步说明 `.env` 与环境变量同权**，`override=False` 只影响两者冲突时谁赢，不影响「存在即命中」。**第 11 步是配置产生副作用的地方**：一个纯数据对象本身不建目录，但门面一拿到 `working_dir` 就去 `makedirs`，所以「配置写错路径」的报错时机是构造门面，不是构造配置。**全程没有任何一次 `await`**，这张表可以在同步的单元测试里完整跑一遍。

### 配置对象是共享引用，不是快照副本

`RAGAnything(config=cfg)` 之后，门面里的 `self.config` 就是 `cfg` 本身。所以外部改 `cfg.working_dir` 会立刻反映到门面的 `self.config.working_dir`——但**不会**反映到门面已经拷进 `self.working_dir` 的那个字符串上（那是 `__post_init__` 里的一次赋值）。这是一个典型的「部分生效」：读了两次 `working_dir` 的代码路径会看到两个不同的值，取决于它读的是 `self.working_dir` 还是 `self.config.working_dir`。

### 运行期改配置的三条路径，效果各不相同

- **`update_config(**kwargs)`**：逐项 `setattr`，未知键只打 warning。它**只改配置对象**，已经建好的处理器、上下文抽取器、解析器实例都不受影响。适合改「下次读配置时会重新取」的字段，比如 `parser_output_dir`。
- **`update_context_config(**kwargs)`**：同样逐项 `setattr`，但会多做一步——如果 `lightrag` 已就绪且 `modal_processors` 非空，就重建 `context_extractor` 并逐个塞回处理器的 `context_extractor` 属性。这是唯一一条「改配置能改变已在运行的处理器」的路径，代价是它只覆盖上下文七件套。
- **直接 `cfg.xxx = ...`**：等价于 `update_config` 的单字段版，但没有 warning 保护，拼错字段名会安静地新增一个无人读取的属性。

<figure class="wiki-viz" data-viz="raganything-config-info-filter" data-kind="state-diff" data-title="get_config_info 的两级裁剪：字段白名单与 lightrag_kwargs 的可调用/敏感过滤"></figure>

## 关键取舍

### 取舍一：默认值在实例化时读环境，而不是在模块加载时读一次

代价是**同一进程里的两个配置对象可能不一致**。测试里那个「2 然后 3」的例子在真实服务里会以更隐蔽的方式出现：一个请求里临时改了 `os.environ`（某些测试框架、某些 SDK 初始化会这么干），之后新建的 `RAGAnything` 就会拿到和启动时不同的 `parser`。排查时看到「同一个服务，两个文档用了两个解析器」，根因在这里。

换成模块级常量会怎样：行为完全可预测，但环境变量就只能在导入前设置，容器里 `command` 与 `environment` 的执行顺序、`.env` 与真实环境的合并时机全部变成隐式约束。**用「实例间可能不一致」换「部署期可注入」，这个交换对容器化部署是必要的**，代价是配置不再是一个进程级单例语义。

### 取舍二：类型转换失败退回默认值，而不是抛异常

代价是**拼写错误变成静默降级**。`MAX_CONTEXT_TOKENS=abc` 得到 2000，服务正常启动、正常回答，只是上下文窗口和你想的不一样。warning 打在日志里，而容器日志通常没人看。更麻烦的是 `MAX_CONCURRENT_FILES=0` 这种「能转成 int 但语义非法」的值：配置层完全放过，直到第一次批量调用才在 `max_workers < 1` 那里抛 `ValueError`。

换成构造期抛 `ValueError` 会怎样：错误立刻暴露，启动即失败，符合 fail-fast。但那会让「一个可选字段配错」阻断整个服务启动，而配置里有一半字段是可选增强（音频、视频、ASR），它们配错时更合理的反应是「这个能力不可用」而不是「服务起不来」。**用「启动必成功」换「错误晚发现」，代价落在那条没人看的 warning 上**。

### 取舍三：布尔值用词表而不是 `bool()`，且空串算假

代价是**空值会关掉默认开启的开关**。`bool("")` 是 `False`、`bool("false")` 是 `True`——直接用 `bool()` 显然是错的，所以词表是必须的。但词表里包含空串这一格，就把 `.env`/Compose 里最常见的「留空待填」写法解释成了「显式关闭」。

换成「空串当未设置、退回默认值」会怎样：`ENABLE_IMAGE_PROCESSING=` 保持默认 `True`，更符合直觉。但那样 `ENABLE_IMAGE_PROCESSING=` 与「不写这一行」就完全等价，无法表达「我要显式关掉但保留这一行占位」。两种语义都自洽，**当前实现选了「空即假」，代价是所有默认 True 的开关都对空值敏感**。这也意味着文档里那句「注释掉就是默认」是对的，而「留空」不是。

### 取舍四：配置类不做校验，把校验推给使用点

代价是**同一个「配置错了」的错误会在四个不同层级、四种不同形态出现**：构造期 `ValueError`（解析器名、提示词语言）、处理器初始化期 `ValueError`（ASR 模式）、调用期 `ValueError`（并发数小于 1）、以及只 warning 不报错（未知的图谱抽取模式）。写运维手册的人必须先读四个文件才能说清「这个参数错了会怎样」。

换成在 `__post_init__` 里做全量校验会怎样：错误信息集中、时机统一，但校验规则必须和下游实现严格同步——`context_mode` 的合法值集合在 `ContextExtractor` 里其实只有 `page` 与 `chunk` 两个分支（`ContextConfig` 的注释里还写着 `token`，但那个分支不存在），配置层若照注释校验就会放行一个下游不支持的取值。**用「错误分散」换「校验规则不与实现漂移」，代价是配置对象的可信度只到「语法正确」为止**。

### 取舍五：`get_config_info()` 输出字段白名单，而不是全量反射

代价是**诊断输出不完整**。它输出的五组（目录、解析、多模态、上下文、批量）里，多模态只列了图片/表格/公式三个开关——**音频与视频开关不在里面**，ASR 五件套、两个 token 预算、`merge_continued_tables`、`use_full_path`、`content_format`、`multimodal_kg_extraction_mode`、`max_parallel_modal_items`、`prompt_language`、`entity_types` 全部缺失。所以你无法靠一次 `get_config_info()` 回答「这个实例到底会不会处理音频」。

换成 `dataclasses.asdict(self.config)` 会怎样：一行拿到全部字段，永不过期。但那样会把 `asr_api_key` 原样打出来——一个真实的密钥泄漏面。**用「输出不全」换「不会漏密钥」，代价是诊断信息需要人工补全**；而当前实现里这个交换其实做得不够彻底：白名单是手写的，新增字段默认不进输出，于是「不全」这件事没有任何提示。

## 边界与常见误解

**误解一：以为没写环境变量时配置类会读 `.env` 文件。** `RAGAnythingConfig` 里没有一行文件 IO。读 `.env` 的是 `raganything.py` 模块顶层的 `load_dotenv(dotenv_path=".env", override=False)`，发生在**导入期**。所以配置类看到的是「已经被合并进 `os.environ` 的结果」，它自己只认 `os.getenv`。推论：改完 `.env` 不重启进程，配置不会更新；而 `override=False` 意味着真实环境变量永远压过 `.env`。

**误解二：以为 `ENABLE_IMAGE_PROCESSING=` 等价于「不设置」。** 空串在布尔假值词表里，解析结果是 `False`；不设置才退回默认值 `True`。同理适用于 `DISPLAY_CONTENT_STATS`、`INCLUDE_HEADERS`、`INCLUDE_CAPTIONS`、`RECURSIVE_FOLDER_PROCESSING` 这些默认 `True` 的开关。`docker-compose` 里「留一行空的占位」是常见写法，在这里是有语义的。

**误解三：以为 `SUPPORTED_FILE_EXTENSIONS` 支持 JSON 数组。** `get_env_value` 确实有 `list` 分支（走 `json.loads`），但这两个列表字段都没用——它们取 `str` 再 `.split(",")`。写 `["pdf","txt"]` 会得到 `["pdf"` 和 `"txt"]` 两个元素。正确写法是纯逗号分隔，不带引号不带方括号，元素两侧的空格会被 `strip()` 掉。

**误解四：以为 `mineru_backend=None` 能把字段设成 `None`。** 环境变量只能给字符串，`MINERU_BACKEND=None` 会得到**字符串 `"None"`**，因为 `get_env_value` 的 `special_none` 参数默认是 `False`，而这个配置类一次都没传 `True`。想要真正的 `None`，只能不设置这个变量（默认值就是 `None`），或者在代码里直接赋值。

**误解五：以为配置会校验解析器名字。** 不会。`parser="nonsense"` 会安静地存在字段里，直到 `RAGAnything.__post_init__` 调 `get_parser()` 才抛 `ValueError`。同理 `prompt_language="tlh"` 也在门面构造期才炸（`prompt_templates_for_language` 查不到语言就抛），而 `asr_mode` 要等到处理器初始化。**「配置构造成功」不代表「配置可用」**。

**误解六：以为 `max_table_tokens=0` 表示「不做表格分析」。** `0` 表示「不裁剪」——`truncate_table()` 的第一句是 `if budget <= 0: return body`，预算非正就原样返回。想关掉表格处理要改 `enable_table_processing`；`max_table_tokens` 只控制提示词里表格正文的截断预算。把它调小到 0 是**放开**而不是收紧。

**误解七：以为 `context_mode` 支持 `token`。** `ContextConfig` 的字段注释里写着 `"page"`、`"chunk"`、`"token"` 三种，但 `ContextExtractor` 里的分发只有 `page` 和 `chunk` 两个分支，其余一律 `else` 走 `page`。所以 `CONTEXT_MODE=token` 不报错、不生效，静默退回按页。真正的 token 控制是独立字段 `max_context_tokens`，它在 `_truncate_context()` 里生效。

**误解八：以为 `max_context_tokens` 在两处含义相同。** 有 tokenizer 时它按 token 截断；没有 tokenizer 时同一字段被当作**字符数**上限来用（`if len(context) <= self.config.max_context_tokens`）。同一个数字在两种环境下代表两个量级完全不同的预算——2000 个 token 大约对应几千字符，而 2000 字符只有几百个 token。

**误解九：以为 `update_config()` 会让改动立刻生效。** 它只 `setattr` 到配置对象上。已经建好的处理器把值拷贝在实例属性里（`max_table_tokens`、`max_modal_content_tokens`、ASR 五件套），已经装好的处理器字典不会因为开关翻转而增删键。唯一会真正重建的是 `update_context_config()` 触发的上下文抽取器。想改模态开关，得重建 `RAGAnything` 或手工调 `_initialize_processors()`。

**误解十：以为 `get_config_info()` 会列出全部配置。** 它输出的是一份手写白名单，音频/视频开关、ASR 五件套、两个 token 预算、`use_full_path`、`prompt_language` 都不在里面。其中 `lightrag_config.custom_parameters` 一份还有过滤：`callable(v)` 为真的条目被剔除（这挡住了模型函数），键名在 `llm_model_kwargs`、`vector_db_storage_cls_kwargs` 里的条目也被剔除（这两处常躺 api_key）。注意过滤的是 **`lightrag_kwargs`**，不是配置对象本身——`asr_api_key` 压根不在这个字典的视野里，它是被白名单策略挡在外面的，不是被过滤器挡住的。

**误解十一：以为配置类三十七个字段读三十七个环境变量。** 只有三十五个。`custom_prompts` 与 `entity_types` 是裸 `field(default=None)`，因为它们分别是字典和列表，环境变量表达不了嵌套结构。另外 `MINERU_PARSE_METHOD` 是**第三十六个**被读取的键，但它读的位置在 `__post_init__`，而且只在 `PARSE_METHOD` 缺席（或为空）时才生效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `raganything/config.py` | `RAGAnythingConfig` | 三十七个字段的声明；三十五个用 `default_factory` 绑环境变量 |
| `raganything/config.py` | `__post_init__` | 遗留别名 `MINERU_PARSE_METHOD` 的兜底与弃用警告 |
| `raganything/config.py` | `mineru_parse_method` | 兼容 property，读写都抛 `DeprecationWarning` |
| `raganything/raganything.py` | `RAGAnything` | 消费 `working_dir`、`parser`、`prompt_language`、`custom_prompts`、`entity_types` |
| `raganything/raganything.py` | `_initialize_processors` | 五个模态开关、ASR 五件套、两个 token 预算、四个视频参数 |
| `raganything/raganything.py` | `_create_context_config` | 上下文七件套搬到 `ContextConfig`，`context_filter_content_types` 改名为 `filter_content_types` |
| `raganything/raganything.py` | `get_config_info` | 手写白名单输出 + `lightrag_kwargs` 的可调用/敏感键过滤 |
| `raganything/modalprocessors.py` | `ContextConfig` | 上下文配置的落点；`filter_content_types` 为 `None` 时兜底成 `["text"]` |
| `raganything/modalprocessors.py` | `ContextExtractor` | 按 `context_mode` 分发，只有 `page` 与 `chunk` 两个分支 |
| `raganything/modalprocessors.py` | `_truncate_context` | 有 tokenizer 按 token、没有按字符数截断同一个 `max_context_tokens` |
| `raganything/processor.py` | `process_document_complete` | 解析默认值的实际读取点，并把 `content_format` 传给上下文源 |
| `raganything/processor.py` | `_process_multimodal_content_batch_type_aware` | 读 `max_parallel_modal_items` 建信号量、读 `multimodal_kg_extraction_mode` 选抽取策略 |
| `raganything/parse_options.py` | `relevant_parser_kwargs` | 决定哪些解析参数进缓存键，`vlm_url` 走 sha256 摘要 |
| `raganything/parse_options.py` | `PARSER_CACHE_KWARGS` | 影响持久化解析结果的白名单键集合 |
| `raganything/batch.py` | `process_folder_complete` | `max_concurrent_files` 的读取点，小于 1 时抛 `ValueError` |

## 参考

- [RAG-Anything 官方仓库](https://github.com/HKUDS/RAG-Anything)：`config.py` 的三十七个字段、`env.example` 的环境变量清单，以及 `tests/test_config_environment.py` 对「实例化时快照」的断言。
- [LightRAG 官方仓库](https://github.com/HKUDS/LightRAG)：`lightrag/utils.py` 里的 `get_env_value` 与 `parse_bool_setting`，本页所有类型转换与回退语义的真实定义处。
- [Python dataclasses 文档](https://docs.python.org/3/library/dataclasses.html)：`field(default_factory=...)` 的求值时机与 `__post_init__` 的调用位置，是「默认值在实例化时读环境」的语言层依据。
- [python-dotenv 文档](https://saurabh-kumar.com/python-dotenv/)：`load_dotenv` 的 `override` 参数语义，解释了 `.env` 与环境变量冲突时谁赢。
- [The Twelve-Factor App：Config](https://12factor.net/config)：把配置放进环境变量这一做法的原始论述，也是本页取舍二与取舍三的背景。

## 与主核 / AI 的关系

主核（`engine/db/`）的配置走的是另一条路：`db_open` 收一个结构体，字段有明确类型、明确取值范围，非法值直接返回 `DB_E_*` 错误码，失败即拒绝打开。两相对照，五条工程启示：

1. **「默认值在实例化时求值」和「默认值是常量」，是两种不同的可测试性契约。** 前者让「同一个类在不同环境里给出不同结果」成为可测的行为（仓库里那条两次实例化的测试就是它），代价是配置不再是一个进程级不变量。给 agent 设计配置层时，先想清楚「这个值允许在一进程内变化吗」，答案决定了用 `default_factory` 还是常量。
2. **把类型转换失败降级成 warning，等于把错误交给日志。** 在容器里日志是二等的：没人 grep。主核的做法（返回错误码、拒绝打开）在嵌入式场景是对的，在「一半字段是可选增强」的服务场景就太重。折中点在「哪些字段错了必须停机、哪些可以降级」，而这份名单目前只存在于使用点的代码里，没有任何一处集中声明。
3. **空字符串必须有一个明确语义，而且要在文档里写死。** 布尔词表把空串算假，是一种自洽选择；但它与「留空等于默认」的直觉相反，且只对默认 `True` 的字段产生可见后果。这类「一格决定全局」的规则，越是隐式，越容易在部署时踩到。
4. **「配置改了就生效」是错觉。** 配置对象是共享引用，但下游在构造时把值**拷贝**进了实例属性。于是同一次修改对「还没建的」有效、对「已经建好的」无效。写文档时把每个字段的「读取时机」列成一张表，比写「支持热更新」有用得多。
5. **诊断输出用白名单，就要接受它必然过期。** `get_config_info()` 手写五组字段，新增的字段默认不可见；好处是密钥不会顺着 `asdict` 漏出去。更稳的做法是「黑名单 + 显式标记敏感字段」，那样新增字段默认可见、密钥默认隐藏——代价是每加一个敏感字段都得记得标记。两种策略都会在某一天出错，选哪种取决于你更怕「漏密钥」还是更怕「查不到配置」。
