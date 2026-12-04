"""Tests for ``_publish_history_page`` (auto-publish of docs/index.html).

The dispatcher regenerates the static history page locally on every successful
admin send, then commits & pushes ONLY ``docs/index.html`` so GitHub Pages
serves the fresh page. These tests pin that behaviour by patching
``subprocess`` — they never touch the real repo or network.

Note: ``conftest._no_history_publish`` autouse-stubs the module attribute
``_publish_history_page`` for the rest of the suite. We deliberately import the
*original* function object here (bound at import time, before the stub is
installed) so we exercise the real logic.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from web.services.email_dispatcher import _publish_history_page as publish_real


def _cp(returncode=0, stdout="", stderr=""):
    """Stand-in for ``subprocess.CompletedProcess``."""
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _git_verb(call):
    """Return the git subcommand (e.g. 'status', 'commit') from a mock call."""
    argv = call.args[0]  # the ["git", <verb>, ...] list
    return argv[1]


def test_skips_when_page_unchanged():
    """No pending change to docs/index.html → no commit, no push."""
    with patch("web.services.email_dispatcher.subprocess.run") as run:
        run.return_value = _cp(returncode=0, stdout="")  # clean `git status`
        publish_real()
    assert run.call_count == 1
    assert _git_verb(run.call_args_list[0]) == "status"


def test_commits_and_pushes_when_changed():
    """Pending change → add, commit, push in order, only docs/index.html."""
    with patch("web.services.email_dispatcher.subprocess.run") as run:
        run.side_effect = [
            _cp(stdout=" M docs/index.html\n"),  # status: dirty
            _cp(),  # add
            _cp(),  # commit
            _cp(),  # push
        ]
        publish_real()

    verbs = [_git_verb(c) for c in run.call_args_list]
    assert verbs == ["status", "add", "commit", "push"]
    # Commit is path-scoped to docs/index.html (never the whole working tree).
    commit_argv = run.call_args_list[2].args[0]
    assert commit_argv[-2:] == ["--", "docs/index.html"]
    # Push targets the remote.
    assert run.call_args_list[3].args[0][1:] == ["push", "origin", "HEAD"]


def test_push_failure_is_swallowed():
    """A failed push is logged but never raises (best-effort publishing)."""
    with patch("web.services.email_dispatcher.subprocess.run") as run:
        run.side_effect = [
            _cp(stdout=" M docs/index.html\n"),  # status: dirty
            _cp(),  # add
            _cp(),  # commit
            _cp(returncode=1, stderr="! [rejected] non-fast-forward"),  # push fails
        ]
        publish_real()  # must not raise
    assert _git_verb(run.call_args_list[-1]) == "push"


def test_stops_before_push_if_commit_fails():
    """If commit fails we bail out and never attempt the push."""
    with patch("web.services.email_dispatcher.subprocess.run") as run:
        run.side_effect = [
            _cp(stdout=" M docs/index.html\n"),  # status: dirty
            _cp(),  # add
            _cp(returncode=1, stderr="nothing to commit"),  # commit fails
        ]
        publish_real()  # must not raise
    verbs = [_git_verb(c) for c in run.call_args_list]
    assert verbs == ["status", "add", "commit"]
    assert "push" not in verbs


def test_unexpected_exception_is_swallowed():
    """Any subprocess error is caught — publishing never breaks dispatch."""
    with patch("web.services.email_dispatcher.subprocess.run") as run:
        run.side_effect = OSError("git not found")
        publish_real()  # must not raise
    assert run.call_count == 1
