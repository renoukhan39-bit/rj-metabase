FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir /data && chown 10001 /data
COPY *.py *.html *.js *.css ./
RUN python -m compileall -q .
USER 10001
EXPOSE 8093
CMD ["python","-B","worker.py"]
