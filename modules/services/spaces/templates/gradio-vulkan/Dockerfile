FROM docker.io/library/python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      libvulkan1 \
      mesa-vulkan-drivers \
      vulkan-tools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir "gradio>=5,<6"
COPY app.py /app/app.py

EXPOSE 7860
CMD ["python3", "app.py"]
