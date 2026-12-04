# 后端镜像：1 号 FastAPI + 2 号复制模块，原样运行，不修改任何业务代码。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /srv/leaderboard

# 先装依赖，利用层缓存：改代码不会触发重装
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 数据目录：由 compose 挂载命名卷，容器重建后成绩仍在
RUN mkdir -p /var/lib/leaderboard

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=15s --retries=12 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
