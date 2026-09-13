# 参与开发

StreamWeave 正在整理发布规范，是否公开及采用何种许可证尚未决定。当前流程面向已有仓库访问权限的协作者；本文不授予使用或再分发许可。

## 报告问题与提交改动

普通问题请提供版本或提交号、操作步骤、预期与实际结果，以及经过人工检查的脱敏日志。不要提交 `.env`、Cookie、播放 URL、STRM、数据库、真实分享密码或个人媒体清单。漏洞通过 [SECURITY.md](SECURITY.md) 的私密渠道报告。

每个改动解决一个明确问题，保持现有目录和代码风格。行为变化应有能复现问题的测试；文档和样式等低风险改动按影响范围验证。Pull Request 说明具体问题、最终行为、验证结果和数据兼容性。涉及数据库或外部服务的改动须说明升级、备份与回滚步骤。不要把未验证的真实播放或第三方调用标为通过。

## 开发环境

在仓库根目录使用 Python 3.12、Node.js 22 和 npm。运行完整服务还需要 Docker Compose v2；FFmpeg 用于合成媒体和实际媒体探测。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
PYTHONPATH=. python -m pytest -q
npm --prefix apps/web ci
npm --prefix apps/web run build
```

测试使用独立 SQLite 和 mock 数据，不需要个人云盘 Cookie。每次测试进程使用独立的系统临时目录存放数据库、媒体和日志，结束后清理，避免上次运行的文件影响结果。不要把实际数据放入测试目录。

CI 还启动 PostgreSQL 和 Redis，执行 `tests/test_service_integration.py`。本地可通过 `TEST_POSTGRES_URL`、`TEST_REDIS_URL` 指向专用测试服务启用这些测试；每次使用随机 PostgreSQL schema 与 Redis key 前缀并在结束时清理。测试数据库用户需要创建 schema 权限，不要使用生产服务。没有配置时这些集成测试会明确跳过。新增表或列时同时提交对应 Alembic revision，不改写已经发布的历史 revision。

需要联调时先运行 `python scripts/init_env.py` 生成配置，再参考[部署说明](docs/deployment.md) 启动服务。初始化脚本拒绝覆盖已有 `.env`。宿主机运行 API 时需自行提供可达的 PostgreSQL/Redis，调整 `DATABASE_URL`、`REDIS_URL` 和服务 URL；Compose 默认不把数据服务端口发布到宿主机。仅在本地开发环境设置 `APP_ENV=development`。

```bash
PYTHONPATH=. uvicorn apps.api.main:app --reload --host 127.0.0.1 --port 8080
npm --prefix apps/web run dev -- --host 127.0.0.1
```

前端开发服务器默认将 `/api` 代理到本机 `8080`；可用 `VITE_API_PROXY` 指定已运行的开发 API。不要使用生产数据库做自动测试。

## 依赖维护

Python 依赖以 `pyproject.toml` 为声明源，生产安装使用 `requirements.lock`，开发和测试使用 `requirements-dev.lock`。两份锁文件均包含固定版本和下载哈希，不要手改解析结果。使用独立的 Python 3.12 工具环境安装 `pip-tools` 后生成：

```bash
pip-compile --generate-hashes --strip-extras --no-emit-index-url --no-emit-trusted-host -o requirements.lock pyproject.toml
pip-compile --generate-hashes --strip-extras --no-emit-index-url --no-emit-trusted-host --extra dev -c requirements.lock -o requirements-dev.lock pyproject.toml
```

需要升级某个包时使用 `--upgrade-package`，审查锁文件差异后重新运行测试。前端以 `apps/web/package-lock.json` 锁定依赖，安装使用 `npm ci`。依赖或镜像变更还需更新第三方清单并检查安全公告；镜像摘要固定后，更新上游不会自动进入部署。

## 提交前检查

- 运行受影响测试、完整 Python 测试和 Web 生产构建，记录无法完成的检查。
- 使用 Gitleaks v8.24.3 检查 Git 历史：`gitleaks git --redact --log-opts='--all' .`。
- 在不含运行数据的干净候选目录检查待提交文件：`gitleaks dir --redact .`。只检查历史会漏掉尚未提交的修改。
- 扫描报告和人工复核均不得回显真实秘密。新增误报豁免应精确到合成测试值或具体历史指纹，并说明来源，不能排除整个配置或测试目录。
- 检查 `git diff --check`、暂存文件清单和文档链接，避免带入 `.env`、日志或生成文件。

CI 执行 Python 测试、Web 构建、容器构建及导入检查、历史与源码快照秘密扫描，并执行依赖漏洞检查。CI 通过不代表生产播放、数据库恢复或全部第三方接口已验证。
