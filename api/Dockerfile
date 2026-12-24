FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir --upgrade pip
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# See more options at https://fastapi.tiangolo.com/deployment/docker/
# Migrations first (ADR 0006): the user store schema is current before the web server starts.
CMD ["sh", "-c", "alembic upgrade head && exec fastapi run app/main.py --port 8000 --workers 1 --proxy-headers"]
