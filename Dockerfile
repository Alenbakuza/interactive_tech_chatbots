FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /code

COPY ethekwini_23/requirements.txt /code/ethekwini_23/requirements.txt
COPY dashboard/requirements.txt /code/dashboard/requirements.txt

RUN pip install --no-cache-dir -r ethekwini_23/requirements.txt \
    && pip install --no-cache-dir -r dashboard/requirements.txt

COPY ethekwini_23 /code/ethekwini_23
COPY dashboard /code/dashboard
COPY scripts /code/scripts
COPY docker-entrypoint-secrets.sh /usr/local/bin/docker-entrypoint-secrets.sh

RUN chmod 755 /usr/local/bin/docker-entrypoint-secrets.sh

CMD ["python", "--version"]
