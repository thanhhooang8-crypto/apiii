FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Mini brain state and round history are stored separately on the mounted volume
ENV MBS_BRAIN_DB=/data/mbs_brain.db \
    MBS_HISTORY_DB=/data/mbs_history.db
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/status',timeout=4).status==200 else 1)"

CMD ["python", "webapp.py", "--host", "0.0.0.0", "--port", "8080"]
