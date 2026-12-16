#!/bin/bash
echo "Starting earkweb ..."
source ./venv/bin/activate
exec uwsgi --ini earkweb.ini
