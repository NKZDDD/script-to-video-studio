# 接入 YQ 约起视频服务商

日期：2026-11-07。
起因：用户提供 https://yueqi.icu/docs 和测试 Key，要求“YQ，我需要接入这家”。密钥不记录在仓库或交付包。

## 定性与范围

Studio 的服务商注册表和服务端适配包此前没有 YQ；即便填写 Key，也没有负责识别模型能力、构造请求和续查任务的适配器。
YQ 的生成完成和视频转存完成分开表示。通用轮询遇到 completed 却没有 URL 会报错，不适合直接复用：文档要求继续查询原任务，每 20 秒一次，直到结果地址或存储完成。

本次范围是共享协议 1 适配包：Studio 和批量客户端使用同一份 YQ 模块；不修改客户端 UI、登录服务、其他服务商请求或发布策略。
用户提供的 Key 实际可见 14 个模型，supported_endpoint_types 均为 openai-video。本次接入视频，不以文档中的通用图片/聊天路径推定该 Key 具有图片/聊天模型。
接口能力清单的 request_spec.capabilities 优先于 display_capabilities 文案，后者存在通用描述与具体模型不一致的情况。

## 需求处理

请求明确，无需另行确认方案。当前任务不包含安装包重打、R2 上传或线上发布。
新模块提供 catalog_rows / filter_catalog：返回当前 Key 的真实视频目录，避免按名字猜测 w3-c1、shot-enhanced-2 等模型类型。
启动/表单声明使用无密钥的 14 项能力快照；刷新模型和提交时读取当前 Key 的实时能力，不把静态目录当成授权。

## 实现及避免的问题

- 注册 yueqi，展示名“YQ 约起 yueqi.icu”，别名 YQ/yq/约起。通过 GET /v1/models 监测连通与鉴权。
- 使用统一 POST /v1/videos，传完整 model、prompt、整数 seconds、aspect_ratio、resolution 和 images/video_urls/audio_urls。
- 时长原样传递，不按旧能力上限夹取；参考素材按模型明确声明的上限校验，不静默截断。未声明参考上限时不编造数值。纯文字模型不能带参考素材。
- 公网参考素材沿用宿主上传流程。未公开的首尾帧/质量/音轨生成开关等参数明确提示移除，避免默默忽略用户设置。
- 创建只发送一次；收到 ID 立即记录。HTTP 201 正常接受；提交返回不确定响应而无 ID 时停止自动重试，提示核实服务商任务。
- 查询超时、HTTP 400/404、无法解析响应以及 completed/progress=100 但无视频地址均继续查原 ID。401/403 停止等待并提示修复 Key，保留任务。
- 只有明确 failed/cancelled/canceled 且附失败原因才标记终态失败；取消等待、超时和下载失败都保留原任务供取回。
- stored 无 URL 时检查 content，HTTP 202 继续等待；真实视频交给宿主下载与原子落盘校验。忽略输入区回显的参考视频 URL。

结果是模型可按账号授权选择，视频转存不会被误当成新一轮生成；参考素材不会因为适配器猜错数量而悄悄丢失。

## 证据与验证

- 官方文档：https://yueqi.icu/docs；2026-11-07 读取，另存 `D:/Studio-checks-20261107-yueqi/docs.txt`。
- 真实只读 GET /v1/models，经新 YueqiProvider 读取成功，14 项均归类为视频。没有发起付费生成。
- 测试 fixture 只含模型名、endpoint 类型、公开能力与示例，不含 Key、账号余额或凭据。
- 42 项 YQ 回归、14 项共享适配包回归共 56 项通过。
- 独立 Batch 进程：加载完整 29 家适配包；Key 路由目录含 14 项视频；14 个模型各一次模拟创建/查询/保存，另一次原 ID 续查，均通过。
- 与 `Studio-providers-2026.11.06.2.json` 比较：原有 28 家模块逐字一致，只新增 YQ 模块和 YQ 监测条目。
- Studio 全量 `py -X utf8 -m pytest`：3940 项通过，1 项跳过，无失败（353.63 秒）。
- 交付 `D:/Studio-release-20261107-yueqi/Studio-providers-2026.11.07.1.json`，670549 字节；SHA256：`6b0d672aa22c1b31a44cf160429321abb6b6b2e14de36ab15f75dce4d2024b50`。
