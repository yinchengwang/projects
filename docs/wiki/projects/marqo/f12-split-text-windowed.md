---
project: marqo
feature: split-text-windowed
title: split_text 文本切块与 windowed 重叠
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/processing/text.py
    symbols: [split_text, _splitting_functions, _reconstruct_single_list, _reconstruct_multi_list, check_make_string_valid]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, _vector_text_search]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralSettingsField, SplitMethod]
  - path: src/marqo/neural_search/configs.py
    symbols: [get_default_neural_index_settings]
  - path: src/marqo/s2_inference/clip_utils.py
    symbols: [_is_image]
---

# split_text 文本切块与 windowed 重叠

## 先讲个场景

你把一段三句的商品描述交给 marqo 写入，期待它"按句子切块、每块两句、相邻块重叠一句"。这段文本先经 `validate_doc` 与 `_is_image` 过滤，确认是普通文字后进入 `split_text`。它不会在原始字符串上按字符位置下刀——先用 NLTK 的 `sent_tokenize` 把文本切成句子列表，再用 `more_itertools.windowed` 按"每次跨两句、向后挪一句"的窗口在句子列表上滑动，最后把每个窗口里的句子用空格拼回字符串。所以你看到的块是"句子 1 句子 2""句子 2 句子 3"，第二块天然包含第一块的最后一句——重叠是在句子序列上做的，不是在字符上做的。

这个设计解决了"切在句子中间"的问题，但也带来几个容易被忽略的后果。字符切分是特例：它用 `list(text)` 拆成单字符，拼回时用空串，所以能还原原文；句子/词/段落切分都用空格拼回，原文里具体的标点与换行间距会丢失，源码注释自己承认这是"可能的有损过程"。更隐蔽的是重叠参数：`step = split_length - split_overlap`，一旦 `split_overlap` 逼近 `split_length`，步长就退化成 1 甚至 0，而 `windowed` 要求 step ≥ 1，等于零时直接抛 `ValueError`。这一页把"选分词函数 → 窗口取段 → 重建文本"的三步走法逐段拆开，也把这些边界摆到明面上。

## 一句话职责

`split_text` 把一个字符串按 `split_by` 指定的粒度（字/词/句/段落）切成 token 序列，再按 `split_length` 与 `split_overlap` 组成的窗口滑动取段，最后用统一分隔符把每段 token 拼回字符串列表；空串与单字符输入有专门回落，自定义分隔符通过 `custom_seperator` 传入。

## 机制是什么

### 三步流水线的分工

函数内部可以清楚分成三步：第一步 `_splitting_functions(split_by, language)` 按方法名返回一个分词函数；第二步 `windowed(split_text, n=split_length, step=split_length - split_overlap)` 在分词结果上滑动窗口；第三步 `_reconstruct_multi_list(segments, seperator)` 把每个窗口的 token 列表拼回字符串。三步各自独立，接口都是列表进列表出——这个分解让"换分词方法"与"改窗口大小"互不干扰。

### 四种 split_by 的分词函数

`_splitting_functions` 里有一张 `MAPPING`：`character` 对应内建 `list`，把字符串拆成单字符列表；`word` 对应 `partial(word_tokenize, language=language)`；`sentence` 对应 `partial(sent_tokenize, language=language)`；`passage` 对应 `lambda x: x.split("\n\n")`，按空行分段落。传入不在表里的字符串会抛 `KeyError`，传入非字符串会先抛 `TypeError`。注意 `language` 只传给 NLTK 的 word/sentence 两个函数，character 与 passage 忽略它。

### punkt 的查找与下载在选函数时发生

`_splitting_functions` 开头先 `nltk.data.find("tokenizers/punkt")`，捕获 `LookupError` 就 `nltk.download("punkt")`。这段 find/download 与 `Client.__init__` 里的 `_ensure_nltk_setup` 是两份独立代码：构造期先跑一遍，通常是为了避免真正分词时再等下载；但即使调用方绕过 Client 直接调 `split_text`，这里也会自己检查一次。下载路径完全交给 NLTK，没有显式缓存目录，也没有对下载结果做校验。

### 窗口是带重叠的滑动窗口

`more_itertools.windowed` 的语义是：从序列第 0 项开始，每次取 `n` 个连续元素组成窗口，下一个窗口的起点后移 `step` 位。这里 `n = split_length`，`step = split_length - split_overlap`。举例：5 句，`split_length=3`、`split_overlap=1`，步长就是 2，窗口依次覆盖第 1–3、3–5 句；相邻两块共享一句。若长度 2、重叠 0，步长 2，窗口是 1–2、3–4——互不重叠；若长度 2、重叠 1，步长 1，窗口是 1–2、2–3——共享一句。

### 尾部不足一个窗口时会补 None

`windowed` 在序列末尾不足 `n` 个元素时会用 `None` 补位，而不是丢弃余下内容。`_reconstruct_single_list` 用 `if t is not None` 把这些占位过滤掉，所以最后一块可能短于 `split_length`。例如 5 句、长度 2、步长 2，最后会有一个只含第 5 句的窗口；重建后它就是一块单句文本。这个行为让"最后几个 token"不会丢失，但也意味着块数不完全等于 `ceil(总 token 数 / 步长)`。

### 分隔符的选择有两条路

`split_text` 里 `custom_seperator` 默认为 `None`。为 `None` 时，分隔符由方法决定：`character` 用空串 `''`，其余三种用单个空格 `' '`。传了 `custom_seperator` 则一律用它，覆盖所有方法。把分隔符选择放在分词之前，是因为重建函数只接受一个统一分隔符——它不知道每个窗口来自哪种方法，也不打算恢复原文里原本的标点与空白。

### 空串与单字符的回落

进入主流程前有两次校验。`check_make_string_valid(text, coerce=True)` 把空列表、`None`、空串、纯空格串统一 coerced 成一个空格 `" "`（注意不是空串）；其它非字符串类型抛 `TypeError`。紧接着 `if len(text) <= 1: return [text]`，长度为 1 的字符串（含那个被 coerced 出来的空格）直接原样返回单元素列表，不再分词。所以 `split_text("")` 的结果是 `[" "]` 而不是 `[]`，`split_text("a")` 是 `["a"]`。

<figure class="wiki-viz" data-viz="marqo-split-three-steps" data-kind="step-machine" data-title="分词到窗口切分再到重建文本的三步推进"></figure>

## 数据结构长什么样

### 输入与输出的形态

输入是一个 `str`，加上四个可选参数：`split_by`（方法名）、`split_length`（窗口宽）、`split_overlap`（相邻窗口重叠量）、`language`（NLTK 语言）、`custom_seperator`（自定义分隔符）。输出是 `List[str]`——每个元素是一块文本。注意函数从不返回 token 列表、窗口坐标或偏移量，调用方拿到的是已经拼好的字符串，`__field_content` 里存的也是这个字符串。

### 中间三层列表的形状

第一步产出 `List[str]` 的 token 列表（character 是单字符列表，sentence 是句子列表）；第二步产出 `List[Tuple[str, ...]]`，每个元组是一个窗口，尾部不足时元组里带 `None`；第三步产出 `List[str]`，过滤掉 `None` 并用分隔符拼接。三层结构的元素类型不同但都叫"列表"，读源码时靠变量名区分：函数内部把分词结果也命名为 `split_text`，遮蔽了函数名，窗口集合叫 `segments`，最终结果叫 `text_splits`。

### MAPPING 表的键值布局

```python
MAPPING = {
    'character': list,
    'word': partial(word_tokenize, language=language),
    'sentence': partial(sent_tokenize, language=language),
    'passage': lambda x: x.split("\n\n")
}
```

这张表的价值不在"有四个分支"，而在"每个键都对应一个接受字符串、返回字符串列表的可调用对象"。`split_text` 拿到 `_func` 后只按这个契约调用一次 `_func(text)`，不再关心内部实现——要加第五种切法，只需往表里加一项。

### 重建函数的两个层次

`_reconstruct_single_list(segmented_text, seperator)` 对一个窗口做两件事：过滤 `None`，再用 `seperator.join(...)` 拼成字符串。`_reconstruct_multi_list` 遍历所有窗口，对每个窗口调前者，丢弃空字符串后收进结果列表。两层分开的意义是：`None` 过滤在窗口层完成，`len(txt) > 0` 的空块过滤在结果层完成——所以一个全是 `None` 的尾部窗口不会变成空字符串块。

### 函数签名里的六个参数各有归属

`split_text(text, split_by='sentence', split_length=2, split_overlap=1, language='english', custom_seperator=None)` 的六个参数分三组：`text` 是唯一必填的数据；`split_by`、`split_length`、`split_overlap` 决定切法，写入链路从索引的 `text_preprocessing` 里取；`language` 只喂给 NLTK 的 word/sentence 两个函数，character 与 passage 忽略它；`custom_seperator` 是重建时唯一能覆盖默认分隔符的入口。文档字符串里写的 `Defaults to 128`/`Defaults to 16` 与函数签名的实际默认值 2/1 不一致——源码注释没跟上代码，调用方应看签名而不是 docstring。

### 与 neural_settings 的对应关系

写入链路从 `index_info.neural_settings['index_defaults']['text_preprocessing']` 里取 `split_method`、`split_length`、`split_overlap` 三个值传给 `split_text`。默认值由 `get_default_neural_index_settings()` 给出：`split_method = SplitMethod.sentence`、`split_length = 2`、`split_overlap = 0`。也就是说默认配置下 `split_length=2`、`split_overlap=0`，写入时返回的是"不含 None 的字符串列表"，每个字符串会被 `add_documents` 当作一个 `text_chunk`：`generate_vector_name(field)` 作为向量键、`__field_content` 存这个重建字符串、`__field_name` 存来源字段。切块越多，`__chunks` 数组越长、向量化次数越多。

<figure class="wiki-viz" data-viz="marqo-split-window-segments" data-kind="array-segments" data-title="分词结果在窗口里按长度与重叠滑动的分段"></figure>

## 怎么实现的

### 入口校验先于任何分词

`split_text` 第一件事是 `if split_length == 0: raise ValueError("split length must be > 0")`。接着 `text = check_make_string_valid(text, coerce=True)` 把空值归一成一个空格，并对非空非字符串抛 `TypeError`。注意这里只挡了 `split_length == 0`，没有挡负数：`split_length = -1` 会让 `windowed` 的 `n` 为负，行为由 `more_itertools` 决定，源码没有额外防护。

### length 小于等于 1 的直接返回

归一化后如果 `len(text) <= 1`，函数立刻返回 `[text]`。这是一条纯回落：单字符或那个被 coerced 出来的空格不进入分词、窗口与重建，避免 `sent_tokenize` 对单字符做无意义的调用。返回值是列表而不是字符串，保持了与正常路径相同的输出形态，调用方可以直接 for 循环。

### 分隔符在分词之前就定好

`if custom_seperator is None: seperator = '' if split_by == 'character' else ' '`，否则用自定义值。这个分支刻意把 character 单列——因为 `list("abc")` 产生的是三个独立字符，用空串 join 才能还原 "abc"；用空格 join 会变成 "a b c"，丢失原文的连续性。其它三种方法切出的 token 本来就不含分隔空白，统一用空格补回一个可读的字符串。

### 分词函数的选择与 punkt 检查

`_func = _splitting_functions(split_by, language=language)` 返回分词函数。函数内部先做 point 数据查找与可能的下载，再查 `MAPPING`：命中就返回对应可调用对象，未命中抛 `KeyError`。这里没有"未知方法就默认句子切分"的兜底——写错 `split_method` 的配置值会让整批写入在预处理阶段失败。

### windowed 的参数由长度与重叠共同决定

`segments = list(windowed(split_text, n=split_length, step=split_length - split_overlap))` 是核心一行。三个参数里 `n` 是窗口宽度，`step` 是相邻窗口起点的距离。当 `split_overlap = 0` 时 `step = split_length`，窗口不重叠；当 `split_overlap = split_length - 1` 时 `step = 1`，窗口逐 token 前移；当 `split_overlap >= split_length` 时 `step <= 0`，`more_itertools.windowed` 抛 `ValueError: step must be >= 1`。源码没有对 `split_overlap` 单独做范围校验，这个错误由底层库抛出。

### windowed 的尾部补 None 与重建时的过滤

`windowed` 在末尾不足 `n` 个元素时用 `None` 补齐窗口，这保证最后一个 token 不会丢。`_reconstruct_single_list` 的列表推导式 `[t for t in segmented_text if t is not None]` 把这些 `None` 去掉，再 join。两层过滤叠加的结果是：尾部短窗口会变成较短的块；全 `None` 窗口会在 `_reconstruct_multi_list` 的 `len(txt) > 0` 处被丢掉。

### 重建是有损的

源码注释写着 "there is potential for a lossy process here as we assume a uniform separator when reconstructing the sentences"。这不是泛指，而是具体指两件事：原文里句子之间的标点、多空格、换行会被统一替换成一个空格；`passage` 切分用 `"\n\n"` 断开段落，重建时却用空格连接，原来的段落边界消失。`character` 是唯一能无损往返的方法——前提是分隔符选空串。

### 与写入和查询链路的调用关系

写入链路在 `add_documents` 里对每个"字符串且不像图像"的字段调 `split_text`，传入索引的三项文本预处理设置，返回的块列表进入 `text_chunks` 与 `content_chunks`，随后逐块向量化写进 `__chunks`。查询链路在 `_vector_text_search` 里对查询文本调 `split_text(text)[0]`，只取第一块向量化——这是用默认参数调用（句子切分、长度 2、重叠 0），与索引里可能配置的预处理参数不一致。这种不对称是源码事实，不是 bug 的推测，但使用者需要知道查询只用一个块。

### _is_image 决定文本路径的入口

`add_documents` 在进入 `split_text` 前先判 `isinstance(field_content, str) and not _is_image(field_content)`。`_is_image` 看后缀名是否在 `.jpg/.png/.bmp/.jpeg` 里，或者字符串是不是合法 URL。一个以 `.txt` 结尾的文件路径字符串不会命中图片后缀，会走文本切块；一个 `.jpg` 后缀的字符串字段即使内容是描述文字，也会被送进图像分支。理解这个判断，才能知道哪些字段最终会用到 `split_text`。

<figure class="wiki-viz" data-viz="marqo-split-by-separator-matrix" data-kind="matrix-grid" data-title="四种 split_by 与各自分隔符的对应矩阵"></figure>

## 一次操作里数据怎么变

以输入 `"甲。乙。丙。丁。"`、`split_by='sentence'`、`split_length=2` 为例。先看 `split_overlap=0`：分词得到四句，步长等于 2，`windowed` 产出两个窗口——(甲, 乙) 与 (丙, 丁)，拼回后是两块互不共享句子的文本，块数为 2。改成 `split_overlap=1`：步长变成 1，窗口变成 (甲, 乙)、(乙, 丙)、(丙, 丁)，三块里相邻两块共享一句，块数从 2 增到 3。每多一块，写入链路就多一次向量化、`__chunks` 里多一个元素——重叠调大时块数与向量数同步变多。

再看空值与尾部。`split_text("")` 先被 coerced 成 `" "`，长度 1，直接返回 `[" "]`；`split_text("a")` 同样直接返回 `["a"]`。输入五个 token、长度 2、重叠 0 时，步长 2 会产出三个窗口，最后一个只含第 5 个 token，`windowed` 用 `None` 补齐后重建函数把它过滤掉，得到一块单 token 文本。如果 token 数是奇数，最后一块总比前面的短。

最后一个边界是把 `split_overlap` 设为 2 而 `split_length` 也是 2：步长变成 0，`windowed` 直接抛 `ValueError: step must be >= 1`，调用方（写入链路）整个失败，连一个块都不会产出。这个失败发生在 `split_text` 内部，不在向量化阶段。改成 `split_overlap=3` 而 `split_length=2`，步长变成 -1，同样被 `windowed` 拒绝。源码只在入口挡了 `split_length == 0`，对 `split_overlap >= split_length` 没有专门校验，错误信息也不会告诉调用方是哪个参数出了问题——要定位只能自己算一遍 `length - overlap`。

再看重建对原文的影响。输入字符串若句子之间原本有逗号、分号或多个空格，重建时统一变成一个空格；`passage` 切法按 `"\n\n"` 断开的段落边界也会丢失。这意味着 `__field_content` 里存的块文本不是原文的精确子串，agent 若要引用原文位置，必须自己在切块前记录偏移量，不能依赖 `__field_content` 反推。一个直观例子：原文 `"A,  B。C"` 用 sentence 切法得到两句，重建后逗号与双空格都不见了，变成 `"A, B。 C"` 或类似的单空格形式——具体形态取决于 NLTK  tokenizer 的输出，但统一分隔符这一点是确定的。

对调用方来说，这段数据变化还意味着块数不可预先精确计算：除了 token 总数与窗口参数，尾部 `None` 补位是否被过滤也会影响实际块数。写入链路不会告诉你"切了几块"，只会在 `__chunks` 数组里体现——数组长度就是向量数，也是长度一致性检查 compared 的那个值。

## 关键取舍

**第一，在 token 序列上切而不是在字符上切。** 好处是不会把句子或单词切在中间，块边界天然对齐语义单位；代价是重建时有损，原文标点与空白间距无法还原，agent 不能指望用 `__field_content` 反推出原始字符串。

**第二，用 `windowed` 的 step 表达重叠，而不是单独存一个 overlap 数组。** 参数少、实现短，但代价是 `split_overlap >= split_length` 这种非法配置只能靠底层 `ValueError` 暴露，错误信息不指向具体配置项，排障要自己算出步长。

**第三，四种切法共用一个重建函数。** 简洁，但 `passage` 用 `"\n\n"` 断开却用空格拼回，段落信息必然丢失；`character` 必须靠特殊分隔符分支才能无损。这是"用统一接口换少数特例分支"的典型取舍。

**第四，空值统一 coerced 成一个空格而不是丢弃。** 保证输出永远是 `List[str]` 的非空形态，调用方不需要处理空列表；代价是 `split_text("")` 返回 `[" "]` 这种反直觉结果。

## 边界与常见误解

- **误解：重叠是在原始字符串的字符位置上做的。** 实际先在 token 序列上切，再用窗口滑动，块边界永远落在句子/词/字符的 token 边界上。
- **误解：`split_overlap` 可以任意大，大不了不重叠。** 实际 `step = split_length - split_overlap`，overlap 逼近 length 时步长退化，等于或超过时 `windowed` 抛 `ValueError`。
- **误解：原文标点与空白会原样保留。** 实际重建只用一个统一分隔符，句子、词、段落切法都是有损的，只有 character 配合空串分隔符能无损往返。
- **误解：`split_text("")` 返回空列表。** 实际空串被 coerced 成一个空格，因长度为 1 直接返回 `[" "]`。
- **误解：查询时也按索引配置的切块参数处理。** 实际 `_vector_text_search` 用默认参数调 `split_text(text)[0]`，只取首块向量化，与写入时的配置可能不一致。
- **误解：未知的 split_by 会回落到句子切分。** 实际 `_splitting_functions` 对不在 MAPPING 里的值抛 `KeyError`，没有默认分支。
- **误解：docstring 里写的默认 split_length 128、split_overlap 16 就是实际默认值。** 实际函数签名是 2 和 1，注释没跟上代码，排障时要以签名为准。
- **误解：`split_overlap` 非法配置会在入口报出明确参数名。** 实际入口只挡了 `split_length == 0`，overlap 过大时错误来自 `windowed` 的 `step must be >= 1`，不指向具体参数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/processing/text.py` | `split_text` | 三步主流程：校验、分词、窗口、重建 |
| `src/marqo/processing/text.py` | `_splitting_functions` | 四种分词方法映射与 punkt 检查 |
| `src/marqo/processing/text.py` | `_reconstruct_multi_list` | 窗口列表到块字符串列表 |
| `src/marqo/processing/text.py` | `_reconstruct_single_list` | 单窗口过滤 None 并 join |
| `src/marqo/processing/text.py` | `check_make_string_valid` | 空值 coerced 与类型校验 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 写入链路传入三项预处理设置 |
| `src/marqo/neural_search/neural_search.py` | `_vector_text_search` | 查询链路用默认参数取首块 |
| `src/marqo/neural_search/configs.py` | `get_default_neural_index_settings` | 默认句子切分、长度 2、重叠 0 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [more_itertools.windowed 文档](https://more-itertools.readthedocs.io/en/stable/api.html#more_itertools.windowed)
- [NLTK 分词器文档](https://www.nltk.org/api/nltk.tokenize.html)
- [sentence-transformers 文档](https://www.sbert.net/)

## 与主核 / AI 的关系

对主核（多模态数据库内核）而言，`split_text` 的窗口重叠思路可用于设计"父行 + 派生块"的切分策略：块边界对齐语义单位、相邻块保留上下文，这两点在长文本检索里同样成立。但 marqo 的重建有损、块没有偏移量、也没有稳定 ID，主核若采用类似机制，需要额外记录块到原文字节的映射，才能回答"这一块来自原文哪里"。

对 AI 工程而言，这一页给出三条可迁移经验。**其一，切分粒度与向量化粒度要对齐**：重叠是在 token 序列上做的，向量化就按窗口来，不要把两者拆到两个互不知情的模块里。**其二，参数之间的派生约束要显式校验**：`step = length - overlap` 这种派生量应该在入口就检查合法性，而不是等底层库抛一个不指名配置项的错误。**其三，写入与查询的切分参数必须同源**：marqo 写入按索引配置、查询用默认参数取首块，这种不对称值得在自建检索系统里主动避免，至少要在配置层显式声明它。
