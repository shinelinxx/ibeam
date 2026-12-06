# ============ Stage 1: 构建依赖与定制最小 JRE ============
FROM python:3.12-slim-bookworm AS builder

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

COPY requirements.txt /srv/requirements.txt

RUN mkdir -p /usr/share/man/man1 && \
    apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        default-jdk-headless binutils ca-certificates-java libatomic1 && \
    rm -rf /var/lib/apt/lists/* && \
    jlink \
        --add-modules java.base,java.compiler,java.desktop,java.management,java.naming,java.sql,jdk.crypto.ec,jdk.unsupported \
        --strip-debug \
        --no-man-pages \
        --no-header-files \
        --compress=2 \
        --output /opt/jre && \
    rm -f /opt/jre/lib/security/cacerts && \
    cp -L /etc/ssl/certs/java/cacerts /opt/jre/lib/security/cacerts && \
    chmod 644 /opt/jre/lib/security/cacerts && \
    test -f /opt/jre/lib/security/cacerts && \
    test ! -L /opt/jre/lib/security/cacerts && \
    test -s /opt/jre/lib/security/cacerts && \
    python -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir -r /srv/requirements.txt && \
    /opt/venv/bin/playwright install chromium --only-shell && \
    find /opt/pw-browsers -path '*/locales/*.pak' ! -name 'en-US.pak' -delete && \
    rm -rf /opt/venv/lib/python*/site-packages/pip* \
           /opt/venv/bin/pip* && \
    find /opt/venv -type d -name "__pycache__" -prune -exec rm -rf {} + && \
    find /opt/venv -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete

# ============ Stage 2: 运行时镜像 ============
FROM python:3.12-slim-bookworm

ENV PYTHONPATH="/srv:/srv/ibeam" \
    PLAYWRIGHT_BROWSERS_PATH="/opt/pw-browsers" \
    JAVA_HOME="/opt/jre" \
    PATH="/opt/venv/bin:/opt/jre/bin:$PATH" \
    IBEAM_GATEWAY_DIR="/srv/clientportal.gw"

# 从 builder 拷贝 venv、Chromium Headless Shell 和定制最小 JRE
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/pw-browsers /opt/pw-browsers
COPY --from=builder /opt/jre /opt/jre

# 创建非 root 运行用户、安装 Chromium 共享库（含 libatomic1）与系统 CA 证书，并同层清理文档/手册/非英文 locale
RUN mkdir -p /srv/outputs /srv/clientportal.gw /srv/ibeam && \
    addgroup --gid 1000 ibeam && \
    adduser --disabled-password --gecos "" --uid 1000 --gid 1000 --shell /bin/bash ibeam && \
    chown ibeam:ibeam /srv/outputs /srv/clientportal.gw /srv/ibeam && \
    apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates libatomic1 \
        libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
        libxkbcommon0 libatspi2.0-0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libpango-1.0-0 libcairo2 libasound2 libdbus-1-3 && \
    rm -rf /var/lib/apt/lists/* \
           /usr/share/doc/* \
           /usr/share/man/* && \
    if [ -d /usr/share/locale ]; then \
        find /usr/share/locale -mindepth 1 -maxdepth 1 ! -name 'en_US*' ! -name 'locale.alias' -exec rm -rf {} +; \
    fi && \
    ln -sf /opt/jre/bin/java /usr/local/bin/java && \
    ln -sf /opt/jre/bin/java /usr/bin/java && \
    PATH="/usr/local/bin:/usr/bin:/bin" java -version && \
    java -version

COPY --chown=ibeam:ibeam clientportal.gw /srv/clientportal.gw
COPY --chown=ibeam:ibeam ibeam /srv/ibeam

RUN chmod 744 /srv/ibeam/run.sh

WORKDIR /srv/ibeam
USER ibeam

CMD ["python", "ibeam_starter.py"]
