"use strict"
/**
 * data-api.js —— 服务端权威数据接口
 *
 * GET  /api/data/:bucket  取当前用户 bucket 快照
 * PATCH /api/data/:bucket  带 version 乐观锁写入；冲突返回 409
 *
 * 身份只认 req.userId（由 auth.middleware 从 session cookie 解析），
 * 绝不信任请求体或查询串里的 user_id。
 */
function registerDataRoutes (router, sendJson, db, rejectAnon) {
  router.add("GET", "/api/data/:bucket", function (req, res, params) {
    if (!req.userId) return rejectAnon(res)
    const row = db.prepare("SELECT data_json, version FROM user_buckets WHERE user_id=? AND bucket=?")
      .get(req.userId, params.bucket)
    let data = {}
    if (row) {
      try { data = JSON.parse(row.data_json) } catch (e) { data = {} }
    }
    sendJson(res, 200, { data: data, version: row ? row.version : 0 })
  })

  router.add("PATCH", "/api/data/:bucket", function (req, res, params) {
    if (!req.userId) return rejectAnon(res)
    const { readJsonBody } = require("./body.js")
    readJsonBody(req).then(function (payload) {
      const expected = Number(payload.version || 0)
      const row = db.prepare("SELECT version FROM user_buckets WHERE user_id=? AND bucket=?")
        .get(req.userId, params.bucket)
      const current = row ? row.version : 0
      if (expected !== current) return sendJson(res, 409, { error: "数据版本冲突，请刷新后重试" })
      const data = JSON.stringify(payload.data || {})
      db.prepare(`INSERT INTO user_buckets (user_id,bucket,data_json,version,updated_at)
                  VALUES (?,?,?,?,?) ON CONFLICT(user_id,bucket) DO UPDATE SET
                  data_json=excluded.data_json, version=excluded.version, updated_at=excluded.updated_at`)
        .run(req.userId, params.bucket, data, current + 1, new Date().toISOString())
      sendJson(res, 200, { version: current + 1 })
    }).catch(function (err) {
      sendJson(res, 400, { error: (err && err.message) || "请求体解析失败" })
    })
  })
}

module.exports = { registerDataRoutes }
