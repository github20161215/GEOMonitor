FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright

WORKDIR /app

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir \
    --index-url https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    -r /app/backend/requirements.txt

# 一键试采需要服务器端无头 Chromium。使用国内镜像安装 Playwright 所需的
# 系统依赖，浏览器文件保存在镜像的 /root/.cache/ms-playwright，容器重建后仍可用。
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g; s|security.debian.org|mirrors.aliyun.com|g' \
        /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && python -m playwright install --with-deps chromium

COPY backend /app/backend
COPY frontend /app/frontend
COPY admin /app/admin
# 桌面端与服务端共用的公开分享链接/抓取规则
COPY shared /app/shared
# 增量依赖：回答记录「统计分析」Excel 使用 openpyxl。单独一层安装，
# 避免写进 requirements.txt 导致上面的 pip / Playwright Chromium 全量层失效
# （生产构建网络很慢，全量重装要 1 小时以上）。
RUN pip install --no-cache-dir \
    --index-url https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    "openpyxl>=3.1"
ENV PYTHONPATH=/app

WORKDIR /app/backend
EXPOSE 8088

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8088", "--proxy-headers", "--forwarded-allow-ips=*"]
