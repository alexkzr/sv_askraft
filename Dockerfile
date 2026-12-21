FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN install -d -o 10001 -g 10001 /var/lib/quiz
COPY --chown=10001:10001 quiz ./quiz

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "quiz.api:application", "--factory", "--host", "0.0.0.0", "--ws", "websockets-sansio", "--forwarded-allow-ips", "172.30.82.1", "--no-access-log"]
