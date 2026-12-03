# 实验性容器路线：仅用于容器化验证，不代表 Windows NSSM 生产部署。
# 生产换厂仍以 install_service.ps1 + NSSM 为准。

FROM python:3.13-slim

LABEL maintainer="WorkBuddy SRE"
LABEL description="OPC UA REST API Bridge (V1.7 / V4 dashboard)"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        libxml2 \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -r opcua && useradd -r -g opcua opcua

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 必须复制 config / reporter / static / 看板，否则节点清单、报表和页面都会缺失
COPY --chown=opcua:opcua src/ ./src/
COPY --chown=opcua:opcua config/ ./config/
COPY --chown=opcua:opcua reporter/ ./reporter/
COPY --chown=opcua:opcua scripts/ ./scripts/
COPY --chown=opcua:opcua static/ ./static/
COPY --chown=opcua:opcua dashboard*.html ./
COPY --chown=opcua:opcua .env.example ./

RUN mkdir -p /app/data /app/logs /app/reports \
    && chown -R opcua:opcua /app

USER opcua

EXPOSE 8000

# /health 在 OPC 断链时会返回 503，容器健康检查改用 /metrics，避免把正常等待链路恢复的容器判死
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/metrics || exit 1

CMD ["python", "-m", "uvicorn", "src.api.main_v1_8:app", \
     "--host", "0.0.0.0", "--port", "8000"]
