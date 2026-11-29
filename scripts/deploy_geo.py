#!/usr/bin/env python3
"""geo.zs-sy.com 远程部署助手（凭据从中心信息目录读取，不写死在仓库里）。

前置：`E:/centerInfo/<服务器>/`（或 `CENTERINFO_DIR` 指定的目录）里放着
`*_ed25519` 私钥和 `*_password.txt`（私钥口令）。默认主机为 `geo.zs-sy.com`，
凭据目录默认按主机名命名；如目录名与主机名不一致，用 `CENTERINFO_DIR` 指定。

用法：
  python scripts/deploy_geo.py exec  "df -h /"
  python scripts/deploy_geo.py shell < 脚本.sh
  python scripts/deploy_geo.py put   本地文件 /geomonitor/远端路径
  python scripts/deploy_geo.py putdir 本地目录 /geomonitor/远端目录
  python scripts/deploy_geo.py status                 # 容器/健康/库表概览
  python scripts/deploy_geo.py deploy [--dry-run]     # 同步代码 + 重建 + 重启 + 校验

deploy 只覆盖 MANIFEST 里列的路径；服务器上其他文件（data/、.env、sql/、备份）不动。
"""
from __future__ import annotations

import glob
import hashlib
import os
import posixpath
import sys

import paramiko

HOST = os.environ.get("GEO_HOST", "geo.zs-sy.com")
PORT = int(os.environ.get("GEO_PORT", "22"))
USER = os.environ.get("GEO_USER", "root")
REMOTE_ROOT = os.environ.get("GEO_REMOTE_ROOT", "/geomonitor")
INFO_DIR = os.environ.get("CENTERINFO_DIR", rf"E:/centerInfo/{HOST}")

# 需要与本地保持一致的代码路径（相对项目根）
MANIFEST = [
    "backend/app",
    "admin",
    "frontend",
    "mcp_server",
    "shared",
    "backend/requirements.txt",
    "Dockerfile",
    "docker-compose.yml",
]
SKIP_DIRS = {"__pycache__", "node_modules", ".git"}
SKIP_EXT = {".pyc", ".bak"}


def _read_creds() -> tuple[str, str]:
    keys = glob.glob(os.path.join(INFO_DIR, "*_ed25519"))
    pwd_files = glob.glob(os.path.join(INFO_DIR, "*_password.txt"))
    if not keys:
        raise SystemExit(f"找不到私钥：{INFO_DIR}/*_ed25519")
    passphrase = ""
    if pwd_files:
        passphrase = open(pwd_files[0], encoding="utf-8").read().strip()
    return keys[0], passphrase


def connect() -> paramiko.SSHClient:
    key, passphrase = _read_creds()
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, PORT, USER, key_filename=key, passphrase=passphrase,
              timeout=20, banner_timeout=20, auth_timeout=20,
              look_for_keys=False, allow_agent=False)
    return c


def run(c, cmd, timeout=900):
    _in, out, err = c.exec_command(cmd, timeout=timeout)
    o = out.read().decode("utf-8", "replace")
    e = err.read().decode("utf-8", "replace")
    return out.channel.recv_exit_status(), o, e


def md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_manifest(root: str):
    """产出 (本地绝对路径, 相对项目根的 posix 路径)。"""
    for item in MANIFEST:
        full = os.path.join(root, item)
        if os.path.isfile(full):
            yield full, item
        elif os.path.isdir(full):
            for cur, dirs, files in os.walk(full):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for f in files:
                    if f.endswith(tuple(SKIP_EXT)):
                        continue
                    p = os.path.join(cur, f)
                    yield p, os.path.relpath(p, root).replace("\\", "/")


def deploy(dry_run: bool = False) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    local = {rel: p for p, rel in iter_manifest(root)}
    c = connect()
    try:
        sftp = c.open_sftp()
        changed, same = [], 0
        for rel, p in sorted(local.items()):
            remote = posixpath.join(REMOTE_ROOT, rel)
            try:
                rsize = sftp.stat(remote).st_size
                is_same = rsize == os.path.getsize(p) and md5(p) == _remote_md5(sftp, remote)
            except IOError:
                is_same = False
            if is_same:
                same += 1
            else:
                changed.append(rel)
        print(f"文件总计 {len(local)}：一致 {same}，需上传 {len(changed)}")
        for rel in changed:
            print("   ↑", rel)
        if dry_run or not changed:
            return 0
        for rel in changed:
            remote = posixpath.join(REMOTE_ROOT, rel)
            _mkdirs(sftp, posixpath.dirname(remote))
            sftp.put(local[rel], remote)
        sftp.close()
        print("上传完成，开始重建镜像…")
        code, out, err = run(c, f"cd {REMOTE_ROOT} && docker compose build geomonitor-api 2>&1 | tail -5")
        print(out.strip())
        if code != 0:
            print(err[-800:], file=sys.stderr)
            return code
        print("重启容器…")
        code, out, err = run(c, f"cd {REMOTE_ROOT} && docker compose up -d geomonitor-api 2>&1 | tail -6")
        print(out.strip())
        code, out, err = run(c, "sleep 12; docker logs --tail 12 geomonitor-api 2>&1")
        print(out.strip())
        code, out, err = run(c, "curl -s -o /dev/null -w 'health=%{http_code}\\n' "
                                "--max-time 15 https://geo.zs-sy.com/api/health; "
                                "curl -s -o /dev/null -w 'admin=%{http_code}\\n' "
                                "--max-time 15 https://geo.zs-sy.com/admin/")
        print(out.strip())
        return 0
    finally:
        c.close()


def _remote_md5(sftp, remote: str) -> str:
    with sftp.open(remote, "rb") as f:
        h = hashlib.md5()
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
        return h.hexdigest()


def _mkdirs(sftp, path: str):
    cur = ""
    for part in path.strip("/").split("/"):
        cur += "/" + part
        try:
            sftp.stat(cur)
        except IOError:
            sftp.mkdir(cur)


def status(c):
    cmd = (
        "echo '--- 容器 ---'; docker ps --filter name=geomonitor --format '{{.Names}} | {{.Status}}';"
        "echo '--- 健康 ---'; "
        "curl -s -o /dev/null -w 'https=%{http_code}\\n' --max-time 10 https://geo.zs-sy.com/api/health;"
        "docker exec geomonitor-api python -c \"import urllib.request;"
        "print('internal=' + str(urllib.request.urlopen('http://127.0.0.1:8088/api/health', timeout=5).status))\";"
        "echo '--- 库表 ---'; docker exec geomonitor-api python -c "
        "\"import sys; sys.path.insert(0,'/app/backend'); "
        "from sqlalchemy import inspect; from app.database import engine; "
        "t=inspect(engine).get_table_names(); "
        "print('tables=%d mcp_tokens=%s' % (len(t), 'mcp_tokens' in t))\""
    )
    code, out, err = run(c, cmd)
    print(out.strip())


def main() -> int:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    mode = sys.argv[1]
    if mode == "deploy":
        return deploy(dry_run="--dry-run" in sys.argv)
    c = connect()
    try:
        if mode == "exec":
            code, out, err = run(c, sys.argv[2])
            sys.stdout.write(out)
            if err.strip():
                sys.stderr.write(err)
            return code
        if mode == "shell":
            code, out, err = run(c, sys.stdin.read())
            sys.stdout.write(out)
            if err.strip():
                sys.stderr.write(err)
            return code
        if mode == "status":
            status(c)
            return 0
        if mode == "put":
            sftp = c.open_sftp()
            _mkdirs(sftp, posixpath.dirname(sys.argv[3]))
            sftp.put(sys.argv[2], sys.argv[3])
            print("put ok:", sys.argv[3], sftp.stat(sys.argv[3]).st_size, "bytes")
            sftp.close()
            return 0
        if mode == "putdir":
            sftp = c.open_sftp()
            base, remote = sys.argv[2], sys.argv[3]
            n = 0
            for cur, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                rel = os.path.relpath(cur, base).replace("\\", "/")
                rdir = remote if rel == "." else remote.rstrip("/") + "/" + rel
                _mkdirs(sftp, rdir)
                for f in files:
                    if f.endswith(tuple(SKIP_EXT)):
                        continue
                    sftp.put(os.path.join(cur, f), rdir.rstrip("/") + "/" + f)
                    n += 1
            print(f"putdir ok: {n} files -> {remote}")
            sftp.close()
            return 0
        raise SystemExit("unknown mode: " + mode)
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
