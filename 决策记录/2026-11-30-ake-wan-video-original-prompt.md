# 阿珂万相 3.0 视频使用原提示词

阿珂的[统一视频文档](https://snumom.com/docs/wan-3.0.html#wan3-fields)说明，提示词增强默认开启。此前适配器仅在任务明确提供开关时传参，常规任务会沿用服务商默认值。

Studio 内置适配器、独立外挂和批量端内置适配器对 `wan3.0-video`、`wan-3.0-video` 的创建请求固定传 JSON 布尔值 `prompt_extend: false`，保留传入的提示词和完整模型 ID。适配包发布后由使用托管适配器的客户端刷新领取。
