"use strict"
/**
 * photos.js —— 图片存储层（IndexedDB + 登录后 HTTP 上传）
 *
 * 未登录：照片走 IndexedDB（单机兼容，原行为不变）。
 * 已登录（window.UPUP_REMOTE_STORAGE 存在）：put/get 走 /api/uploads，
 * 文件落在服务端 <UPUP_DATA_DIR>/uploads/<userId>/，换设备可见、跨账号隔离。
 */

/** 当前是否处于登录后的远端模式（不 require session.js，避免浏览器模块耦合）。 */
function isRemoteMode () {
  try {
    return !!(typeof window !== "undefined" && window.UPUP_REMOTE_STORAGE)
  } catch (e) {
    return false
  }
}

/** Blob → base64（保留 mime 供读取时还原）。 */
function blobToBase64 (blob) {
  return new Promise(function (resolve, reject) {
    const reader = new FileReader()
    reader.onload = function () {
      const text = String(reader.result || "")
      const comma = text.indexOf(",")
      resolve(comma === -1 ? text : text.slice(comma + 1))
    }
    reader.onerror = function () { reject(new Error("照片读取失败")) }
    reader.readAsDataURL(blob)
  })
}

/** HTTP 取回已上传的照片字节，按响应 content-type 包装成 Blob。 */
function fetchRemoteBytes (url) {
  return fetch(url, { credentials: "same-origin" }).then(function (res) {
    if (!res.ok) throw new Error("照片下载失败：" + res.status)
    const type = res.headers && typeof res.headers.get === "function"
      ? res.headers.get("content-type") || ""
      : ""
    return res.arrayBuffer().then(function (bytes) {
      const mime = /^image\//.test(type) ? type.split(";")[0] : "image/*"
      // 预览 (URL.createObjectURL) 与导出 (FileReader.readAsDataURL) 都要求 Blob。
      return typeof Blob !== "undefined" ? new Blob([bytes], { type: mime }) : bytes
    })
  })
}

const DB_NAME = "apps-web-photos"
const DB_VERSION = 1
const STORE_NAME = "photos"

/** 打开数据库的 Promise（同一个库只 open 一次） */
let dbPromise = null

/**
 * IndexedDB 是否可用。
 * @returns {Promise<boolean>}
 */
function isAvailable () {
  return Promise.resolve(typeof indexedDB !== "undefined" && indexedDB !== null)
}

/**
 * 打开（或复用）数据库连接。
 * @returns {Promise<object>} IDBDatabase
 */
function openDb () {
  if (dbPromise) return dbPromise
  dbPromise = new Promise(function (resolve, reject) {
    if (typeof indexedDB === "undefined" || indexedDB === null) {
      reject(new Error("当前环境不支持 IndexedDB"))
      return
    }
    let request
    try {
      request = indexedDB.open(DB_NAME, DB_VERSION)
    } catch (e) {
      reject(new Error("IndexedDB 打开失败：" + (e && e.message ? e.message : e)))
      return
    }
    request.onupgradeneeded = function () {
      const db = request.result
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: "key" })
      }
    }
    request.onsuccess = function () { resolve(request.result) }
    request.onerror = function () {
      reject(new Error("IndexedDB 打开失败"))
    }
  })
  // 打开失败时不要缓存失败的 promise，否则后续永远失败
  dbPromise.catch(function () { dbPromise = null })
  return dbPromise
}

/**
 * 在一个事务里执行操作。
 *
 * `fn` 可以返回 `IDBRequest`（get / getAll / count 这类查询），也可以返回
 * 普通值（put / delete / clear 这类写操作，真实 IndexedDB 里它们也返回
 * IDBRequest 但结果无意义）。**必须区分这两种**：真实浏览器里查询返回的是
 * IDBRequest 而不是数据本身，直接把返回值当数据用会拿到一个没有 filter /
 * map 的对象 —— 这正是 `photos.list()` 在浏览器里报
 * 「(all || []).filter is not a function」的原因。
 *
 * @param {string[]} storeNames
 * @param {string} mode
 * @param {Function} fn 接收 objectStore，返回 IDBRequest 或普通值
 * @returns {Promise<*>} 查询类返回 request.result，写入类返回 undefined
 */
function withStore (storeNames, mode, fn) {
  return openDb().then(function (db) {
    return new Promise(function (resolve, reject) {
      let tx
      try {
        tx = db.transaction(storeNames, mode)
      } catch (e) {
        reject(new Error("IndexedDB 事务创建失败：" + (e && e.message ? e.message : e)))
        return
      }
      let settled = false
      let request = null
      let plainValue
      tx.oncomplete = function () {
        if (settled) return
        settled = true
        resolve(request ? request.result : plainValue)
      }
      tx.onerror = function () {
        if (settled) return
        settled = true
        reject(new Error("IndexedDB 操作失败"))
      }
      tx.onabort = function () {
        if (settled) return
        settled = true
        reject(new Error("IndexedDB 操作已中止"))
      }
      try {
        const out = fn(tx.objectStore(STORE_NAME))
        if (out && typeof out === "object" && "onsuccess" in out) request = out
        else plainValue = out
      } catch (e) {
        settled = true
        reject(new Error("IndexedDB 操作失败：" + (e && e.message ? e.message : e)))
      }
    })
  })
}

/** 构造复合键 */
function makeKey (tripId, photoId) {
  return String(tripId) + ":" + String(photoId)
}

/** 远端模式下记录照片 URL 的键（存进 UPUP_REMOTE_STORAGE 的 db 桶，随账号同步）。 */
function remoteKey (tripId, photoId) {
  return "photo:" + makeKey(tripId, photoId)
}

function remoteStore () {
  return isRemoteMode() ? window.UPUP_REMOTE_STORAGE : null
}

/**
 * 存一张照片。
 * 远端模式：base64 上传到 /api/uploads，返回 URL 存进随账号同步的 db 桶；
 * 本地模式：照旧写 IndexedDB。
 */
function put (tripId, photoId, blob) {
  const store = remoteStore()
  if (store) {
    return blobToBase64(blob).then(function (base64) {
      return fetch("/api/uploads", {
        method: "POST",
        credentials: "same-origin",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ data: base64 })
      })
    }).then(function (res) {
      if (!res.ok) throw new Error("照片上传失败：" + res.status)
      return res.json()
    }).then(function (body) {
      if (body.error) throw new Error(body.error)
      store.set(remoteKey(tripId, photoId), body.url)
    })
  }
  return withStore([STORE_NAME], "readwrite", function (s) {
    s.put({ key: makeKey(tripId, photoId), tripId: String(tripId), photoId: String(photoId), blob: blob })
  }).then(function () {})
}

/**
 * 取一张照片。
 * 远端模式：从 db 桶拿 URL → fetch 字节，返回 {blob: ArrayBuffer}；
 * 本地模式：照旧从 IndexedDB 取（含 blob 字段）。
 */
function get (tripId, photoId) {
  const store = remoteStore()
  if (store) {
    const url = store.get(remoteKey(tripId, photoId), null)
    if (!url) return Promise.resolve(null)
    return fetchRemoteBytes(url).then(function (bytes) {
      return { key: makeKey(tripId, photoId), tripId: String(tripId), photoId: String(photoId), blob: bytes }
    }, function () { return null })
  }
  return withStore([STORE_NAME], "readonly", function (s) {
    return s.get(makeKey(tripId, photoId))
  }).then(function (row) {
    return row === undefined ? null : row
  })
}

/**
 * 删一张照片。远端模式删 db 桶里的 URL 映射（服务端文件保留，避免误删他人引用）。
 */
function remove (tripId, photoId) {
  const store = remoteStore()
  if (store) {
    store.remove(remoteKey(tripId, photoId))
    return Promise.resolve()
  }
  return withStore([STORE_NAME], "readwrite", function (s) {
    s.delete(makeKey(tripId, photoId))
  }).then(function () {})
}

/**
 * 列出某条记录的全部照片 id。
 */
function list (tripId) {
  const store = remoteStore()
  if (store) {
    const prefix = "photo:" + String(tripId) + ":"
    return Promise.resolve(store.keys()
      .filter(function (k) { return k.indexOf(prefix) === 0 })
      .map(function (k) { return k.slice(prefix.length) }))
  }
  return withStore([STORE_NAME], "readonly", function (s) {
    return s.getAll()
  }).then(function (all) {
    const prefix = String(tripId) + ":"
    return (all || [])
      .filter(function (r) { return r.key && r.key.indexOf(prefix) === 0 })
      .map(function (r) { return r.photoId })
  })
}

/**
 * 清掉某条记录的全部照片。
 * @param {string} tripId
 * @returns {Promise<void>}
 */
function deleteAll (tripId) {
  return list(tripId).then(function (ids) {
    const jobs = ids.map(function (id) { return remove(tripId, id) })
    return Promise.all(jobs)
  }).then(function () {})
}

/**
 * 统计全部照片数。
 * @returns {Promise<number>}
 */
function count () {
  const store = remoteStore()
  if (store) {
    return Promise.resolve(store.keys().filter(function (k) { return k.indexOf("photo:") === 0 }).length)
  }
  return withStore([STORE_NAME], "readonly", function (s) {
    return s.count()
  })
}

/**
 * 清空全部照片。远端模式只清 db 桶里的 photo: 映射（服务端文件保留，避免误删）。
 * @returns {Promise<void>}
 */
function clear () {
  const store = remoteStore()
  if (store) {
    store.keys().filter(function (k) { return k.indexOf("photo:") === 0 })
      .forEach(function (k) { store.remove(k) })
    return Promise.resolve()
  }
  return withStore([STORE_NAME], "readwrite", function (s) {
    s.clear()
  }).then(function () {})
}

module.exports = {
  put: put,
  get: get,
  delete: remove,
  list: list,
  deleteAll: deleteAll,
  count: count,
  clear: clear,
  isAvailable: isAvailable,
  isRemoteMode: isRemoteMode
}
