"""Shared helpers for the WRDS data pipeline skill.

No credentials are ever printed or persisted by these helpers beyond the
cloud-side ~/.pgpass that PostgreSQL itself requires.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LOCAL_MAX_MB = 250.0
LOCAL_MAX_ROWS = 2_500_000
SAMPLE_ROWS = 1000
COUNT_TIMEOUT_MS = 20_000
INVENTORY_TTL_DAYS = 90
INVENTORY_VERSION = 3
INVENTORY_METHOD = (
    "wrds.list_libraries() access metadata "
    "(schema USAGE and view dependencies), samples excluded"
)
INVENTORY_NAME = ".wrds_inventory.json"

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# credentials
# --------------------------------------------------------------------------- #
def find_env_file() -> Path | None:
    # A project .env overrides the user-level one, which keeps multi-account
    # projects working. With no project file, ~/.env supplies credentials to
    # every project and agent app under the same OS user.
    here = Path.cwd().resolve()
    for base in [here, *here.parents[:4]]:
        candidate = base / ".env"
        if candidate.is_file():
            return candidate
    home = Path.home() / ".env"
    if home.is_file():
        return home
    skill_env = SKILL_DIR / ".env"
    if skill_env.is_file():
        return skill_env
    return None


def load_env() -> dict[str, str]:
    env_path = find_env_file()
    if env_path is None:
        raise SystemExit(
            "No .env found. Create ~/.env with WRDS_USER and WRDS_PASS, "
            "or a project-level .env to override it."
        )
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def credentials(env: dict[str, str] | None = None) -> tuple[str, str]:
    env = env or load_env()
    user = (env.get("WRDS_USER") or env.get("WRDS_USERNAME") or "").strip()
    password = (env.get("WRDS_PASS") or env.get("WRDS_PASSWORD") or "").strip()
    if not user or not password:
        raise SystemExit("WRDS_USER / WRDS_PASS (or WRDS_USERNAME / WRDS_PASSWORD) missing from .env")
    return user, password


def connect():
    import wrds

    user, password = credentials()
    return wrds.Connection(wrds_username=user, wrds_password=password, verbose=False)


# --------------------------------------------------------------------------- #
# cloud ssh
# --------------------------------------------------------------------------- #
def known_hosts_paths() -> list[Path]:
    paths = []
    override = os.environ.get("WRDS_SSH_KNOWN_HOSTS")
    if override:
        paths.append(Path(override).expanduser())
    paths.append(Path.home() / ".ssh" / "known_hosts")
    return [path for path in paths if path.is_file()]


def ssh_client():
    """SSH client that verifies the host key instead of trusting any server."""
    import paramiko

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    for path in known_hosts_paths():
        client.load_host_keys(str(path))
    return client


HOST_KEY_HINT = (
    "Verify the host fingerprint with WRDS support, then trust it once:\n"
    "  ssh-keyscan -t rsa wrds-cloud.wharton.upenn.edu >> ~/.ssh/known_hosts\n"
    "or point WRDS_SSH_KNOWN_HOSTS at a known_hosts file you manage."
)


# --------------------------------------------------------------------------- #
# subscription inventory
#
# wrds.list_libraries() is WRDS's access-aware product list, not raw catalog
# visibility: it resolves schema USAGE and the relations behind friendly views.
# Cache that library-level result. A standalone privilege check on an outer view
# is not enough, and a specific table still needs discover.py --table verification.
# --------------------------------------------------------------------------- #
def inventory_candidates() -> list[Path]:
    override = os.environ.get("WRDS_INVENTORY")
    if override:
        # Optional override only; expanduser keeps "~/..." portable across OSes.
        return [Path(override).expanduser()]
    # Home is shared automatically by projects and agent apps under one OS user.
    # The project directory is only a fallback for locked-down home directories.
    return [Path.home() / INVENTORY_NAME, Path.cwd() / INVENTORY_NAME]


def load_inventory() -> dict | None:
    # A sandbox may leave an old readable cache in home but only be able to write
    # the project fallback. Prefer the newest valid snapshot, not merely the first.
    found: list[dict] = []
    for path in inventory_candidates():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        data["_path"] = str(path)
        found.append(data)
    if not found:
        return None
    return max(found, key=lambda data: data.get("built_utc", ""))


def inventory_age_days(inventory: dict) -> float:
    built = datetime.fromisoformat(inventory["built_utc"])
    if built.tzinfo is None:
        built = built.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - built).total_seconds() / 86400.0


def save_inventory(inventory: dict) -> Path:
    payload = json.dumps({k: v for k, v in inventory.items() if not k.startswith("_")}, indent=2)
    errors: list[str] = []
    for path in inventory_candidates():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
            return path
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    raise SystemExit(
        "cannot cache the subscription inventory; set WRDS_INVENTORY to a writable path\n  "
        + "\n  ".join(errors)
    )


_SAMPLE_LIBRARY = re.compile(r"samp|sample|smp|trial", re.IGNORECASE)


def candidate_libraries(db) -> list[str]:
    """WRDS-authorized product libraries, minus sample/trial libraries.

    Unlike information_schema or has_table_privilege() on an outer view,
    list_libraries() is account-aware: WRDS checks schema USAGE and resolves
    friendly views to their dependent product relations.
    """
    return sorted({name for name in db.list_libraries() if not _SAMPLE_LIBRARY.search(name)})


def build_inventory(db, user: str) -> dict:
    started = time.monotonic()
    libraries = {schema: {"status": "ok"} for schema in candidate_libraries(db)}
    return {
        "version": INVENTORY_VERSION,
        "wrds_user": user,
        "built_utc": utc_now(),
        "ttl_days": INVENTORY_TTL_DAYS,
        "build_seconds": round(time.monotonic() - started, 1),
        "method": INVENTORY_METHOD,
        "libraries": libraries,
        "status_counts": {"ok": len(libraries)},
        "gaps": {},
    }


def ensure_inventory(source=None, user: str = "", force: bool = False, quiet: bool = False) -> dict:
    previous = load_inventory()
    inventory = previous
    if inventory is None:
        reason = "first connection"
    elif inventory.get("wrds_user") != user:
        reason = "different WRDS user"
    elif inventory.get("version") != INVENTORY_VERSION:
        reason = "snapshot format changed"
    elif force:
        reason = "refresh requested"
    else:
        age = inventory_age_days(inventory)
        if age < inventory.get("ttl_days", INVENTORY_TTL_DAYS):
            return inventory
        reason = f"{age:.0f} days old"
    if not quiet:
        print(f"[inventory] reading WRDS authorization metadata ({reason}); refreshed quarterly", flush=True)
    own_connection = not hasattr(source, "list_libraries")
    db = connect() if own_connection else source
    try:
        inventory = build_inventory(db, user)
    finally:
        if own_connection:
            db.close()
    if previous and previous.get("wrds_user") == user:
        # Run-time findings outlive a snapshot rebuild; a table that failed last
        # month is still worth warning about until it is probed again.
        inventory["gaps"] = previous.get("gaps") or {}
    try:
        path = save_inventory(inventory)
        inventory["_path"] = str(path)
    except SystemExit as exc:
        # The snapshot is a cache; never fail a data pull because it cannot be stored.
        inventory["_path"] = "(not cached)"
        print(f"[inventory] warning: {exc}", file=sys.stderr, flush=True)
    if not quiet:
        counts = inventory.get("status_counts", {})
        print(
            f"[inventory] {counts.get('ok', 0)} authorized libraries "
            f"in {inventory['build_seconds']}s -> {inventory['_path']}",
            flush=True,
        )
    return inventory


def learn_gap(user: str, qualified: str, error: str) -> None:
    """Remember a table that failed at run time; never break the caller."""
    try:
        inventory = load_inventory() or {"wrds_user": user, "libraries": {}, "gaps": {}}
        if inventory.get("wrds_user") != user:
            return
        inventory.setdefault("gaps", {})[qualified] = {
            "error": str(error).splitlines()[0][:200],
            "learned_utc": utc_now(),
        }
        save_inventory(inventory)
    except Exception:
        pass


def gap_for(inventory: dict | None, qualified: str) -> dict | None:
    if not inventory:
        return None
    return (inventory.get("gaps") or {}).get(qualified)


def clear_gap(user: str, qualified: str) -> None:
    """A successful probe retires the earlier failure."""
    try:
        inventory = load_inventory()
        if not inventory or inventory.get("wrds_user") != user:
            return
        gaps = inventory.get("gaps") or {}
        if gaps.pop(qualified, None) is not None:
            save_inventory(inventory)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# specs
# --------------------------------------------------------------------------- #
def load_spec(path: str | Path) -> dict:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
    if not spec.get("job"):
        raise SystemExit("spec.job is required")
    tables = spec.get("tables") or []
    if not tables and not spec.get("script"):
        raise SystemExit("spec needs either tables[] or script")
    for table in tables:
        if not table.get("name"):
            raise SystemExit("each table needs a name")
        if not table.get("sql") and not (table.get("library") and table.get("table")):
            raise SystemExit(f"table {table['name']} needs sql or library+table")
    return spec


def build_sql(table: dict) -> str:
    if table.get("sql"):
        return table["sql"].strip().rstrip(";")
    columns = ", ".join(table.get("columns") or ["*"])
    sql = f"select {columns} from {table['library']}.{table['table']}"
    if table.get("where"):
        sql += f" where {table['where']}"
    if table.get("order_by"):
        sql += f" order by {table['order_by']}"
    return sql


def output_root(spec: dict) -> Path:
    root = Path(spec.get("output_dir") or "data")
    if not root.is_absolute():
        root = Path.cwd() / root
    return root / spec["job"]


# --------------------------------------------------------------------------- #
# misc
# --------------------------------------------------------------------------- #
def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_version(name: str) -> str | None:
    try:
        from importlib import metadata

        return metadata.version(name)
    except Exception:
        return None


def script_fingerprint(script: Path | None = None) -> dict:
    """Provenance for the executing script: its sha256 and the skill repo's
    git commit when available. Missing values stay ``null`` and are never
    fabricated."""
    info: dict = {"script": None, "script_sha256": None, "git_commit": None}
    if script is not None:
        info["script"] = script.name
        if script.is_file():
            info["script_sha256"] = sha256_file(script)
    try:
        import subprocess

        result = subprocess.run(
            ["git", "-C", str(SKILL_DIR), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            info["git_commit"] = result.stdout.strip()
    except Exception:
        pass
    return info


def human_bytes(num: float) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}TB"


def rows_per_byte(df) -> float:
    """Compressed parquet bytes per row for a sample frame."""
    if df.empty:
        return 0.0
    try:
        import io

        import pyarrow as pa
        import pyarrow.parquet as pq

        buffer = io.BytesIO()
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), buffer, compression="snappy")
        return buffer.tell() / len(df)
    except Exception:
        csv_bytes = len(df.to_csv(index=False).encode("utf-8"))
        return csv_bytes * 0.4 / len(df)


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


DATE_HINTS = (
    "date",
    "_dt",
    "datadate",
    "accper",
    "trddt",
    "namedt",
    "nameenddt",
    "dlstdt",
    "caldt",
)


def normalize_dates(frame):
    """Convert date-like string columns to datetime before writing parquet."""
    import pandas as pd

    parsed_columns = {}
    for column in frame.columns:
        dtype = str(frame[column].dtype)
        if dtype not in {"object", "string", "str"}:
            continue
        if not any(hint in str(column).lower() for hint in DATE_HINTS):
            continue
        parsed = pd.to_datetime(frame[column], errors="coerce")
        if parsed.notna().mean() >= 0.95:
            parsed_columns[column] = parsed.astype("datetime64[ns]")
    return frame.assign(**parsed_columns) if parsed_columns else frame


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


LIBREF_RE = re.compile(r"^(?P<lib>[A-Za-z_][A-Za-z0-9_]*)\.(?P<tbl>[A-Za-z_][A-Za-z0-9_]*)$")


def parse_libref(sql: str) -> tuple[str, str] | None:
    """Best-effort extraction of 'lib.table' from a simple select."""
    match = re.search(r"\bfrom\s+([A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)", sql, re.I)
    if not match:
        return None
    found = LIBREF_RE.match(match.group(1))
    if not found:
        return None
    return found.group("lib"), found.group("tbl")
