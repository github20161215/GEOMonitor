#!/usr/bin/env bash
set -euo pipefail

cd /geomonitor
umask 077
mkdir -p data

if [ ! -f .env ]; then
    db_password="$(openssl rand -hex 24)"
    db_root_password="$(openssl rand -hex 24)"
    printf 'DB_PASSWORD=%s\nDB_ROOT_PASSWORD=%s\n' \
        "$db_password" "$db_root_password" > .env
fi

docker compose up -d --build

ready=0
for _ in $(seq 1 60); do
    if docker exec geomonitor-api python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/api/health', timeout=4)" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 3
done
if [ "$ready" -ne 1 ]; then
    docker compose ps
    docker compose logs --tail=100 geomonitor-api
    exit 1
fi

if [ ! -f .admin_initial_password ]; then
    admin_password="$(openssl rand -base64 24 | tr -d '\n')"
    password_hash="$(
        printf 'answerbit:%s' "$admin_password" \
            | sha256sum \
            | cut -d' ' -f1
    )"
    db_password="$(
        sed -n 's/^DB_PASSWORD=//p' .env
    )"
    docker exec -e MYSQL_PWD="$db_password" geomonitor-db \
        mysql -uanswerbit answerbit_geo \
        -e "UPDATE admin_users SET password_hash='$password_hash' WHERE username='admin';"
    printf '%s\n' "$admin_password" > .admin_initial_password
    chmod 0600 .admin_initial_password
fi

bash deploy/apply-nginx.sh

curl --http1.1 -fsS https://geo.zs-sy.com/api/health
printf '\nDeployment ready: https://geo.zs-sy.com/\n'
