"use strict"
/**
 * aitimer/doc/core.js —— AI 定时任务文档逻辑核（零 DOM）
 *
 * 数据在磁盘上，前端只能经 /api/aitimer/* 取；core 注入 api（getDoc/getIndex），
 * 不 require 任何 client/ 或 fs。也可直接注入 doc/index 做离线视图（测试用）。
 * Markdown → HTML 用 shared/core/md2html.js（纯字符串，无 DOM）；
 * 标题等一行的纯文本用本地 plainText 剥标记（同 client/aitimer/md-block.js 的口径，
 * 但 core 不引用 client/ 下的文件）。
 */

const md2html = require("../../../core/md2html.js").md2html

/** 把一行 Markdown 摘成纯文本（标题/系列名用） */
function plainText (text) {
  if (!text) return ""
  return String(text)
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/\*([^*]+)\*/g, "$1")
    .replace(/~~([^~]+)~~/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/\[\[([^\]]+)\]\]/g, "$1")
    .trim()
}

/** 人类可读的字节数（同源页面 formatSize） */
function formatSize (size) {
  const n = Number(size)
  if (!isFinite(n) || n <= 0) return "大小未知"
  if (n < 1024) return n + " B"
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB"
  return (n / 1024 / 1024).toFixed(1) + " MB"
}

/** 前后篇导航要用的最小信息 */
function briefDoc (d) {
  if (!d) return null
  return { id: d.id, title: d.title || d.id }
}

/**
 * 在索引里定位 docId：返回集合名与前后篇。
 * 顺序规则同源页面：扁平集合按 docs 数组顺序；learn 集合先在系列层找，
 * 找不到再进系列内部找。
 */
function locate (index, docId) {
  const collections = (index && index.collections) || []
  for (let i = 0; i < collections.length; i++) {
    const c = collections[i]
    const items = c.docs || []
    // 扁平匹配要排除系列项：系列自身也有 id，但它是「系列首页」而非扁平文档，
    // 应交给下面的系列分支处理（否则系列首页的 next 会被当成扁平项算成 null）
    const flat = items.findIndex(function (d) {
      return d && d.id === docId && !Array.isArray(d.docs)
    })
    if (flat >= 0) {
      return {
        collectionName: c.name || c.id,
        prev: flat > 0 ? briefDoc(items[flat - 1]) : null,
        next: flat < items.length - 1 ? briefDoc(items[flat + 1]) : null
      }
    }
    for (let j = 0; j < items.length; j++) {
      const s = items[j]
      if (!s || !Array.isArray(s.docs)) continue
      if (s.id === docId) {
        return { collectionName: c.name || c.id, prev: null, next: briefDoc(s.docs[0]) }
      }
      const inner = s.docs.findIndex(function (d) { return d && d.id === docId })
      if (inner >= 0) {
        return {
          collectionName: c.name || c.id,
          prev: inner > 0 ? briefDoc(s.docs[inner - 1]) : null,
          next: inner < s.docs.length - 1 ? briefDoc(s.docs[inner + 1]) : null
        }
      }
    }
  }
  return { collectionName: "", prev: null, next: null }
}

/**
 * 创建文档逻辑核。
 * @param {{doc?: object, docId?: string, index?: object, api?: object}} opts
 *        doc/index 省略时用 api.getDoc(id) / api.getIndex() 异步拉
 * @returns {{view: Function, loadDoc: Function}}
 */
function create (opts) {
  const options = opts || {}
  // 为空视图允许不注入（页面加载中/缺参时先渲染空态）；要异步拉正文则必须注入 api
  if (!options.doc && options.api && typeof options.api.getDoc !== "function") {
    throw new Error("doc 核心需要注入 doc 或 api")
  }
  let doc = options.doc || null
  let index = options.index || null
  let error = ""
  const docId = options.docId || (doc && doc.id) || ""

  function view () {
    const meta = Object.assign({}, (doc && doc.meta) || {})
    if (Array.isArray(meta.tags)) meta.tags = meta.tags.slice()
    if (Array.isArray(meta.links)) meta.links = meta.links.slice()
    const body = (doc && doc.body) || ""
    const nav = locate(index, docId)
    return {
      id: docId,
      title: plainText((doc && doc.title) || (doc && doc.id) || ""),
      date: (doc && doc.date) || "",
      body: body,
      bodyHtml: md2html(body.replace(/\[\[([^\]]+)\]\]/g, "$1")),
      sizeText: formatSize(doc && doc.size),
      doc: doc ? Object.assign({}, doc) : null,
      meta: meta,
      collectionName: nav.collectionName,
      prev: nav.prev,
      next: nav.next,
      error: error
    }
  }

  /**
   * 经 api 拉正文（可选地同时拉索引算前后篇），返回新视图。
   * 拉取失败写进 view().error 并返回可用 vm —— 不抛、也不让页面停在空态。
   * @param {string} id
   */
  function loadDoc (id) {
    const target = id || docId
    if (!options.api || typeof options.api.getDoc !== "function") return Promise.resolve(view())
    return Promise.resolve(options.api.getDoc(target)).then(function (data) {
      doc = (data && data.doc) || null
      error = ""
      if (options.api && typeof options.api.getIndex === "function") {
        return Promise.resolve(options.api.getIndex()).then(function (idx) { index = idx || null })
      }
      return undefined
    }).then(function () { return view() })
      .catch(function (err) {
        error = String((err && err.message) || err)
        return view()
      })
  }

  return { view: view, loadDoc: loadDoc }
}

module.exports = { create: create }
