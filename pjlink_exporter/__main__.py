"""
Entry point for the PJLink Prometheus Exporter.

Usage::

    python -m pjlink_exporter [-c config.yaml] [--port 9878] [--host 0.0.0.0]

Or via the installed console script::

    pjlink-exporter [-c config.yaml]

Endpoints
---------

``GET /metrics``
    Application self-metrics (process info, Python runtime, request counters).
    Intended for Prometheus to scrape the exporter process itself.

``GET /probe``
    Probe one or more PJLink devices and return their metrics.

    **Config-file mode** — scrapes all devices listed in the configuration file:

        GET /probe

    **URL-parameter mode** — probes a single device specified via query
    parameters; no config-file entry is required for that device:

        GET /probe?host=192.168.1.10&name=room-101

    Available query parameters:

        host        (required) Hostname or IP address of the device.
        name        Label used in Prometheus metrics. Defaults to the value of host.
        port        PJLink TCP port. Default: 4352.
        timeout     Request timeout in seconds. Default: 10.0.
        password    PJLink password. Fallback only — OpenBao is tried first
                    (see bao.py); this and the config file's per-device
                    ``password`` are what's used if that lookup misses.

``GET /healthz``
    Liveness check; always returns ``200 OK``.
"""

from __future__ import annotations

import argparse
import html
import logging
import math
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

import yaml
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

from . import bao
from .collector import PJLinkCollector

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Application-level metrics (self-monitoring)
# ---------------------------------------------------------------------------

_PROBE_REQUESTS_TOTAL = Counter(
    "pjlink_exporter_probe_requests_total",
    "Total number of /probe requests received.",
    ["result"],  # labels: "success" | "error"
)

_PROBE_DURATION_SECONDS = Histogram(
    "pjlink_exporter_probe_duration_seconds",
    "End-to-end duration of a /probe request in seconds.",
)

# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG: dict[str, Any] = {
    "listen_host": "0.0.0.0",
    "listen_port": 9878,
    "log_level": "INFO",
    "devices": [],
}

_DEVICE_DEFAULTS: dict[str, Any] = {
    "port": 4352,
    "timeout": 10.0,
    "password": None,
}


def load_config(path: str) -> dict[str, Any]:
    """
    Load and validate the YAML configuration file.

    The ``devices`` list is optional; the exporter can run without any
    pre-configured devices when all targets are supplied via URL parameters.
    Missing top-level keys fall back to :data:`_DEFAULT_CONFIG`.
    """
    cfg = dict(_DEFAULT_CONFIG)

    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    cfg.update(data)

    for i, dev in enumerate(cfg["devices"]):
        if "name" not in dev:
            raise ValueError(f"Device #{i} is missing the required 'name' field.")
        if "host" not in dev:
            raise ValueError(f"Device '{dev.get('name', i)}' is missing the required 'host' field.")
        for key, default in _DEVICE_DEFAULTS.items():
            dev.setdefault(key, default)

    return cfg


def _device_from_query_params(query_params: dict[str, list[str]]) -> dict[str, Any]:
    """
    Build a device configuration dict from URL query parameters.

    :raises ValueError: If a parameter value cannot be converted to its expected type.
    """
    host = query_params["host"][0]
    if not host:
        raise ValueError("host must not be empty")
    port = int(query_params.get("port", [_DEVICE_DEFAULTS["port"]])[0])
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range: {port}")
    timeout = float(query_params.get("timeout", [_DEVICE_DEFAULTS["timeout"]])[0])
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"timeout must be a positive number: {timeout}")
    return {
        "host": host,
        "name": query_params.get("name", [host])[0],
        "port": port,
        "timeout": timeout,
        "password": query_params.get("password", [_DEVICE_DEFAULTS["password"]])[0],
    }


def _redact_query(path: str) -> str:
    """Return the request path with any ``password`` query value masked, for logging."""
    parsed = urlparse(path)
    if not parsed.query:
        return path
    pairs = [
        (k, "***" if k == "password" else v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
    ]
    return parsed._replace(query=urlencode(pairs, safe="*")).geturl()


def _resolve_passwords(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Return *devices* with each entry's password resolved: OpenBao first (keyed
    by hostname), falling back to whatever was already set from the config
    file or URL parameter. Devices are copied rather than mutated in place so
    a config-file device list can be resolved fresh on every scrape.
    """
    resolved = []
    for dev in devices:
        dev = dict(dev)
        bao_password = bao.get_password(dev["host"])
        if bao_password:
            dev["password"] = bao_password
            source = "openbao"
        else:
            source = "config/url-param" if dev.get("password") else "none"
        logger.debug(
            "Resolved credentials for %s (%s): source=%s", dev["name"], dev["host"], source
        )
        resolved.append(dev)
    return resolved


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

def _make_handler(cfg: dict[str, Any]) -> type[BaseHTTPRequestHandler]:
    """Return a :class:`BaseHTTPRequestHandler` subclass closed over *cfg*."""

    class Handler(BaseHTTPRequestHandler):

        def do_GET(self) -> None:
            parsed = urlparse(self.path)

            if parsed.path == "/":
                self._handle_index()
            elif parsed.path == "/probe":
                self._handle_probe(parse_qs(parsed.query))
            elif parsed.path == "/metrics":
                self._handle_metrics()
            elif parsed.path == "/healthz":
                self._handle_healthz()
            else:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Not Found")

        def _handle_index(self) -> None:
            """Render a minimal HTML landing page with application info."""
            num_devices = len(cfg["devices"])
            device_rows = "".join(
                f"<tr><td>{html.escape(str(dev['name']))}</td>"
                f"<td>{html.escape(str(dev['host']))}</td>"
                f"<td>{html.escape(str(dev['port']))}</td></tr>"
                for dev in cfg["devices"]
            )
            device_section = (
                f"""
                <h2>Pre-configured devices ({num_devices})</h2>
                <table>
                  <thead><tr><th>Name</th><th>Host</th><th>Port</th></tr></thead>
                  <tbody>{device_rows}</tbody>
                </table>"""
                if num_devices
                else """
                <h2>Pre-configured devices</h2>
                <p>No devices configured. Supply a <code>host</code> query
                parameter to <a href="/probe">/probe</a> to target a device
                at scrape time.</p>"""
            )

            body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>pjlink-exporter</title>
  <style>
    body {{ font-family: sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; color: #222; }}
    h1 {{ font-size: 1.4rem; margin-bottom: 0.25rem; }}
    h2 {{ font-size: 1rem; margin-top: 2rem; margin-bottom: 0.5rem; color: #555; text-transform: uppercase; letter-spacing: .05em; }}
    p  {{ margin: 0.4rem 0; }}
    a  {{ color: #0066cc; }}
    table {{ border-collapse: collapse; width: 100%; font-size: 0.9rem; }}
    th, td {{ text-align: left; padding: 0.35rem 0.6rem; border: 1px solid #ddd; }}
    th {{ background: #f5f5f5; }}
    .endpoints td:first-child {{ font-family: monospace; white-space: nowrap; }}
    code {{ background: #f0f0f0; padding: 0.1em 0.3em; border-radius: 3px; font-size: 0.9em; }}
  </style>
</head>
<body>
  <h1>pjlink-exporter</h1>
  <p>Prometheus exporter for <a href="https://pjlink.jbmia.or.jp/" target="_blank">PJLink</a>
     projectors and displays (Epson and other PJLink-capable brands).</p>

  <h2>Endpoints</h2>
  <table class="endpoints">
    <thead><tr><th>Path</th><th>Description</th></tr></thead>
    <tbody>
      <tr><td><a href="/probe">/probe</a></td>
          <td>Probe PJLink device(s) and return their metrics.
              Accepts optional <code>host</code>, <code>name</code>,
              <code>port</code>, <code>timeout</code>, <code>password</code>
              query parameters.</td></tr>
      <tr><td><a href="/metrics">/metrics</a></td>
          <td>Exporter self-metrics (process info, probe request counters,
              probe duration histogram).</td></tr>
      <tr><td><a href="/healthz">/healthz</a></td>
          <td>Liveness check — always returns <code>200 OK</code>.</td></tr>
    </tbody>
  </table>
  {device_section}
</body>
</html>"""

            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _handle_probe(self, query_params: dict[str, list[str]]) -> None:
            """Probe one or more PJLink devices and return their metrics."""
            start = time.monotonic()

            # URL-parameter mode: at least `host` must be present.
            if "host" in query_params:
                try:
                    devices = [_device_from_query_params(query_params)]
                except ValueError as exc:
                    _PROBE_REQUESTS_TOTAL.labels(result="error").inc()
                    self.send_error(400, f"Invalid query parameter: {exc}")
                    return
                logger.debug(
                    "Probing device from URL parameters: %s (%s:%d)",
                    devices[0]["name"], devices[0]["host"], devices[0]["port"],
                )
            else:
                # Config-file mode: use the static device list from the config.
                if not cfg["devices"]:
                    _PROBE_REQUESTS_TOTAL.labels(result="error").inc()
                    self.send_error(
                        400,
                        "No devices configured. Either add devices to the config file "
                        "or supply a 'host' query parameter.",
                    )
                    return
                devices = cfg["devices"]
                logger.debug("Probing %d device(s) from config", len(devices))

            devices = _resolve_passwords(devices)

            registry = CollectorRegistry(auto_describe=True)
            registry.register(PJLinkCollector(devices))

            try:
                output = generate_latest(registry)
            except Exception as exc:
                logger.error("Failed to generate probe metrics: %s", exc)
                _PROBE_REQUESTS_TOTAL.labels(result="error").inc()
                self.send_error(500, "Internal server error")
                return

            _PROBE_DURATION_SECONDS.observe(time.monotonic() - start)
            _PROBE_REQUESTS_TOTAL.labels(result="success").inc()

            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(output)

        def _handle_metrics(self) -> None:
            """Serve the exporter's own application metrics from the default registry."""
            output = generate_latest(REGISTRY)
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(output)

        def _handle_healthz(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, fmt: str, *args: Any) -> None:  # type: ignore[override]
            # The request line can carry ?password=...; never log it verbatim.
            if args and isinstance(args[0], str) and args[0] == self.requestline:
                args = (self.requestline.replace(self.path, _redact_query(self.path)), *args[1:])
            logger.debug(
                "%s - %s",
                self.address_string(),
                fmt % args,
            )

    return Handler


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pjlink-exporter",
        description="Prometheus exporter for PJLink projectors and displays.",
    )
    parser.add_argument(
        "-c", "--config",
        default=os.environ.get("PJLINK_CONFIG", "config.yaml"),
        metavar="FILE",
        help="Path to the YAML configuration file (default: config.yaml, "
             "env: PJLINK_CONFIG).",
    )
    parser.add_argument(
        "--host",
        default=None,
        metavar="HOST",
        help="Override the HTTP listen host from the config file.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="Override the HTTP listen port from the config file.",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        metavar="LEVEL",
        help="Override the log level from the config file.",
    )
    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    # --- Load configuration ---
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        print(
            f"ERROR: Configuration file not found: {args.config}\n"
            "Copy config.example.yaml to config.yaml and edit it.",
            file=sys.stderr,
        )
        sys.exit(1)
    except (ValueError, yaml.YAMLError) as exc:
        print(f"ERROR: Invalid configuration: {exc}", file=sys.stderr)
        sys.exit(1)

    # CLI overrides
    if args.host is not None:
        cfg["listen_host"] = args.host
    if args.port is not None:
        cfg["listen_port"] = args.port
    if args.log_level is not None:
        cfg["log_level"] = args.log_level

    # --- Logging ---
    logging.basicConfig(
        level=getattr(logging, cfg["log_level"].upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stderr,
    )

    if cfg["devices"]:
        logger.info(
            "Starting pjlink-exporter on %s:%d — %d device(s) pre-configured",
            cfg["listen_host"], cfg["listen_port"], len(cfg["devices"]),
        )
        for dev in cfg["devices"]:
            logger.info(
                "  Device: %s  host=%s:%d",
                dev["name"], dev["host"], dev["port"],
            )
    else:
        logger.info(
            "Starting pjlink-exporter on %s:%d — no pre-configured devices; "
            "targets must be supplied via URL parameters",
            cfg["listen_host"], cfg["listen_port"],
        )

    logger.info(
        "Listening on http://%s:%d  probe=>/probe  self-metrics=>/metrics",
        cfg["listen_host"], cfg["listen_port"],
    )

    # --- HTTP server ---
    httpd = ThreadingHTTPServer(
        (cfg["listen_host"], cfg["listen_port"]),
        _make_handler(cfg),
    )

    # --- Graceful shutdown ---
    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d, shutting down…", signum)
        # shutdown() blocks until serve_forever() returns; calling it directly
        # here would deadlock since the handler runs on the serve_forever thread.
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    httpd.serve_forever()
    logger.info("pjlink-exporter stopped.")


if __name__ == "__main__":
    main()
