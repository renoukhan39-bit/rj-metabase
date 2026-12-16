FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/* && mkdir /data && chown 10001 /data
COPY briefings.py .
RUN python -m compileall -q .
USER 10001
ENTRYPOINT ["python","-B","briefings.py"]
