# The app for the server: gunicorn in front of Flask, and the SQLite file in
# /data, a volume that outlives the container. compose.prod.yml also runs
# this image as the daily refresh (refresh_daily.py).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/jobs.db \
    TZ=Europe/Amsterdam

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Not root: the app fetches pages from any address it is given.
RUN useradd --system --uid 10001 jobber && install -d -o jobber /data
USER jobber
VOLUME /data

EXPOSE 8000
CMD ["gunicorn", "-w", "2", "--timeout", "120", "-b", "0.0.0.0:8000", "app:app"]
