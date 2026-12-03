"use strict"
/**
 * detail —— 足迹详情
 *
 * 读记录 + 照片，照片用 objectURL 预览（用完 revoke），删除时连带删照片。
 *
 * B3 Task 14：详情渲染交给 shared/features/trip/trip-detail/browser.js；页面
 * 保留旧 render 与事件方法作为兼容路径（harness 桩下 features 为空时仍输出
 * 原有 DOM 与 setData 快照），浏览器路径由功能类接管容器并从地址栏读 id。
 */

const store = require("../../../shared/trip/store.js")
const format = require("../../../shared/trip/format.js")
const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const detailFeature = require("../../../shared/features/trip/trip-detail/browser.js")

const PAGE = {
  data: {
    title: "详情",
    id: "",
    trip: null,
    photos: [],
    loading: false
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    const self = this
    const recordId = this.readId()

    const originalSetData = this.setData
    // browser.js 的 setData 会清空重建 #app-main；用函数引用判定避免 CJS 单例二次进入形成包装链。
    // 必须放在所有 setData 之前（含无 id 的空态分支），否则该分支提前 return 会让
    // 后续 setData 绕过包装，整树重绘后功能实例挂在被摘除的旧容器上 → 首屏空白。
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        // 重入守卫：页面内部写快照不应再次触发卸载/重挂。
        if (self.__remounting) return
        if (self.features && self.features.length) {
          self.__remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement)
          } finally {
            self.__remounting = false
          }
        }
      }
      this.__wrappedSetData = this.setData
      this.__wrappedOriginalSetData = originalSetData
    }

    let pending = null
    if (!recordId) {
      // lead 裁决 A：无 id 分支也要 setData 触发 draw，否则删 browser.js
      // 末尾 draw 后该路径首屏空白；空态字段与 data 定义一致。
      this.setData({ id: "", trip: null, photos: [], loading: false })
    } else {
      this.setData({ id: recordId, loading: true })
      pending = store.get(recordId).then(function (t) {
        if (!t) {
          self.setData({ trip: null, photos: [], loading: false })
          return null
        }
        self.setData({
          loading: false,
          trip: {
            id: t.id,
            title: t.title || "未命名",
            dateText: format.ymdPretty(t.date),
            location: t.location || "",
            weather: t.weather || "",
            companions: t.companions || "",
            notes: t.notes || "",
            tagsText: (t.tags || []).join(" ")
          }
        })
        return store.getPhotoUrls(recordId).then(function (urls) {
          self.setData({ photos: urls })
        })
      })
    }

    this.__mountFeatures(this.rootElement)
    return pending
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  /** 测试桩 document.body 没有 querySelector，取不到容器就返回 null */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#trip-feature-root")
  },

  /** 只写 data / state，不触发整树重绘 */
  __assignData: function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      this.data[key] = patch[key]
      if (this.state) this.state[key] = patch[key]
    }, this)
  },

  /** 从功能核写回页面兼容快照（照片 URL 经 store.getPhotoUrls 透传） */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    const t = vm.trip
    this.__assignData({
      id: vm.id || this.data.id,
      loading: false,
      trip: t ? {
        id: t.id,
        title: t.title || "未命名",
        dateText: t.dateText || "",
        location: t.location || "",
        weather: t.weather || "",
        companions: t.companions || "",
        notes: t.notes || "",
        tagsText: t.tagsText || ""
      } : null,
      photos: (vm.photos || []).map(function (p) { return { url: p.url } })
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = detailFeature.mount(box, {
      store: store,
      recordId: this.readId(),
      onDeleted: function () { platform.navigateTo("/trip/pages/index") }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  /** 卸载功能实例 */
  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === "function") f.unmount()
    })
    this.features = []
  },

  /**
   * 渲染。
   * 浏览器路径（features 已挂载）只输出空容器，功能类写入完整详情；
   * harness 路径（features 为空）保留原有渲染，旧断言继续通过。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "trip-feature-root" })
    }
    const self = this
    const t = state.trip
    if (!t) {
      return ui.el("div", { class: "trip-page", id: "trip-feature-root" }, [
        ui.pageHead({ title: "详情" }),
        ui.panel({ children: [ui.empty("记录不存在或已删除", "返回列表看看别的")] }),
        ui.el("div", { class: "trip-actions" }, [
          ui.el("a", { class: "trip-btn", href: "/trip/pages/index", text: "返回列表" })
        ])
      ])
    }

    const photoNodes = (state.photos || []).map(function (p) {
      const img = ui.el("img", { class: "trip-photo-img", src: p.url })
      img.addEventListener("click", function () { self.onPreview(p.url) })
      return img
    })

    const backLink = ui.el("a", { class: "trip-btn", href: "/trip/pages/index", text: "返回" })
    const deleteButton = ui.el("button", { class: "trip-btn danger", text: "删除" })
    deleteButton.addEventListener("click", function () { self.onDelete() })

    return ui.el("div", { class: "trip-page", id: "trip-feature-root" }, [
      ui.pageHead({ eyebrow: t.dateText, title: t.title, sub: t.location }),
      ui.panel({
        title: "记录",
        children: [
          ui.kv([
            ["日期", t.dateText],
            ["地点", t.location || "未填"],
            ["天气", t.weather || "未填"],
            ["同行", t.companions || "未填"],
            ["标签", t.tagsText || "无"]
          ]),
          t.notes ? ui.block({ title: "备注", children: [ui.el("p", { text: t.notes })] }) : null
        ].filter(Boolean)
      }),
      photoNodes.length
        ? ui.panel({ title: "照片 · " + photoNodes.length + " 张", children: [ui.el("div", { class: "trip-photos" }, photoNodes)] })
        : null,
      ui.el("div", { class: "trip-actions" }, [backLink, deleteButton])
    ].filter(Boolean))
  },

  /** 从地址栏查询串取记录 id */
  readId: function () {
    if (typeof window !== "undefined" && window.location && typeof window.location.search === "string") {
      const match = /[?&]id=([^&]+)/.exec(window.location.search)
      if (match) return decodeURIComponent(match[1])
    }
    return this.state.id || ""
  },

  /** 预览照片 */
  onPreview: function (url) {
    const urls = (this.state.photos || []).map(function (p) { return p.url }).filter(Boolean)
    return platform.previewImage({ current: url, urls: urls })
  },

  /** 删除（含照片，兼容薄包装：浏览器路径由功能类处理） */
  onDelete: function () {
    const self = this
    return platform.showModal({
      title: "删除记录",
      content: "确定要删除这条足迹吗？照片也会一并删除。",
      confirmText: "删除",
      confirmColor: "#d33"
    }).then(function (r) {
      if (!r.confirm) return null
      return store.remove(self.state.id).then(function () {
        platform.showToast({ title: "已删除", icon: "success" })
        platform.navigateTo("/trip/pages/index")
      })
    })
  }
}

if (typeof global !== "undefined" && typeof global.__TRIP_PAGE__ === "function") global.__TRIP_PAGE__(PAGE)

module.exports = PAGE
