FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HAMQUIZ_DATA_DIR=/data PORT=8830 HOST=0.0.0.0
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pools ./pools
COPY hamquiz ./hamquiz
# /data is created here so a new named volume starts out owned by the app user.
RUN useradd --system --uid 10001 --no-create-home app && mkdir /data && chown app /data

# Test image: docker build --target test -t ham-quiz-mcp:test . && docker run --rm ham-quiz-mcp:test
FROM base AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
USER app
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]

FROM base AS runtime
USER app
EXPOSE 8830
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8830')+'/healthz',timeout=4)"
CMD ["python", "-m", "hamquiz"]
