# Minutes on a server, with Clerk for signing in. On your own computer, use Minutes.cmd or Minutes.command instead.
FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home app
WORKDIR /app
COPY requirements*.txt ./
RUN --mount=type=cache,target=/root/.cache/pip pip install --disable-pip-version-check --timeout 60 --retries 10 -r requirements.txt -r requirements-transcripts.txt -r requirements-server.txt
COPY minutes minutes
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 MINUTES_HOSTED=1 MINUTES_DATA=/data/minutes
EXPOSE 3000
# A mounted disk belongs to root, so claim one folder on it, then give up root for good.
CMD ["sh", "-c", "mkdir -p $MINUTES_DATA && chown app:app $MINUTES_DATA && exec setpriv --reuid=app --regid=app --clear-groups --no-new-privs python -m minutes --port 3000"]
