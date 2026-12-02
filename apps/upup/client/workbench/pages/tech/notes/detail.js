/**
 * 技术笔记 · 详情 / 编辑
 *
 * 带 id 为编辑，不带为新建。内容支持 Markdown，预览用 rich-text。
 *
 * B1 Task 10：详情数据读取交给 shared/features/notes/core.js；页面保留
 * 表单渲染与全部事件方法（兼容薄包装），并继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const md = require('../../../../../shared/core/md.js')
const notesCore = require('../../../../../shared/features/notes/core.js')

module.exports = withTheme({
  data: {
    title: '笔记',
    isEdit: false,
    noteId: '',

    formTitle: '',
    content: '',
    category: 'frontend',
    tagsText: '',
    categories: [],

    preview: false,
    html: '',
    saving: false
  },

  render: function (state) {
    // 详情表单由页面渲染；功能类只提供逻辑核用于读取详情（view(id)）。
    const children = [
      ui.el('p', { class: 'wb-label', text: '标题' }),
      ui.el('input', { class: 'wb-input', value: state.formTitle || '', placeholder: '标题' }),
      ui.el('p', { class: 'wb-label', text: '内容' }),
      ui.el('pre', { class: 'wb-record-preview', text: state.content || '' })
    ]
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  /** 当前详情逻辑核：优先用功能类 core（页面单例），无则直接用 stores */
  __noteCore: function () {
    if (!this.__core) this.__core = notesCore.create({ store: stores.techNotes })
    return this.__core
  },

  onLoad (query) {
    const id = (query && query.id) || ''
    const isEdit = !!id
    // 功能类 view(id) 返回单条详情视图；页面表单字段继续从原始 store 读。
    const detail = this.__noteCore().view(id || undefined).detail
    const note = detail || null

    this.setData({
      isEdit: isEdit,
      noteId: id,
      formTitle: note ? note.title : '',
      content: note ? note.content : '## 新笔记\n\n在这里书写你的想法…',
      category: note ? note.category : 'frontend',
      tagsText: note ? (note.tags || []).join(', ') : '',
      categories: this.buildCategories(note ? note.category : 'frontend')
    })
  },

  buildCategories (activeKey) {
    return constants.TECH_CATEGORIES.map(function (c) {
      return {
        key: c.key,
        label: c.label,
        color: c.color,
        active: c.key === activeKey
      }
    })
  },

  onTitle (e) {
    this.setData({ formTitle: e.detail.value })
  },

  onContent (e) {
    this.setData({ content: e.detail.value })
    if (this.data.preview) this.renderPreview()
  },

  onTags (e) {
    this.setData({ tagsText: e.detail.value })
  },

  onCategory (e) {
    const key = e.currentTarget.dataset.key
    this.setData({
      category: key,
      categories: this.buildCategories(key)
    })
  },

  onTogglePreview () {
    const next = !this.data.preview
    this.setData({ preview: next })
    if (next) this.renderPreview()
  },

  renderPreview () {
    this.setData({ html: md.render(this.data.content, this.data.isDark) })
  },

  /** 解析标签：支持逗号、顿号、空格分隔，自动去掉 # 前缀 */
  parseTags (text) {
    return String(text || '')
      .split(/[,，、\s]+/)
      .map(function (t) { return t.trim().replace(/^#/, '') })
      .filter(function (t) { return !!t })
  },

  onSave () {
    if (this.data.saving) return

    const title = String(this.data.formTitle || '').trim()
    const content = String(this.data.content || '').trim()

    if (!title) {
      platform.showToast({ title: '请输入标题', icon: 'none' })
      return
    }
    if (!content) {
      platform.showToast({ title: '请输入内容', icon: 'none' })
      return
    }

    this.setData({ saving: true })

    const tags = this.parseTags(this.data.tagsText)
    const payload = {
      title: title,
      content: content,
      category: this.data.category,
      tags: tags,
      updatedAt: new Date().toISOString()
    }

    // 有 id 时优先走功能核 update，否则走 add；两条路径最终都落到同一 store。
    if (this.data.isEdit) {
      this.__noteCore().update(this.data.noteId, payload)
    } else {
      stores.techNotes.add(Object.assign({ pinned: false }, payload))
    }

    platform.showToast({ title: '已保存', icon: 'success' })
    setTimeout(function () { platform.navigateBack() }, 400)
  },

  onDelete () {
    if (!this.data.isEdit) return
    const self = this
    platform.showModal({
      title: '删除笔记？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__noteCore().remove(self.data.noteId)
        platform.showToast({ title: '已删除', icon: 'success' })
        setTimeout(function () { platform.navigateBack() }, 300)
      }
    })
  },

  onShareAppMessage () {
    return { title: this.data.formTitle || '技术笔记', path: '/pages/tech/notes/index' }
  }
})
