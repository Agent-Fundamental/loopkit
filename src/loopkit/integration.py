import functools
import json
import os
from contextvars import ContextVar
from pathlib import Path
import re
import subprocess
import sys
import time


class IntegrationError(RuntimeError):
    pass


current_role = ContextVar("loopkit_role", default=None)


def invoke(prompt, soul, model, cwd, timeout):
    executable = Path(os.environ["LOOPKIT_FLEET"])
    role = current_role.get() or "derive"
    if not executable.is_absolute() or role not in {"router", "derive", "code", "infra", "reviewer"}:
        raise IntegrationError("Fleet requires an absolute script path and a supported text role")
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(executable), "invoke", role],
            input=json.dumps({"prompt": f"{soul}\n\n{prompt}", "model": model}),
            capture_output=True, text=True, cwd=str(cwd), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise IntegrationError("Fleet provider invocation failed") from error
    if result.returncode:
        raise IntegrationError(f"Fleet stopped the {role} call (exit {result.returncode})")
    try:
        payload = json.loads(result.stdout)
        text = payload["text"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("missing text")
    except (ValueError, TypeError, KeyError) as error:
        raise IntegrationError("Fleet returned an invalid text response") from error
    return text.strip()


def fail_closed(call):
    @functools.wraps(call)
    def wrapped(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except IntegrationError as error:
            print(f"FAILED: {error}")
            return 1
    return wrapped


def record_failures(call):
    @functools.wraps(call)
    def wrapped(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except IntegrationError as error:
            from loopkit import config, shield
            from loopkit.memory import Memory
            memory = kwargs.get("memory")
            if memory is None and config.ENABLE_MEMORY:
                memory = Memory(config.MEMORY_DIR)
            thread = kwargs.get("thread_id", "local")
            detail = shield.mask(str(error)) if config.ENABLE_SHIELD else str(error)
            event = {"stage": "provider_error", "thread_id": thread,
                     "reason": detail, "ts": time.time()}
            if memory:
                memory.register(thread, status="interrupted", approved=False, reason=detail)
                memory.append_event(thread, event)
            journal = Path(kwargs.get("journal_dir") or config.JOURNAL_DIR) / "run_journal.jsonl"
            with journal.open("a") as stream:
                stream.write(json.dumps(event) + "\n")
            raise
    return wrapped


def reviewer_verdict(reply):
    verdicts = []
    for line in reply.splitlines():
        if line.strip().upper().startswith("VERDICT:"):
            match = re.fullmatch(r"VERDICT:\s*(PASS|REJECT)", line.strip(), re.I)
            verdicts.append(match.group(1).upper() if match else "INVALID")
    passed = verdicts == ["PASS"]
    return passed, "VERDICT: PASS" if passed else "VERDICT: REJECT"


def _snapshot(root):
    files = {}
    for directory in ("ci", "contracts"):
        base = root / directory
        if base.is_symlink() or not base.is_dir():
            raise IntegrationError("Contract paths must be ordinary directories")
        for path in sorted(base.rglob("*")):
            if "__pycache__" in path.parts:
                continue
            if path.is_symlink():
                raise IntegrationError("Contract inputs must not contain symlinks")
            if path.is_file():
                files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def contracts(repo, workspace, gate_env):
    if not repo:
        return None
    root, workdir = Path(repo), Path(workspace)
    names = ("contracts/rules.yml", "ci/check_contracts.py")
    paths = [directory / name for directory in (root, workdir) for name in names]
    committed = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", "HEAD", "--", *names],
        capture_output=True, text=True, timeout=30,
    )
    if not (committed.stdout.strip() or any(path.exists() or path.is_symlink() for path in paths)):
        return None
    if not all(path.is_file() and not path.is_symlink() for path in paths):
        raise IntegrationError("Bible contracts require rules.yml and ci/check_contracts.py together")
    if os.environ.get("LOOPKIT_TRUST_CONTRACTS", "").lower() not in {"1", "true", "yes", "on"}:
        raise IntegrationError("Trust the repository evaluator explicitly with LOOPKIT_TRUST_CONTRACTS=1")
    frozen = _snapshot(root)
    if _snapshot(workdir) != frozen:
        raise IntegrationError("Commit contract inputs before creating the ticket workspace")

    def verify():
        try:
            if _snapshot(workdir) != frozen:
                return False, "contract evaluator or rule inputs changed during the run"
            result = subprocess.run(
                [sys.executable, "-I", "-B", "ci/check_contracts.py"], cwd=str(workdir),
                env=gate_env(), capture_output=True, text=True, timeout=120,
            )
            if _snapshot(workdir) != frozen:
                return False, "contract evaluator or rule inputs changed during the check"
            detail = (result.stdout + result.stderr).strip()[-700:]
            return result.returncode == 0, "Bible contracts: " + (detail or "no output")
        except (OSError, subprocess.SubprocessError, IntegrationError):
            return False, "Bible contract evaluator could not complete safely"
    return verify


def compose(verifier, contract_check):
    if contract_check is None:
        return verifier
    def verify(artifact):
        passed, detail = verifier(artifact)
        if not passed:
            return passed, detail
        passed, contract_detail = contract_check()
        return passed, detail + "\n" + contract_detail
    return verify
