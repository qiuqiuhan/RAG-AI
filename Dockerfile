# MyRAG AI 单镜像：Vue 前台（web/dist）+ HTTP 接口 + 任务 worker 共用一份代码，
# 由 docker-compose 里的 command 决定各容器跑哪个入口。
#
# 镜像体积说明：sentence-transformers + torch + chromadb 约 3~4GB。
# 想瘦身可以显式装 CPU 版 torch（见下方注释），或把 embedding 拆成独立服务。
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models/hf \
    SENTENCE_TRANSFORMERS_HOME=/models/st \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TZ=Asia/Shanghai

# libgl1 / libglib2.0-0 是 rapidocr(opencv) 的运行时依赖；curl 给 HEALTHCHECK 用
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 curl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依赖单独一层：只改代码时不用重装
COPY requirements.txt requirements-server.txt ./
# CPU 版 torch 能省下 1.5GB 左右，取消下面一行的注释即可（需同时注释 requirements.txt 里的间接安装）
# RUN pip install --index-url https://download.pytorch.org/whl/cpu torch
RUN pip install -r requirements-server.txt

COPY . .

# 运行期用非 root，数据目录预先给好权限
RUN useradd --create-home --uid 10001 myrag \
    && mkdir -p /app/data /models/hf /models/st \
    && chmod +x /app/deploy/entrypoint.sh \
    && chown -R myrag:myrag /app /models
USER myrag

EXPOSE 8501 8600

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8600/health || exit 1

CMD ["/app/deploy/entrypoint.sh"]
