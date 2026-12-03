FROM python:3.13-slim

WORKDIR /app
RUN mkdir -p /data && chown 10001:10001 /data
COPY server.py .
USER 10001:10001

EXPOSE 8765
CMD ["python", "-B", "server.py", "--bind", "0.0.0.0", "--port", "8765", "--db", "/data/notes.sqlite3"]
