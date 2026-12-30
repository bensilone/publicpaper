# syntax=docker/dockerfile:1

FROM python:3.12-slim AS build
WORKDIR /src
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
RUN --mount=type=bind,source=requirements.txt,target=requirements.txt \
    --mount=type=cache,target=/root/.cache/pip \
    pip install --no-compile -r requirements.txt

FROM python:3.12-slim AS runtime
WORKDIR /app
RUN apt-get update && \
    apt-get install -y --no-install-recommends fonts-dejavu-core && \
    rm -rf /var/lib/apt/lists/* && \
    addgroup --system --gid 1001 appgroup && \
    adduser --system --uid 1001 --ingroup appgroup appuser && \
    mkdir -p /data && chown 1001:1001 /data
COPY --from=build --chown=1001:1001 /opt/venv /opt/venv
COPY --chown=1001:1001 publicpapers ./publicpapers
COPY --chown=1001:1001 scripts ./scripts
COPY --chown=1001:1001 join.txt ./join.txt
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PORT=8000
USER 1001
EXPOSE 8000
LABEL org.opencontainers.image.title="Public Paper"
LABEL org.opencontainers.image.source="https://github.com/bensilone/publicpaper"
ENTRYPOINT ["python", "-m", "publicpapers"]
CMD ["serve"]
