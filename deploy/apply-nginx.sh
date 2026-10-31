#!/usr/bin/env bash
set -euo pipefail

conf_dir=/opt/cashregister/deploy/docker/nginx/conf.d
domain_file="$conf_dir/geo.zs-sy.com.conf"
include_line='include /etc/nginx/conf.d/geomonitor-locations.inc;'
disabled_locations=$'    location = /geomonitor { return 404; }\n\n    location ^~ /geomonitor/ { return 404; }\n\n'

install -m 0644 /geomonitor/deploy/geo.zs-sy.com.conf "$domain_file"

python3 - "$conf_dir" "$include_line" "$disabled_locations" <<'PY'
from pathlib import Path
import shutil
import sys

conf_dir = Path(sys.argv[1])
include_line = sys.argv[2]
disabled_locations = sys.argv[3]

for name in ("shop-ssl.conf", "zssy-ssl.conf"):
    path = conf_dir / name
    text = path.read_text(encoding="utf-8")
    updated = text.replace(f"    {include_line}\n\n", "")
    updated = updated.replace(f"    {include_line}\n", "")
    if "location ^~ /geomonitor/" not in updated:
        https_start = updated.find("listen 443 ssl")
        if https_start < 0:
            raise SystemExit(f"443 server block not found in {path}")
        location_start = updated.find("    location / {", https_start)
        if location_start < 0:
            raise SystemExit(f"root location not found in {path}")
        updated = (
            updated[:location_start]
            + disabled_locations
            + updated[location_start:]
        )
    if updated == text:
        continue
    backup = path.with_suffix(path.suffix + ".bak-geo-domain")
    shutil.copy2(path, backup)
    path.write_text(updated, encoding="utf-8")
PY

docker cp "$domain_file" cr-nginx:/etc/nginx/conf.d/geo.zs-sy.com.conf
docker cp "$conf_dir/shop-ssl.conf" cr-nginx:/etc/nginx/conf.d/shop-ssl.conf
docker cp "$conf_dir/zssy-ssl.conf" cr-nginx:/etc/nginx/conf.d/zssy-ssl.conf

if ! docker exec cr-nginx nginx -t; then
    for name in shop-ssl.conf zssy-ssl.conf; do
        backup="$conf_dir/$name.bak-geo-domain"
        if [ -f "$backup" ]; then
            cp -p "$backup" "$conf_dir/$name"
            docker cp "$backup" "cr-nginx:/etc/nginx/conf.d/$name"
        fi
    done
    docker exec cr-nginx rm -f /etc/nginx/conf.d/geo.zs-sy.com.conf
    exit 1
fi

rm -f "$conf_dir/geomonitor-locations.inc"
docker exec cr-nginx rm -f /etc/nginx/conf.d/geomonitor-locations.inc
docker exec cr-nginx nginx -s reload
