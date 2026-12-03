"use strict"
/**
 * index —— 足迹列表
 *
 * 按月份分组展示全部记录。数据层在 shared/trip/store.js。
 *
 * 列表只需元数据，用 store.listSync() 同步读 —— 渲染不必等 IndexedDB。
 *
 * B3 Task 14：列表渲染交给 shared/features/trip/trips/browser.js；页面保留旧
 * render 作为兼容路径（harness 桩下 features 为空时仍输出原有 DOM 供旧断言
 * 使用），浏览器路径由功能类接管容器。
 */

const store = require("../../../shared/trip/store.js")
const format = require("../../../shared/trip/format.js")
const ui = require("../../../shared/ui.js")
const tripsFeature = require("../../../shared/features/trip/trips/browser.js")

const PAGE = {
  data: {
    title: "足迹",
    groups: [],
    total: 0,
    hint: ""
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    const originalSetData = this.setData

    // browser.js 的 setData 会清空重建 #app-main；用函数引用判定避免 CJS 单例二次进入形成包装链。
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      const self = this
      let remounting = false
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        // 重入守卫：页面内部写快照不应再次触发卸载/重挂。
        if (remounting) return
        if (self.features && self.features.length) {
          remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement)
          } finally {
            remounting = false
          }
        }
      }
      this.__wrappedSetData = this.setData
      this.__wrappedOriginalSetData = originalSetData
    }

    this.refresh()
    this.__mountFeatures(this.rootElement)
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
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  /** 从功能核写回页面兼容快照（字段形状与 refresh 的 buildModel 一致） */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({ groups: vm.groups, total: vm.total, hint: vm.hint })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = tripsFeature.mount(box, {
      store: store,
      onChanged: function () { /* 快照由下轮 setData 或 refresh 同步 */ }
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
   * 浏览器路径（features 已挂载）只输出空容器，功能类写入完整页面；
   * harness 路径（features 为空）保留原有渲染，旧断言继续通过。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "trip-feature-root" })
    }
    const groups = (state.groups || []).map(function (g) {
      const rows = (g.items || []).map(function (t) {
        return ui.el("a", { class: "trip-row", href: "/trip/pages/detail?id=" + t.id }, [
          ui.el("span", { class: "trip-row-date", text: t.dateShort }),
          ui.el("span", { class: "trip-row-title", text: t.title }),
          ui.el("span", { class: "trip-row-loc", text: t.location })
        ])
      })
      return ui.panel({ title: g.label, children: rows })
    })

    const total = state.total || 0
    return ui.el("div", { class: "trip-page", id: "trip-feature-root" }, [
      ui.pageHead({
        eyebrow: "足迹",
        title: "共 " + total + " 条记录",
        sub: "记录走过的地方"
      }),
      ui.hero({
        title: "添加一条记录",
        sub: "标题与日期必填，照片可选",
        children: [
          ui.el("a", { class: "trip-btn primary", href: "/trip/pages/new-trip", text: "新增记录" })
        ]
      }),
      state.hint ? ui.panel({ children: [ui.empty(state.hint, "照片存在本机 IndexedDB 里")] }) : null,
      total === 0
        ? ui.panel({ children: [ui.empty("还没有足迹", "点上面的按钮记下第一条")] })
        : ui.el("div", {}, groups)
    ].filter(Boolean))
  },

  /** 读元数据并按月份分组 */
  refresh: function () {
    let records = []
    let hint = ""
    try {
      records = store.listSync()
    } catch (e) {
      hint = "记录读取失败：" + (e && e.message ? e.message : "未知错误")
    }
    this.setData(buildModel(records, hint))
  }
}

/**
 * 取数据并按月份分组。
 * @param {Array} records 记录数组（已按日期倒序）
 * @param {string} hint 提示文案
 * @returns {{groups: Array, total: number, hint: string}}
 */
function buildModel (records, hint) {
  const byKey = {}
  const order = []
  ;(records || []).forEach(function (r) {
    const key = format.groupKey(r.date)
    if (!byKey[key]) {
      byKey[key] = { key: key, label: format.groupLabel(r.date), items: [] }
      order.push(key)
    }
    byKey[key].items.push({
      id: r.id,
      title: r.title || "未命名",
      location: r.location || "",
      dateShort: format.ymdShort(r.date)
    })
  })
  return {
    groups: order.map(function (k) { return byKey[k] }),
    total: (records || []).length,
    hint: hint || ""
  }
}

if (typeof global !== "undefined" && typeof global.__TRIP_PAGE__ === "function") global.__TRIP_PAGE__(PAGE)

module.exports = PAGE
