# Pinned: the header handling (ipn/ipnlocal/serve.go) is identical to 1.106.8, which the security review
# checked but which has no published Linux image.
FROM tailscale/tailscale:v1.106.6 AS tailscale

FROM python:3.13-slim
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscaled /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata iproute2 util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --user-group --no-create-home --shell /usr/sbin/nologin web \
    && useradd --system --user-group --no-create-home --shell /usr/sbin/nologin tail
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.lock
COPY server.py remote_auth.py addon_run.py ./
RUN python -m compileall -q /app && chmod -R a+rX,go-w /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "addon_run.py"]
