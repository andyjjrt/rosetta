FROM python:3.12.11-alpine3.21
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ARG ROSETTA_VERSION
ENV ROSETTA_VERSION=$ROSETTA_VERSION

WORKDIR /app

# ffmpeg renders MyGO GIFs; git is needed for the weftline-plugin git dependency.
RUN apk add --no-cache ffmpeg git

# Dependencies are installed before the source is copied, so editing the bot
# does not download them again.
COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY rosetta ./rosetta
RUN uv sync --frozen --no-dev

VOLUME [ "/app/mygo-ave-video" ]

CMD ["/app/.venv/bin/python", "-m", "rosetta"]
