FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 FINANCE_CLOUD=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py gunicorn.conf.py index.html game.html app.js style.css city-map.jpg ./
CMD ["gunicorn", "-c", "gunicorn.conf.py", "server:application"]
