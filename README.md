# astrbot_plugin_link_context_parser

面向 AstrBot 的**完全独立运行**多平台链接前置解析插件。收到私聊或群聊触发回复的消息时，自动在防抖动与大模型推理之前解析 QQ 分享卡片、直发长/短链接及任意普通网页，把正文、歌词、配图与视频画面理解结果直接注入消息上下文。

## 主要特性

- **完全独立运行**：内置全部核心解析模块，不依赖其他解析类插件即可开箱即用；已通过 `requirements.txt` 声明全部 Python 依赖，安装插件时 AstrBot 会自动安装。
- **全形态链接适配**：无论发送 QQ JSON 分享卡片、直发完整长链接、移动端链接、短链接还是第三方中转短链（如 `b23.tv`、`v.douyin.com`、`xhslink.com`、`t.cn`、`url.cn`、`163cn.tv`、`m.tb.cn`、`3.cn` 等），均会自动展开重定向并精准匹配对应平台。
- **24+ 专用平台支持**：
  - 视频 / 社区 / 图文：B站、抖音、小红书、微博、贴吧、微信（公众号文章 / 视频号）、知乎、小黑盒、腾讯频道、QQ空间、Pixiv、LOFTER
  - 阅读 / 开发：AO3、番茄小说、GitHub
  - 音乐：网易云音乐、QQ音乐、Apple Music、Spotify、酷我音乐、酷狗音乐
  - 电商：京东、淘宝 / 天猫、拼多多
- **通用网页兜底**：不属于上述平台的任意公开 HTTP(S) 网页链接，自动抓取标题、摘要、正文与配图；遇到前端动态渲染页面自动切换无头浏览器补抓（内置基础 SSRF 内网地址防护）。
- **无头浏览器自动检测与安装**：
  - 自动探测设备上已安装的 Playwright Chromium 缓存或系统 Chrome / Chromium / Edge，找到即直接复用；
  - 若设备没有任何无头浏览器且开启自动安装开关（默认开启），后台自动执行 `playwright install chromium` 安装到插件独立数据目录。
- **Gemini 视频内容理解**：支持将解析出的视频交由兼容 Gemini 的接口分析画面与语音内容（支持 File API 与 Inline Base64 自动回退）。
- **QQ 语音直传 LLM（可独立开关）**：不经过语音转文字（STT）模型，自动将 QQ 收到的 SILK / AMR / WAV 等语音转码为 MP3 或 WAV 后直接交给支持音频输入的多模态大模型（支持私聊防抖合并多条语音、引用语音消息，缺失 `silk-python` / `imageio-ffmpeg` 时自动安装；支持本轮回复完成后自动将上下文历史中的原始音频替换为纯文本占位，防止历史膨胀或切换模型、插件读取异常）。
- **独立 WebUI 设置面板**：内置插件管理页面，支持各平台开关、细项解析类型、扫码登录、Cookie（兼容标准 Header 与浏览器导出 JSON）管理与定时保活、GitHub 多账号 Token 列表管理与一键切换、代理、视频理解与 QQ 语音直传配置。

## 安装方式

1. 在 AstrBot 插件市场通过本仓库 GitHub 链接安装，或将本目录放入 `data/plugins/astrbot_plugin_link_context_parser`；
2. AstrBot 会依据 `requirements.txt` 自动安装 Python 依赖；
3. 重载/重启 AstrBot 后，前往插件页面的 **「链接前置解析设置」** 按需填写需要登录态平台的 Cookie 或视频理解 API Key。

## 依赖说明（`requirements.txt`）

```txt
aiohttp>=3.9.0
beautifulsoup4>=4.12.0
httpx>=0.27.0
imageio-ffmpeg>=0.5.1
playwright>=1.45.0
qrcode[pil]>=7.4.0
silk-python>=0.2.6
xhshow>=0.2.0,<0.3.0
```

## 开源协议与致谢

- 本项目基于 **MIT License** 开源，详见根目录 `LICENSE`。
- `vendor_multi_parser/` 目录包含源自 [`Qfxaile/astrbot_plugin_multi_parser`](https://github.com/Qfxaile/astrbot_plugin_multi_parser)（MIT License）的多平台解析基础实现，并在此基础上进行了独立化打包与链接适配增强，原始版权与许可声明完整保留于 `vendor_multi_parser/LICENSE`。
