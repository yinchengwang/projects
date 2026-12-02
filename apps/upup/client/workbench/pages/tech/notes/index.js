/**
 * 技术笔记 · 列表
 *
 * 排序：置顶优先，其次按更新时间倒序。
 * 长按卡片可置顶 / 删除。
 *
 * B1 Task 10：列表渲染交给 shared/features/notes/browser.js；页面只留容器与
 * 兼容薄包装（旧事件方法与 setData 快照字段继续产出，供 harness 测试使用）。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const dateUtil = require('../../../../../shared/core/date.js')
const md = require('../../../../../shared/core/md.js')
const notesFeature = require('../../../../../shared/features/notes/browser.js')

module.exports = withTheme({
  data: {
    title: '技术笔记',
    items: [],
    count: 0,
    pinnedCount: 0
  },

  render: function (state) {
    // 列表由 notes 功能类挂载；页面只输出容器节点。
    return ui.el('div', { class: 'wb-page wb-' }, [
      ui.el('div', { class: 'wb-page-section', id: 'wb-tech-notes' })
    ])
  },

  /** 测试桩 document.body 没有 querySelector，取不到容器就返回 null */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-tech-notes')
  },

  /** 只写 data / state，不触发整树重绘 */
  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  /** 从逻辑核写回页面兼容快照（excerpt → preview，与 refresh 的字段形状一致） */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      items: vm.items.map(function (item) {
        const raw = stores.techNotes.find(item.id)
        return {
          id: item.id,
          title: item.title,
          color: item.color,
          categoryLabel: item.categoryLabel,
          time: item.time,
          preview: item.excerpt,
          tags: item.tags,
          pinned: item.pinned
        }
      }),
      count: vm.count,
      pinnedCount: vm.pinnedCount
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = notesFeature.mount(box, {
      onChanged: function () { /* 动作后由薄包装或下轮 refresh 同步快照 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  /** 卸载功能实例 */
  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === 'function') f.unmount()
    })
    this.features = []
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

  onLoad () {
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const list = stores.techNotes.getAll().slice()

    list.sort(function (a, b) {
      if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1
      const ta = new Date(a.updatedAt || a.createdAt || 0).getTime()
      const tb = new Date(b.updatedAt || b.createdAt || 0).getTime()
      return tb - ta
    })

    const items = list.map(function (n) {
      const cat = constants.techCategory(n.category)
      return {
        id: n.id,
        title: n.title,
        color: cat.color,
        categoryLabel: cat.label,
        time: dateUtil.formatRelative(n.updatedAt || n.createdAt),
        preview: md.preview(n.content, 60),
        tags: (n.tags || []).slice(0, 3),
        pinned: !!n.pinned
      }
    })

    this.setData({
      items: items,
      count: items.length,
      pinnedCount: items.filter(function (i) { return i.pinned }).length
    })
  },

  onOpen (e) {
    platform.navigateTo('/workbench/' + e.currentTarget.dataset.id)
  },

  onCreate () {
    platform.navigateTo('/workbench/pages/tech/notes/detail')
  },

  /** 长按：置顶 / 取消置顶 / 删除 */
  onLongPress (e) {
    const id = e.currentTarget.dataset.id
    const note = stores.techNotes.find(id)
    if (!note) return

    const self = this
    const actions = [note.pinned ? '取消置顶' : '置顶', '删除']

    platform.showActionSheet({
      itemList: actions,
      itemColor: '#0F172A',
      success: function (res) {
        if (res.tapIndex === 0) {
          stores.techNotes.update(id, { pinned: !note.pinned })
          self.refresh()
          platform.showToast({ title: note.pinned ? '已取消置顶' : '已置顶', icon: 'none' })
          return
        }
        platform.showModal({
          title: '删除笔记？',
          content: '「' + note.title + '」删除后无法恢复。',
          confirmText: '删除',
          confirmColor: '#E5484D',
          success: function (m) {
            if (!m.confirm) return
            stores.techNotes.remove(id)
            self.refresh()
            platform.showToast({ title: '已删除', icon: 'success' })
          }
        })
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 技术笔记', path: '/pages/tech/notes/index' }
  }
})
