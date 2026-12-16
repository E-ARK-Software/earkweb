#!/bin/bash
echo "Starting celery beat ..."
source ./venv/bin/activate
exec celery -A earkweb.celery beat  --loglevel=debug
