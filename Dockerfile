FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2' \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY app.py config.py gunicorn.conf.py integrations.py jobs.py payments.py processors.py revenue.py security.py storage.py .
COPY migrations/ migrations/
COPY static/ static/
COPY templates/ templates/

USER 65532:65532
CMD ["sh", "-c", "flask --app app migrate && exec gunicorn --config gunicorn.conf.py app:app"]
