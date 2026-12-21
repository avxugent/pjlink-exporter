#!/usr/bin/env bash
# Smoke test: start the real exporter process against a stub PJLink device and
# check the endpoints and clean shutdown. Needs only the deps from
# requirements.txt -- no real projector.
#
#   scripts/smoke-test.sh            # uses `python` on PATH
#   PYTHON=.venv/bin/python scripts/smoke-test.sh
set -u

PYTHON="${PYTHON:-python}"
PORT="${PORT:-19878}"
STUB_PORT="${STUB_PORT:-19879}"
BASE="http://127.0.0.1:${PORT}"
cd "$(dirname "$0")/.."
LOG_DIR="$(mktemp -d)"
trap 'kill "${pid:-}" "${stub:-}" "${pid2:-}" "${pid3:-}" "${pid4:-}" 2>/dev/null; rm -rf "$LOG_DIR"' EXIT

fail=0
wait_up() { # wait_up <port>
    for _ in $(seq 1 30); do
        curl -s -m 1 -o /dev/null "http://127.0.0.1:$1/healthz" && return
        sleep 0.5
    done
}
check() { # check <description> <expected-http-code> <curl args...>
    local desc="$1" want="$2"
    shift 2
    local got
    got=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$@")
    if [ "$got" = "$want" ]; then
        echo "ok   $desc ($got)"
    else
        echo "FAIL $desc: expected $want, got $got"
        fail=1
    fi
}
contains() { # contains <description> <needle> <url>
    if curl -s -m 10 "$3" | grep -qF -- "$2"; then
        echo "ok   $1"
    else
        echo "FAIL $1: '$2' not found in $3"
        fail=1
    fi
}
absent() { # absent <description> <needle> <file>
    if grep -qF -- "$2" "$3"; then
        echo "FAIL $1: '$2' found in $3"
        fail=1
    else
        echo "ok   $1"
    fi
}

# Stub device: PJLink with password "s3cret", Class 2, one lamp.
"$PYTHON" - "$STUB_PORT" >"$LOG_DIR/stub.log" 2>&1 <<'PY' &
import hashlib, socketserver, sys
SEED = "0123abcd"
AUTH = hashlib.md5((SEED + "s3cret").encode()).hexdigest()
ANSWERS = {"%1CLSS": "2", "%1POWR": "1", "%1ERST": "000000", "%1LAMP": "1500 1",
           "%2FILT": "300", "%1NAME": "stub", "%1INF1": "EPSON", "%1INF2": "EB-X", "%1INFO": "1.0"}
class H(socketserver.BaseRequestHandler):
    def handle(self):
        s, buf, first = self.request, b"", True
        s.sendall(f"PJLINK 1 {SEED}\r".encode())
        while True:
            while b"\r" not in buf:
                chunk = s.recv(1024)
                if not chunk:
                    return
                buf += chunk
            line, buf = buf.split(b"\r", 1)
            line = line.decode()
            if first:
                if not line.startswith(AUTH):
                    s.sendall(b"PJLINK ERRA\r")
                    return
                line, first = line[len(AUTH):], False
            key = line.split(" ")[0]
            s.sendall(f"{key}={ANSWERS.get(key, 'ERR1')}\r".encode())
class S(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
S(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
stub=$!

# Open config (no auth/allowlists): the stub device lives on 127.0.0.1, which the
# shipped example config's allowed_hosts would (correctly) reject.
printf 'devices: []\n' >"$LOG_DIR/open.yaml"
"$PYTHON" -m pjlink_exporter -c "$LOG_DIR/open.yaml" --host 127.0.0.1 --port "$PORT" \
    --log-level DEBUG >"$LOG_DIR/exporter.log" 2>&1 &
pid=$!
wait_up "$PORT"

PROBE="$BASE/probe?host=127.0.0.1&port=${STUB_PORT}&name=stub&password=s3cret"
check    "healthz"                     200 "$BASE/healthz"
check    "index page"                  200 "$BASE/"
check    "unknown path"                404 "$BASE/nope"
check    "self-metrics"                200 "$BASE/metrics"
check    "probe without host/devices"  400 "$BASE/probe"
check    "probe with bad port"         400 "$BASE/probe?host=127.0.0.1&port=99999"
check    "probe against stub device"   200 "$PROBE"
contains "probe_success is 1"          'probe_success{device="stub",host="127.0.0.1"} 1.0' "$PROBE"
contains "power status exported"       'pjlink_power_status{device="stub",host="127.0.0.1"} 1.0' "$PROBE"
contains "lamp hours exported"         'pjlink_lamp_hours{device="stub",host="127.0.0.1",lamp="0"} 1500.0' "$PROBE"
contains "filter hours exported"       'pjlink_filter_hours{device="stub",host="127.0.0.1"} 300.0' "$PROBE"
contains "device info exported"        'manufacturer="EPSON"' "$PROBE"
contains "wrong password reports 0"    'probe_success{device="w",host="127.0.0.1"} 0.0' \
    "$BASE/probe?host=127.0.0.1&port=${STUB_PORT}&name=w&password=nope"
contains "dead device reports 0"       'probe_success{device="d",host="127.0.0.1"} 0.0' \
    "$BASE/probe?host=127.0.0.1&port=1&name=d&timeout=2"
contains "self-metrics count probes"   'pjlink_exporter_probe_requests_total{result="success"}' \
    "$BASE/metrics"
absent   "password not in access log"  's3cret' "$LOG_DIR/exporter.log"

# Access control, each on its own instance:
#   PORT+2: Basic auth via env vars      PORT+3: client allowlist excluding us
#   PORT+4: shipped example config (allowed_hosts = proj*.ugent.be, port 4352)
P2=$((PORT + 2)); P3=$((PORT + 3)); P4=$((PORT + 4))
PJLINK_AUTH_USERNAME=prom PJLINK_AUTH_PASSWORD=hunter2 \
    "$PYTHON" -m pjlink_exporter -c "$LOG_DIR/open.yaml" --host 127.0.0.1 --port "$P2" \
    >"$LOG_DIR/exporter2.log" 2>&1 &
pid2=$!
PJLINK_ALLOWED_CLIENTS=203.0.113.0/24 \
    "$PYTHON" -m pjlink_exporter -c "$LOG_DIR/open.yaml" --host 127.0.0.1 --port "$P3" \
    >"$LOG_DIR/exporter3.log" 2>&1 &
pid3=$!
"$PYTHON" -m pjlink_exporter -c config.example.yaml --host 127.0.0.1 --port "$P4" \
    >"$LOG_DIR/exporter4.log" 2>&1 &
pid4=$!
for p in "$P2" "$P3" "$P4"; do wait_up "$p"; done

A="http://127.0.0.1:${P2}"
check    "auth: no credentials"           401 "$A/metrics"
check    "auth: wrong password"           401 -u prom:nope "$A/metrics"
check    "auth: right password"           200 -u prom:hunter2 "$A/metrics"
check    "auth: probe needs credentials"  401 "$A/probe?host=127.0.0.1&port=${STUB_PORT}"
contains "auth: probe with credentials"   'probe_success{device="127.0.0.1",host="127.0.0.1"} 1.0' \
    "http://prom:hunter2@127.0.0.1:${P2}/probe?host=127.0.0.1&port=${STUB_PORT}&password=s3cret"
check    "auth: healthz stays open"       200 "$A/healthz"
check    "client outside allowed_clients" 403 "http://127.0.0.1:${P3}/metrics"
check    "probe from disallowed client"   403 "http://127.0.0.1:${P3}/probe?host=proj1.ugent.be"
check    "healthz open to any client"     200 "http://127.0.0.1:${P3}/healthz"
check    "example: host outside allowed"  403 "http://127.0.0.1:${P4}/probe?host=127.0.0.1&port=${STUB_PORT}"
check    "example: lookalike host"        403 "http://127.0.0.1:${P4}/probe?host=proj1.ugent.be.evil.com"
check    "example: port outside allowed"  403 "http://127.0.0.1:${P4}/probe?host=proj1.ugent.be&port=22"
contains "example: warns auth is off"     'HTTP auth NOT configured' "file://$LOG_DIR/exporter4.log"
kill -TERM "$pid2" "$pid3" "$pid4" 2>/dev/null; wait "$pid2" "$pid3" "$pid4" 2>/dev/null

# SIGTERM must stop the server promptly.
kill -TERM "$pid"
for _ in $(seq 1 10); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
done
if kill -0 "$pid" 2>/dev/null; then
    echo "FAIL SIGTERM: server still running after 5s"
    kill -9 "$pid"
    fail=1
else
    echo "ok   SIGTERM shuts down cleanly"
fi

[ "$fail" = 0 ] || { echo "--- exporter log"; cat "$LOG_DIR/exporter.log"; }
exit "$fail"
