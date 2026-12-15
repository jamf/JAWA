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

import json
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from bin import logger
from bin.data_store import (
    get_jawa_address,
    get_webhook_schemas,
    save_script,
    save_all_webhooks,
    retire_script,
)
from bin.tokens import fresh_token
from bin.version import JAWA_VERSION
from views._type_handlers.base import (
    AutomationError,
    AutomationHandler,
    validate_webhook_name,
)

USER_AGENT_STRING = f"JAWA%20v{JAWA_VERSION}"

XML = "application/xml"

logthis = logger.setup_child_logger("jawa", "jamf_handler")
VERIFY_SSL = True

SMART_GROUP_EVENTS = [
    "SmartGroupMobileDeviceMembershipChange",
    "SmartGroupComputerMembershipChange",
    "SmartGroupUserMembershipChange",
]

MOBILE_DISPLAY_FIELDS_XML = (
    "<enable_display_fields_for_group_object>true"
    "</enable_display_fields_for_group_object>"
    "<display_fields>"
    "<display_field><name>Asset Tag</name></display_field>"
    "<display_field><name>Building</name></display_field>"
    "<display_field><name>Department</name></display_field>"
    "<display_field><name>Email Address</name></display_field>"
    "<display_field><name>Last Inventory Update</name></display_field>"
    "<display_field><name>Last Enrollment</name></display_field>"
    "</display_fields>"
)


def xml_escape(value: str) -> str:
    """Escape a value interpolated into the webhook XML body.

    The XML is hand-built with f-strings, so an unescaped & or < in a
    webhook name produces a malformed body that Jamf rejects with an
    opaque error.
    """
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _build_auth_xml(form: Any) -> str:
    auth_xml = "<authentication_type>NONE</authentication_type>"
    if form.get("choice") == "custom":
        # Same "null" fallback _extract_auth_fields stores, so the header
        # Jamf Pro sends matches what the receiver checks.
        header = json.dumps({"x-api-key": form.get("api_key") or "null"})
        return (
            "<authentication_type>HEADER</authentication_type>"
            f"<header>{xml_escape(header)}</header>"
        )
    if form.get("choice") == "basic":
        basic_user = form.get("basic_username", "")
        basic_pass = form.get("basic_password", "")
        if basic_user or basic_pass:
            auth_xml = "<authentication_type>BASIC</authentication_type>"
            if basic_user == "null" and basic_pass == "null":
                auth_xml = "<authentication_type>NONE</authentication_type>"
            else:
                # Escaped for the same reason _build_webhook_xml escapes
                # name and event: this is hand-built f-string XML, and a
                # value that closes its own element injects sibling
                # elements into the <webhook> object -- including a
                # second <url>, which would point Jamf Pro's deliveries
                # elsewhere while JAWA's record still showed its own
                # callback. A password containing a bare & or < also just
                # produces a body Jamf rejects with an opaque error.
                safe_user = xml_escape(basic_user or "null")
                safe_pass = xml_escape(basic_pass or "null")
                auth_xml += f"<username>{safe_user}</username>"
                auth_xml += f"<password>{safe_pass}</password>"
    return auth_xml


def _build_webhook_xml(
    name: str,
    enabled: Optional[str],
    server_address: str,
    event: str,
    auth_xml: str,
    extra_xml: str,
) -> str:
    safe_name = xml_escape(name)
    # None leaves Jamf Pro's current enabled state alone (edit path).
    enabled_xml = "" if enabled is None else f"<enabled>{enabled}</enabled>"
    return (
        f"<webhook>"
        f"<name>{safe_name}</name>"
        f"{enabled_xml}"
        f"<url>{server_address}/hooks/{safe_name}</url>"
        f"<content_type>application/json</content_type>"
        f"<event>{xml_escape(event)}</event>"
        f"{auth_xml}"
        f"{extra_xml}"
        f"</webhook>"
    )


def _smart_group_info(event: str) -> Tuple[str, str, str, str]:
    """Returns (notice, instructions, enablement, extra_xml)."""
    if event in SMART_GROUP_EVENTS:
        notice = "NOTICE!  This webhook is not yet enabled."
        instructions = "Specify desired Smart Group and enable: "
        enablement = "false"
    else:
        notice = ""
        instructions = ""
        enablement = "true"

    if event == "SmartGroupMobileDeviceMembershipChange":
        extra_xml = MOBILE_DISPLAY_FIELDS_XML
    else:
        extra_xml = ""

    return notice, instructions, enablement, extra_xml


def auth_missing(form: Any) -> bool:
    """True unless the form picks Basic with both values, or an API key.

    The webhook name is the only other thing a caller needs, so a webhook
    without credentials runs its script for anyone.
    """
    choice = form.get("choice")
    if choice == "basic":
        return not (form.get("basic_username") and form.get("basic_password"))
    if choice == "custom":
        return not form.get("api_key")
    return True


def auth_required() -> AutomationError:
    return AutomationError(
        "Authentication required",
        "Choose Basic authentication with a username and password, "
        "or an API key.",
    )


def _keep_stored_password(form: Any, existing: Dict) -> Any:
    """An edit that leaves the Basic password blank keeps the stored one.

    The edit form never shows the stored password, so a blank field means
    "unchanged", not "no password".
    """
    stored = existing.get("webhook_password")
    if (
        form.get("choice") != "basic"
        or form.get("basic_password")
        or stored in (None, "", "null")
    ):
        return form
    kept = dict(form.items())
    kept["basic_password"] = stored
    return kept


def _extract_auth_fields(form: Any) -> Tuple[str, str, str, Any, Any]:
    """Extract auth fields from form. Returns (user, pass, apikey, extra_notice, custom_header)."""
    # `or "null"`, not a get() default: the default only fires when the
    # key is ABSENT, but a submitted-yet-empty input posts "". Since the
    # auth fields are labelled optional, picking a radio and leaving the
    # boxes blank is expected -- and storing "" there meant
    # _build_auth_xml told Jamf NONE while validate_webhook compared the
    # receiver's "null" default against "", so every inbound event was
    # rejected 401 forever behind a success page saying "Enabled".
    if form.get("choice") == "basic":
        webhook_user = form.get("basic_username") or "null"
        webhook_pass = form.get("basic_password") or "null"
    else:
        webhook_user = "null"
        webhook_pass = "null"

    if form.get("choice") == "custom":
        webhook_apikey = form.get("api_key") or "null"
        extra_notice = (
            "Copy and paste the following into the Header "
            "Authentication section of Jamf Pro webhooks:"
        )
        custom_header = {"x-api-key": f"{webhook_apikey}"}
    else:
        webhook_apikey = "null"
        extra_notice = None
        custom_header = None

    return (
        webhook_user,
        webhook_pass,
        webhook_apikey,
        extra_notice,
        custom_header,
    )


JAMF_STATUS_TIMEOUT_S = 5


def jamf_status(automation: Dict, session_data: Dict) -> Dict[str, Any]:
    """Ask Jamf Pro whether it will send this automation's event.

    Returns {"state": "enabled" | "disabled" | "unknown",
    "smart_group_id": ..., "reason": ...}. A slow or unreachable Jamf Pro
    gives "unknown" and never raises, so the detail page still renders.
    """
    jamf_id = automation.get("jamf_id")
    base = session_data.get("url") or automation.get("url")
    if not jamf_id or not base:
        return {"state": "unknown", "reason": "no Jamf Pro ID stored"}
    try:
        resp = requests.get(
            f"{base}/JSSResource/webhooks/id/{jamf_id}",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {session_data.get('token')}",
                "User-Agent": USER_AGENT_STRING,
            },
            verify=VERIFY_SSL,
            timeout=JAMF_STATUS_TIMEOUT_S,
        )
    except requests.exceptions.Timeout:
        return {"state": "unknown", "reason": "timed out"}
    except requests.exceptions.RequestException as err:
        logthis.warning(f"Jamf Pro status check failed: {err}")
        return {"state": "unknown", "reason": "connection failed"}
    if resp.status_code != 200:
        return {
            "state": "unknown",
            "reason": f"Jamf Pro answered HTTP {resp.status_code}",
        }
    try:
        body = resp.json()
        webhook = body.get("webhook") if isinstance(body, dict) else None
        if not isinstance(webhook, dict):
            raise ValueError("no webhook object")
        enabled = webhook["enabled"]
    except (ValueError, KeyError):
        return {"state": "unknown", "reason": "unexpected reply"}
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() == "true"
    group = webhook.get("smart_group_id")
    return {
        "state": "enabled" if enabled else "disabled",
        "smart_group_id": group,
        "reason": "",
    }


class JamfHandler(AutomationHandler):
    tag = "jamfpro"
    display_name = "Jamf Pro"
    summary = (
        "Runs a script when Jamf Pro sends an event, for example a device "
        "enrolls."
    )
    badge_class = "badge-extensions"
    icon = "webhook.png"
    supports_edit = True
    supports_auth = True

    def get_create_context(self, session_data: Dict) -> Dict[str, Any]:
        # The event dropdown is generated from the same catalog the
        # Webhook Reference pages use, so the two cannot drift.
        return {
            "url": session_data.get("url"),
            "event_categories": get_webhook_schemas()["categories"],
            "generated_api_key": secrets.token_urlsafe(24),
        }

    def process_create(
        self,
        form: Any,
        files: Any,
        session_data: Dict,
    ) -> Dict[str, Any]:
        webhook_name = form.get("webhook_name", "")
        event = form.get("event", "")
        description = form.get("description", "")

        # Was `" " in webhook_name` only. xml_escape() now makes a name
        # containing "&" or "<" well-formed XML, which turned a visible
        # Jamf API error into a webhook Jamf creates but can never reach.
        validate_webhook_name(webhook_name)

        server_address = get_jawa_address()
        if not server_address:
            raise AutomationError(
                "Setup Required",
                "Configure your JAWA address and Jamf Pro server "
                "before creating an automation.",
                link="/setup",
                link_text="Go to Setup",
            )
        if auth_missing(form):
            raise auth_required()

        # Ensure token is valid
        fresh_token(session_data)

        # Save script
        new_file = files.get("new_file")
        if not new_file or not new_file.filename:
            raise AutomationError("Error", "A script file is required.")
        script_path = save_script(new_file, webhook_name)

        # Smart group handling
        notice, instructions, enablement, extra_xml = _smart_group_info(event)

        # Auth
        auth_xml = _build_auth_xml(form)
        (
            webhook_user,
            webhook_pass,
            webhook_apikey,
            extra_notice,
            custom_header,
        ) = _extract_auth_fields(form)

        # Build XML and POST to Jamf
        xml_data = _build_webhook_xml(
            webhook_name,
            enablement,
            server_address,
            event,
            auth_xml,
            extra_xml,
        )
        full_url = session_data["url"] + "/JSSResource/webhooks/id/0"
        logthis.info(
            f"{session_data.get('username')} creating a new JPS webhook "
            f"{webhook_name}."
        )

        try:
            resp = requests.post(
                full_url,
                headers={
                    "Content-Type": XML,
                    "Authorization": f"Bearer {session_data['token']}",
                    "User-Agent": USER_AGENT_STRING,
                },
                data=xml_data,
                verify=VERIFY_SSL,
                timeout=30,
            )
        except requests.exceptions.Timeout as err:
            logthis.error(
                f"Timeout creating Jamf webhook {webhook_name}: {err}"
            )
            raise AutomationError(
                "Connection Timeout",
                f"Request to Jamf Pro server timed out after 30 seconds. {err}",
            )
        except requests.exceptions.ConnectionError as err:
            logthis.error(
                f"Connection error creating Jamf webhook {webhook_name}: {err}"
            )
            raise AutomationError(
                "Connection Error",
                f"Could not connect to Jamf Pro server. Check network connectivity. {err}",
            )
        except Exception as err:
            logthis.error(
                f"Unexpected error creating Jamf webhook {webhook_name}: {err}"
            )
            raise AutomationError(
                "API Error", f"Failed to create webhook in Jamf Pro. {err}"
            )

        logthis.info(f"[{resp.status_code}]  {resp.text}")

        if resp.status_code == 409:
            logthis.error(
                f"Duplicate webhook name {webhook_name} in Jamf Pro (status 409)"
            )
            raise AutomationError(
                "Duplicate",
                f'The webhook name "{webhook_name}" already exists in '
                f"your Jamf Pro Server.",
            )
        elif resp.status_code >= 400:
            logthis.error(
                f"Jamf API error creating webhook {webhook_name}: "
                f"HTTP {resp.status_code} - {resp.text}"
            )
            raise AutomationError(
                "API Error",
                f"Jamf Pro returned HTTP {resp.status_code}. "
                f"Check permissions and server configuration.",
            )

        result = re.search("<id>(.*)</id>", resp.text)
        jamf_id = result.group(1) if result else ""
        new_link = f"{session_data['url']}/webhooks.html?id={jamf_id}&o=r"

        entry = {
            "url": str(session_data["url"]),
            "jawa_admin": str(session_data["username"]),
            "name": webhook_name,
            "webhook_username": webhook_user,
            "webhook_password": webhook_pass,
            "api_key": webhook_apikey,
            "event": event,
            "script": script_path,
            "description": description,
            "tag": "jamfpro",
            "jamf_id": jamf_id,
            # What Jamf Pro was told at creation. The receiver does not
            # read this key; it only labels the automation in lists.
            "jamf_enabled": enablement == "true",
        }

        return {
            "entry": entry,
            "success_msg": "New webhook created:",
            "new_link": new_link,
            "new_here": webhook_name,
            "smart_group_notice": notice,
            "smart_group_instructions": instructions,
            "extra_notice": extra_notice,
            "custom_header": custom_header,
        }

    def process_edit(
        self,
        form: Any,
        files: Any,
        session_data: Dict,
        existing: Dict,
        all_items: Any,
    ) -> Dict[str, Any]:
        fresh_token(session_data)

        name = existing["name"]
        new_name = form.get("webhook_name") or name
        description = form.get("description", existing.get("description"))
        new_event = form.get("event") or existing.get("event")
        form = _keep_stored_password(form, existing)
        if auth_missing(form):
            raise auth_required()

        (
            webhook_user,
            webhook_pass,
            webhook_apikey,
            extra_notice,
            custom_header,
        ) = _extract_auth_fields(form)

        # Handle script upload
        if files.get("new_file") and files["new_file"].filename:
            script_path = save_script(files["new_file"], new_name)
        else:
            script_path = existing.get("script", "")

        # Update the entry in the list
        existing["name"] = new_name
        existing["description"] = description
        existing["event"] = new_event
        existing["webhook_username"] = webhook_user
        existing["webhook_password"] = webhook_pass
        existing["api_key"] = webhook_apikey
        existing["script"] = script_path
        existing["jawa_admin"] = session_data.get("username")

        # Smart group handling
        notice, instructions, enablement, extra_xml = _smart_group_info(
            new_event
        )

        # Auth XML
        auth_xml = _build_auth_xml(form)

        # Build XML and PUT to Jamf
        server_address = get_jawa_address()
        xml_data = _build_webhook_xml(
            new_name,
            None,
            server_address,
            new_event,
            auth_xml,
            extra_xml,
        )
        full_url = (
            f"{session_data['url']}/JSSResource/webhooks/id/"
            f"{existing.get('jamf_id')}"
        )

        try:
            resp = requests.put(
                full_url,
                headers={
                    "Content-Type": XML,
                    "Authorization": f"Bearer {session_data['token']}",
                    "User-Agent": USER_AGENT_STRING,
                },
                data=xml_data,
                verify=VERIFY_SSL,
                timeout=30,
            )
        except requests.exceptions.Timeout as err:
            logthis.error(f"Timeout editing Jamf webhook {new_name}: {err}")
            raise AutomationError(
                "Connection Timeout",
                f"Request to Jamf Pro server timed out after 30 seconds. {err}",
            )
        except requests.exceptions.ConnectionError as err:
            logthis.error(
                f"Connection error editing Jamf webhook {new_name}: {err}"
            )
            raise AutomationError(
                "Connection Error",
                f"The request could not be sent to your Jamf Pro server, "
                f"check your network connection. Details: {err}",
            )
        except Exception as err:
            logthis.error(
                f"Unexpected error editing Jamf webhook {new_name}: {err}"
            )
            raise AutomationError(
                "Connection Error",
                f"The request could not be sent to your Jamf Pro server, "
                f"check your network connection. Details: {err}",
            )

        if resp.status_code == 409:
            logthis.error(
                f"Duplicate webhook name {new_name} in Jamf Pro (status 409)"
            )
            raise AutomationError(
                "Duplicate",
                f'The webhook name "{new_name}" already exists in '
                f"your Jamf Pro Server.",
            )
        elif resp.status_code == 401:
            logthis.error(
                f"Insufficient privileges for {session_data.get('username')} "
                f"to edit webhook {new_name} (status 401)"
            )
            raise AutomationError(
                "Insufficient privileges",
                f"{session_data.get('username')} doesn't have privileges "
                f"to update webhooks. Check your account privileges in "
                f"Jamf Pro Settings.",
            )
        elif resp.status_code >= 400:
            logthis.error(
                f"Jamf API error editing webhook {new_name}: "
                f"HTTP {resp.status_code} - {resp.text}"
            )
            raise AutomationError(
                "API Error",
                f"Jamf Pro returned HTTP {resp.status_code}. "
                f"Check permissions and server configuration.",
            )

        # Save updated list
        save_all_webhooks(all_items)

        result = re.search("<id>(.*)</id>", resp.text)
        jamf_id = result.group(1) if result else existing.get("jamf_id")
        new_link = f"{session_data['url']}/webhooks.html?id={jamf_id}&o=r"

        logthis.info(
            f"{session_data.get('username')} edited a Jamf webhook. "
            f"Name: {name} Jamf link: {new_link}"
        )

        return {
            "success_msg": "Webhook edited:",
            "new_link": new_link,
            "new_here": new_name,
            "smart_group_notice": notice,
            "smart_group_instructions": instructions,
            "extra_notice": extra_notice,
            "custom_header": custom_header,
        }

    def process_delete(
        self, automation: Dict, session_data: Dict
    ) -> Optional[str]:
        fresh_token(session_data)
        # Disable and rename in Jamf Pro
        data = (
            f"<webhook><name>{automation['name']}.old.{time.time()}</name>"
            f"<enabled>false</enabled></webhook>"
        )
        full_url = (
            f"{session_data['url']}/JSSResource/webhooks/name/"
            f"{automation['name']}"
        )
        try:
            resp = requests.put(
                full_url,
                headers={
                    "Content-Type": XML,
                    "Authorization": f"Bearer {session_data['token']}",
                    "User-Agent": USER_AGENT_STRING,
                },
                data=data,
                timeout=30,
            )
            if resp.status_code >= 400:
                logthis.error(
                    f"Error disabling Jamf webhook {automation['name']}: "
                    f"HTTP {resp.status_code}"
                )
                return (
                    f"Jamf Pro refused to disable the webhook "
                    f"(HTTP {resp.status_code}). The automation was kept "
                    f"so the webhook is not left running unmanaged."
                )
        except Exception as err:
            logthis.error(
                f"Failed to disable Jamf webhook {automation['name']}: {err}"
            )
            return (
                f"Could not reach Jamf Pro to disable the webhook: {err}. "
                f"The automation was kept."
            )
        retire_script(automation.get("script", ""))
        return None

    def get_detail_fields(self, automation: Dict) -> List[Tuple[str, str]]:
        fields = [
            ("Automation name", automation.get("name", "")),
            ("Event", automation.get("event", "")),
            ("Script path", automation.get("script", "")),
            ("Description", automation.get("description", "")),
            ("Jamf Pro Server", automation.get("url", "")),
            ("Created by", automation.get("jawa_admin", "")),
        ]
        if automation.get("jamf_id"):
            fields.append(("Jamf ID", automation["jamf_id"]))
        return fields
