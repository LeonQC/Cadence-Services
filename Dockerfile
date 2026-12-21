FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements-*.txt ./
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements-container.txt
RUN pip install --disable-pip-version-check --no-cache-dir prometheus-client==0.23.1 aws-msk-iam-sasl-signer-python==1.0.2
COPY *.py ./
COPY routers/*.py ./routers/
USER 10001:10001
CMD ["python","-m","uvicorn","main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
