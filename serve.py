# Copyright 2026 Tai Tran (FieldSpec-PV)
# Licensed under the Apache License, Version 2.0

"""FieldSpec-PV v2: Multi-Phase Constraint-Verified Engineering Harness for PLE.

Upgrades in v2 (empirically motivated by dev-set telemetry):
  1. Zero-Token Pre-Flight Workspace Inventory (`audit.scan_workspace_inventory`):
     Injects exact real file paths under workdir, /app, and /filesystem before
     turn 1 so models never hallucinate filenames or burn turns on ENOENT errors.
  2. BinaryWriteGuard (`PhaseAgent.write_file`):
     Immediately rejects plain-text / source-code writes into binary extensions
     (.xlsx, .docx, .pdf, .zip, .png, etc.), directing the agent to run a Python
     generator script via `bash` instead.
  3. Fuzzy-Path LoopBreaker (`PhaseAgent.run_tool`):
     Automatically suggests close real workspace paths on ENOENT errors and
     injects a hard strategy-switch directive when identical failing tool calls
     repeat >= 2 times.
  4. 3-Phase Constraint-Verified Execution + Deterministic Deliverable Gate:
     Phase 1 (Read-Only Spec & Hard-Constraint Planner) -> Phase 2 (Code-First
     Worker + `audit.run_deliverable_audit` gate) -> Phase 3 (Fresh-Context
     Independent Verifier + Targeted Repair with adaptive reasoning effort).
"""

from __future__ import annotations

import json
import os
import posixpath
import sys
import time
from typing import Any

import audit
import engine
import taskbridge

MAX_VERIFY_ROUNDS = int(os.environ.get("MAX_VERIFY_ROUNDS", "2"))
ENABLE_MULTI_PHASE = os.environ.get("FIELDSPEC_MULTI_PHASE", "1") != "0"
# Optional cap for fast local dev benchmarking (leave unset / "0" for Stage 2!)
LOCAL_MAX_TASK_SEC = float(os.environ.get("FIELDSPEC_MAX_TASK_SEC", "0"))
LOCAL_NO_THINK = os.environ.get("FIELDSPEC_NO_THINK", "0") == "1"

PLANNER_SYSTEM = """You are the Lead Engineering Planner for a physical-engineering task in an offline Linux container \
(workdir: {workdir}).{mcp}

Your tools are READ-ONLY (`bash` for inspection/ls/head/python calculations without modifying deliverables, `read_file`, \
and MCP read tools). Do NOT create or modify any project deliverable files.

Inspect the task instruction and the exact workspace files listed in the prompt (NEVER guess filenames — use only exact \
paths from the inventory or `ls`), then produce a concise, structured Engineering Specification Checklist covering:
1. DELIVERABLES: Every required output file path, exact filename, and real binary/text format.
2. HARD CONSTRAINTS (CRITICAL — violating any single hard constraint caps the score at 0.4): Every safety factor, \
clearance, clash-free rule, code limit, allowable stress/voltage/settlement, exact rounding rule, and mandatory section.
3. OPTIMIZATION OBJECTIVES: Quantitative targets to optimize once all hard constraints pass.
4. VERIFICATION PLAN: Exact Python scripts/checks to confirm every hard constraint and deliverable format.

Keep your checklist crisp and concrete (under 600 words) and finish quickly so the execution engineer has ample time."""

WORKER_SYSTEM = """You are an expert physical-engineering execution agent working inside an offline Linux container. \
Your tools act inside it: `bash` (starts in {workdir}), `read_file`, `write_file`, `edit_file`.{mcp}

Core engineering discipline:
- Use ONLY exact file paths from the Workspace File Inventory or `ls`/`find`. Never guess filenames.
- Compute ALL numerical values, unit conversions, code checks, and optimization models with Python (`bash`) — NEVER calculate by hand.
- Enforce HARD CONSTRAINTS first: verify every safety, clearance, clash, and code constraint with Python assertions before finalizing.
- NEVER use `write_file` to write text or Python code directly into binary formats (`.xlsx`, `.docx`, `.pdf`, `.zip`). Always write a `.py` generator script and run it with `python3` via `bash` to produce genuine binary files, and verify them with `zipfile.testzip()` / `openpyxl` / `python-docx` / `py_compile`.
- Build a valid initial deliverable package early (including `submission.zip` if required), verify it on disk, then refine and optimize while time remains.
- You have about {minutes} minutes in total; remaining time appears after tool results.

When finished and verified on disk, reply without calling a tool: give a concise structured summary of every deliverable \
path, verified hard-constraint margins, and key final numerical results."""

VERIFIER_SYSTEM = """You are an independent Principal Engineering Verifier auditing completed deliverables in an offline \
Linux container (workdir: {workdir}).{mcp}

Your tools are READ-ONLY (`bash`, `read_file`, MCP). Do NOT modify any deliverable files.

You are given the original task instruction, the Engineering Specification Checklist, a deterministic file-integrity \
audit, and the engineer's summary. Open the actual deliverables on disk using Python (`bash`) and independently check:
1. Every required deliverable exists at the exact path, is non-empty, and opens cleanly in its native format.
2. Every HARD CONSTRAINT (safety factors, clash/clearance, units, code limits, mandatory fields/sections) is satisfied \
— recompute key numbers independently in Python rather than trusting the summary.
3. No placeholder text, NaN/None values, wrong units, or missing required files remain.

If everything passes cleanly, reply with the single word PASS and nothing else.
Otherwise, reply with a concise numbered list of concrete, actionable defects (exact file path, failed constraint, and \
how to fix it)."""


class PhaseAgent(engine.Agent):
  """Extension of reference `engine.Agent` with BinaryWriteGuard, Fuzzy-Path
  LoopBreaker, role prompts, read-only tools, phase caps, and deliverable gating."""

  def __init__(
      self,
      session: taskbridge.Session,
      *,
      system_template: str,
      readonly: bool = False,
      phase_budget_sec: float | None = None,
      effort_override: str | None = None,
      expected_paths: list[str] | None = None,
      enforce_audit: bool = False,
      initial_user_message: str | None = None,
      shared_mcp: tuple[str, dict[str, Any], list[dict[str, Any]]] | None = None,
      inventory: list[dict[str, Any]] | None = None,
      hard_deadline_monotonic: float | None = None,
  ):
    super().__init__(session)
    self.system_template = system_template
    self.readonly = readonly
    self.phase_budget_sec = phase_budget_sec
    self.expected_paths = expected_paths or []
    self.enforce_audit = enforce_audit
    self.initial_user_message = initial_user_message
    self.shared_mcp = shared_mcp
    self.inventory = inventory or []
    self.hard_deadline_monotonic = hard_deadline_monotonic
    self.audit_bounces = 0
    self.fail_counts: dict[str, int] = {}
    self.ls_count = 0
    self.turns_since_write = 0
    self.packaging_alert_sent = False
    if effort_override:
      self.effort = {"reasoning_effort": effort_override}

  def effective_time_left(self) -> float | None:
    s_left = self.session.time_left()
    if self.hard_deadline_monotonic is None:
      return s_left
    c_left = max(0.0, self.hard_deadline_monotonic - time.monotonic())
    return c_left if s_left is None else min(s_left, c_left)

  async def write_file(
      self, path: str, content: str, append: bool = False
  ) -> str:
    """BinaryWriteGuard: rejects writing plain text/code directly into binary files."""
    ext = posixpath.splitext(path)[1].lower()
    if ext in audit.BINARY_WRITE_EXTS:
      await self.session.log(f"fieldspec.guard: blocked text write_file to binary {path}")
      return (
          f"error: {path} is a binary {ext} format — do NOT use write_file to"
          " write text or Python source code into it. Instead, write a .py"
          " generator script (e.g. /tmp/build_deliverables.py) and execute it"
          f" with bash (`python3 /tmp/build_deliverables.py`) to generate a real"
          f" binary {ext} file."
      )
    return await super().write_file(path, content, append=append)

  async def read_file(
      self, path: str, offset: int | None = None, limit: int | None = None
  ) -> str:
    """BinaryReadGuard: prevents dumping raw binary bytes (.xlsx/.pdf/.zip) into context."""
    ext = posixpath.splitext(path)[1].lower()
    if ext in audit.BINARY_WRITE_EXTS:
      await self.session.log(f"fieldspec.guard: blocked raw read_file on binary {path}")
      return (
          f"error: {path} is a binary {ext} file — do NOT call read_file on it"
          " (raw bytes waste context). Inspect its contents via `bash` using"
          " Python (`openpyxl` for .xlsx, `python-docx` for .docx, `pypdf` or"
          " `pdftotext` for .pdf, `zipfile` for .zip)."
      )
    return await super().read_file(path, offset=offset, limit=limit)

  async def run_tool(self, name: str, args: dict[str, Any]) -> str:
    """Adds Fuzzy-Path ENOENT hints, LoopBreaker, and ProgressWatchdog."""
    result = await super().run_tool(name, args)
    is_err = result.startswith("error:") or (
        name == "bash" and not result.startswith("exit code 0\n")
    )

    # ProgressWatchdog (Worker phase only): stops passive ls/find spin loops
    if not self.readonly:
      if name in ("write_file", "edit_file") and not is_err:
        self.turns_since_write = 0
      else:
        self.turns_since_write += 1
      if name == "bash":
        cmd = str(args.get("command", "")).strip()
        cmd_low = cmd.lower()
        is_pure_list = (
            any(tok in cmd_low for tok in ("ls ", "ls\n", "find ", "tree "))
            or cmd_low in ("ls", "find", "tree")
        ) and not any(
            tok in cmd_low
            for tok in (
                "python",
                "pdftotext",
                "unzip",
                "zip ",
                "cat ",
                "head ",
                "grep ",
                ">",
            )
        )
        if is_pure_list:
          self.ls_count += 1
          if self.ls_count >= 2 and self.inventory:
            await self.session.log(
                f"fieldspec.watchdog: redundant_ls count={self.ls_count}"
            )
            result += (
                "\n[PROGRESS_WATCHDOG: Every workspace file is ALREADY listed"
                " in the Pre-Flight Inventory. Stop running ls/find! Write a"
                " Python script via write_file to parse the input files"
                " (openpyxl/pypdf/json/dxf) and build the deliverables now.]"
            )
      if self.turns_since_write >= 6 and self.turns_since_write % 3 == 0:
        await self.session.log(
            f"fieldspec.watchdog: no_write_turns={self.turns_since_write}"
        )
        result += (
            f"\n[PROGRESS_WATCHDOG: {self.turns_since_write} turns without"
            " writing any script or deliverable. Immediately write a Python"
            " script with write_file and run it via bash to produce the"
            " required deliverables on disk.]"
        )

    if not is_err:
      return result

    # 1. Fuzzy-Path suggestion when read_file / edit_file misses a filename
    if name in ("read_file", "edit_file") and "no such file" in result.lower():
      bad_path = str(args.get("path", ""))
      suggestions = audit.suggest_similar_paths(bad_path, self.inventory)
      if suggestions:
        result += (
            "\nHINT (exact files in workspace matching your query): "
            + ", ".join(suggestions)
        )

    # 2. LoopBreaker on repeated identical failing tool calls
    sig = f"{name}:{json.dumps(args, sort_keys=True)[:300]}"
    cnt = self.fail_counts.get(sig, 0) + 1
    self.fail_counts[sig] = cnt
    if cnt >= 2:
      await self.session.log(f"fieldspec.loop_breaker: count={cnt} call={sig[:160]}")
      result += (
          f"\n[LOOP_BREAKER: This exact call has failed {cnt} times. Do NOT"
          " repeat it unchanged. Inspect the directory with `bash` (`ls -la`)"
          " or use a different tool/path immediately.]"
      )
    return result

  async def setup_tools_and_mcp(self) -> str:
    if self.shared_mcp is not None:
      mcp_prompt, mcp_map, mcp_tools = self.shared_mcp
      self.mcp = dict(mcp_map)
      base_tools = [
          t
          for t in engine.TOOLS
          if not (self.readonly and t["function"]["name"] in ("write_file", "edit_file"))
      ]
      self.tools = base_tools + list(mcp_tools)
      return mcp_prompt
    mcp_prompt = await self.connect_mcp()
    if self.readonly:
      self.tools = [
          t
          for t in self.tools
          if t["function"]["name"] not in ("write_file", "edit_file")
      ]
    return mcp_prompt

  async def run_phase(self, extra_user_turn: str | None = None) -> str:
    mcp_prompt = await self.setup_tools_and_mcp()
    left = self.effective_time_left()
    self.finish_margin = (
        engine.FINISH_MARGIN_SEC
        if left is None
        else min(engine.FINISH_MARGIN_SEC, max(left, 0.0) / 4)
    )
    phase_stop_at: float | None = None
    if left is not None and self.phase_budget_sec is not None:
      phase_stop_at = max(self.finish_margin, left - self.phase_budget_sec)

    if not self.messages:
      sys_prompt = self.system_template.format(
          workdir=self.session.workdir,
          mcp=mcp_prompt,
          minutes=int(left / 60) if left else "unlimited",
      )
      if LOCAL_NO_THINK:
        sys_prompt += "\n\n/no_think"
      self.messages = [
          {"role": "system", "content": sys_prompt},
          {
              "role": "user",
              "content": self.initial_user_message or self.session.instruction,
          },
      ]
    elif extra_user_turn:
      self.messages.append({"role": "user", "content": extra_user_turn})

    nudges, head = 0, ""
    while True:
      left = self.effective_time_left()
      if left is not None and left < self.finish_margin:
        return await self.finish("Time is almost up.")
      if left is not None and phase_stop_at is not None and left <= phase_stop_at:
        return await self.finish("Phase time budget reached.")
      try:
        reply = await self.complete(head=head)
      except engine.OutOfTime:
        return await self.finish("Time is almost up, and the model is not answering.")
      except engine.CutOff:
        return await self.finish("Time is almost up.")

      arguments = [engine.parse_arguments(call) for call in reply.calls.values()]
      if reply.text or reply.calls:
        self.messages.append(reply.message())
      text = engine.visible(head + reply.text)
      if text and not self.readonly:
        self.session.final_message = text

      if not reply.calls:
        if engine.visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          self.messages.append({
              "role": "user",
              "content": (
                  f"Your reply was cut off at the {self.max_output}-token output"
                  " limit. Continue where it stopped, and put long content in"
                  " files with write_file rather than in a reply."
              ),
          })
          continue

        if engine.visible(reply.text) or nudges >= 2:
          if self.enforce_audit and self.expected_paths and self.audit_bounces < 2:
            rep = await audit.run_deliverable_audit(self.session, self.expected_paths)
            if not rep["ok"]:
              self.audit_bounces += 1
              await self.session.log(
                  f"fieldspec.audit: bounce #{self.audit_bounces} issues={rep['issues']}"
              )
              self.messages.append({
                  "role": "user",
                  "content": (
                      "Before finishing, the deterministic deliverable audit"
                      " detected issues:\n"
                      + audit.format_audit_report(rep)
                      + "\nFix every listed issue now, verify on disk, and then"
                      " provide your final summary."
                  ),
              })
              nudges, head = 0, ""
              continue
          return text or self.session.final_message

        nudges += 1
        self.messages.append({
            "role": "user",
            "content": (
                "Continue the task; when it is done, answer with your summary"
                " of the deliverables."
            ),
        })
        continue

      nudges, head = 0, ""
      for call, args in zip(reply.calls.values(), arguments):
        result = (
            await self.run_tool(call["name"], args)
            if isinstance(args, dict)
            else args
        )
        if reply.finish == "length" and isinstance(args, str):
          result += (
              f" Your reply hit the {self.max_output}-token output limit; write"
              " large files in parts."
          )
        self.messages.append(
            {"role": "tool", "tool_call_id": call["id"], "content": result}
        )

      left = self.effective_time_left()
      if left is not None:
        self.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"
        if (
            not self.readonly
            and not self.packaging_alert_sent
            and self.expected_paths
            and phase_stop_at is not None
            and (left - phase_stop_at) <= 180
        ):
          rep = await audit.run_deliverable_audit(
              self.session, self.expected_paths
          )
          if not rep["ok"]:
            self.packaging_alert_sent = True
            await self.session.log(
                f"fieldspec.packaging_alert: missing={rep['issues']}"
            )
            self.messages[-1]["content"] += (
                "\n[PACKAGING_ALERT: Less than 3 minutes remain in this phase"
                " and required deliverables are still missing or invalid:\n"
                + audit.format_audit_report(rep)
                + "\nImmediately generate and package ALL required deliverables"
                " on disk RIGHT NOW.]"
            )
      if self.prompt_tokens > self.compact_at():
        await self.compact()


def _should_use_fast_path(session: taskbridge.Session) -> bool:
  """Uses fast single-pass + audit for short smoke/MCP/cancel tasks."""
  if not ENABLE_MULTI_PHASE:
    return True
  left = session.time_left()
  if left is not None and left <= 600:
    return True
  if len(session.instruction.strip()) < 260:
    return True
  return False


def _effort_for(role: str) -> str:
  default_eff = engine.EFFORT
  val = os.environ.get(f"EFFORT_{role.upper()}")
  if val:
    return val
  if role == "repair" and default_eff == "high":
    return "medium"
  return default_eff


async def solve(session: taskbridge.Session) -> str:
  """Runs FieldSpec-PV v2 (Pre-Flight Inventory -> Plan -> Execute+Guards+Audit -> Verify)."""
  print(
      f"fieldspec-pv v2: workdir={session.workdir}, model={engine.MODEL},"
      f" mcp={len(session.mcp_servers)}",
      file=sys.stderr,
  )
  expected_paths = audit.extract_expected_paths(
      session.instruction, session.workdir
  )
  inventory, packages = await audit.scan_workspace_inventory(session)
  inventory_text = audit.format_inventory(inventory, packages)
  await session.log(
      f"fieldspec-pv v3: inventory={len(inventory)} files,"
      f" packages={packages}, expected_paths={expected_paths}"
  )

  hard_deadline = (
      time.monotonic() + LOCAL_MAX_TASK_SEC if LOCAL_MAX_TASK_SEC > 0 else None
  )

  # Connect MCP once and share tool catalog across phases
  probe = engine.Agent(session)
  mcp_prompt = await probe.connect_mcp()
  mcp_tools = probe.tools[len(engine.TOOLS):]
  shared_mcp = (mcp_prompt, probe.mcp, mcp_tools)

  # Fast path for smoke / MCP / cancel checks
  if _should_use_fast_path(session):
    await session.log("fieldspec-pv v2: fast-path single audited pass")
    worker = PhaseAgent(
        session,
        system_template=engine.SYSTEM,
        readonly=False,
        expected_paths=expected_paths,
        enforce_audit=True,
        shared_mcp=shared_mcp,
        inventory=inventory,
        hard_deadline_monotonic=hard_deadline,
    )
    return await worker.run_phase()

  s_left = session.time_left()
  left_total = (
      min(s_left, LOCAL_MAX_TASK_SEC)
      if (s_left is not None and LOCAL_MAX_TASK_SEC > 0)
      else (LOCAL_MAX_TASK_SEC if LOCAL_MAX_TASK_SEC > 0 else s_left)
  )

  # Phase 1: Read-only Spec & Hard-Constraint Planner (<= 10% time, capped 10 min)
  plan_budget = (
      min(600.0, max(90.0, left_total * 0.12))
      if left_total is not None
      else 480.0
  )
  await session.log(f"fieldspec-pv v2: Phase 1 Planner (budget={int(plan_budget)}s)")
  planner_prompt = (
      f"TASK INSTRUCTION:\n{session.instruction}\n\n"
      f"{inventory_text}\n\n"
      "Inspect only the key files needed (especially task.md or templates if"
      " present) and output the Engineering Specification Checklist."
  )
  planner = PhaseAgent(
      session,
      system_template=PLANNER_SYSTEM,
      readonly=True,
      phase_budget_sec=plan_budget,
      effort_override=_effort_for("plan"),
      initial_user_message=planner_prompt,
      shared_mcp=shared_mcp,
      inventory=inventory,
      hard_deadline_monotonic=hard_deadline,
  )
  plan_text = await planner.run_phase()

  # Phase 2: Code-First Execution Worker with Guards + Deterministic Deliverable Audit
  left_now = planner.effective_time_left()
  verify_reserve = (
      min(1800.0, max(90.0, left_total * 0.15))
      if left_total is not None
      else 1200.0
  )
  work_budget = (
      max(180.0, left_now - verify_reserve)
      if left_now is not None
      else None
  )
  await session.log(
      f"fieldspec-pv v2: Phase 2 Worker (budget={int(work_budget) if work_budget else 'inf'}s)"
  )
  worker_prompt = (
      f"TASK INSTRUCTION:\n{session.instruction}\n\n"
      f"{inventory_text}\n\n"
      f"ENGINEERING SPECIFICATION & HARD-CONSTRAINT CHECKLIST:\n{plan_text}\n\n"
      "Begin execution now. Use ONLY exact file paths from the inventory above."
      " Compute with Python, enforce every hard constraint, generate real binary"
      " deliverables via Python scripts (never write text into .xlsx/.docx/.zip),"
      " verify them on disk, and package any required submission.zip."
  )
  worker = PhaseAgent(
      session,
      system_template=WORKER_SYSTEM,
      readonly=False,
      phase_budget_sec=work_budget,
      effort_override=_effort_for("work"),
      expected_paths=expected_paths,
      enforce_audit=True,
      initial_user_message=worker_prompt,
      shared_mcp=shared_mcp,
      inventory=inventory,
      hard_deadline_monotonic=hard_deadline,
  )
  summary = await worker.run_phase()

  # Phase 3: Fresh-Context Independent Hard-Constraint Verifier + Targeted Repair
  for v_round in range(1, MAX_VERIFY_ROUNDS + 1):
    left_v = worker.effective_time_left()
    if left_v is not None and left_v < 180:
      await session.log("fieldspec-pv v2: skipping verify due to low remaining time")
      break

    det_report = await audit.run_deliverable_audit(session, expected_paths)
    audit_text = audit.format_audit_report(det_report)
    v_budget = (
        min(600.0, max(90.0, left_v * 0.35))
        if left_v is not None
        else 480.0
    )
    await session.log(
        f"fieldspec-pv v2: Phase 3 Verifier round {v_round} (budget={int(v_budget)}s)"
    )
    verify_prompt = (
        f"ORIGINAL TASK INSTRUCTION:\n{session.instruction}\n\n"
        f"{inventory_text}\n\n"
        f"ENGINEERING SPECIFICATION CHECKLIST:\n{plan_text}\n\n"
        f"{audit_text}\n\n"
        f"ENGINEER SUMMARY:\n{summary}\n\n"
        "Inspect the deliverables on disk with read-only tools and verify every"
        " hard constraint and calculation. Reply PASS or a numbered defect list."
    )
    verifier = PhaseAgent(
        session,
        system_template=VERIFIER_SYSTEM,
        readonly=True,
        phase_budget_sec=v_budget,
        effort_override=_effort_for("verify"),
        initial_user_message=verify_prompt,
        shared_mcp=shared_mcp,
        inventory=inventory,
        hard_deadline_monotonic=hard_deadline,
    )
    verdict = (await verifier.run_phase()).strip()
    await session.log(f"fieldspec-pv v2: Verifier round {v_round} verdict={verdict[:240]}")

    first_line = verdict.splitlines()[0].strip().strip("`*.").upper() if verdict else ""
    if first_line == "PASS" or verdict.upper() == "PASS":
      await session.log("fieldspec-pv v2: Verifier PASSED all checks")
      break

    left_repair = verifier.effective_time_left()
    if left_repair is not None and left_repair < 150:
      await session.log("fieldspec-pv v2: insufficient time for repair round")
      break

    worker.effort = {"reasoning_effort": _effort_for("repair")}
    worker.phase_budget_sec = (
        max(90.0, left_repair - 120.0) if left_repair is not None else None
    )
    worker.audit_bounces = 0
    repair_turn = (
        f"Independent verification (round {v_round}) identified defects to fix:\n"
        f"{verdict}\n\n"
        "Fix every defect listed above, verify the updated deliverables with"
        " Python, and reply with your updated final summary."
    )
    summary = await worker.run_phase(extra_user_turn=repair_turn)

  return summary or session.final_message


if __name__ == "__main__":
  taskbridge.run(solve)
