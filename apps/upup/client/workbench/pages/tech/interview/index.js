/**
 * 面试题库 · 列表
 *
 * 排序：收藏优先，其次按创建时间倒序。
 * 长按卡片可收藏 / 取消收藏 / 删除。
 *
 * B1 Task 10：列表渲染交给 shared/features/interview/browser.js；页面只留容器与
 * 兼容薄包装（旧事件方法与 setData 快照字段继续产出，供 harness 测试使用）。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const interviewFeature = require('../../../../../shared/features/interview/browser.js')

module.exports = withTheme({
  data: {
    title: '面试题库',
    items: [],
    count: 0,
    starredCount: 0
  },

  render: function (state) {
    return ui.el('div', { class: 'wb-page wb-' }, [
      ui.el('div', { class: 'wb-page-section', id: 'wb-tech-interview' })
    ])
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-tech-interview')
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
    this.__assignData({
      items: vm.items.map(function (item) {
        return {
          id: item.id,
          question: item.question,
          color: item.color,
          categoryLabel: item.categoryLabel,
          difficultyLabel: item.difficultyLabel,
          difficultyColor: item.difficultyColor,
          reviewCount: item.reviewCount,
          starred: item.starred
        }
      }),
      count: vm.count,
      starredCount: vm.starredCount
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = interviewFeature.mount(box, {
      onChanged: function () { /* 兼容快照由薄包装或下轮 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === 'function') f.unmount()
    })
    this.features = []
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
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
    this.refresh()
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const list = stores.interview.getAll().slice()

    list.sort(function (a, b) {
      if (!!a.starred !== !!b.starred) return a.starred ? -1 : 1
      return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
    })

    const items = list.map(function (q) {
      const cat = constants.techCategory(q.category)
      const diff = constants.difficulty(q.difficulty)
      return {
        id: q.id,
        question: q.question,
        color: cat.color,
        categoryLabel: cat.label,
        difficultyLabel: diff.label,
        difficultyColor: diff.color,
        reviewCount: q.reviewCount || 0,
        starred: !!q.starred
      }
    })

    this.setData({
      items: items,
      count: items.length,
      starredCount: items.filter(function (i) { return i.starred }).length
    })
  },

  onOpen (e) {
    platform.navigateTo('/workbench/' + e.currentTarget.dataset.id)
  },

  onCreate () {
    platform.navigateTo('/workbench/pages/tech/interview/detail')
  },

  onLongPress (e) {
    const id = e.currentTarget.dataset.id
    const item = stores.interview.find(id)
    if (!item) return

    const self = this
    platform.showActionSheet({
      itemList: [item.starred ? '取消收藏' : '收藏', '删除'],
      success: function (res) {
        if (res.tapIndex === 0) {
          stores.interview.update(id, { starred: !item.starred })
          self.refresh()
          platform.showToast({ title: item.starred ? '已取消收藏' : '已收藏', icon: 'none' })
          return
        }
        platform.showModal({
          title: '删除题目？',
          content: '「' + item.question + '」删除后无法恢复。',
          confirmText: '删除',
          confirmColor: '#E5484D',
          success: function (m) {
            if (!m.confirm) return
            stores.interview.remove(id)
            self.refresh()
            platform.showToast({ title: '已删除', icon: 'success' })
          }
        })
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 面试题库', path: '/pages/tech/interview/index' }
  }
})
