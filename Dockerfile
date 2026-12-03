FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATABASE=/data/meet.db \
    MEDIA_DIR=/data/videos

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# 两个 worker 验证并发：SQLite BEGIN IMMEDIATE 串行化写事务
# timeout 放宽到 300s：现场慢速上传大 MP4 时，接收请求的 worker 不会被 arbiter 杀掉
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "300", "app:create_app()"]
