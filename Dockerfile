FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY ansible_query/ ansible_query/
COPY README.md .

RUN pip install --no-cache-dir .

ENTRYPOINT ["ansible-query"]
