FROM python:3.14-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 pocket \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/sh pocket

USER 1000:1000
WORKDIR /workspace
