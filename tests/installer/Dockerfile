ARG BASE=ubuntu:24.04
FROM ${BASE}
ENV SHOPBOT_AUTOSTART=0
WORKDIR /app
COPY install.sh pyproject.toml constraints.txt THIRD_PARTY_NOTICES.md /app/
COPY src /app/src
COPY tests/installer/smoke.sh /app/install-smoke.sh
RUN bash /app/install-smoke.sh
