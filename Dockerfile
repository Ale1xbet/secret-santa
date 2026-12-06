FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY secret_santa.py telegram_api.py ./

USER 10001:10001
CMD ["python", "secret_santa.py", "--db", "/data/santa.sqlite3"]
