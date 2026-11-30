"""Read the trial's local, read-only DuckDB snapshot."""

import argparse
import json
from pathlib import Path
import re

import duckdb


def find_companies(path, query):
    query = query.strip().casefold()
    if not query:
        raise ValueError("Company search text is empty")
    pinyin = re.sub(r"[^a-z0-9]", "", query)
    matches = []
    for row in json.loads(path.read_text(encoding="utf-8")):
        name = row["name"].casefold()
        alias = re.sub(r"[^a-z0-9]", "", row["pinyin"].casefold())
        if query in {name, row["code"]} or pinyin and pinyin == alias:
            rank = 0
        elif name.startswith(query) or pinyin and alias.startswith(pinyin):
            rank = 1
        elif query in name or pinyin and pinyin in alias:
            rank = 2
        else:
            continue
        matches.append((rank, row["name"], row["code"], row))
    return [row for *_, row in sorted(matches)[:12]]


def connect(path):
    return duckdb.connect(str(path), read_only=True, config={
        "enable_external_access": False, "autoinstall_known_extensions": False,
        "autoload_known_extensions": False, "threads": 1, "memory_limit": "512MB",
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tables")
    commands.add_parser("sql").add_argument("query")
    commands.add_parser("search").add_argument("text")
    commands.add_parser("company").add_argument("name")
    args = parser.parse_args()

    if args.command == "company":
        print(json.dumps(find_companies(Path(__file__).with_name("companies.json"), args.name), ensure_ascii=False))
        return

    with connect(Path(__file__).with_name("database.duckdb")) as db:
        if args.command == "tables":
            rows = db.execute(
                "SELECT table_name, list(column_name ORDER BY ordinal_position) "
                "FROM information_schema.columns WHERE table_schema = 'main' "
                "GROUP BY table_name ORDER BY table_name"
            ).fetchall()
            result = dict(rows)
        elif args.command == "search":
            term = args.text.strip()
            if not term:
                parser.error("Search text is empty")
            metrics = db.execute(
                "SELECT id, interal_knowladge FROM internal_metrics "
                "WHERE contains(lower(interal_knowladge), lower(?)) ORDER BY id LIMIT 8", [term],
            ).fetchall()
            policies = db.execute(
                'SELECT id, title, left("clearContent", 600) FROM policy_resource '
                'WHERE contains(lower(title), lower(?)) OR contains(lower("clearContent"), lower(?)) '
                'ORDER BY contains(lower(title), lower(?)) DESC, id LIMIT 8', [term, term, term],
            ).fetchall()
            result = {"metric_rules": metrics, "policy_matches_id_title_excerpt": policies}
        else:
            statements = db.extract_statements(args.query)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                parser.error("Provide one read-only SELECT statement")
            cursor = db.execute(args.query)
            rows = cursor.fetchmany(201)
            result = {"columns": [column[0] for column in cursor.description],
                      "rows": rows[:200], "truncated": len(rows) > 200}
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
