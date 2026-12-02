"use strict"
/**
 * resources/core.js —— 资源收藏逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 resources 域，可注入测试替身。
 * open() 只返回待打开的 url，实际打开链接在 browser.js 里做。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const md = require("../../core/md.js")

function toItem (r) {
  const cat = constants.techCategory(r.category)
  const type = constants.resourceType(r.type)
  return {
    id: r.id,
    title: r.title,
    url: r.url || "",
    excerpt: md.preview(r.note || r.url || "", 60),
    color: cat.color,
    typeLabel: type.label,
    categoryLabel: cat.label,
    stars: r.stars || 0,
    archived: !!r.archived
  }
}

/** 未归档优先，其次按星级倒序，再按创建时间（同 resources/index.js:69-73） */
function sortResources (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.archived !== !!b.archived) return a.archived ? 1 : -1
    if ((b.stars || 0) !== (a.stars || 0)) return (b.stars || 0) - (a.stars || 0)
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/**
 * 创建资源收藏逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.resources

  function view () {
    const items = sortResources(store.getAll()).map(toItem)
    return {
      title: "资源收藏",
      items: items,
      count: items.length,
      archivedCount: items.filter(function (i) { return i.archived }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    const title = String(input.title || "").trim()
    if (!title) return view()
    store.add({
      title: title,
      url: String(input.url || "").trim(),
      type: input.type || "article",
      category: input.category || "frontend",
      stars: Number(input.stars) || 3,
      note: String(input.note || "").trim(),
      archived: !!input.archived
    })
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  function archive (id) {
    const item = store.find(id)
    if (item) store.update(id, { archived: !item.archived })
    return view()
  }

  /** 打开动作在 core 里只返回待打开链接，不碰浏览器接口 */
  function open (id) {
    const item = store.find(id)
    return { id: id, url: item ? String(item.url || "") : "" }
  }

  return {
    view: view, find: find, add: add,
    remove: remove, archive: archive, open: open
  }
}

module.exports = { create: create }
