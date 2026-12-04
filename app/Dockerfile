FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt
COPY pytest.ini schema.sql ./
COPY promo ./promo
COPY tests ./tests
RUN useradd --system --no-create-home app
USER app
EXPOSE 8000
CMD ["uvicorn", "promo.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
