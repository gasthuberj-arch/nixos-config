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
    && cmake --build /src/build --target sd-server --parallel "${BUILD_JOBS}"

FROM docker.io/hexpm/elixir:1.18.3-erlang-27.3.4.3-ubuntu-noble-20250925 AS elixir-builder

ARG DEBIAN_FRONTEND=noninteractive
ENV MIX_ENV=prod

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential \
      ca-certificates \
      curl \
      git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN mix local.hex --force && mix local.rebar --force

COPY app/mix.exs app/mix.lock* ./
COPY app/config ./config
RUN mix deps.get --only prod && mix deps.compile

COPY app/priv ./priv
COPY app/lib ./lib
COPY app/assets ./assets
RUN mix assets.setup && mix assets.deploy && mix compile && mix release

FROM docker.io/library/ubuntu:24.04 AS runtime

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      libgomp1 \
      libncurses6 \
      libstdc++6 \
      libvulkan1 \
      locales \
      mesa-vulkan-drivers \
      python3 \
      python3-venv \
      vulkan-tools \
    && sed -i 's/# en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen \
    && rm -rf /var/lib/apt/lists/*

ENV LANG=en_US.UTF-8
ENV LANGUAGE=en_US:en
ENV LC_ALL=en_US.UTF-8

RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir "huggingface_hub>=0.27" "pillow>=10"
ENV PATH="/opt/venv/bin:$PATH"

COPY --from=sd-builder /src/build/bin/sd-server /usr/local/bin/sd-server

WORKDIR /app
COPY --from=elixir-builder /app/_build/prod/rel/studio /app
COPY scripts /app/scripts
COPY start.sh /app/start.sh
RUN chmod 0755 /app/start.sh

EXPOSE 4000
CMD ["/app/start.sh"]
