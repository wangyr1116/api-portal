FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY static ./static
COPY sql ./sql
COPY scripts ./scripts
COPY init_db.py .
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8010"]
