FROM python:3.12-alpine

WORKDIR /app

RUN apk add --no-cache jq
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bridge.py /app/bridge.py
COPY output.py /app/output.py
COPY reporting.py /app/reporting.py
COPY management.py /app/management.py
COPY run.sh /run.sh

RUN chmod +x /run.sh

CMD ["/run.sh"]
