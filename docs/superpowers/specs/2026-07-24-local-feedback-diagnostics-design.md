# 本地诊断预览与应用内反馈提交设计

## 目标

在 Paper Edit Studio 当前 rail + drawer 界面中提供应用内反馈闭环：用户点击反馈后，应用生成一份可预览、可分区勾选的诊断快照；提交时上传用户预览过的同一份快照，并返回安全的工单链接。

## 边界与兼容性

- STUDIO_FEEDBACK_URL 与 --feedback-url 仍表示反馈网页 /report 地址；空字符串隐藏入口。
- GET /api/config 继续只返回 feedback_url，不改变既有接口语义。
- 后端从配置地址推导同主机、同前缀的 /api/report，提交 transport 可注入以保持测试离线。
- /api/plan-intents 保留在路由表中，并与新增 /api/diagnostics、POST /api/feedback/submit 取并集。
- 不修改 vibeloop.yaml，不新增依赖，不触碰任务包列出的其他文件。

## 诊断数据模型

studio/diagnostics.py 是唯一诊断收集与筛选边界。它只生成结构化白名单字段：产品版本/commit、操作系统/Python/架构、ffmpeg 元数据、服务端口/健康状态/运行时长、配置是否存在、以及短期内存中的错误元数据。

错误记录仅允许 at、level、code、component、可选 http_status。日志 handler 不读取或序列化 LogRecord.getMessage()；没有合法 diagnostic_code 时使用固定代码。记录数、字段长度和枚举值都在记录层限制。因而原始异常 message、日志正文、字幕回显和路径不会进入诊断快照，也不需要依赖不可靠的正则脱敏。

配置检测调用应用已经使用的 resolve_secret_key / resolve_llm_api_key，传入同一个 EnvStore 与 api_vault_path，只输出布尔值，不输出密钥或路径。

## 快照与选择语义

- GET /api/diagnostics 调用一次 app.diagnostics()，返回完整快照。
- 浏览器打开 dialog 后把响应深拷贝为冻结快照；切换复选框只在本地从这份快照计算预览。
- POST /api/feedback/submit 必须使用请求里的 diagnostic_snapshot，不重新调用 app.diagnostics()。服务端只按白名单复制快照字段，防止伪造客户端把任意字段转发出去。
- diagnostic_sections 为 None 表示默认全选；空数组表示用户全部取消，最终诊断对象为 {}，appVersion、os、logs 也为空；非空数组只保留所选分区。
- 诊断快照在记录/字段层限长后再序列化；diagnostics_extra_json() 永不按 JSON 字符串字节截断，返回值始终可被 json.loads 解析。

## 提交与返回

提交 payload 延续 vibeloop report 的 type/title/body/contact/appVersion/os/logs/extra 字段。logs 改为结构化错误元数据的 JSON 字符串，不包含日志正文；extra.diagnostics 是同一筛选结果的合法 JSON 字符串。

外部响应的 ticketUrl 仅当解析后 scheme 为 http 或 https 且存在主机时返回，其他 scheme 丢弃。transport、HTTP 错误、无效 JSON 和失败响应继续转为本地可读失败，不触发真实网络测试。

## 前端交互

rail 反馈入口改为 button，保留 config URL 只作为入口可见性配置。dialog 包含反馈字段、默认全选的诊断分区、实时 JSON 预览、取消和提交按钮。打开时先显示“正在生成”，拿到快照后启用提交；提交发送该快照和当前选择，成功展示 ticketId 与安全 ticketUrl，失败保留表单并显示错误。隐私文案描述实际字段范围，不使用“永不包含”式绝对承诺。

## 验证

在 tests/test_studio_app.py 增加离线回归：默认选择、全取消、部分选择、transport 提交失败、快照一致性、超长字段合法 JSON、非法 ticketUrl scheme、.env 配置检测，并覆盖现有 /api/plan-intents 路由仍可用。前端静态回归检查 rail button、dialog、反馈模块导入和 diagnostic_snapshot 提交字段。最终运行 python3 scripts/run_tests.py，确认全量统计与零失败。
