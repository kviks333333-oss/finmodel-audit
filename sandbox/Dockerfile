FROM python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30 AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-calc libseccomp2 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir openpyxl==3.1.5 defusedxml==0.7.1 && mkdir -p /runs /opt/research
RUN rmdir /tmp && ln -s /runs/calc-tmp /tmp
COPY execute.py /opt/research/execute.py

FROM python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30
COPY --from=runtime / /jail/
COPY broker.py /opt/broker.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "-I", "/opt/broker.py"]
