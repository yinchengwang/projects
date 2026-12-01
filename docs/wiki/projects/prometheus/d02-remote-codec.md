---
project: prometheus
feature: remote-codec
title: 远端存储编解码
page_type: feature
schema_version: 1
refs:
  - path: ./storage/remote/codec.go
    symbols: [Encode]
---
## 一句话职责

`storage/remote/codec.go`（1043 行）是 Prometheus 与远端存储之间的「协议边界层」：把内部 `storage.SeriesSet` / `labels.Matcher` 转成 protobuf 消息（`ToQuery`、`ToQueryResult`、`EncodeReadResponse`），也把远端响应转回内部迭代器（`FromQueryResult`、`FromLabelMatchers`、`NewChunkedSeriesSet`）。manifest 为这篇页声明的锚点符号是 `Encode`，在文件内的真实出处是 `EncodeReadResponse` 的注释「EncodeReadResponse writes a remote.Response to a http.ResponseWriter」与实现里的 `compressed := snappy.Encode(nil, data)`——这正好点出编解码的两层：proto.Marshal 负责结构化，snappy 负责压缩。它不负责本地 TSDB 的块管理，不负责抓取，也不发起 HTTP 请求（请求/流式 reader 在 `client.go`、`read_handler.go`）。

## 机制是什么

文件开头定义三类常量：`decodeReadLimit = 32 * 1024 * 1024`（注释：`decodeReadLimit is the maximum size of a read request body in bytes`）、`pbContentType = "application/x-protobuf"`、`jsonContentType = "application/json"`。`HTTPError{msg, status}` 让编解码层能把「exceeded sample limit (%d)」映射成 HTTP 400，而 read_handler 用 `errors.AsType[HTTPError](err)` 决定回什么状态码。

写方向的「编码」由两条路径组成。普通 remote read：`EncodeReadResponse(resp, w)` 先 `proto.Marshal(resp)`，再 `snappy.Encode(nil, data)`，最后 `w.Write(compressed)`；调用方 `read_handler.remoteReadSamples` 会先设置 `Content-Type: application/x-protobuf` 与 `Content-Encoding: snappy`。`ToQueryResult(ss, sampleLimit)` 则是把 `SeriesSet` 展平成 proto 的循环：每个 series 复用同一个 `chunkenc.Iterator`（`iter = series.Iterator(iter)`），按 `ValFloat` / `ValHistogram` / `ValFloatHistogram` 分支生成 `prompb.Sample` 或 `prompb.Histogram`（分别走 `prompb.FromIntHistogram` / `prompb.FromFloatHistogram`），`numSamples++` 后检查 `sampleLimit`，超限返回 `HTTPError{status: http.StatusBadRequest}`；每个 series 的标签通过 `prompb.FromLabels(series.Labels(), nil)` 转成 `[]prompb.Label`。

流式路径 `StreamChunkedReadResponses` 走 `STREAMED_XOR_CHUNKS`：它期望 `ChunkSeriesSet` 返回已填充的 chunk，把每个 chunk 包成 `prompb.Chunk{MinTimeMs, MaxTimeMs, Type: prompb.Chunk_Encoding(chk.Chunk.Encoding()), Data: chk.Chunk.Bytes()}`，按 `maxBytesInFrame` 切帧，注释「Send at most one series per frame; series may be split over multiple frames according to maxBytesInFrame」；每帧都 `resp.PooledMarshal(marshalPool)` 后写入流，注释强调「The Write() has consumed b, so it is safe to return to the pool.」帧大小计算会先扣掉所有 label 的 `Size()`，并承认「minor inaccuracy of max bytes per frame. The inaccuracy will be max of full chunk size.」。

解码方向同样成对。`DecodeReadRequest` 用 `io.LimitReader(r.Body, decodeReadLimit)` 限制读取，`snappy.DecodedLen(compressed)` 先算出解压后长度并在超过 `decodeReadLimit` 时拒绝（防止解压炸弹），再 `snappy.Decode` + `proto.Unmarshal`。`FromQueryResult(sortSeries, res)` 逐条 `validateLabelsAndMetricName`（校验 label 名、值合法性、重复名），用 `labels.NewScratchBuilder(0)` 构造 labelset，`sortSeries` 时按 `labels.Compare` 排序。`NewChunkedSeriesSet` 返回的 `chunkedSeriesSet` 用 `chunkedSeriesIterator` 在多条 `prompb.Chunk` 上滑动：`Next` 跳过 `atT > maxt` 并直接清空 `it.chunks` 让后续调用快速返回，`Seek(t)` 用 `sort.Search` 找第一个 `MaxTimeMs >= t` 的 chunk，每个 chunk 通过 `chunkenc.FromData(chunkenc.Encoding(chunk.Type), chunk.Data)` 重建为本地迭代器。OTLP 入口 `DecodeOTLPWriteRequest` 按 `Content-Type` 在 proto 与 JSON 间分派，只接受 `gzip` 或空 `Content-Encoding`，其余报「unsupported compression」。

## 怎么实现的

读请求从内部到线上的第一步是 `ToQuery(from, to, matchers, hints)`：它先 `ToLabelMatchers` 把 `labels.Matcher` 按 `MatchEqual/NotEqual/Regexp/NotRegexp` 映射成 `prompb.LabelMatcher_EQ/NEQ/RE/NRE`，默认分支返回 `errors.New("invalid matcher type")`；随后把 `storage.SelectHints` 的 `Start/End/Step/Func/Grouping/By/Range` 逐项塞进 `prompb.ReadHints`。反向的 `FromLabelMatchers` 做镜像映射，并调用 `labels.NewMatcher` 重新构造，任何一步失败都返回错误而非 panic。`MergeLabels(primary, secondary)` 与 `mergedLabelsInto` 实现两个「已排序 proto label 数组」的归并，注释指出 `dst must not alias primary or secondary`，冲突时优先 `primary`——read_handler 用它把外部标签合并进每个 series。

`ToQueryResult` 的限制检查发生在样本级：`if sampleLimit > 0 && numSamples > sampleLimit` 立即返回错误，且 `numSamples` 是跨所有 series 累计的；`warning` 与 `ss.Err()` 被原样带回，让远端读到本地存储的部分错误。`FromQueryResult` 则先验证再构造，避免远端恶意/错误的标签污染本地标签模型；`validateLabelsAndMetricName` 的注释写明「validates the label names/values and metric names returned from remote read, also making sure that there are no labels with duplicate names」。

`concreteSeries` / `concreteSeriesSet` 是把普通 proto 样本包装成 `storage.Series` 的适配层；`concreteSeriesIterator` 维护 `idx`、`valType`、`noTS = int64(math.MaxInt64)`，并支持 `AtHistogram` / `AtFloatHistogram` 的零拷贝式转发。流式版本 `chunkedSeriesIterator` 不解压所有 chunk，而是按需 `resetIterator()`：先用 `chunkenc.FromData` 解码当前 chunk 得到一个 `chunkenc.Iterator`，再逐点过滤 `[mint, maxt]`；`Seek` 用二分定位 chunk 后线性扫描，注释明确「we exhaust this iterator so follow-up calls to Next or Seek return fast」，把越界扫描的代价一次性归零。

编码侧的内存纪律值得单独看：`StreamChunkedReadResponses` 的 `lbls` 在 series 间复用，注释警告「lbls is reused across series, so every frame referencing it must be marshalled before the next iteration」；`resp.PooledMarshal(marshalPool)` 用池化缓冲序列化，写入后立刻 `marshalPool.Put(&b)`；`chks = chks[:0]` 与 `frameBytesLeft = maxDataLength` 在每帧后重置。`DecodeWriteRequest` / `DecodeWriteV2Request` 则更直接：`io.ReadAll` → `snappy.Decode` → `proto.Unmarshal`，分别产出 `prompb.WriteRequest` 与 `writev2.Request`，注释说明它们也被 `documentation/examples/remote_storage` 复用。

## 关键取舍

**源码事实：** `storage/remote/codec.go`（1043 行）`decodeReadLimit = 32 * 1024 * 1024`，注释「decodeReadLimit is the maximum size of a read request body in bytes」；`EncodeReadResponse` 注释「writes a remote.Response to a http.ResponseWriter」，实现 `compressed := snappy.Encode(nil, data)`。

**源码事实：** `DecodeReadRequest` 先 `snappy.DecodedLen(compressed)` 再检查 `decodedLen > decodeReadLimit`，错误文案「snappy: decoded length %d exceeds limit %d」。`StreamChunkedReadResponses` 注释「Send at most one series per frame; series may be split over multiple frames according to maxBytesInFrame.」「The Write() has consumed b, so it is safe to return to the pool.」「We are fine with minor inaccuracy of max bytes per frame. The inaccuracy will be max of full chunk size.」`chunkedSeriesIterator.Next` 里越界时 `it.chunks = nil // Exhaust this iterator so follow-up calls to Next or Seek return fast.`

**架构推论：** 其一，解码前先查解压后长度，把 zip-bomb 拒绝在分配之前。其二，流式读只传 chunk 字节，避免把压缩样本展开成 proto 样本再重编码，节省 CPU 与带宽。其三，池化 marshal 缓冲与复用 label 切片把每帧分配压到最低，代价是必须严格遵守「写完即归还」的生命周期。其四， proto 与内部模型之间逐字段验证， mismatched type 返回错误而不是静默丢弃。其五，按 sample 计数的 sampleLimit 在编码侧执行，远端读到的是已经被截断的错误响应而非部分数据。

而有一处主核明显更强：**主核 `engine/db/` 的 `COPY` / wire protocol 有完整且版本化的类型系统、`pg_stat_progress_copy` 进度视图与 `pg_stat_io` 的读写统计；Prometheus 的 remote codec 用 protobuf + snappy，虽然紧凑，但帧大小允许「一个 chunk 的误差」，也没有协议级进度/错误定位视图**——一旦 `unrecognized value type` 或 `invalid matcher type` 出现，只能靠日志反查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `storage/remote/codec.go` | `Encode` / `EncodeReadResponse` | proto.Marshal + snappy 编码（1043 行） |
| `storage/remote/codec.go` | `DecodeReadRequest` | 带大小上限的请求解码 |
| `storage/remote/codec.go` | `ToQuery` / `ToQueryResult` | 查询与样本到 proto 的转换 |
| `storage/remote/codec.go` | `FromQueryResult` | proto 响应回内部 SeriesSet |
| `storage/remote/codec.go` | `StreamChunkedReadResponses` | XOR chunk 流式分帧 |
| `storage/remote/codec.go` | `chunkedSeriesIterator` | 按需解压与范围裁剪 |
| `storage/remote/codec.go` | `ToLabelMatchers` / `MergeLabels` | matcher 映射与外部标签归并 |
| `storage/remote/codec.go` | `DecodeOTLPWriteRequest` | OTLP proto/JSON 双格式入口 |

## 参考

- [Prometheus 源码：storage/remote/codec.go](https://github.com/prometheus/prometheus/blob/main/storage/remote/codec.go)
- [Prometheus 文档：Remote read](https://prometheus.io/docs/prometheus/latest/configuration/configuration/#remote_read)
- [Prometheus remote storage protobuf 定义](https://github.com/prometheus/prometheus/blob/main/prompb/remote.proto)
- [Snappy 压缩格式](https://github.com/google/snappy)

## 与主核 / AI 的关系

Prometheus 的 remote codec 对应主核 `engine/db/` 的 **wire protocol + 批量导入导出适配层**：`EncodeReadResponse` 的 `proto.Marshal` + `snappy.Encode` ≈ 主核把 tuple 序列化进网络缓冲区；`decodeReadLimit` + `DecodedLen` 检查 ≈ 主核对超长报文的协议级拒绝；`ToQueryResult` 的 sampleLimit ≈ `pg_stat_progress_copy` 背后的行数上限与 `statement_timeout`；`chunkedSeriesIterator` 的按需解压 ≈ 主核 TOAST 的惰性 detoast；`MergeLabels` 的外部标签优先 ≈ 主核视图/权限层对系统列的覆盖规则。**具体对照**：`prompb.Label` 数组 ≈ 主核 tuple 的 attribute 序列；`prompb.Chunk.Data` ≈ 主核页内压缩字节；`HTTPError.Status()` ≈ 主核把内部 `E_*` 错误码映射为 `DB_E_*`。**主核更强的一处是协议的可观测性与版本演进**：主核有 `pg_stat_io` / `pg_stat_progress_copy`，而 Prometheus 的帧大小允许一个 chunk 的误差且缺少逐帧诊断。

对 agent 工程有五条启示。其一，**解码前先查解压后大小**：agent 接收外部大 payload 时先做长度上界检查。其二，**流式传输优先传压缩块**：agent 传输大上下文时避免展开再重编码。其三，**池化缓冲必须写清生命周期**：agent 复用 buffer 要有「写完即归还」的纪律。其四，**协议边界逐字段验证**：agent 的插件消息不要信任上游标签/类型。其五，**限制放在编码侧**：agent 的响应应在序列化前就执行条数/体积上限。
