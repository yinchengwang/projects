/**
 * 代码片段 · 详情 / 编辑
 *
 * B1 Task 10：详情数据读取与保存交给 shared/features/snippets/core.js；
 * 页面保留表单渲染与全部事件方法（兼容薄包装），继续产出 setData 快照字段。
 */

const ui = require('../../../../../shared/ui.js')
const platform = require('../../../../../shared/platform.js')
const { withTheme } = require('../../../../../shared/core/with-theme.js')
const stores = require('../../../../../shared/workbench/stores.js')
const constants = require('../../../../../shared/core/constants.js')
const snippetsCore = require('../../../../../shared/features/snippets/core.js')

module.exports = withTheme({
  data: {
    title: '片段',
    isEdit: false,
    snippetId: '',

    formTitle: '',
    language: 'typescript',
    description: '',
    code: '',
    tagsText: '',
    favorite: false,
    languages: [],
    lineCount: 1
  },

  render: function (state) {
    const self = this
    const children = [ui.pageHead({
      title: state.isEdit ? '编辑片段' : '新建片段',
      sub: '记录可复用的代码片段。'
    })]

    // 标题（onTitle）
    const titleInput = ui.el('input', {
      class: 'wb-input', value: state.formTitle || '', placeholder: '标题'
    })
    titleInput.addEventListener('input', function (e) {
      self.onTitle({ detail: { value: e.target.value } })
    })
    children.push(ui.el('label', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '标题' }), titleInput
    ]))

    // 语言（onLanguage）：沿用页面 languages 的 key / label / color 字段
    const languageRow = ui.el('div', { class: 'wb-choice-row' })
    ;(state.languages || []).forEach(function (l) {
      const btn = ui.el('button', {
        class: 'btn' + (l.active ? ' is-active' : ''), text: l.label
      })
      btn.addEventListener('click', function () {
        self.onLanguage({ currentTarget: { dataset: { key: l.key } } })
      })
      languageRow.appendChild(btn)
    })
    children.push(ui.el('div', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '语言' }), languageRow
    ]))

    // 描述（onDescription）
    const descInput = ui.el('input', {
      class: 'wb-input', value: state.description || '', placeholder: '描述'
    })
    descInput.addEventListener('input', function (e) {
      self.onDescription({ detail: { value: e.target.value } })
    })
    children.push(ui.el('label', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '描述' }), descInput
    ]))

    // 标签（onTags）
    const tagsInput = ui.el('input', {
      class: 'wb-input', value: state.tagsText || '', placeholder: '例如：react, hooks'
    })
    tagsInput.addEventListener('input', function (e) {
      self.onTags({ detail: { value: e.target.value } })
    })
    children.push(ui.el('label', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '标签（逗号或空格分隔）' }), tagsInput
    ]))

    // 代码（onCode）
    const codeArea = ui.el('textarea', { class: 'wb-textarea', placeholder: '输入代码片段…' })
    codeArea.value = state.code || ''
    codeArea.addEventListener('input', function (e) {
      self.onCode({ detail: { value: e.target.value } })
    })
    children.push(ui.el('div', { class: 'wb-field' }, [
      ui.el('span', { class: 'wb-label', text: '代码（' + (state.lineCount || 1) + ' 行）' }), codeArea
    ]))

    children.push(ui.el('div', { class: 'wb-actions' }, [
      ui.el('button', {
        class: 'btn', text: state.favorite ? '取消收藏' : '收藏',
        onclick: function () { self.onToggleFavorite() }
      }),
      ui.el('button', { class: 'btn', text: '复制代码', onclick: function () { self.onCopyCode() } }),
      ui.el('button', { class: 'btn primary', text: '保存', onclick: function () { self.onSave() } })
    ]))
    if (state.isEdit) {
      children.push(ui.el('div', { class: 'wb-actions' }, [
        ui.el('button', { class: 'btn danger', text: '删除片段', onclick: function () { self.onDelete() } })
      ]))
    }
    return ui.el('div', { class: 'wb-page wb-' }, children)
  },

  __snippetCore: function () {
    if (!this.__core) this.__core = snippetsCore.create({ store: stores.snippets })
    return this.__core
  },

  onLoad (query) {
    const id = (query && query.id) || ''
    const isEdit = !!id
    const item = isEdit ? this.__snippetCore().find(id) : null

    this.setData({
      isEdit: isEdit,
      snippetId: id,
      formTitle: item ? item.title : '',
      language: item ? item.language : 'typescript',
      description: item ? (item.description || '') : '',
      code: item ? item.code : '',
      tagsText: item ? (item.tags || []).join(', ') : '',
      favorite: item ? !!item.favorite : false,
      languages: this.buildLanguages(item ? item.language : 'typescript'),
      lineCount: this.countLines(item ? item.code : '')
    })
  },

  buildLanguages (activeKey) {
    return constants.LANGUAGES.map(function (l) {
      return {
        key: l.key,
        label: l.label,
        color: l.color,
        active: l.key === activeKey
      }
    })
  },

  countLines (code) {
    return String(code || '').split('\n').length
  },

  onTitle (e) {
    this.setData({ formTitle: e.detail.value })
  },

  onDescription (e) {
    this.setData({ description: e.detail.value })
  },

  onCode (e) {
    const code = e.detail.value
    this.setData({ code: code, lineCount: this.countLines(code) })
  },

  onTags (e) {
    this.setData({ tagsText: e.detail.value })
  },

  onLanguage (e) {
    const key = e.currentTarget.dataset.key
    this.setData({
      language: key,
      languages: this.buildLanguages(key)
    })
  },

  onToggleFavorite () {
    this.setData({ favorite: !this.data.favorite })
  },

  onCopyCode () {
    const code = this.data.code
    if (!code) {
      platform.showToast({ title: '没有可复制的代码', icon: 'none' })
      return
    }
    platform.setClipboardData({ data: code }).then(function () {
      platform.showToast({ title: '已复制', icon: 'success' })
    })
  },

  parseTags (text) {
    return String(text || '')
      .split(/[,，、\s]+/)
      .map(function (t) { return t.trim().replace(/^#/, '') })
      .filter(function (t) { return !!t })
  },

  onSave () {
    const title = String(this.data.formTitle || '').trim()
    const code = String(this.data.code || '')

    if (!title) {
      platform.showToast({ title: '请输入标题', icon: 'none' })
      return
    }
    if (!code.trim()) {
      platform.showToast({ title: '请输入代码', icon: 'none' })
      return
    }

    const payload = {
      title: title,
      language: this.data.language,
      description: String(this.data.description || '').trim(),
      code: code,
      tags: this.parseTags(this.data.tagsText),
      favorite: this.data.favorite
    }

    if (this.data.isEdit) {
      this.__snippetCore().update(this.data.snippetId, payload)
    } else {
      stores.snippets.add(payload)
    }

    platform.showToast({ title: '已保存', icon: 'success' })
    setTimeout(function () { platform.navigateBack() }, 400)
  },

  onDelete () {
    if (!this.data.isEdit) return
    const self = this
    platform.showModal({
      title: '删除片段？',
      content: '删除后无法恢复。',
      confirmText: '删除',
      confirmColor: '#E5484D',
      success: function (res) {
        if (!res.confirm) return
        self.__snippetCore().remove(self.data.snippetId)
        platform.showToast({ title: '已删除', icon: 'success' })
        setTimeout(function () { platform.navigateBack() }, 300)
      }
    })
  },

  onShareAppMessage () {
    return { title: 'DevBench · 代码片段', path: '/pages/tech/snippets/index' }
  }
})
