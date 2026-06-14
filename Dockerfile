FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV QF635_LOG_FILE=/app/state/logs/qf635.jsonl

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/state/logs

EXPOSE 8052

CMD ["python", "monitoring/dashboard.py"]
