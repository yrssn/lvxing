FROM mcr.microsoft.com/playwright/python:v1.64.1-noble
USER root
RUN apt-get update && apt-get install -y --no-install-recommends x11vnc novnc websockify fluxbox && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN mkdir -p /data/profile && chown -R pwuser:pwuser /data /app && chmod +x /app/start.sh
USER pwuser
ENV DISPLAY=:99 PYTHONUNBUFFERED=1
EXPOSE 8090 6080
CMD ["bash", "/app/start.sh"]
