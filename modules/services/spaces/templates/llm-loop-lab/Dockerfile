FROM docker.io/library/ubuntu:24.04 AS build-base

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential \
      ca-certificates \
      cmake \
      git \
      glslc \
      libcurl4-openssl-dev \
      libvulkan-dev \
      ninja-build \
    && rm -rf /var/lib/apt/lists/*

FROM build-base AS mainline-builder

ARG MAINLINE_LLAMA_REPO=https://github.com/ggml-org/llama.cpp.git
ARG MAINLINE_LLAMA_REF=master
ARG BUILD_JOBS=4

RUN git clone --depth 1 --branch "${MAINLINE_LLAMA_REF}" "${MAINLINE_LLAMA_REPO}" /src \
    && cmake -S /src -B /src/build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DGGML_VULKAN=ON \
      -DLLAMA_BUILD_SERVER=ON \
      -DLLAMA_BUILD_TESTS=OFF \
      -DLLAMA_BUILD_EXAMPLES=OFF \
    && cmake --build /src/build --target llama-server --parallel "${BUILD_JOBS}"

FROM build-base AS dory-builder

ARG DORY_LLAMA_REPO=https://github.com/shan18/llama.cpp.git
ARG DORY_LLAMA_REF=nemotron-academia
ARG BUILD_JOBS=4

RUN git clone --depth 1 --branch "${DORY_LLAMA_REF}" "${DORY_LLAMA_REPO}" /src \
    && cmake -S /src -B /src/build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DGGML_VULKAN=ON \
      -DLLAMA_BUILD_SERVER=ON \
      -DLLAMA_BUILD_TESTS=OFF \
      -DLLAMA_BUILD_EXAMPLES=OFF \
    && cmake --build /src/build --target llama-server --parallel "${BUILD_JOBS}"

FROM docker.io/library/ubuntu:24.04 AS runtime

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      libcurl4 \
      libgomp1 \
      libvulkan1 \
      mesa-vulkan-drivers \
      python3 \
      python3-venv \
      vulkan-tools \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mainline-builder /src/build/bin /opt/llama-main
COPY --from=dory-builder /src/build/bin /opt/llama-dory

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py /app/app.py

EXPOSE 7860
CMD ["python3", "app.py"]
