"""Offline data backup/restore. No provider calls and never overwrites a target.

Stop application writers before create. SQLite online backup also captures WAL.
Git bundle contains committed refs only; secret configuration is not exported.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


ASSET_TABLES = {"knowledge_assets": "knowledge-assets", "hotel_import_assets": "hotel-assets", "hotel_list_assets": "hotel-assets"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def connect_readonly(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def references(connection):
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "jobs" in tables and connection.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','leased','retry_wait')").fetchone()[0]:
        raise ValueError("存在活动任务；请等待任务结束并停止服务后备份/恢复")
    result = {}
    for table, root in ASSET_TABLES.items():
        if table in tables:
            for relative, expected in connection.execute(f"SELECT relative_path,sha256 FROM {table}"):
                name = (Path(root) / relative).as_posix()
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    raise ValueError("不安全的资源路径")
                if name in result and result[name] != expected:
                    raise ValueError("同一资源路径存在冲突校验值")
                result[name] = expected
    return result


def verify(folder: Path):
    folder = folder.resolve()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != 1:
        raise ValueError("不支持的备份格式")
    for name, expected in manifest["files"].items():
        path = (folder / name).resolve()
        if not path.is_relative_to(folder) or not path.is_file() or digest(path) != expected:
            raise ValueError(f"文件缺失或校验失败：{name}")
    db = folder / "data" / manifest["database_name"]
    if db.resolve().parent != folder / "data" or db.relative_to(folder).as_posix() not in manifest["files"]:
        raise ValueError("数据库未被校验或路径异常")
    with closing(connect_readonly(db)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("SQLite完整性检查失败")
        for name, expected in references(connection).items():
            key = "data/" + name
            if manifest["files"].get(key) != expected:
                raise ValueError(f"数据库资源引用未覆盖：{name}")
    return manifest


def create(database: Path, destination: Path, repository: Path | None = None):
    database, destination = database.resolve(), destination.resolve()
    if destination.exists() or destination.is_relative_to(database.parent):
        raise ValueError("备份目标必须不存在且位于数据目录之外")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="trip-backup-", dir=destination.parent) as staging:
        stage = Path(staging)
        data = stage / "data"
        data.mkdir()
        with closing(connect_readonly(database)) as source, closing(sqlite3.connect(data / database.name)) as target:
            references(source)
            source.backup(target)
        with closing(connect_readonly(data / database.name)) as snapshot:
            for name, expected in references(snapshot).items():
                original = (database.parent / name).resolve()
                if not original.is_relative_to(database.parent) or not original.is_file() or digest(original) != expected:
                    raise ValueError(f"原始资源缺失或哈希不符：{name}")
                copied = data / name
                copied.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original, copied)
        git_status = None
        if repository is not None:
            git_status = subprocess.check_output(["git", "-C", str(repository), "status", "--porcelain"], text=True)
            subprocess.run(["git", "-C", str(repository), "bundle", "create", str(stage / "code.bundle"), "--all"], check=True, capture_output=True)
        files = {p.relative_to(stage).as_posix(): digest(p) for p in stage.rglob("*") if p.is_file()}
        (stage / "manifest.json").write_text(json.dumps({"format": 1, "database_name": database.name, "files": files, "git_worktree_status": git_status, "note": "代码包仅包含已提交历史；不包含.env/密钥；备份创建期间必须停止写入服务"}, ensure_ascii=False, indent=2), encoding="utf-8")
        verify(stage)
        shutil.copytree(stage, destination)
    return verify(destination)


def restore(backup: Path, destination: Path):
    backup, destination = backup.resolve(), destination.resolve()
    verify(backup)
    if destination.exists() or destination.is_relative_to(backup) or backup.is_relative_to(destination):
        raise ValueError("恢复目标必须是全新且不与备份重叠的目录；禁止覆盖现有数据")
    shutil.copytree(backup / "data", destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("create")
    backup.add_argument("--database", required=True, type=Path)
    backup.add_argument("--destination", required=True, type=Path)
    backup.add_argument("--repository", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("folder", type=Path)
    recover = commands.add_parser("restore")
    recover.add_argument("folder", type=Path)
    recover.add_argument("--destination", required=True, type=Path)
    arguments = parser.parse_args()
    if arguments.command == "create":
        create(arguments.database, arguments.destination, arguments.repository)
    elif arguments.command == "verify":
        verify(arguments.folder)
    else:
        restore(arguments.folder, arguments.destination)
    print("校验通过")
