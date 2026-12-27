FROM docker.io/library/ubuntu:24.04 AS sd-builder

ARG DEBIAN_FRONTEND=noninteractive
ARG SD_CPP_REPO=https://github.com/leejet/stable-diffusion.cpp.git
ARG SD_CPP_REF=master
ARG BUILD_JOBS=4

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential \
      ca-certificates \
      cmake \
      git \
      glslc \
      libvulkan-dev \
      ninja-build \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "${SD_CPP_REF}" --recurse-submodules --shallow-submodules "${SD_CPP_REPO}" /src \
    && cmake -S /src -B /src/build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DSD_VULKAN=ON \
      -DBUILD_SHARED_LIBS=OFF \
    && cmake --build /src/build --target sd-cli --parallel "${BUILD_JOBS}"

FROM docker.io/library/ubuntu:24.04 AS runtime

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      ffmpeg \
      libgomp1 \
      libvulkan1 \
      mesa-vulkan-drivers \
      python3 \
      python3-venv \
      vulkan-tools \
    && rm -rf /var/lib/apt/lists/*

COPY --from=sd-builder /src/build/bin/sd-cli /usr/local/bin/sd-cli

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py /app/app.py

EXPOSE 7860
CMD ["python3", "app.py"]
