"""Regression coverage for durable cleanup after trash operations."""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from gitdb import ConflictError, GitDb, GitDbError
from starlette.testclient import TestClient

from pixel import github as github_api
from pixel import store
from pixel.config import Settings
from tests.conftest import DATA_REPO, OWNER, jpeg, sign_in
from tests.fake_github import FakeGitHub


def _create_media(client: TestClient, filename: str = "photo.jpg") -> tuple[str, str, bytes]:
    album_response = client.post("/api/albums", json={"title": "Cleanup test", "description": ""})
    album_id = str(album_response.json()["id"])
    data = jpeg()
    upload = client.post(
        f"/api/albums/{album_id}/media",
        files={"file": (filename, data, "image/jpeg")},
    )
    return album_id, str(upload.json()["id"]), data


def test_guarded_cleanup_does_not_remove_a_newer_file_after_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "media/album/photo.jpg"

    class Client:
        head = "first-head"
        file_sha = "original-sha"
        trees: list[dict[str, Any]] = []
        patches = 0

        def get_json(self, url: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
            if "/git/commits/" in url:
                return {"tree": {"sha": f"tree-{self.head}"}}
            assert params == {"recursive": "1"}
            assert url.endswith(f"{self.head}%3Amedia%2Falbum")
            return {"tree": [{"path": "photo.jpg", "type": "blob", "sha": self.file_sha}]}

        def request(self, method: str, url: str, *, json: dict[str, Any]) -> "Response":
            if method == "POST" and url.endswith("/git/trees"):
                self.trees.append(json)
                return Response({"sha": "cleanup-tree"})
            if method == "POST" and url.endswith("/git/commits"):
                return Response({"sha": "cleanup-commit"})
            if method == "PATCH" and "/git/refs/heads/" in url:
                self.patches += 1
                self.head = "newer-head"
                self.file_sha = "newer-sha"
                raise ConflictError("branch advanced")
            raise AssertionError(f"unexpected request: {method} {url}")

    class Response:
        def __init__(self, value: dict[str, Any]) -> None:
            self.value = value

        def json(self) -> dict[str, Any]:
            return self.value

    client = Client()

    class Db:
        repo = "owner/repo"
        branch = "main"

        def __init__(self) -> None:
            self.client = client

        def resolve_ref(self, *, refresh: bool) -> str:
            assert refresh
            return client.head

        def at(self, head: str) -> Any:
            return SimpleNamespace(read_ref=head, client=client, repo=self.repo)

    monkeypatch.setattr(github_api.time, "sleep", lambda _seconds: None)

    assert (
        github_api.commit_files(
            Db(),
            {},
            message="pixel: cleanup",
            delete_if_unchanged={path: "original-sha"},
        )
        is None
    )

    assert client.patches == 1
    assert len(client.trees) == 1
    assert client.trees[0]["tree"] == [{"path": path, "mode": "100644", "type": "blob", "sha": None}]


def test_guarded_restore_copy_does_not_overwrite_a_newer_file_after_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "media/album/photo.jpg"

    class Client:
        head = "first-head"
        file_sha: str | None = None
        trees: list[dict[str, Any]] = []
        patches = 0

        def get_json(self, url: str, *, params: dict[str, str] | None = None) -> dict[str, Any]:
            if "/git/commits/" in url:
                return {"tree": {"sha": f"tree-{self.head}"}}
            assert params == {"recursive": "1"}
            files = [{"path": "photo.jpg", "type": "blob", "sha": self.file_sha}] if self.file_sha else []
            return {"tree": files}

        def request(self, method: str, url: str, *, json: dict[str, Any]) -> "Response":
            if method == "POST" and url.endswith("/git/trees"):
                self.trees.append(json)
                return Response({"sha": "restore-tree"})
            if method == "POST" and url.endswith("/git/commits"):
                return Response({"sha": "restore-commit"})
            if method == "PATCH" and "/git/refs/heads/" in url:
                self.patches += 1
                self.head = "newer-head"
                self.file_sha = "newer-sha"
                raise ConflictError("branch advanced")
            raise AssertionError(f"unexpected request: {method} {url}")

    class Response:
        def __init__(self, value: dict[str, Any]) -> None:
            self.value = value

        def json(self) -> dict[str, Any]:
            return self.value

    client = Client()

    class Db:
        repo = "owner/repo"
        branch = "main"

        def __init__(self) -> None:
            self.client = client

        def resolve_ref(self, *, refresh: bool) -> str:
            assert refresh
            return client.head

        def at(self, head: str) -> Any:
            return SimpleNamespace(read_ref=head, client=client, repo=self.repo)

    monkeypatch.setattr(github_api.time, "sleep", lambda _seconds: None)

    with pytest.raises(ConflictError, match="files changed before restore"):
        github_api.commit_files(
            Db(),
            {},
            message="pixel: restore",
            blobs={path: "restored-sha"},
            write_if_unchanged={path: None},
        )

    assert client.patches == 1
    assert len(client.trees) == 1


def test_remove_failure_keeps_original_cleanup_for_later_purge(
    github: tuple[FakeGitHub, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album_id, media_id, data = _create_media(client)
    source = f"media/{album_id}/{media_id}.jpg"
    trash = f"media/_trash/{media_id}.jpg"
    real_commit_files = store.commit_files

    def fail_source_cleanup(*args: Any, **kwargs: Any) -> Any:
        if source in (kwargs.get("delete_if_unchanged") or {}):
            raise GitDbError("simulated source cleanup failure")
        return real_commit_files(*args, **kwargs)

    monkeypatch.setattr(store, "commit_files", fail_source_cleanup)
    response = client.delete(f"/api/media/{media_id}")
    assert response.status_code >= 500
    record = json.loads(state.files(DATA_REPO)[f"data/trash/{media_id}.json"])
    assert record["trashed_cleanup"] == {
        source: store.blob_sha(data),
        trash: store.blob_sha(data),
    }

    monkeypatch.setattr(store, "commit_files", real_commit_files)
    purged = client.post("/api/trash/delete", json={"ids": [media_id]})
    assert purged.json() == {"deleted": 1}
    assert source not in state.files(DATA_REPO) and trash not in state.files(DATA_REPO)


def test_restore_batch_failure_keeps_copied_files_pending_for_purge(
    github: tuple[FakeGitHub, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album_id, media_id, data = _create_media(client)
    assert client.delete(f"/api/media/{media_id}").status_code == 200
    source = f"media/{album_id}/{media_id}.jpg"
    trash = f"media/_trash/{media_id}.jpg"
    real_batch = GitDb.batch

    class FailedBatch:
        def __init__(self, batch: Any) -> None:
            self.batch = batch

        def __getattr__(self, name: str) -> Any:
            return getattr(self.batch, name)

        def commit(self) -> None:
            raise GitDbError("simulated restore metadata failure")

    def fail_restore_batch(db: GitDb, message: str) -> Any:
        batch = real_batch(db, message)
        return FailedBatch(batch) if message.startswith("pixel: restore ") else batch

    monkeypatch.setattr(GitDb, "batch", fail_restore_batch)
    response = client.post("/api/trash/restore", json={"ids": [media_id]})
    assert response.status_code >= 500
    record = json.loads(state.files(DATA_REPO)[f"data/trash/{media_id}.json"])
    assert record["trashed_cleanup"][source] == store.blob_sha(data)
    assert record["trashed_cleanup"][trash] == store.blob_sha(data)
    assert source in state.files(DATA_REPO) and trash in state.files(DATA_REPO)

    monkeypatch.setattr(GitDb, "batch", real_batch)
    purged = client.post("/api/trash/delete", json={"ids": [media_id]})
    assert purged.json() == {"deleted": 1}
    assert source not in state.files(DATA_REPO) and trash not in state.files(DATA_REPO)


def test_album_cleanup_failure_keeps_each_original_pending_for_purge(
    github: tuple[FakeGitHub, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album_response = client.post("/api/albums", json={"title": "Album cleanup", "description": ""})
    album_id = str(album_response.json()["id"])
    data_by_id = {}
    media_ids = []
    for filename, color in (("one.jpg", "red"), ("two.jpg", "blue")):
        data = jpeg(color)
        response = client.post(
            f"/api/albums/{album_id}/media",
            files={"file": (filename, data, "image/jpeg")},
        )
        media_id = str(response.json()["id"])
        media_ids.append(media_id)
        data_by_id[media_id] = data
    source = f"media/{album_id}/{media_ids[0]}.jpg"
    real_commit_files = store.commit_files

    def fail_source_cleanup(*args: Any, **kwargs: Any) -> Any:
        if source in (kwargs.get("delete_if_unchanged") or {}):
            raise GitDbError("simulated album file cleanup failure")
        return real_commit_files(*args, **kwargs)

    monkeypatch.setattr(store, "commit_files", fail_source_cleanup)
    response = client.delete(f"/api/albums/{album_id}?with_media=true")
    assert response.status_code >= 500
    records = state.files(DATA_REPO)
    for media_id in media_ids:
        record = json.loads(records[f"data/trash/{media_id}.json"])
        original = f"media/{album_id}/{media_id}.jpg"
        trashed = f"media/_trash/{media_id}.jpg"
        sha = store.blob_sha(data_by_id[media_id])
        assert record["trashed_cleanup"][original] == sha
        assert record["trashed_cleanup"][trashed] == sha

    monkeypatch.setattr(store, "commit_files", real_commit_files)
    purged = client.post("/api/trash/delete", json={"ids": media_ids})
    assert purged.json() == {"deleted": 2}
    files = state.files(DATA_REPO)
    assert all(f"data/trash/{media_id}.json" not in files for media_id in media_ids)
    assert all(f"media/{album_id}/{media_id}.jpg" not in files for media_id in media_ids)
    assert all(f"media/_trash/{media_id}.jpg" not in files for media_id in media_ids)


def test_restore_refuses_to_overwrite_a_newer_original(
    github: tuple[FakeGitHub, str],
    settings: Settings,
    client: TestClient,
) -> None:
    state, _ = github
    sign_in(client, OWNER)
    album_id, media_id, _ = _create_media(client)
    assert client.delete(f"/api/media/{media_id}").status_code == 200
    source = f"media/{album_id}/{media_id}.jpg"
    newer = jpeg("blue")
    store.commit_files(
        store.open_db(settings, OWNER),
        {source: newer},
        message="test: install a newer original",
    )

    response = client.post("/api/trash/restore", json={"ids": [media_id]})
    assert response.status_code == 409
    assert state.files(DATA_REPO)[source] == newer
    assert f"data/trash/{media_id}.json" in state.files(DATA_REPO)


def test_invalid_cleanup_metadata_aborts_purge(
    settings: Settings,
) -> None:
    with pytest.raises(store.StoreError, match="stored cleanup metadata is invalid"):
        store._pending_cleanup(
            settings,
            {"trashed_cleanup": {"data/albums/private.json": "not-a-git-sha"}},
        )
