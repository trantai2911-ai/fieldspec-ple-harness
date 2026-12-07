# FieldSpec-PV v3 — Constraint-Verified Engineering Agent Harness for PLE

**FieldSpec-PV v3** is an Apache-2.0 multi-phase engineering agent harness built for the **Google – Agent Harness on Physical-Engineering's Last Exam (PLE)** competition.

## Core Innovations (Empirically Motivated by Dev-Set Telemetry)
1. **Zero-Token Pre-Flight Workspace & Package Inventory (`audit.scan_workspace_inventory`):** Scans exact real file paths under `workdir`, `/app`, and `/filesystem` plus pre-installed Python engineering libraries (`openpyxl`, `ezdxf`, `pypdf`, `python-docx`, `numpy`, `scipy`, `ifcopenshell`, etc.) before turn 1 so models never hallucinate filenames (`ENOENT` loops) or waste turns calling `pip install` inside offline containers.
2. **Symmetric Binary I/O Guards (`BinaryWriteGuard` + `BinaryReadGuard`):** Immediately blocks writing text/code directly into binary extensions (`.xlsx`, `.docx`, `.pdf`, `.zip`, `.png`) AND blocks raw binary `read_file` dumps (`PK\x03\x04...`), directing the agent to inspect and generate binary deliverables cleanly via Python scripts in `bash`.
3. **Fuzzy-Path LoopBreaker & `ProgressWatchdog` (`PhaseAgent.run_tool`):** Fuzzy-matches mistyped `ENOENT` paths against the real workspace inventory, breaks repeated failing tool calls (`>= 2`), and detects passive read-only/`ls` spin loops (`exit_code=0` stalls) so the agent transitions quickly to Python execution.
4. **Pre-Deadline `PackagingAlert` + Deterministic Deliverable Gate (`audit.py`):** Monitors remaining phase budget and runs `zipfile.testzip()`, `py_compile`, PDF/IFC header checks, and non-empty deliverable audits before finalization so required packages (`submission.zip`, `solution.py`, `model.ifc`) are always written and verified on disk.
5. **3-Phase Constraint-Verified Execution (`serve.py`):**
   - **Phase 1 (Read-Only Spec & Hard-Constraint Planner):** Extracts deliverables, hard constraints (`G = 1` gate in PLE's `s = 0.4p + 0.6 G O'`), objectives, and Python verification tests.
   - **Phase 2 (Code-First Worker + Deterministic Audit Gate):** Computes every figure in Python, builds deliverables early, and passes the zero-token format gate.
   - **Phase 3 (Fresh-Context Independent Verifier & Targeted Repair):** Independently recomputes critical constraints on disk and executes targeted repairs with adaptive reasoning effort to optimize the Stage 2 performance–cost Pareto frontier on `google-cloud/gemini-4-neon`.
