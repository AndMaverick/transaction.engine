# transaction.engine service image. Runtime needs only the Python standard library.
# NOTE: this file has not been built in the environment where the project was developed (no container runtime there).
# CI builds it (see .github/workflows/ci.yml); treat the first CI build as its first verification.
FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml LICENSE README.md ./
COPY src ./src
RUN pip install --no-cache-dir build && python -m build --wheel --outdir /dist

FROM python:3.13-slim
LABEL org.opencontainers.image.title="transaction.engine" \
      org.opencontainers.image.description="Double-entry ledger and transaction engine" \
      org.opencontainers.image.licenses="LicenseRef-Proprietary" \
      org.opencontainers.image.vendor="AndMaverick LLC"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=build /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl \
    && useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin txe \
    && mkdir /data && chown 10001:10001 /data
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
# Create the data directory once with:  docker run --rm -v txdata:/data IMAGE init --data /data
ENTRYPOINT ["txe"]
CMD ["serve", "--data", "/data", "--host", "0.0.0.0", "--port", "8080"]
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=2).status == 200 else 1)"]
