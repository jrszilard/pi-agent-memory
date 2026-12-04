#!/usr/bin/env python3
"""Cross-project Agent Memory SQLite + FTS5 engine (L0/L1/L2 architecture).

Inspired by Arjun Kumar / Hatchery's "The Bitter Lesson for Agent Memory":
https://hatchery.build/blog/the-bitter-lesson-for-agent-memory

Deterministic, zero-LLM derived SQLite index over lossless files on disk:
  - Markdown notes / knowledge bases  -> docs_sections (+ docs_sections_fts, doc_links)
  - Optional CAD/3D-printing repos    -> parts, print_evidence (+ print_evidence_fts), sends
  - Optional media/photos.jsonl       -> print_evidence (+ print_evidence_fts)
  - Stripped Pi JSONL session logs    -> session_events (+ session_events_fts)

Supports:
  - Fast incremental mtime/size refresh for files and byte-offset append for JSONL logs
  - Strict read-only SQLite query execution (mode=ro + PRAGMA query_only + authorizer)
  - High-scent FTS5 BM25 search with historical/superseded and retired-hardware filtering
  - Verbatim session turn window reads (from_seq..to_seq)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

import yaml

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
SCHEMA_VERSION = "2"
MAX_LIMIT = 200
MAX_CELL_CHARS = 700
MAX_SESSION_TEXT_CHARS = 3000

_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_LAYER_RE = re.compile(r"\b(0\.\d{2})\s*mm\b", re.I)
_NOZZLE_RE = re.compile(r"\b(HF\s*0\.\d+|0\.\d+)\s*(?:mm|nozzle)?\b", re.I)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")

_MATERIAL_PATTERNS = [
    (re.compile(r"\bPETG[\s-]?CF\b", re.I), "PETG-CF"),
    (re.compile(r"\bASA[\s-]?CF\b", re.I), "ASA-CF"),
    (re.compile(r"\bPLA[\s-]?CF\b", re.I), "PLA-CF"),
    (re.compile(r"\bPA\d*[\s-]?CF\b", re.I), "PA-CF"),
    (re.compile(r"\bTPU(?:\s*\d+A)?\b", re.I), "TPU"),
    (re.compile(r"\bPETG\b", re.I), "PETG"),
    (re.compile(r"\bASA\b", re.I), "ASA"),
    (re.compile(r"\bPLA\+?\b", re.I), "PLA"),
    (re.compile(r"\bABS\b", re.I), "ABS"),
    (re.compile(r"\bPC\b"), "PC"),
    (re.compile(r"\bNYLON\b|\bPA12\b|\bPA6\b", re.I), "PA"),
]
_PRINTER_PATTERNS = [
    (re.compile(r"core[\s_-]*one|coreone", re.I), "core-one"),
    (re.compile(r"\bk1c\b|creality\s*k1", re.I), "k1c"),
    (re.compile(r"\bmk4s?\b", re.I), "mk4"),
    (re.compile(r"\bprusa\s*mini\b", re.I), "mini"),
    (re.compile(r"\bbambu\b|\bx1c\b|\bp1s\b|\ba1\b", re.I), "bambu"),
    (re.compile(r"\bvoron\b", re.I), "voron"),
    (re.compile(r"\bender[\s_-]*\d+\b", re.I), "ender"),
]

_ALLOWED_SQL_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED_SQL_ACTIONS.add(sqlite3.SQLITE_RECURSIVE)


def _readonly_authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
    if action in _ALLOWED_SQL_ACTIONS:
        return sqlite3.SQLITE_OK
    # FTS5 triggers a read-only PRAGMA data_version check with arg2=None on queries
    if action == sqlite3.SQLITE_PRAGMA and str(arg1 or "").lower() == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def normalize_material(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    for pat, canon in _MATERIAL_PATTERNS:
        if pat.search(s):
            return canon
    return ""


def normalize_printer(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    for pat, canon in _PRINTER_PATTERNS:
        if pat.search(s):
            return canon
    return ""


def extract_nozzle(text: Any) -> str:
    if not text:
        return ""
    s = str(text)
    m = re.search(r"\b(HF\s*0\.\d+)\b", s, re.I)
    if m:
        return re.sub(r"\s+", "", m.group(1).upper())
    m = _NOZZLE_RE.search(s)
    if m:
        return m.group(1).upper()
    return ""


def extract_layer_h(text: Any) -> float | None:
    if not text:
        return None
    m = _LAYER_RE.search(str(text))
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 0.04 <= val <= 1.2 else None
    except ValueError:
        return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _extract_date(*candidates: Any, fallback_mtime: float | None = None) -> str:
    for c in candidates:
        if not c:
            continue
        m = _DATE_RE.search(str(c))
        if m:
            return m.group(1)
    if fallback_mtime is not None:
        return time.strftime("%Y-%m-%d", time.gmtime(fallback_mtime))
    return ""


def _join_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float, bool)):
        return str(val)
    if isinstance(val, list):
        items = [_join_text(v) for v in val]
        return " | ".join(x for x in items if x)
    if isinstance(val, dict):
        parts = [f"{k}: {_join_text(v)}" for k, v in val.items() if v is not None and v != ""]
        return "; ".join(parts)
    return str(val).strip()


def _infer_part_id(path: Path, repo_root: Path, doc: dict[str, Any] | None = None) -> str:
    if isinstance(doc, dict) and doc.get("part_id"):
        return str(doc["part_id"]).strip()
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        rel = path
    parts = rel.parts
    if "parts" in parts:
        idx = parts.index("parts")
        if idx + 2 < len(parts):
            return f"{parts[idx + 1]}/{parts[idx + 2]}"
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


def _default_agent_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or (Path.home() / ".pi" / "agent")).expanduser()


def discover_sources(cwd: Path, config_path: Path | None = None) -> dict[str, Any]:
    """Auto-discover workspace notes, CAD repos, photos.jsonl, and Pi sessions cleanly."""
    cfg: dict[str, Any] = {}
    if config_path and config_path.is_file():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}

    notes_dirs: list[Path] = [Path(p).expanduser().resolve() for p in cfg.get("notes_dirs", [])]
    cad_repos: list[Path] = [Path(p).expanduser().resolve() for p in cfg.get("cad_repos", [])]
    photos_files: list[Path] = [Path(p).expanduser().resolve() for p in cfg.get("photos_files", [])]
    sessions_dirs: list[Path] = [Path(p).expanduser().resolve() for p in cfg.get("sessions_dirs", [])]
    retired_printers: set[str] = {
        str(x).strip().lower()
        for x in (cfg.get("retired_printers") or cfg.get("retired_hardware") or [])
        if str(x).strip()
    }

    # Walk up from cwd to find a workspace root containing knowledge-base/ or notes/
    cur = cwd.resolve()
    workspace_root = None
    notes_folder_name = None
    for candidate in [cur] + list(cur.parents)[:4]:
        for name in ("knowledge-base", "notes"):
            if (candidate / name).is_dir():
                workspace_root = candidate
                notes_folder_name = name
                break
        if workspace_root:
            break

    if workspace_root and notes_folder_name:
        kb = (workspace_root / notes_folder_name).resolve()
        if kb not in notes_dirs:
            notes_dirs.append(kb)
        ph = (workspace_root / "media" / "photos.jsonl").resolve()
        if ph.is_file() and ph not in photos_files:
            photos_files.append(ph)
        # Discover CAD consumer repos under common project subdirs (platform.consumer.yaml + parts/)
        for subdir_name in ("projects", "repos", "ai-projects"):
            sub = workspace_root / subdir_name
            if sub.is_dir():
                for child in sorted(sub.iterdir()):
                    if child.name.startswith("."):
                        continue
                    if child.is_dir() and (child / "platform.consumer.yaml").is_file() and (child / "parts").is_dir():
                        cr = child.resolve()
                        if cr not in cad_repos:
                            cad_repos.append(cr)

    # Also include cwd itself if it is a CAD consumer repo
    if (cur / "parts").is_dir() and (cur / "platform.consumer.yaml").is_file():
        if cur not in cad_repos:
            cad_repos.append(cur)

    # Default Pi sessions dir unless explicitly disabled via config
    agent_dir = _default_agent_dir()
    if not sessions_dirs and cfg.get("index_sessions", True):
        sdir = (agent_dir / "sessions").resolve()
        if sdir.is_dir():
            sessions_dirs.append(sdir)

    default_db = Path(cfg.get("db_path") or (agent_dir / "cache" / "agent-memory.db")).expanduser().resolve()
    return {
        "db_path": default_db,
        "notes_dirs": notes_dirs,
        "cad_repos": cad_repos,
        "photos_files": photos_files,
        "sessions_dirs": sessions_dirs,
        "retired_printers": retired_printers,
    }


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS file_state (
            source_path TEXT PRIMARY KEY,
            repo TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            byte_offset INTEGER NOT NULL DEFAULT 0,
            last_seq INTEGER NOT NULL DEFAULT 0,
            row_count INTEGER NOT NULL DEFAULT 0,
            parse_error TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS parts (
            part_id TEXT NOT NULL,
            repo TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            geometry_kind TEXT NOT NULL DEFAULT 'brep',
            design_mode TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            printer TEXT NOT NULL DEFAULT '',
            primary_stl TEXT NOT NULL DEFAULT '',
            support_required INTEGER,
            probes_count INTEGER NOT NULL DEFAULT 0,
            fit_critical_count INTEGER NOT NULL DEFAULT 0,
            purpose TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL,
            PRIMARY KEY (repo, part_id)
        );

        CREATE TABLE IF NOT EXISTS print_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            date TEXT NOT NULL DEFAULT '',
            part_id TEXT NOT NULL DEFAULT '',
            iteration_id TEXT NOT NULL DEFAULT '',
            attempt_kind TEXT NOT NULL DEFAULT '',
            material TEXT NOT NULL DEFAULT '',
            material_raw TEXT NOT NULL DEFAULT '',
            printer TEXT NOT NULL DEFAULT '',
            nozzle TEXT NOT NULL DEFAULT '',
            layer_h_mm REAL,
            support_requested INTEGER,
            filament_g REAL,
            print_time TEXT NOT NULL DEFAULT '',
            overrides TEXT NOT NULL DEFAULT '',
            feature TEXT NOT NULL DEFAULT '',
            nominal_mm REAL,
            measured_mm REAL,
            deviation_mm REAL,
            reading TEXT NOT NULL DEFAULT '',
            failure_class TEXT NOT NULL DEFAULT '',
            objective TEXT NOT NULL DEFAULT '',
            verbatim_text TEXT NOT NULL DEFAULT '',
            next_change TEXT NOT NULL DEFAULT '',
            gcode_sha256 TEXT NOT NULL DEFAULT '',
            photo_paths TEXT NOT NULL DEFAULT '',
            is_historical INTEGER NOT NULL DEFAULT 0,
            source_path TEXT NOT NULL,
            line_no INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_pe_source ON print_evidence(source_path);
        CREATE INDEX IF NOT EXISTS idx_pe_part ON print_evidence(part_id, date DESC);
        CREATE INDEX IF NOT EXISTS idx_pe_cond ON print_evidence(printer, material, is_historical, date DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS print_evidence_fts USING fts5(
            part_id, iteration_id, material, material_raw, printer, nozzle,
            feature, reading, failure_class, objective, verbatim_text, next_change, overrides,
            tokenize = 'porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS docs_sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL DEFAULT '',
            project TEXT NOT NULL DEFAULT '',
            note_type TEXT NOT NULL DEFAULT 'note',
            date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            supersedes TEXT NOT NULL DEFAULT '',
            hardware_scope TEXT NOT NULL DEFAULT 'general',
            tags TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            heading TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL,
            start_line INTEGER NOT NULL DEFAULT 1,
            end_line INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_ds_source ON docs_sections(source_path);
        CREATE INDEX IF NOT EXISTS idx_ds_proj ON docs_sections(project, note_type, status, date DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS docs_sections_fts USING fts5(
            project, note_type, status, hardware_scope, tags, title, heading, body,
            tokenize = 'porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS doc_links (
            from_path TEXT NOT NULL,
            to_target TEXT NOT NULL,
            link_text TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_dl_from ON doc_links(from_path);
        CREATE INDEX IF NOT EXISTS idx_dl_to ON doc_links(to_target);

        CREATE TABLE IF NOT EXISTS sends (
            source_path TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            sent_at TEXT NOT NULL DEFAULT '',
            plate_dir TEXT NOT NULL DEFAULT '',
            gcode_name TEXT NOT NULL DEFAULT '',
            gcode_sha256 TEXT NOT NULL DEFAULT '',
            host TEXT NOT NULL DEFAULT '',
            started INTEGER,
            job_id TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_sends_at ON sends(sent_at DESC);

        CREATE TABLE IF NOT EXISTS session_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL DEFAULT '',
            timestamp TEXT NOT NULL DEFAULT '',
            seq INTEGER NOT NULL,
            role TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            tool_summary TEXT NOT NULL DEFAULT '',
            source_path TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_se_source ON session_events(source_path);
        CREATE INDEX IF NOT EXISTS idx_se_session ON session_events(session_id, seq);
        CREATE INDEX IF NOT EXISTS idx_se_proj ON session_events(project, date DESC, role);

        CREATE VIRTUAL TABLE IF NOT EXISTS session_events_fts USING fts5(
            project, role, model, text, tool_summary,
            tokenize = 'porter unicode61'
        );
        """
    )


def ensure_schema(
    conn: sqlite3.Connection,
    *,
    retired_key: str = "",
    force_rebuild: bool = False,
) -> bool:
    recreated = False
    if force_rebuild:
        for tbl in (
            "print_evidence_fts",
            "docs_sections_fts",
            "session_events_fts",
            "print_evidence",
            "docs_sections",
            "session_events",
            "doc_links",
            "parts",
            "sends",
            "file_state",
            "meta",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        recreated = True
    else:
        row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if row:
            ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            ret = conn.execute("SELECT value FROM meta WHERE key='retired_printers'").fetchone()
            if (not ver or ver[0] != SCHEMA_VERSION) or ((ret[0] if ret else "") != retired_key):
                return ensure_schema(conn, retired_key=retired_key, force_rebuild=True)
    init_schema(conn)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('retired_printers', ?)", (retired_key,))
    return recreated


def _delete_for_source(conn: sqlite3.Connection, source_path: str, kind: str) -> None:
    if kind == "spec":
        conn.execute("DELETE FROM parts WHERE source_path = ?", (source_path,))
    elif kind in ("qa", "measurements", "photos"):
        for (rid,) in conn.execute("SELECT id FROM print_evidence WHERE source_path = ?", (source_path,)).fetchall():
            conn.execute("DELETE FROM print_evidence_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM print_evidence WHERE source_path = ?", (source_path,))
    elif kind == "doc":
        for (rid,) in conn.execute("SELECT id FROM docs_sections WHERE source_path = ?", (source_path,)).fetchall():
            conn.execute("DELETE FROM docs_sections_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM docs_sections WHERE source_path = ?", (source_path,))
        conn.execute("DELETE FROM doc_links WHERE from_path = ?", (source_path,))
    elif kind == "send":
        conn.execute("DELETE FROM sends WHERE source_path = ?", (source_path,))
    elif kind == "session":
        for (rid,) in conn.execute("SELECT id FROM session_events WHERE source_path = ?", (source_path,)).fetchall():
            conn.execute("DELETE FROM session_events_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM session_events WHERE source_path = ?", (source_path,))


def _insert_evidence_row(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    cur = conn.execute(
        """
        INSERT INTO print_evidence (
            repo, source_kind, date, part_id, iteration_id, attempt_kind,
            material, material_raw, printer, nozzle, layer_h_mm,
            support_requested, filament_g, print_time, overrides,
            feature, nominal_mm, measured_mm, deviation_mm,
            reading, failure_class, objective, verbatim_text, next_change,
            gcode_sha256, photo_paths, is_historical, source_path, line_no
        ) VALUES (
            :repo, :source_kind, :date, :part_id, :iteration_id, :attempt_kind,
            :material, :material_raw, :printer, :nozzle, :layer_h_mm,
            :support_requested, :filament_g, :print_time, :overrides,
            :feature, :nominal_mm, :measured_mm, :deviation_mm,
            :reading, :failure_class, :objective, :verbatim_text, :next_change,
            :gcode_sha256, :photo_paths, :is_historical, :source_path, :line_no
        )
        """,
        row,
    )
    conn.execute(
        """
        INSERT INTO print_evidence_fts (
            rowid, part_id, iteration_id, material, material_raw, printer, nozzle,
            feature, reading, failure_class, objective, verbatim_text, next_change, overrides
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cur.lastrowid,
            row["part_id"], row["iteration_id"], row["material"], row["material_raw"],
            row["printer"], row["nozzle"], row["feature"], row["reading"],
            row["failure_class"], row["objective"], row["verbatim_text"],
            row["next_change"], row["overrides"],
        ),
    )


def _index_spec(conn: sqlite3.Connection, path: Path, repo_root: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    try:
        doc = yaml.load(path.read_text(encoding="utf-8", errors="replace"), Loader=YAML_LOADER)
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}"
    if not isinstance(doc, dict):
        return 0, ""
    part_id = _infer_part_id(path, repo_root, doc)
    if not part_id:
        return 0, ""

    design = doc.get("design") if isinstance(doc.get("design"), dict) else {}
    sl = doc.get("slice") if isinstance(doc.get("slice"), dict) else {}
    sup = sl.get("support") if isinstance(sl.get("support"), dict) else {}
    sup_req = (1 if bool(sup["required"]) else 0) if sup.get("required") is not None else None

    dims = doc.get("dimensions")
    fit_crit = 0
    if isinstance(dims, dict):
        fit_crit = sum(1 for dv in dims.values() if isinstance(dv, dict) and dv.get("fit_critical"))
    elif isinstance(dims, list):
        fit_crit = sum(1 for dv in dims if isinstance(dv, dict) and dv.get("fit_critical"))
    probes = doc.get("probes")
    probes_count = len(probes) if isinstance(probes, (list, dict)) else 0

    mat_raw = doc.get("material") or sl.get("material") or sl.get("filament") or ""
    printer_raw = doc.get("printer") or sl.get("printer") or sl.get("machine") or ""

    conn.execute(
        """
        INSERT OR REPLACE INTO parts (
            part_id, repo, title, status, geometry_kind, design_mode,
            material, printer, primary_stl, support_required,
            probes_count, fit_critical_count, purpose, source_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            part_id, repo_name, str(doc.get("title") or doc.get("name") or ""),
            str(doc.get("status") or ""), str(doc.get("geometry_kind") or "brep"),
            str(design.get("mode") or doc.get("design_mode") or ""),
            normalize_material(mat_raw) or str(mat_raw),
            normalize_printer(printer_raw) or str(printer_raw).strip().lower(),
            str(doc.get("primary_stl") or ""), sup_req, probes_count, fit_crit,
            str(design.get("purpose") or doc.get("purpose") or "")[:1200], src_key,
        ),
    )
    return 1, ""


def _is_printer_retired(printer: str, raw_blob: str, retired_printers: set[str]) -> bool:
    if not retired_printers:
        return False
    p = printer.strip().lower()
    if p and p in retired_printers:
        return True
    blob = raw_blob.lower()
    for rp in retired_printers:
        if re.search(rf"(?<![a-z0-9]){re.escape(rp)}(?![a-z0-9])", blob):
            return True
    return False


def _index_qa(
    conn: sqlite3.Connection,
    path: Path,
    repo_root: Path,
    repo_name: str,
    src_key: str,
    retired_printers: set[str],
) -> tuple[int, str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    parse_err = ""
    try:
        doc = yaml.load(raw, Loader=YAML_LOADER)
    except Exception as exc:
        parse_err = f"{exc.__class__.__name__}: {exc}"
        part_id = _infer_part_id(path, repo_root, None)
        printer = normalize_printer(raw[:4000])
        _insert_evidence_row(
            conn,
            {
                "repo": repo_name, "source_kind": "qa_note",
                "date": _extract_date(path.name, raw[:600], fallback_mtime=path.stat().st_mtime),
                "part_id": part_id, "iteration_id": path.stem, "attempt_kind": "note",
                "material": normalize_material(raw[:4000]), "material_raw": normalize_material(raw[:4000]),
                "printer": printer, "nozzle": extract_nozzle(raw[:2000]),
                "layer_h_mm": extract_layer_h(raw[:2000]), "support_requested": None,
                "filament_g": None, "print_time": "", "overrides": "", "feature": "",
                "nominal_mm": None, "measured_mm": None, "deviation_mm": None,
                "reading": "unparsed-yaml", "failure_class": "", "objective": "",
                "verbatim_text": re.sub(r"\s+", " ", raw[:1600]).strip(),
                "next_change": "", "gcode_sha256": "", "photo_paths": "",
                "is_historical": 1 if _is_printer_retired(printer, raw[:1200], retired_printers) else 0,
                "source_path": src_key, "line_no": 1,
            },
        )
        return 1, parse_err

    if not isinstance(doc, dict):
        return 0, ""

    part_id = _infer_part_id(path, repo_root, doc)
    iteration_id = str(doc.get("iteration_id") or doc.get("revision") or doc.get("coupon") or path.stem)
    attempt_kind = str(doc.get("attempt_kind") or doc.get("record_type") or "")

    art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
    profiles = art.get("profiles") if isinstance(art.get("profiles"), dict) else {}
    est = art.get("estimate") if isinstance(art.get("estimate"), dict) else {}
    overrides = _join_text(art.get("overrides")) if art.get("overrides") else ""

    mat_raw = str(profiles.get("filament") or doc.get("actual_filament") or doc.get("material") or "")
    machine_raw = str(profiles.get("machine") or doc.get("printer") or "")
    process_raw = str(profiles.get("process") or "")
    hint_blob = f"{mat_raw} {machine_raw} {process_raw} {doc.get('objective') or ''} {path.name}"

    material = normalize_material(mat_raw) or normalize_material(hint_blob)
    printer = normalize_printer(machine_raw) or normalize_printer(hint_blob) or machine_raw.strip().lower()
    nozzle = extract_nozzle(f"{machine_raw} {process_raw} {mat_raw}")
    layer_h = extract_layer_h(process_raw)
    sup_req = (1 if bool(art["support_requested"]) else 0) if art.get("support_requested") is not None else None
    filament_g = _to_float(est.get("filament_g"))
    print_time = str(est.get("print_time") or "")
    gcode_sha = str(art.get("gcode_sha256") or doc.get("gcode_sha256") or doc.get("actual_printed_gcode_sha256") or "")

    learning = doc.get("learning") if isinstance(doc.get("learning"), dict) else {}
    attest = doc.get("attestation") if isinstance(doc.get("attestation"), dict) else {}
    failure_class = str(learning.get("failure_class") or "")
    objective = str(doc.get("objective") or doc.get("context") or doc.get("scope") or "")
    date = _extract_date(
        doc.get("date"), doc.get("reported_at"), doc.get("at"),
        attest.get("at") if isinstance(attest, dict) else "",
        iteration_id, path.name, fallback_mtime=path.stat().st_mtime,
    )
    is_hist = 1 if _is_printer_retired(printer, f"{machine_raw} {path.name}", retired_printers) else 0

    rows_added = 0
    reports = doc.get("reports")
    if isinstance(reports, list) and reports:
        for rep in reports:
            if not isinstance(rep, dict):
                continue
            r_date = _extract_date(rep.get("at"), date, fallback_mtime=path.stat().st_mtime)
            r_reading = str(rep.get("reading") or "reported").lower()
            r_text = _join_text(rep.get("said") or rep.get("verbatim") or rep.get("summary") or "")
            r_next = _join_text(rep.get("next_change") or learning.get("next_change") or "")
            photos = re.findall(r"photoref/[^\s,;)\"']+", f"{rep.get('source') or ''} {r_text}")
            _insert_evidence_row(
                conn,
                {
                    "repo": repo_name, "source_kind": "qa_report", "date": r_date,
                    "part_id": part_id, "iteration_id": iteration_id,
                    "attempt_kind": attempt_kind or "report",
                    "material": material, "material_raw": mat_raw,
                    "printer": printer, "nozzle": nozzle, "layer_h_mm": layer_h,
                    "support_requested": sup_req, "filament_g": filament_g,
                    "print_time": print_time, "overrides": overrides, "feature": "",
                    "nominal_mm": None, "measured_mm": None, "deviation_mm": None,
                    "reading": r_reading, "failure_class": failure_class,
                    "objective": objective, "verbatim_text": r_text, "next_change": r_next,
                    "gcode_sha256": gcode_sha, "photo_paths": "; ".join(photos),
                    "is_historical": is_hist, "source_path": src_key, "line_no": 1,
                },
            )
            rows_added += 1

    outcome_raw = doc.get("outcome")
    outcome_state = ""
    check_obs: list[str] = []
    if isinstance(outcome_raw, dict):
        outcome_state = str(outcome_raw.get("state") or "")
        for chk in outcome_raw.get("checks") or []:
            if isinstance(chk, dict) and chk.get("observation"):
                check_obs.append(f"{chk.get('id') or ''} ({chk.get('result') or ''}): {chk['observation']}")
    elif outcome_raw:
        outcome_state = str(outcome_raw)

    verbatim_fields = [
        doc.get("verbatim"), doc.get("statement_verbatim"), doc.get("said"),
        doc.get("observations"), doc.get("observations_as_reported"), doc.get("assessment"),
        doc.get("statement_summary"), doc.get("answers_verbatim"), doc.get("followup_verbatim"),
        learning.get("observation"), *check_obs,
    ]
    verbatim_text = " | ".join(x for x in (_join_text(v) for v in verbatim_fields) if x)
    next_change = _join_text(learning.get("next_change") or doc.get("next") or doc.get("requested_change") or "")
    reading = str(
        (attest.get("verdict") if isinstance(attest, dict) else "")
        or doc.get("physical_verdict")
        or outcome_state
        or ("attested" if attest else ("reported" if verbatim_text else "planned"))
    ).lower()
    photos = _join_text(doc.get("photos") or doc.get("reference_photo") or "")

    if rows_added == 0 or verbatim_text or attest or failure_class:
        _insert_evidence_row(
            conn,
            {
                "repo": repo_name, "source_kind": "qa_iteration" if doc.get("schema") else "qa_note",
                "date": date, "part_id": part_id, "iteration_id": iteration_id,
                "attempt_kind": attempt_kind, "material": material, "material_raw": mat_raw,
                "printer": printer, "nozzle": nozzle, "layer_h_mm": layer_h,
                "support_requested": sup_req, "filament_g": filament_g,
                "print_time": print_time, "overrides": overrides, "feature": "",
                "nominal_mm": None, "measured_mm": None, "deviation_mm": None,
                "reading": reading, "failure_class": failure_class,
                "objective": objective, "verbatim_text": verbatim_text, "next_change": next_change,
                "gcode_sha256": gcode_sha, "photo_paths": photos,
                "is_historical": is_hist, "source_path": src_key, "line_no": 1,
            },
        )
        rows_added += 1

    return rows_added, parse_err


def _index_measurements_csv(
    conn: sqlite3.Connection,
    path: Path,
    repo_name: str,
    src_key: str,
    retired_printers: set[str],
) -> tuple[int, str]:
    count = 0
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as fh:
            for idx, r in enumerate(csv.DictReader(fh), start=2):
                printer_raw = r.get("printer") or ""
                printer = normalize_printer(printer_raw) or printer_raw.strip().lower()
                mat_raw = r.get("material") or ""
                material = normalize_material(mat_raw) or mat_raw.strip()
                _insert_evidence_row(
                    conn,
                    {
                        "repo": repo_name, "source_kind": "measurement",
                        "date": (r.get("date") or "").strip(),
                        "part_id": (r.get("part_id") or "").strip(),
                        "iteration_id": (r.get("sample") or "").strip(),
                        "attempt_kind": (r.get("tool") or "measurement").strip(),
                        "material": material, "material_raw": mat_raw.strip(),
                        "printer": printer, "nozzle": extract_nozzle(r.get("nozzle_mm") or ""),
                        "layer_h_mm": _to_float(r.get("layer_h_mm")),
                        "support_requested": None, "filament_g": None, "print_time": "",
                        "overrides": f"infill_pct={r.get('infill_pct')}" if r.get("infill_pct") else "",
                        "feature": (r.get("feature") or "").strip(),
                        "nominal_mm": _to_float(r.get("nominal_mm")),
                        "measured_mm": _to_float(r.get("measured_mm")),
                        "deviation_mm": _to_float(r.get("deviation_mm")),
                        "reading": (r.get("fit_result") or "").strip().lower(),
                        "failure_class": "", "objective": "",
                        "verbatim_text": (r.get("notes") or "").strip(),
                        "next_change": "", "gcode_sha256": "", "photo_paths": "",
                        "is_historical": 1 if _is_printer_retired(printer, printer_raw, retired_printers) else 0,
                        "source_path": src_key, "line_no": idx,
                    },
                )
                count += 1
    except Exception as exc:
        return count, f"{exc.__class__.__name__}: {exc}"
    return count, ""


def _index_photos_jsonl(conn: sqlite3.Connection, path: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    count = 0
    try:
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if not isinstance(rec, dict):
                continue
            proj = str(rec.get("project") or repo_name)
            verbatim = " | ".join(x for x in (str(rec.get("shows") or ""), _join_text(rec.get("notes"))) if x)
            mat = normalize_material(verbatim)
            _insert_evidence_row(
                conn,
                {
                    "repo": proj, "source_kind": "photo",
                    "date": _extract_date(rec.get("taken"), rec.get("folder"), rec.get("file")),
                    "part_id": str(rec.get("part") or rec.get("subject") or ""),
                    "iteration_id": str(rec.get("version") or ""), "attempt_kind": "photo",
                    "material": mat, "material_raw": mat,
                    "printer": normalize_printer(verbatim), "nozzle": "", "layer_h_mm": None,
                    "support_requested": None, "filament_g": None, "print_time": "", "overrides": "",
                    "feature": _join_text(rec.get("tags")),
                    "nominal_mm": None, "measured_mm": None, "deviation_mm": None,
                    "reading": str(rec.get("post") or "photo"), "failure_class": "",
                    "objective": str(rec.get("subject") or ""), "verbatim_text": verbatim,
                    "next_change": "", "gcode_sha256": "", "photo_paths": str(rec.get("path") or ""),
                    "is_historical": 0, "source_path": src_key, "line_no": idx,
                },
            )
            count += 1
    except Exception as exc:
        return count, f"{exc.__class__.__name__}: {exc}"
    return count, ""


def _index_send(conn: sqlite3.Connection, path: Path, repo_root: Path, repo_name: str, src_key: str) -> tuple[int, str]:
    try:
        rec = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return 0, f"{exc.__class__.__name__}: {exc}"
    if not isinstance(rec, dict):
        return 0, ""
    try:
        plate_dir = str(path.parent.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        plate_dir = str(path.parent)
    started = (1 if bool(rec["started"]) else 0) if rec.get("started") is not None else None
    conn.execute(
        """
        INSERT OR REPLACE INTO sends (
            source_path, repo, sent_at, plate_dir, gcode_name, gcode_sha256, host, started, job_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            src_key, repo_name, str(rec.get("sent_at") or ""), plate_dir,
            str(rec.get("name") or rec.get("gcode") or ""), str(rec.get("gcode_sha256") or ""),
            str(rec.get("host") or ""), started, str(rec.get("job_id") or ""),
        ),
    )
    return 1, ""


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], int]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, 1
    end_idx = None
    for i in range(1, min(len(lines), 120)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, 1
    fm_text = "\n".join(lines[1:end_idx])
    try:
        fm = yaml.load(fm_text, Loader=YAML_LOADER)
        return (fm if isinstance(fm, dict) else {}), end_idx + 2
    except Exception:
        fm: dict[str, Any] = {}
        for ln in lines[1:end_idx]:
            m = re.match(r"^([a-zA-Z0-9_-]+):\s*(.+)$", ln)
            if m:
                fm[m.group(1)] = m.group(2).strip().strip("\"'")
        return fm, end_idx + 2


def _classify_markdown(
    path: Path,
    fm: dict[str, Any],
    title: str,
    sample: str,
    retired_printers: set[str],
) -> tuple[str, str, str, str]:
    parts = [p.lower() for p in path.parts]
    fname = path.name.lower()

    project = str(fm.get("project") or "")
    if not project and "projects" in parts:
        idx = parts.index("projects")
        if idx + 1 < len(parts):
            project = path.parts[idx + 1]
    elif not project and "shared" in parts:
        project = "shared"

    note_type = str(fm.get("type") or "").lower()
    if fname == "_index.md":
        note_type = "index"
    elif fname in ("_log.md", "_state-archive.md") or "archive" in parts or any(p.startswith(".archived") for p in parts):
        note_type = "archive"
    elif not note_type:
        if "decisions" in parts:
            note_type = "decision"
        elif "sessions" in parts:
            note_type = "session"
        elif "wiki" in parts:
            note_type = "wiki"
        elif "patterns" in parts:
            note_type = "pattern"
        elif "stack-references" in parts:
            note_type = "stack-ref"
        elif "debugging" in parts:
            note_type = "debugging"
        elif fname == "readme.md":
            note_type = "readme"
        else:
            note_type = "note"

    status = str(fm.get("status") or "").lower()
    if note_type == "archive":
        status = "archive"
    elif not status:
        if re.search(r"\b(?:superseded|obsolete|deprecated|retired)\b", f"{title} {sample[:400]}", re.I):
            status = "superseded"
        else:
            status = "active"

    explicit_hw = str(fm.get("hardware_scope") or fm.get("printer") or "").strip().lower()
    hw_blob = f"{fname} {title} {fm.get('tags', '')} {sample[:500]}"
    detected_printers = {canon for pat, canon in _PRINTER_PATTERNS if pat.search(hw_blob)}
    for rp in retired_printers:
        if re.search(rf"(?<![a-z0-9]){re.escape(rp)}(?![a-z0-9])", hw_blob.lower()):
            detected_printers.add(rp)

    if explicit_hw:
        hardware_scope = explicit_hw
    elif detected_printers:
        active_printers = sorted(p for p in detected_printers if p not in retired_printers)
        retired_found = sorted(p for p in detected_printers if p in retired_printers)
        if active_printers:
            hardware_scope = active_printers[0]
        elif retired_found:
            hardware_scope = retired_found[0]
        else:
            hardware_scope = "general"
    else:
        hardware_scope = "general"

    if hardware_scope in retired_printers and status == "active" and note_type in ("decision", "wiki", "session"):
        status = "historical"

    return project, note_type, status, hardware_scope


def _index_markdown(
    conn: sqlite3.Connection,
    path: Path,
    repo_name: str,
    src_key: str,
    retired_printers: set[str],
    default_project: str = "",
) -> tuple[int, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    fm, body_start = _parse_frontmatter(text)
    lines = text.splitlines()

    seen_links: set[tuple[str, str]] = set()
    for m in _WIKILINK_RE.finditer(text):
        target = m.group(1).strip()
        label = (m.group(2) or "").strip()
        if target and (target, label) not in seen_links:
            seen_links.add((target, label))
            conn.execute("INSERT INTO doc_links(from_path, to_target, link_text) VALUES(?, ?, ?)", (src_key, target, label))

    title = str(fm.get("title") or "")
    sections: list[tuple[str, int, int, list[str]]] = []
    cur_heading, cur_start, cur_buf = "(intro)", body_start, []

    for lineno in range(body_start, len(lines) + 1):
        line = lines[lineno - 1]
        hm = _HEADING_RE.match(line)
        if hm:
            hashes, htext = hm.group(1), hm.group(2).strip()
            if len(hashes) == 1 and not title:
                title = htext
            if len(hashes) <= 2:
                if any(x.strip() for x in cur_buf):
                    sections.append((cur_heading, cur_start, lineno - 1, cur_buf))
                cur_heading, cur_start, cur_buf = htext, lineno, [line]
                continue
        cur_buf.append(line)
    if any(x.strip() for x in cur_buf):
        sections.append((cur_heading, cur_start, len(lines), cur_buf))

    if not title:
        title = path.stem
    sample = "\n".join(lines[body_start - 1 : body_start + 30])
    project, note_type, status, hw_scope = _classify_markdown(path, fm, title, sample, retired_printers)
    if not project:
        project = default_project
    date = _extract_date(fm.get("date"), path.name, fallback_mtime=path.stat().st_mtime)
    tags = _join_text(fm.get("tags"))
    supersedes = _join_text(fm.get("supersedes"))

    rows_added = 0
    for heading, sline, eline, buf in sections:
        body = "\n".join(buf).strip()
        if not body:
            continue
        chunks: list[tuple[int, int, str]] = []
        if len(body) <= 12000:
            chunks.append((sline, eline, body))
        else:
            acc: list[str] = []
            acc_len = 0
            c_start = sline
            for offset, ln in enumerate(buf):
                if acc and acc_len + len(ln) > 10000:
                    chunks.append((c_start, sline + offset - 1, "\n".join(acc)))
                    acc, acc_len, c_start = [], 0, sline + offset
                acc.append(ln)
                acc_len += len(ln) + 1
            if acc:
                chunks.append((c_start, eline, "\n".join(acc)))

        for cs, ce, cbody in chunks:
            cur = conn.execute(
                """
                INSERT INTO docs_sections (
                    repo, project, note_type, date, status, supersedes,
                    hardware_scope, tags, title, heading, body, source_path, start_line, end_line
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (repo_name, project, note_type, date, status, supersedes, hw_scope, tags, title, heading, cbody, src_key, cs, ce),
            )
            conn.execute(
                """
                INSERT INTO docs_sections_fts (
                    rowid, project, note_type, status, hardware_scope, tags, title, heading, body
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cur.lastrowid, project, note_type, status, hw_scope, tags, title, heading, cbody),
            )
            rows_added += 1

    return rows_added, ""


def _infer_project_from_session_path(path: Path) -> str:
    parent = path.parent.name.strip("-")
    if not parent:
        return ""
    for marker in ("projects-", "repos-", "workspaces-", "ai-projects-"):
        if marker in parent:
            return parent.split(marker, 1)[1]
    return parent.split("-")[-1]


def _summarize_tool_call(tc: dict[str, Any]) -> str:
    name = str(tc.get("name") or "")
    args = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
    if name in ("read", "write", "edit"):
        p = str(args.get("path") or "")
        return f"{name}({p})" if p else name
    if name == "bash":
        cmd = re.sub(r"\s+", " ", str(args.get("command") or "")).strip()
        return f"bash({cmd[:120]})" if cmd else "bash"
    if name == "cad_subagent":
        return f"cad_subagent({args.get('task_kind','')}: {str(args.get('objective',''))[:80]})"
    return name


def _index_session_jsonl_incremental(
    conn: sqlite3.Connection,
    path: Path,
    src_key: str,
    prev_offset: int,
    prev_seq: int,
    prev_rows: int,
) -> tuple[int, int, int, str]:
    """Append-only incremental parser for Pi session JSONL logs.

    Strips base64 images, thinking blocks, and giant toolResult dumps; indexes
    user turns, assistant text + compact tool call summaries, compactions,
    model changes, and custom subagent receipts.
    Returns (new_byte_offset, new_last_seq, total_row_count, parse_error).
    """
    session_id = path.stem
    project = _infer_project_from_session_path(path)
    session_date = _extract_date(path.name, fallback_mtime=path.stat().st_mtime)

    try:
        with path.open("rb") as fh:
            first_raw = fh.readline()
            if first_raw:
                try:
                    hdr = json.loads(first_raw.decode("utf-8", errors="replace"))
                    if isinstance(hdr, dict) and hdr.get("type") == "session" and hdr.get("cwd"):
                        project = Path(str(hdr["cwd"])).name or project
                except Exception:
                    pass

            fh.seek(prev_offset)
            seq = prev_seq
            added = 0
            cur_offset = prev_offset
            while True:
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    break
                cur_offset += len(raw_line)
                seq += 1
                try:
                    row = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue

                rtype = row.get("type")
                ts = str(row.get("timestamp") or "")
                ev_date = _extract_date(ts, session_date)

                role = ""
                model = ""
                text = ""
                tool_sum = ""

                if rtype == "message":
                    msg = row.get("message") or {}
                    mrole = msg.get("role")
                    if mrole in ("toolResult", "system"):
                        continue
                    role = str(mrole or "")
                    if msg.get("model"):
                        prov = msg.get("provider") or ""
                        model = f"{prov}/{msg['model']}" if prov else str(msg["model"])
                    content = msg.get("content")
                    text_parts: list[str] = []
                    tools: list[str] = []
                    img_count = 0
                    if isinstance(content, str):
                        text_parts.append(content)
                    elif isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = blk.get("type")
                            if btype == "text" and blk.get("text"):
                                text_parts.append(str(blk["text"]))
                            elif btype == "image":
                                img_count += 1
                            elif btype == "toolCall":
                                tools.append(_summarize_tool_call(blk))
                    if img_count:
                        text_parts.append(f"[+{img_count} image(s)]")
                    text = "\n".join(text_parts).strip()
                    tool_sum = "; ".join(tools[:8])
                    if not text and not tool_sum:
                        continue
                    if role == "assistant" and not text and not any(
                        t.startswith(("write(", "edit(", "cad_subagent(")) for t in tools
                    ):
                        continue
                elif rtype == "compaction":
                    role = "compaction"
                    text = str(row.get("summary") or "").strip()
                    if not text:
                        continue
                elif rtype == "model_change":
                    role = "model_change"
                    prov = row.get("provider") or ""
                    mid = row.get("modelId") or row.get("model") or ""
                    model = f"{prov}/{mid}" if prov else str(mid)
                    text = f"Switched model to {model}"
                elif rtype == "custom" and row.get("customType") == "cad-subagent-run":
                    role = "subagent"
                    d = row.get("data") if isinstance(row.get("data"), dict) else {}
                    model = str(d.get("model") or "")
                    text = f"[{d.get('taskKind','')}] status={d.get('status','')} · {d.get('objective','')}"
                    tool_sum = f"turns={d.get('turns',0)} usd={d.get('estimatedUsd',0)}"
                else:
                    continue

                if len(text) > MAX_SESSION_TEXT_CHARS:
                    text = text[:MAX_SESSION_TEXT_CHARS] + "…"
                if len(tool_sum) > 500:
                    tool_sum = tool_sum[:500] + "…"

                cur = conn.execute(
                    """
                    INSERT INTO session_events (
                        session_id, project, date, timestamp, seq, role, model, text, tool_summary, source_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, project, ev_date, ts, seq, role, model, text, tool_sum, src_key),
                )
                conn.execute(
                    """
                    INSERT INTO session_events_fts (
                        rowid, project, role, model, text, tool_summary
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cur.lastrowid, project, role, model, text, tool_sum),
                )
                added += 1

            return cur_offset, seq, prev_rows + added, ""
    except Exception as exc:
        return prev_offset, prev_seq, prev_rows, f"{exc.__class__.__name__}: {exc}"


def sync_all(
    *,
    db_path: Path,
    notes_dirs: list[Path],
    cad_repos: list[Path],
    photos_files: list[Path],
    sessions_dirs: list[Path],
    retired_printers: set[str] | None = None,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    db_path = db_path.resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    retired = {str(x).strip().lower() for x in (retired_printers or set()) if str(x).strip()}
    retired_key = ",".join(sorted(retired))

    conn = sqlite3.connect(str(db_path))
    try:
        recreated = ensure_schema(conn, retired_key=retired_key, force_rebuild=force_rebuild)
        existing = {
            r[0]: (r[1], r[2], r[3], r[4], r[5], r[6])
            for r in conn.execute(
                "SELECT source_path, kind, mtime_ns, size, byte_offset, last_seq, row_count FROM file_state"
            ).fetchall()
        }

        discovered: list[tuple[Path, str, str, Path | None, str]] = []
        seen_keys: set[str] = set()

        def add_item(p: Path, kind: str, repo_root: Path | None, repo_name: str) -> None:
            key = str(p.resolve())
            if key in seen_keys:
                return
            seen_keys.add(key)
            discovered.append((p, kind, key, repo_root, repo_name))

        for nd in notes_dirs:
            if not nd.is_dir():
                continue
            for p in sorted(nd.rglob("*.md")):
                if not p.is_file():
                    continue
                if any(part in (".git", ".obsidian", "node_modules", ".cache") for part in p.parts):
                    continue
                add_item(p, "doc", nd, nd.name)

        for cr in cad_repos:
            if not cr.is_dir():
                continue
            rname = cr.name
            pdir = cr / "parts"
            if pdir.is_dir():
                for p in sorted(pdir.rglob("spec.yaml")):
                    if p.is_file() and "_TEMPLATE" not in p.parts:
                        add_item(p, "spec", cr, rname)
                for p in sorted(pdir.rglob("*.yaml")):
                    if p.is_file() and "qa" in p.parts and "_TEMPLATE" not in p.parts:
                        add_item(p, "qa", cr, rname)
                for p in sorted(pdir.rglob("README.md")):
                    if p.is_file() and "_TEMPLATE" not in p.parts:
                        add_item(p, "doc", cr, rname)
            meas = cr / "research" / "results" / "measurements.csv"
            if meas.is_file():
                add_item(meas, "measurements", cr, rname)
            bdir = cr / "build"
            if bdir.is_dir():
                for p in sorted(bdir.rglob("sent.json")):
                    if p.is_file():
                        add_item(p, "send", cr, rname)

        for pf in photos_files:
            if pf.is_file():
                add_item(pf, "photos", pf.parent, "media")

        for sd in sessions_dirs:
            if not sd.is_dir():
                continue
            for p in sorted(sd.rglob("*.jsonl")):
                if p.is_file():
                    add_item(p, "session", sd, "pi-sessions")

        updated = unchanged = pruned = appended = errors = 0

        with conn:
            for old_key, (old_kind, *_rest) in existing.items():
                if old_key not in seen_keys:
                    _delete_for_source(conn, old_key, old_kind)
                    conn.execute("DELETE FROM file_state WHERE source_path = ?", (old_key,))
                    pruned += 1

            for p, kind, skey, rpath, rname in discovered:
                try:
                    st = p.stat()
                except OSError:
                    continue
                prev = existing.get(skey)
                if prev and prev[0] == kind and prev[1] == st.st_mtime_ns and prev[2] == st.st_size:
                    unchanged += 1
                    continue

                if kind == "session":
                    if prev and prev[0] == "session" and st.st_size >= prev[3] and prev[3] > 0:
                        new_off, new_seq, tot_rows, err = _index_session_jsonl_incremental(
                            conn, p, skey, prev[3], prev[4], prev[5]
                        )
                        appended += 1
                    else:
                        if prev:
                            _delete_for_source(conn, skey, prev[0])
                        new_off, new_seq, tot_rows, err = _index_session_jsonl_incremental(
                            conn, p, skey, 0, 0, 0
                        )
                        updated += 1
                    if err:
                        errors += 1
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO file_state(
                            source_path, repo, kind, mtime_ns, size, byte_offset, last_seq, row_count, parse_error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (skey, rname, kind, st.st_mtime_ns, st.st_size, new_off, new_seq, tot_rows, err),
                    )
                    continue

                if prev:
                    _delete_for_source(conn, skey, prev[0])

                if kind == "spec" and rpath:
                    rc, err = _index_spec(conn, p, rpath, rname, skey)
                elif kind == "qa" and rpath:
                    rc, err = _index_qa(conn, p, rpath, rname, skey, retired)
                elif kind == "measurements":
                    rc, err = _index_measurements_csv(conn, p, rname, skey, retired)
                elif kind == "photos":
                    rc, err = _index_photos_jsonl(conn, p, rname, skey)
                elif kind == "send" and rpath:
                    rc, err = _index_send(conn, p, rpath, rname, skey)
                elif kind == "doc":
                    rc, err = _index_markdown(conn, p, rname, skey, retired, default_project=rname)
                else:
                    rc, err = 0, ""

                if err:
                    errors += 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO file_state(
                        source_path, repo, kind, mtime_ns, size, byte_offset, last_seq, row_count, parse_error
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (skey, rname, kind, st.st_mtime_ns, st.st_size, rc, err),
                )
                updated += 1

            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_utc', ?)",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),),
            )

        counts = {
            tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in ("parts", "print_evidence", "docs_sections", "doc_links", "sends", "session_events", "file_state")
        }
    finally:
        conn.close()

    return {
        "db_path": str(db_path),
        "db_mb": round((db_path.stat().st_size if db_path.exists() else 0) / (1024 * 1024), 2),
        "recreated": recreated,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        "updated_files": updated,
        "appended_sessions": appended,
        "unchanged_files": unchanged,
        "pruned_files": pruned,
        "parse_errors": errors,
        "counts": counts,
    }


def open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_readonly_authorizer)
    return conn


_FTS_BOOL_OPS = {"AND", "OR", "NOT", "NEAR"}


def _sanitize_fts(raw: str, *, mode: str = "and") -> str:
    tokens: list[str] = []
    explicit_or = False
    for m in re.finditer(r'"([^"]+)"|([A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*)', raw.strip()):
        if m.group(1):
            phrase = re.sub(r'["*]+', " ", m.group(1)).strip()
            if phrase:
                tokens.append(f'"{phrase}"')
        elif m.group(2):
            tok = m.group(2)
            # Treat uppercase FTS5 boolean keywords as intent/separators rather than raw tokens
            # (raw unquoted `AND OR` crashes SQLite FTS5 with a syntax error).
            if tok in _FTS_BOOL_OPS:
                if tok == "OR":
                    explicit_or = True
                continue
            tokens.append(f'"{tok}"')
    if not tokens:
        return ""
    joiner = " OR " if (mode == "or" or explicit_or) else " AND "
    return joiner.join(tokens)


def run_readonly_sql(db_path: Path, sql: str, *, limit: int = 50) -> dict[str, Any]:
    stmt = sql.strip().rstrip(";").strip()
    if not stmt:
        raise ValueError("Empty SQL query")
    if ";" in stmt:
        raise ValueError("Multiple SQL statements are not allowed")
    head = stmt.split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH"):
        raise ValueError(f"Only SELECT / WITH queries are allowed (got {head!r})")
    cap = max(1, min(int(limit), MAX_LIMIT))
    conn = open_readonly(db_path)
    try:
        cur = conn.execute(stmt)
        cols = [d[0] for d in (cur.description or [])]
        raw_rows = cur.fetchmany(cap + 1)
        truncated = len(raw_rows) > cap
        rows = []
        for r in raw_rows[:cap]:
            item = {}
            for k in cols:
                v = r[k]
                if isinstance(v, str) and len(v) > MAX_CELL_CHARS:
                    v = v[:MAX_CELL_CHARS] + "…"
                item[k] = v
            rows.append(item)
        return {"columns": cols, "row_count": len(rows), "truncated": truncated, "rows": rows}
    finally:
        conn.close()


def search_memory(
    db_path: Path,
    query: str,
    *,
    scope: str = "all",
    project: str | None = None,
    material: str | None = None,
    printer: str | None = None,
    part: str | None = None,
    note_type: str | None = None,
    role: str | None = None,
    include_historical: bool = False,
    limit: int = 8,
) -> dict[str, Any]:
    cap = max(1, min(int(limit), MAX_LIMIT))
    mat_norm = normalize_material(material) or (material.upper() if material else "")
    prn_norm = normalize_printer(printer) or (printer.lower() if printer else "")
    conn = open_readonly(db_path)
    res: dict[str, Any] = {"query": query, "evidence": [], "docs": [], "sessions": []}
    try:
        if scope in ("all", "evidence"):
            where, params = [], []
            if mat_norm:
                where.append("UPPER(e.material) = ?")
                params.append(mat_norm)
            if prn_norm:
                where.append("LOWER(e.printer) = ?")
                params.append(prn_norm)
            if part:
                where.append("LOWER(e.part_id) LIKE ?")
                params.append(f"%{part.lower()}%")
            if project:
                where.append("LOWER(e.repo) = ?")
                params.append(project.lower())
            if not include_historical:
                where.append("e.is_historical = 0")
            wsql = (" AND " + " AND ".join(where)) if where else ""
            if query.strip():
                for mode in ("and", "or"):
                    fq = _sanitize_fts(query, mode=mode)
                    if not fq:
                        break
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            f"""
                            SELECT e.id, e.repo, e.source_kind, e.date, e.part_id, e.iteration_id,
                                   e.material, e.printer, e.nozzle, e.feature, e.nominal_mm, e.measured_mm,
                                   e.reading, substr(e.objective, 1, 160) AS objective,
                                   snippet(print_evidence_fts, 10, '[', ']', '…', 26) AS snippet,
                                   substr(e.verbatim_text, 1, 240) AS verbatim_preview,
                                   substr(e.next_change, 1, 180) AS next_change,
                                   e.source_path, e.line_no, round(bm25(print_evidence_fts), 3) AS rank
                            FROM print_evidence_fts
                            JOIN print_evidence e ON e.id = print_evidence_fts.rowid
                            WHERE print_evidence_fts MATCH ? {wsql}
                            ORDER BY bm25(print_evidence_fts), e.date DESC
                            LIMIT ?
                            """,
                            [fq] + params + [cap],
                        ).fetchall()
                    ]
                    if rows or mode == "or":
                        for r in rows:
                            if not r.get("snippet"):
                                r["snippet"] = r.get("verbatim_preview") or r.get("objective") or ""
                            r.pop("verbatim_preview", None)
                        res["evidence"] = rows
                        break
            else:
                res["evidence"] = [
                    dict(r)
                    for r in conn.execute(
                        f"""
                        SELECT e.id, e.repo, e.source_kind, e.date, e.part_id, e.iteration_id,
                               e.material, e.printer, e.nozzle, e.reading,
                               substr(e.verbatim_text, 1, 260) AS snippet, e.source_path, e.line_no
                        FROM print_evidence e WHERE 1=1 {wsql}
                        ORDER BY e.date DESC, e.id DESC LIMIT ?
                        """,
                        params + [cap],
                    ).fetchall()
                ]

        if scope in ("all", "docs"):
            where, params = [], []
            if project:
                where.append("LOWER(d.project) = ?")
                params.append(project.lower())
            if note_type:
                where.append("LOWER(d.note_type) = ?")
                params.append(note_type.lower())
            if prn_norm:
                where.append("(LOWER(d.hardware_scope) = ? OR LOWER(d.hardware_scope) = 'general')")
                params.append(prn_norm)
            if not include_historical:
                where.append("d.status NOT IN ('superseded', 'archive', 'retired', 'historical')")
                where.append("d.note_type != 'archive'")
            wsql = (" AND " + " AND ".join(where)) if where else ""
            if query.strip():
                for mode in ("and", "or"):
                    fq = _sanitize_fts(query, mode=mode)
                    if not fq:
                        break
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            f"""
                            SELECT d.id, d.project, d.note_type, d.date, d.status, d.hardware_scope,
                                   d.title, d.heading,
                                   snippet(docs_sections_fts, 7, '[', ']', '…', 26) AS snippet,
                                   d.source_path, d.start_line, d.end_line,
                                   round(bm25(docs_sections_fts), 3) AS rank
                            FROM docs_sections_fts
                            JOIN docs_sections d ON d.id = docs_sections_fts.rowid
                            WHERE docs_sections_fts MATCH ? {wsql}
                            ORDER BY bm25(docs_sections_fts), d.date DESC
                            LIMIT ?
                            """,
                            [fq] + params + [cap],
                        ).fetchall()
                    ]
                    if rows or mode == "or":
                        res["docs"] = rows
                        break

        if scope in ("all", "sessions"):
            where, params = [], []
            if project:
                where.append("LOWER(s.project) = ?")
                params.append(project.lower())
            if role:
                where.append("LOWER(s.role) = ?")
                params.append(role.lower())
            wsql = (" AND " + " AND ".join(where)) if where else ""
            if query.strip():
                for mode in ("and", "or"):
                    fq = _sanitize_fts(query, mode=mode)
                    if not fq:
                        break
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            f"""
                            SELECT s.session_id, s.project, s.date, s.seq, s.role, s.model,
                                   snippet(session_events_fts, 3, '[', ']', '…', 28) AS snippet,
                                   s.tool_summary, round(bm25(session_events_fts), 3) AS rank
                            FROM session_events_fts
                            JOIN session_events s ON s.id = session_events_fts.rowid
                            WHERE session_events_fts MATCH ? {wsql}
                            ORDER BY bm25(session_events_fts), s.date DESC
                            LIMIT ?
                            """,
                            [fq] + params + [cap],
                        ).fetchall()
                    ]
                    if rows or mode == "or":
                        res["sessions"] = rows
                        break
    finally:
        conn.close()
    return res


def read_session_window(db_path: Path, session_id: str, from_seq: int, to_seq: int) -> dict[str, Any]:
    conn = open_readonly(db_path)
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT session_id, project, date, timestamp, seq, role, model, text, tool_summary
                FROM session_events
                WHERE session_id LIKE ? AND seq BETWEEN ? AND ?
                ORDER BY seq ASC
                LIMIT 80
                """,
                (f"%{session_id}%", int(from_seq), int(to_seq)),
            ).fetchall()
        ]
        return {"session_id": session_id, "from_seq": from_seq, "to_seq": to_seq, "turns": rows}
    finally:
        conn.close()


def describe_schema(db_path: Path) -> dict[str, Any]:
    conn = open_readonly(db_path)
    try:
        tables = {}
        for tbl in ("parts", "print_evidence", "docs_sections", "doc_links", "sends", "session_events"):
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone()
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            tables[tbl] = {"rows": cnt, "ddl": row[0] if row else ""}
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        return {"db_path": str(db_path.resolve()), "meta": meta, "tables": tables}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Cross-project Agent Memory SQLite+FTS5 engine.")
    ap.add_argument("--cwd", default=".", help="Working directory for workspace discovery")
    ap.add_argument("--config", default=None, help="Optional JSON config file")
    ap.add_argument("--db", default=None, help="Override SQLite DB path")
    ap.add_argument("--notes-dir", action="append", default=None)
    ap.add_argument("--cad-repo", action="append", default=None)
    ap.add_argument("--photos", action="append", default=None)
    ap.add_argument("--sessions-dir", action="append", default=None)
    ap.add_argument("--retired-printer", action="append", default=None)
    ap.add_argument("--no-sessions", action="store_true")
    ap.add_argument("--no-sync", action="store_true")
    ap.add_argument("--json", action="store_true")

    sub = ap.add_subparsers(dest="cmd", required=True)
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("--full", action="store_true")

    p_search = sub.add_parser("search")
    p_search.add_argument("query", nargs="?", default="")
    p_search.add_argument("--scope", choices=("all", "evidence", "docs", "sessions"), default="all")
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--material", default=None)
    p_search.add_argument("--printer", default=None)
    p_search.add_argument("--part", default=None)
    p_search.add_argument("--note-type", default=None)
    p_search.add_argument("--role", default=None)
    p_search.add_argument("--include-historical", action="store_true")
    p_search.add_argument("--limit", type=int, default=8)

    p_sql = sub.add_parser("sql")
    p_sql.add_argument("statement")
    p_sql.add_argument("--limit", type=int, default=50)

    p_sw = sub.add_parser("session-window")
    p_sw.add_argument("session_id")
    p_sw.add_argument("--from-seq", type=int, required=True)
    p_sw.add_argument("--to-seq", type=int, required=True)

    sub.add_parser("schema")
    sub.add_parser("status")

    args = ap.parse_args(argv)
    default_cfg = _default_agent_dir() / "agent-memory.json"
    disc = discover_sources(Path(args.cwd), Path(args.config) if args.config else default_cfg)

    db_path = Path(args.db).resolve() if args.db else disc["db_path"]
    notes_dirs = [Path(p).resolve() for p in args.notes_dir] if args.notes_dir is not None else disc["notes_dirs"]
    cad_repos = [Path(p).resolve() for p in args.cad_repo] if args.cad_repo is not None else disc["cad_repos"]
    photos_files = [Path(p).resolve() for p in args.photos] if args.photos is not None else disc["photos_files"]
    sessions_dirs = [] if args.no_sessions else (
        [Path(p).resolve() for p in args.sessions_dir] if args.sessions_dir is not None else disc["sessions_dirs"]
    )
    retired_printers = (
        {x.strip().lower() for x in args.retired_printer if x.strip()}
        if args.retired_printer is not None
        else disc["retired_printers"]
    )

    if args.cmd == "sync":
        st = sync_all(
            db_path=db_path, notes_dirs=notes_dirs, cad_repos=cad_repos,
            photos_files=photos_files, sessions_dirs=sessions_dirs,
            retired_printers=retired_printers, force_rebuild=args.full,
        )
        print(json.dumps(st, indent=2))
        return 0

    sync_stats = None
    if not args.no_sync or not db_path.exists():
        sync_stats = sync_all(
            db_path=db_path, notes_dirs=notes_dirs, cad_repos=cad_repos,
            photos_files=photos_files, sessions_dirs=sessions_dirs,
            retired_printers=retired_printers,
        )

    if args.cmd == "status":
        sch = describe_schema(db_path)
        out = {
            "db_path": str(db_path),
            "db_mb": round(db_path.stat().st_size / (1024 * 1024), 2) if db_path.exists() else 0,
            "sources": {
                "notes_dirs": [str(p) for p in notes_dirs],
                "cad_repos": [str(p) for p in cad_repos],
                "photos_files": [str(p) for p in photos_files],
                "sessions_dirs": [str(p) for p in sessions_dirs],
                "retired_printers": sorted(retired_printers),
            },
            "counts": {k: v["rows"] for k, v in sch["tables"].items()},
            "sync": sync_stats,
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "schema":
        print(json.dumps(describe_schema(db_path), indent=2))
        return 0

    if args.cmd == "search":
        out = search_memory(
            db_path, args.query, scope=args.scope, project=args.project,
            material=args.material, printer=args.printer, part=args.part,
            note_type=args.note_type, role=args.role,
            include_historical=args.include_historical, limit=args.limit,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "sql":
        try:
            out = run_readonly_sql(db_path, args.statement, limit=args.limit)
        except (ValueError, sqlite3.Error) as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 2
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "session-window":
        out = read_session_window(db_path, args.session_id, args.from_seq, args.to_seq)
        print(json.dumps(out, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
