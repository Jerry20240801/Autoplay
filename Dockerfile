# syntax=docker/dockerfile:1
#
# AutoPlay Agent —— 缺陷证据工作台（Streamlit 薄 UI）
# 依赖以 uv.lock 为准；镜像只安装运行所需内容，不含 tests/ 与 docs/。
#
#   docker build -t autoplay-agent .
#   docker run --rm -p 7860:7860 autoplay-agent
#
# 本仓库开发环境无 Docker，本文件仅做静态审查；首次部署请先在本机 build 一次。

FROM python:3.12-slim

# uv 官方镜像提供静态二进制，直接拷进目标镜像（不引入额外层）。
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# 依赖层：只依赖 pyproject.toml + uv.lock，源码变更不会触发重装。
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# 运行所需源码：app.py 顶层 import hosts / llm_policy / agent.replay；game 由 hosts 延迟装配。
# llm_policy.py 必须复制，否则容器启动即 ModuleNotFoundError（未配置模型时 UI 不会调用）。
COPY app.py hosts.py llm_policy.py ./
COPY agent ./agent
COPY game ./game
COPY .streamlit/config.toml ./.streamlit/config.toml

# 非 root 运行。
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

# 魔搭 Docker 创空间要求容器端口 7860。
EXPOSE 7860

# 健康检查打流式健康端点，返回 ok 即健康。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7860/_stcore/health', timeout=4).read().strip()==b'ok' else 1)"

# --no-sync：环境已由构建期 uv sync 固定，运行时不再解析依赖。
CMD ["uv", "run", "--no-sync", "streamlit", "run", "app.py"]
