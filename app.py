# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #
#
# Copyright (c) 2026 Jamf.  All rights reserved.
#
#       Redistribution and use in source and binary forms, with or without
#       modification, are permitted provided that the following conditions are met:
#               * Redistributions of source code must retain the above copyright
#                 notice, this list of conditions and the following disclaimer.
#               * Redistributions in binary form must reproduce the above copyright
#                 notice, this list of conditions and the following disclaimer in the
#                 documentation and/or other materials provided with the distribution.
#               * Neither the name of the Jamf nor the names of its contributors may be
#                 used to endorse or promote products derived from this software without
#                 specific prior written permission.
#
#       THIS SOFTWARE IS PROVIDED BY JAMF SOFTWARE, LLC "AS IS" AND ANY
#       EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
#       WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
#       DISCLAIMED. IN NO EVENT SHALL JAMF SOFTWARE, LLC BE LIABLE FOR ANY
#       DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
#       (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
#       LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
#       ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
#       (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
#       SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
#
# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #

import glob
import json
import os
import secrets

from datetime import timedelta
from flask import (
    Flask,
    request,
    render_template,
    session,
    redirect,
    url_for,
    Response,
)
from markupsafe import escape
from waitress import serve
from typing import Any, Dict, Optional, Tuple, Union

from bin import csrf, logger, tokens, url_safety
from bin.context_processors import (
    inject_common_vars,
    register_static_cache_bust,
)
from bin.tokens import SessionEnded, fresh_token, session_ended_response
from bin.url_safety import safe_path_segment
from bin.view_modifiers import response
from views.home_view import _strip_trailing_slash, load_home

# Flask logging
logthis = logger.setup_child_logger("jawa", "app")
error_message = ""

SESSION_TIMEOUT_CHOICES = (15, 60, 240, 480)
DEFAULT_SESSION_TIMEOUT = 15


def _resolve_session_timeout(config: dict) -> int:
    """Resolve the configured session timeout (minutes) against the
    allowed ladder. Any missing / malformed / off-ladder value fails
    safe to the 15-minute default (never longer)."""
    value = config.get("session_timeout_minutes")
    if type(value) is int and value in SESSION_TIMEOUT_CHOICES:
        return value
    return DEFAULT_SESSION_TIMEOUT


# Initiate Flask
app = Flask(__name__)
# Secure cookies require HTTPS. JAWA runs HTTPS behind nginx in
# production, so Secure defaults on. A Secure cookie is dropped by the
# browser over plain http, which breaks local `python3 app.py` runs
# (login succeeds but the session cookie never returns -> login loop).
# Set JAWA_INSECURE_COOKIES=1 for local http development only.
_secure_cookies = os.environ.get("JAWA_INSECURE_COOKIES") != "1"
app.config.update(
    SESSION_COOKIE_SECURE=_secure_cookies,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=16 * 1024 * 1024,
)
app.before_request(csrf.check)
app.jinja_env.globals["csrf_field"] = csrf.field


# Session heartbeat: slide the window and apply the admin-configured
# timeout (fail-safe to 15 min) on every request, so a /setup change
# takes effect immediately with no restart.
@app.before_request
def _session_heartbeat() -> None:
    from bin import data_store

    if request.endpoint == "healthz":
        return
    config = data_store.get_server_config()
    minutes = _resolve_session_timeout(config)
    app.permanent_session_lifetime = timedelta(minutes=minutes)
    session.modified = True
    if _drop_unbacked_session(config):
        return
    # The session keeps no password, so the Jamf Pro token can only be
    # renewed while it is still valid: do it on every console request.
    if session.get("token") and request.endpoint not in (
        "static",
        "home_view.logout",
    ):
        fresh_token()


def _drop_unbacked_session(config: Dict[str, Any]) -> bool:
    """End a session that no longer proves a live, allowed sign-in.

    A username alone is not proof: a cookie signed before the login fix,
    or one whose account was later removed from allowed_admins, would
    otherwise keep console access for as long as it is used.
    """
    username = session.get("username")
    if not username or request.endpoint in ("static", "home_view.logout"):
        return False
    from views.home_view import _admin_allowed

    if session.get("token") and _admin_allowed(config, str(username)):
        return False
    logthis.warning(
        f"Ending the session for {escape(username)}: no Jamf Pro token, "
        "or the account is not in allowed_admins."
    )
    session.clear()
    return True


@app.errorhandler(SessionEnded)
def _session_ended(_err: SessionEnded) -> Response:
    return session_ended_response()


def load_secret_key(project_dir: str) -> str:
    """Return the key that signs session cookies.

    JAWA_SECRET_KEY wins when set. Otherwise the key lives in
    data/.secret_key (mode 0600), created once and reused, so a restart
    does not sign every admin out.
    """
    from_env = os.environ.get("JAWA_SECRET_KEY")
    if from_env:
        return from_env
    key_file = os.path.join(project_dir, "data", ".secret_key")
    try:
        with open(key_file) as handle:
            existing = handle.read().strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    key = secrets.token_hex(32)
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key)
    os.chmod(key_file, 0o600)
    return key


app.context_processor(inject_common_vars)
register_static_cache_bust(app)


def main() -> None:
    base_dir = os.path.dirname(__file__)
    logthis.info(f"JAWA initializing...\n Sandcrawler home:  {base_dir}")
    try:
        environment_setup(base_dir)
        from bin import data_store

        data_store.secure_private_files()
        from views._type_handlers import cron_handler

        cron_handler.migrate_cron_commands()
        register_blueprints()
        app.secret_key = load_secret_key(base_dir)
        if os.environ.get("JAWA_ALLOW_UNPINNED_LOGIN") == "1":
            logthis.warning(
                "JAWA_ALLOW_UNPINNED_LOGIN=1 is set: any server named in the "
                "login form can approve a sign-in. Development use only."
            )
        app.permanent_session_lifetime = timedelta(minutes=15)
        serve(
            app,
            url_scheme="https",
            host=os.environ.get("JAWA_BIND", "127.0.0.1"),
            port=8000,
            threads=15,
        )  # Serve me the sky with a big slice of lemon
    except Exception as err:
        logthis.critical(
            f"JAWA failed to start: {err}. Check port availability."
        )
        raise


def environment_setup(project_dir: str) -> None:
    global webhooks_file, cron_file, server_json_file, scripts_directory
    webhooks_file = os.path.abspath(
        os.path.join(project_dir, "data", "webhooks.json")
    )
    cron_file = os.path.abspath(os.path.join(project_dir, "data", "cron.json"))
    server_json_file = os.path.abspath(
        os.path.join(project_dir, "data", "server.json")
    )
    scripts_directory = os.path.abspath(os.path.join(project_dir, "scripts"))
    # The installer does not create scripts/; /healthz needs it to exist.
    os.makedirs(scripts_directory, exist_ok=True)
    logthis.info(
        f"Detecting JAWA environment:\n"
        f"Webhooks configuration file: {webhooks_file}\n"
        f"Cron configuration file: {cron_file}\n"
        f"Server configuration file: {server_json_file}\n"
        f"Scripts directory: {scripts_directory}"
    )


def register_blueprints() -> None:
    # JAWA Receiver
    from webhook import jawa_receiver

    app.register_blueprint(jawa_receiver.blueprint)
    # Tap action receiver (device-facing /tap/<service-name>)
    from webhook import tap_receiver

    app.register_blueprint(tap_receiver.blueprint)
    # Log view
    from views import log_view

    app.register_blueprint(log_view.blueprint)
    # Resources (aka files) view
    from views import resource_view

    app.register_blueprint(resource_view.blueprint)
    # Template catalog, enable, and import view
    from views import template_view

    app.register_blueprint(template_view.blueprint)
    # Search view
    from views import search_view

    app.register_blueprint(search_view.blueprint)
    # Webhook event reference (read-only docs)
    from views import brander_view

    app.register_blueprint(brander_view.blueprint)
    from views import reference_view

    app.register_blueprint(reference_view.blueprint)
    # Credential management view
    from views import credential_view

    app.register_blueprint(credential_view.blueprint)
    # Unified Automations view
    from views import automation_view

    app.register_blueprint(automation_view.blueprint)
    # Home, Dashboard and Login view
    from views import home_view

    app.register_blueprint(home_view.blueprint)


# --- Backward-compatibility 301 redirects ---
# Old webhook routes → new /automations/ routes


@app.route("/webhooks")
def _redir_webhooks():
    return redirect("/automations", code=301)


@app.route("/webhooks/jamf")
def _redir_jamf_list():
    return redirect("/automations/jamfpro", code=301)


@app.route("/webhooks/jamf/new")
def _redir_jamf_new():
    return redirect("/automations/jamfpro/new", code=301)


@app.route("/webhooks/jamf/edit")
def _redir_jamf_edit():
    name = safe_path_segment(request.args.get("name", ""))
    if not name:
        return redirect("/automations/jamfpro", code=301)
    return redirect(f"/automations/jamfpro/{name}/edit", code=301)


@app.route("/webhooks/okta")
def _redir_okta_list():
    return redirect("/automations/okta", code=301)


@app.route("/webhooks/okta/new")
def _redir_okta_new():
    return redirect("/automations/okta/new", code=301)


@app.route("/webhooks/custom")
def _redir_custom_list():
    return redirect("/automations/custom", code=301)


@app.route("/webhooks/custom/new")
def _redir_custom_new():
    return redirect("/automations/custom/new", code=301)


@app.route("/webhooks/custom/edit")
def _redir_custom_edit():
    name = safe_path_segment(request.args.get("name", ""))
    if not name:
        return redirect("/automations/custom", code=301)
    return redirect(f"/automations/custom/{name}/edit", code=301)


@app.route("/cron")
def _redir_cron_list():
    return redirect("/automations/cron", code=301)


@app.route("/cron/new")
def _redir_cron_new():
    return redirect("/automations/cron/new", code=301)


@app.route("/cron/edit")
def _redir_cron_edit():
    name = safe_path_segment(request.args.get("name", ""))
    if not name:
        return redirect("/automations/cron", code=301)
    return redirect(f"/automations/cron/{name}/edit", code=301)


@app.route("/cron/delete")
def _redir_cron_delete():
    name = safe_path_segment(request.args.get("target_job", ""))
    if not name:
        return redirect("/automations/cron", code=301)
    return redirect(f"/automations/cron/{name}/delete", code=301)


@app.route("/webhooks/delete")
def _redir_webhook_delete():
    # The redirect target names the automation's type, so it must not
    # answer anonymous callers probing for automation names.
    if "username" not in session:
        return redirect(url_for("home_view.logout"))
    name = safe_path_segment(request.args.get("target_webhook", ""))
    if not name:
        return redirect("/automations", code=301)
    # Need to look up the tag to route properly
    from bin.data_store import get_webhook_by_name

    webhook = get_webhook_by_name(name)
    tag = (
        safe_path_segment(webhook.get("tag", "custom"))
        if webhook
        else "custom"
    )
    return redirect(f"/automations/{tag}/{name}/delete", code=301)


# Server setup including making .json file necessary for webhooks
def _read_server_json(path: str) -> Dict[str, Any]:
    """Return the saved server settings, or {} if missing or unreadable."""
    if not os.path.isfile(path):
        return {}
    with open(path, "r") as fin:
        try:
            data = json.load(fin)
        except json.JSONDecodeError:
            logthis.error(
                f"{os.path.basename(path)} cannot be parsed; Setup will "
                "replace it with the values just saved."
            )
            return {}
    return data if isinstance(data, dict) else {}


def _refuse_server_change(
    saved: Dict[str, Any], jps_url: str, jps_url2: str
) -> Optional[Response]:
    """Require the admin's Jamf Pro password to change the pinned servers.

    The pinned servers are what approve every later sign-in, so whoever
    can change them can let in any account. The password is checked
    against the server pinned now, not the one being saved.
    """
    current = (saved.get("jps_url") or "", saved.get("alternate_jps") or "")
    if not current[0] or (jps_url, jps_url2) == current:
        return None
    username = str(session.get("username") or "")
    password = request.form.get("current_password") or ""
    if not tokens.password_ok(current[0], username, password):
        logthis.warning(
            f"{username} tried to change the Jamf Pro servers without a "
            "valid password; nothing was saved."
        )
        return redirect(
            url_for(
                "error",
                error="Password required",
                error_message="Enter your Jamf Pro password to change the "
                "Jamf Pro servers.",
            )
        )
    logthis.warning(
        f"{username} changed the Jamf Pro servers from {current} to "
        f"{(jps_url, jps_url2)}."
    )
    return None


@app.route("/setup", methods=["GET", "POST"])
def setup() -> Union[Response, str]:
    if "username" not in session:
        return redirect(
            url_for(
                "home_view.logout",
                error_title="Session Timed Out",
                error_message="Please sign in again",
            )
        )
    if request.method == "POST":
        logthis.debug(
            f"[{session.get('url')}] {session.get('username')} /setup - POST"
        )
        server_url = _strip_trailing_slash(request.form.get("address") or "")
        if not server_url:
            return redirect(url_for("setup"))
        jps_url = _strip_trailing_slash(request.form.get("jss-lock") or "")
        jps2_check = request.form.get("alternate-jamf")
        jps_url2 = _strip_trailing_slash(request.form.get("alternate") or "")
        timeout_raw = request.form.get("session_timeout_minutes", "")
        try:
            timeout_val = int(timeout_raw)
        except (TypeError, ValueError):
            timeout_val = DEFAULT_SESSION_TIMEOUT
        # Clamp to the allowed ladder; never store an off-ladder value.
        session_timeout = _resolve_session_timeout(
            {"session_timeout_minutes": timeout_val}
        )
        logthis.info(
            f"{session.get('username')} made JAWA Setup Changes\n"
            f"JAWA URL: {server_url}\n"
            f"Primary JPS: {jps_url}\n"
            f"Alternate JPS: {jps_url2}\n"
            f"Alternate enabled?: {jps2_check}"
        )
        new_json = {}
        if "allowed_admins" in request.form:
            from views.home_view import _parse_admin_names

            admins = _parse_admin_names(request.form["allowed_admins"])
            # Never let a save lock out the account making it.
            me = str(session.get("username") or "")
            if me and me.lower() not in {a.lower() for a in admins}:
                admins.append(me)
            new_json["allowed_admins"] = admins
        if server_url != "":
            new_json["jawa_address"] = server_url
        if jps_url != "":
            new_json["jps_url"] = jps_url
        if "failure_alert_url" in request.form:
            # Empty clears the alert. Only saved when the field was posted,
            # so a save from another form cannot wipe it.
            alert = (request.form.get("failure_alert_url") or "").strip()
            if alert and not url_safety.is_public_https_url(alert):
                return redirect(
                    url_for(
                        "error",
                        error="Invalid alert URL",
                        error_message="The failure alert URL must be https "
                        "to a public host.",
                    )
                )
            new_json["failure_alert_url"] = alert
        # Start from what is already saved, so keys this form does not
        # post (brand, and anything else other code keeps here) survive.
        server_json = _read_server_json(server_json_file)
        refused = _refuse_server_change(server_json, jps_url, jps_url2)
        if refused:
            return refused
        server_json.update(
            {
                "jawa_address": server_url,
                "jps_url": jps_url,
                "alternate_jps": jps_url2,
                "session_timeout_minutes": session_timeout,
            }
        )
        server_json.update(new_json)
        from bin.data_store import atomic_write_json

        atomic_write_json(server_json_file, server_json)

        return redirect(url_for("success", success_msg="JAWA Setup Complete!"))
    else:
        logthis.debug(
            f"[{session.get('url')}] {session.get('username')} - /setup - GET"
        )
        if not os.path.isfile(server_json_file):
            from bin.data_store import atomic_write_json

            atomic_write_json(
                server_json_file,
                {"jawa_address": "", "jps_url": "", "alternate_jps": ""},
                private=True,
            )
        with open(server_json_file, "r") as fin:
            server_json = json.load(fin)
        session_timeout = _resolve_session_timeout(server_json)
        jps_url2 = server_json.get("alternate_jps")
        if jps_url2 == str(escape(session["url"])):
            primary_jps = server_json["jps_url"]
        else:
            primary_jps = str(escape(session["url"]))
        jawa_url = server_json.get("jawa_address")
        return render_template(
            "setup/setup.html",
            login="false",
            jps_url=primary_jps,
            jps_url2=jps_url2,
            jawa_url=jawa_url,
            session_timeout=session_timeout,
            allowed_admins="\n".join(server_json.get("allowed_admins") or []),
            failure_alert_url=server_json.get("failure_alert_url") or "",
            username=session.get("username"),
        )


@app.route("/cleanup", methods=["GET", "POST"])
@response(template_file="setup/cleanup.html")
def cleanup() -> Union[Response, Dict[str, Any]]:
    if "username" not in session:
        return redirect(
            url_for(
                "home_view.logout",
                error_title="Session Timed Out",
                error_message="Please sign in again",
            )
        )
    if request.method != "POST":
        owd = os.getcwd()
        if not os.path.isdir(scripts_directory):
            os.mkdir(scripts_directory)
        os.chdir(scripts_directory)
        old_scripts = glob.glob("*.old")
        os.chdir(owd)
        return {
            "username": session.get("username"),
            "scripts_dir": scripts_directory,
            "scripts": old_scripts,
        }
    logthis.info(
        f"[{session.get('url')}] {session.get('username')} is cleaning up scripts..."
    )
    owd = os.getcwd()
    if not os.path.isdir(scripts_directory):
        os.mkdir(scripts_directory)
    os.chdir(scripts_directory)
    del_list = []
    for file in glob.glob("*.old"):
        logthis.info(
            f"[{session.get('url')}] {session.get('username')} removed the script {file}..."
        )
        del_list.append(f"{file}")
        os.remove(file)
    os.chdir(owd)
    if not del_list:
        success_msg = "No Script files found to clean up."
    else:
        txt_list = "Deleted: \n"
        for file in del_list:
            txt_list += f"{file}\n"
        success_msg = txt_list or "No script files found to clean up."
    return redirect(url_for("success", success_msg=success_msg))


@app.route("/")
def home() -> Union[Response, str]:
    return load_home()


@app.route("/healthz")
def healthz() -> Tuple[Dict[str, str], int]:
    """Unauthenticated health check for uptime monitors.

    Reads the stores directly instead of through data_store, whose readers
    create missing files, so a probe never writes to disk or the log.
    """
    from bin import data_store

    for path in (data_store.WEBHOOKS_FILE, data_store.CRON_FILE):
        try:
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
        except FileNotFoundError:
            continue  # a fresh install has no stores until the first save
        except (OSError, ValueError):
            return {"status": "fail", "check": os.path.basename(path)}, 503
    if not os.path.isdir(data_store.SCRIPTS_DIR):
        return {"status": "fail", "check": "scripts"}, 503
    return {"status": "ok"}, 200


@app.route("/success", methods=["GET", "POST"])
def success(success_msg="") -> Union[Response, str]:
    if "username" not in session:
        logthis.info("No user logged in - returning to login page.")
        return redirect(
            url_for(
                "home_view.logout",
                error_title="Session Timed Out",
                error_message="Please sign in again",
            )
        )
    flashed = session.pop("success_ctx", None)
    if flashed:
        return render_template(
            "success.html",
            login="true",
            username=str(escape(session["username"])),
            **flashed,
        )
    success_msg = request.args.get("success_msg")
    if success_msg:
        success_msg = escape(success_msg)
    return render_template(
        "success.html",
        success_msg=success_msg,
        login="true",
        username=str(escape(session["username"])),
    )


@app.route("/error", methods=["GET", "POST"])
def error() -> Union[Response, str]:
    error_title = request.args.get("error")
    error_message = request.args.get("error_message")
    if error_title:
        error_title = escape(error_title)
    if error_message:
        error_message = escape(error_message)
    if "username" not in session:
        return redirect(url_for("home_view.logout"))
    logthis.warning(
        f"[{session.get('url')}] {session.get('username').title()} was a victim of a series of accidents, as are we all. (/error)"
    )
    return render_template(
        "error.html",
        username=session.get("username"),
        error=error_title,
        error_message=error_message,
    )


@app.errorhandler(404)
def page_not_found(e) -> Union[Response, str]:
    if "username" in session:
        logthis.info(
            f"[{session.get('url')}] {session.get('username')} wandered off course  ({request.path}) - redirecting to /dashboard."
        )
        return redirect(url_for("home_view.dashboard"))
    logthis.info(
        f"An invalid path ({request.path}) was provided and no user is logged in.  Returning login page."
    )
    return load_home()


@app.errorhandler(500)
def internal_error(e) -> Union[Response, Tuple[str, int]]:
    logthis.exception(
        f"500 at {request.path} for {session.get('username', 'anonymous')}"
    )
    if "username" in session:
        return (
            render_template(
                "error.html",
                username=session.get("username"),
                error="Something went wrong",
                error_message="An unexpected error occurred. "
                "The details have been logged.",
            ),
            500,
        )
    return load_home(), 500


@app.errorhandler(403)
def forbidden(e) -> Union[Response, Tuple[str, int]]:
    if "username" in session:
        return (
            render_template(
                "error.html",
                username=session.get("username"),
                error="Forbidden",
                error_message="You do not have access to that resource.",
            ),
            403,
        )
    return load_home(), 403


@app.errorhandler(405)
def method_not_allowed(e) -> Union[Response, Tuple[str, int]]:
    if "username" in session:
        return (
            render_template(
                "error.html",
                username=session.get("username"),
                error="Method not allowed",
                error_message="That action isn't allowed here.",
            ),
            405,
        )
    return load_home(), 405


if __name__ == "__main__":
    main()
