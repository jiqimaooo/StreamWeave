# 第三方组件与服务

StreamWeave 的许可证仍待项目所有者决定。本文件记录依赖边界和发布复核要求，不替代任何上游许可证，也不表示已经完成全部再分发许可审查。

## 应用依赖

Python 的直接依赖以 [`pyproject.toml`](pyproject.toml) 为准，包括 FastAPI/Uvicorn、SQLAlchemy/asyncpg/Alembic、Redis 客户端、HTTPX、Pydantic、JWT/密码/加密库、Pillow、APScheduler 和 orjson。精确版本及传递依赖以 [`requirements.lock`](requirements.lock) 和 [`requirements-dev.lock`](requirements-dev.lock) 为准。

前端使用 React、React DOM、TanStack Query；Vite、TypeScript、Tailwind CSS、PostCSS 等参与构建。直接声明见 [`apps/web/package.json`](apps/web/package.json)，精确版本及部分许可证元数据见 [`apps/web/package-lock.json`](apps/web/package-lock.json)。开发工具和进入发布制品的运行库应分别清点。

发布者需按实际锁定版本读取每个发行包的 `LICENSE`、`COPYING`、`NOTICE` 和元数据，保存需要随制品分发的版权及许可文本。包管理器的单个 `license` 字段只能作为索引，不能替代原文；当前清单也不构成完整 SBOM。

## 容器与系统软件

| 组件 | 本项目中的关系 | 发布时检查 |
| --- | --- | --- |
| Python、Node.js、nginx 基础镜像 | API、Worker 或 Web 的构建与运行基础 | 最终镜像内系统包、版权文件、版本和摘要 |
| FFmpeg | API/Worker 镜像通过系统包安装，用于媒体生成和探测 | 实际构建启用的组件、许可证、源代码或其他再分发要求 |
| PostgreSQL、Redis | Compose 单独启动的数据库与缓存镜像 | 所选版本与镜像各自条款，尤其不能从产品名称推断所有版本相同 |
| OpenList | Compose 独立服务，为媒体目录提供 WebDAV | 所选镜像及组件的上游许可、修改及分发要求 |
| Emby Server | `bundled-emby` profile 引用的独立服务镜像 | 上游软件及功能授权；不视为本项目代码的一部分 |
| rclone | 可选宿主机工具或 FUSE profile 独立镜像 | 所用版本及随制品提供的许可文本 |

引用外部镜像与重新分发镜像是不同发布范围。若发布预构建容器，需检查最终镜像全部层内的软件；源码依赖清单不能覆盖系统包。构建摘要、软件物料清单和必要 notices 应与对应发行版本一并保存。

## 外部数据与接口

夸克网盘、TMDB、豆瓣、AniList 和部署者配置的搜索页面属于外部服务。接口使用、数据缓存、归属标识及商标规则由各服务决定；本仓库的未来许可证不会授予这些数据或媒体内容的权利。夸克 `direct` 适配器依赖网页端接口，上游没有为本项目提供兼容性承诺。

发布截图、演示和测试材料应使用自制或具有相应授权的素材，不附带个人媒体库、真实分享凭据或第三方账号数据。相关复核项见[发布清单](docs/release-checklist.md)。
