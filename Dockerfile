FROM python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --disable-pip-version-check --no-cache-dir "psycopg[binary]==3.3.10"
COPY . .
CMD ["python", "service.py"]
