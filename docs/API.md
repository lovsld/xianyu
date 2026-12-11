# API（与需求文档 §六 对应）

统一响应：`{success, message, data}`，错误含 `error_code`，中文提示，不返回服务器绝对路径。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/dashboard | 今日/待处理/待发送/已完成/商品数 + 最近订单 |
| GET/POST | /api/products?q=&category=&status= | 商品列表（搜索/筛选）/ 新增（SKU 唯一） |
| GET/PUT/DELETE | /api/products/{id} | 详情 / 修改 / 删除（有订单只能归档） |
| GET/POST | /api/products/{id}/images | 图片列表 / 上传（multipart，image_type + files 多选） |
| GET | /api/images/{id}/file | 受控读取图片原图 |
| DELETE | /api/images/{id} | 删除图片 |
| POST | /api/images/{id}/move | {direction: up/down} 调整顺序 |
| GET/POST | /api/orders?q=&status= | 订单列表 / 登记（sku 或 product_id，订单号唯一） |
| GET/PUT | /api/orders/{id} | 详情（含匹配照片、完整性检查、交付记录）/ 修改与状态变更（校验合法流转） |
| GET | /api/orders/{id}/delivery-preview | 交付预览（同订单详情） |
| POST | /api/orders/{id}/generate-delivery | 生成 ZIP（缺必需照片拦截；不自动标记已发送） |
| GET | /api/orders/{id}/download-delivery | 下载 ZIP |
| POST | /api/orders/{id}/mark-sent | {confirm:true, reconfirm?} 标记已发送 |
| POST | /api/orders/{id}/mark-completed | {confirm:true} 标记已完成 |
| POST | /api/ai/generate-reply | {sku/product_id, buyer_message} → {reply, source, warning, matched_faq} |
| GET/POST/PUT/DELETE | /api/faq[/{id}] | FAQ 管理 |
| GET/PUT | /api/settings | AI 配置与交付模板（API Key 不回显） |
| GET/POST | /api/system/backup | 下载备份 ZIP（不含 API Key） |
| POST | /api/system/restore | multipart 恢复（校验 + 自动备份当前数据） |
| GET | /api/logs | 操作日志（最近 200 条） |

数据表：products / product_images / orders / deliveries / faq / operation_logs / settings，
字段与需求文档 §五 一致，另加 products.public_note（可公开备注，与 internal_note 分离）、
orders.sent_at / completed_at。时间 ISO 8601（Asia/Tokyo）。
