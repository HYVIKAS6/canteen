web: python -m flask --app run init-db && python -m flask --app run seed-demo && python -m flask --app run setup-admin && gunicorn --bind 0.0.0.0:$PORT --workers 2 --timeout 45 run:app
