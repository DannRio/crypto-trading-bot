FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt pyproject.toml README.md ./
COPY src ./src
COPY configs ./configs
RUN python -m pip install --no-cache-dir -r requirements.txt . && \
    useradd --create-home --uid 10001 trader && \
    mkdir -p /app/data/kucoin && chown -R trader:trader /app/data
USER trader
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3).read()"
ENTRYPOINT ["kucoin-bot"]
CMD ["serve", "--host", "0.0.0.0", "--container"]
