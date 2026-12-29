# ScarpShield - Official monitoring tool for CounterScarp.io
# https://counterscarp.io

import asyncio
import copy
import json
import os
import queue
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request, Response, redirect, session, url_for
import bcrypt

from ..config import (
    DEFAULT_CONFIG,
    add_contract,
    configure_alert,
    get_enabled_alerts,
    get_rpc_url,
    load_config,
    remove_contract,
    save_config,
)
from ..alerts.dispatcher import AlertDispatcher

# ── Global state ─────────────────────────────────

monitor_thread = None
stop_event = threading.Event()
monitor_lock = threading.Lock()

sse_queues = []
sse_lock = threading.Lock()
event_logs = deque(maxlen=1000)


# ── Alert interception ───────────────────────────

class GUIAlertDispatcher(AlertDispatcher):
    """GUI-specific dispatcher subclass."""

    async def dispatch(self, message: str, metadata=None):
        await super().dispatch(message, metadata)


def _push_alert_event(message: str, metadata=None):
    """Push an alert to all connected SSE clients and the in-memory log."""
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "message": message,
        "metadata": metadata or {},
    }
    event_logs.append(event)

    dead = []
    with sse_lock:
        targets = list(sse_queues)
    for q in targets:
        try:
            q.put_nowait(event)
        except queue.Full:
            dead.append(q)

    if dead:
        with sse_lock:
            for q in dead:
                try:
                    sse_queues.remove(q)
                except ValueError:
                    pass


# ── Background monitor runner ────────────────────

def run_monitor_background(stop_evt: threading.Event):
    """Stoppable monitor loop that feeds the GUI event stream."""
    from ..monitor import run_monitor

    def on_event(message):
        _push_alert_event(message)

    run_monitor(
        stop_event=stop_evt,
        dispatcher_class=GUIAlertDispatcher,
        on_event=on_event,
    )


# ── Authentication ───────────────────────────────

def setup_auth(app: Flask, password: str):
    """Configure session-based authentication for the Flask app."""
    if not app.secret_key:
        app.secret_key = os.environ.get("SCARPSHIELD_GUI_SECRET") or os.urandom(32).hex()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(os.environ.get("SCARPSHIELD_GUI_COOKIE_SECURE")),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )

    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
    allowed_endpoints = {"login", "login_post", "logout", "static"}

    @app.before_request
    def require_auth():
        if request.endpoint in allowed_endpoints:
            return None
        if request.endpoint is None:
            return None
        if not session.get("authenticated"):
            return redirect(url_for("login"))

    @app.route("/login", methods=["GET"])
    def login():
        if session.get("authenticated"):
            return redirect(url_for("dashboard"))
        return render_template("login.html")

    @app.route("/login", methods=["POST"])
    def login_post():
        submitted = request.form.get("password", "")
        if bcrypt.checkpw(submitted.encode("utf-8"), password_hash):
            session["authenticated"] = True
            session.permanent = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(url_for("dashboard"))
        return render_template("login.html", error="Invalid password."), 401

    @app.route("/logout", methods=["GET"])
    def logout():
        session.clear()
        return redirect(url_for("login"))


def _same_origin(request_origin: str, expected_base: str) -> bool:
    """Check whether a header origin/referer matches expected host+scheme."""
    try:
        parsed_req = urlparse(request_origin)
        parsed_exp = urlparse(expected_base)
        return (
            parsed_req.scheme.lower() == parsed_exp.scheme.lower()
            and parsed_req.netloc.lower() == parsed_exp.netloc.lower()
        )
    except Exception:
        return False


def _validate_csrf_request() -> tuple[bool, str]:
    """Validate same-origin + CSRF token for mutating API routes."""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return True, ""
    if not request.path.startswith("/api/"):
        return True, ""

    origin = request.headers.get("Origin")
    referer = request.headers.get("Referer")
    expected = request.host_url.rstrip("/")
    if origin:
        if not _same_origin(origin, expected):
            return False, "Blocked cross-origin request."
    elif referer:
        if not _same_origin(referer, expected):
            return False, "Blocked cross-site referer."
    else:
        return False, "Missing origin verification headers."

    # If auth is enabled, enforce CSRF token on mutating API calls.
    if session.get("authenticated"):
        expected_token = session.get("csrf_token", "")
        provided = request.headers.get("X-CSRF-Token", "")
        if not expected_token or not secrets.compare_digest(provided, expected_token):
            return False, "Missing or invalid CSRF token."

    return True, ""


_ALLOWED_CONFIG_KEYS = {
    "project",
    "tool",
    "version",
    "contracts",
    "rpc_endpoints",
    "poll_interval_seconds",
    "alerts",
    "filters",
}
_MASKED_SECRET = "********"
_SECRET_KEYS = {"smtp_password", "webhook_url", "bot_token"}
ETH_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")


def _preserve_secret(existing_value, incoming_value):
    """Keep existing secret when UI sends a masked placeholder."""
    if isinstance(incoming_value, str) and incoming_value == _MASKED_SECRET:
        return existing_value
    return incoming_value


def _mask_secrets(alerts: dict) -> dict:
    """Copy the alert settings with every stored secret replaced by the placeholder."""
    masked = copy.deepcopy(alerts)
    for channel in masked.values():
        settings = channel.get("settings", {})
        for key in _SECRET_KEYS & settings.keys():
            if settings[key]:
                settings[key] = _MASKED_SECRET
    return masked


def _check_smtp_password(settings: dict, stored: dict) -> None:
    """Don't send the stored password to a mail server it wasn't entered for."""
    if (
        settings.get("smtp_password") == _MASKED_SECRET
        and settings.get("smtp_host") != stored.get("smtp_host")
    ):
        raise ValueError("Enter the SMTP password again to change the mail server")


def _restore_masked_secrets(incoming: dict, existing: dict) -> None:
    """Put stored secrets back where the dashboard returned its placeholder."""
    for name, channel in (incoming.get("alerts") or {}).items():
        settings = channel.get("settings") if isinstance(channel, dict) else None
        if not isinstance(settings, dict):
            continue
        stored = existing["alerts"].get(name, {}).get("settings", {})
        _check_smtp_password(settings, stored)
        for key in _SECRET_KEYS & settings.keys():
            settings[key] = _preserve_secret(stored.get(key, ""), settings[key])


def _validate_config_payload(payload: dict):
    """Validate config payload shape and bounds."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid config data")

    unknown = set(payload.keys()) - _ALLOWED_CONFIG_KEYS - {"_full_replace"}
    if unknown:
        raise ValueError(f"Unsupported config key(s): {', '.join(sorted(unknown))}")

    if "poll_interval_seconds" in payload:
        interval = payload["poll_interval_seconds"]
        if not isinstance(interval, int) or interval < 1 or interval > 3600:
            raise ValueError("poll_interval_seconds must be an integer between 1 and 3600")

    if "contracts" in payload and not isinstance(payload["contracts"], list):
        raise ValueError("contracts must be a list")
    if "rpc_endpoints" in payload and not isinstance(payload["rpc_endpoints"], dict):
        raise ValueError("rpc_endpoints must be an object")
    if "filters" in payload and not isinstance(payload["filters"], dict):
        raise ValueError("filters must be an object")
    if "alerts" in payload and not isinstance(payload["alerts"], dict):
        raise ValueError("alerts must be an object")


def _extract_eth_addresses(node, out: set[str]):
    """Recursively extract EVM addresses from nested JSON-like data."""
    if isinstance(node, dict):
        for value in node.values():
            _extract_eth_addresses(value, out)
    elif isinstance(node, list):
        for item in node:
            _extract_eth_addresses(item, out)
    elif isinstance(node, str):
        for match in ETH_ADDRESS_RE.findall(node):
            out.add(match)


# ── Route registration ───────────────────────────

def register_routes(app: Flask):
    @app.context_processor
    def inject_csrf_token():
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return {"csrf_token": token}

    @app.before_request
    def protect_mutating_routes():
        ok, reason = _validate_csrf_request()
        if ok:
            return None
        if request.path.startswith("/api/"):
            return jsonify({"error": reason}), 403
        return Response(reason, status=403)

    # ── Page routes ──────────────────────────────

    @app.route("/")
    def dashboard():
        return render_template("dashboard.html")

    @app.route("/contracts")
    def contracts_page():
        return render_template("contracts.html")

    @app.route("/alerts")
    def alerts_page():
        return render_template("alerts.html")

    @app.route("/settings")
    def settings_page():
        return render_template("settings.html")

    @app.route("/logs")
    def logs_page():
        return render_template("logs.html")

    # ── Contract API ─────────────────────────────

    @app.route("/api/contracts", methods=["GET"])
    def api_contracts_list():
        config = load_config()
        return jsonify(config.get("contracts", []))

    @app.route("/api/contracts", methods=["POST"])
    def api_contracts_add():
        data = request.get_json(silent=True) or {}
        address = data.get("address")
        if not address:
            return jsonify({"error": "'address' is required"}), 400

        label = data.get("label", "")
        chain = data.get("chain", "ethereum")
        default_events = ["Transfer", "OwnershipTransferred", "Approval"]
        events = data.get("events", default_events)

        config = load_config()
        try:
            config = add_contract(config, address, label, chain)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # Override default events if provided
        for c in config.get("contracts", []):
            if c["address"].lower() == address.lower():
                c["events"] = events
                break

        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/contracts/<address>", methods=["DELETE"])
    def api_contracts_remove(address):
        config = load_config()
        config = remove_contract(config, address)
        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/import/counterscarp", methods=["POST"])
    def api_import_counterscarp():
        data = request.get_json(silent=True)
        if data is None:
            return jsonify({"error": "JSON payload required"}), 400

        addresses = set()
        _extract_eth_addresses(data, addresses)
        if not addresses:
            return jsonify({"error": "No EVM contract addresses found in payload"}), 400

        chain = str((data or {}).get("chain", "ethereum")).lower()
        config = load_config()
        imported = 0
        skipped = 0
        for address in sorted(addresses):
            try:
                before = len(config.get("contracts", []))
                config = add_contract(
                    config,
                    address=address,
                    label=f"Counterscarp:{address[:10]}",
                    chain=chain,
                )
                after = len(config.get("contracts", []))
                if after > before:
                    imported += 1
                else:
                    skipped += 1
            except ValueError:
                skipped += 1

        save_config(config)
        return jsonify(
            {
                "success": True,
                "imported": imported,
                "skipped": skipped,
                "total_detected": len(addresses),
                "chain": chain,
            }
        )

    # ── Status & Monitor API ─────────────────────

    @app.route("/api/status", methods=["GET"])
    def api_status():
        config = load_config()
        contracts = config.get("contracts", [])
        enabled = get_enabled_alerts(config)

        with monitor_lock:
            running = monitor_thread is not None and monitor_thread.is_alive()

        return jsonify({
            "running": running,
            "contract_count": len(contracts),
            "enabled_alerts": enabled,
            "poll_interval": config.get("poll_interval_seconds", 15),
            "chains": list({c.get("chain", "ethereum") for c in contracts}),
            "event_log_count": len(event_logs),
        })

    @app.route("/api/monitor/start", methods=["POST"])
    def api_monitor_start():
        global monitor_thread, stop_event
        with monitor_lock:
            if monitor_thread is not None and monitor_thread.is_alive():
                return jsonify({"error": "Monitor is already running"}), 409
            stop_event = threading.Event()
            monitor_thread = threading.Thread(
                target=run_monitor_background,
                args=(stop_event,),
                daemon=True,
            )
            monitor_thread.start()
        return jsonify({"success": True, "status": "started"})

    @app.route("/api/monitor/stop", methods=["POST"])
    def api_monitor_stop():
        global monitor_thread, stop_event
        with monitor_lock:
            if monitor_thread is None or not monitor_thread.is_alive():
                return jsonify({"error": "Monitor is not running"}), 409
            stop_event.set()
            monitor_thread.join(timeout=5)
            monitor_thread = None
        return jsonify({"success": True, "status": "stopped"})

    # ── Alert channel API ────────────────────────

    @app.route("/api/alerts", methods=["GET"])
    def api_alerts():
        config = load_config()
        alerts_cfg = _mask_secrets(config.get("alerts", {}))
        result = {}
        for name, channel in alerts_cfg.items():
            result[name] = {
                "enabled": channel.get("enabled", False),
                "settings": channel.get("settings", {}),
            }
        return jsonify(result)

    @app.route("/api/alerts/<channel>/enable", methods=["POST"])
    def api_alert_enable(channel):
        config = load_config()
        try:
            config = configure_alert(config, channel, enabled=True)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True, "channel": channel, "enabled": True})

    @app.route("/api/alerts/<channel>/disable", methods=["POST"])
    def api_alert_disable(channel):
        config = load_config()
        try:
            config = configure_alert(config, channel, enabled=False)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True, "channel": channel, "enabled": False})

    @app.route("/api/alerts/test", methods=["POST"])
    def api_alerts_test():
        config = load_config()
        dispatcher = AlertDispatcher(config)
        if not dispatcher.backends:
            return jsonify({"error": "No alert backends are enabled"}), 400

        from ..alerts.base import format_alert
        msg = format_alert(
            event_type="TEST",
            contract="0x000...TEST",
            details="This is a test alert from ScarpShield GUI.",
            chain="test",
        )

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(dispatcher.dispatch(msg))
        finally:
            loop.close()

        return jsonify({"success": True, "message": "Test alert dispatched"})

    # ── Setup API ────────────────────────────────

    @app.route("/api/setup/email", methods=["POST"])
    def api_setup_email():
        data = request.get_json(silent=True) or {}
        config = load_config()
        existing = (
            config.get("alerts", {})
            .get("email", {})
            .get("settings", {})
        )
        try:
            _check_smtp_password(data, existing)
            config = configure_alert(
                config, "email", enabled=True,
                smtp_host=data.get("smtp_host", ""),
                smtp_port=data.get("smtp_port", 587),
                smtp_user=data.get("smtp_user", ""),
                smtp_password=_preserve_secret(existing.get("smtp_password", ""), data.get("smtp_password", "")),
                from_address=data.get("from_address", data.get("smtp_user", "")),
                to_addresses=data.get("to_addresses", []),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/setup/discord", methods=["POST"])
    def api_setup_discord():
        data = request.get_json(silent=True) or {}
        config = load_config()
        existing = (
            config.get("alerts", {})
            .get("discord", {})
            .get("settings", {})
        )
        try:
            config = configure_alert(
                config, "discord", enabled=True,
                webhook_url=_preserve_secret(existing.get("webhook_url", ""), data.get("webhook_url", "")),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/setup/slack", methods=["POST"])
    def api_setup_slack():
        data = request.get_json(silent=True) or {}
        config = load_config()
        existing = (
            config.get("alerts", {})
            .get("slack", {})
            .get("settings", {})
        )
        try:
            config = configure_alert(
                config, "slack", enabled=True,
                webhook_url=_preserve_secret(existing.get("webhook_url", ""), data.get("webhook_url", "")),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/setup/telegram", methods=["POST"])
    def api_setup_telegram():
        data = request.get_json(silent=True) or {}
        config = load_config()
        existing = (
            config.get("alerts", {})
            .get("telegram", {})
            .get("settings", {})
        )
        try:
            config = configure_alert(
                config, "telegram", enabled=True,
                bot_token=_preserve_secret(existing.get("bot_token", ""), data.get("bot_token", "")),
                chat_id=data.get("chat_id", ""),
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        save_config(config)
        return jsonify({"success": True})

    # ── Config API ───────────────────────────────

    @app.route("/api/config", methods=["GET"])
    def api_config_get():
        config = load_config()
        config["alerts"] = _mask_secrets(config.get("alerts", {}))
        return jsonify(config)

    @app.route("/api/config", methods=["POST"])
    def api_config_update():
        data = request.get_json(silent=True) or {}
        try:
            _validate_config_payload(data)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        # Full replacement for raw config editor
        if data.get("_full_replace") or "contracts" in data:
            replacement = dict(data)
            replacement.pop("_full_replace", None)
            try:
                _restore_masked_secrets(replacement, load_config())
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            save_config(replacement)
            return jsonify({"success": True})

        config = load_config()
        if "filters" in data:
            config.setdefault("filters", {}).update(data["filters"])
        if "poll_interval_seconds" in data:
            config["poll_interval_seconds"] = data["poll_interval_seconds"]
        if "rpc_endpoints" in data:
            config["rpc_endpoints"] = data["rpc_endpoints"]
        save_config(config)
        return jsonify({"success": True})

    @app.route("/api/config/init", methods=["POST"])
    def api_config_init():
        save_config(copy.deepcopy(DEFAULT_CONFIG))
        return jsonify(
            {"success": True, "message": "Config reset to defaults"}
        )

    # ── SSE event stream ─────────────────────────

    @app.route("/api/events/stream")
    def api_events_stream():
        def generate():
            q = queue.Queue(maxsize=100)
            with sse_lock:
                sse_queues.append(q)
            try:
                while True:
                    try:
                        event = q.get(timeout=30)
                        yield f"data: {json.dumps(event)}\n\n"
                    except queue.Empty:
                        yield f"data: {json.dumps({'type': 'ping'})}\n\n"
            except GeneratorExit:
                pass
            finally:
                with sse_lock:
                    try:
                        sse_queues.remove(q)
                    except ValueError:
                        pass

        return Response(generate(), mimetype="text/event-stream")

    # ── Log history API ──────────────────────────

    @app.route("/api/logs", methods=["GET"])
    def api_logs():
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 50, type=int)
        search = request.args.get("search", "").lower()

        if page < 1:
            page = 1
        if per_page < 1:
            per_page = 1
        if per_page > 200:
            per_page = 200

        logs_list = list(event_logs)

        if search:
            logs_list = [
                log for log in logs_list
                if search in log.get("message", "").lower()
            ]

        total = len(logs_list)
        start = (page - 1) * per_page
        end = start + per_page
        paginated = logs_list[start:end]

        return jsonify({
            "logs": paginated,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": (total + per_page - 1) // per_page,
        })

    # ── Error handlers ───────────────────────────

    @app.errorhandler(404)
    def handle_404(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found"}), 404
        return render_template("dashboard.html")

    @app.errorhandler(500)
    def handle_500(e):
        return jsonify({"error": "Internal server error"}), 500
