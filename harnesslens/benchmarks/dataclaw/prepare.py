"""Fetch the pinned DataClawBench release and build its local trial data."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from harnesslens.benchmarks.adapters import sha

ASSETS = ("tasks.jsonl", "references.jsonl", "database.duckdb", "tables.json", "companies.json", "LICENSE")
SOURCE = "GTML-LAB-sysu/DataClaw"
LFS = re.compile(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (\d+)\s*")
PACKAGED_NAME = "dataclaw-116.tar.gz"


def download(url, path):
    subprocess.run(
        ["curl", "--fail", "--location", "--silent", "--show-error", "--retry", "3",
         "--connect-timeout", "20", "--max-time", "600", "--output", str(path), url], check=True,
    )


def write_rows(path, rows):
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def build_company_index(connection, destination):
    from pypinyin import lazy_pinyin

    rows = connection.execute(
        'SELECT DISTINCT "bmCode", "bmCompanyName" FROM company_profile '
        'WHERE "bmCode" IS NOT NULL AND "bmCompanyName" IS NOT NULL ORDER BY 1, 2'
    ).fetchall()
    companies = [{"code": code, "name": name, "pinyin": " ".join(lazy_pinyin(name))}
                 for code, name in rows]
    destination.write_text(json.dumps(companies, ensure_ascii=False), encoding="utf-8")


def source_data(archive, staging, split):
    revision = split["source_revision"]
    selected = set(split["train"] + split["test"])
    tasks, references, csvs = {}, {}, {}
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            prefix = f"DataClaw-{revision}/"
            if not member.isfile() or not member.name.startswith(prefix):
                continue
            name = member.name.removeprefix(prefix)
            if name == "LICENSE":
                (staging / name).write_bytes(bundle.extractfile(member).read())
            elif name.startswith("assets/qa_gold/") and name.endswith(".json"):
                task_id = name.removeprefix("assets/qa_gold/").removesuffix(".json")
                if task_id in selected:
                    row = json.load(bundle.extractfile(member))
                    if task_id in tasks or row["id"] != task_id.rsplit("/", 1)[1]:
                        raise ValueError(f"Unexpected DataClaw task identity: {task_id}")
                    tasks[task_id] = {"task_id": task_id, "question": row["question"]}
                    references[task_id] = {"task_id": task_id, "answer": row["answer"]}
            elif re.fullmatch(r"assets/database/(?:[a-z]+/)?[a-z_]+\.csv", name):
                table = Path(name).stem
                if table in csvs:
                    raise ValueError(f"Duplicate DataClaw table: {table}")
                path = staging / f"{table}.csv"
                with bundle.extractfile(member) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target)
                csvs[table] = (name, path)
    if set(tasks) != selected or len(csvs) != 18:
        raise ValueError("Pinned release does not contain the selected tasks and 18 CSVs")

    def fetch_lfs(item):
        name, path = item
        if path.stat().st_size >= 256:
            return
        pointer = LFS.fullmatch(path.read_bytes())
        if pointer is None:
            return
        download(f"https://media.githubusercontent.com/media/{SOURCE}/{revision}/{name}", path)
        if path.stat().st_size != int(pointer[2]) or sha(path) != pointer[1].decode():
            raise ValueError(f"DataClaw LFS checksum mismatch: {name}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch_lfs, csvs.values()))
    return tasks, references, csvs


def prepare(repo_root, data_root, archive=None):
    from .adapter import verify_assets

    split_path = Path(repo_root) / "configs/dataclaw_split.json"
    split = json.loads(split_path.read_text())
    data_root = Path(data_root).resolve()
    if data_root.exists():
        verify_assets(data_root, split_path)
        return data_root
    packaged = Path(repo_root) / "benchmarks/dataclaw" / PACKAGED_NAME
    data_root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".dataclaw-", dir=data_root.parent) as tmp:
        staging = Path(tmp)
        if archive is None and packaged.is_file():
            checksum = packaged.with_name(packaged.name + ".sha256").read_text().strip()
            if sha(packaged) != checksum:
                raise ValueError("Bundled DataClaw archive checksum mismatch")
            unpack_prepared(packaged, staging)
            verify_assets(staging, split_path)
            staging.rename(data_root)
            return data_root
        import duckdb

        if archive is None:
            archive = staging / "upstream.tar.gz"
            download(f"https://codeload.github.com/{SOURCE}/tar.gz/{split['source_revision']}", archive)
        if sha(archive) != split["source_archive_sha256"]:
            raise ValueError("DataClaw source archive checksum mismatch")
        tasks, references, csvs = source_data(archive, staging, split)
        output = staging / "prepared"
        output.mkdir(mode=0o700)
        write_rows(output / "tasks.jsonl", (tasks[k] for k in sorted(tasks)))
        write_rows(output / "references.jsonl", (references[k] for k in sorted(references)))
        shutil.move(staging / "LICENSE", output / "LICENSE")
        table_index = {}
        with duckdb.connect(str(output / "database.duckdb"), config={"threads": 2}) as db:
            for table, (source, path) in sorted(csvs.items()):
                db.execute(f'CREATE TABLE "{table}" AS SELECT * FROM read_csv(?, header=true, all_varchar=true)', [str(path)])
                table_index[table] = {
                    "source": source.removeprefix("assets/database/"),
                    "rows": db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0],
                }
            build_company_index(db, output / "companies.json")
            db.execute("CHECKPOINT")
        (output / "tables.json").write_text(json.dumps(table_index, indent=2) + "\n")
        receipt = {"split_sha256": sha(split_path), "source_revision": split["source_revision"],
                   "sha256": {name: sha(output / name) for name in ASSETS}}
        (output / "verified-assets.json").write_text(json.dumps(receipt, indent=2) + "\n")
        output.rename(data_root)
    return data_root


def unpack_prepared(archive, directory):
    expected = {*ASSETS, "verified-assets.json"}
    seen = set()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            name = member.name
            if not member.isfile() or name not in expected or name in seen:
                raise ValueError(f"Unexpected member in bundled DataClaw archive: {name}")
            with bundle.extractfile(member) as source, (directory / name).open("xb") as target:
                shutil.copyfileobj(source, target)
            seen.add(name)
    if seen != expected:
        raise ValueError("Bundled DataClaw archive is incomplete")
