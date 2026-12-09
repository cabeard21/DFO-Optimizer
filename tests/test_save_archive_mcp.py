import json
from io import BytesIO
import sqlite3

import pytest

from dfo_save_archive import mcp_server
from dfo_save_archive.mcp_server import SaveReader, make_app, mcp_health


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "archives.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE revisions(hash TEXT, character_key TEXT, name TEXT, saved_ms INTEGER, snapshot TEXT);
            CREATE TABLE sightings(device TEXT, slot TEXT, hash TEXT, archived_ms INTEGER);
            CREATE TABLE devices(id TEXT, last_scan_ms INTEGER, status TEXT);
            INSERT INTO devices VALUES ('pc', 1000, 'ok'), ('deck', 800, 'offline');
        """)
    return path


def add(path, revision, key, name, saved_ms, device, archived_ms):
    snapshot = {"observations": {"stats": {"intelligence": 80}, "resources": {"magicka": 30}},
                "gear": {"items": [{"instance_id": f"item-{i}", "item": {"equipSlot": 1} if i == 0 else {}}
                                   for i in range(3)]},
                "provenance": {"resource_scope": "saved_without_online_bonuses"}}
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO revisions VALUES (?, ?, ?, ?, ?)",
                           (revision, key, name, saved_ms, json.dumps(snapshot)))
        connection.execute("INSERT INTO sightings VALUES (?, 'SAVE0', ?, ?)", (device, revision, archived_ms))


def test_latest_is_saved_time_not_arrival_and_inventory_is_paged(archive):
    add(archive, "new", "realm:mage", "Mage", 200, "deck", 210)
    add(archive, "old", "realm:mage", "Mage", 100, "pc", 300)
    reader = SaveReader(archive)
    result = reader.get_latest_save("mAGE", inventory_offset=1, inventory_limit=1)
    assert result["revision_hash"] == "new"
    assert result["sightings"] == [{"device": "deck", "slot": "SAVE0", "archived_ms": 210}]
    assert result["devices"][0] == {"id": "deck", "last_scan_ms": 800, "status": "offline"}
    assert result["observations"]["resources"]["magicka"] == 30
    assert result["resource_scope"] == "saved_without_online_bonuses"
    assert result["inventory"]["items"][0]["instance_id"] == "item-1"
    assert result["inventory"]["next_offset"] == 2
    assert result["equipped"][0]["instance_id"] == "item-0"


def test_names_and_save_timestamp_ties_are_explicit(archive):
    add(archive, "a", "game:a", "Mage", 200, "deck", 300)
    add(archive, "b", "game:b", "Mage", 300, "pc", 400)
    add(archive, "c", "game:a", "Mage", 200, "pc", 500)
    reader = SaveReader(archive)
    assert reader.get_latest_save("Mage")["status"] == "ambiguous_character"
    result = reader.get_latest_save("game:a")
    assert result["status"] == "ambiguous_latest_save"
    assert [row["revision_hash"] for row in result["candidates"]] == ["a", "c"]
    assert reader.get_latest_save("missing")["status"] == "character_not_found"
    assert [row["id"] for row in reader.list_characters()["characters"]] == ["game:a", "game:b"]


def test_expected_revision_detects_inconsistent_pagination(archive):
    add(archive, "new", "game:a", "Mage", 200, "deck", 300)
    reader = SaveReader(archive)
    assert reader.get_latest_save("game:a", expected_revision="old")["status"] == "snapshot_changed"
    with pytest.raises(ValueError):
        reader.get_latest_save("game:a", inventory_limit=200)
    with pytest.raises(ValueError):
        reader.list_characters(offset=-1)


def test_streamable_http_requires_bearer_and_allowed_host(archive):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    add(archive, "new", "game:a", "Mage", 200, "deck", 300)
    headers = {"Authorization": "Bearer secret", "Accept": "application/json, text/event-stream"}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(make_app(archive, "secret"), base_url="http://mcp:8765") as client:
        assert client.post("/mcp", json=call).status_code == 401
        assert client.post("/mcp", headers={**headers, "Authorization": "Bearer wrong"}, json=call).status_code == 401
        assert client.post("/mcp", headers=[*headers.items(), ("Authorization", "Bearer secret")],
                           json=call).status_code == 401
        assert client.post("/mcp", headers={**headers, "Host": "unexpected"}, json=call).status_code == 421
        assert client.post("/mcp", headers={**headers, "Origin": "https://unexpected"}, json=call).status_code == 403
        response = client.post("/mcp", headers=headers, json=call)
        assert response.status_code == 200
        tools = response.json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == {"get_latest_save", "list_characters"}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
        query = {**call, "method": "tools/call", "params": {
            "name": "get_latest_save", "arguments": {"character": "game:a"}}}
        result = client.post("/mcp", headers=headers, json=query).json()["result"]
        assert result["structuredContent"]["revision_hash"] == "new"


def test_mcp_health_uses_file_bearer_and_checks_initialize(tmp_path, monkeypatch):
    secret = tmp_path / "credential"
    secret.write_text("local-secret\n", encoding="utf-8")
    monkeypatch.setenv("DFO_MCP_TOKEN_FILE", str(secret))

    def initialize(request, *, timeout):
        assert request.get_header("Authorization") == "Bearer local-secret"
        assert json.loads(request.data)["method"] == "initialize"
        assert timeout == 3
        return BytesIO(b'{"result":{"serverInfo":{"name":"Daggerfall Saves"}}}')

    monkeypatch.setattr(mcp_server, "urlopen", initialize)
    mcp_health()
    secret.write_text("Bearer incorrect-format", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid private Daggerfall MCP bearer"):
        mcp_health()


def test_reading_absent_archive_does_not_create_sqlite_file(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError, match="archive is unavailable"):
        SaveReader(path).list_characters()
    assert not path.exists()
