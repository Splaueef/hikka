FROM python:3.11-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY requirements.txt ./requirements.txt

RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --upgrade pip setuptools wheel \
    && /opt/venv/bin/python -m pip install -r requirements.txt uvloop==0.22.1


FROM python:3.11-slim-bookworm

ENV DOCKER=true \
    HIKKA_REPOSITORY=https://github.com/Splaueef/hikka.git \
    GIT_PYTHON_REFRESH=quiet \
    HOME=/home/hikka \
    PATH=/data/python/bin:/opt/venv/bin:$PATH \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_TARGET=/data/python \
    TMPDIR=/data/tmp \
    PYTHONPATH=/data/python \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    build-essential \
    curl \
    ffmpeg \
    git \
    libcairo2 \
    openssh-client \
    && rm -rf /var/lib/apt/lists/* \
        /var/cache/apt/archives/* \
        /tmp/*

# Keep Hikka unprivileged, but give terminal commands a persistent writable
# /home.  /data is the named volume, so files made under /home survive image
# rebuilds and container recreation without granting root or sudo access.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin hikka \
    && install -d -o hikka -g hikka \
        /data /data/app /data/python /data/tmp /data/home /data/home/hikka \
    && rm -rf /home \
    && ln -s /data/home /home

COPY --from=builder /opt/venv /opt/venv

WORKDIR /opt/hikka
COPY --chown=hikka:hikka . .
COPY --chown=hikka:hikka docker-entrypoint.sh /usr/local/bin/hikka-entrypoint

RUN chmod 755 /usr/local/bin/hikka-entrypoint

USER hikka

EXPOSE 8080

ENTRYPOINT ["hikka-entrypoint"]
CMD ["python", "-m", "rotkern", "--proxy-pass", "--no-tty"]
