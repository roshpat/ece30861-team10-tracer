FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tracer ./tracer
COPY contracts ./contracts
COPY fixtures ./fixtures
RUN useradd --create-home tracer && mkdir -p /data && chown tracer:tracer /data
USER tracer
ENV TRACER_DB_PATH=/data/tracer.sqlite3
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "tracer.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
