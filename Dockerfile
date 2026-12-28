FROM docker.io/library/node:24.24.0-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS node

FROM ghcr.io/astral-sh/uv:0.12.7 AS uv

FROM quay.io/almalinuxorg/10-minimal:10@sha256:37494fde965664316a6ce8579baec3bd9830ce150278ac1d39a94a06fbd35243 AS base

LABEL MAINTAINER="David Matthew Mattli <dmm@mattli.us>"

RUN microdnf upgrade -y \
    && microdnf install -y shadow-utils \
    && microdnf clean all \
    && rm -rf /var/cache/yum/*

# NVIDIA container runtime mounts host driver libraries (libcuda, libnvcuvid) at runtime.
# CUDA/cuDNN runtime libraries for PyTorch are bundled in the Python wheels.
RUN echo "/usr/local/nvidia/lib" >> /etc/ld.so.conf.d/nvidia.conf \
    && echo "/usr/local/nvidia/lib64" >> /etc/ld.so.conf.d/nvidia.conf

ENV PATH=/usr/local/nvidia/bin:${PATH}
ENV LD_LIBRARY_PATH=/usr/local/nvidia/lib:/usr/local/nvidia/lib64
ENV NVIDIA_VISIBLE_DEVICES=all
ENV NVIDIA_DRIVER_CAPABILITIES=compute,utility,video

FROM base AS exopticon-build

WORKDIR /exopticon

RUN microdnf install -y epel-release \
    && microdnf install -y \
    make \
    mold \
    clang \
    git \
    tar \
    gzip \
    pkgconf \
    python3 \
    gstreamer1 \
    gstreamer1-devel \
    gstreamer1-plugins-bad-free-devel \
    gstreamer1-plugins-base-devel \
    gstreamer1-plugins-good \
    && microdnf clean all \
    && rm -rf /var/cache/yum/*

# Match the Node.js version used to build and test the Angular app locally.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version \
    && npm --version

COPY --from=uv /uv /usr/local/bin/uv

RUN mkdir /cargo /rust \
    && chown 1000:1000 /cargo /rust

# configure run user
RUN groupadd -r -g 1000 exopticon && useradd --no-log-init -m -g exopticon --uid 1000 exopticon \
    && chown exopticon:exopticon /exopticon

USER exopticon:exopticon

ENV CARGO_HOME=/cargo
ENV RUST_HOME=/rust

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y \
  && /cargo/bin/rustup toolchain install 1.99.1 \
  && /cargo/bin/rustup default 1.99.1 \
  && /cargo/bin/rustup component add clippy

ENV EXOPTICONWORKERS=/target/debug/
ENV PATH=/exopticon/target/debug:$CARGO_HOME/bin:/home/exopticon/.local/bin/:$PATH

FROM base AS analysis-build

WORKDIR /exopticon/analysis

RUN microdnf install -y python3 \
    && microdnf clean all \
    && rm -rf /var/cache/yum/*

COPY --from=uv /uv /usr/local/bin/uv
COPY analysis/pyproject.toml analysis/uv.lock ./
COPY analysis/src ./src

ENV UV_PROJECT_ENVIRONMENT=/opt/analysis-venv
RUN UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    uv sync --frozen --no-dev --no-editable --python /usr/bin/python3

ARG YOLO_MODEL_URL=https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo11s.pt
ARG YOLO_MODEL_SHA256=85a76fe86dd8afe384648546b56a7a78580c7cb7b404fc595f97969322d502d5
RUN mkdir -p /opt/exopticon/models \
    && curl -fsSL "$YOLO_MODEL_URL" -o /opt/exopticon/models/yolo11s.pt \
    && echo "$YOLO_MODEL_SHA256  /opt/exopticon/models/yolo11s.pt" | sha256sum -c --strict -

FROM exopticon-build AS exopticon-development

COPY --chown=exopticon:exopticon --from=analysis-build /opt/analysis-venv /opt/analysis-venv
COPY --chown=exopticon:exopticon --from=analysis-build /opt/exopticon/models /opt/exopticon/models

ENV UV_PROJECT_ENVIRONMENT=/opt/analysis-venv
ENV YOLO_CONFIG_DIR=/tmp/ultralytics
ENV PATH=/opt/analysis-venv/bin:$PATH

ENTRYPOINT ["sleep", "infinity"]

FROM exopticon-build AS prod-build

USER exopticon:exopticon

COPY --chown=exopticon:exopticon . ./

RUN make ci-flow

FROM base AS exopticon-prod

WORKDIR /exopticon

USER root

RUN microdnf install -y \
    ca-certificates \
    python3 \
    gstreamer1 \
    gstreamer1-plugins-bad-free \
    gstreamer1-plugins-base \
    gstreamer1-plugins-good \
    && microdnf clean all \
    && rm -rf /var/cache/yum/*

FROM exopticon-prod AS exopticon-cuda

WORKDIR /exopticon

# configure run user
RUN groupadd -r -g 1000 exopticon && useradd --no-log-init -m -g exopticon --uid 1000 exopticon

COPY --chown=exopticon:exopticon --from=prod-build /exopticon/target/release/exopticon .
COPY --chown=exopticon:exopticon --from=prod-build /exopticon/target/release/capture_worker .
COPY --chown=exopticon:exopticon --from=analysis-build /opt/analysis-venv /opt/analysis-venv
COPY --chown=exopticon:exopticon --from=analysis-build /opt/exopticon/models /opt/exopticon/models

ENV EXOPTICONWORKERS=/exopticon/
ENV PATH=/exopticon:/opt/analysis-venv/bin:/usr/local/nvidia/bin:$PATH
ENV LD_LIBRARY_PATH=/usr/local/nvidia/lib:/usr/local/nvidia/lib64
ENV HOME=/home/exopticon
ENV YOLO_CONFIG_DIR=/tmp/ultralytics

USER exopticon:exopticon

# Verify Python worker imports resolve cleanly against runtime shared libraries.
RUN python3 -c "import cv2, torch, ultralytics, exopticon_analysis.worker" \
    && rm -rf /tmp/ultralytics

ENTRYPOINT ["/exopticon/exopticon"]
