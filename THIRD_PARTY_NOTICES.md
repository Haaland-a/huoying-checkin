# Third-Party Notices

本项目使用或随仓库分发以下第三方组件。各组件的版权与许可证归其各自作者所有；使用前请以组件自身发行包中的许可证文本为准。

## 随仓库分发的前端静态资源（`static/vendor/`）

| 组件 | 用途 | 许可证 |
| --- | --- | --- |
| Vue.js 3 | 前端响应式框架 | MIT |
| Element Plus | Vue 3 UI 组件库 | MIT |
| Element Plus Icons | 图标集 | MIT |
| Apache ECharts | 图表与热力图 | Apache-2.0 |
| qrcodejs | 二维码渲染 | MIT |

## Python 运行依赖（`requirements.txt`）

| 组件 | 用途 | 许可证 |
| --- | --- | --- |
| FastAPI | Web API 框架 | MIT |
| Uvicorn | ASGI 服务器 | BSD-3-Clause |
| Requests | HTTP 客户端 | Apache-2.0 |
| cryptography | 加密原语（Fernet） | Apache-2.0 / BSD-3-Clause |
| APScheduler | 调度器 | MIT |
| PySocks | SOCKS 代理支持 | BSD |
| tzdata | IANA 时区数据 | Apache-2.0 |

## 可选组件

`qqlogin/` 中的扫码登录服务为可选扩展，运行时可与 NapCat（AGPL-3.0）配合使用。NapCat 不随本仓库分发；如需部署，请自行获取并遵守其许可证。QQ、微信及相关商标归腾讯公司所有。
