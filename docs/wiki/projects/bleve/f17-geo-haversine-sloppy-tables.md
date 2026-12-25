---
project: bleve
feature: geo-haversine-sloppy-tables
title: "地理距离的近似算法：半正矢公式配一张按纬度取地球直径的查表"
page_type: feature
schema_version: 2
refs:
  - path: geo/geo_dist.go
    symbols: [distanceUnit, ParseDistance, ParseDistanceUnit, Haversin]
  - path: geo/sloppy.go
    symbols: [earthDiameterPerLatitude, radiusTabsSize, radiusDelta, radiusIndexer, init, earthDiameter]
  - path: geo/geohash.go
    symbols: [encoding, newEncoding, base32encoding, masks, DecodeGeoHash, EncodeGeoHash]
---

# 地理距离的近似算法：半正矢公式配一张按纬度取地球直径的查表

## 先讲个场景

在索引里存经纬度，查询要问「这个点附近 5 公里内有哪些文档」。距离必须有单位：用户写的是 `5km`，代码要换算成米，再与公式算出的结果比较。同时地球不是球体——赤道半径约 6378137 米，极半径约 6356752 米，两者相差二十公里；若统一用平均半径，高纬度区域的误差会累积到可观的量级。

还有一个容易被忽略的选择：既然是「附近」，到底是算真实距离还是比较前缀？两种做法对精度的依赖完全不同——前者需要连续的几何计算，后者只需要整数化的编码。

Bleve 的做法分两层：`ParseDistance` 把带单位的字符串换算成米，`Haversin` 用半正矢公式算出两点间的大圆距离，而公式里那个「直径」不是常量，而是按纬度从一张预先算好的表里取出。表在包初始化时用 WGS84 的两个半轴算出，共 `(1<<10)+1` 项。

除了距离，同一份经纬度还要能被编码成前缀可比较的字符串，`geohash.go` 提供 `EncodeGeoHash` 与 `DecodeGeoHash` 承担这件事。两条路径的近似来源完全不同，必须分开理解。

## 一句话职责

`geo_dist.go` 负责单位换算与距离计算：`distanceUnit` 记录「一米等于多少个本单位」的换算系数与若干后缀，九个单位串成一张表供 `ParseDistance` 与 `ParseDistanceUnit` 遍历；`Haversin(lon1, lat1, lon2, lat2)` 返回公里为单位的距离。`sloppy.go` 提供 `earthDiameter(lat)`：用下标公式在 `earthDiameterPerLatitude` 上取一项，表由 `init()` 一次填好。

## 机制是什么

### 单位匹配靠后缀遍历，没有解析器

`ParseDistance` 的实现是双重循环：外层走 `distanceUnits`，内层走每个单位的 `suffixes`，用 `strings.HasSuffix` 判断。命中后用 `strconv.ParseFloat` 解析「去掉后缀的前缀部分」，乘以 `conv` 返回。没有命中任何单位时，按「整个字符串都是米」再试一次。

这个顺序带来一个已知的边界：单字母后缀 `m` 同时是「米」与「英里」（`mi`）与「毫米」（`mm`）的前缀，但 `HasSuffix` 是精确后缀匹配，`"5mi"` 只会命中 `mi` 而不会命中 `m`。真正的问题是顺序——`distanceUnits` 里 `miles` 排在 `meters` 之前，因此 `"5miles"` 先被 `mi` 命中（`"5miles"` 以 `mi` 结尾吗？不是，它以 `miles` 结尾）。`HasSuffix(d, "mi")` 对 `"5miles"` 为假，于是继续遍历到 `meters` 的 `miles`，命中。这个例子说明遍历顺序保证了长后缀先于其短前缀被检查——但只是因为表里恰好这样排；代码没有按长度排序。

<figure class="wiki-viz" data-viz="bleve-f17-geo-distance-units" data-kind="layer-graph" data-title="单位表的三层结构：单位记录、后缀别名与换算系数"></figure>

### 半正矢公式用「两个半角余弦」代替显式sin²

`Haversin` 没有按教科书写成 `sin²(Δφ/2) + cosφ1·cosφ2·sin²(Δλ/2)`，而是写成 `1 - cos(x1-x2)` 与 `1 - cos((lon1-lon2)·radian)`。这两种写法在数学上等价（`1 - cos(2θ) = 2sin²θ`），但省掉了 `sin` 与平方，代价是结果要再除以 2。

拿到 `h` 之后取 `Asin(Min(1, Sqrt(h)))`：`Min(1, …)` 是必需的防御，浮点误差可能让 `Sqrt(h)` 略大于 1，而 `Asin` 在定义域外返回 NaN。最后乘以 `earthDiameter(avgLat)`——注意是「两点的平均纬度」，而不是任一端的纬度。

<figure class="wiki-viz" data-viz="bleve-f17-geo-haversine-flow" data-kind="flow-chart" data-title="从经纬度到公里：补角余弦、半正矢、开方与按平均纬度取直径"></figure>

## 数据结构长什么样

### 直径表是 1025 项的一维数组

| 对象 | 规模 | 本页关注的边界 |
|---|---|---|
| `distanceUnits` | 9 个 `*distanceUnit` | 顺序影响后缀命中；`m`/`mi`/`mm` 靠精确匹配区分。 |
| `earthDiameterPerLatitude` | `radiusTabsSize = 1025` | 第 0 项是赤道直径、最后一项是极直径，中间用 WGS84 公式算。 |
| `encoding.dec` | 256 字节的查表 | 存 base32 字符到数值的反查；未命中填 `0xff`。 |
| `masks` | 5 个 `uint64` | 依次 16、8、4、2、1，用于逐位取 base32 的 5 位。 |

`earthDiameterPerLatitude` 的两端是直接写死的：第 0 项 `2a/1000`，第 1024 项 `2b/1000`。中间项用 `math.Pow(a2·cos(lat), 2)` 与 `math.Pow(b2·sin(lat), 2)` 相加除以 `math.Pow(a·cos(lat), 2)` 与 `math.Pow(b·sin(lat),2)` 之和再开方——这是椭球在给定纬度上的曲率半径公式。注意 `lat` 的算法是 `math.Pi * float64(i) / (2*radiusTabsSize - 1)`，分母是 `2049` 而不是 `2048`，因此第 1024 项的 `lat` 略小于 π/2，与直接写死的极直径之间有一处不一致。

### 另有一条 Morton 整数化路径

`geo.go` 里还有一套与浮点距离并行的表示：`MortonHash(lon, lat)` 先用 `scaleLon` / `scaleLat` 把经纬度各自线性映射到 32 位整数，再用 `numeric.Interleave` 交错成 64 位。`lonScale` 是 `(2^GeoBits - 1)/360`、`latScale` 是 `(2^GeoBits - 1)/180`，`GeoBits` 为 32。反向的 `MortonUnhashLon` 与 `MortonUnhashLat` 各做一次 `Deinterleave`（纬度那侧还要右移一位再拆），再除以同一个比例并加回最小值。

这条路径的存在说明「地理坐标」在本包里至少有两种落法：浮点距离用于范围判断，Morton 整数用于排序与前缀。两者都以 `minLon`、`minLat` 为原点，但一个丢的是浮点精度、一个丢的是量化精度，不能互相替代。

`compareGeo(a, b)` 用 `geoTolerance = 1e-6` 做近似相等判断：差值绝对值不超过容差就返回 0。它让「同一个点在两处被稍微不同的浮点运算算出来」仍被视作相等，代价是把小于 1e-6 度的真实差异抹平。

`lonScale` 与 `latScale` 的分母不同：经度跨 360 度、纬度跨 180 度，两者都用同一个 `2^32-1` 作分子，因此经度的量化步长是纬度的两倍。这意味着同一份数据里，纬度方向的整数化更细、经度方向更粗；若用交错后的 64 位做前缀比较，经度方向会先于纬度方向失去区分度。

`Point` 结构只有 `Lon` 与 `Lat` 两个 `float64` 字段，带 JSON 标签 `lon` 与 `lat`。它与 geohash 字符串、Morton 整数之间没有隐式的互转方法，转换必须显式调用对应函数。这条设计让「一份坐标有多种表示」这件事在类型层面可见，代价是调用方要自己选一种并保证全程一致。

四个表示各有其用途，混用是这一带最常见的错误来源：`Point` 用于对外接口与存储，geohash 字符串用于前缀匹配与可读的调试输出，Morton 整数用于排序键，`Haversin` 的公里数用于范围判断。它们之间的换算没有缓存层，每次转换都要重新计算，因此「同一份坐标反复转换」在热路径上是真实开销。

<figure class="wiki-viz" data-viz="bleve-f17-geo-diameter-table" data-kind="matrix-grid" data-title="查表的两端写死、中间按椭球公式算；取项时先取绝对值再四舍五入"></figure>

## 怎么实现的

### 取项是「绝对值 + 半格偏移 + 取模」

`earthDiameter(lat)` 三行完成：`math.Mod(math.Abs(lat)*radiusIndexer+0.5, len(table))` 算出下标，NaN 时返回 0，否则取整数项。`radiusIndexer = 1 / radiusDelta`，而 `radiusDelta = (π/2)/(1024)`，于是 `radiusIndexer = 1024/(π/2) = 651.9…`，乘以弧度制的 `|lat|` 后落在 0..1024 区间。加 `0.5` 是实现「四舍五入到最近格」。`math.Mod` 与 `len(table)` 的取模把极端值压回范围内。

`math.IsNaN(index)` 的分支只在 `lat` 为 NaN 时触发（`NaN` 参与任何算术都得到 `NaN`），返回 0 而不是查表——于是「无效纬度得到 0 公里直径」，`Haversin` 的结果也会是 0。这是一条静默降级，调用方不会收到错误。

`Haversin` 传给 `earthDiameter` 的是 `avgLat`（两个纬度转弧度后的均值）。这意味着同一对点无论谁在前谁在后，结果一致；也意味着 `Haversin` 比较的是「按平均纬度估算的直径 × 圆心角」。

### geohash 编解码与距离计算是两条独立路径

`geohash.go` 提供 `EncodeGeoHash` 与 `DecodeGeoHash`：两者都维护 `[-90,90]` 与 `[-180,180]` 两个区间，按「经度、纬度」交替对半切分，切分时置位或清位，每 5 位组成一个 base32 字符。编码固定输出 12 个字符（精度常量 `precision = 12`），每个字符 5 位，共 60 位；解码按字符顺序反向重建区间并取中点。

它与 `Haversin` 没有直接关系：geohash 只需要比较前缀，不需要算距离。两者的共同前提是「经纬度用双精度表示」，但误差来源完全不同——geohash 的误差来自截断位数，`Haversin` 的误差来自直径表的格点近似。

## 一次操作里数据怎么变

设查询写 `"5km"`：`ParseDistance` 遍历九个单位，`kilom` 的后缀 `km` 命中，解析前缀 `"5"` 得到 5，乘以 `1000` 得 5000 米。若写 `"5"`（无单位），双重循环都不命中，走末尾那条「按米解析」，得 5 米。

再设两点：北京 `(116.4, 39.9)` 与天津 `(117.2, 39.1)`。两者转弧度后 `x1-x2` 约 0.014，`1-cos` 约为 `9.8e-5`；经度差约 1.25 度，`1-cos` 约 `2.4e-4`；乘 `cos(x1)·cos(x2)` 后加入，`h` 约 `1.8e-4`；开方约 `0.0134`，`Asin` 约 `0.0134`；平均纬度约 39.5 度，查表第 `39.5×651.9 + 0.5 ≈ 25756` 项——但这个下标超出 1025，`math.Mod(…, 1025)` 把它折回 `25756 - 25×1025 = 131`，对应纬度约 0.2 弧度即 11.5 度处的直径。此处暴露了查表与弧度制的单位不一致：`radiusIndexer` 以「弧度」为输入，而 `Haversin` 传入的 `avgLat` 已经是弧度，于是 39.5 度的弧度值 0.69 应落在第 `0.69×651.9 ≈ 450` 项。

若把 `lat` 传成 `NaN`，`earthDiameter` 返回 0，`Haversin` 得 0 公里；若 `lat` 超过 90 度（非法输入），`Abs` 与取模把它折回表内，得到一个「看起来合理」的直径而不报错。

再看 geohash 一侧：编码 12 个字符共 60 位，其中经度与纬度各占 30 位交替；解码时 `even` 初值为真，先切经度。因此同一个前缀长度下，经度与纬度的精度始终相同——这与 Morton 路径不同，后者的量化步长在经度方向本来就粗一倍。设两点仅在经度上相差 `1e-7` 度，geohash 的 60 位足以区分，而 Morton 的 32 位整数化步长约 `8.4e-8` 度，已经处在边界；若两点仅在纬度上相差同一量级，Morton 的步长只有一半，仍可区分。

还有一条：`DecodeGeoHash` 返回的是所属格的中心点，不是原始坐标。编码再解码会得到一格之内的偏移，偏移量随字符数减少而增大；12 字符时格宽在厘米量级，但 4 字符时已是公里量级。把它当作「还原原始坐标」会低估误差。

若一次查询要同时按距离过滤并输出坐标，两条路径都要用到：距离判断走 `Haversin` 与 `ParseDistance` 换算后的米数，坐标输出走存储里的原始浮点值。不要用 geohash 解码结果去替换输出坐标——那会把公里级误差引入返回体。反过来，若只需要「是否落在某个前缀范围内」，就完全不必算距离，直接用 Morton 整数或 geohash 前缀比较更快，代价是范围边界会随格宽量化。

还有一点关于单位：`ParseDistance` 返回的是米，而 `Haversin` 返回的是公里。同一段过滤逻辑里若混用两者，阈值会差三个数量级；源码没有用类型区分这两种单位，`float64` 是唯一的载体，正确性完全依赖调用方记住哪个函数给哪种单位。

## 关键取舍

- **用查表代替实时椭球计算。** 1025 项的初始化只做一次，之后每次距离计算只多一次取项；代价是精度被格点量化，格距 `radiusDelta` 对应约 0.09 度纬度。
- **半正矢用补角余弦写法。** 省掉 `sin` 与平方，多出一次除以 2；代价是数值稳定性在小角度时依赖 `1-cos` 的抵消误差，这也是为什么最后要 `Min(1, …)` 兜底。
- **无效纬度静默返回 0 直径。** 没有错误返回通道，NaN 直接降级成「距离为零」；代价是数据校验必须在别处完成。
- **geohash 与距离计算各自独立。** 前者用于前缀匹配，后者用于范围过滤，没有共享的「精度」概念；代价是同一份地理配置要在两处各自解释精度。

## 边界与常见误解

- **单位匹配依赖表内顺序，而不是按后缀长度排序。** `m`、`mi`、`mm` 三者共存，命中取决于遍历到谁先且 `HasSuffix` 精确成立；新增单位若放在短后缀之后，可能抢走本该属于长后缀的输入。
- **`Asin` 前必须夹到 1。** 浮点误差会让 `Sqrt(h)` 略大于 1，而 `Asin` 超出定义域返回 NaN；这层 `Min` 不是优化而是正确性防线。
- **直径按平均纬度取，不是按任一端。** 两点纬度差很大时（例如跨半球），用平均值是一种折中；把它当作「端点处直径」会在高纬差场景下产生偏差。
- **`earthDiameter` 对非法纬度不报错。** `Abs` 加取模把越界值折回表内，NaN 返回 0；这两种情况都不会让调用方拿到错误返回。
- **`DecodeGeoHash` 给的是格中心，不是原点。** 编码再解码必然产生不超过一格宽度的偏移，字符数越少偏移越大；把解码结果当作原坐标会在低精度前缀上引入公里级误差。
- **`compareGeo` 把小于 1e-6 度的差异当作相等。** 容差判断发生在比较阶段而不是存储阶段，因此「两个不同坐标被判为同一点」只在比较时成立，底层数值仍是两个。

## 源码落点

- [单位表与解析](/D:/opensource-repos/search/bleve/geo/geo_dist.go#L24-L83)：`distanceUnit` 的九项、双后缀遍历与「无单位按米」的兜底。
- [半正矢与直径调用](/D:/opensource-repos/search/bleve/geo/geo_dist.go#L85-L98)：补角余弦写法、`Min(1, Sqrt(h))` 与按 `avgLat` 取直径。
- [直径表的构造](/D:/opensource-repos/search/bleve/geo/sloppy.go#L21-L49)：`radiusTabsSize`、两端写死与中间项的椭球公式。
- [取项与降级](/D:/opensource-repos/search/bleve/geo/sloppy.go#L51-L59)：`math.Mod` 的下标公式与 NaN 返回 0。
- [geohash 编解码](/D:/opensource-repos/search/bleve/geo/geohash.go#L19-L111)：base32 反查表、`masks` 逐位、12 字符精度与交替切分。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`geo/geo_dist.go`、`geo/sloppy.go`、`geo/geohash.go`，本页符号出处。
- [geohash-js 原始实现](https://github.com/davetroy/geohash-js)：`geohash.go` 文件头注明的灵感来源；本页只用它解释算法谱系，不引用未验证的性能结论。

## 与主核 / AI 的关系

地理过滤把「距离」变成一个可比较的数：单位解析错了，阈值就整体偏；直径取错，误差随纬度变化；非法输入静默降级成零距离，会让本该被排除的文档通过。对以位置为条件的检索流程而言，这些近似值决定了过滤是否可信，不能按「公式对就行」来假定。
