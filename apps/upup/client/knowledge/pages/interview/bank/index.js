"use strict"
/**
 * 面试题库 —— 算法 / 后端两类，答案用 md2html 渲染
 *
 * 打开即记录「已浏览」，可收藏；题库内容来自 seed-data.INTERVIEW_BANK（静态）。
 */

const { withTheme } = require("../../../../../shared/core/with-theme.js")
const stores = require("../../../../../shared/knowledge/stores.js")
const md2html = require("../../../../../shared/core/md2html.js").md2html
const seedData = require("../../../../../shared/knowledge/seed-data.js")
const ui = require("../../../../../shared/ui.js")
const mdBlock = require("../../../md-block.js").mdBlock
const syncTheme = require("../../../theme-bridge.js").syncTheme
const interviewBankFeature = require("../../../../../shared/features/knowledge/interview-bank/browser.js")

module.exports = withTheme({
  data: {
    title: "面试题库",
    banks: [
      { key: "algorithm", label: "算法" },
      { key: "interview", label: "后端" }
    ],
    bank: "algorithm",
    categories: [],
    category: "",
    query: "",
    list: [],
    current: null,
    html: "",
    showBookmarks: false,
    viewedCount: 0,
    bookmarkCount: 0
  },

  render: function (state) {
    // 题库列表由 interview-bank 功能类接管；页面只留容器节点。
    return ui.el("div", { class: "kh-page" }, [
      ui.el("div", { class: "kh-page-section", id: "kh-interview-bank" })
    ])
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#kh-interview-bank")
  },

  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    const cur = vm.current
    this.__assignData({
      bank: vm.bank, categories: vm.categories, list: vm.list,
      query: vm.query, category: vm.category, showBookmarks: vm.showBookmarks,
      viewedCount: vm.viewedCount, bookmarkCount: vm.bookmarkCount,
      current: cur, html: cur && cur.answer ? md2html(cur.answer) : ""
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = interviewBankFeature.mount(box, {
      store: stores.interviewBank,
      seedData: seedData,
      onChanged: function () { /* 快照由薄包装或下轮 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === "function") f.unmount()
    })
    this.features = []
  },

  onMount: function (rootElement) {
    this.rootElement = rootElement || this.rootElement
    this.refresh()
    syncTheme(this)

    const originalSetData = this.setData
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      const self = this
      let remounting = false
      this.setData = function (patch) {
        originalSetData.call(self, patch)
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
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  /** 题目详情 */
  renderDetail: function (state) {
    const cur = state.current
    const bookmark = ui.el("button", {
      class: "kh-btn" + (cur.bookmarked ? " primary" : ""),
      text: cur.bookmarked ? "取消收藏" : "收藏",
      onclick: function () { this.onToggleBookmark({ currentTarget: { dataset: { id: cur.id } } }) }.bind(this)
    })
    const close = ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { this.onClose() }.bind(this) })

    return ui.panel({
      title: cur.question,
      children: [
        ui.el("div", { class: "kh-quiz-meta" }, [
          ui.pill(cur.category, "accent"),
          ui.pill(cur.difficulty, "warn")
        ]),
        mdBlock(state.html),
        ui.el("div", { class: "kh-actions" }, [bookmark, close])
      ]
    })
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const source = seedData.INTERVIEW_BANK[this.data.bank]
    const categories = []
    source.forEach(function (q) {
      if (categories.indexOf(q.category) < 0) categories.push(q.category)
    })

    const q = (this.data.query || "").trim().toLowerCase()
    const state = stores.interviewBank.get()
    let list = source
    if (this.data.showBookmarks) list = list.filter(function (item) { return state.bookmarks.indexOf(item.id) >= 0 })
    if (this.data.category) list = list.filter(function (item) { return item.category === this.data.category }, this)
    if (q) list = list.filter(function (item) { return item.question.toLowerCase().indexOf(q) >= 0 })

    this.setData({
      categories: categories,
      viewedCount: state.viewed.length,
      bookmarkCount: state.bookmarks.length,
      list: list.map(function (item) {
        return {
          id: item.id,
          question: item.question,
          category: item.category,
          difficulty: item.difficulty,
          viewed: state.viewed.indexOf(item.id) >= 0,
          bookmarked: state.bookmarks.indexOf(item.id) >= 0
        }
      })
    })
  },

  onSwitchBank (e) {
    this.setData({ bank: e.currentTarget.dataset.key, category: "" })
    this.refresh()
  },

  onPickCategory (e) {
    const cat = e.currentTarget.dataset.cat
    this.setData({ category: this.data.category === cat ? "" : cat })
    this.refresh()
  },

  onSearch (e) {
    this.setData({ query: e.detail.value })
    this.refresh()
  },

  onToggleBookmarks () {
    this.setData({ showBookmarks: !this.data.showBookmarks })
    this.refresh()
  },

  onOpen (e) {
    const id = e.currentTarget.dataset.id
    const source = seedData.INTERVIEW_BANK[this.data.bank]
    let found = null
    for (let i = 0; i < source.length; i++) {
      if (source[i].id === id) found = source[i]
    }
    if (!found) return
    stores.interviewBank.markViewed(id)
    this.setData({
      current: {
        id: found.id,
        question: found.question,
        category: found.category,
        difficulty: found.difficulty,
        bookmarked: stores.interviewBank.isBookmarked(id)
      },
      html: md2html(found.answer)
    })
    this.refresh()
  },

  onToggleBookmark (e) {
    const id = e.currentTarget.dataset.id
    stores.interviewBank.toggleBookmark(id)
    this.refresh()
    const cur = this.data.current
    if (cur && cur.id === id) this.setData({ "current.bookmarked": stores.interviewBank.isBookmarked(id) })
  },

  onClose () {
    this.setData({ current: null, html: "" })
  },

  onShareAppMessage () {
    return { title: "Reading Radar · 面试题库", path: "/knowledge/pages/interview/bank/index" }
  }
})
