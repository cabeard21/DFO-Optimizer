"""Private, read-only MCP projection of saved Daggerfall observations."""

from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.request import Request, urlopen

from .archive import reader as open_archive_reader


PORT = 8765
MAX_PAGE = 100
MAX_RESPONSE_BYTES = 1024 * 1024
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}")


class SaveReader:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _read(self):
        try:
            with open_archive_reader(self.path) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                yield connection
        except sqlite3.Error:
            raise ValueError("The save archive is unavailable") from None

    def list_characters(self, offset=0, limit=50):
        _validate_page(offset, limit)
        with self._read() as connection:
            rows = connection.execute("""
                WITH latest AS (
                    SELECT character_key, name, saved_ms, ROW_NUMBER() OVER (
                        PARTITION BY character_key ORDER BY saved_ms DESC, hash
                    ) AS row_number
                    FROM revisions
                )
                SELECT character_key AS id, name, saved_ms AS latest_saved_ms FROM latest
                WHERE row_number = 1 ORDER BY id LIMIT ? OFFSET ?
            """, (limit + 1, offset)).fetchall()
            return {"characters": [dict(row) for row in rows[:limit]],
                    "next_offset": offset + limit if len(rows) > limit else None,
                    "devices": _devices(connection)}

    def get_latest_save(self, character, inventory_offset=0, inventory_limit=40, expected_revision=None):
        _validate_page(inventory_offset, inventory_limit)
        if not character or len(character) > 512 or (expected_revision and len(expected_revision) > 128):
            raise ValueError("Supply a valid character name or ID and optional archive revision hash")
        with self._read() as connection:
            devices = _devices(connection)
            ids = _character_ids(connection, character)
            if len(ids) != 1:
                status = "ambiguous_character" if ids else "character_not_found"
                return {"status": status, "character_ids": ids[:MAX_PAGE], "devices": devices}
            latest = _latest(connection, ids[0])
            if len(latest) != 1:
                return {"status": "ambiguous_latest_save", "character_id": ids[0],
                        "candidates": [{**dict(row), "sightings": _sightings(connection, row["revision_hash"])}
                                       for row in latest], "devices": devices}
            revision = dict(latest[0])
            revision_hash = revision["revision_hash"]
            if expected_revision is not None and expected_revision != revision_hash:
                return {"status": "snapshot_changed", **revision, "devices": devices}
            raw = connection.execute("SELECT snapshot FROM revisions WHERE hash = ?", (revision_hash,)).fetchone()[0]
            result = {"status": "ok", **revision, "sightings": _sightings(connection, revision_hash),
                      "devices": devices, **_project(json.loads(raw), inventory_offset, inventory_limit)}
        if len(json.dumps(result, ensure_ascii=True).encode("ascii")) > MAX_RESPONSE_BYTES:
            raise ValueError("The saved response exceeds the size limit. Try a smaller inventory_limit.")
        return result


def _validate_page(offset, limit):
    if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
        raise ValueError("Offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"Page size must be between 1 and {MAX_PAGE}")


def _devices(connection):
    return [dict(row) for row in connection.execute("SELECT id, last_scan_ms, status FROM devices ORDER BY id")]


def _character_ids(connection, character):
    if connection.execute("SELECT 1 FROM revisions WHERE character_key = ? LIMIT 1", (character,)).fetchone():
        return [character]
    if character.startswith("game:"):
        return [row[0] for row in connection.execute("""
            SELECT DISTINCT character_key FROM revisions
            WHERE json_extract(snapshot, '$.observations.character_id') = ?
            ORDER BY character_key LIMIT ?
        """, (character[5:], MAX_PAGE))]
    name = character.casefold()
    rows = connection.execute("SELECT DISTINCT character_key, name FROM revisions ORDER BY character_key")
    return list(dict.fromkeys(row["character_key"] for row in rows if row["name"].casefold() == name))


def _latest(connection, character):
    return connection.execute("""
        SELECT hash AS revision_hash, character_key AS character_id, name, saved_ms
        FROM revisions WHERE character_key = ? AND saved_ms = (
            SELECT MAX(saved_ms) FROM revisions WHERE character_key = ?
        ) ORDER BY hash LIMIT ?
    """, (character, character, MAX_PAGE)).fetchall()


def _sightings(connection, revision):
    return [dict(row) for row in connection.execute("""
        SELECT device, slot, archived_ms FROM sightings WHERE hash = ?
        ORDER BY archived_ms, device, slot
    """, (revision,))]


def _project(snapshot, offset, limit):
    gear = snapshot.get("gear", {})
    items = gear.get("items", [])
    provenance = snapshot.get("provenance", {})
    return {
        "caster": snapshot.get("caster", {}),
        "progression": snapshot.get("progression", {}),
        "observations": snapshot.get("observations", {}),
        "equipment": {key: gear.get(key) for key in ("race_id", "gender", "career")},
        "equipped": [row for row in items if row["item"].get("equipSlot") is not None],
        "inventory": {"items": items[offset:offset + limit], "total": len(items),
                      "next_offset": offset + limit if offset + limit < len(items) else None},
        "save_name": provenance.get("save_name"),
        "game_minutes": provenance.get("game_minutes"),
        "realm_copy": provenance.get("realm_copy", False),
        "resource_scope": provenance.get("resource_scope"),
    }


def _token():
    path = os.environ.get("DFO_MCP_TOKEN_FILE")
    if not path:
        raise ValueError("Set DFO_MCP_TOKEN_FILE to the private Daggerfall MCP bearer file")
    try:
        with Path(path).open(encoding="utf-8") as stream:
            contents = stream.read(1025)
    except (OSError, UnicodeError):
        raise ValueError("Cannot read the private Daggerfall MCP bearer") from None
    token = contents.strip()
    if len(contents) > 1024 or not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Invalid private Daggerfall MCP bearer")
    return token


def make_app(db_path, token):
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
    from starlette.datastructures import Headers
    from starlette.responses import Response

    reader = SaveReader(db_path)
    server = FastMCP(
        "Daggerfall Saves", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"mcp:{PORT}", f"localhost:{PORT}", f"127.0.0.1:{PORT}"], allowed_origins=[]),
    )
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=annotations)
    def list_characters(offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """List archived character names and stable IDs with the latest saved time and device scan status."""
        return reader.list_characters(offset, limit)

    @server.tool(annotations=annotations)
    def get_latest_save(character: str, inventory_offset: int = 0, inventory_limit: int = 40,
                        expected_revision: str | None = None) -> dict[str, Any]:
        """Read the newest archived save across both devices by character ID or unique name.

        Saved times are local slot timestamps in Unix milliseconds. Resources are saved snapshot values. Pass the returned
        revision hash as expected_revision when requesting another inventory page.
        """
        return reader.get_latest_save(character, inventory_offset, inventory_limit, expected_revision)

    app = server.streamable_http_app()
    expected = f"Bearer {token}".encode("ascii")

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            authorization = Headers(scope=scope).getlist("authorization")
            if len(authorization) != 1 or not hmac.compare_digest(authorization[0].encode("latin-1"), expected):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await app(scope, receive, send)

    return authenticated


def serve(db_path):
    import uvicorn

    uvicorn.run(make_app(db_path, _token()), host="0.0.0.0", port=PORT, access_log=False)


def mcp_health(db_path=None):
    if db_path is not None:
        with open_archive_reader(db_path) as db:
            db.execute("SELECT revisions.hash FROM revisions, sightings, devices LIMIT 0")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "daggerfall-healthcheck", "version": "1"},
    }}
    request = Request(f"http://127.0.0.1:{PORT}/mcp", data=json.dumps(payload).encode(), headers={
        "Authorization": f"Bearer {_token()}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    with urlopen(request, timeout=3) as response:
        result = json.load(response).get("result", {})
    if result.get("serverInfo", {}).get("name") != "Daggerfall Saves":
        raise ValueError("Daggerfall MCP initialize failed")
