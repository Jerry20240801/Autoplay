# 部署说明

## 1. 前置

- Python 3.10+（本仓库在 3.12.10 验证；Docker 镜像固定 3.12）
- [uv](https://docs.astral.sh/uv/)（依赖以 `uv.lock` 为准）
- Docker（可选，仅部署演示用）
- 默认路径不需要任何密钥、API Key 或外部数据库；LLM 为可选，启用时才需要 API Key

## 2. 本地运行

```bash
uv sync --frozen
uv run streamlit run app.py --server.port=8501 --server.address=127.0.0.1 --server.allowedHosts=localhost
```

本地访问 `http://localhost:8501`。以上参数仅用于本地临时验证；项目的
`.streamlit/config.toml` 是魔搭部署配置，监听 7860，Host 白名单不包含 localhost。
生产镜像只使用配置文件，不携带这些本地覆盖参数。

- 健康检查：`GET /_stcore/health` 返回 `ok`。
- 结果只在内存：页面刷新/重启后丢失，不会写 `runs/`；需要留档请用"导出报告"。
- 无持久化卷、无上传、默认无 LLM 调用；LLM 为可选，启用时在页面配置 base_url/model/api_key（只在内存）。

## 3. Docker

```bash
docker build -t autoplay-agent .
docker run --rm -p 7860:7860 --name autoplay-agent autoplay-agent
```

- 镜像基于 `python:3.12-slim`，用 uv 按 `uv.lock` 安装依赖；
- 以非 root 用户运行，暴露 7860（魔搭 Docker 创空间要求端口）；
- 内置 `HEALTHCHECK` 请求 `/_stcore/health`；
- 不需要挂载卷；停止容器即结束；
- 查看日志：`docker logs -f autoplay-agent`（仅适用于有本地 Docker 权限时）；
- 镜像的精确 Host 白名单用于魔搭入口；直接打开本地映射端口不代表能通过 WebSocket 校验。
  FC 托管环境无需进入容器，按第 9 节验收。

> 本仓库的开发环境没有 Docker，`Dockerfile` 只做了静态审查；首次部署请在本机先跑一次 `docker build` 验证。

## 4. Streamlit Community Cloud（可选）

- Main file：`app.py`
- Python：3.12
- 仓库不提交 `requirements.txt`；Cloud 若不直接读 `pyproject.toml`，用 uv 从锁文件生成（**不要提交生成物**）：

```bash
uv export --frozen --no-dev --no-hashes --no-emit-project --format requirements.txt -o requirements.txt
```

- 应用无密钥、无外部服务；所有结果在内存，导出由浏览器下载完成。
- 若 Cloud 环境与 `pyproject.toml` 的 `requires-python >=3.10` 不匹配，以 Cloud 的 Python 3.12 为准。

## 5. 部署配置单一来源

生产配置统一来自 `/app/.streamlit/config.toml`：监听 `0.0.0.0:7860`、headless、
精确 Host/Origin 白名单、CORS/XSRF 保护与使用统计开关均在该文件。
Dockerfile 的 CMD 只保留 `uv run --no-sync streamlit run app.py`，没有 Streamlit 配置 ENV。

在魔搭/FC 部署设置中，不要配置覆盖这些值的 `STREAMLIT_SERVER_*`、
`STREAMLIT_BROWSER_GATHER_USAGE_STATS` 或旧启动命令；若平台已有覆盖项，需从部署设置中清除或对齐。
本地源码变更不会更新正在运行的镜像，必须重新构建、推送 ACR 并部署新镜像。

## 6. 安全 / 资源

- 无用户输入落盘、无文件上传、无任意命令执行；只有宿主注册表内的固定游戏。
- 回放只按记录 actions 执行，不调规划器/LLM。
- 单实例 1 CPU / 512MB 足够；无 GPU、无数据库。
- 若放到反向代理后，保留 `/_stcore/` 路径与 WebSocket 升级。

## 7. 排障

- 端口占用：换 `--server.port`。
- 健康检查失败：确认地址是 `127.0.0.1`、端口一致、进程已启动。
- `uv sync` 失败：检查网络/代理；`uv.lock` 不要手改。
- 页面空白：查看容器/终端日志；确认浏览器能访问 WebSocket。
- Docker 构建慢：uv 依赖层已缓存，源码变更不会重装依赖层。

## 8. 部署验收

```bash
uv run python scripts/verify.py --require-apptest
```

以及：

```bash
curl -fsS http://127.0.0.1:8501/_stcore/health   # 本地
curl -fsS http://127.0.0.1:7860/_stcore/health   # Docker
```

返回 `ok` 只证明 HTTP 健康检查通过，不能证明 WebSocket 或按钮交互可用。

## 9. 魔搭创空间 / FC 部署后验证（无需进入容器）

1. **重新构建并推送 ACR**：使用一个新的镜像标签；在魔搭/FC 中部署该新标签，并核对实际镜像摘要或版本。
   只重启旧镜像不会带入新配置。确认部署端没有覆盖镜像 CMD 的旧命令或冲突的 Streamlit 环境变量。
2. **看新版本的 FC 日志**：按本次部署时间和版本筛选，确认 Streamlit 监听 7860，
   没有 TOML 解析失败、未知配置项或启动异常。不要用旧实例的历史报错判断新部署。
3. **发起一次新浏览器访问**：打开 `https://jerry2030-gamefix.ms.show`，按 F12 → Network，
   开启 Preserve log，选择 WS 筛选后刷新页面。同时查看该时段 FC 日志是否新增
   `Rejecting WebSocket connection with disallowed Origin or Host header`。
4. **核对日志与配置**：若仍拒绝，日志中的 origin 应为 `https://jerry2030-gamefix.ms.show`；
   host 应为 `studio-mefix-ec-wftctfcbrb.cn-beijing-vpc.fcapp.run`，或配置中的公开域名。
   F12 显示的是浏览器发往公网入口的请求，不能代替 FC 日志确认容器收到的 Host。
5. **看 WS 握手**：找到 `/_stcore/stream` 请求，Headers 中状态应为 **101 Switching Protocols**；
   Messages/Frames 中应有通信，连接不应反复断开重连。页面 HTML 或健康检查返回 200 不算此项通过。
6. **验证交互**：选择默认确定性策略，切换宿主，再点击“开始跑”，确认结果更新；
   本项不填写模型密钥、不使用 LLM，不产生模型费用。只有新日志无对应拒绝、WS 为 101 且交互正常，才算通过。

### 重新部署后 FC Host 变化

- 若新日志出现不同的 FC host，先确认它来自本次部署和自己的应用访问，不要从无关扫描请求中扩大白名单。
- 将 `.streamlit/config.toml` 的 `allowedHosts` 中旧 FC 主机名替换成新日志中的完整主机名，
  不带协议、路径或端口；保留 `jerry2030-gamefix.ms.show`。若 origin 没变，`corsAllowedOrigins` 不改。
- 再次重新构建镜像 → 推送 ACR → 部署新镜像 → 重做上述检查；不要改成 `*.fcapp.run` 或 `*.ms.show`。
- 成功握手时日志不一定打印 Host；没有该字段不能宣称已核对新 Host，使用 WS 101 和交互结果验收。
- 如果每次重新构建部署都更换 Host，导致白名单始终追不上，应联系魔搭固定后端入口或提供可信 Host 转发；
  精确静态白名单无法预先允许未知域名，不应靠关闭 CORS/XSRF 解决。
- 如果 origin/host 均匹配仍被拒，优先核对新镜像是否实际部署，以及平台启动命令/环境变量是否覆盖配置；
  若错误变为 502、504 或超时，则继续排查 FC/魔搭的 WebSocket 升级转发与连接超时，保留安全保护。
