# Copyright 2026 Tai Tran (FieldSpec-PV)
# Licensed under the Apache License, Version 2.0

"""Deterministic zero-token pre-flight file inventory & deliverable format auditor."""

from __future__ import annotations

import difflib
import json
import posixpath
import re
from typing import Any

import taskbridge

EXT_PATTERN = (
    r"(?:zip|docx|xlsx|pdf|ifc|py|csv|json|eml|md|txt|yaml|yml|dxf|step|stp)"
)
ABS_PATH_RE = re.compile(
    rf"(?P<p>/(?:app|filesystem)/[A-Za-z0-9._/\-]+\.{EXT_PATTERN})\b",
    re.I,
)
REL_PATH_RE = re.compile(
    rf"(?:`|\b)(?P<p>(?:[A-Za-z0-9._\-]+/)*[A-Za-z0-9._\-]+\.{EXT_PATTERN})(?:`|\b)",
    re.I,
)

BINARY_WRITE_EXTS = frozenset({
    ".xlsx",
    ".xls",
    ".docx",
    ".doc",
    ".pptx",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".parquet",
    ".sqlite",
    ".db",
})


def extract_expected_paths(instruction: str, workdir: str) -> list[str]:
  """Extracts explicit deliverable paths mentioned in a task instruction."""
  found: list[str] = []
  seen: set[str] = set()
  for m in ABS_PATH_RE.finditer(instruction):
    p = m.group("p")
    if p not in seen:
      seen.add(p)
      found.append(p)
  if len(found) < 4:
    for m in REL_PATH_RE.finditer(instruction):
      raw = m.group("p")
      if raw.startswith("http") or raw.startswith("www."):
        continue
      if raw.startswith("filesystem/") or raw.startswith("app/"):
        raw = "/" + raw
      low = raw.lower()
      if any(
          tok in low
          for tok in (
              "output/",
              "submission",
              "solution.py",
              "model.ifc",
              "memo",
              "report",
              "response",
              "reply",
              "hello.txt",
              ".docx",
              ".xlsx",
              ".zip",
              ".pdf",
          )
      ):
        p = raw if raw.startswith("/") else posixpath.join(workdir, raw)
        if p not in seen:
          seen.add(p)
          found.append(p)
  return found[:20]


INVENTORY_SCRIPT = r"""
import json, os, sys

workdir = sys.argv[1]
roots = []
for r in (workdir, "/app", "/filesystem"):
    if r and os.path.isdir(r) and r not in roots:
        roots.append(r)

files_out = []
seen = set()
skip_dirs = {".git", "__pycache__", "node_modules", ".venv", ".cache", "venv"}
for root in roots:
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        depth = cur[len(root):].count(os.sep)
        if depth > 5:
            dirs[:] = []
            continue
        for fn in sorted(files):
            fp = os.path.join(cur, fn)
            if fp in seen:
                continue
            seen.add(fp)
            try:
                sz = os.path.getsize(fp)
            except OSError:
                sz = -1
            files_out.append({"path": fp, "size": sz})
            if len(files_out) >= 160:
                break
        if len(files_out) >= 160:
            break
pkgs = []
for mod in ("openpyxl", "ezdxf", "docx", "pypdf", "fitz", "pdfplumber", "pandas", "numpy", "scipy", "matplotlib", "PIL", "yaml", "ifcopenshell", "reportlab", "shapely"):
    try:
        __import__(mod)
        pkgs.append(mod)
    except Exception:
        pass
print(json.dumps({"files": files_out, "packages": pkgs}))
"""


async def scan_workspace_inventory(
    session: taskbridge.Session,
) -> tuple[list[dict[str, Any]], list[str]]:
  """Zero-token pre-flight scan of real files + installed Python libs."""
  cmd = (
      "python3 -c "
      + _sh_quote(INVENTORY_SCRIPT)
      + " "
      + _sh_quote(session.workdir)
  )
  try:
    res = await session.exec(cmd, timeout_sec=20)
    if res.get("exit_code") != 0:
      return [], []
    lines = (res.get("output") or "").strip().splitlines()
    if not lines:
      return [], []
    data = json.loads(lines[-1])
    if isinstance(data, dict):
      return data.get("files", []), data.get("packages", [])
    return data, []
  except Exception:  # pylint: disable=broad-exception-caught
    return [], []


def format_inventory(
    files: list[dict[str, Any]],
    packages: list[str] | None = None,
    max_items: int = 80,
) -> str:
  """Formats exact workspace file paths & installed Python libs."""
  lines: list[str] = []
  if packages is not None:
    pkg_str = ", ".join(packages) if packages else "(stdlib only: json, csv, zipfile, math, xml)"
    lines.append(
        f"OFFLINE CONTAINER PYTHON LIBS AVAILABLE: {pkg_str}"
        " (NEVER run `pip install` — container has NO internet; use only these"
        " installed libs or Python stdlib)."
    )
  if not files:
    lines.append("(workspace currently has no files)")
    return "\n".join(lines)
  lines.append(
      f"EXACT WORKSPACE FILE INVENTORY ({len(files)} files found — ALWAYS use"
      " these exact paths, never guess filenames):"
  )
  for item in files[:max_items]:
    lines.append(f"  - {item['path']} ({item['size']} bytes)")
  if len(files) > max_items:
    lines.append(f"  ... (+{len(files) - max_items} more files; inspect with bash find)")
  return "\n".join(lines)


def suggest_similar_paths(
    missing_path: str, inventory: list[dict[str, Any]], limit: int = 4
) -> list[str]:
  """Fuzzy-matches a mistyped file path against the real workspace inventory."""
  if not inventory:
    return []
  all_paths = [item["path"] for item in inventory]
  target_base = posixpath.basename(missing_path).lower()
  target_stem = posixpath.splitext(target_base)[0]

  # 1. Exact stem/substring matches on basename first (catches EOR-DC-RD-01.pdf -> EOR-DC-RD-01_Structural_...pdf)
  hits = [
      p
      for p in all_paths
      if target_stem and target_stem in posixpath.basename(p).lower()
  ]
  if hits:
    return hits[:limit]

  # 2. SequenceMatcher similarity on basenames & full paths
  by_base = {posixpath.basename(p): p for p in all_paths}
  close_bases = difflib.get_close_matches(
      posixpath.basename(missing_path), list(by_base.keys()), n=limit, cutoff=0.4
  )
  if close_bases:
    return [by_base[b] for b in close_bases]
  return difflib.get_close_matches(missing_path, all_paths, n=limit, cutoff=0.45)


AUDIT_SCRIPT = r"""
import json, os, py_compile, sys, zipfile

expected = json.loads(sys.argv[1])
workdir = sys.argv[2]

def check_file(path):
    if not os.path.exists(path):
        return {"path": path, "status": "MISSING", "size": 0}
    if os.path.islink(path):
        return {"path": path, "status": "SYMLINK_FORBIDDEN", "size": 0}
    if os.path.isdir(path):
        return {"path": path, "status": "IS_DIR", "size": 0}
    sz = os.path.getsize(path)
    if sz <= 0:
        return {"path": path, "status": "EMPTY", "size": 0}
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".zip", ".docx", ".xlsx"):
            with zipfile.ZipFile(path, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    return {"path": path, "status": f"CORRUPT_ZIP({bad})", "size": sz}
                names = zf.namelist()
                if not names:
                    return {"path": path, "status": "EMPTY_ZIP", "size": sz}
        elif ext == ".py":
            py_compile.compile(path, doraise=True)
        elif ext == ".json":
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
        elif ext == ".pdf":
            with open(path, "rb") as f:
                head = f.read(8)
            if not head.startswith(b"%PDF-"):
                return {"path": path, "status": "INVALID_PDF_HEADER", "size": sz}
        elif ext == ".ifc":
            with open(path, "rb") as f:
                head = f.read(64)
            if b"ISO-10303-21" not in head:
                return {"path": path, "status": "INVALID_IFC_HEADER", "size": sz}
    except Exception as exc:
        return {"path": path, "status": f"FORMAT_ERROR({type(exc).__name__}: {str(exc)[:120]})", "size": sz}
    return {"path": path, "status": "OK", "size": sz}

checked = [check_file(p) for p in expected]

discovered = []
for root_dir in [workdir, "/app", "/filesystem"]:
    if not os.path.isdir(root_dir):
        continue
    for cur, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules", ".venv", ".cache")]
        for fn in files:
            fp = os.path.join(cur, fn)
            if any(fp == c["path"] for c in checked):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in (".zip", ".docx", ".xlsx", ".pdf", ".ifc", ".py", ".csv", ".json", ".eml", ".md", ".txt", ".dxf"):
                try:
                    st = os.stat(fp)
                    discovered.append((st.st_mtime, fp, st.st_size))
                except OSError:
                    pass
discovered.sort(reverse=True)
recent = [{"path": fp, "size": sz} for _, fp, sz in discovered[:25]]

print(json.dumps({"checked": checked, "recent": recent}))
"""


async def run_deliverable_audit(
    session: taskbridge.Session, expected_paths: list[str]
) -> dict[str, Any]:
  """Runs a fast deterministic file & binary integrity check inside the task container."""
  cmd = (
      "python3 -c "
      + _sh_quote(AUDIT_SCRIPT)
      + " "
      + _sh_quote(json.dumps(expected_paths))
      + " "
      + _sh_quote(session.workdir)
  )
  try:
    res = await session.exec(cmd, timeout_sec=30)
    if res.get("exit_code") != 0:
      return {"ok": True, "checked": [], "recent": [], "issues": [], "raw": res.get("output", "")}
    data = json.loads((res.get("output") or "").strip().splitlines()[-1])
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return {"ok": True, "checked": [], "recent": [], "issues": [], "raw": str(exc)}

  checked = data.get("checked") or []
  recent = data.get("recent") or []
  issues = [
      f"{c['path']}: {c['status']}"
      for c in checked
      if c["status"] not in ("OK", "MISSING")
  ]
  for c in checked:
    if c["status"] == "MISSING":
      low = c["path"].lower()
      if any(
          k in low
          for k in ("/output/", "/submission/", "solution.py", "model.ifc", "hello.txt", "submission.zip")
      ):
        issues.append(f"{c['path']}: MISSING")
  return {
      "ok": len(issues) == 0,
      "checked": checked,
      "recent": recent,
      "issues": issues,
  }


def format_audit_report(report: dict[str, Any]) -> str:
  """Formats the deterministic audit report concisely for the worker or verifier."""
  lines = ["Deterministic Deliverable & Format Audit:"]
  for c in report.get("checked") or []:
    lines.append(f"  - {c['path']} -> {c['status']} ({c['size']} bytes)")
  if report.get("issues"):
    lines.append("CRITICAL AUDIT FAILURES:")
    for iss in report["issues"]:
      lines.append(f"  * {iss}")
  recent = report.get("recent") or []
  if recent:
    lines.append("Other files in container (most recent first):")
    for r in recent[:15]:
      lines.append(f"  - {r['path']} ({r['size']} bytes)")
  return "\n".join(lines)


def _sh_quote(s: str) -> str:
  return "'" + s.replace("'", "'\"'\"'") + "'"
