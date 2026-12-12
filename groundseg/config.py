"""Runtime configuration.  The team token is never logged or written to the DB.

Token lookup order: $SPACERACE_API_TOKEN, ./.env (SPACERACE_API_TOKEN=...),
then the Authorization header of the local ./mcp.json (both files are gitignored).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _from_dotenv(path: Path) -> str | None:
    if not path.exists():
        return None
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("SPACERACE_API_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _from_mcp_json(path: Path) -> str | None:
    try:
        auth = json.loads(path.read_text())["mcpServers"]["spacerace"]["headers"]["Authorization"]
        return auth.split()[-1]
    except Exception:
        return None


def load_token() -> str:
    tok = os.environ.get("SPACERACE_API_TOKEN") or _from_dotenv(ROOT / ".env") or _from_mcp_json(ROOT / "mcp.json")
    if not tok or not tok.startswith("sr-"):
        raise SystemExit("No team token: set SPACERACE_API_TOKEN or create .env with SPACERACE_API_TOKEN=sr-...")
    return tok


@dataclass(frozen=True)
class Config:
    base_url: str
    token: str
    db_path: Path
    source_tag: str = "daemon"

    @property
    def ws_url(self) -> str:
        return self.base_url.replace("https://", "wss://").replace("http://", "ws://")


def load_config(db_path: str | None = None, source_tag: str = "daemon") -> Config:
    return Config(
        base_url=os.environ.get("SPACERACE_BASE_URL", "https://space-race.durableintel.com").rstrip("/"),
        token=load_token(),
        db_path=Path(db_path or os.environ.get("GROUNDSEG_DB", ROOT / "data" / "groundseg.sqlite3")),
        source_tag=source_tag,
    )


def redact(s: str, token: str) -> str:
    return s.replace(token, "sr-<redacted>") if token else s
