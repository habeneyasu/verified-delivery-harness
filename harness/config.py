"""Settings for the harness, read once from the environment and a local .env file.

The real environment wins over .env, so the sandbox (which sets $PORT etc.)
needs no file. Tests build Settings(...) directly and never touch os.environ.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PLACEHOLDER_SECRET = "replace-me"


class ConfigError(RuntimeError):
    """A setting is missing or invalid; the server must not start."""


@dataclass(frozen=True)
class Settings:
    secret: str
    port: int = 8000
    public_host: str = ""
    db_path: Path = Path("data/harness.db")
    kill_at_start: bool = False
    kill_file: Path = Path("data/KILL")
    max_clock_skew_s: int = 300  # reject signatures older or newer than this
    deliver_deadline_s: float = 60.0  # the scenario's deadline per delivery (Halden Trail: 120)
    records_dir: Path = Path(".")  # conversations/, products/, deliveries/, ledger/, gate/, RELEASES.md

    def kill_switch_on(self) -> bool:
        """Checked on every call.

        HARNESS_KILL=1 applies from startup; creating the file data/KILL
        applies to a running process without a restart.
        """
        return self.kill_at_start or self.kill_file.exists()


def read_dotenv(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Blank lines and # comments are skipped."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_settings(
    env: Mapping[str, str] | None = None,
    dotenv_path: Path = Path(".env"),
) -> Settings:
    """Build Settings from .env overlaid by the real environment; fail loudly."""
    merged = read_dotenv(dotenv_path)
    merged.update(os.environ if env is None else env)

    secret = merged.get("SIMHOURS_SECRET", "").strip()
    if not secret or secret == PLACEHOLDER_SECRET:
        raise ConfigError(
            "SIMHOURS_SECRET is missing or still the placeholder. "
            "Put the registration secret from Sim Hours in .env."
        )

    try:
        port = int(merged.get("PORT", "8000"))
    except ValueError as exc:
        raise ConfigError(f"PORT must be a number, got {merged.get('PORT')!r}") from exc
    if not 1 <= port <= 65535:
        raise ConfigError(f"PORT must be 1-65535, got {port}")

    db_path = Path(merged.get("HARNESS_DB", "data/harness.db"))
    try:
        deadline = float(merged.get("DELIVER_DEADLINE_S", "60"))
    except ValueError as exc:
        raise ConfigError("DELIVER_DEADLINE_S must be a number of seconds") from exc

    return Settings(
        secret=secret,
        port=port,
        public_host=merged.get("PUBLIC_HOST", "").strip(),
        db_path=db_path,
        kill_at_start=merged.get("HARNESS_KILL", "0").strip() == "1",
        kill_file=db_path.parent / "KILL",
        deliver_deadline_s=deadline,
        records_dir=Path(merged.get("RECORDS_DIR", ".").strip() or "."),
    )
