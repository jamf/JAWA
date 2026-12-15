"""jawactl admins: the root-run allow-list editor."""

import json
import os
import subprocess
import sys

import pytest

JAWACTL = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "bin", "jawactl"
)


def _run(root, *args):
    return subprocess.run(
        [sys.executable, "-I", JAWACTL, "--dir", str(root), "admins", *args],
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def install(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "server.json").write_text(
        json.dumps(
            {
                "jps_url": "https://jamf.example.test",
                "allowed_admins": ["alice"],
            }
        )
    )
    return tmp_path


def _saved(install):
    return json.loads((install / "data" / "server.json").read_text())


def test_add_and_remove_keep_other_keys_and_private_mode(install):
    assert _run(install, "add", "Bob", "ALICE").returncode == 0
    assert _saved(install)["allowed_admins"] == ["alice", "Bob"]
    assert _saved(install)["jps_url"] == "https://jamf.example.test"
    assert os.stat(install / "data" / "server.json").st_mode & 0o777 == 0o600
    assert _run(install, "remove", "alice").returncode == 0
    assert _saved(install)["allowed_admins"] == ["Bob"]


def test_refuses_to_remove_the_last_admin(install):
    result = _run(install, "remove", "alice")
    assert result.returncode != 0
    assert _saved(install)["allowed_admins"] == ["alice"]


def test_suggest_lists_accounts_that_saved_automations(install):
    (install / "data" / "webhooks.json").write_text(
        json.dumps(
            [{"jawa_admin": "jamf_admin"}, {"jawa_admin": "JAMF_ADMIN"}, {}]
        )
    )
    (install / "data" / "cron.json").write_text(
        json.dumps([{"jawa_admin": "carol"}])
    )
    assert _run(install, "suggest").stdout.split() == ["jamf_admin", "carol"]


def test_does_not_follow_a_planted_symlink(install, tmp_path_factory):
    target = tmp_path_factory.mktemp("outside") / "victim"
    target.write_text("{}")
    server = install / "data" / "server.json"
    server.unlink()
    server.symlink_to(target)
    result = _run(install, "list")
    assert result.returncode != 0
    assert target.read_text() == "{}"
