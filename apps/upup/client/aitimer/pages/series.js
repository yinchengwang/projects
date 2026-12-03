"use strict"
/**
 * series —— 每日一特性的领域系列页
 *
 * 地址栏带 seriesId，在 /api/aitimer/index 的 learn 集合里找到对应系列，
 * 列出系列下的全部文档（README 是系列首页，标「系列首页」）。
 */

const ui = require("../../../shared/ui.js")
const plainText = require("../md-block.js").plainText
const seriesFeature = require("../../../shared/features/aitimer/series/browser.js")

const PAGE = {
  data: {
    title: "每日一特性",
    loading: false,
    error: "",
    seriesId: "",
    series: null,
    docs: []
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    const self = this

    const originalSetData = this.setData
    // browser.js 的 setData 会清空重建 #app-main；用函数引用判定避免 CJS 单例二次进入形成包装链。
    // 必须放在 refresh() 之前：refresh 先跑会在包装生效前重绘整树，
    // 功能实例随后挂到已被摘除的旧容器上 → 首屏空白（与 trip/pages/detail.js 同一坑）。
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

    this.refresh()
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  /** 测试桩的根节点没有 querySelector 方法，取不到容器就返回 null */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#at-feature-root")
  },

  /** 只写 data / state，不触发整树重绘 */
  __assignData: function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      this.data[key] = patch[key]
      if (this.state) this.state[key] = patch[key]
    }, this)
  },

  /** 从功能核写回页面兼容快照 */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      loading: vm.loading,
      error: vm.error,
      seriesId: vm.seriesId,
      series: vm.series,
      docs: vm.docs
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const self = this
    const handle = seriesFeature.mount(box, {
      seriesId: this.readSeriesId(),
      api: this.api || {
        getIndex: function () {
          return fetch("/api/aitimer/index").then(function (res) {
            if (!res.ok) throw new Error("HTTP " + res.status)
            return res.json()
          }).then(function (data) {
            if (!data || data.ok !== true) throw new Error((data && data.error) || "接口未返回成功标记")
            return data
          })
        }
      },
      onChanged: function () { /* 快照由页面 refresh 的 setData 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
    handle.refresh(this.readSeriesId())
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
   * 浏览器路径（features 已挂载）只输出空容器，功能类写入完整系列列表；
   * harness 路径（features 为空）保留原有渲染，旧断言继续通过。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "at-feature-root" })
    }
    if (state.loading) {
      return ui.el("div", { class: "aitimer-page", id: "at-feature-root" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "加载中…" }),
        ui.panel({ children: [ui.empty("加载中…", "正在读取领域系列")] })
      ])
    }

    if (state.error) {
      return ui.el("div", { class: "aitimer-page", id: "at-feature-root" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "系列加载失败" }),
        ui.panel({ children: [ui.empty("系列加载失败", state.error)] })
      ])
    }

    const s = state.series
    if (!s) {
      return ui.el("div", { class: "aitimer-page", id: "at-feature-root" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "系列不存在" }),
        ui.panel({ children: [ui.empty("找不到该领域系列", "返回概览页重新选择")] }),
        ui.el("div", { class: "aitimer-nav" }, [
          ui.el("a", { class: "aitimer-nav-link", href: "/aitimer/pages/index", text: "← 返回产物概览" })
        ])
      ])
    }

    const rows = (state.docs || []).map(function (d) {
      return ui.el("a", { class: "aitimer-item", href: "/aitimer/pages/doc?id=" + encodeURIComponent(d.id) }, [
        ui.el("span", { class: "aitimer-item-date", text: d.date || "" }),
        ui.el("span", { class: "aitimer-item-main" }, [
          ui.el("span", { class: "aitimer-item-title", text: d.title || d.id }),
          ui.el("span", { class: "aitimer-item-meta" }, buildMeta(d))
        ])
      ])
    })

    return ui.el("div", { class: "aitimer-page", id: "at-feature-root" }, [
      ui.pageHead({
        eyebrow: "每日一特性",
        title: plainText(s.name || s.id),
        sub: plainText(s.desc || "")
      }),
      ui.panel({
        title: "系列文章 · " + (state.docs || []).length + " 篇",
        children: rows.length ? rows : [ui.empty("该系列还没有文章", "定时任务跑一次就会出现")]
      }),
      ui.el("div", { class: "aitimer-nav" }, [
        ui.el("a", { class: "aitimer-nav-link", href: "/aitimer/pages/index", text: "← 返回产物概览" })
      ])
    ])
  },

  /** 拉索引，找到 learn 集合里的对应系列 */
  refresh: function () {
    const self = this
    const seriesId = this.readSeriesId()
    if (!seriesId) {
      this.setData({ loading: false, error: "地址栏缺少 series id 参数" })
      return Promise.resolve(null)
    }
    this.setData({ loading: true, error: "", seriesId: seriesId })
    return fetch("/api/aitimer/index").then(function (res) {
      if (!res.ok) throw new Error("HTTP " + res.status)
      return res.json()
    }).then(function (data) {
      if (!data || data.ok !== true) {
        throw new Error((data && data.error) || "接口未返回成功标记")
      }
      const series = findSeries(data.collections || [], seriesId)
      self.setData({
        loading: false,
        error: "",
        series: series,
        docs: series ? (series.docs || []) : []
      })
      return series
    }).catch(function (err) {
      self.setData({
        loading: false,
        error: err && err.message ? err.message : "未知错误"
      })
      return null
    })
  },

  /** 从地址栏查询串取系列 id */
  readSeriesId: function () {
    if (typeof window !== "undefined" && window.location && typeof window.location.search === "string") {
      const match = /[?&]id=([^&]*)/.exec(window.location.search)
      if (match) return decodeURIComponent(match[1])
    }
    return this.state.seriesId || ""
  }
}

/**
 * 在集合列表里找系列。
 * @param {Array} collections 集合数组
 * @param {string} seriesId 系列 id
 * @returns {object|null}
 */
function findSeries (collections, seriesId) {
  for (let i = 0; i < collections.length; i++) {
    const items = collections[i].docs || []
    for (let j = 0; j < items.length; j++) {
      const s = items[j]
      if (s && s.id === seriesId && Array.isArray(s.docs)) return s
    }
  }
  return null
}

/**
 * 组装一项文档的标签行：难度、状态、标签、系列首页标记。
 * @param {object} d 文档
 * @returns {Array} DOM 节点数组
 */
function buildMeta (d) {
  const out = []
  const meta = d.meta || {}
  if (d.isIndex) out.push(ui.pill("系列首页", "accent"))
  if (meta.difficulty) out.push(ui.pill(difficultyLabel(meta.difficulty)))
  if (meta.status) out.push(ui.pill(meta.status, statusTone(meta.status)))
  const tags = meta.tags || []
  tags.forEach(function (t) {
    out.push(ui.el("span", { class: "aitimer-item-desc", text: "#" + t }))
  })
  return out
}

/**
 * 难度中文化。
 * @param {string} v 原始难度
 * @returns {string}
 */
function difficultyLabel (v) {
  const map = { easy: "简单", medium: "中等", hard: "困难" }
  return map[String(v).toLowerCase()] || String(v)
}

/**
 * 状态配色。
 * @param {string} v 原始状态
 * @returns {string} tone
 */
function statusTone (v) {
  const s = String(v).toLowerCase()
  if (s === "done" || s === "已完成") return "ok"
  if (s === "todo" || s === "doing" || s === "进行中") return "warn"
  return ""
}

if (typeof global !== "undefined" && typeof global.__AITIMER_PAGE__ === "function") global.__AITIMER_PAGE__(PAGE)

module.exports = PAGE
