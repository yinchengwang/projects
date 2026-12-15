---
project: typesense
feature: geo-point-distance-sort
title: 地理点过滤与距离排序：S2 词项筛出候选，打包整数与哨兵值完成精排
page_type: feature
schema_version: 2
refs:
  - path: include/field.h
    symbols: [GeoPoint, pack_lat_lng, unpack_lat_lng, distance, EARTH_RADIUS, METER_CONVERT, sort_by, exclude_radius, geo_precision]
  - path: src/index.cpp
    symbols: [compute_sort_scores, do_filtering, populate_sort_mapping, geo_sentinel_value, float_to_in64_t]
  - path: include/index.h
    symbols: [geo_sentinel_value, geo_array_index, geopoint_index]
  - path: src/collection.cpp
    symbols: [validate_and_standardize_sort_fields, sort_field_std]
  - path: src/collection_manager.cpp
    symbols: [parse_sort_by_str]
---

# 地理点过滤与距离排序：S2 词项筛出候选，打包整数与哨兵值完成精排

## 先讲个场景

一个「附近咖啡店」的搜索页，用户允许引擎在 5 公里内找店，并按距离从近到远排序。页面要在几十毫秒内回答两件事：哪些店在范围内、它们离我分别多远。难点在于文档里的位置是二维的经纬度对（比如 `[37.77, -122.42]`），而搜索引擎的倒排与排序结构天生只处理一维的整数键。怎么把二维位置变成可索引、可排序的东西，是这一页要回答的核心问题。

Typesense 的答案分两层。过滤层用 Google S2 几何库把经纬度点编码成一组 S2 词项，写文档时把词项塞进倒排，查询时用覆盖区域的词项去查倒排，先拿到一批「大概在范围内」的候选，再用 `query_region->Contains` 逐个精确判定。排序层则把一个经纬度对打包成一个 64 位整数：纬度乘一百万取整放在高 32 位、经度放在低 32 位；真实距离算出来是一个米数整数，直接塞进排序值数组参与排序。为了把「geo 排序位」与其他排序位区分开，代码用一个全局空的 `geo_sentinel_value` 作为哨兵指针——看到这个指针就知道该位要按距离解释，而不是去哈希表里取值。这一页把这两层的来龙去脉讲清楚。

## 一句话职责

地理能力由两处协作完成：`do_filtering` 用 S2 区域词项在 `geopoint_index` 上筛出近似候选，再用 `Contains` 精确过滤得到满足范围条件的 seq_id；`compute_sort_scores` 把每个候选的打包经纬度解出来算成米距离，套用 `exclude_radius` 与 `geo_precision` 规整后填入 sort 值，并用 `geo_sentinel_value` 标记这一位是 geo 距离而非普通数值。

## 机制是什么

### 二维位置的一维化：打包而非位交错

`GeoPoint::pack_lat_lng` 把经纬度打包进 `uint64_t`：先把 lat 与 lng 各乘 1000000 转成 `int32_t` 定点数，再把纬度放到高 32 位、经度放到低 32 位——`(uint64_t(ilat) << 32) | (uint64_t)(ilng & MASK_H32_BITS)`。这里要纠正一个常见误解：**源码用的不是位交错（bit-interleaving / Z-order）**，而是简单的高低位拼接。相近的经纬度数值接近，只是因为定点数本身接近，并不是因为交错编码保留了二维邻近性——跨纬度带时这种数值接近会失效。`unpack_lat_lng` 是逆操作：高 32 位还原纬度、低 32 位还原经度，各除以一百万，再交给 `S2LatLng::FromDegrees`。

### 为什么打包值不直接当排序键

既然打包后的整数能比较大小，为什么不直接拿它排序距离？因为整数大小反映的是「纬度优先、经度次之」的字典序，与到某个参考点的球面距离毫无关系。两个纬度相同、经度相差一度的点，打包值差一百万；两个纬度差一度、经度相同的点，打包值差四万亿——但它们的实际距离可能相近。所以打包值只是**存储格式**，真正排序前必须先解包成经纬度、算出到参考点的球面距离 `GeoPoint::distance`（它调用 S2LatLng 的 `GetDistance` 取弧度，再乘地球半径与换算系数得到米数），再拿米数去排。

### S2 词项：用一维倒排表达二维区域

写入地理点时，`index_field_in_memory` 用 `S2RegionTermIndexer` 的 `GetIndexTerms(point, "")` 把点编码成若干字符串词项，每个词项在 `geopoint_index[field][term]` 的向量里 push 这个 seq_id。查询范围（圆或多边形）时也用同一个 indexer 的 `GetQueryTerms(region, "")` 得到覆盖该区域的词项，逐个查倒排把候选 ID 汇总。这是把二维区域查询化归成一维词项查询的标准做法：区域内的点至少会共享覆盖该区域的某个词项，所以候选集不会漏掉真正命中的点——但会多包含一些「词项相同却实际在区域外」的点，因此必须再精判。

### 两阶段过滤：近似候选加精确判定

`do_filtering` 的地理分支拿到候选后，源码注释明确写着这些 ID 只是「approximately within query radius」。第二阶段用 `query_region->Contains` 逐个精判：单 geo 字段从 `sort_index[field]` 取出该 seq_id 的打包值，解包成 `S2LatLng` 再 `Contains`；geo 数组字段从 `geo_array_index` 取出该文档的打包数组，只要任意一个点落在区域内就算命中。只有精判通过的 ID 才用 `or_scalar` 并回 `result_ids`。这个「先粗后精」的两阶段，是 S2 词项索引与精确几何判定的分工——前者负责缩小候选规模，后者负责最终正确性。

### 排序哨兵：用指针身份标记 geo 位

`compute_sort_scores` 接收一个 `field_values` 数组，每个槽位指向一个 `seq_id -> int64_t` 的哈希表，或者指向某个全局哨兵对象。三个排序位分别可能是文本分、seq_id、geo 距离、字符串 rank 或普通数值。怎么区分？看指针身份：`field_values[i] == &geo_sentinel_value` 就说明第 i 位是 geo，此时 `scores[i] = geopoint_distances[i]`。`geo_sentinel_value` 本身是一个全局的空 `sparse_hash_map`，只用来当标记，不存任何数据。这种「用对象地址当标签」的手法避免了额外开一个类型枚举数组。

### 从打包值到排序值的三段变换

geo 排序值不是直接的距离。拿到解包后的球面距离 `dist`（米数整数）后，代码依次做三件事：若 `dist < exclude_radius`，直接把 dist 压成 0——半径内的点被视为同样近，不参与更细的排序；若 `geo_precision > 0`，把 dist 向上取整到 precision 的倍数——相邻的若干米被归入同一档，形成「粗粒度距离桶」；最后把算好的 dist 存进 `geopoint_distances[i]`，并把 `field_values[i]` 换成 geo 哨兵指针，让后续取分数时走距离分支。这三步把连续距离变成可控的离散排序值。

<figure class="wiki-viz" data-viz="typesense-geo-sort-sentinel" data-kind="space-scale" data-title="geo_sentinel_value 哨兵与真实距离值的区间分层"></figure>

## 数据结构长什么样

### GeoPoint 的打包布局

`GeoPoint::pack_lat_lng` 产出的 64 位整数分两半：位 63–32 是纬度的 32 位定点值（lat × 1e6，`int32_t`），位 31–0 是经度的低 32 位（lng × 1e6 后与 `MASK_H32_BITS = 0xffffffff` 相与）。源码注释特别提醒：int32_t 转 uint64_t 时高位会补 1，所以经度必须掩码，否则高位会污染纬度。解包时纬度用 `int32_t((packed >> 32) & MASK_H32_BITS)`、经度用 `int32_t(packed & MASK_H32_BITS)` 还原有符号定点数，再除以一百万。纬度和经度都是**定点数**，不是浮点位模式——这一点与数值字段的 `float_to_in64_t` 保序编码不同。

### sort_by 的 geo 字段

`include/field.h` 的 `struct sort_by` 除了 `name`、`order`，还有三个 geo 相关成员：`int64_t geopoint`（参考点的打包值）、`uint32_t exclude_radius`（排除半径，米）、`uint32_t geo_precision`（距离精度，米）。构造函数把这些字段初始化为 0。`sort_field_const` 命名空间里定义了字符串常量 `exclude_radius` 与 `precision`——注意常量名是 precision，但结构体成员叫 geo_precision。这三者一起描述了一条 geo 排序指令：以哪点为中心、半径内视为同距、距离按多少米分档。

### geopoint_index 与 geo_array_index

`geopoint_index` 是 `字段名 -> (S2 term -> vector<seq_id>)` 的二级映射，承担范围过滤的粗筛。`geo_array_index` 是 `字段名 -> (seq_id -> int64_t*)`，每个值是一个「首元素为长度、后面是打包坐标」的数组，专门为 geo 数组字段服务——数组的每个点都贡献 S2 词项，但精确判定时要按数组下标逐个解包。单 geo 字段不需要这个结构，因为它的打包值已经存在 `sort_index` 里了。三个结构在 `Index` 构造时按字段类型分别建立。

### geo_sentinel_value 与三个兄弟哨兵

`src/index.cpp` 文件顶部定义了四个全局空哈希表：`text_match_sentinel_value`、`seq_id_sentinel_value`、`geo_sentinel_value`、`str_sentinel_value`。它们类型相同（都是 `spp::sparse_hash_map<uint32_t, int64_t>`），但地址不同，于是地址本身就是「这一位是什么类型」的标签。`compute_sort_scores` 用一串 `if (field_values[i] == &xxx_sentinel_value)` 判定分支，命中 geo 分支时取 `geopoint_distances[i]`。这套设计用一个指针代替了类型枚举，代价是可读性依赖「认出这些全局对象」。

### 距离换算常量

`GeoPoint` 里有两个 constexpr：`EARTH_RADIUS = 3958.75`（英里）与 `METER_CONVERT = 1609.00`（英里到米的换算系数）。`distance` 方法先算 `a.GetDistance(b).radians()` 得到球面弧度，乘地球半径得英里，再乘换算系数得米，最后 `return dist * METER_CONVERT` 转成整数（函数返回 `int64_t`）。注意这里用的是近似地球半径与近似换算系数，不是 WGS84 精确椭球——对搜索排序的米级距离足够，但不是测地学精度。

### 排序指令里的字符串常量

`sort_field_const` 命名空间里定义了若干字符串常量，是解析排序表达式的关键字：`exclude_radius` 与 `precision` 用于 geo 参数，`text_match`、`seq_id` 用于特殊排序位，`asc`、`desc` 表示方向。`CollectionManager::parse_sort_by_str` 在解析 `location(...)` 时用 `StringUtils::begins_with(geo_parts[2], sort_field_const::exclude_radius)` 判断第三段是排除半径还是精度——注意这里匹配的是 "exclude_radius" 前缀，而精度常量是 "precision"。构造函数给 `sort_by` 的 geo 字段全填 0，意味着「没指定半径、没指定精度」时走默认路径：距离原样参与排序，不做归零或分档。

### 经纬度的输入形态

文档里的 geo 字段在 JSON 中是数组：`geopoint` 是 `[lat, lng]` 两个浮点数，`geopoint[]` 是 `[[lat,lng], [lat,lng]...]` 的二维数组。写入 `index_field_in_memory` 时，单 geo 取 `vector<double> latlong` 的 `[0]`、`[1]`，geo 数组取 `vector<vector<double>> latlongs` 逐个元素。查询侧 `do_filtering` 解析过滤值时用 `StringUtils::split(filter_value, parts, ",")`，圆形范围是 `x, y, radius, unit` 四段，多边形则是偶数个顶点坐标（末段是浮点说明是多边形）。输入形态的严格性保证了后续打包与区域构造不会歧义。

<figure class="wiki-viz" data-viz="typesense-geo-pack-layout" data-kind="struct-layout" data-title="geopoint 打包整数的经度纬度高低位布局"></figure>

## 怎么实现的

### 排序指令的解析：parse_sort_by_str

用户在查询串里写 `location(37.77, -122.42, exclude_radius: 1km):asc`，`CollectionManager::parse_sort_by_str` 负责解析。它先识别括号里的参数：`geo_parts` 按逗号切分，前两段是浮点经纬度，第三段可选，必须以 `sort_field_const::exclude_radius` 或 `precision` 开头。参数值形如 `20km` 或 `20 km`，代码取末两字符判单位，只接受 km 与 mi：km 乘 1000、mi 乘 1609.34 转成米。转换后检查必须为正数，否则返回 400。最后把经纬度用 `pack_lat_lng` 打包进 `sort_by.geopoint`，把米数填进 `exclude_radius` 或 `geo_precision`。

### 排序字段的槽位准备：populate_sort_mapping

`Index` 在检索前调 `populate_sort_mapping`（在同文件 3948 行附近的逻辑），遍历 `sort_fields_std` 填 `field_values[i]` 与 `sort_order[i]`。asc 对应 `sort_order = -1`，desc 对应 1——后面取分数时会按这个符号翻转。文本分、seq_id 分别指向各自的哨兵；字符串排序字段指向 `str_sentinel_value`；数值字段指向 `sort_index[field]`。 geo 字段有一个特殊分支：GEOPOINT_ARRAY 时 `field_values[i] = nullptr` 并把 i 记进 `geopoint_indices`（因为要用多值数组索引），单 GEOPOINT 时指向 `sort_index[field]` 并把 i 记进 `geopoint_indices`。

### compute_sort_scores 的距离计算

`compute_sort_scores` 对每个 `geopoint_indices` 里的 i 做距离计算：先把 `sort_fields[i].geopoint` 解包成参考点 `reference_lat_lng`。若 `field_values[i]` 非空（单 geo 字段），在哈希里 find 当前 seq_id，取打包值解包成 `S2LatLng`，算 `GeoPoint::distance`。若为空（geo 数组），到 `geo_array_index[field]` 取该文档的打包数组，逐个解包算距离取最小值。找不到坐标（optional 字段缺席）时 `dist` 保持初值 `INT32_MAX`——一个足够大的哨兵距离，让缺席文档的 geo 位排在末尾。

### 半径与精度的两段规整

算完 dist 后，先判 `dist < exclude_radius`：成立就把 dist 归零，半径内的所有点在这一位上相等，排序会退回到下一个排序字段——这正是「附近 N 米内不区分远近」的语义。再判 `geo_precision > 0`：把 dist 向上取整到 precision 的倍数，公式是 `dist = dist + precision - 1 - (dist + precision - 1) % precision`。这个公式等价于 `ceil(dist / precision) * precision`，把连续米数映射成离散档位，让排序结果对微小距离差不敏感。

### 哨兵替换与分数填充

规整后把 dist 写进 `geopoint_distances[i]`，并把 `field_values[i]` 赋成 `&geo_sentinel_value`——注释写得很清楚：「Swap (id -> latlong) index to (id -> distance) index」。此后同一批候选处理其他排序位时，这个槽位已经被换成哨兵。分数填充阶段按 `sort_fields.size()` 分三段（1、2、3 个排序字段）展开，每段内部一串 if 判断哨兵身份：geo 分支取 `geopoint_distances[i]`，文本分取 `max_field_match_score`，字符串取 `str_sort_index[...]->rank(seq_id)`，普通数值则 `field_values[i]->find(seq_id)`。最后若 `sort_order[i] == -1`（asc），把分数取负——因为 Topster 按分数大到小收，asc 要翻转符号。

### geo 数组过滤的精确兜底

单 geo 与 geo 数组在过滤阶段分道扬镳。单 geo 路径从 `sort_index.at(f.name)` 取该 seq_id 的打包值，解包后 `query_region->Contains(point)` 一次判定。geo 数组路径从 `geo_array_index.at(f.name)` 取打包数组，遍历 `li < latlngs[0]` 个坐标，任意一个 `Contains` 为真就置 `point_found` 并 break。两条路径产出的 `exact_geo_result_ids` 都用 `or_scalar` 并回主 `result_ids`。这种「数组只要有一个点命中即可」的语义，与写入期「每个点都贡献词项」是配套的——词项粗筛可能由任一点触发，精判自然也由任一点确认。

### 写入期的双份记录

`index_field_in_memory` 在处理 GEOPOINT 字段时，同时把点写进 `geopoint_index`（S2 词项倒排）和 `sort_index`（打包整数）两处——后者只在字段 `sort` 为真时写。GEOPOINT_ARRAY 则写进 `geopoint_index`、`geo_array_index`（打包数组），并且因为 `is_num_sortable` 的判断把 GEOPOINT_ARRAY 排除，不会写进 `sort_index`。这解释了为什么排序时 geo 数组走 `field_values[i] = nullptr` 分支去查 `geo_array_index`，而单 geo 走哈希查询分支。

### 与文本分、字符串排名的合成

geo 距离只是 `scores[3]` 数组里的一位。`compute_sort_scores` 算完后，`Topster` 按三维分数做字典序比较：先比 scores[0]，相等再比 scores[1]，再比 scores[2]。于是 `sort_by=location(...):asc,popularity:desc` 会先按距离排，距离相同的（exclude_radius 归零或 geo_precision 分档后）再按热度排。文本分位 `_text_match` 也参与其中——如果 geo 排在第一位，相关性就退到次要位置。理解这一点对调优很重要：geo 排序会「压扁」文本相关性，半径归零后尤其明显。

## 一次操作里数据怎么变

设参考点是旧金山 `(37.77, -122.42)`，排序指令 `location(37.77, -122.42, exclude_radius: 500, precision: 100):asc`，候选文档三篇，打包坐标解出的距离分别是 120 米、430 米、2000 米。

### 第一步：解析排序指令

`parse_sort_by_str` 把括号里的内容切成三段：纬度 37.77、经度 -122.42、参数 `exclude_radius: 500`。参数末两字符是数字不是 km/mi——源码在这种情况下用 unit 默认值处理（实际要求形如 `500m` 或 `1km`），我们假设写成 `exclude_radius: 1km`，解析得 1000 米；`precision: 100` 同理得 100 米。打包参考点 `geopoint = pack_lat_lng(37.77, -122.42)` 存进 `sort_by`。

### 第二步：槽位初始化

`populate_sort_mapping` 看到 location 字段类型是 GEOPOINT 且可排序，把 `field_values[0]` 指向 `sort_index["location"]`，把 0 记进 `geopoint_indices`，`sort_order[0] = -1`（asc）。此刻 scores[0] 还没算，槽位里是「id -> 打包坐标」的哈希。

### 第三步：算距离并规整

`compute_sort_scores` 解包参考点与每篇文档的打包值，用 `GeoPoint::distance` 得到 120、430、2000 米。逐篇套两段规整：`120 < 1000`（exclude_radius）成立，dist 归 0；430 同样归 0；2000 不归零，再套 precision 100 向上取整仍是 2000。得到 `geopoint_distances = [0, 0, 2000]`。前两篇在 geo 这一位上被打成同分——500 米内的店不区分远近。

### 第四步：哨兵替换与翻符号

每算完一篇，`field_values[0]` 被换成 `&geo_sentinel_value`。填充分数时命中 geo 分支，`scores[0] = geopoint_distances[0]` 得 0、0、2000。因 sort_order[0] = -1，取负得 0、0、-2000。Topster 按分数从大到小收：两个 0（半径内的店）排在 -2000（两公里外的店）前面。同一档内的先后顺序由下一个排序字段决定——这正是「先近后远、同档再比热度」的效果。

### 过滤与排序共享的距离语义

还要注意一个容易混淆的点：`exclude_radius` 与 `geo_precision` 只在**排序**阶段生效（在 `compute_sort_scores` 里改写 dist），不影响 `do_filtering` 的范围过滤。过滤的范围来自查询串里的 `x,y,radius,unit`，由 `S2Cap` 或 `S2Loop` 表达；排序的参考点与半径来自 `sort_by` 指令。`location(37.77,-122.42, exclude_radius: 1km):asc` 里的 1km 是「一公里内视为同距」的排序规则，不是「只返回一公里内的文档」——后者要用 `filter_by=location:37.77,-122.42,1km`。两套半径各管各的，理解这一点才能正确组合过滤与排序。

### 若参考点字段缺席

如果某篇候选文档的 geo 字段是 optional 且缺席，`compute_sort_scores` 在单 geo 哈希里 find 不到 seq_id，dist 保持初值 `INT32_MAX`。这个极大值经过 `exclude_radius` 判断（INT32_MAX 不小于任何合理半径，不归零）与 `geo_precision` 取整后仍是巨大数，asc 排序翻符号变成极小的负数，于是缺席文档排在末尾。源码没有显式的 missing_values 处理给 geo——它靠这个哨兵初值自然把缺坐标的文档沉底，与数值字段显式处理 `INT64_MIN` 的风格不同。

### 若字段换成 geo 数组

`field_values[0]` 初始化为 `nullptr`，走到数组分支。假设某文档有两个坐标，解包算得 800 米与 2500 米，取最小值 800。过滤阶段则遍历这两个点的 S2 词项查倒排得到候选，再逐个 `Contains` 确认——只要有一个点落在查询区域内就保留。打包数组的存在让「一个文档多个门店位置」能被正确过滤与排序，代价是每次都要遍历数组求最小距离。

<figure class="wiki-viz" data-viz="typesense-geo-filter-two-stage" data-kind="state-diff" data-title="单 geo 与 geo 数组在过滤精判阶段的差异"></figure>

## 关键取舍

**S2 词项粗筛换来了免全表距离计算，代价是必须二次精判。** 词项倒排把二维区域查询化归成一维词项查找，但词项覆盖是近似的，会带入区域外的候选。所以 `Contains` 精判不可省——这是正确性的底线。省掉它虽然更快，但会把范围外的店混进结果。

**打包整数换来了紧凑存储，代价是不能直接当距离排序键。** 高低位拼接的 64 位整数只反映字典序，排序前必须解包、算球面距离。源码把它当存储与索引键，不当排序键——这个分工要从代码里读出来，否则会误以为打包值能直接比大小。

**exclude_radius 与 geo_precision 换来了可控的排序粒度，代价是丢失细粒度区分。** 半径内归零、按精度分档都会把不同距离压成同值，排序退到次要字段。这对「附近店铺」体验是好事（用户不关心 120 米和 430 米谁更近），但对需要精确距离序的场景要慎用。

**哨兵指针换来了零枚举开销，代价是可读性。** 用全局空哈希表的地址当类型标签，避免了额外的类型字段，但读者必须认出 `&geo_sentinel_value` 是「这一位是 geo」的意思。这是一种把类型信息编码进指针身份的技巧，紧凑但隐晦。

## 边界与常见误解

1. **误解：「地理点用位交错编码成 Z-order 曲线。」** 源码用的是高低位拼接：`(lat<<32)|lng`，不是交错。相近数值接近只是定点数的性质，跨越纬度带时并不保持二维邻近。

2. **误解：「打包整数能直接拿来按距离排序。」** 不能。它反映的是纬度优先的字典序，与到参考点的球面距离无关。必须先解包算 `GeoPoint::distance` 得到米数。

3. **误解：「S2 词项查出来的就是精确命中。」** 源码注释明说是近似候选，还要 `query_region->Contains` 逐个精判。geo 数组字段只要有任意一点命中即保留。

4. **误解：「geo 排序值就是原始距离。」** 还要套两段规整：`dist < exclude_radius` 归零，`geo_precision > 0` 时向上取整到精度倍数。最终排序值是规整后的档位。

5. **误解：「geo_sentinel_value 里存着距离。」** 它是一个全局空哈希表，只用来当哨兵指针。`field_values[i] == &geo_sentinel_value` 表示第 i 位按 geo 距离解释，距离实际存在 `geopoint_distances[i]` 里。

6. **误解：「geo 数组字段把打包值存进 sort_index。」** 不会。`is_num_sortable` 判断把 GEOPOINT_ARRAY 排除，数组值存在 `geo_array_index`，排序时走 `field_values[i] = nullptr` 的多值分支。

7. **误解：「asc 排序就是分数越大越靠前。」** Topster 按分数大到小收，所以 `populate_sort_mapping` 把 asc 的 `sort_order` 设为 -1，取分数时翻符号。距离 2000 米翻转成 -2000，排在 0 后面。

8. **误解：「距离用的是精确 WGS84 椭球。」** `EARTH_RADIUS = 3958.75` 英里、`METER_CONVERT = 1609.00` 都是近似常量，够搜索排序用，但不是测地学精度。

## 源码落点

打包与解包在 `include/field.h` 的 `GeoPoint::pack_lat_lng`、`unpack_lat_lng`、`distance` 与常量 `EARTH_RADIUS`、`METER_CONVERT`、`MASK_H32_BITS`；排序指令结构 `sort_by` 的 `geopoint`、`exclude_radius`、`geo_precision` 也在同文件。参数解析在 `src/collection.cpp` 的 `parse_sort_by`（sort_field_std 的字面量处理）。过滤在 `src/index.cpp` 的 `Index::do_filtering` 地理分支（S2 `GetQueryTerms` 粗筛 + `Contains` 精判 + `or_scalar` 并回）。排序在 `src/index.cpp` 的 `Index::compute_sort_scores`（解包、距离、半径与精度规整、哨兵替换）、`populate_sort_mapping`（槽位准备）与文件顶部的 `geo_sentinel_value` 全局定义。容器声明在 `include/index.h` 的 `geopoint_index`、`geo_array_index`、`geo_sentinel_value`。

## 参考

- [Typesense 官方文档：地理搜索](https://typesense.org/docs/guide/geosearch.html)
- [S2 Geometry 库文档：S2RegionTermIndexer](http://s2geometry.io/devguide/s2regioncoverer.html)
- [Typesense GitHub 源码：GeoPoint 与 compute_sort_scores](https://github.com/typesense/typesense/blob/master/src/index.cpp)

## 与主核 / AI 的关系

地理搜索把二维位置压进一维排序键，展示了「索引结构与查询语义之间的一层翻译」。知识库检索里也常遇到类似问题：向量是高维的，但过滤与排序只能在标量索引上做。Typesense 的做法是分离「存储键」（打包整数，用于紧凑存放）与「排序键」（米距离，用于真实排序），中间用一次解包与计算搭桥。对 agent 的启示是：**当一个多维属性既要过滤又要排序时，不要指望一种编码通吃**——为过滤准备可索引的近似表示，为排序准备精确的可比值，两阶段衔接比单一结构更清晰。

哨兵指针的技巧也有借鉴价值。在排序位类型多样（文本分、数值、字符串 rank、geo 距离）时，用全局对象的地址当类型标签，让取值分支退化成指针比较，避免了枚举字段与虚调用。对 agent 的启示是：**当类型集合封闭且很小、且热路径需要极简判断时，用身份比较代替类型标签是一种可行优化**，代价是可读性——必须配清晰的命名与注释，否则后来者会把哨兵当成真实数据。
