FROM python:3.12-slim
WORKDIR /app
COPY worker.py loadgen.py ./
EXPOSE 8080
CMD ["python3", "/app/worker.py"]
