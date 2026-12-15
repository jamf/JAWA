"""CSRF, pinned-server changes, and outbound alert URL checks."""

import json
import os

import pytest
import requests

from bin import url_safety

SETUP = {
    "address": "https://jawa.example.test",
    "jss-lock": "https://jamf.example.test",
    "alternate": "",
    "session_timeout_minutes": "15",
}


@pytest.fixture()
def csrf_on():
    import app as jawa_app

    jawa_app.app.config["CSRF_ENABLED"] = True
    yield
    jawa_app.app.config["CSRF_ENABLED"] = False


def test_post_without_csrf_token_is_refused(
    logged_in_client, jawa_env, csrf_on
):
    before = jawa_env.server_file.read_text()
    resp = logged_in_client.post(
        "/setup", data={**SETUP, "session_timeout_minutes": "240"}
    )
    assert resp.status_code == 400
    assert jawa_env.server_file.read_text() == before


def test_post_with_csrf_token_from_the_page_is_accepted(
    logged_in_client, jawa_env, csrf_on
):
    page = logged_in_client.get("/setup").data.decode()
    assert 'name="csrf_token"' in page
    with logged_in_client.session_transaction() as sess:
        token = sess["csrf"]
    resp = logged_in_client.post("/setup", data={**SETUP, "csrf_token": token})
    assert resp.status_code == 302
    assert "/success" in resp.headers["Location"]


def test_login_form_carries_csrf_token(client, jawa_env):
    assert 'name="csrf_token"' in client.get("/").data.decode()


def test_webhook_receiver_is_exempt_from_csrf(client, jawa_env, csrf_on):
    resp = client.post("/hooks/missing", json={"event": {}})
    assert resp.status_code == 401


def test_changing_jamf_server_needs_password(
    logged_in_client, jawa_env, monkeypatch
):
    def deny(url, **kwargs):
        return type(
            "R",
            (),
            {
                "status_code": 401,
                "raise_for_status": lambda s: (_ for _ in ()).throw(
                    requests.exceptions.HTTPError()
                ),
            },
        )()

    monkeypatch.setattr(requests, "post", deny)
    resp = logged_in_client.post(
        "/setup",
        data={
            **SETUP,
            "jss-lock": "https://attacker.example",
            "current_password": "wrong",
        },
    )
    assert "Password+required" in resp.headers["Location"]
    assert (
        json.loads(jawa_env.server_file.read_text())["jps_url"]
        == "https://jamf.example.test"
    )


def test_unpinning_jamf_server_needs_password(logged_in_client, jawa_env):
    form = {k: v for k, v in SETUP.items() if k != "jss-lock"}
    resp = logged_in_client.post("/setup", data=form)
    assert "Password+required" in resp.headers["Location"]


def test_changing_jamf_server_with_password_is_saved(
    logged_in_client, jawa_env
):
    resp = logged_in_client.post(
        "/setup",
        data={
            **SETUP,
            "alternate": "https://alt.example.test",
            "current_password": "hunter2",
        },
    )
    assert "/success" in resp.headers["Location"]
    assert (
        json.loads(jawa_env.server_file.read_text())["alternate_jps"]
        == "https://alt.example.test"
    )


@pytest.mark.parametrize(
    "url, addr",
    [
        ("http://hooks.example.com/x", "93.184.216.34"),
        ("https://metadata.example/x", "169.254.169.254"),
        ("https://local.example/x", "127.0.0.1"),
        ("https://lan.example/x", "10.0.0.5"),
    ],
)
def test_setup_refuses_non_public_alert_url(
    logged_in_client, jawa_env, monkeypatch, url, addr
):
    monkeypatch.setattr(url_safety, "_resolve", lambda host, port: [addr])
    resp = logged_in_client.post(
        "/setup", data={**SETUP, "failure_alert_url": url}
    )
    assert "Invalid+alert+URL" in resp.headers["Location"]
    assert "failure_alert_url" not in json.loads(
        jawa_env.server_file.read_text()
    )


def test_alert_post_skips_private_host_and_redirects(monkeypatch, jawa_env):
    from bin import failure_alert

    sent = []
    monkeypatch.setattr(requests, "post", lambda url, **kw: sent.append(kw))
    monkeypatch.setattr(
        url_safety, "_resolve", lambda host, port: ["192.168.1.1"]
    )
    failure_alert.post("https://hooks.example.com/x", "boom")
    assert sent == []
    monkeypatch.setattr(
        url_safety, "_resolve", lambda host, port: ["93.184.216.34"]
    )
    failure_alert.post("https://hooks.example.com/x", "boom")
    assert sent[0]["allow_redirects"] is False


def test_footer_and_user_agent_share_one_version(client, jawa_env):
    from bin.version import JAWA_VERSION
    from views._type_handlers.jamf_handler import USER_AGENT_STRING

    assert USER_AGENT_STRING == f"JAWA%20v{JAWA_VERSION}"
    assert f"v{JAWA_VERSION}<br>" in client.get("/").data.decode()


def _script():
    import io

    return (io.BytesIO(b"#!/usr/bin/env python3\nprint('hi')\n"), "hook.py")


def test_username_only_session_is_ended(client, jawa_env):
    with client.session_transaction() as sess:
        sess["username"] = "pytest-admin"
        sess["url"] = "https://jamf.example.test"
    resp = client.get("/dashboard")
    assert "/logout" in resp.headers["Location"]
    with client.session_transaction() as sess:
        assert "username" not in sess


def test_session_ends_when_removed_from_allowed_admins(
    logged_in_client, jawa_env
):
    cfg = json.loads(jawa_env.server_file.read_text())
    cfg["allowed_admins"] = ["someone-else"]
    jawa_env.server_file.write_text(json.dumps(cfg))
    resp = logged_in_client.get("/dashboard")
    assert "/logout" in resp.headers["Location"]


def test_custom_webhook_needs_credentials(logged_in_client, jawa_env):
    resp = logged_in_client.post(
        "/automations/custom/new",
        data={"custom_name": "open-hook", "new_file": _script()},
        content_type="multipart/form-data",
    )
    assert b"Authentication required" in resp.data
    assert json.loads(jawa_env.webhooks_file.read_text()) == []


def test_custom_edit_keeps_stored_credentials(logged_in_client, jawa_env):
    logged_in_client.post(
        "/automations/custom/new",
        data={
            "custom_name": "keyed",
            "basic": "basic",
            "basic_username": "u",
            "new-password": "p",
            "custom": "custom",
            "api_key": "k",
            "new_file": _script(),
        },
        content_type="multipart/form-data",
    )
    form = logged_in_client.get("/automations/custom/keyed/edit").data.decode()
    assert 'name="basic" value="basic"\n               checked' in form
    logged_in_client.post(
        "/automations/custom/keyed/edit",
        data={
            "custom_name": "keyed",
            "description": "new",
            "basic": "basic",
            "basic_username": "u",
            "custom": "custom",
            "api_key": "",
        },
        content_type="multipart/form-data",
    )
    saved = json.loads(jawa_env.webhooks_file.read_text())[0]
    assert (
        saved["webhook_username"],
        saved["webhook_password"],
        saved["api_key"],
    ) == ("u", "p", "k")


def test_jamf_edit_blank_password_keeps_stored_one(logged_in_client, jawa_env):
    logged_in_client.post(
        "/automations/jamfpro/new",
        data={
            "webhook_name": "jhook",
            "event": "ComputerAdded",
            "choice": "basic",
            "basic_username": "u",
            "basic_password": "p",
            "new_file": _script(),
        },
        content_type="multipart/form-data",
    )
    logged_in_client.post(
        "/automations/jamfpro/jhook/edit",
        data={
            "webhook_name": "jhook",
            "choice": "basic",
            "basic_username": "u",
            "basic_password": "",
        },
        content_type="multipart/form-data",
    )
    saved = json.loads(jawa_env.webhooks_file.read_text())[0]
    assert saved["webhook_password"] == "p"


def test_jamf_webhook_needs_credentials(logged_in_client, jawa_env):
    resp = logged_in_client.post(
        "/automations/jamfpro/new",
        data={
            "webhook_name": "jopen",
            "event": "ComputerAdded",
            "choice": "none",
            "new_file": _script(),
        },
        content_type="multipart/form-data",
    )
    assert b"Authentication required" in resp.data


@pytest.mark.parametrize(
    "auto_type, field",
    [
        ("custom", "custom_name"),
        ("okta", "webhookname"),
        ("cron", "cron_name"),
    ],
)
def test_create_rejects_unsafe_names(
    logged_in_client, jawa_env, auto_type, field
):
    resp = logged_in_client.post(
        f"/automations/{auto_type}/new",
        data={
            field: "a/b<x>",
            "custom": "custom",
            "api_key": "k",
            "new_file": _script(),
            "script": _script(),
        },
        content_type="multipart/form-data",
    )
    assert b"letters, numbers" in resp.data


def test_installer_banner_matches_version():
    import re

    from bin.version import JAWA_VERSION

    path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "bin", "installer.sh"
    )
    with open(path, encoding="utf-8") as handle:
        banners = re.findall(r"^\s+v(\d+\.\d+\.\d+)\s*$", handle.read(), re.M)
    assert banners == [JAWA_VERSION]


def test_pinned_server_without_alternate_hides_url_field(client, jawa_env):
    jawa_env.server_file.write_text(
        json.dumps(
            {"jps_url": "https://jamf.example.test", "allowed_admins": ["a"]}
        )
    )
    page = client.get("/").data.decode()
    assert 'name="url"' not in page
    assert 'name="username"' in page
