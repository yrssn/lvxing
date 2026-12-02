FROM mcr.microsoft.com/playwright/python:v1.64.1-noble
USER root
RUN apt-get update && apt-get install -y --no-install-recommends x11vnc novnc websockify fluxbox && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN python -m venv --without-pip /opt/browser-venv && python -m pip --python /opt/browser-venv/bin/python install --no-cache-dir --only-binary=:all: --index-url "$PIP_INDEX_URL" --timeout 60 --retries 3 -r requirements.txt && python -m pip --python /opt/browser-venv/bin/python check
ENV PATH="/opt/browser-venv/bin:${PATH}"
COPY . .
RUN mkdir -p /data/profile && chown -R pwuser:pwuser /data /app && chmod +x /app/start.sh
USER pwuser
ENV DISPLAY=:99 PYTHONUNBUFFERED=1
EXPOSE 8090 6080
CMD ["bash", "/app/start.sh"]
