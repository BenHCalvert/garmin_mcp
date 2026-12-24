FROM tailscale/tailscale:stable AS tailscale

FROM python:3.13-slim
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscaled /usr/local/bin/
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py remote_auth.py addon_run.py ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "addon_run.py"]
