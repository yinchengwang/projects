---
project: flashrank
feature: vocab-loading
title: 词表加载与索引重建
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [_load_vocab, vocab_file, ids_to_tokens]
---
## 一句话职责

在模型包带 `vocab.txt` 时，逐行重建 token→id 的有序词表以及 id→token 的反向映射。

## 机制是什么

**`_load_vocab`（第 139–154 行）是一个 16 行的小方法**，完整逻辑是「逐行读 → 去换行 → 按行号编号」：

```python
def _load_vocab(self, vocab_file: Path) -> Dict[str, int]:
    vocab = collections.OrderedDict()
    with open(vocab_file, "r", encoding="utf-8") as reader:
        tokens = reader.readlines()
    for index, token in enumerate(tokens):
        token = token.rstrip("\n")
        vocab[token] = index
    return vocab
```

**关键点是「行号即 id」。** `enumerate(tokens)` 从 0 开始，第 index 行的 token 映射到 id=index。**这与 BERT 类模型的 `vocab.txt` 格式一致：文件里第 N 行的词就是 id=N**。`OrderedDict` 保证插入顺序与行号一致，虽然 Python 3.7+ 的普通 dict 也保序，但这里显式用 `OrderedDict` 表达「顺序有语义」。

**`token.rstrip("\n")` 只去掉行尾换行，不 `strip()`。** 这是刻意的——**词表里的 token 可能包含前导/尾随空格**（比如 WordPiece 的前缀空格），粗暴 `strip()` 会改变 token 文本。用 `rstrip("\n")` 仅移除换行符，保留 token 的其他空白字符。

**调用点有存在性检查（第 133–136 行）：**

```python
vocab_file = self.model_dir / "vocab.txt"
if vocab_file.exists():
    tokenizer.vocab = self._load_vocab(vocab_file)
    tokenizer.ids_to_tokens = collections.OrderedDict(
        [(ids, tok) for tok, ids in tokenizer.vocab.items()])
```

**`vocab.txt` 是可选的。** 只有文件存在才加载；不存在就保持 tokenizers 库自己从 `tokenizer.json` 解析出的词表。**这是「兼容不同模型包布局」的写法**——有的模型带 `vocab.txt`，有的只带 `tokenizer.json`。

## 怎么实现的

**反向映射用列表推导重建。** `[(ids, tok) for tok, ids in tokenizer.vocab.items()]` 把 `vocab`（token→id）反转成 `(id, token)` 对，再包成 `OrderedDict`。**注意顺序：正向是 `for tok, ids in vocab.items()`，反向输出 `(ids, tok)`**——id 变键、token 变值。

**两个映射都赋给 `tokenizer` 对象的属性。** `tokenizer.vocab = ...` 与 `tokenizer.ids_to_tokens = ...` 是动态赋值——Hugging Face 的 `Tokenizer` 对象允许挂自定义属性。**但 `rerank` 里并不使用这两个属性**：pairwise 分支只用 `encode_batch` 产出的 `Encoding.ids`（来自 `tokenizer.json` 的内部词表），`vocab`/`ids_to_tokens` 是旁路数据。

**加载发生在 `_get_tokenizer` 的最后一步。** 顺序是：读四份配置 → `Tokenizer.from_file` → `enable_truncation` / `enable_padding` → 注册特殊 token → **检查并加载 vocab.txt**。**词表加载在 tokenizer 完全配置好之后**，所以赋值不会干扰截断/填充设置。

**`encoding="utf-8"` 显式指定。** 虽然大多数词表是 ASCII，但多语言模型（如 MultiBERT、阿拉伯语模型）的词表可能含非 ASCII 字符。**显式 UTF-8 避免平台默认编码差异**——Windows 上尤其重要。

## 关键取舍

**源码事实：** `flashrank/Ranker.py` 的 `_load_vocab`（139–154 行）用 `collections.OrderedDict()`、`reader.readlines()`、`for index, token in enumerate(tokens)`、`token.rstrip("\n")`、`vocab[token] = index` 构建词表；调用点（133–136 行）在 `vocab_file = self.model_dir / "vocab.txt"` 且 `vocab_file.exists()` 时赋值 `tokenizer.vocab` 与 `tokenizer.ids_to_tokens = collections.OrderedDict([(ids, tok) for tok, ids in tokenizer.vocab.items()])`。

**架构推论：** 「行号即 id」让词表文件与模型训练时的编号天然对齐，不需要额外偏移量。

**架构推论：** 「rstrip("\n") 而非 strip()」保留 token 内的空白字符，兼容 WordPiece 前缀空格。

**架构推论：** 「vocab.txt 可选」让同一套代码兼容「带独立词表」与「只带 tokenizer.json」两种模型包。

**架构推论：** 「反向映射重建」提供 id→token 的解释通道，但当前推理路径并不消费它——**是为调试/解码预留的旁路**。

**架构推论：** 「显式 UTF-8」让多语言词表在 Windows 等不同平台上行为一致。

**而有一处主核明显更强：** 主核的 `pg_class` / `pg_attribute` 有事务一致性与并发控制，**名称映射在并发 DDL 下仍正确**；flashrank 的 `vocab` 是进程内单次构建的可变字典，**没有版本概念，模型热更新时必须重建整个 Ranker**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `_load_vocab` | 词表加载方法 |
| `flashrank/Ranker.py` | `vocab_file` | 可选词表文件路径 |
| `flashrank/Ranker.py` | `vocab` | token→id 有序字典 |
| `flashrank/Ranker.py` | `ids_to_tokens` | id→token 反向映射 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [Hugging Face tokenizers 文档](https://huggingface.co/docs/tokenizers/index)

## 与主核 / AI 的关系

**`vocab = OrderedDict(...)` 对应主核的 `pg_class` / `relname` 名称解析。** PG 把关系名映射到 OID 再定位物理文件；flashrank 把 token 字符串映射到整数 id 再喂 ONNX。**都是「符号名 → 内部标识」的映射层**，且 flashrank 用 `OrderedDict` 保序，与 PG catalog 的排序扫描语义相似。

**`ids_to_tokens` 反向映射对应主核的 `pg_get_object_address` / 反向查找。** PG 能从 OID 反查对象名，flashrank 从 id 反查 token——**双向映射是「可解释性」的基础**。不过源码里 `ids_to_tokens` 构建后并没有被 `rerank` 用到，**它是为调试或未来解码准备的旁路数据**。

**`vocab.txt` 的可选检查对应主核的 `try_relation_open` 风格。** `if vocab_file.exists():` 才加载——**有就用、没有就跳过，不报错**。主核里很多路径也是「对象不存在则走默认分支」，而不是硬失败。区别在于 PG 会记录对象不存在的原因，flashrank 静默跳过。

**逐行 `readlines()` + `rstrip("\n")` 对应主核的文本解析纪律。** 词表文件一行一个 token，`rstrip("\n")` 去掉换行但保留其他空白——**词表里的 token 可能包含空格字符（如 `##ing` 前的空格），不能粗暴 `strip()`**。主核的 COPY 文本解析同样对分隔符与空白极其谨慎。

对 agent 工程最直接的价值有五条。其一，**映射要双向**：token→id 用于推理，id→token 用于解释。其二，**可选文件要静默降级**：`vocab.txt` 不存在不影响主流程。其三，**保序有语义**：`OrderedDict` 让行号等于 id，与训练时一致。其四，**换行处理要精准**：只 `rstrip("\n")`，不误删 token 内的空白。其五，**旁路数据要注明用途**：`ids_to_tokens` 当前未使用，应有注释说明意图。
