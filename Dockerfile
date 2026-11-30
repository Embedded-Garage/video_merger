#############################
# Stage 1: Builder
#############################
FROM python:3.12-slim-trixie AS builder

RUN apt-get update && apt-get install -y curl && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /
RUN --mount=type=cache,target=/root/.cache/pip \
    python3 -m pip install --root-user-action=ignore -r requirements.txt && rm requirements.txt

# FRP client — needed only when the deploy daemon is HaRP (Nextcloud 32+). Same as the official skeleton.
ARG FRP_VERSION=0.71.1
ARG FRP_AMD64_SHA256=1d9875210972a5d1a62b2dc4c48df45ab0af05d3ca1b5e494a014428259df803
ARG FRP_ARM64_SHA256=8edf590b0c396fa42f9c147121a76af83cfc2002b08f5aef0ea1008c43482019
RUN set -ex; \
    ARCH=$(uname -m); \
    if [ "$ARCH" = "aarch64" ]; then FRP_ARCH="arm64"; FRP_SHA256="${FRP_ARM64_SHA256}"; \
    else FRP_ARCH="amd64"; FRP_SHA256="${FRP_AMD64_SHA256}"; fi; \
    curl -fsSL "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_linux_${FRP_ARCH}.tar.gz" -o /tmp/frp.tar.gz; \
    echo "${FRP_SHA256}  /tmp/frp.tar.gz" | sha256sum -c -; \
    tar -C /tmp -xzf /tmp/frp.tar.gz; \
    cp /tmp/frp_${FRP_VERSION}_linux_${FRP_ARCH}/frpc /usr/local/bin/frpc; \
    chmod +x /usr/local/bin/frpc; \
    rm -rf /tmp/frp*

#############################
# Stage 2: Runtime
#############################
FROM python:3.12-slim-trixie

COPY --from=builder /usr/local/ /usr/local/

# ffmpeg (x264, x265, SVT-AV1, VP9, Opus, VAAPI, NVENC) + VAAPI drivers for Intel/AMD iGPU
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg procps curl \
        mesa-va-drivers intel-media-va-driver vainfo && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Allow NVENC when the deploy daemon passes an NVIDIA GPU (compute device: CUDA)
ENV NVIDIA_DRIVER_CAPABILITIES=compute,video,utility

ADD /ex_app/im[g] /ex_app/img
ADD /ex_app/j[s] /ex_app/js
ADD /ex_app/li[b] /ex_app/lib

COPY --chmod=775 healthcheck.sh /
COPY --chmod=775 start.sh /

WORKDIR /ex_app/lib
ENTRYPOINT ["/start.sh", "python3", "main.py"]
HEALTHCHECK --interval=2s --timeout=2s --retries=300 CMD /healthcheck.sh
