FROM docker.io/rocm/pytorch:rocm6.3_ubuntu22.04_py3.10_pytorch_release_2.4.0

WORKDIR /app
RUN pip install --no-cache-dir "gradio>=5,<6"
COPY app.py /app/app.py

EXPOSE 7860
CMD ["python3", "app.py"]
