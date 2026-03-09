FROM python:3.12-slim

# Non-root user for least-privilege execution
RUN useradd --create-home --shell /bin/sh mcp

WORKDIR /app
COPY server.py /app/server.py

RUN pip install --no-cache-dir \
        fastmcp==3.1.0 \
        httpx==0.28.1 \
    && chown -R mcp:mcp /app

USER mcp

ENTRYPOINT ["python", "-u", "server.py"]
