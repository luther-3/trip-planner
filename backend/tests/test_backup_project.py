import hashlib
import sqlite3

import pytest

from scripts.backup_project import create, restore, verify


def source(tmp_path):
    data = tmp_path / 'source'
    data.mkdir()
    asset = data / 'hotel-assets' / 'original.png'
    asset.parent.mkdir()
    asset.write_bytes(b'original-image')
    db = data / 'trip.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE hotel_list_assets(relative_path TEXT,sha256 TEXT)')
        conn.execute('INSERT INTO hotel_list_assets VALUES (?,?)', ('original.png', hashlib.sha256(asset.read_bytes()).hexdigest()))
        conn.execute('CREATE TABLE jobs(status TEXT)')
    return db, asset


def test_roundtrip_and_no_overwrite(tmp_path):
    db, asset = source(tmp_path)
    backup = tmp_path / 'backup'
    create(db, backup)
    restored = tmp_path / 'restored'
    restore(backup, restored)
    assert (restored / 'hotel-assets' / 'original.png').read_bytes() == asset.read_bytes()
    with pytest.raises(ValueError):
        restore(backup, restored)
    with pytest.raises(ValueError):
        create(db, backup)
    (backup / 'data/hotel-assets/original.png').write_bytes(b'tampered')
    with pytest.raises(ValueError):
        verify(backup)


def test_missing_assets_and_active_jobs_are_not_backed_up(tmp_path):
    db, asset = source(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO jobs VALUES ('leased')")
    with pytest.raises(ValueError):
        create(db, tmp_path / 'active')
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM jobs')
    asset.unlink()
    with pytest.raises(ValueError):
        create(db, tmp_path / 'missing')
    assert not (tmp_path / 'missing').exists()


def test_git_bundle_preserves_committed_history_only(tmp_path):
    import subprocess

    db, _ = source(tmp_path)
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Backup Test'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'backup@example.invalid'], check=True)
    (repo / 'committed.txt').write_text('committed', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', 'committed.txt'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'fixture'], check=True, capture_output=True)
    (repo / 'local.env').write_text('not exported', encoding='utf-8')
    backup = tmp_path / 'bundle-backup'
    manifest = create(db, backup, repo)
    assert 'local.env' in manifest['git_worktree_status']
    cloned = tmp_path / 'cloned'
    subprocess.run(['git', 'clone', str(backup / 'code.bundle'), str(cloned)], check=True, capture_output=True)
    assert (cloned / 'committed.txt').read_text() == 'committed'
    assert not (cloned / 'local.env').exists()
