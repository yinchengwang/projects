"use strict"
/**
 * uploads.js —— 登录用户的照片上传
 *
 * 存 base64 到 <dataDir>/uploads/<userId>/<随机文件名>.<ext>，5MB 上限。
 * 只有登录用户能上传；读取按 userId 分目录，越权访问他人目录返回 403。
 * 写入时按 magic bytes 识别图片类型，读取时返回正确 content-type。
 */
const fs = require("node:fs")
const path = require("node:path")
const crypto = require("node:crypto")

const MAX_BYTES = 5 * 1024 * 1024

/** 按文件头识别图片类型；拒绝伪装成图片的任意二进制。 */
function detectImageType (bytes) {
  if (bytes.length >= 8 && bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) {
    return { ext: "png", mime: "image/png" }
  }
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return { ext: "jpg", mime: "image/jpeg" }
  }
  if (bytes.length >= 6 && (bytes.subarray(0, 6).toString("ascii") === "GIF87a" ||
      bytes.subarray(0, 6).toString("ascii") === "GIF89a")) {
    return { ext: "gif", mime: "image/gif" }
  }
  if (bytes.length >= 12 && bytes.subarray(0, 4).toString("ascii") === "RIFF" &&
      bytes.subarray(8, 12).toString("ascii") === "WEBP") {
    return { ext: "webp", mime: "image/webp" }
  }
  return null
}

function registerUploadRoutes (router, sendJson, config) {
  const root = path.join(config.dataDir, "uploads")

  function userDir (userId) {
    return path.join(root, path.basename(String(userId)))
  }

  function safeUserId (raw) {
    const value = String(raw || "")
    return /^\d+$/.test(value) ? value : null
  }

  router.add("POST", "/api/uploads", function (req, res) {
    if (!req.userId) return sendJson(res, 401, { error: "请先登录" })
    const { readJsonBody } = require("./body.js")
    readJsonBody(req, 7 * 1024 * 1024).then(function (body) {
      const bytes = Buffer.from(String(body.data || ""), "base64")
      if (bytes.length === 0) throw new Error("图片内容为空")
      if (bytes.length > MAX_BYTES) {
        const err = new Error("图片不能超过 5MB")
        err.status = 413
        throw err
      }
      const type = detectImageType(bytes)
      if (!type) throw new Error("只支持 PNG / JPEG / GIF / WebP 图片")
      const dir = userDir(req.userId)
      fs.mkdirSync(dir, { recursive: true })
      const id = crypto.randomUUID() + "." + type.ext
      fs.writeFileSync(path.join(dir, id), bytes)
      sendJson(res, 200, { url: "/api/uploads/" + req.userId + "/" + id, mime: type.mime })
    }).catch(function (err) {
      sendJson(res, err && err.status === 413 ? 413 : 400, { error: (err && err.message) || "上传失败" })
    })
  })

  // 读取：路径里的 userId 必须与登录用户一致，否则 403（越权）。
  router.add("GET", "/api/uploads/:userId/:file", function (req, res, params) {
    if (!req.userId) return sendJson(res, 401, { error: "请先登录" })
    const owner = safeUserId(params.userId)
    const file = path.basename(String(params.file || ""))
    if (!owner || !/^[A-Za-z0-9_.-]+$/.test(file)) return sendJson(res, 400, { error: "路径不合法" })
    if (Number(owner) !== Number(req.userId)) return sendJson(res, 403, { error: "不能访问其他用户的照片" })
    const target = path.join(userDir(owner), file)
    if (!fs.existsSync(target)) return sendJson(res, 404, { error: "照片不存在" })
    const bytes = fs.readFileSync(target)
    const ext = path.extname(file).slice(1).toLowerCase()
    const mime = { png: "image/png", jpg: "image/jpeg", gif: "image/gif", webp: "image/webp" }[ext] || "application/octet-stream"
    res.writeHead(200, {
      "content-type": mime,
      "content-length": bytes.length,
      "cache-control": "private, no-store"
    })
    res.end(bytes)
  })

  // 列出当前用户已上传的文件（仅供测试与调试用）。
  router.add("GET", "/api/uploads", function (req, res) {
    if (!req.userId) return sendJson(res, 401, { error: "请先登录" })
    const dir = userDir(req.userId)
    let files = []
    try { files = fs.readdirSync(dir) } catch (e) {}
    sendJson(res, 200, { files: files })
  })
}

module.exports = { registerUploadRoutes, MAX_BYTES, detectImageType }
