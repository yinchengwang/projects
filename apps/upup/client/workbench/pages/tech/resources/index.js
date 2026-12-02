/**
 * 资源收藏
 *
 * 无独立详情页，编辑通过内联面板完成（fixed 覆盖层）。
 * 排序：未归档优先，其次按星级倒序，再按创建时间。
 *
 * B1 Task 10：列表渲染交给 shared/features/resources/browser.js；页面保留
 * 编辑面板与全部事件方法（兼容薄包装），并继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const resourcesFeature = require('../../../../../shared/features/resources/browser.js')

module.exports = withTheme({
  data: {
    title: '资源收藏',
    items: [],
    count: 0,
    archivedCount: 0,

    // 编辑面板
    editing: false,
    isEdit: false,
    resourceId: '',
    formTitle: '',
    formUrl: '',
    formType: 'article',
    formCategory: 'frontend',
    formStars: 3,
    formNote: '',
    formArchived: false,

    types: [],
    categories: [],
    starOptions: [1, 2, 3, 4, 5]
  },

  render: function (state) {
    const children = [
      ui.el('div', { class: 'wb-page-section', id: 'wb-tech-resources' })
    ]
    if (state.editing || state.open || state.showForm) {
      children.push(ui.panel({ title: '编辑内容', children: [ui.el('p', { class: 'wb-muted', text: '表单字段可通过下方详情页操作。' })] }))
    }
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== 'function') return null
    return root.querySelector('#wb-tech-resources')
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
          title: item.title,
          color: item.color,
          typeLabel: item.typeLabel,
          categoryLabel: item.categoryLabel,
          url: item.url,
          note: '',
          stars: item.stars,
          archived: item.archived
        }
      }),
      count: vm.count,
      archivedCount: vm.archivedCount
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = resourcesFeature.mount(box, {
      openUrl: function (url) { platform.navigateTo(url) },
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
    const list = stores.resources.getAll().slice()

    list.sort(function (a, b) {
      if (!!a.archived !== !!b.archived) return a.archived ? 1 : -1
      if ((b.stars || 0) !== (a.stars || 0)) return (b.stars || 0) - (a.stars || 0)
      return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
    })

    const items = list.map(function (r) {
      const cat = constants.techCategory(r.category)
      const type = constants.resourceType(r.type)
      return {
        id: r.id,
        title: r.title,
        color: cat.color,
        typeLabel: type.label,
        categoryLabel: cat.label,
        url: r.url || '',
        note: r.note || '',
        stars: r.stars || 0,
        archived: !!r.archived
      }
    })

    this.setData({
      items: items,
      count: items.length,
      archivedCount: items.filter(function (i) { return i.archived }).length
    })
  },

  // ==================== 卡片操作 ====================

  onOpen (e) {
    const id = e.currentTarget.dataset.id
    const item = stores.resources.find(id)
    if (!item) return

    const self = this
    const actions = ['编辑']
    if (item.url) actions.push('复制链接')
    actions.push(item.archived ? '取消归档' : '归档')
    actions.push('删除')

    platform.showActionSheet({
      itemList: actions,
      success: function (res) {
        const label = actions[res.tapIndex]

        if (label === '编辑') {
          self.openPanel(item)
          return
        }
        if (label === '复制链接') {
          wx.setClipboardData({
            data: item.url,
            success: function () { platform.showToast({ title: '已复制链接', icon: 'success' }) }
          })
          return
        }
        if (label === '归档' || label === '取消归档') {
          stores.resources.update(id, { archived: !item.archived })
          self.refresh()
          platform.showToast({ title: item.archived ? '已取消归档' : '已归档', icon: 'none' })
          return
        }
        platform.showModal({
          title: '删除资源？',
          content: '「' + item.title + '」删除后无法恢复。',
          confirmText: '删除',
          confirmColor: '#E5484D',
          success: function (m) {
            if (!m.confirm) return
            stores.resources.remove(id)
            self.refresh()
            platform.showToast({ title: '已删除', icon: 'success' })
          }
        })
      }
    })
  },

  // ==================== 编辑面板 ====================

  onCreate () {
    this.openPanel(null)
  },

  openPanel (item) {
    const isEdit = !!item
    const type = item ? item.type : 'article'
    const category = item ? item.category : 'frontend'

    this.setData({
      editing: true,
      isEdit: isEdit,
      resourceId: isEdit ? item.id : '',
      formTitle: isEdit ? item.title : '',
      formUrl: isEdit ? (item.url || '') : '',
      formType: type,
      formCategory: category,
      formStars: isEdit ? (item.stars || 3) : 3,
      formNote: isEdit ? (item.note || '') : '',
      formArchived: isEdit ? !!item.archived : false,
      types: this.buildTypes(type),
      categories: this.buildCategories(category)
    })
  },

  onClosePanel () {
    this.setData({ editing: false })
  },

  buildTypes (activeKey) {
    return constants.RESOURCE_TYPES.map(function (t) {
      return { key: t.key, label: t.label, active: t.key === activeKey }
    })
  },

  buildCategories (activeKey) {
    return constants.TECH_CATEGORIES.map(function (c) {
      return { key: c.key, label: c.label, color: c.color, active: c.key === activeKey }
    })
  },

  onFormTitle (e) {
    this.setData({ formTitle: e.detail.value })
  },

  onFormUrl (e) {
    this.setData({ formUrl: e.detail.value })
  },

  onFormNote (e) {
    this.setData({ formNote: e.detail.value })
  },

  onFormType (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ formType: key, types: this.buildTypes(key) })
  },

  onFormCategory (e) {
    const key = e.currentTarget.dataset.key
    this.setData({ formCategory: key, categories: this.buildCategories(key) })
  },

  onFormStars (e) {
    this.setData({ formStars: Number(e.currentTarget.dataset.star) })
  },

  onToggleArchived () {
    this.setData({ formArchived: !this.data.formArchived })
  },

  onSave () {
    const title = String(this.data.formTitle || '').trim()
    if (!title) {
      platform.showToast({ title: '请输入标题', icon: 'none' })
      return
    }

    const payload = {
      title: title,
      url: String(this.data.formUrl || '').trim(),
      type: this.data.formType,
      category: this.data.formCategory,
      stars: this.data.formStars,
      note: String(this.data.formNote || '').trim(),
      archived: this.data.formArchived
    }

    if (this.data.isEdit) {
      stores.resources.update(this.data.resourceId, payload)
    } else {
      stores.resources.add(payload)
    }

    this.setData({ editing: false })
    this.refresh()
    platform.showToast({ title: '已保存', icon: 'success' })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 资源收藏', path: '/pages/tech/resources/index' }
  }
})
