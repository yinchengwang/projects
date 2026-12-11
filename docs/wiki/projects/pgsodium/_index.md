---
project: pgsodium
page_type: overview
display_name: pgsodium
repo: https://github.com/michelp/pgsodium
license: NOASSERTION
language: C
stars: 619
stars_as_of: 2026-11-29
refs:
  - path: src/pgsodium.c
    symbols: [getline]
  - path: src/helpers.c
    symbols: [pgsodium_cmp]
  - path: src/secretbox.c
    symbols: [pgsodium_crypto_secretbox_keygen]
  - path: src/aead.c
    symbols: [pgsodium_crypto_aead_ietf_keygen]
---

# pgsodium

## 一句话职责

pgsodium 的机制参考页：覆盖它在 7 个机制分组里的 32 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（32 篇 / 7 组）

### A 扩展加载与根密钥

- [_PG_init 与 libsodium 初始化](a01-p-g-init-libsodium.md)
- [getkey 脚本加载服务器根密钥](a02-getkey.md)
- [安全标签提供者与标签语法校验](a03-topic03.md)
- [enable_event_trigger 与 getkey_script 两个 GUC](a04-enable-event-trigger-getkey-script.md)

### B 托管密钥与派生

- [pgsodium.key 表的字段与约束](a05-pgsodium-key.md)
- [valid_key 视图的过期判定与解密视图](a06-valid-key.md)
- [create_key 的派生键与外部键双路径](a07-create-key.md)
- [keyiduser / keyholder / keymaker 三级角色](a08-keyiduser-keyholder.md)
- [pgsodium_derive 与 8 字节 context](a09-pgsodium-derive-context.md)

### C 对称加密与 AEAD

- [secretbox 加解密与 by_id 变体](a10-secretbox-by-id.md)
- [IETF AEAD 的 associated data](a11-i-e-t-f-a-e-a-d.md)
- [det_xchacha20 确定性 AEAD 的 S2V 派生](a12-det-xchacha20-a-e-a-d.md)
- [stream xchacha20 与 xor_ic 计数器](a13-stream-xchacha20.md)
- [secretstream keygen 与 API 边界](a14-secretstream-keygen.md)

### D 哈希、认证与随机数

- [randombytes 随机数族](a15-randombytes.md)
- [generichash 与 shorthash](a16-generichash-shorthash.md)
- [auth / hmacsha512 / hmacsha256 认证族](a17-auth-hmacsha512.md)
- [pwhash 口令哈希与验证](a18-pwhash.md)
- [helpers：常量时间比较与 base64](a19-helpers-base64.md)

### E 公钥、签名与密钥交换

- [box 密钥对与匿名封箱](a20-box.md)
- [sign 附加签名与分离签名](a21-sign.md)
- [多部分签名 init/update/final 状态机](a22-init-update.md)
- [crypto_sign_update_agg 聚合签名](a23-crypto-sign-update-agg.md)
- [kx 会话密钥交换](a24-topic24.md)

### F 透明列加密与权限

- [masking_rule 安全标签解析](a25-masking-rule.md)
- [decrypted_columns 与 encrypted_columns 表达式生成](a26-decrypted-columns-encrypted-columns.md)
- [create_mask_view 的视图与触发器重建](b01-create-mask-view.md)
- [mask_role、update_masks 与事件触发器](b02-mask-role-update-masks.md)

### G ipcrypt 与签密

- [ip2bin/bin2ip 与 inet 重载](b03-ip2bin-bin2ip.md)
- [ipcrypt det/pfx 格式保留加密](b04-ipcrypt-det.md)
- [ipcrypt nd/ndx 非确定性加密与 tweak](b05-ipcrypt-ndx.md)
- [signcrypt 签密状态链](b06-signcrypt.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/michelp/pgsodium`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [pgsodium 源码仓库](https://github.com/michelp/pgsodium)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。pgsodium 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
