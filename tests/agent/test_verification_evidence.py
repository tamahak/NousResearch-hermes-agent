import json
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

from agent.verification_evidence import (
    classify_verification_command,
    mark_workspace_edited,
    record_terminal_result,
    record_verify_run,
    terminal_check_baseline,
    verification_status,
    verify_check_baseline,
)

@pytest.fixture(autouse=True)
def _ledger_on(monkeypatch):
    """The ledger is inert unless verify-on-stop is enabled; these tests exercise the ledger."""
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "1")



def _node_project(root: Path) -> None:
    (root / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest", "lint": "eslint .", "dev": "vite"}})
    )
    (root / "pnpm-lock.yaml").write_text("")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "run_tests.sh").write_text("#!/bin/sh\n")


def _python_project(root: Path) -> None:
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")








def test_lint_and_typecheck_are_not_reported_as_full_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    lint = classify_verification_command(
        "pnpm run lint",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )
    test = classify_verification_command(
        "pnpm run test -- tests/button.test.tsx",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert lint is not None
    assert lint.kind == "lint"
    assert lint.scope == "full"
    assert test is not None
    assert test.kind == "test"
    assert test.scope == "targeted"




def test_shell_wrappers_match_but_echo_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    wrapped = classify_verification_command(
        "env CI=1 bash scripts/run_tests.sh tests/test_widget.py",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )
    echoed = classify_verification_command(
        "echo scripts/run_tests.sh tests/test_widget.py",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert wrapped is not None
    assert wrapped.canonical_command == "scripts/run_tests.sh"
    assert wrapped.scope == "targeted"
    assert echoed is None


@pytest.mark.parametrize("pipeline_status, expected", [([0, 0], "passed"), ([1, 0], "failed")])
def test_piped_verifier_uses_its_own_pipeline_status(tmp_path, monkeypatch, pipeline_status, expected):
    """``pytest | tail`` exits with tail's status; PIPESTATUS carries pytest's own."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1",
        exit_code=0, output="12 passed", pipeline_status=pipeline_status,
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == expected


def test_piped_verifier_without_pipeline_status_is_not_evidence(tmp_path, monkeypatch):
    """Without PIPESTATUS the shell's code belongs to the filter, so nothing is proven."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


@pytest.mark.parametrize("command, exit_code, pipeline_status, expected", [
    ("true | false && pytest -q | tail -5", 1, [0, 1], None),
    ("cd . && pytest -q | tail -5", 0, [1, 0], "failed"),
])
def test_piped_verifier_behind_and_counts_only_when_the_chain_ran(
    tmp_path, monkeypatch, command, exit_code, pipeline_status, expected,
):
    """A short-circuited ``&&`` skips the verifier and leaves an earlier pipeline's PIPESTATUS."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=exit_code, pipeline_status=pipeline_status,
    )

    assert (evidence and evidence.status) == expected


@pytest.mark.parametrize("pipeline_status", [[0], [1]])
def test_piped_verifier_with_single_pipeline_status_is_not_evidence(
    tmp_path, monkeypatch, pipeline_status,
):
    """A one-element PIPESTATUS belongs to a compound command (``!``, ``if``), not a pipe."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1",
        exit_code=0, pipeline_status=pipeline_status,
    ) is None


@pytest.mark.parametrize(
    "command",
    [
        "./venv/bin/python -m pytest tests/test_widget.py -q",
        "venv/bin/python3 -m pytest tests/test_widget.py -q",
        "/opt/venv/bin/python3.12 -m pytest tests/test_widget.py -q",
        ".venv/bin/python -I -B -m pytest -o pythonpath=.",
        "/usr/bin/python3.12 -u -m pytest tests/test_widget.py -q",
        "python -W ignore -X dev -m pytest tests/test_widget.py -q",
        "py -3.11 -m pytest tests/test_widget.py -q",
    ],
)
def test_venv_interpreter_path_matches_detected_pytest(tmp_path, monkeypatch, command):
    """A venv interpreter path is the same ``pytest`` run: the agent's usual spelling."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0, output="12 passed",
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    "command",
    [
        "python --version -m pytest",
        "python -c pass -m pytest",
        "python -h -m pytest",
    ],
)
def test_interpreter_flag_that_skips_the_module_is_not_evidence(tmp_path, monkeypatch, command):
    """A flag that exits before ``-m`` runs cannot produce passing evidence."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


def test_dot_slash_script_invocation_matches_detected_script(tmp_path, monkeypatch):
    """``./scripts/run_tests.sh`` is the detected command run the obvious way."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    evidence = classify_verification_command(
        "./scripts/run_tests.sh", cwd=tmp_path, session_id="s1", exit_code=0,
    )

    assert evidence is not None
    assert evidence.canonical_command == "scripts/run_tests.sh"


@pytest.mark.parametrize("command", [
    "bash -s scripts/run_tests.sh", "sh -s scripts/run_tests.sh",
    "nice --help scripts/run_tests.sh", "timeout --help 300 scripts/run_tests.sh",
    "nohup --version scripts/run_tests.sh", "stdbuf --help scripts/run_tests.sh",
])
def test_flag_that_skips_the_script_is_not_evidence(tmp_path, monkeypatch, command):
    """``bash -s`` reads stdin and ``--help`` exits 0: the script named after it never runs."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    assert classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


@pytest.mark.parametrize(
    "command",
    ["timeout 300 pytest -q", "nice -n 5 pytest -q", "timeout 5m pytest -q", "timeout -s KILL 300 pytest -q",
     "timeout --signal=KILL -k 10 5m pytest -q", "stdbuf -oL nohup pytest -q"],
)
def test_status_preserving_wrapper_still_attributes_the_run(tmp_path, monkeypatch, command):
    """``timeout``/``nice`` return the child's status, so the run proves the verifier's."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    "command",
    [
        "pytest || true",
        "pytest ; true",
        "pytest | tee test.log",
        "pytest &",
    ],
)
def test_masking_shell_control_is_not_verification_evidence(
    tmp_path, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command,
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is None


@pytest.mark.parametrize("command", ["prepare && pytest", "pytest && report"])
def test_successful_and_chain_preserves_passing_evidence(
    tmp_path, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command,
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


@pytest.mark.parametrize("exit_code, expected", [(0, "passed"), (1, "failed")])
def test_final_verifier_after_sequence_owns_shell_exit_status(
    tmp_path, monkeypatch, exit_code, expected
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "prepare; pytest",
        cwd=tmp_path,
        session_id="s1",
        exit_code=exit_code,
    )

    assert evidence is not None
    assert evidence.status == expected


def test_quoted_shell_operator_remains_a_verifier_argument(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "pytest -k 'passes || fails'",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


@pytest.mark.parametrize("redirect", ["2>&1", "&> test.log"])
def test_shell_redirection_does_not_hide_simple_verifier(tmp_path, monkeypatch, redirect):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        f"pytest {redirect}",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


def test_masked_ad_hoc_script_is_not_verification_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-ad-hoc-{tmp_path.name}.py"
    script.write_text("raise SystemExit(1)\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            f"python {script} || true",
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is None


def test_masked_verifier_does_not_clear_edited_ledger_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_terminal_result(
        command="pytest",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
        output="passed",
    )
    mark_workspace_edited(
        session_id="s1",
        cwd=tmp_path,
        paths=[str(tmp_path / "changed.py")],
    )

    result = record_terminal_result(
        command="pytest || true",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
        output="1 failed",
    )

    assert result is None
    assert verification_status(session_id="s1", cwd=tmp_path)["status"] == "stale"




def test_temp_script_records_ad_hoc_evidence_without_canonical_suite(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-ad-hoc-{tmp_path.name}.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            f"python {script}",
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
            output="ok",
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is not None
    assert evidence.canonical_command == "ad-hoc verification script"
    assert evidence.kind == "ad_hoc"
    assert evidence.scope == "targeted"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    "invocation",
    [
        "python3.12 {script}",
        "/usr/bin/python3 {script}",
        "/usr/bin/python3.12 {script}",
        "python3 -u {script}",
        "/usr/bin/env python3 {script}",
    ],
)
def test_versioned_or_absolute_interpreter_records_ad_hoc_evidence(tmp_path, monkeypatch, invocation):
    """A versioned, absolute or `env`-prefixed interpreter names the same interpreter as a bare
    `python3`. Matching only the bare token left the ad-hoc branch blind to the invocation shapes
    the verify-on-stop nudge itself hands the agent, so a passing run recorded no evidence and
    every later turn re-nudged the same workspace as unverified.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-verify-{tmp_path.name}.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            invocation.format(script=script),
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
            output="ok",
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is not None
    assert evidence.kind == "ad_hoc"
    assert evidence.status == "passed"


def test_non_interpreter_command_touching_the_temp_script_is_not_evidence(tmp_path, monkeypatch):
    """The nudge also tells the agent to clean the temp script up. A command that merely names
    the script — `rm`, `chmod`, `cat` — runs no verification and must not satisfy the gate.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-verify-{tmp_path.name}.py"

    for command in (f"rm -f {script}", f"/usr/bin/chmod +x {script}", f"/usr/bin/cat {script}"):
        evidence = classify_verification_command(command, cwd=tmp_path, session_id="s1", exit_code=0)
        assert evidence is None, f"{command!r} must not be recorded as verification evidence"












def test_file_tool_stales_evidence_by_session_id_for_absolute_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)
    target = tmp_path / "src" / "app.ts"
    target.parent.mkdir()

    record_terminal_result(
        command="pnpm test",
        cwd=tmp_path,
        session_id="conversation",
        exit_code=0,
        output="green",
    )

    from tools.builtin.files.tool import write_file_tool

    result = json.loads(
        write_file_tool(
            str(target),
            "export const ok = true\n",
            task_id="turn",
            session_id="conversation",
        )
    )

    assert result["files_modified"] == [str(target.resolve())]
    assert verification_status(session_id="conversation", cwd=tmp_path)["status"] == "stale"
    assert verification_status(session_id="turn", cwd=tmp_path)["status"] == "unverified"






def test_workspace_verify_clears_stale_on_other_session(tmp_path, monkeypatch):
    """A hermes verify pass is a property of the workspace, not the session
    that ran the CLI (#103271)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    changed = str(tmp_path / "changed.py")
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[changed])
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "unverified"

    event = record_verify_run(root=tmp_path, session_id="default", ok=True, output="all green")
    assert event is not None
    status = verification_status(session_id="s-edit", cwd=tmp_path)
    assert status["status"] == "passed"
    assert status["evidence"]["canonical_command"] == "hermes verify"


def test_targeted_partial_verify_does_not_clear_other_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_verify_run(root=tmp_path, session_id="s-edit", ok=True)
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[str(tmp_path / "a.py")])
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "stale"

    record_verify_run(root=tmp_path, session_id=None, ok=True, scope="targeted")

    status = verification_status(session_id="s-edit", cwd=tmp_path)
    assert status["status"] == "stale"


def test_failed_verify_does_not_erase_other_session_edit_record(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _python_project(tmp_path)
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[str(tmp_path / "a.py")])

    record_verify_run(root=tmp_path, session_id=None, ok=False)

    row = sqlite3.connect(home / "verification_evidence.db").execute(
        "SELECT last_edit_at, changed_paths_json FROM verification_state WHERE session_id='s-edit'"
    ).fetchone()
    assert row is not None
    assert row[0] is not None
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] != "passed"


def test_older_workspace_verify_does_not_clear_later_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_verify_run(root=tmp_path, session_id="default", ok=True, output="old pass")
    mark_workspace_edited(
        session_id="s-edit",
        cwd=tmp_path,
        paths=[str(tmp_path / "changed.py")],
    )
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "unverified"


def _git_python_project(tmp_path: Path, monkeypatch) -> Path:
    """A committed git workspace beside (never containing) the ledger's HERMES_HOME."""
    import subprocess

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    root = tmp_path / "ws"
    root.mkdir()
    _python_project(root)
    (root / ".gitignore").write_text(".env\n")
    (root / "app.py").write_text("VALUE = 1\n")
    (root / ".env").write_text("MODE=a\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                 "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


def test_git_workspace_freshness_follows_content_not_edit_time(tmp_path, monkeypatch):
    """Evidence is reused while the bytes it checked are unchanged and invalidated the moment
    they change, whether or not a file tool recorded the change."""
    root = _git_python_project(tmp_path, monkeypatch)
    app, env_file = root / "app.py", root / ".env"

    def status() -> str:
        return verification_status(session_id="s", cwd=root)["status"]

    def tool_write(path: Path, text: str) -> None:
        path.write_text(text)
        mark_workspace_edited(session_id="s", cwd=root, paths=[str(path)])

    record_terminal_result(command="pytest", cwd=root, session_id="s", exit_code=0, output="1 passed")
    tool_write(app, "VALUE = 1\n")  # identical bytes
    assert status() == "passed"
    tool_write(app, "VALUE = 2\n")
    assert status() == "stale"
    tool_write(app, "VALUE = 1\n")  # reverted
    assert status() == "passed"

    app.write_text("VALUE = 3\n")  # `sed -i` / `git checkout`: no file-tool marker
    assert status() == "stale"
    app.write_text("VALUE = 1\n")
    assert status() == "passed"
    (root / "test_new.py").write_text("def test_x(): pass\n")  # new untracked input
    assert status() == "stale"
    (root / "test_new.py").unlink()
    assert status() == "passed"
    import subprocess

    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "note"], check=True, capture_output=True)
    assert status() == "passed"  # a new commit with the same tree changes no bytes

    tool_write(env_file, "MODE=b\n")  # git-ignored input the revision cannot see
    assert status() == "stale"


def test_shared_workspace_verify_counts_only_at_the_same_revision(tmp_path, monkeypatch):
    """Another session's passing ``hermes verify`` is a receipt for the content it ran on."""
    root = _git_python_project(tmp_path, monkeypatch)
    app = root / "app.py"
    mark_workspace_edited(session_id="s-edit", cwd=root, paths=[str(app)])
    record_verify_run(root=root, session_id="other", ok=True, output="all green")
    assert verification_status(session_id="s-edit", cwd=root)["status"] == "passed"

    app.write_text("VALUE = 9\n")
    assert verification_status(session_id="s-edit", cwd=root)["status"] != "passed"
    app.write_text("VALUE = 1\n")
    assert verification_status(session_id="s-edit", cwd=root)["status"] == "passed"


def _git(root: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "protocol.file.allow=always", *args], check=True, capture_output=True)


def _status(root: Path) -> str:
    return verification_status(session_id="s", cwd=root)["status"]


def _passing_check(root: Path) -> None:
    record_terminal_result(command="pytest", cwd=root, session_id="s", exit_code=0, output="1 passed")
    assert _status(root) == "passed"


def test_ignored_edit_outside_the_bounded_path_list_keeps_evidence_stale(tmp_path, monkeypatch):
    """``changed_paths`` keeps 200 entries for display; an ignored edit pushed out of it must still
    block same-revision reuse."""
    root = _git_python_project(tmp_path, monkeypatch)
    _passing_check(root)
    (root / ".env").write_text("MODE=b\n")
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / ".env")])
    # 200 identical-bytes rewrites that sort after ``.env``: the revision does not move.
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / f"zz{i:03}.py") for i in range(200)])
    state = verification_status(session_id="s", cwd=root)
    assert len(state["changed_paths"]) == 200 and str(root / ".env") not in state["changed_paths"]
    assert state["status"] == "stale"

    _passing_check(root)  # a new check covers everything again
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / "app.py")])
    assert _status(root) == "passed"


@pytest.mark.parametrize("how", ["no_paths", "unreadable_list"])
def test_edit_whose_path_is_unknown_keeps_evidence_stale(tmp_path, monkeypatch, how):
    root = _git_python_project(tmp_path, monkeypatch)
    _passing_check(root)
    (root / ".env").write_text("MODE=b\n")
    if how == "no_paths":
        mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / "app.py")])
        mark_workspace_edited(session_id="s", cwd=root, paths=None)
    else:
        mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / ".env")])
        with sqlite3.connect(tmp_path / ".hermes" / "verification_evidence.db") as conn:
            conn.execute("UPDATE verification_state SET changed_paths_json = 'not json'")
            conn.commit()
        mark_workspace_edited(session_id="s", cwd=root, paths=[str(root / "app.py")])
    assert _status(root) == "stale"


def test_oversized_untracked_file_is_not_read_and_fails_closed(tmp_path, monkeypatch):
    """The byte budget is checked before reading: a large artifact costs no memory, and a pass whose
    content can no longer be identified is not reused."""
    import tracemalloc

    root = _git_python_project(tmp_path, monkeypatch)
    _passing_check(root)
    with open(root / "core.dump", "wb") as fh:  # sparse: no disk blocks
        fh.truncate(40 * 1024 * 1024)
    tracemalloc.start()
    try:
        status = _status(root)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    assert status == "stale"


def test_nested_repository_content_is_part_of_the_revision(tmp_path, monkeypatch):
    """Bytes inside an already-dirty submodule or an embedded clone change the revision too."""
    root = _git_python_project(tmp_path, monkeypatch)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "lib.py").write_text("X = 1\n")
    _git(upstream, "init", "-q")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "c1")
    _git(root, "submodule", "add", "-q", str(upstream), "sub")
    _git(root, "commit", "-qm", "sub")
    sub_lib = root / "sub" / "lib.py"
    sub_lib.write_text("X = 2\n")  # dirty before the check
    _passing_check(root)

    sub_lib.write_text("X = 3\n")  # another terminal edits inside the dirty submodule
    assert _status(root) == "stale"
    sub_lib.write_text("X = 2\n")
    assert _status(root) == "passed"

    _git(root / "sub", "commit", "-qam", "c2")  # submodule HEAD differs from the recorded commit
    _passing_check(root)
    sub_lib.write_text("X = 4\n")
    _git(root / "sub", "commit", "-qam", "c3")  # moves again: the superproject record is unchanged
    assert _status(root) == "stale"

    embedded = root / "vendor"
    embedded.mkdir()
    (embedded / "mod.py").write_text("Y = 1\n")
    _git(embedded, "init", "-q")
    _passing_check(root)
    (embedded / "mod.py").write_text("Y = 2\n")
    assert _status(root) == "stale"


def _tool_write(root: Path, path: Path, text: str) -> None:
    path.write_text(text)
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(path)])


def test_staging_committing_and_moving_checked_content_keep_the_pass(tmp_path, monkeypatch):
    """The revision follows what the files contain, not whether it is staged or committed: edit,
    test, commit, stop must not ask for a second run."""
    root = _git_python_project(tmp_path, monkeypatch)
    app = root / "app.py"
    _tool_write(root, app, "VALUE = 2\n")
    (root / "test_new.py").write_text("def test_x(): pass\n")
    _passing_check(root)
    _git(root, "add", "app.py")
    assert _status(root) == "passed"
    _git(root, "add", "test_new.py")
    _git(root, "commit", "-qm", "checked")
    assert _status(root) == "passed"
    _git(root, "mv", "test_new.py", "test_moved.py")
    _passing_check(root)
    _git(root, "commit", "-qm", "moved")
    assert _status(root) == "passed"
    _git(root, "rm", "-q", "test_moved.py")
    _passing_check(root)
    _git(root, "commit", "-qm", "removed")
    assert _status(root) == "passed"
    _tool_write(root, app, "VALUE = 3\n")
    _passing_check(root)
    _git(root, "stash", "-q")
    assert _status(root) == "stale"  # the stash really changed the bytes
    _git(root, "stash", "pop", "-q")
    assert _status(root) == "passed"
    _git(root, "commit", "-qam", "three")
    app.write_text("VALUE = 4\n")  # and an edit after the commit still counts
    assert _status(root) == "stale"


def test_command_that_rewrites_files_after_testing_records_no_reusable_pass(tmp_path, monkeypatch):
    """``tests && formatter``: the revision read at recording describes code the tests never saw.
    A revision that moved since the check started keeps the workspace stale, leaves pending edits
    in place and is not shared with other sessions."""
    root = _git_python_project(tmp_path, monkeypatch)
    app = root / "app.py"
    command = "pytest && sed -i s/1/2/ app.py"
    _tool_write(root, root / "test_a.py", "def test_a(): pass\n")

    baseline = terminal_check_baseline(command=command, cwd=root)
    assert baseline is not None and baseline.taken and baseline.revision
    app.write_text("VALUE = 2\n")  # the command's own second half
    event = record_terminal_result(command=command, cwd=root, session_id="s", exit_code=0,
                                   output="1 passed", baseline=baseline)
    assert event["status"] == "passed" and event["revision"] == "unstable"
    state = verification_status(session_id="s", cwd=root)
    assert state["status"] == "stale" and state["changed_paths"] == [str(root / "test_a.py")]
    _tool_write(root, app, "VALUE = 2\n")  # a later identical-bytes edit cannot revive it
    assert _status(root) == "stale"

    # Control: the same command with nothing rewritten is pinned and reused.
    baseline = terminal_check_baseline(command=command, cwd=root)
    record_terminal_result(command=command, cwd=root, session_id="s", exit_code=0, output="ok", baseline=baseline)
    assert _status(root) == "passed"
    # A command that records no evidence reads no revision; a pass it somehow records keeps
    # main's edit-time rule.
    assert terminal_check_baseline(command="echo hi", cwd=root).taken is False

    # ``hermes verify`` from another session: rewritten during the run, so not shared.
    mark_workspace_edited(session_id="s", cwd=root, paths=[str(app)])
    baseline = verify_check_baseline(root=root)
    app.write_text("VALUE = 5\n")
    record_verify_run(root=root, session_id="other", ok=True, baseline=baseline)
    assert verification_status(session_id="other", cwd=root)["status"] == "stale"
    assert _status(root) == "stale"
    app.write_text("VALUE = 2\n")
    assert _status(root) == "passed"  # this session's own pass again, not the unstable one


@pytest.mark.parametrize("hide", ["skip-worktree", "assume-unchanged", "git-dir"])
def test_edit_that_git_status_hides_keeps_evidence_stale(tmp_path, monkeypatch, hide):
    """``git status`` omits skip-worktree and assume-unchanged entries and never lists ``.git``:
    their bytes are not in the revision, so an edit to them cannot be vouched for."""
    root = _git_python_project(tmp_path, monkeypatch)
    _passing_check(root)
    if hide == "git-dir":
        target = root / ".git" / "info" / "exclude"
    else:
        target = root / "app.py"
        _git(root, "update-index", f"--{hide}", "app.py")
    _tool_write(root, target, "VALUE = 2\n")
    assert _status(root) == "stale"

    if hide != "git-dir":
        _git(root, "update-index", f"--no-{hide}", "app.py")
    (root / "app.py").write_text("VALUE = 1\n")
    _passing_check(root)
    _tool_write(root, root / "app.py", "VALUE = 1\n")  # control: an ordinary identical rewrite
    assert _status(root) == "passed"


def test_edit_coverage_is_judged_by_the_repository_that_owns_the_path(tmp_path, monkeypatch):
    """A file excluded inside an embedded clone is invisible to its revision even though the parent
    does not ignore it; a submodule file edited and reverted is identical bytes."""
    root = _git_python_project(tmp_path, monkeypatch)
    embedded = root / "vendor"
    embedded.mkdir()
    (embedded / "mod.py").write_text("Y = 1\n")
    _git(embedded, "init", "-q")
    (embedded / ".git" / "info").mkdir(exist_ok=True)
    (embedded / ".git" / "info" / "exclude").write_text("local.py\n")
    (embedded / "local.py").write_text("Z = 1\n")
    _passing_check(root)
    _tool_write(root, embedded / "mod.py", "Y = 1\n")  # visible in the clone: identical bytes
    assert _status(root) == "passed"
    _tool_write(root, embedded / "local.py", "Z = 2\n")
    assert _status(root) == "stale"

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "lib.py").write_text("X = 1\n")
    _git(upstream, "init", "-q")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "c1")
    _git(root, "submodule", "add", "-q", str(upstream), "sub")
    _git(root, "commit", "-qm", "sub")
    shutil.rmtree(embedded)
    _passing_check(root)
    _tool_write(root, root / "sub" / "lib.py", "X = 2\n")
    assert _status(root) == "stale"
    _tool_write(root, root / "sub" / "lib.py", "X = 1\n")
    assert _status(root) == "passed"


def test_submodule_ignore_settings_cannot_hide_a_changed_submodule(tmp_path, monkeypatch):
    root = _git_python_project(tmp_path, monkeypatch)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "lib.py").write_text("X = 1\n")
    _git(upstream, "init", "-q")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-qm", "c1")
    _git(root, "submodule", "add", "-q", str(upstream), "sub")
    _git(root, "config", "-f", ".gitmodules", "submodule.sub.ignore", "all")
    _git(root, "config", "diff.ignoreSubmodules", "all")
    _git(root, "commit", "-qam", "sub")
    _passing_check(root)
    (root / "sub" / "lib.py").write_text("X = 2\n")  # a terminal edit inside the submodule
    assert _status(root) == "stale"
    (root / "sub" / "lib.py").write_text("X = 1\n")
    assert _status(root) == "passed"


def test_recording_expires_old_edit_only_state(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _node_project(tmp_path)

    mark_workspace_edited(
        session_id="old-session",
        cwd=tmp_path,
        paths=[str(tmp_path / "src" / "app.ts")],
    )
    cutoff = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    with sqlite3.connect(home / "verification_evidence.db") as conn:
        conn.execute("UPDATE verification_state SET last_edit_at = ?", (cutoff,))
        conn.commit()

    record_terminal_result(
        command="pnpm test",
        cwd=tmp_path,
        session_id="new-session",
        exit_code=0,
        output="new green",
    )

    status = verification_status(session_id="old-session", cwd=tmp_path)
    assert status["status"] == "unverified"
    assert status["changed_paths"] == []


@pytest.mark.parametrize(
    "interpreter",
    [r"C:\Users\me\venv\Scripts\python.exe", "python.EXE", "py -3"],
)
def test_windows_exe_interpreter_records_ad_hoc_evidence(tmp_path, monkeypatch, interpreter):
    """A venv's absolute ``Scripts\\python.exe`` (or the ``py`` launcher) is the interpreter shape
    Windows hands the agent; ``.exe`` must not hide it from the ad-hoc branch (review follow-up)."""
    from agent.verification_evidence import _find_ad_hoc_match

    monkeypatch.setattr(
        "agent.verification_evidence._is_temp_script_path",
        lambda token, root: "hermes-verify-" in token and token.endswith(".py"),
    )
    win_script = r"C:\Users\me\AppData\Local\Temp\hermes-verify-x.py"
    assert _find_ad_hoc_match(f"{interpreter} {win_script}", tmp_path) == []
