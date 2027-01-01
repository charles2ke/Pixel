from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from pixel import library
from pixel.config import Settings
from tests.conftest import FRIEND, OWNER, jpeg, make_client, sign_in
from tests.test_api import create_album, upload


@pytest.fixture
def owner(settings: Settings) -> Iterator[TestClient]:
    with make_client(settings) as client:
        sign_in(client, OWNER)
        yield client


def test_favourite_ids_endpoint_is_writer_only_and_does_not_scan_library(
    settings: Settings, owner: TestClient, monkeypatch
) -> None:
    album = create_album(owner, "Favourites")
    media = upload(owner, album, "photo.jpg", jpeg()).json()["id"]
    assert owner.put(f"/api/media/{media}/favourite", json={"favourite": True}).status_code == 200

    def unexpected_library_scan(_db):
        raise AssertionError("an IDs-only favourites lookup must not scan albums and media")

    monkeypatch.setattr(library, "_library", unexpected_library_scan)
    response = owner.get("/api/favourites/ids")
    assert response.status_code == 200, response.text
    assert response.json() == {"ids": [media]}

    with make_client(settings) as anonymous:
        assert anonymous.get("/api/favourites/ids").status_code == 401
    with make_client(settings) as reader:
        sign_in(reader, FRIEND)
        assert reader.get("/api/favourites/ids").status_code == 403
