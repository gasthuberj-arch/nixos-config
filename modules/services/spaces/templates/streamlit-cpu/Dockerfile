FROM docker.io/library/python:3.11-slim

WORKDIR /app
RUN pip install --no-cache-dir "streamlit>=1.40,<2"
COPY app.py /app/app.py

EXPOSE 7860
CMD ["streamlit", "run", "app.py", "--server.address=0.0.0.0", "--server.port=7860", "--server.headless=true"]
