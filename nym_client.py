#!/usr/bin/env python3
"""nym_client.py - Nym settings, the local client, and one exit check.

    python3 nym_client.py --selftest

state/nym.json stores the choices. A binary counts as detected only when
`build-info --output=json` exits 0 and reports nym-socks5-client's build_version.
That check does not mark the mixnet connected.
Planned init and run arguments include a flag only when that binary's --help prints it.
`start` runs init only when the client directory is absent, then `run`, and tracks that child.
`exit_check` sends one hostname HTTPS request through that child: SOCKS5 CONNECT
with the domain address type, then one TLS GET. A pass requires the SOCKS reply
and an HTTP response. It does not mark the mixnet connected or count a proxied attempt.
A proxied Chrome command line is recorded only when that line is visible.
Seeing socks5 or host-resolver-rules there does not change DNS protection:
the shown value stays unconfirmed.
"""
import argparse
import json
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import persona
import nym_route

CLIENT_ID = "anti-persona"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 10780  # stored for a later --port override; not the client's own default
# Nym exit policy v1.13.0 (12 Nov 2026) has "ExitPolicy accept *:443".
EXIT_CHECK_HOST = "example.com"
EXIT_CHECK_PORT = 443
SETTINGS_NAME = "nym.json"
FIELDS = ("enabled", "require_nym", "binary_path", "provider", "host", "port", "client_id")
# GitHub release whose docs were reviewed. build-info reports a semver, not this tag.
TARGET_RELEASE = "nym-binaries-v2026.23-jakarta"
BINARY_NAME = "nym-socks5-client"
# Flags we may pass. Each one is used only when that binary's own --help prints it.
# --use-anonymous-replies is named in docs prose, so it stays off unless help shows it.
# Key and env-file flags are not candidates: the docs say to pass secrets by environment, and we have no env file.
INIT_CANDIDATES = (
    ("--id", "client_id"),
    ("--provider", "provider"),
    ("--no-banner", None),
    ("--use-anonymous-replies", None),
)
RUN_CANDIDATES = (
    ("--id", "client_id"),
    ("--host", "host"),
    ("--port", "port"),
    ("--no-banner", None),
    ("--use-anonymous-replies", None),
)
FLAG_TOKEN = re.compile(r"--[A-Za-z0-9][A-Za-z0-9-]*")
NYM_ACTIONS = frozenset(("nym-save", "nym-start", "nym-stop"))
_CLIENT = {"proc": None, "exit": None}


def default_settings():
    return {
        "enabled": False,
        "require_nym": False,
        "binary_path": "",
        "provider": "",
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "client_id": CLIENT_ID,
    }


def settings_path(state):
    """Directory that holds nym.json. None means the app's own state folder."""
    root = Path(state) if state is not None else persona.DATA / "state"
    return root / SETTINGS_NAME


def _bool(value, name):
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _host(value):
    if value != DEFAULT_HOST:
        raise ValueError(f"host must be {DEFAULT_HOST}")
    return value


def _port(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    return value


def normalize(raw):
    """Known fields only. Raises ValueError and leaves any file untouched."""
    if not isinstance(raw, dict):
        raise ValueError("nym.json must be an object")
    out = default_settings()
    if "enabled" in raw:
        out["enabled"] = _bool(raw["enabled"], "enabled")
    if "require_nym" in raw:
        out["require_nym"] = _bool(raw["require_nym"], "require_nym")
    if "binary_path" in raw:
        if not isinstance(raw["binary_path"], str):
            raise ValueError("binary_path must be a string")
        out["binary_path"] = raw["binary_path"]
    if "provider" in raw:
        if not isinstance(raw["provider"], str):
            raise ValueError("provider must be a string")
        out["provider"] = raw["provider"].strip()
    if "host" in raw:
        out["host"] = _host(raw["host"])
    if "port" in raw:
        out["port"] = _port(raw["port"])
    if "client_id" in raw and raw["client_id"] != CLIENT_ID:
        raise ValueError(f"client_id must be {CLIENT_ID}")
    return out


def load_settings(state=None):
    """Missing file yields defaults. A present file is validated."""
    path = settings_path(state)
    if not path.exists():
        return default_settings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read {path.name}: {e}") from e
    return normalize(raw)


def save_settings(state=None, **kw):
    """Validate, then write. A rejected value does not change the file."""
    unknown = set(kw) - set(FIELDS)
    if unknown:
        raise ValueError(f"unknown setting {sorted(unknown)[0]}")
    path = settings_path(state)
    current = load_settings(state) if path.exists() else default_settings()
    clean = normalize({**current, **kw})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return clean


def build_info_argv(exe):
    """Documented build-info invocation. A .py path is the selftest stub."""
    path = Path(exe)
    if path.suffix.lower() == ".py":
        return [sys.executable, str(path), "build-info", "--output=json"]
    return [str(path), "build-info", "--output=json"]


def parse_build_info(text):
    """The socks5 usage page says --output=json prints one JSON object."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start:end + 1])
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def detect_binary(path):
    """True only after build-info --output=json exits 0 with a build_version.

    A path that exists, or any other state, is not detection. Failure leaves
    process, listener, mixnet, and exit check untouched; the caller keeps those.
    """
    found = {"detected": False, "build_version": None, "binary_name": None, "error": None}
    if not isinstance(path, str) or not path.strip():
        found["error"] = "binary path is empty"
        return found
    exe = Path(path)
    if not exe.is_file():
        found["error"] = "binary path is missing"
        return found
    try:
        proc = subprocess.run(
            build_info_argv(exe),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        found["error"] = str(e)[:300]
        return found
    if proc.returncode != 0:
        found["error"] = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
        return found
    info = parse_build_info(proc.stdout)
    version = info.get("build_version") if info else None
    name = info.get("binary_name") if info else None
    if name != BINARY_NAME or not isinstance(version, str) or not version.strip():
        found["error"] = "build-info did not report nym-socks5-client's build_version"
        return found
    found["detected"] = True
    found["build_version"] = version.strip()
    found["binary_name"] = name
    return found


def help_argv(exe, command):
    """`init --help` or `run --help`. A .py path is the selftest stub."""
    if command not in ("init", "run"):
        raise ValueError(f"unknown command {command}")
    path = Path(exe)
    if path.suffix.lower() == ".py":
        return [sys.executable, str(path), command, "--help"]
    return [str(path), command, "--help"]


def read_help(exe, command):
    """Help text from a successful --help. Failure yields empty text, so no flags are allowed."""
    try:
        proc = subprocess.run(
            help_argv(exe, command),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def flags_in_help(help_text):
    """Exact --flag tokens printed by help. A longer token is not a shorter flag."""
    return set(FLAG_TOKEN.findall(help_text or ""))


def planned_command(exe, command, help_text, settings):
    """argv for init or run, limited to flags this help text actually prints."""
    allowed = flags_in_help(help_text)
    specs = {"init": INIT_CANDIDATES, "run": RUN_CANDIDATES}[command]
    argv = [str(exe), command]
    for flag, field in specs:
        if flag not in allowed:
            continue
        if field is None:
            argv.append(flag)
            continue
        value = settings[field]
        if field == "port":
            value = str(value)
        if not value:
            continue
        argv.extend([flag, value])
    return argv


def launch_argv(exe, command, help_text, settings):
    """planned_command, with the interpreter prefixed for the .py selftest stub."""
    argv = planned_command(exe, command, help_text, settings)
    if Path(exe).suffix.lower() == ".py":
        return [sys.executable, argv[0], *argv[1:]]
    return argv


def client_dir(home=None):
    """Where the official client stores id anti-persona. Tests pass a fake home."""
    root = Path(home) if home is not None else Path.home()
    return root / ".nym" / "socks5-clients" / CLIENT_ID


def process_running():
    """True only while the child this process started is still alive."""
    proc = _CLIENT.get("proc")
    return proc is not None and proc.poll() is None


def socks_accepts(host, port):
    """A TCP accept on the saved loopback port. This is not a mixnet check."""
    if host != DEFAULT_HOST:
        return False
    try:
        with socket.create_connection((host, int(port)), 0.3):
            return True
    except OSError:
        return False


def _drain(proc):
    """Discard stderr so the pipe cannot fill. The text is not used as state."""
    try:
        if proc.stderr is not None:
            for _line in proc.stderr:
                pass
    except OSError:
        pass


def save_provider(text, state=None):
    """Store the provider as one field. An empty value is allowed until init."""
    provider = " ".join(str(text or "").split())
    if len(provider) > 300:
        raise ValueError("provider address is too long")
    if provider.startswith("-"):
        raise ValueError("provider address cannot be a flag")
    return save_settings(state, provider=provider)


def stop():
    """Stop the child this app started. A client we did not start is left alone."""
    proc = _CLIENT.get("proc")
    _CLIENT["proc"] = None
    _CLIENT["exit"] = None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def start(state=None, home=None):
    """init if needed, then run. Flags come only from that binary's --help."""
    if process_running():
        raise ValueError("the Nym client is already running")
    _CLIENT["exit"] = None
    settings = load_settings(state)
    found = detect_binary(settings["binary_path"])
    if not found["detected"]:
        raise ValueError(found["error"] or "binary is not detected")
    exe = settings["binary_path"]
    if not client_dir(home).exists():
        if not settings["provider"]:
            raise ValueError("a provider address is required before init")
        argv = launch_argv(exe, "init", read_help(exe, "init"), settings)
        if "--id" not in argv or "--provider" not in argv:
            raise ValueError("init help does not include --id and --provider")
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=180, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ValueError(f"init failed: {e}") from e
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:300]
            raise ValueError(f"init failed: {detail}")
    argv = launch_argv(exe, "run", read_help(exe, "run"), settings)
    if "--host" not in argv or "--port" not in argv:
        raise ValueError("run help does not include --host and --port")
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as e:
        raise ValueError(f"run failed: {e}") from e
    _CLIENT["proc"] = proc
    threading.Thread(target=_drain, args=(proc,), daemon=True).start()
    deadline = time.time() + 5
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                raise ValueError(f"client exited with code {proc.returncode}")
            if socks_accepts(settings["host"], settings["port"]):
                return status(state)
            time.sleep(0.05)
        raise ValueError("SOCKS port did not accept a connection")
    except Exception:
        stop()
        raise


def ui_action(action, payload, state=None):
    """Whitelisted Network-card actions. Values are fields, never a shell command."""
    if action not in NYM_ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    if action == "nym-stop":
        stop()
        return {"ok": True}
    if action == "nym-save":
        save_provider((payload or {}).get("provider"), state)
        return {"ok": True}
    save_provider((payload or {}).get("provider"), state)
    start(state)
    return {"ok": True}


def _blank_exit():
    return {"handshake": False, "http_status": None, "size": 0, "duration_s": None, "error": None}


def _domain(host):
    """A DNS name. An IP would be sent as an address and resolved on this machine."""
    if not isinstance(host, str):
        raise ValueError("exit check needs a hostname")
    name = host.strip().rstrip(".")
    if not name or len(name) > 253 or ":" in name or any(ch.isspace() for ch in name):
        raise ValueError("exit check needs a hostname")
    try:
        socket.inet_aton(name)
    except OSError:
        pass
    else:
        raise ValueError("exit check needs a hostname")
    try:
        encoded = name.encode("idna")
    except UnicodeError as e:
        raise ValueError("exit check needs a hostname") from e
    if not encoded or len(encoded) > 255 or b".." in encoded:
        raise ValueError("exit check needs a hostname")
    return name, encoded


def _recv_exact(sock, count):
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ValueError("SOCKS reply was incomplete")
        buf.extend(chunk)
    return bytes(buf)


def _skip_socks_address(sock, atyp):
    if atyp == 1:
        _recv_exact(sock, 6)
    elif atyp == 3:
        _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
    elif atyp == 4:
        _recv_exact(sock, 18)
    else:
        raise ValueError("SOCKS reply address type is not supported")


def _socks5_connect(sock, encoded, port):
    """CONNECT with address type 3, the domain name. No local DNS lookup."""
    sock.sendall(b"\x05\x01\x00")
    if _recv_exact(sock, 2) != b"\x05\x00":
        raise ValueError("SOCKS server did not accept no authentication")
    sock.sendall(b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded + int(port).to_bytes(2, "big"))
    head = _recv_exact(sock, 4)
    if head[0] != 5:
        raise ValueError("SOCKS reply was incomplete")
    _skip_socks_address(sock, head[3])
    if head[1] != 0:
        raise ValueError(f"SOCKS connect was refused ({head[1]})")


def _http_status(payload):
    parts = payload.split(b"\r\n", 1)[0].split(b" ")
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/1."):
        return None
    try:
        code = int(parts[1])
    except ValueError:
        return None
    return code if 100 <= code <= 599 else None


def exit_check(state=None, host=EXIT_CHECK_HOST, port=EXIT_CHECK_PORT, timeout=20, ssl_context=None):
    """One hostname HTTPS GET through the child this app started.

    A pass is a SOCKS success reply plus an HTTP response. It does not name the
    exit gateway, prove Sphinx routing, mark the mixnet connected, or count a
    proxied attempt. Status refresh does not call this.
    """
    started = time.monotonic()
    record = _blank_exit()
    sock = None
    try:
        _port(port)
        hostname, encoded = _domain(host)
        if not process_running():
            raise ValueError("the Nym client is not running")
        settings = load_settings(state)
        if not socks_accepts(settings["host"], settings["port"]):
            raise ValueError("SOCKS port is not listening")
        context = ssl_context if ssl_context is not None else ssl.create_default_context()
        sock = socket.create_connection((settings["host"], int(settings["port"])), timeout)
        sock.settimeout(timeout)
        _socks5_connect(sock, encoded, port)
        tls = context.wrap_socket(sock, server_hostname=hostname)
        record["handshake"] = True
        tls.sendall(
            b"GET / HTTP/1.1\r\nHost: " + encoded +
            b"\r\nConnection: close\r\nUser-Agent: anti-persona-exit-check\r\n\r\n"
        )
        payload = bytearray()
        while len(payload) < 65536:
            chunk = tls.recv(4096)
            if not chunk:
                break
            payload.extend(chunk)
        tls.close()
        record["size"] = len(payload)
        record["http_status"] = _http_status(bytes(payload))
        if record["http_status"] is None:
            raise ValueError("the exit check did not receive an HTTP response")
    except (OSError, ValueError) as e:
        record["error"] = str(e)[:300]
    finally:
        if sock is not None:
            sock.close()
    record["duration_s"] = round(time.monotonic() - started, 3)
    _CLIENT["exit"] = record
    return status(state)


def _blank_dns():
    return {"visible": False, "socks5": False, "host_resolver_rules": False}


def dns_evidence(command_line):
    """Which DNS-related tokens a command line contains.

    The returned dns_protection is always unconfirmed. Tokens do not change it.
    None means the command line was not visible.
    """
    if isinstance(command_line, (list, tuple)):
        text, visible = " ".join(str(part) for part in command_line), True
    elif isinstance(command_line, str):
        text, visible = command_line, True
    else:
        text, visible = "", False
    found = dict(_blank_dns())
    found["visible"] = visible
    if visible:
        found["socks5"] = "socks5" in text
        found["host_resolver_rules"] = "host-resolver-rules" in text
    found["dns_protection"] = nym_route.DNS_PROTECTION
    return found


def note_command_line(command_line):
    """Remember evidence from one command line. The shown DNS label stays unconfirmed."""
    found = dns_evidence(command_line)
    _CLIENT["dns"] = {key: found[key] for key in _blank_dns()}
    return found


def visible_command_line(context):
    """The Chrome command line, when the context already exposes one. Otherwise None."""
    if context is None:
        return None
    try:
        browser = getattr(context, "browser", None)
    except Exception:
        return None
    if browser is None:
        return None
    for name in ("command_line", "argv"):
        try:
            value = getattr(browser, name, None)
        except Exception:
            continue
        if callable(value):
            continue
        if isinstance(value, (str, list, tuple)):
            return value
    return None


def note_proxied_launch(context):
    """Record a proxied launch. A hidden command line is stored as not visible."""
    return note_command_line(visible_command_line(context))


def status(state=None):
    """Settings plus the six states. Log text is never a mixnet signal."""
    body = nym_route.initial_states()
    body["routes"] = [nym_route.classify(name) for name in nym_route.ROUTES]
    try:
        settings = load_settings(state)
        error = None
    except ValueError as e:
        settings = default_settings()
        error = str(e)
    found = detect_binary(settings["binary_path"]) if error is None else {
        "detected": False, "build_version": None, "binary_name": None, "error": None,
    }
    body["binary_detected"] = found["detected"]
    body["build_version"] = found["build_version"]
    body["binary_name"] = found["binary_name"]
    body["detection_error"] = found["error"]
    body["target_release"] = TARGET_RELEASE
    # build_version is a semver. The reviewed release tag is not in that JSON.
    body["docs_apply"] = False
    running = process_running()
    body["process_running"] = running
    listening = bool(running and error is None and socks_accepts(settings["host"], settings["port"]))
    body["socks_listening"] = listening
    body["mixnet_connected"] = nym_route.MIXNET_CONNECTED
    result = _CLIENT.get("exit")
    shown = result if running and listening and result is not None else None
    body["exit_check"] = dict(shown) if shown is not None else _blank_exit()
    body["exit_check_passed"] = bool(
        shown is not None and shown["handshake"] and shown["http_status"] is not None and not shown["error"]
    )
    if found["detected"]:
        body["init_argv"] = planned_command(settings["binary_path"], "init", read_help(settings["binary_path"], "init"), settings)
        body["run_argv"] = planned_command(settings["binary_path"], "run", read_help(settings["binary_path"], "run"), settings)
    else:
        body["init_argv"] = None
        body["run_argv"] = None
    body["settings"] = settings
    body["settings_error"] = error
    # An unreadable file is not "Nym off". Google stays skipped until it parses.
    if error:
        body["google"] = {"decision": "skip", "missing": "settings", "reason": "settings-unreadable"}
    else:
        body["google"] = nym_route.google_decision(
            settings["enabled"],
            settings["require_nym"],
            socks_listening=body["socks_listening"],
            binary_detected=body["binary_detected"],
            process_running=body["process_running"],
        )
    stored = _CLIENT.get("dns")
    if not isinstance(stored, dict):
        stored = _blank_dns()
    body["dns_evidence"] = {key: bool(stored.get(key)) for key in _blank_dns()}
    body["dns_protection"] = nym_route.DNS_PROTECTION
    return body


def _write_test_certificate(cert_path, key_path, cn):
    """A self-signed certificate for the local SOCKS stub. Not used in a live check."""
    import base64
    import hashlib
    import os
    from datetime import datetime, timedelta, timezone

    def length(n):
        if n < 0x80:
            return bytes([n])
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return bytes([0x80 | len(raw)]) + raw

    def tlv(tag, content):
        return bytes([tag]) + length(len(content)) + content

    def der_int(n):
        raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
        if raw[0] & 0x80:
            raw = b"\x00" + raw
        return tlv(0x02, raw)

    def seq(*parts):
        return tlv(0x30, b"".join(parts))

    def oid(dotted):
        nums = [int(part) for part in dotted.split(".")]
        body = bytearray([40 * nums[0] + nums[1]])
        for n in nums[2:]:
            enc = [n & 0x7F]
            n >>= 7
            while n:
                enc.append(0x80 | (n & 0x7F))
                n >>= 7
            body.extend(reversed(enc))
        return tlv(0x06, bytes(body))

    def pem(label, der):
        return f"-----BEGIN {label}-----\n{base64.encodebytes(der).decode('ascii')}-----END {label}-----\n"

    e = 65537
    while True:
        def prime(bits):
            while True:
                candidate = int.from_bytes(os.urandom(bits // 8), "big") | 1 | (1 << (bits - 1))
                if all(pow(base, candidate - 1, candidate) == 1 for base in (2, 3, 5, 7, 11, 13)):
                    return candidate

        p, q = prime(1024), prime(1024)
        if p < q:
            p, q = q, p
        modulus = p * q
        if modulus.bit_length() != 2048:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e == 0:
            continue
        private = pow(e, -1, phi)
        break
    now = datetime.now(timezone.utc)
    validity = seq(
        tlv(0x17, (now - timedelta(days=1)).strftime("%y%m%d%H%M%SZ").encode()),
        tlv(0x17, (now + timedelta(days=3650)).strftime("%y%m%d%H%M%SZ").encode()),
    )
    subject = seq(tlv(0x31, seq(oid("2.5.4.3"), tlv(0x0C, cn.encode("ascii")))))
    alg = seq(oid("1.2.840.113549.1.1.11"), tlv(0x05, b""))
    public = seq(seq(oid("1.2.840.113549.1.1.1"), tlv(0x05, b"")), tlv(0x03, b"\x00" + seq(der_int(modulus), der_int(e))))
    san_name = bytes([0x82, len(cn)]) + cn.encode("ascii")
    san = seq(seq(oid("2.5.29.17"), tlv(0x04, seq(san_name))))
    tbs = seq(tlv(0xA0, der_int(2)), der_int(1), alg, subject, validity, subject, public, tlv(0xA3, san))
    info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(tbs).digest()
    k = (modulus.bit_length() + 7) // 8
    encoded = b"\x00\x01" + (b"\xff" * (k - len(info) - 3)) + b"\x00" + info
    signature = pow(int.from_bytes(encoded, "big"), private, modulus).to_bytes(k, "big")
    cert = seq(tbs, alg, tlv(0x03, b"\x00" + signature))
    key = seq(
        der_int(0), der_int(modulus), der_int(e), der_int(private), der_int(p), der_int(q),
        der_int(private % (p - 1)), der_int(private % (q - 1)), der_int(pow(q, -1, p)),
    )
    Path(cert_path).write_text(pem("CERTIFICATE", cert), encoding="ascii")
    Path(key_path).write_text(pem("RSA PRIVATE KEY", key), encoding="ascii")


def selftest():
    with tempfile.TemporaryDirectory() as d:
        missing = status(d)
        assert not settings_path(d).exists()
        assert missing["settings"] == default_settings()
        assert missing["settings_error"] is None
        for name in nym_route.STATES:
            assert name in missing
        assert missing["binary_detected"] is False
        assert missing["process_running"] is False
        assert missing["socks_listening"] is False
        assert missing["mixnet_connected"] == "unobservable"
        assert missing["exit_check_passed"] is False
        assert missing["proxied_attempt_completed"] is False
        assert missing["dns_protection"] == "unconfirmed"
        assert missing["proxied_attempts"] == 0
        assert missing["google"]["decision"] == "direct"
        assert missing["init_argv"] is None and missing["run_argv"] is None

        saved = save_settings(d, enabled=True, require_nym=True, provider="  example-provider  ", binary_path="C:/missing/nym-socks5-client")
        assert saved["provider"] == "example-provider"
        assert saved["host"] == "127.0.0.1" and saved["port"] == DEFAULT_PORT
        assert saved["client_id"] == CLIENT_ID
        assert load_settings(d) == saved
        again = status(d)
        assert again["settings"]["require_nym"] is True
        assert again["binary_detected"] is False and again["socks_listening"] is False
        assert again["proxied_attempts"] == 0
        assert again["google"]["decision"] == "skip" and again["google"]["missing"] == "binary"

        before = settings_path(d).read_text(encoding="utf-8")
        for host in ("8.8.8.8", "0.0.0.0", "localhost", "::1"):
            try:
                save_settings(d, host=host)
                raise AssertionError(f"accepted host {host}")
            except ValueError:
                pass
        for port in (0, -1, 65536, "80", True, 1.5):
            try:
                save_settings(d, port=port)
                raise AssertionError(f"accepted port {port!r}")
            except ValueError:
                pass
        try:
            save_settings(d, client_id="other")
            raise AssertionError("accepted client_id")
        except ValueError:
            pass
        assert settings_path(d).read_text(encoding="utf-8") == before

        stub = Path(d) / "stub.py"
        stub.write_text(
            "import json, sys\n"
            "if sys.argv[1:2] == ['build-info'] and '--output=json' in sys.argv:\n"
            "    json.dump({'binary_name': 'nym-socks5-client', 'build_version': '1.0.0-test'}, sys.stdout)\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(2)\n",
            encoding="utf-8",
        )
        save_settings(d, binary_path=str(stub), enabled=True, require_nym=True)
        seen = status(d)
        assert seen["binary_detected"] is True
        assert seen["build_version"] == "1.0.0-test" and seen["binary_name"] == BINARY_NAME
        assert seen["target_release"] == TARGET_RELEASE and seen["docs_apply"] is False
        assert seen["process_running"] is False and seen["socks_listening"] is False
        assert seen["mixnet_connected"] == "unobservable" and seen["exit_check_passed"] is False
        assert seen["proxied_attempt_completed"] is False and seen["proxied_attempts"] == 0
        assert seen["google"]["decision"] == "skip" and seen["google"]["missing"] == "process"
        assert "--port" not in seen["run_argv"] and "--use-anonymous-replies" not in seen["init_argv"] + seen["run_argv"]

        plain = Path(d) / "not-a-binary.txt"
        plain.write_text("present", encoding="utf-8")
        save_settings(d, binary_path=str(plain), require_nym=False, enabled=False)
        assert plain.is_file() and status(d)["binary_detected"] is False

        stub.write_text(
            "import json, sys\n"
            "json.dump({'binary_name': 'nym-node', 'build_version': '9.9.9'}, sys.stdout)\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        save_settings(d, binary_path=str(stub))
        assert status(d)["binary_detected"] is False

        stub.write_text("import sys\nraise SystemExit(2)\n", encoding="utf-8")
        save_settings(d, binary_path=str(stub))
        failed = status(d)
        assert failed["binary_detected"] is False and failed["build_version"] is None
        assert failed["process_running"] is False and failed["mixnet_connected"] == "unobservable"

        absent = status(str(Path(d) / "empty-dir"))
        assert absent["binary_detected"] is False and absent["detection_error"] == "binary path is empty"

        settings_path(d).write_text("{", encoding="utf-8")
        broken = status(d)
        assert broken["mixnet_connected"] == "unobservable" and broken["proxied_attempts"] == 0
        assert broken["settings_error"] and broken["settings"] == default_settings()
        assert broken["google"] == {"decision": "skip", "missing": "settings", "reason": "settings-unreadable"}
        assert settings_path(d).read_text(encoding="utf-8") == "{"
        settings_path(d).write_text('{"require_nym": "yes"}\n', encoding="utf-8")
        bad_type = status(d)
        assert bad_type["settings_error"] and bad_type["google"]["decision"] == "skip"
        assert bad_type["google"]["reason"] == "settings-unreadable"
        assert bad_type["google"]["decision"] != "direct"
        assert settings_path(d).read_text(encoding="utf-8") == '{"require_nym": "yes"}\n'
        settings_path(d).write_text(json.dumps(default_settings()) + "\n", encoding="utf-8")
        off = status(d)
        assert off["settings_error"] is None and off["settings"]["require_nym"] is False
        assert off["google"]["decision"] == "direct" and off["google"]["reason"] == "nym-not-enabled"

    help_init = "\n".join((
        "Usage: nym-socks5-client init --id <ID>",
        "--id <ID>",
        "--provider <ADDRESS>",
        "--no-banner",
        "Anonymous replies stay off unless help prints a flag for them.",
    ))
    help_run = "\n".join((
        "Usage: nym-socks5-client run --id <ID>",
        "--id <ID>",
        "--host <HOST>",
        "--no-banner",
        "The listen port is not listed here.",
    ))
    chosen = default_settings()
    chosen["provider"] = "example-provider"
    init_argv = planned_command("nym-socks5-client", "init", help_init, chosen)
    run_argv = planned_command("nym-socks5-client", "run", help_run, chosen)
    assert init_argv == ["nym-socks5-client", "init", "--id", CLIENT_ID, "--provider", "example-provider", "--no-banner"]
    assert run_argv == ["nym-socks5-client", "run", "--id", CLIENT_ID, "--host", DEFAULT_HOST, "--no-banner"]
    assert "--port" not in run_argv and "--use-anonymous-replies" not in init_argv + run_argv
    listed = help_run + "\n--port <PORT>\n--use-anonymous-replies\n"
    both = planned_command("nym-socks5-client", "run", listed, chosen)
    assert both[-4:] == ["--port", str(DEFAULT_PORT), "--no-banner", "--use-anonymous-replies"]
    chosen["provider"] = ""
    assert "--provider" not in planned_command("nym-socks5-client", "init", help_init, chosen)
    assert "--port" not in planned_command("nym-socks5-client", "run", help_run + "\n--ports <N>\n", chosen)
    try:
        save_provider("--not-an-address", Path(tempfile.mkdtemp()))
        raise AssertionError("provider flag accepted")
    except ValueError:
        pass

    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "stub.py"
        stub.write_text(
            "import json, sys, socket, ssl, time\n"
            "from pathlib import Path\n"
            "def recvn(conn, n):\n"
            "    buf = b''\n"
            "    while len(buf) < n:\n"
            "        chunk = conn.recv(n - len(buf))\n"
            "        if not chunk:\n"
            "            return buf\n"
            "        buf += chunk\n"
            "    return buf\n"
            "def serve(conn):\n"
            "    conn.settimeout(2)\n"
            "    try:\n"
            "        if recvn(conn, 3) != b'\\x05\\x01\\x00':\n"
            "            return\n"
            "        conn.sendall(b'\\x05\\x00')\n"
            "        head = recvn(conn, 4)\n"
            "        if head != b'\\x05\\x01\\x00\\x03':\n"
            "            conn.sendall(b'\\x05\\x08\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00')\n"
            "            return\n"
            "        n = recvn(conn, 1)\n"
            "        if len(n) != 1:\n"
            "            return\n"
            "        hostb = recvn(conn, n[0])\n"
            "        portb = recvn(conn, 2)\n"
            "        if len(hostb) != n[0] or len(portb) != 2:\n"
            "            return\n"
            "        seen = Path(__file__).with_suffix('.socks')\n"
            "        prev = seen.read_text(encoding='utf-8') if seen.exists() else ''\n"
            "        item = {'atyp': 3, 'host': hostb.decode(), 'port': int.from_bytes(portb, 'big')}\n"
            "        seen.write_text(prev + json.dumps(item) + '\\n', encoding='utf-8')\n"
            "        conn.sendall(b'\\x05\\x00\\x00\\x01\\x7f\\x00\\x00\\x01\\x00\\x00')\n"
            "        if item['host'] == 'socks-only.test':\n"
            "            return\n"
            "        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)\n"
            "        ctx.load_cert_chain(Path(__file__).with_suffix('.crt'), Path(__file__).with_suffix('.key'))\n"
            "        tls = ctx.wrap_socket(conn, server_side=True)\n"
            "        tls.recv(1024)\n"
            "        tls.sendall(b'HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok')\n"
            "        tls.close()\n"
            "    except Exception:\n"
            "        return\n"
            "    finally:\n"
            "        try:\n"
            "            conn.close()\n"
            "        except Exception:\n"
            "            pass\n"
            "log = Path(__file__).with_suffix('.log')\n"
            "args = sys.argv[1:]\n"
            "prev = log.read_text(encoding='utf-8') if log.exists() else ''\n"
            "log.write_text(prev + json.dumps(args) + '\\n', encoding='utf-8')\n"
            "if args[:1] == ['build-info'] and '--output=json' in args:\n"
            "    json.dump({'binary_name': 'nym-socks5-client', 'build_version': '1.0.0-test'}, sys.stdout)\n"
            "    raise SystemExit(0)\n"
            "if args[:1] == ['init'] and '--help' in args:\n"
            "    print('--id\\n--provider\\n--no-banner')\n"
            "    raise SystemExit(0)\n"
            "if args[:1] == ['run'] and '--help' in args:\n"
            "    print('--id\\n--host\\n--port\\n--no-banner\\nClient connected to the mixnet\\n')\n"
            "    raise SystemExit(0)\n"
            "if args[:1] == ['init']:\n"
            "    raise SystemExit(0)\n"
            "if args[:1] == ['run']:\n"
            "    host = args[args.index('--host') + 1]\n"
            "    port = int(args[args.index('--port') + 1])\n"
            "    s = socket.socket()\n"
            "    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "    s.bind((host, port))\n"
            "    s.listen(8)\n"
            "    s.settimeout(0.2)\n"
            "    sys.stderr.write('Client connected to the mixnet\\n')\n"
            "    sys.stderr.flush()\n"
            "    while True:\n"
            "        try:\n"
            "            c, _ = s.accept()\n"
            "            serve(c)\n"
            "        except socket.timeout:\n"
            "            pass\n"
            "raise SystemExit(2)\n",
            encoding="utf-8",
        )
        probe = socket.socket()
        probe.bind((DEFAULT_HOST, 0))
        port = probe.getsockname()[1]
        probe.close()
        home = Path(d) / "home"
        save_settings(d, binary_path=str(stub), enabled=True, require_nym=True, port=port)

        def inits():
            lines = [json.loads(line) for line in (stub.with_suffix(".log")).read_text(encoding="utf-8").splitlines()]
            return [line for line in lines if line[:1] == ["init"] and "--help" not in line]

        try:
            try:
                start(d, home)
                raise AssertionError("init without a provider")
            except ValueError:
                pass
            assert inits() == []
            save_provider("example-provider", d)
            seen = start(d, home)
            assert seen["process_running"] is True and seen["socks_listening"] is True
            assert seen["mixnet_connected"] == "unobservable" and seen["exit_check_passed"] is False
            assert seen["proxied_attempts"] == 0
            assert seen["google"]["decision"] == "reduced-proxy"
            assert len(inits()) == 1 and "--use-anonymous-replies" not in inits()[0]
            assert inits()[0][inits()[0].index("--provider") + 1] == "example-provider"
            assert seen["exit_check"] == _blank_exit()
            _write_test_certificate(stub.with_suffix(".crt"), stub.with_suffix(".key"), "exit-check.test")
            refused = exit_check(d, host="socks-only.test", timeout=5)
            assert refused["exit_check_passed"] is False and refused["exit_check"]["handshake"] is False
            assert refused["mixnet_connected"] == "unobservable" and refused["proxied_attempts"] == 0
            assert refused["proxied_attempt_completed"] is False
            trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            trust.load_verify_locations(stub.with_suffix(".crt"))
            real_lookup = socket.getaddrinfo
            def guard(host, *args, **kwargs):
                if host not in (DEFAULT_HOST, None):
                    raise AssertionError(f"resolved {host}")
                return real_lookup(host, *args, **kwargs)
            socket.getaddrinfo = guard
            try:
                passed = exit_check(d, host="exit-check.test", timeout=5, ssl_context=trust)
                ip = exit_check(d, host="203.0.113.5", timeout=5, ssl_context=trust)
            finally:
                socket.getaddrinfo = real_lookup
            assert passed["exit_check_passed"] is True and passed["exit_check"]["handshake"] is True
            assert passed["exit_check"]["http_status"] == 200 and passed["exit_check"]["size"] > 0
            assert passed["exit_check"]["duration_s"] >= 0 and passed["exit_check"]["error"] is None
            assert passed["mixnet_connected"] == "unobservable" and passed["proxied_attempts"] == 0
            assert passed["proxied_attempt_completed"] is False
            assert passed["google"]["decision"] == "reduced-proxy"
            socks_log = [json.loads(line) for line in stub.with_suffix(".socks").read_text(encoding="utf-8").splitlines()]
            assert {"atyp": 3, "host": "exit-check.test", "port": 443} in socks_log
            assert {"atyp": 3, "host": "socks-only.test", "port": 443} in socks_log
            assert ip["exit_check_passed"] is False and ip["proxied_attempts"] == 0
            assert all(line["host"] != "203.0.113.5" for line in socks_log)
            stop()
            stopped = status(d)
            assert stopped["process_running"] is False and stopped["socks_listening"] is False
            assert stopped["mixnet_connected"] == "unobservable"
            client_dir(home).mkdir(parents=True)
            again = start(d, home)
            assert again["socks_listening"] is True and again["mixnet_connected"] == "unobservable"
            assert again["exit_check_passed"] is False and again["exit_check"] == _blank_exit()
            assert again["proxied_attempts"] == 0
            assert len(inits()) == 1
        finally:
            stop()

    with tempfile.TemporaryDirectory() as d:
        quiet = status(d)
        assert quiet["dns_protection"] == "unconfirmed" and quiet["dns_evidence"]["visible"] is False
        samples = (
            None,
            "",
            "chrome",
            "--proxy-server=socks5://127.0.0.1:10780",
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
            "--proxy-server=socks5://127.0.0.1:10780 --host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
            ["chrome", "--proxy-server=socks5://127.0.0.1:10780", "--host-resolver-rules=MAP"],
        )
        for sample in samples:
            got = note_command_line(sample)
            assert got["dns_protection"] == "unconfirmed"
            body = status(d)
            assert body["dns_protection"] == "unconfirmed" and body["mixnet_connected"] == "unobservable"
            assert body["proxied_attempts"] == 0 and body["dns_protection"] == nym_route.DNS_PROTECTION
        both = note_command_line(samples[-1])
        assert both["visible"] is True and both["socks5"] is True and both["host_resolver_rules"] is True
        socks_only = note_command_line(samples[3])
        assert socks_only["socks5"] is True and socks_only["host_resolver_rules"] is False
        rules_only = note_command_line(samples[4])
        assert rules_only["socks5"] is False and rules_only["host_resolver_rules"] is True
        hidden = note_command_line(None)
        assert hidden["visible"] is False and hidden["socks5"] is False and hidden["host_resolver_rules"] is False
        assert status(d)["dns_protection"] == "unconfirmed"

        class _Args:
            command_line = samples[-2]

        class _WithLine:
            browser = _Args()

        seen = note_proxied_launch(_WithLine())
        assert seen["visible"] is True and seen["socks5"] is True and seen["host_resolver_rules"] is True
        assert status(d)["dns_protection"] == "unconfirmed"

        class _NoLine:
            pass

        class _Hidden:
            browser = _NoLine()

        missed = note_proxied_launch(_Hidden())
        assert missed["visible"] is False and status(d)["dns_protection"] == "unconfirmed"
        assert note_proxied_launch(None)["dns_protection"] == "unconfirmed"

        class _Callable:
            def command_line(self):
                raise AssertionError("command line was called")

        class _Method:
            browser = _Callable()

        assert note_proxied_launch(_Method())["visible"] is False
        _CLIENT["dns"] = {"visible": True, "socks5": True, "host_resolver_rules": True, "dns_protection": "confirmed"}
        forced = status(d)
        assert forced["dns_protection"] == "unconfirmed"
        assert forced["dns_evidence"] == {"visible": True, "socks5": True, "host_resolver_rules": True}
        note_command_line(None)
    print("selftest ok")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
