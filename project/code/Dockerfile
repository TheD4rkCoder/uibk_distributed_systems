# CLARIFICATION: this file was written with an LLM (Claude)
# one image for scheduler, worker and tests, the compose file picks the command
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
