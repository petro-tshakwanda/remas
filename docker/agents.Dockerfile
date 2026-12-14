FROM python:3.11-slim
WORKDIR /app
COPY requirements-agents.txt /app/
RUN pip install --no-cache-dir -r requirements-agents.txt
COPY remas/ /app/remas/
COPY config/ /app/config/
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "remas.run"]
