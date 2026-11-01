"""Export the current MySQL schema and data without requiring mysqldump."""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

import pymysql
from sqlalchemy.engine import make_url


def quote(value: object, connection: pymysql.connections.Connection) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        value = value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat()
    return connection.escape(str(value))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    url = make_url(args.url)
    connection = pymysql.connect(
        host=url.host or "127.0.0.1",
        port=url.port or 3306,
        user=url.username or "root",
        password=url.password or "",
        database=url.database or "answerbit_geo",
        charset="utf8mb4",
        autocommit=True,
    )
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)

    try:
        with connection.cursor() as cursor:
            cursor.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
            tables = [row[0] for row in cursor.fetchall()]
            with output.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write("SET NAMES utf8mb4;\nSET FOREIGN_KEY_CHECKS=0;\n")
                for table in tables:
                    escaped_table = table.replace("`", "``")
                    cursor.execute(f"SHOW CREATE TABLE `{escaped_table}`")
                    create_sql = cursor.fetchone()[1]
                    stream.write(f"\nDROP TABLE IF EXISTS `{escaped_table}`;\n{create_sql};\n")

                    cursor.execute(f"SELECT * FROM `{escaped_table}`")
                    columns = [item[0] for item in cursor.description]
                    column_sql = ",".join(f"`{name.replace('`', '``')}`" for name in columns)
                    rows = cursor.fetchall()
                    for offset in range(0, len(rows), 100):
                        values = []
                        for row in rows[offset : offset + 100]:
                            values.append("(" + ",".join(quote(value, connection) for value in row) + ")")
                        stream.write(
                            f"INSERT INTO `{escaped_table}` ({column_sql}) VALUES\n"
                            + ",\n".join(values)
                            + ";\n"
                        )
                stream.write("\nSET FOREIGN_KEY_CHECKS=1;\n")
    finally:
        connection.close()


if __name__ == "__main__":
    main()
