FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 编排服务默认 8080，存储替身默认 8081；由 compose 分别覆盖命令
EXPOSE 8080 8081

CMD ["uvicorn", "app.coordinator:app", "--host", "0.0.0.0", "--port", "8080"]
