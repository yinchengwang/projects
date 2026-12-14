---
project: marqo
feature: box-postprocess
title: 检测框后处理：filter_boxes、rescale_box 与贪心选帧
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/processing/image.py
    symbols: [filter_boxes, rescale_box, greedy_select, distance_matrix, calc_area, PatchifyPytorch]
  - path: src/marqo/s2_inference/clip_utils.py
    symbols: [format_and_load_CLIP_image]
---

# 检测框后处理：filter_boxes、rescale_box 与贪心选帧

## 先讲个场景

你给 `Index.add_documents` 传了一张 1280×720 的商品图，并把索引的 `patch_method` 配成 `frcnn`。marqo 不会把整张图直接向量化，而是先走 `PatchifyPytorch`：它用 `load_rcnn_image` 把图转成 RGB、缩放到默认的 240×240，再喂给 Faster R-CNN。检测头在这张小图上吐出一批候选框——可能有几十个，其中混着细长的碎片（比如宽 200、高 4 的横条）和面积极小的噪点。接下来就是这一页的主角：`filter_boxes` 按面积和长宽比把这些碎片筛掉，只留下值得切块的框；`rescale_box` 再把留在小图坐标系里的框还原回 1280×720 的原图尺度，供 `patchify_image` 按原图裁切。库里还藏着一个 `greedy_select`：它从一批框里贪心地挑出彼此最远的那几个，像是从一张图里挑几张"最有代表性"的截图。但要先说清楚——这个函数当前**没有被切图主流程调用**，它是一个独立的小工具。这一页把这三个函数的真实行为逐行拆开，顺带解释为什么过滤函数只返回下标、为什么宽和高要用不同的缩放因子。

## 一句话职责

`filter_boxes` 按面积与长宽比筛出候选框的下标，`rescale_box` 把四元组坐标从缩放图换算回原图，`greedy_select` 用"离已选点最远"的贪心策略挑出彼此分散的框——三者都在 `image.py` 里，是检测框切块前后的纯函数式后处理。

## 机制是什么

### 三个函数都住在 image.py 里

这三个函数都定义在 `src/marqo/processing/image.py`。它们不碰网络、不碰索引缓存，是纯粹的局部计算：输入是框坐标的数组，输出是下标列表、缩放后的四元组，或者选中的下标序列。这种纯函数形态让它们很容易单独测试，也意味着它们的行为完全由入参决定，没有隐藏状态。

### filter_boxes：两道阈值、一个下标列表

`filter_boxes` 的签名带两个默认参数：`max_aspect_ratio=4` 和 `min_area=40*40`。它逐个枚举框，对四元组 `(x1, y1, x2, y2)` 先算宽 `w = x2 - x1` 与高 `h = y2 - y1`，再算面积 `area = w * h` 和长宽比 `aspect = max(w, h) / min(w, h)`。只有同时满足 `area > min_area` 且 `aspect < max_aspect_ratio` 的框，它的下标才被 append 进结果。注意两道判定都是**严格不等号**：面积正好等于 1600 或长宽比正好等于 4 的框会被淘汰。返回值是 `List[int]`，也就是下标，而不是框本身。

### rescale_box：宽高各乘一个因子

`rescale_box(box, from_size, to_size)` 先算两个缩放因子：`Fy = to_size[1] / from_size[1]` 和 `Fx = to_size[0] / from_size[0]`。注意 x 方向用第 0 个分量、y 方向用第 1 个分量，别搞反。四个坐标按 `x1_n = x1 * Fx`、`x2_n = x2 * Fx`、`y1_n = y1 * Fy`、`y2_n = y2 * Fy` 分别缩放，最后拼成新四元组返回。从 240×240 到 1280×720 时，Fx 约 5.33、Fy 正好 3，两个因子不同——这正是非等比缩放下框不会变形的原因：每条边按自己方向的因子走。

### greedy_select：两份副本、一个滚动参考中心

`greedy_select` 先对传入的向量做两次 `copy.deepcopy`，一份叫 `vectors_orig` 保存原值，一份叫 `vectors` 用于修改。它把第 0 个下标当起点放进 `out_inds`，用 `v = vectors[start_ind]` 当初始参考。然后进入一个 `while len(out_inds) != len(inds)` 的循环：每轮用 `distance_matrix(v, vectors)` 算出参考点到所有向量的距离，用 `np.argmax` 取最远的那个下标，把它加进 `out_inds`；接着用 `v = np.mean(vectors_orig[out_inds][:3], axis=0)` 把参考点更新为**已选前三点的均值**，再把 `vectors[out_inds]` 全部设成这个新值——这一步让已选点在后续轮次里距离为零，从而不会被重复选中。循环直到所有点都被选完。

### 距离其实是平方和，不是均方

`distance_matrix` 对每个候选调用 `_mse`，而 `_mse(a, b)` 的实现是 `np.sum(np.abs(a - b)**2)`。名字叫 MSE，实际并没有除以分量个数，是平方差之和。对固定维度的向量来说，除以不除以常数不影响 `argmax` 的排序结果，所以贪心选点的顺序是对的；但如果有人拿这个数值当"均方误差"读，就会读出一个偏大的量。

## 数据结构长什么样

### 框与面积是两条等长数组

进入后处理时，检测头交出来的是两个彼此对齐的容器：`self.results['boxes']` 是一个 `(N, 4)` 的张量，每行是一个四元组 `(x1, y1, x2, y2)`；`self.areas` 则由 `calc_area(self.results['boxes'], self.size)` 生成，是一个长度为 N 的浮点张量。两条数组的下标一一对应——第 i 个面积说的就是第 i 个框。这份对齐关系是后续一切同步裁剪的前提：只要用同一份下标去索引两者，框与面积就不会走散。

### 框坐标的两套坐标系

同样是四元组，却活在两套坐标系里。`self.bboxes_pt` 里的坐标是检测模型输入尺度上的，也就是 `load_rcnn_image` 把原图 resize 到的 `size`（默认 240×240）。`self.bboxes_orig` 则是最初 `original_size` 上的坐标，通常由 1280×720 这样的原图尺寸决定。`rescale_box` 就是这两套坐标之间的换算器。读代码时看到 `bboxes` 与 `bboxes_orig` 并列出现，要能立刻反应过来前者是小图、后者是大图，别把两者直接相减。

### calc_area 的归一化分母

`calc_area(bboxes, size=None)` 的分母 `A` 有两条路：`size` 为 `None` 时 `A = 1.0`，面积就是像素数的绝对乘积；给了 `size` 时 `A = size[0] * size[1] * 1.0`，面积变成了占整图面积的比例。`PatchifyPytorch.process` 调 `calc_area(self.results['boxes'], self.size)` 传了 size，所以 `self.areas` 在此时是比例值；随后 `filter_boxes(self.bboxes_pt)` 却不带 size 重新按绝对面积判定——两处面积口径不同，这是读这段代码时最容易忽略的细节。

### 长度 1 的下标边界

`patchify_image` 用 `image.crop(bb)` 裁块，返回与 bboxes 等长的图像列表。`self.bboxes` 的首项是手工拼上去的整图框 `(0, 0, size[0], size[1])`，所以最终 `self.patches` 的第一张永远是整图，之后才是通过过滤的候选框裁出的局部块。调用方若按位置消费 patches，第 0 项有确定语义——这是"整图始终在索引里"这条注释落到数据结构上的体现。

### 贪心选点维护三条并行列表

`greedy_select` 的内部状态由三条等长列表构成：`inds = list(range(len(vectors)))` 是原始下标表，全程不变；`out_inds` 按选中顺序追加；`largest_distances` 每轮追加一个最大距离。返回值把后两条一起交出去。调用方拿 `out_inds` 回原数组取值，拿 `largest_distances` 看每轮的分散程度——它们同样靠"同一把下标钥匙"对齐。

### 框是四元组，数组是 (N, 4)

检测头给出的框在 `self.results['boxes']` 里，是一个形状为 `(N, 4)` 的张量。`filter_boxes` 接受 `Union[FloatTensor, ndarray]`，逐行解包成四个数。面积走 `calc_area`：它按 `size` 把面积归一化，`A = size[0] * size[1] * 1.0`（`size` 为 `None` 时 `A = 1.0`），然后 `(bb[2] - bb[0]) * (bb[3] - bb[1]) / A` 得到占比。但在 `PatchifyPytorch.process` 里调用 `filter_boxes(self.bboxes_pt)` 时并没有传 `size`，所以那里用的是像素绝对面积，阈值 1600 是针对 240×240 缩放图的，不是比例。

### 下标列表是数组裁剪的通行证

`filter_boxes` 返回的下标列表会被用来索引两个数组：`self.bboxes_pt = self.bboxes_pt.clone().detach()[inds]` 和 `self.areas = self.areas[inds]`。两者必须用同一份 `inds` 裁，否则框和面积就对不上了。这就是"只返回下标"的用意——它让调用方自己决定裁哪些并行数组，而不是把框拷贝一份返回。

### PatchifyPytorch 的中间状态

`PatchifyPytorch.process` 里，框数据经历一串形态变化：`self.areas` 是 `torch.tensor(calc_area(...))`；`self.bboxes_pt` 先是张量，过滤后变成长度变短的张量；NMS 之后存进 `self.inds`；再转成 numpy 的整数列表 `self.bboxes`，并在最前面拼一个整图框 `(0, 0, size[0], size[1])`；`self.patches` 是 `patchify_image` 用这些框裁出的图像列表；`self.bboxes_orig` 是把每个框经 `rescale_box` 换回原图尺度的四元组列表，和 `patches` 一一对应。

### 贪心选帧的输入是中心点而非四元组

虽然议题叫"选帧"，但 `greedy_select` 真正吃的是任意 `(N, D)` 向量。同文件里的 `get_centers(vectors)` 能把 `(N, 4)` 框数组变成 `(N, 2)` 中心点数组——它先算 `x_c = (vectors[:,2] - vectors[:,0]) / 2 + vectors[:,0]`，y 同理，再 `np.stack(..., axis=-1)`。把 `get_centers` 的输出喂给 `greedy_select`，就是"按中心点距离挑最分散的框"的完整链路。返回值是 `(out_inds, largest_distances)`：前者是选中顺序，后者是每轮的最大距离。

<figure class="wiki-viz" data-viz="marqo-box-filter-segments" data-kind="array-segments" data-title="filter_boxes 只返回下标，框与面积数组按下标同步裁剪"></figure>

## 怎么实现的

### filter_boxes 的逐框判定

整个函数体只有一个 for 循环。对 `bboxes` 的每个元素，`w = bb[2] - bb[0]`、`h = bb[3] - bb[1]`；`area = w * h`，`aspect = max(w, h) / min(w, h)`。判定写成一行 `if area > min_area and aspect < max_aspect_ratio: inds.append(ind)`。这里没有任何向量化——注释 `# TODO vectorize` 出现在同文件的 `distance_matrix` 上，但过滤循环同样没做批量化。对检测头通常给出的几十个框来说，这点开销可以忽略。

### 为什么返回下标而不是框

这是这个函数最关键的设计选择。如果它直接返回新框数组，调用方还想同步裁剪 `self.areas` 就得自己再算一遍过滤条件，或者依赖两份函数的行为一致。改成返回下标后，`self.bboxes_pt[inds]` 和 `self.areas[inds]` 用同一把"钥匙"，天然对齐。代价是调用方必须知道"这些数字是索引，不是坐标"——读代码时看到 `inds` 被拿来索引两个不同长度潜力的数组，要能反应过来这是有意为之。

### NMS 拿面积当分数

过滤之后紧接着是 NMS：`self.inds = torchvision.ops.nms(self.bboxes_pt, 1 - self.areas, 0.6)`。第二个参数是每个框的"置信分数"，这里传的是 `1 - self.areas`——面积越小的框分数越高，越容易被 NMS 保留。这与"大框优先"的常规用法相反，等于在碎片筛除之后又做了一轮偏向小框的去重。这一步由 `self.nms` 开关控制，默认 `True`。

### rescale_box 的因子分工

`from_size` 和 `to_size` 都是 `(width, height)` 顺序。`Fx = to_size[0] / from_size[0]` 管 x，`Fy = to_size[1] / from_size[1]` 管 y。以 240×240 → 1280×720 为例，横向放大约 5.33 倍，纵向放大 3 倍。如果误把两个因子写反，横条会被压成竖条。函数不做任何裁剪或取整——返回的四元组可能含小数，也可能超出 `to_size`，因为检测头在缩放图上的框本来就可能贴边。

### 整图框兜底

`PatchifyPytorch.process` 在过滤与 NMS 之后，手工把 `(0, 0, size[0], size[1])` 拼到框列表最前面。源码注释写明两条理由：一是"原图"始终要在索引里，二是这个整图框的坐标顺带提供了后续处理需要的尺寸信息。因此即便检测头一个框都没留下，`self.bboxes` 也至少有一个整图框，`patchify_image` 至少能产出一张整图 patch。

### 贪心选帧的两份副本

`vectors_orig = copy.deepcopy(vectors)` 与 `vectors = copy.deepcopy(vectors)` 看起来冗余，其实分工明确：前者是只读的真值，用于算已选点的均值；后者是可写的副本，用于把已选点"塌陷"到参考中心。如果只保留一份，把已选点改掉之后，后续算均值就会用到被污染的值，选点逻辑会走偏。

### 前三点的均值当新参考

`v = np.mean(vectors_orig[out_inds][:3], axis=0)` 只取已选列表的前三个，而不是全部。这意味着参考中心在前三轮会随新点移动，第四轮之后就固定在前三点的重心不动了。这是一个刻意简化：它让参考点稳定下来，避免随着选中点增多而被拉回图像中心。若把 `[:3]` 去掉改成全部已选点，后半程的选点会明显趋向"补最远的对角"，分散性反而下降。

### 塌陷已选点防重复

`vectors[out_inds] = v` 把所有已选下标位置的值改成当前参考中心。下一轮 `distance_matrix(v, vectors)` 时，这些点到参考点的距离是零，自然不会被 `np.argmax` 选中。这是用"写值"代替"维护未选集合"的小技巧：不需要额外的数据结构，代价是每轮都要对整个 `vectors` 做一次距离计算，复杂度是 O(N²)。

### 它没有接进切图主流程

`chunk_image` 在 `method` 为 `frcnn` / `fastercnn` 时构造 `PatchifyPytorch`，调用 `infer` 和 `process`，返回 `patch.patches` 与 `patch.bboxes_orig`。这条路径里**没有调用 `greedy_select`**。全仓 grep 也只在 `image.py` 的定义处出现。所以"选帧"目前是给调用方自己用的工具：用户若拿到 `bboxes_orig`，可以先 `get_centers` 再 `greedy_select` 挑代表帧，但 marqo 的默认切块不会替你做这件事。

## 一次操作里数据怎么变

假设一张 1280×720 的图，检测头在 240×240 缩放图上给出四个框：`A=(10, 20, 90, 100)`、`B=(100, 30, 104, 200)`、`C=(30, 40, 70, 80)`、`D=(150, 150, 220, 230)`。先看面积与长宽比：A 是 80×80，面积 6400、比例 1，通过；B 是 4×170，面积 680（小于 1600），被 `filter_boxes` 淘汰；C 是 40×40，面积 1600，正好等于阈值，因为用严格大于号也被淘汰；D 是 70×80，面积 5600、比例约 1.14，通过。于是 `inds = [0, 3]`，`self.bboxes_pt` 从四个框缩成两个，`self.areas` 同步变成两项。

接着 NMS 以 `1 - areas` 为分数：A 的面积占比大、分数低，D 分数也低，两者距离远，`IoU` 显然低于 0.6，都保留。然后拼整图框，得到 `self.bboxes = [(0, 0, 240, 240), A, D]`。三个框经 `patchify_image` 裁出三张 patch。最后 `rescale_box` 逐个换算到原图：整图框变成 `(0, 0, 1280, 720)`；A 的 x 乘 5.33、y 乘 3，变成约 `(53.3, 60, 480, 300)`；D 变成约 `(800, 450, 1173.3, 690)`。三张 patch 与三个原图框一一对应，写进文档时即 `chunks` 的几何来源。

### 如果换成贪心选帧会怎样

还是这四个框，但假设调用方只关心"哪几帧最不一样"。他先拿 `bboxes_orig` 算中心点：`get_centers` 会把每个四元组折成 `(x_c, y_c)` 二维点。接着把中心点数组喂给 `greedy_select`：起点取下标 0（A 的中心）；第一轮算它到其余点的平方差之和，最远的大概率是 D 或 B 中离 A 最远的那个；参考中心随即变成已选点的均值，下一轮再挑离它最远的。返回的下标顺序告诉调用方"先看哪一帧最有代表性"。注意这条链路完全在客户端内存里跑，它不会改变 `chunks`、不会影响写进集群的向量，也不会让 marqo 的搜索结果发生任何变化——它是给用户自己挑图用的。

### 整图框为何总是占第 0 项

`process` 最后拼框时把 `(0, 0, size[0], size[1])` 放在列表头，所以它经过 `patchify_image` 后产出的 patch 也排在第 0 位。这个位置约定有两个用处：其一，保证索引里永远有一张整图，即使所有检测框都被过滤掉；其二，`bboxes_orig` 的第 0 项就是原图尺寸，调用方读它就知道这张图被 resize 之前有多大。到 `rescale_box` 那一步，整图框的四个坐标又恰好把原图铺满——它是校验缩放因子是否配对的一个现成样本。

<figure class="wiki-viz" data-viz="marqo-rescale-diff" data-kind="state-diff" data-title="rescale_box 前后四元组：x 与 y 用不同因子各自缩放"></figure>

## 关键取舍

**严格不等号换来的确定性**。面积必须大于 1600、比例必须小于 4，边界值一律淘汰。这让阈值判定没有歧义，也意味着"正好 40×40 的框"会被丢掉——调参时要按这两个不等号来试，别按"大于等于"来估算。

**返回下标换取同步裁剪**。函数牺牲了直观性（返回值不是框），换来框数组与面积数组天然对齐。在多数组并行裁剪的场景里，这比返回一个新框数组更安全。

**宽高各自缩放而非整体等比**。`Fx` 与 `Fy` 分开算，允许输入图与缩放图宽高比不同。代价是调用方必须保证 `from_size` 与框的实际坐标系一致，否则框会被错误拉伸。

**贪心选帧用前三均值而非全量均值**。前三轮参考点滚动，之后锁定。这让选点快速稳定，也带来"第四轮之后退化成从固定中心找最远点"的行为。对少量框（几十个）够用，对成百上千个点就会显得粗糙。

**O(N²) 的距离矩阵**。每轮对所有剩余点算距离，N 个框要算 N 轮。检测头输出的框数通常在 100 以内（`box_detections_per_img=100` 是默认参数），所以平方复杂度可以接受；把它用到大集合上才会成为瓶颈。

## 边界与常见误解

1. **`greedy_select` 没被切图主流程调用**。它是独立工具，`chunk_image` 的 `frcnn` 路径不会自动选帧。想用得自己从 `bboxes_orig` 取中心再调用，别以为配了 patch_method 就生效。

2. **`min_area=40*40` 是绝对像素面积，不是占比**。`filter_boxes` 直接算 `w * h`，没有除以任何尺寸。而且 `PatchifyPytorch.process` 调用时没传 `size`，所以 1600 对应的是 240×240 缩放图上的像素数。换 `get_default_size()` 的返回值就得重新想阈值。

3. **边界值被淘汰**。`area > min_area` 和 `aspect < max_aspect_ratio` 都是严格比较，恰好等于 1600 或 4 的框会被丢掉。

4. **`rescale_box` 不裁剪、不取整**。它纯做乘法，结果可能带小数、可能超出 `to_size`。要整数坐标得调用方自己转——注意 `PatchifyPytorch.process` 是在**缩放图**上用 `.astype(int)` 转整图框和检测框，再对整图框列表做 rescale，顺序不能反。

5. **`aspect` 遇零宽或零高会除零**。`max(w, h) / min(w, h)` 在 `min(w, h) == 0` 时除零失败（Python 浮点数会抛 `ZeroDivisionError`，numpy/Tensor 场景下得到 inf 或 nan），检测头理论上不该给退化框，但自定义框输入要自己防。

6. **`_mse` 名不副实**。它是平方差之和，没有取平均。用于 `argmax` 排序没问题，但别把返回的 `largest_distances` 当真正的均方误差读。

7. **面积口径前后不一致**。`self.areas` 由 `calc_area(..., self.size)` 生成、是占整图的比例；`filter_boxes` 内部又按绝对像素算 `w * h`。两个"面积"不是同一个量，只有 NMS 用 `1 - self.areas` 时才消费前者，过滤 thresholds 只约束后者。

8. **`get_centers` 必须自己接上**。`greedy_select` 接受任意 `(N, D)` 向量，但四元组直接喂进去算的是"框坐标的距离"而非"框位置的距离"。想按位置挑帧，得先 `get_centers` 把 `(N, 4)` 折成 `(N, 2)`，这段连接代码库里没有现成封装。

## 源码落点

- `src/marqo/processing/image.py`：`filter_boxes`、`rescale_box`、`greedy_select`、`distance_matrix`、`_mse`、`get_centers`、`calc_area`、`PatchifyPytorch.process`、`chunk_image`、`get_default_size`。
- `src/marqo/s2_inference/clip_utils.py`：`format_and_load_CLIP_image`，`PatchifySimple.infer` 用它加载原图。
- `get_default_rcnn_params` 里的 `box_detections_per_img=100` 框数上限，是理解"过滤前最多多少框"的背景。

## 参考

- [PyTorch Vision 检测模型文档](https://pytorch.org/vision/stable/models.html#object-detection-instance-segmentation-and-person-keypoint-detection)
- [PIL Image.crop 文档](https://pillow.readthedocs.io/en/stable/reference/Image.html#PIL.Image.Image.crop)
- [torchvision.ops.nms 文档](https://pytorch.org/vision/stable/generated/torchvision.ops.nms.html)

## 与主核 / AI 的关系

marqo 是客户端库，检测框后处理全部在本地 Python 进程里做完：框不会被写进集群，写进 `__chunks` 的是 patch 的向量与文本块，`bboxes_orig` 只在客户端返回给调用方。从 AI 视角看，这三个函数构成一条"检测 → 筛选 → 还原"的几何后处理链：`filter_boxes` 用面积与形状的先验去掉无效检测，`rescale_box` 把模型空间的坐标还回用户空间，`greedy_select` 则是一种无监督的代表性采样——用空间距离代替语义相似度，挑出彼此最远的几帧。它和向量检索的"语义最近"恰好互补：一个找差异最大的，一个找语义最像的。

<figure class="wiki-viz" data-viz="marqo-greedy-select-steps" data-kind="step-machine" data-title="greedy_select 从起点到前三均值参考中心的推进"></figure>
