---
project: flashrag
feature: generator
page_type: feature
schema_version: 1
title: 生成器与推理后端
refs:
  - path: ./flashrag/generator/generator.py
    symbols: [BaseGenerator, EncoderDecoderGenerator, VLLMGenerator, HFCausalLMGenerator, FastChatGenerator]
---
## 一句话职责

`generator.py`（594 行）把四种完全不同的推理后端——HuggingFace `generate`、vLLM 的 `LLM.generate`、FastChat 的 `load_model`、以及编解码架构 T5/BART——统一到 `generate(input_list, **params) -> List[str]` 这一个方法名下；它只负责"把提示送进模型、把文本取回来"，**不负责检索、不负责提示模板拼装**。这一层的复杂度几乎全部来自"不同后端的参数语义不一样"：HF 要 `stopping_criteria` 对象，vLLM 要 `SamplingParams` 对象，二者对 `max_tokens` / `max_new_tokens` 的理解也不同。基类 `BaseGenerator` 用了一个很少见但很关键的设计：`config` 是 **property + setter**，`update_config()` 分派到 `update_base_setting()` 与 `update_additional_setting()`，因此给 `generator.config = new_config` 赋值会**重新计算所有派生字段**而不重启进程。这让"同一进程里跑多组实验、只换配置"成为可能。`update_base_setting()` 固定读取 `generator_model`、`generator_model_path`、`generator_max_input_len`、`generator_batch_size`、`device`、`gpu_num`、`generation_params` 七个键；`update_additional_setting()` 在基类里是 `pass`，由子类各写各的（`VLLMGenerator` 在这里算 `tensor_parallel_size`，`HFCausalLMGenerator` 在这里读 LoRA 路径）。`generate` 的 docstring 原文是「Get responses from the generater.」，`Args: input_list: it contains input texts, each item represents a sample.`——注意拼写 `generater` 是源码原样。这个方法在每个子类里都重新实现，没有共用骨架。

职责边界可以从"它不做什么"来界定：它不决定提示内容（`PromptTemplate` 负责），不参与检索与压缩，也不做评测（指标由 `Evaluator` 计算）；它只接受一个字符串列表，返回一个字符串列表，中间负责模型加载、批处理、参数归一、停止判断与结果解码。四条路径的共同契约正是 `generate(input_list) -> List[str]`，而 `return_scores` / `return_dict` / `return_raw_output` 这些可选开关则是"研究需求外泄"的产物——论文实验往往需要逐 token 概率、生成 token id 或原始对象，所以基类接口虽小，子类参数却不少。值得注意的是 `OpenaiGenerator`（`openai_generator.py`，151 行）并不继承 `BaseGenerator`，它自己实现了一套 `config` property + `update_config()` 的平行结构，并用 `asyncio.run_coroutine_threadsafe` 把异步调用包装成同步的 `generate()`——工厂里 `framework == 'openai'` 直接返回它，绕过了本文件。因此"生成器家族"实际有五条路径，其中四条在 `generator.py`、一条在 `openai_generator.py`，它们靠鸭子类型（都有 `generate`）而不是继承关系统一。这一点决定了上层调用代码可以完全不区分本地与 API 后端，但也意味着 config property 这类约定是靠复制粘贴维持的，而不是由基类强制。

## 机制是什么

生成器家族的机制是**"薄基类 + 三个横切关注点"**。

三个横切关注点分别是：**停止词**、**token 上限归一**、**LoRA**。

停止词在 HF 与 vLLM 两条路径上处理方式完全不同。HF 侧（`EncoderDecoderGenerator` 与 `HFCausalLMGenerator`）会检查 `if "stop" in generation_params`，然后延迟导入 `StopWordCriteria`，把 `stop_sym = generation_params.pop("stop")` 取出，构造 `stopping_criteria = [StopWordCriteria(tokenizer=..., prompts=input_list, stop_words=stop_sym)]` 再塞回 `generation_params["stopping_criteria"]`。vLLM 侧则相反——它把 `stop` 直接留给 `SamplingParams`，同时为 Llama3 补 EOS：`if "stop" in generation_params: generation_params["stop"].append("<|eot_id|>"); generation_params["include_stop_str_in_output"] = True`，否则 `generation_params["stop"] = ["<|eot_id|>"]`。`StopWordCriteria` 自己（`stop_word_criteria.py`）是个 `StoppingCriteria` 子类，docstring 写「A stopping criteria that halts the text generation process if any specified stop word is encountered.」，注释里还标了灵感来源 discuss.huggingface.co 与 outlines 项目。它的 `__call__` 有一个**容易误读的语义**：源码注释是「Stops if a stop word is found in *all* batch elements *and* the sequence length is a multiple of `check_every`」——只要有一个 batch 元素还没出现停止词，就 `return False` 继续生成，所以整个 batch 会被"最长的那个样本"拖住。

token 上限归一由 `flashrag/generator/utils.py` 的 `resolve_max_tokens(params, generation_params, prioritize_new_tokens)` 完成。它先写内层 `get_token_params(param_dict)` 做 `param_dict.pop("max_tokens", None), param_dict.pop("max_new_tokens", None)`，再写 `resolve_tokens(max_tokens, max_new_tokens)` 处理三种情况：任一为 `None` 就返回另一个；两者都存在且不同时按 `prioritize_new_tokens` 选一个并 `warnings.warn` 说明"用了谁"；两者相等就直接返回。外层先试 `params`，`final_max_tokens` 仍为 `None` 才试 `generation_params`，然后**无条件**把两个键都 pop 掉，最后只按 `prioritize_new_tokens` 回填 `max_new_tokens` 或 `max_tokens`。各子类传给它的开关不同：`EncoderDecoderGenerator` 与 `HFCausalLMGenerator` 传 `prioritize_new_tokens=True`（因为 HF 的 `generate` 用 `max_new_tokens`），`VLLMGenerator` 传 `False`（因为 vLLM 用 `max_tokens`）。

LoRA 在 vLLM 与 HF 侧的实现也不同。`VLLMGenerator.update_additional_setting()` 读 `generator_lora_path`，非空则 `use_lora = True`，构造 `LLM(...)` 时多传 `enable_lora=True, max_lora_rank=64`，生成时用 `LoRARequest("lora_module", 1, self.lora_path)`。`HFCausalLMGenerator` 则保存 `self.lora_path`、在 `__init__` 里 `if self.lora_path is not None: self.use_lora = True; self.model.load_adapter(self.lora_path)`——注意它用的是 `load_adapter`（需要 peft 挂载）而不是 `from_pretrained` 的 adapter 参数。

三个后端各自的"个性"值得单独记：`VLLMGenerator` 还会在 `update_additional_setting()` 里做张量并行度自适应——`if self.gpu_num != 1 and self.gpu_num % 2 != 0: self.tensor_parallel_size = self.gpu_num - 1 else: self.tensor_parallel_size = self.gpu_num`，即**奇数卡数退到偶数**，避免 vLLM 在奇数卡上分不均；`gpu_memory_utilization` 默认 0.85；`max_model_len` 直接用 `generator_max_input_len`。`FastChatGenerator` 继承 `HFCausalLMGenerator` 但重写 `_load_model()`，内层写了一个 `get_gpu_memory()`，遍历 `range(self.gpu_num)` 用 `torch.cuda.get_device_properties` 取总显存、`torch.cuda.memory_allocated` 取已用，算可用显存列表，当 `self.gpu_num > 1` 时取 `min(available_gpu_memory) * gpu_memory_utilization` 并格式化成 `"N GiB"` 传给 `fastchat.model.load_model` 的 `max_gpu_memory`。

`EncoderDecoderGenerator` 的独有机制是 FiD（Fusion-in-Decoder）。`update_additional_setting()` 只做一件事：`self.fid = self._config["use_fid"]`。一旦为真，构造时 `from flashrag.generator.fid import FiDT5` 并用 `FiDT5.from_pretrained`，`generate` 里走 `encode_passages(batched_prompts)`：注释写明 `# need size: [batch_size, passage_num, passage_len]`，对每个样本的 K 段文本分别 `padding='max_length'` 编码再 `torch.cat(passage_ids, dim=0)`，得到三维张量。生成时它还会**单独处理 token 上限**：`if 'max_new_tokens' in generation_params: max_new_tokens = generation_params.pop('max_new_tokens') else: max_new_tokens = 32`，并且强制传 `pad_token_id=self.tokenizer.pad_token_id, decoder_start_token_id=self.tokenizer.pad_token_id`。

## 怎么实现的

四条 `generate` 路径的实现细节决定了它们在研究实验中的实际行为。

`HFCausalLMGenerator._load_model()` 是四条里最直白的一条：`AutoModelForCausalLM.from_pretrained(self.model_path, torch_dtype="auto", device_map="auto", trust_remote_code=True)`，`device_map="auto"` 让 accelerate 自动分卡；随后 `model.eval()`，`AutoTokenizer.from_pretrained(..., trust_remote_code=True)`，关键两行是 `if "qwen" not in self.model_name: tokenizer.pad_token = tokenizer.eos_token` 与 `tokenizer.padding_side = "left"`——**左填充是 decoder-only 批量生成正确性的前提**，因为右侧 padding 会让生成从 pad 之后开始；而 Qwen 系自带 pad token 所以跳过。生成时它逐批 `with torch.inference_mode(): torch.cuda.empty_cache()`，编码用 `padding=True, truncation=True, max_length=self.max_input_len` 并 `.to(self.model.device)`，然后 `self.model.generate(**inputs, output_scores=True, return_dict_in_generate=True, **generation_params)`。**它总是请求 scores**，再用 `logits = torch.stack(outputs.scores, dim=1).softmax(-1)` 与 `generated_ids = generated_ids[:, inputs["input_ids"].shape[-1]:]` 算出每个生成 token 的概率，`gen_score = torch.gather(logits, 2, generated_ids[:, :, None]).squeeze(-1).cpu().tolist()`。这意味着即使调用方不要求分数，每步都要做一次 softmax——是为 `cal_gen_probs` 这类需要逐 token 概率的实验服务的设计。

从输出里"切掉提示"的手法也很特别：它不用 token 位置切片，而是分别解码 `generated_sequence` 与 `input_ids`，再按**字符长度**取 `new_text = text[prompt_length:]`，其中 `prompt_length = len(self.tokenizer.decode(input_ids, skip_special_tokens=True, ...))`。字符级切片在 BPE 分词下可能因为 `clean_up_tokenization_spaces=False` 与特殊 token 的差异产生偏移，这是源码里真实存在的隐患；但换来的是对不同后端的统一处理。之后若有停止词，它再对 `new_text` 做一次 `for sym in stop_sym: stop_index = new_text.find(sym)` 并取最小的 `lower_stop_index`，最后 `responses.append(new_text.strip())`。

`return_dict=True` 分支还做了对齐补零：若 `batch_generated_token_ids.shape[1] < generation_params["max_new_tokens"]`，就构造 `torch.zeros` 的 `padding_token_ids`（填 `self.tokenizer.pad_token_id`）与同形状的 `padding_token_logits`，`torch.cat(..., dim=1)` 补齐，保证所有样本的 token 序列长度一致——这对后续做 logit 对齐分析是必要的。Llama 系还有一处特判：`if "llama" in self.model_name.lower()` 时把 `tokenizer.eos_token_id` 与 `convert_tokens_to_ids("<|eot_id|>")` 一起塞进 `eos_token_id`，若用户已指定则 `.extend(...)`——这是 Llama3 有多个 EOS 的工程补偿。

`VLLMGenerator.generate()` 走的是另一套语义。它先把 `do_sample` 从参数里 `pop` 出来，`if not do_sample_flag: generation_params["temperature"] = 0`——**vLLM 没有 `do_sample`，用 temperature=0 表达贪心**。随后 `generation_params["seed"] = self._config["seed"]` 把可复现性交给 vLLM。`return_scores=True` 时若没指定 `logprobs` 就设 `generation_params["logprobs"] = 100`（因为构造 LLM 时已设 `max_logprobs = 32016`）。生成结果的处理分三档：`return_raw_output` 直接返回原始对象；否则若某个 prompt 有多个候选（`len(output.outputs) > 1`）返回候选列表，否则返回单条 `output.outputs[0].text`；`return_scores` 时再遍历 `single_output.logprobs`，对每步 `np.exp(list(score_dict.values())[0].logprob)` 取第一个候选 token 的概率。

`FastChatGenerator._load_model()` 的内层 `get_gpu_memory()` 是四个实现里唯一做"显存探测"的：它 `for gpu_id in range(self.gpu_num)` 用 `torch.cuda.device(gpu_id)` 上下文，取 `torch.cuda.get_device_properties(device).total_memory / (1024**3)` 与 `torch.cuda.memory_allocated() / (1024**3)` 相减得到每卡可用 GiB。当 `gpu_num > 1` 时 `max_gpu_memory = str(int(min(available_gpu_memory) * gpu_memory_utilization)) + "GiB"`，交给 `load_model(..., num_gpus=self.gpu_num, max_gpu_memory=max_gpu_memory, load_8bit=False, cpu_offloading=False, debug=False)`。注意 `load_model` 之后它又执行了一次 `AutoTokenizer.from_pretrained(...)` 覆盖局部变量 `tokenizer`——`fastchat` 返回的 tokenizer 被丢弃，这是一处可疑但真实存在的重复加载。

`EncoderDecoderGenerator.generate()` 的正常路径（非 FiD）与 HF 因果路径几乎一致，差别只在 `generate` 的默认参数不同（T5/BART 不支持 `output_scores` 那套），以及 FiD 路径的 `encode_passages` 会产出 `[batch_size, passage_num, passage_len]` 的三维输入。它把 `padding='max_length'` 而不是 `padding=True`，因此每段 passage 都补齐到 `self.max_input_len`——**内存开销固定且可预测**，这是为 FiD 的固定形状张量拼接服务的。

## 关键取舍

**源码事实：** `flashrag/generator/generator.py`（594 行）定义 `BaseGenerator`（18–59 行，docstring「`BaseGenerator` is a base object of Generator model.」，`config` 是 property + setter，`update_config()` 分派 `update_base_setting` / `update_additional_setting`，`generate` docstring「Get responses from the generater.」）；`EncoderDecoderGenerator`（62–169 行，`update_additional_setting` 只设 `self.fid`，FiD 注释 `# need size: [batch_size, passage_num, passage_len]`，`padding='max_length'`，FiD 分支默认 `max_new_tokens = 32` 并传 `decoder_start_token_id`）；`VLLMGenerator`（172–286 行，`update_additional_setting` 里 `if self.gpu_num != 1 and self.gpu_num % 2 != 0: self.tensor_parallel_size = self.gpu_num - 1`，`gpu_memory_utilization` 默认 0.85，构造传 `max_logprobs = 32016`，`do_sample` 用 `temperature = 0` 表达，Llama3 补 `<|eot_id|>`）；`HFCausalLMGenerator`（289–517 行，`_load_model` 用 `device_map="auto"`，`if "qwen" not in self.model_name: tokenizer.pad_token = tokenizer.eos_token`，`padding_side = "left"`，字符级切提示 `new_text = text[prompt_length:]`，`add_new_tokens` 注释「we should avoid using the function resize_token_embeddings() because this function will also change the lm_head of the model」）；`FastChatGenerator`（539–594 行，内层 `get_gpu_memory()` 用 `get_device_properties` 与 `memory_allocated` 算可用显存）；`flashrag/generator/utils.py` 的 `resolve_max_tokens` 先试 `params` 再试 `generation_params`，无条件 pop 两个键后按 `prioritize_new_tokens` 回填；`stop_word_criteria.py` 注释「Stops if a stop word is found in *all* batch elements *and* the sequence length is a multiple of `check_every`」。

**架构推论：** "config 是可重设的 property"让同一进程能换配置复用实例，但每次赋值都会重跑 `update_additional_setting`，对 `VLLMGenerator` 这类已经构造了 `LLM` 对象的类来说，配置切换只改变量不重建模型，留下不一致风险。

**架构推论：** "token 上限归一集中在 `resolve_max_tokens`"是必要的，因为 HF 与 vLLM 对 `max_tokens`/`max_new_tokens` 语义相反；但"先试 params 再试 generation_params"意味着调用方覆盖与配置默认的优先级隐含在函数里，不读源码无法确定。

**架构推论：** "字符级切提示"绕开了 token 边界问题，换来跨后端统一，但代价是与 tokenizer 的往返不一致可能悄悄丢字。

**架构推论：** "停止词批内同步"意味着一个 batch 里只要有一个样本没停止，整批继续生成到上限，浪费算力且让不同样本的实际生成长度不可控。

**而有一处主核明显更强：**「资源分配与失败要可观测」。 PostgreSQL 的 `pg_stat_activity` 能逐会话显示 `wait_event_type` / `wait_event`（等锁、等 IO、等 ClientRead），`pg_stat_database` 统计事务与缓冲区命中，`EXPLAIN (ANALYZE, BUFFERS)` 给出每个算子耗时；FlashRAG 的生成器只有 `trange(..., desc="Generation process: ")` 进度条，卡在显存不足、张量并行不均或批内停止词不同步时，用户拿不到任何结构化诊断——主核在这点上明显更强。

对 agent 工程最直接的五条启示。其一，**不同后端的参数语义要归一化函数**，别让调用方猜 `max_tokens` 谁优先。其二，**decoder-only 批量生成必须左填充**，这是正确性而非优化。其三，**显存/并行度自适应要写成显式规则**（奇数卡退偶数），别靠试错。其四，**停止词判断要考虑批内独立**，否则整体延迟被最慢样本支配。其五，**资源等待与失败要可查询**，agent 调用长耗时推理时最需要"现在卡在哪"。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/generator/generator.py` | `BaseGenerator` | 生成器基类（可重设 config / 派生字段分派） |
| `./flashrag/generator/generator.py` | `EncoderDecoderGenerator` | T5/BART 编解码生成，含 FiD 三维输入路径 |
| `./flashrag/generator/generator.py` | `VLLMGenerator` | vLLM 后端，张量并行自适应 + LoRA |
| `./flashrag/generator/generator.py` | `HFCausalLMGenerator` | HF 因果 LM，左填充 + 逐 token 概率 |
| `./flashrag/generator/generator.py` | `FastChatGenerator` | FastChat 后端，按可用显存算 `max_gpu_memory` |
| `./flashrag/generator/stop_word_criteria.py` | `StopWordCriteria` | 批内全命中才停止的 `StoppingCriteria` |
| `./flashrag/generator/utils.py` | `resolve_max_tokens` | `max_tokens` / `max_new_tokens` 归一化 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 生成器源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/generator/generator.py)
- [HuggingFace generate 文档](https://huggingface.co/docs/transformers/main_classes/text_generation)
- [vLLM SamplingParams 文档](https://docs.vllm.ai/en/latest/dev/sampling_params.html)

## 与主核 / AI 的关系

生成器层管的是"把一份输入送进一个昂贵的外部件，等它返回"。主核（`engine/db/`）在管理昂贵资源（buffer pool 页、WAL 缓冲、并行 worker）时，把纪律写进了系统视图与等待事件里。

**其一，批大小与显存自适应对应 buffer pool 的页预算。** `VLLMGenerator` 用 `gpu_memory_utilization = 0.85` 与 `tensor_parallel_size` 自适应，`FastChatGenerator` 用 `min(available_gpu_memory) * gpu_memory_utilization` 估单卡上限；与 PG 依据 `shared_buffers` 划分内存、依据 `max_parallel_workers` 控制并发同构。PG 用 `pg_settings` 与 `pg_stat_bgwriter` 让预算与实际使用可对比，FlashRAG 的预算是构造时一次性算好的。

**其二，停止词批内同步对应 PG 的并行 worker 同步。** `StopWordCriteria` 要所有 batch 元素都出现停止词才整体停，与 PG 并行查询要等所有 worker 完成才能聚合同构；PG 用 `pg_stat_activity.wait_event` 显示每个 worker 在等什么，FlashRAG 只能看着进度条等最慢样本。

**其三，按字符切提示对应 PG 的元组投影。** 用 `len(tokenizer.decode(input_ids))` 截断再取生成部分，与 PG 用 tuple descriptor 精确投影出列值相比精度差一层——PG 从不按"字节偏移"猜列边界。

**其四，LoRA 挂载对应 PG 的扩展加载。** `HFCausalLMGenerator.load_adapter` 与 `VLLMGenerator.LoRARequest` 都是"在基础能力上挂一个可替换增量"，与 PG 的 `CREATE EXTENSION` / `shared_preload_libraries` 同构；PG 有 `pg_available_extensions` 可查谁装了、谁在跑，FlashRAG 只在构造时读一次配置键。

**其五，`update_config` 重算对应 PG 的 `ALTER SYSTEM`。** 改配置立刻重算派生字段，与 `pg_reload_conf()` 让部分参数即时生效同构；但 PG 用 `pending_restart` 明确区分"立即生效"与"必须重启"，FlashRAG 把两者混在一个 setter 里。

对 agent 工程最直接的价值有五条。其一，**后端参数语义要归一**，agent 不应猜 `max_tokens` 谁优先。其二，**并行度要有显式的取整规则**，避免资源分配不均。其三，**昂贵动作要有等待事件**，agent 长调用时要能报告"在等什么"。其四，**增量能力（LoRA/扩展）要有清单可查**，而不是只看配置键。其五，**立即生效与需重建要区分**，配置变更的影响面要写进接口。
