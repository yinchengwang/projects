---
project: flashrank
feature: model-download
title: 流式下载与解压
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [_download_model_files, iter_content, extractall, raise_for_status]
---
## 一句话职责

用 requests 流式拉取模型 zip、边下边显示进度，解压到缓存目录后删掉临时包。

## 机制是什么

**`_download_model_files`（第 86–105 行）是整个项目里唯一的网络 I/O 方法**，完整结构是「拼 URL → 流式 GET → 分块写盘 → 解压 → 清理」五步：

```python
local_zip_file = self.cache_dir / f"{model_name}.zip"
formatted_model_url = model_url.format(model_name)

with requests.get(formatted_model_url, stream=True) as r:
    r.raise_for_status()
    total_size = int(r.headers.get('content-length', 0))
    with open(local_zip_file, 'wb') as f, tqdm(desc=local_zip_file.name,
            total=total_size, unit='iB', unit_scale=True, unit_divisor=1024) as bar:
        for chunk in r.iter_content(chunk_size=8192):
            size = f.write(chunk)
            bar.update(size)

with zipfile.ZipFile(local_zip_file, 'r') as zip_ref:
    zip_ref.extractall(self.cache_dir)
os.remove(local_zip_file)
```

**第一步拼路径与 URL。** `local_zip_file = self.cache_dir / f"{model_name}.zip"`——**zip 放在缓存根目录，文件名就是模型名**（如 `/tmp/ms-marco-TinyBERT-L-2-v2.zip`）；`formatted_model_url = model_url.format(model_name)` 把模型名填进 HF 地址模板。

**第二步是流式 GET。** `requests.get(..., stream=True)` 让响应体不一次性载入内存；`with ... as r` 用上下文管理器保证连接关闭。**`r.raise_for_status()` 是第一个动作**——HTTP 4xx/5xx 当场抛 `HTTPError`，不会继续写文件。

**第三步是分块写盘 + 进度条。** `total_size = int(r.headers.get('content-length', 0))` 从响应头读总大小（缺失时为 0）；`tqdm(desc=local_zip_file.name, total=total_size, unit='iB', unit_scale=True, unit_divisor=1024)` 配出人类可读的进度条；`iter_content(chunk_size=8192)` 每次读 8KB，`f.write(chunk)` 落盘后 `bar.update(size)` 推进进度。**用 `with` 同时管住文件句柄和 tqdm，两者都会自动关闭**。

**第四步解压。** `zipfile.ZipFile(local_zip_file, 'r')` 打开 zip，`zip_ref.extractall(self.cache_dir)` 把内容解到缓存根目录。**注意解压目标是 `cache_dir` 而不是 `model_dir`**——说明 zip 内部自带 `model_name/` 这一层目录，解压后自然形成 `cache_dir/model_name/...` 结构，与 `_prepare_model_dir` 里的 `model_dir = cache_dir / model_name` 对上。

**第五步清理。** `os.remove(local_zip_file)` 删掉临时 zip。**缓存里最终只留解压后的模型目录，不留下载包**。

## 怎么实现的

**整个方法没有返回值，也没有显式错误处理。** 网络错误、HTTP 错误、磁盘写失败、zip 损坏都会以异常形式上抛给调用方（最终来自 `Ranker.__init__` → `_prepare_model_dir`）。**没有重试、没有断点续传、没有校验和验证**——这是「超轻量」定位下的刻意简化。

**`content-length` 缺失的降级很自然。** `r.headers.get('content-length', 0)` 拿到 0 时，tqdm 的 `total=0` 会显示已下载字节数而非百分比。**不会因为缺响应头而崩**。

**`iter_content` 的块大小是 8192 字节（8KB）。** 这是个偏保守的值——更大的块（如 64KB）通常吞吐更高，但 8KB 对 4MB–4GB 的模型都能工作且不占内存。**`bar.update(size)` 用实际写入字节数推进进度**，与 `chunk_size` 解耦。

**zip 文件名与模型名一致，但内部文件名来自注册表。** 例如默认模型下载 `ms-marco-TinyBERT-L-2-v2.zip`，解压出 `flashrank-TinyBERT-L-2-v2.onnx`（来自 `model_file_map` 的值）以及 tokenizer 配套文件。**下载层用模型名、解压层用注册表文件名，两层命名各司其职**。

**HTTP 源在 `Config.py` 里。** `model_url` 来自 `urljoin(hf_endpoint, 'prithivida/flashrank/resolve/main/{}.zip')`，`hf_endpoint` 可被环境变量覆盖。**这个设计让下载方法本身与具体域名解耦**——它只拿到一个 URL 模板。

## 关键取舍

**源码事实：** `flashrank/Ranker.py` 的 `_download_model_files`（86–105 行）用 `requests.get(formatted_model_url, stream=True)`、`r.raise_for_status()`、`r.headers.get('content-length', 0)`、`tqdm(..., unit='iB', unit_scale=True, unit_divisor=1024)`、`r.iter_content(chunk_size=8192)`、`zip_ref.extractall(self.cache_dir)` 与 `os.remove(local_zip_file)`，全程无返回值、无重试、无校验和。

**架构推论：** 「流式 + 8KB 分块」让 4GB GGUF 模型也能在不爆内存的前提下下载。

**架构推论：** 「raise_for_status 前置」让 HTTP 错误在写盘前暴露，不留半截文件。

**架构推论：** 「tqdm 进度条」是长操作的基本可观测性，`content-length` 缺失时自然降级。

**架构推论：** 「解压到 cache_dir 而非 model_dir」依赖 zip 内部自带模型名目录，这是与 `model_dir` 布局的隐式契约。

**架构推论：** 「无校验和、无重试」把可靠性责任交给 HTTP/TLS 与调用方，换来了极简实现。

**而有一处主核明显更强：** 主核的 `COPY FROM` 与 WAL 有完整的事务语义与错误恢复，**中途失败不会留下半写入的可见数据**；flashrank 的下载若中途异常，已写的 zip 会残留，下次 `_prepare_model_dir` 检查 `model_path.exists()` 仍为假（因为没解压），会重新下载覆盖——**虽能自愈，但空间与带宽有浪费**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `_download_model_files` | 下载解压方法 |
| `flashrank/Ranker.py` | `iter_content` | 分块读取响应 |
| `flashrank/Ranker.py` | `extractall` | 解压 zip 到缓存 |
| `flashrank/Ranker.py` | `raise_for_status` | HTTP 错误检查 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [requests 流式下载文档](https://requests.readthedocs.io/en/latest/user/advanced/#streaming-requests)

## 与主核 / AI 的关系

**`iter_content(chunk_size=8192)` 对应主核 `COPY FROM` 的分块读取。** PG 的 COPY 不会一次性把整个文件读进内存，而是按 buffer 分批解析；flashrank 用 8192 字节的块流式写盘，配 `tqdm` 显示进度。**差别是：PG 的分块有 WAL 与错误恢复语义，flashrank 的写入中途失败会留下半截 zip**。

**`tqdm` 进度条对应主核 `VACUUM VERBOSE` / `CREATE INDEX` 的进度反馈。** PG 的 `pg_stat_progress_vacuum` / `pg_stat_progress_create_index` 让长操作可观测；flashrank 用 `tqdm(desc=..., total=total_size, unit='iB', unit_scale=True, unit_divisor=1024)` 在终端显示进度。**`content-length` 为 0 时 total=0，进度条会退化为未知总量模式**——这是 HTTP 头缺失时的自然降级。

**`raise_for_status` 对应主核的错误传播纪律。** `_download_model_files` 在 `with requests.get(...) as r:` 里第一件事就是 `r.raise_for_status()`，**HTTP 4xx/5xx 当场抛异常，不继续写文件**。主核里 `ereport(ERROR, ...)` 会中止当前事务，不会把部分结果留下——**意图一致：错误要早暴露**。但 flashrank 没有事务，异常前若已创建 zip 文件则残留。

**`extractall` + `os.remove` 对应主核的临时文件清理纪律。** zip 解压到 `cache_dir` 后立即删除临时包，**避免缓存里同时存在 zip 与解压目录占双倍空间**。主核里 `pg_temp` 临时文件在事务结束时清理，两者都是「中间产物不留痕」。

对 agent 工程最直接的价值有五条。其一，**大文件下载必须流式**：`stream=True` + `iter_content` 避免内存爆炸。其二，**HTTP 状态要早检查**：`raise_for_status` 在写盘之前拦住错误。其三，**长操作要有进度反馈**：tqdm 让下载可观测。其四，**临时产物要清理**：解压后删 zip 节省空间。其五，**下载要有校验**：当前没有 checksum 校验，zip 损坏只能靠解压失败发现——这是可改进点。
