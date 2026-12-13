# API（V0.2）

统一响应：`{success, message, data}`，错误含 `error_code`，中文提示，不返回服务器绝对路径。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/dashboard | 闲鱼连接状态 + 今日买家消息/自动回复/待人工/会话数/商品数 + 最近会话 |
| GET/POST | /api/products?q=&category=&status= | 商品列表（搜索/筛选）/ 新增（SKU 唯一，闲鱼商品 ID 唯一） |
| POST | /api/products/sync | 同步商品（**异步**：后台线程跑，立即返回；防重入。阶段一列表接口翻页拉全店，阶段二按 7 天缓存增量富化详情） |
| GET | /api/products/sync/status | 同步状态与结果 `{running, started_at, summary}` |
| GET/PUT/DELETE | /api/products/{id} | 详情 / 修改 / 删除（有会话只能归档） |
| GET/POST | /api/products/{id}/images | 图片列表 / 上传（multipart，image_type + files 多选） |
| GET | /api/images/{id}/file | 受控读取图片原图 |
| DELETE | /api/images/{id} | 删除图片 |
| POST | /api/images/{id}/move | {direction: up/down} 调整顺序 |
| GET | /api/conversations?q=&attention= | 会话列表（商品名/待人工计数/消息数，按最后消息排序） |
| GET | /api/conversations/{id} | 会话详情（含商品、全部消息、attention 计数） |
| PUT | /api/conversations/{id} | {mode: auto\|manual} 接管切换 / {product_id} 关联或解除 / {clear_attention} 清待人工 |
| POST | /api/conversations/{id}/messages | {content} 人工回复，经闲鱼连接直接发送（未连接返回 503 XY_NOT_READY） |
| GET/POST/PUT/DELETE | /api/faq[/{id}] | FAQ 管理 |
| GET | /api/settings | AI 与自动回复配置（Cookie / API Key 不回显，只给 *_set 标志） |
| PUT | /api/settings | 保存 ai_* / xy_cookie（非空才写，写后自动重连）/ auto_reply_enabled / auto_debounce_sec |
| GET | /api/xianyu/status | 连接状态（connected/cookie_state/myid/device_id/last_error/last_event + 开关快照） |
| POST | /api/xianyu/test-cookie | {cookie?} 用给定或已存 Cookie 取 IM token 验证（不落库） |
| POST | /api/xianyu/reconnect | 强制重连 |
| GET/POST | /api/system/backup | 下载备份 ZIP（不含 Cookie 与 API Key） |
| POST | /api/system/restore | multipart 恢复（校验 + 自动备份当前数据） |
| GET | /api/logs | 操作日志（最近 200 条） |

数据表：products（含 xianyu_item_id / sell_price）/ product_images / conversations /
messages / faq / operation_logs / settings。旧库的 orders / deliveries 表保留不再使用。

**messages 关键字段**
- `direction`: in | out；`source`: buyer | self（卖家闲鱼端）| ai | faq | human | system
- `msg_type`: text | image | voice | card（交易卡片如「我已拍下」）
- `status`（in）: pending → processing → auto_sent | hold | manual | resolved | skipped
  （hold=转人工带 hold_reason；manual=接管/总开关关；skipped=自己/机器人/系统提示/卡片）
- `status`（out）: sending | sent | failed
- `dedup_key`: in:<推送消息ID或哈希> / out:<本地ID>，UNIQUE——重连补推与发送回显都靠它去重/合并

**settings 键**：ai_provider / ai_base_url / ai_model / ai_api_key / ai_tone /
xy_cookie / xy_device_id / auto_reply_enabled("1"|"0") / auto_debounce_sec

时间 ISO 8601（Asia/Tokyo）。