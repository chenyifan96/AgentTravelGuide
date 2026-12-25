# 备选部署：单机容器（设计方案 5.9）。探针判流式不可用时用这个。
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONPATH=/app/src TZ=Asia/Shanghai PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ src/
COPY prompts/ prompts/
EXPOSE 8000
CMD ["uvicorn", "travel_guard.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]
