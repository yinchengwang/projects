---
project: marqo
feature: chunk-image-grid-detection
title: chunk_image 图像切块：网格与检测框两条路径
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/processing/image.py
    symbols: [chunk_image, PatchifySimple, PatchifyPytorch, generate_boxes, patchify_image, rescale_box, filter_boxes, get_default_size, get_default_rcnn_params, load_rcnn_image, calc_area, load_pytorch_rcnn]
  - path: src/marqo/s2_inference/clip_utils.py
    symbols: [format_and_load_CLIP_image, _is_image]
  - path: src/marqo/s2_inference/s2_inference.py
    symbols: [available_models]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralSettingsField]
  - path: src/marqo/neural_search/configs.py
    symbols: [get_default_neural_index_settings]
---

# chunk_image 图像切块：网格与检测框两条路径

## 先讲个场景

你往一个商品索引里写一条文档，字段 `image` 是一张 1024×768 的鞋子的照片。marqo 发现这是个图像字段后，把切图这件事交给 `chunk_image`。它先看你配的 `patch_method`：如果没配（默认是 `None`），整张图只算一块，不做任何切分；如果配成 `simple`，就把图缩到 512×512，按 3×3 网格切成九块，外加一整张原图；如果配成 `fastercnn` 或 `frcnn`，就加载一个 Faster R-CNN 模型，让模型给出目标检测框，按框裁出若干块，同样外加一整张原图。无论走哪条切法，块列表的第一项永远是"整张图"这个框 `(0, 0, 宽, 高)`——这就是为什么检索结果里总能有一张整图命中。

真正让人困惑的是坐标。检测模型是在 240×240 的缩略图上推理的，拿到的框坐标也是缩略图坐标系；如果直接把缩略图坐标写回块的元数据，检索高亮时框就会画错位置。`chunk_image` 的解决办法是：在 `process()` 最后一步统一调 `rescale_box`，按宽高各自的缩放比例把每个框还原到原图尺寸，得到 `bboxes_orig`。`patches` 与 `bboxes_orig` 来自同一份 `bboxes` 列表、顺序一一对应——这是整条链路最重要的不变量。这一页把"方法分叉 → 网格或检测的两种实现 → infer/process 两段推进 → 坐标还原"逐段拆开，也说明检测模型的原始输出为什么不能直接用。

## 一句话职责

`chunk_image` 是图像切块的统一入口：按 `method` 在 no-op、`simple` 网格切块与 `fastercnn/frcnn` 检测框切块三条路径间分叉，后两条路径把图缩到固定尺寸、生成或推理出框、把整图框前置到块列表首位、裁出 patch 列表，并用 `rescale_box` 把框坐标还原到原图尺寸，最后返回 `(patches, bboxes_orig)`。

## 机制是什么

### 三条路径由 method 的字符串决定

`chunk_image(image, device, method='simple')` 的入口是一个字符串判定链。`method` 在 `[None, 'none', '', "None", ' ']` 这个集合里时走 no-op：传进来的若是字符串就直接返回 `([image], [image])`——注意这里第二个返回值不是坐标框，而是原始字符串自身；若是 PIL 图像则返回 `([image], [(0, 0, image.size[0], image.size[1])])`。其它类型抛 `TypeError`。`method == 'simple'` 实例化 `PatchifySimple(size=(512,512), hn=3, wn=3)`；`method in ['fastercnn', 'frcnn']` 实例化 `PatchifyPytorch(device=device, size=get_default_size())`；剩下的值抛 `ValueError`。没有"未知方法就默认 simple"的兜底——虽然函数签名的默认值写着 `simple`，但只要调用方显式传了一个拼错的值，整批写入就会失败。

### 两条切法共享同一个 infer/process 协议

`PatchifySimple` 与 `PatchifyPytorch` 是两个独立的类，没有共同基类，但都提供 `infer(image)` 与 `process()` 两个方法，`chunk_image` 对它们一视同仁：先 `patch.infer(image)`，再 `patch.process()`，最后从对象上取 `patches` 与 `bboxes_orig`。这是鸭子类型式的协议，而不是继承关系。`infer` 负责"拿到框"——简单路径用算术直接算，检测路径跑一次模型前向；`process` 负责"从框变成块"——裁图、前置整图框、还原坐标。理解这个分工，就能明白为什么检测模型的原始输出不能直接当结果用：它只完成了 `infer` 那一半。

### 简单路径：固定网格，512 边长、3×3

`PatchifySimple.infer` 先调 `format_and_load_CLIP_image(image)` 把输入统一成 PIL 图像，记下 `original_size = image.size`，再 `resize(self.size)` 缩到 512×512，最后 `generate_boxes(self.size, self.hn, self.wn)` 按 3×3 生成网格框。`generate_boxes` 的做法很朴素：`height = img_height // hn`、`width = img_width // wn`，512//3 得 170，然后在 `range(0, 512, 170)` 上双重循环，得到 0、170、340、510 四个起点。每个候选框是 `(j, i, j+170, i+170)`，但源码有一个 `if p1 > img_width or p2 > img_height: continue` 的越界丢弃——起点 510 的框会超出 512，因此被跳过。结果是 3×3 共九个框，不是十六个。

### 检测路径：模型前向、过滤、抑制

`PatchifyPytorch.__init__` 以 `model_type = ('faster_rcnn', device)` 为键查 `available_models`：没命中就 `load_pytorch_rcnn()` 加载 `fasterrcnn_resnet50_fpn_v2` 的默认权重与 `get_default_rcnn_params()` 的参数（`box_score_thresh=0.0001`、`box_nms_thresh=0.01`、`rpn_pre_nms_top_n_test=200`、`box_detections_per_img=100`、`rpn_post_nms_top_n_test=100`、`min_size=320`），`model.eval()` 后进缓存；命中就直接复用。构造结束把模型 `.to(device)`，并置 `nms=True`、`filter_bb=True`。`infer` 用 `load_rcnn_image` 把图转成 RGB、缩到 240×240、转成张量，经 `weights.transforms()` 预处理后在 `torch.no_grad()` 下跑一次 `model(batch)[0]`。`process` 再把 `results['boxes']` 依次过 `calc_area`、`filter_boxes` 与 `torchvision.ops.nms`，才把框交给裁图函数。

### 两条路径都把整图框放在首位

`PatchifySimple.process` 里是 `self.bboxes = [(0,0,self.size[0],self.size[1])] + self.bboxes_simple`；`PatchifyPytorch.process` 里是 `self.bboxes = [(0,0,self.size[0],self.size[1])] + self.bboxes_pt.numpy().astype(int).tolist()`。两行结构完全一样：先放一个覆盖整张（缩略）图的框，再接上切出来的框。源码注释解释了原因——"we add the original unchanged so that it is always in the index"，整图框同时提供后续处理需要的尺寸信息。这个前置动作是不可跳过的：它保证了无论检测模型给出多少框，块列表至少有一个元素，而且第一个元素永远是整图。

### patches 与 bboxes_orig 由同一份 bboxes 派生

`patchify_image(image, bboxes)` 的实现只有一行：返回 `[image.crop(bb) for bb in bboxes]`。`bboxes_orig` 的实现是一行列表推导：`[rescale_box(bb, self.size, self.original_size) for bb in self.bboxes]`。两者遍历的是同一个 `self.bboxes`，顺序不变、长度相等——这就是"patches 与 bboxes_orig 一一对应"的全部机制，没有额外的配对表或 ID。任何对 `self.bboxes` 的过滤（检测路径的 `filter_boxes` 与 `nms`）都发生在构造 `self.bboxes` 之前，因此过滤后的框同时影响裁图与坐标还原，不会出现裁了图却忘了改坐标的情况。

### 坐标还原按宽高各自的比例

`rescale_box(box, from_size, to_size)` 先算 `Fy = to_size[1] / from_size[1]` 与 `Fx = to_size[0] / from_size[0]`，再把 `x1`、`x2` 乘 `Fx`，`y1`、`y2` 乘 `Fy`，返回一个四元组。两条路径调用时 `from_size = self.size`（512×512 或 240×240）、`to_size = self.original_size`（输入图的真实尺寸）。注意这是非等比缩放的通用做法：简单路径把图 resize 成 512×512 时本身已经改变了宽高比，还原时宽高各乘不同因子，框会跟着拉伸回原图的形状；检测路径同理。

### no-op 路径的第二个返回值是特例

no-op 分支里，字符串输入的返回是 `([image], [image])`——第二个元素不是 `(x1,y1,x2,y2)` 四元组，而是原始 URL 或文件路径字符串。这是因为写入链路把它当作 `text_chunks` 直接塞进 `__field_content`：对 no-op 来说，块内容就是原始的字符串指针，不做重建。PIL 图像输入时才返回真实的坐标四元组。这个不对称是源码事实，理解它才能明白为什么 no-op 模式下 stores 的块内容和切图模式下的块内容类型不同。

### 与写入链路的衔接

`add_documents` 从 `neural_settings['index_defaults']['image_preprocessing']['patch_method']` 取方法名，用 `config.indexing_device` 作为 device 传给 `chunk_image`。默认值由 `get_default_neural_index_settings()` 给出，是 `None`——所以不做任何配置就不会多切。返回的 `content_chunks` 交给 `vectorise` 变成向量，`text_chunks` 参与长度一致性检查并最终写进块的 `__field_content`。检测路径的块内容因此是坐标四元组，而不是可读文本。

<figure class="wiki-viz" data-viz="marqo-chunk-image-method-flow" data-kind="flow-chart" data-title="method 为空、simple 与 fastercnn 的三条分叉"></figure>

## 数据结构长什么样

### chunk_image 的返回值是一对列表

返回类型是 `Tuple[List[ImageType], ndarray]`，但实际返回的是两个列表：`patches` 是裁出来的 PIL 图像列表，`bboxes_orig` 是原图坐标系下的框列表。文档字符串把第二个值标成 `ndarray`，而代码里 `bboxes_orig` 由列表推导产生——类型标注与实现有出入，调用方按列表处理即可。两个列表长度相等，且第 0 项都是整图：patches[0] 是缩略图尺寸下的整图裁片，bboxes_orig[0] 是原图尺寸下的 `(0,0,宽,高)`。

### 框是四元组 (x1, y1, x2, y2)

所有中间变量都用同一个四元组约定：`generate_boxes` 产出 `(j, i, j+width, i+height)`；检测模型的 `results['boxes']` 也是同形态的张量；`filter_boxes` 按 `(bb[2]-bb[0])` 算宽、`(bb[3]-bb[1])` 算高；`rescale_box` 拆包 `x1, y1, x2, y2 = box`。`patchify_image` 直接把这个四元组传给 PIL 的 `image.crop(bb)`，遵循 PIL 的坐标语义。因此框不需要在传递过程中转换格式，只有尺度会变。

### 检测路径的中间结构

`PatchifyPytorch.process` 里同时维护四个容器：`self.areas` 是每个框的面积（按缩略图尺寸算的 fraction）、`self.bboxes_pt` 是框张量、`self.inds` 是 NMS 保留下来的下标、`self.bboxes` 是最终交给裁图的列表。`filter_boxes` 先按下标筛掉细长/过小框，并同步裁剪 `areas`；NMS 再按下标筛一次，只裁 `bboxes_pt` 没同步裁 `areas`——但此后 `areas` 不再参与裁图，所以不影响最终 patches。最终 `self.bboxes` 由整图框加 `bboxes_pt.numpy().astype(int).tolist()` 组成：框坐标在这里被强制转成整数。

### simple 路径的中间结构

`PatchifySimple` 的状态更少：`self.image`（原始 PIL）、`self.original_size`（原图尺寸）、`self.image_resized`（512×512）、`self.bboxes_simple`（九个网格框）、`self.bboxes`（整图框加九个网格框）、`self.patches`、`self.bboxes_orig`。网格框由整数除法生成，都是整数；`rescale_box` 乘上浮点比例后 `bboxes_orig` 变成浮点数。也就是说 patches 是从 512 图裁出来的整数框，写进 `__field_content` 的却是浮点坐标——两者在数值上不再严格对应裁图时的像素位置，但因为都是同一份框派生，语义仍然一致。

### available_models 是进程内的模型缓存

`PatchifyPytorch.__init__` 以 `('faster_rcnn', device)` 为键查全局 `available_models`（定义在 `s2_inference.py`，由 `image.py` 导入并写入）。同一进程、同一设备第二次构造 `PatchifyPytorch` 时不再加载权重，直接复用缓存里的 `(model, preprocess)` 二元组。换 device 会换键，于是重新加载一份模型。这个缓存与写入链路里的 `config.indexing_device` 直接相关：CPU 与 CUDA 各自占一份模型内存。

### 默认参数的布局

`PatchifySimple(size=(512,512), hn=3, wn=3)` 与 `PatchifyPytorch(device=device, size=(240,240))` 的缩略图尺寸不同：网格路径 512、检测路径 240。`get_default_rcnn_params()` 里 `min_size=320` 比默认 size 240 还大——这是传给模型构造函数的参数，不是 `load_rcnn_image` 的 resize 目标，两者不要混为一谈。检测阈值 `box_score_thresh=0.0001` 极低，`box_nms_thresh=0.01` 也极低，意味着模型会给出大量候选框，后续 `filter_boxes` 与 NMS 承担了主要筛选工作。

<figure class="wiki-viz" data-viz="marqo-chunk-image-patch-matrix" data-kind="matrix-grid" data-title="三种 patch 方法与整图框、裁图来源的对应矩阵"></figure>

## 怎么实现的

### 入口判定先把 no-op 的五种写法收拢

`chunk_image` 的第一个分支用 `method in [None, 'none', '', "None", ' ']`，把 None、小写 none、空串、首字母大写的 None 与单个空格五种写法都视为"不切"。这个集合的写法说明作者接受配置里出现字符串化的 None 或用户误填的空格。分支内部再按输入类型分：字符串原样返回两个列表，PIL 图像返回整图坐标框。其它输入类型（例如 numpy 数组直接传进 no-op）会在这里抛 `TypeError`，尽管 `format_and_load_CLIP_image` 本身是支持数组的——数组只有在走 simple 或检测路径时才能被正规化。

### simple 与检测的实例选择

分支二 `method == 'simple'` 只实例化 `PatchifySimple(size=(512,512), hn=3, wn=3)`，不带 device 参数——网格切图纯算术，不需要 GPU。分支三 `method in ['fastercnn', 'frcnn']` 实例化 `PatchifyPytorch(device=device, size=get_default_size())`，`get_default_size()` 返回 `(240,240)`。注意 `frcnn` 是 `fastercnn` 的别名，拼错成 `faster-rcnn` 或 `FasterRCNN` 就落到最后的 `raise ValueError`。这段判定与 `add_documents` 读到的 `patch_method` 字符串直接对接，所以索引配置里的值必须精确匹配这些字面量。

### 统一的 infer/process 调用

实例选好后，函数只做三件事：`patch.infer(image)`、`patch.process()`、`return patch.patches, patch.bboxes_orig`。它不知道两个类内部怎么实现，也不检查返回值形态。这种薄封装让两条路径可以各自演化：网格路径不需要模型，检测路径需要加载权重；但对外只暴露同一对列表。写入链路因此不需要知道自己走的是哪条分支——它只关心返回了两个等长列表。

### 简单路径的 infer：正规化、缩图、算网格

`PatchifySimple.infer` 第一行 `self.image = format_and_load_CLIP_image(image)`，这个函数接受本地文件路径、URL、numpy 数组与 PIL 图像四种输入，分别用 `Image.open`、`requests.get(...).raw`、`Image.fromarray` 与直接引用来处理。紧接着记 `original_size = self.image.size`，再 `resize(self.size)` 到 512×512。最后 `generate_boxes(self.size, self.hn, self.wn)` 用整数除法算出单元宽高并双重循环。 resize 会发生在这条路径上，即使 method 是 simple 而不是 no-op——所以裁出来的 patch 来自缩略图，不是原图像素。

### generate_boxes 越界框被丢弃

`generate_boxes` 的循环起点是 `range(0, img_height, height)` 与 `range(0, img_width, width)`。512//3 = 170，range 产出 0、170、340、510 四个起点。对每个组合算 `p1 = j+width`、`p2 = i+height`，然后 `if p1 > img_width or p2 > img_height: continue`。起点 510 的框右边界是 680，超过 512，被跳过。因此行数与列数都是 3，总共九个框，覆盖图中 0–510 的像素带，最右边与最下边各留 2 像素未被覆盖。这个"整图框"补丁恰好补上了覆盖：第 0 块是整张图，九个网格块覆盖几乎全图。

### 简单路径的 process：前置整图框再裁图

`process` 第一行把整图框拼到网格框前面：`self.bboxes = [(0,0,self.size[0],self.size[1])] + self.bboxes_simple`。第二行 `self.patches = patchify_image(self.image_resized, self.bboxes)` 从 512 缩略图上裁出十块：一块整图加九块网格。第三行 `self.bboxes_orig = [rescale_box(bb, self.size, self.original_size) for bb in self.bboxes]` 把十个框还原到原图尺寸。整图框的 `bboxes_orig[0]` 因此正好是 `(0,0,原图宽,原图高)`。十块 patch 与十个框顺序一致，写入链路会把它们一一配成 `__chunks` 元素。

### 检测路径构造：模型缓存键与参数来源

`PatchifyPytorch.__init__` 先以 `model_type = ('faster_rcnn', device)` 查 `available_models`。这个字典由 `s2_inference.py` 定义并在导入时共享，键是二元组，因此同一模型在不同设备上各占一份。未命中时按 `model_type[0]` 分派到 `load_pytorch_rcnn`（另一个分支 `mobilenet` 调 `load_pretrained_mobilenet320`，但当前入口永远传 `faster_rcnn`，所以那个分支在这条链路上不可达）。加载函数用 `FasterRCNN_ResNet50_FPN_V2_Weights.DEFAULT` 与 `get_default_rcnn_params()` 构造模型，`model.eval()` 后把 `weights.transforms()` 一起缓存。最后 `self.model.to(self.device)`，`self.nms = True`、`self.filter_bb = True` 写死为开启。

### 检测路径的 infer：缩略图与前向

`load_rcnn_image(image, size=self.size)` 处理输入：PIL 图像直接用，字符串当文件路径 `Image.open`，其它类型抛 `TypeError`。它记下 `original_size = image.size`，然后 `image.convert('RGB').resize(size)` 缩到 240×240，用 `transforms.ToTensor()` 转成张量返回。`PatchifyPytorch.infer` 把张量送到 device，包成单元素 batch，经 `self.preprocess` 后再喂模型，在外层 `torch.no_grad()` 下取 `self.model(self.batch)[0]`。得到的 `self.results` 是模型原始输出字典，其中 `boxes` 是检测框张量——注意这些坐标属于 240×240 的缩略图空间，且未经任何阈值过滤。

### 检测路径的 process 第一步：面积与框同步

`self.areas = torch.tensor(calc_area(self.results['boxes'], self.size))` 用缩略图面积 240×240 作分母，算出每个框的面积占比。`self.bboxes_pt = self.results['boxes'].detach().cpu()` 把框搬到 CPU 并断开梯度图。这两行是后续所有筛选的基础：面积用于 NMS 的权重，框用于裁剪。detach 确保后续 numpy 转换不会带着 autograd 图。

### filter_boxes 按面积与长宽比筛

`if self.filter_bb: inds = filter_boxes(self.bboxes_pt)` 返回的是下标列表，不是框本身。`filter_boxes` 逐个算 `w = bb[2]-bb[0]`、`h = bb[3]-bb[1]`、`area = w*h`、`aspect = max(w,h)/min(w,h)`，只保留 `area > min_area`（默认 40×40=1600）且 `aspect < max_aspect_ratio`（默认 4）的下标。因为返回的是下标，代码紧接着 `self.bboxes_pt = self.bboxes_pt.clone().detach()[inds]` 与 `self.areas = self.areas[inds]` 同步裁剪两个容器——这正是 f14 那页强调的"过滤只返回下标、不复制框"的调用现场。

### NMS 用 1 减面积当分数

`if self.nms: self.inds = torchvision.ops.nms(self.bboxes_pt, 1 - self.areas, 0.6)`，IoU 阈值写死 0.6，传给 NMS 的"分数"是 `1 - area`。面积占比越小的框分越高——也就是说在这个实现里，小框在抑制中优先保留，大框被压掉。这与常见目标检测里用置信度当分数不同：源码用的是几何面积，因为 `results` 里虽然还有 `scores` 字段，这里并没有用它。NMS 之后再 `clone().detach()[self.inds]` 裁一次框。这两步筛选顺序是固定的：先面积/长宽比，再 NMS。

### 前置整图框、整数化、裁图

筛选完成后 `self.bboxes = [(0,0,self.size[0],self.size[1])] + self.bboxes_pt.numpy().astype(int).tolist()`。检测框在这里被强制转成整数（截断小数部分），整图框仍是整数。然后 `patchify_image(self.image, self.bboxes)` 从 240×240 图上裁出块——注意这里裁的是 `self.image`（已 resize 的图），不是原图。最后 `self.bboxes_orig = [rescale_box(bb, self.size, self.original_size) for bb in self.bboxes]` 把框还原到原图尺寸。由于检测框被整数化后再乘浮点缩放因子，`bboxes_orig` 的精度受两次变换影响，但仍与 patches 逐项对应。

### rescale_box 的宽高独立缩放

`rescale_box` 的实现不含任何分支：`Fy = to_size[1]/from_size[1]`、`Fx = to_size[0]/from_size[0]`，四个坐标各自乘对应因子后返回新四元组。它没有校验 `from_size` 是否为零，也没有裁剪越界坐标——如果检测框本来就在缩略图边缘，还原后仍会在原图边缘。它没有交换 x/y，也没有做中心点缩放，纯粹的角点按比例映射。简单路径与检测路径调用的是同一个函数，只是 `from_size` 一个是 512×512、一个是 240×240。

### 两条路径的不变量

把两条路径并排看，共同的结构是：正规化输入 → 记录 original_size → resize 到固定尺寸 → 得到框列表 → 前置整图框 → 从缩略图裁 patches → 用同一份框算 bboxes_orig。差别只在"框从哪来"：网格路径用 `generate_boxes` 算九宫格，检测路径用模型输出经两次筛选。只要这两条路径都遵守这个协议，`add_documents` 那段"长度一致性检查"就能成立——patches 与 text_chunks（这里就是框）数量必然相等，因为它们是同一份 `self.bboxes` 的两个派生视图。

<figure class="wiki-viz" data-viz="marqo-chunk-image-bbox-trace" data-kind="trace-path" data-title="一张图从加载到 patch 列表与原始坐标框的轨迹"></figure>

## 一次操作里数据怎么变

以一张 1024×768 的照片、`method='simple'` 为例。初始状态是调用方手里的文件路径字符串。进入 `format_and_load_CLIP_image` 后变成 PIL 图像，`original_size` 记为 `(1024,768)`，`image_resized` 是 512×512。`generate_boxes(512×512, 3, 3)` 产出九个整数框，加上整图框共十个。`patches` 是十张从 512 图上裁下的小图，`bboxes_orig` 是十个浮点四元组，其中第 0 项 `(0.0, 0.0, 1024.0, 768.0)`，其余九项的宽约 341.3、高约 256。返回给 `add_documents` 后，`content_chunks` 是那十张小图，`text_chunks` 是那十个框；向量化产出十个向量，长度一致通过检查，`__chunks` 里多出十个元素，每个元素的 `__field_content` 是一个坐标四元组、`__field_name` 是 `image`。

换成 `method='fastercnn'`，过程多出几步：图先转成 RGB、缩到 240×240、转成张量、过模型前向得到一叠候选框；`filter_boxes` 按面积与长宽比砍掉一批，`nms` 再砍一批；剩下的框转成整数，前置整图框后裁出 patches，最后还原到 1024×768。写入链路看到的结构完全一样，只是块数变成"1 + 通过筛选的框数"，而且每块的 `__field_content` 是还原后的原图坐标——拿去画高亮框时不需要再换算。

换成 `method=None`，整个过程只剩一步：字符串路径原样进、原样出，`patches` 与 `text_chunks` 都是那个字符串本身；`__chunks` 里只有一个元素，块内容就是原始路径。从"零切分"到"九宫格"到"检测框"，块数依次增加，但父文档的客户字段始终没变——变的只是 `__chunks` 数组的长度与每块的坐标口径。

对比三条路径的失败状态也能看出差别。no-op 分支几乎不会失败，只有类型不合法才抛 `TypeError`；simple 分支在 `generate_boxes` 与裁图阶段都是纯算术，图太大时 resize 可能吃内存，但坐标不会越界（越界框已被丢弃）；检测分支失败面最多——模型权重未缓存时要下载、device 与模型不匹配会报错、`available_models` 的键不含当前 device 就要重新加载、`torchvision.ops.nms` 对空框列表也可能抛异常。这些错误都发生在 `chunk_image` 内部，外层的 `add_documents` 不会把它包装成 marqo 自己的异常，调用方看到的是底层 PyTorch 或 PIL 的报错。理解这一点对排障很重要：图像切图阶段的失败堆栈里不会出现 `MarqoError`。

另一个值得注意的状态变化是检测路径的 `available_models`：第一次写入某个 device 上的图像字段会把模型与 preprocess 二元组写进这个进程级字典，后续所有文档的切图都复用同一份模型实例。也就是说一批文档里第一张图的切图耗时可能远高于后面的图，这不是网络抖动，而是模型加载被摊到了第一次调用上。

## 关键取舍

**第一，网格简单可预测，检测自适应但依赖模型。** `simple` 的九宫格不需要权重、不需要 GPU、块数恒为 10；`fastercnn` 能贴合物体边界，但要加载检测模型、跑前向、做筛选，块数随图片内容变化。默认 method 是 `None` 正好落在这两种之外——先不切，让使用方显式选择代价。

**第二，固定缩略尺寸换一致的输入形状。** 512 与 240 都是写死的，好处是模型输入尺寸稳定、网格框可预计算；代价是大图细节被 resize 抹掉，小图被放大，裁出来的 patch 分辨率与原始像素无关。

**第三，筛选只返回下标，保持框与面积同步。** `filter_boxes` 返回下标而不是副本，调用方按下标裁剪多个容器，避免复制大对象；代价是调用方必须记住同步裁剪所有相关数组，漏一个（`areas` 在 NMS 后没同步裁）就留下不一致状态——虽然这里恰好不影响结果。

**第四，整图框无条件前置。** 用一块冗余的整图换"检索总有整图命中"与"尺寸信息始终可用"，代价是每篇图像文档至少多一个块、多一次向量化。`bboxes_orig[0]` 同时承担尺寸元数据的作用，这个双重用途在源码注释里写明。

**第五，patches 与框不存 ID，靠顺序配对。** 实现最短，但任何后续代码若改变其中一边顺序而不改另一边，配对就静默错位。长度一致性检查能挡住"数量不等"，挡不住"数量相等但错位"。

## 边界与常见误解

- **误解：method 不填就会按 simple 切图。** 实际默认配置 `patch_method = None`，走 no-op 只保留整图；`chunk_image` 签名里的 `method='simple'` 只是函数默认值，写入链路总是显式传索引配置的值。
- **误解：`frcnn` 之类的别名随便写。** 实际只认 `fastercnn` 与 `frcnn` 两个字面量，`faster-rcnn`、`FasterRCNN` 都抛 `ValueError`。
- **误解：detect 路径直接把模型输出的 boxes 当块。** 实际 boxes 只是 `infer` 的结果，还要经 `filter_boxes` 面积/长宽比筛选、`nms` 抑制、整图框前置、整数化，才成为 `self.bboxes`。
- **误解：`bboxes_orig` 是检测模型直接返回的原图坐标。** 实际模型在 240×240 缩略图上推理，坐标由 `rescale_box` 按比例还原；裁剪用的框来自同一列表但属于缩略图空间。
- **误解：no-op 分支的第二个返回值总是坐标框。** 实际字符串输入返回的是原始字符串自身，只有 PIL 图像输入才返回 `(0,0,宽,高)` 四元组。
- **误解：simple 的 3×3 会切出九个块。** 实际还会前置一个整图框，总共十块；且 `generate_boxes` 会丢弃越界框，起点 510 那一行列不会生成。
- **误解：检测模型的 scores 字段会参与筛选。** 实际 NMS 用的分数是 `1 - 面积占比`，源码没有读 `results['scores']`。
- **误解：切图阶段的错误会被包装成 marqo 异常。** 实际 `chunk_image` 内部抛的是 `TypeError`、`ValueError` 或底层 PyTorch/PIL 的报错，`add_documents` 没有在这里做异常翻译。
- **误解：整图框的坐标也要经过 detect 模型的筛选。** 实际整图框是在 `filter_boxes` 与 NMS 之后才拼到 `self.bboxes` 前面的，不参与任何筛选，保证总是存在。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/processing/image.py` | `chunk_image` | 三路分叉与统一 infer/process 调用 |
| `src/marqo/processing/image.py` | `PatchifySimple` | 512 图上的 3×3 网格切块 |
| `src/marqo/processing/image.py` | `generate_boxes` | 网格框生成与越界丢弃 |
| `src/marqo/processing/image.py` | `PatchifyPytorch` | 检测模型加载、前向、筛选、NMS |
| `src/marqo/processing/image.py` | `filter_boxes` | 按下标筛掉面积过小或长宽比过大的框 |
| `src/marqo/processing/image.py` | `rescale_box` | 把缩略图坐标还原到原图尺寸 |
| `src/marqo/processing/image.py` | `patchify_image` | 按框裁出 patch 列表 |
| `src/marqo/processing/image.py` | `get_default_rcnn_params` | 检测模型的阈值与候选数参数 |
| `src/marqo/s2_inference/clip_utils.py` | `format_and_load_CLIP_image` | 把路径、URL、数组统一成 PIL 图像 |
| `src/marqo/s2_inference/s2_inference.py` | `available_models` | 按 (模型, 设备) 缓存检测模型 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | 取 patch_method 并衔接长度一致性检查 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [PyTorch torchvision 目标检测模型文档](https://pytorch.org/vision/stable/models.html#object-detection-instance-segmentation-and-person-keypoint-detection)
- [PIL Image.crop 文档](https://pillow.readthedocs.io/en/stable/reference/Image.html#PIL.Image.Image.crop)
- [OpenSearch nested 字段映射文档](https://opensearch.org/docs/latest/field-types/supported-field-types/nested/)

## 与主核 / AI 的关系

对主核（多模态数据库内核）而言，`chunk_image` 给出的可迁移点是**"派生块必须与源坐标同源"**：patches 与 bboxes_orig 从同一份 bboxes 派生，顺序即配对关系，省掉了显式 ID，但也把一致性压在了顺序上。主核若做图像切片存储，可以用显式的块 ID 与偏移字段替代顺序配对，让"裁图与坐标"在存储层就能互相校验。

对 AI 工程而言，这一页给出三条可迁移经验。**其一，模型输出是中间态而不是结果**：`infer` 只拿原始框，`process` 才做过滤、抑制、坐标还原；把这两段混在一起会让筛选策略无法替换。**其二，坐标空间要显式标注**：240×240 的框直接写进原图元数据是典型的隐蔽错误，`rescale_box` 用统一函数收口是最小成本的防护。**其三，整图块值得保留**：无条件前置的整图让检索总有兜底命中，也让块列表在检测失败时仍不为空——这是用一块冗余换鲁棒性的实际案例。
