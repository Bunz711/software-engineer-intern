FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY q1_api ./q1_api
COPY data/account_applications.csv ./seed/account_applications.csv

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--app-dir", "q1_api", "--host", "0.0.0.0", "--port", "8000"]
