FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY crosstalk ./crosstalk
RUN pip install --no-cache-dir .

ENV CROSSTALK_DB=/data/crosstalk.db \
    CROSSTALK_HOST=0.0.0.0 \
    CROSSTALK_PORT=8700
VOLUME /data
EXPOSE 8700

CMD ["crosstalk", "serve"]
