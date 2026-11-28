#!/usr/bin/env python3
"""nym_route.py - route labels and the Require Nym decision. No network.

    python3 nym_route.py --selftest

This module does not start Nym, open a browser, or count a request as mixnet
traffic. Google's per-run choice is reduced-proxy, direct, or skip. The only
activity counter named here is proxied_attempts.
"""
import argparse
import itertools
import sys

# Six states, kept separate. mixnet_connected has no documented live signal.
STATES = (
    "binary_detected",
    "process_running",
    "socks_listening",
    "mixnet_connected",
    "exit_check_passed",
    "proxied_attempt_completed",
)
MIXNET_CONNECTED = "unobservable"
DNS_PROTECTION = "unconfirmed"
COUNTER_NAME = "proxied_attempts"
DECISIONS = ("reduced-proxy", "direct", "skip")
MISSING = ("binary", "process", "socks")

# communication -> (route class, reason). A class is not a claim that a request was routed.
ROUTES = {
    "ollama": ("local", "Ollama stays on this computer"),
    "wizard": ("local", "The wizard listens only on this computer"),
    "google": ("nym-eligible", "A reduced search document can be proxied; the full browse stays direct"),
    "youtube": ("direct", "Video streaming is outside the mixnet workload"),
    "chatgpt": ("direct", "Interactive chat sessions are outside the mixnet workload"),
    "claude": ("direct", "Interactive chat sessions are outside the mixnet workload"),
    "gemini": ("direct", "Interactive chat sessions are outside the mixnet workload"),
}


def initial_states():
    """Defaults before any binary check or request. Nothing here is confirmed routing."""
    return {
        "binary_detected": False,
        "process_running": False,
        "socks_listening": False,
        "mixnet_connected": MIXNET_CONNECTED,
        "exit_check_passed": False,
        "proxied_attempt_completed": False,
        "dns_protection": DNS_PROTECTION,
        COUNTER_NAME: 0,
    }


def classify(name):
    """Route class for one existing communication. Unknown names are rejected."""
    try:
        kind, reason = ROUTES[name]
    except KeyError:
        raise ValueError(f"unknown communication {name}") from None
    return {"communication": name, "route": kind, "reason": reason}


def google_decision(enabled, require_nym, *, socks_listening, binary_detected=False, process_running=False):
    """How one Google action is allowed to run.

    Require Nym with the SOCKS listener down returns skip and never direct.
    Exit-check and mixnet state are not inputs: they do not authorize or rename the attempt.
    """
    if require_nym and not socks_listening:
        if not binary_detected:
            missing = "binary"
        elif not process_running:
            missing = "process"
        else:
            missing = "socks"
        return {"decision": "skip", "missing": missing, "reason": "require-nym"}
    if socks_listening and (enabled or require_nym):
        return {"decision": "reduced-proxy", "missing": None, "reason": "listener-up"}
    reason = "listener-down" if enabled else "nym-not-enabled"
    return {"decision": "direct", "missing": None, "reason": reason}


def proxied_attempt(decision, completed=False):
    """Count a reduced-proxy try. Direct, skip, and an unrun proxy setting add nothing."""
    if decision != "reduced-proxy":
        return {COUNTER_NAME: 0, "proxied_attempt_completed": False}
    return {COUNTER_NAME: 1, "proxied_attempt_completed": bool(completed)}


def selftest():
    assert STATES[:3] == ("binary_detected", "process_running", "socks_listening")
    assert MIXNET_CONNECTED == "unobservable" and DNS_PROTECTION == "unconfirmed"
    assert COUNTER_NAME == "proxied_attempts" and "confirmed" not in COUNTER_NAME
    fresh = initial_states()
    assert list(fresh)[:6] == list(STATES)
    assert fresh["mixnet_connected"] == "unobservable" and fresh["dns_protection"] == "unconfirmed"
    assert fresh[COUNTER_NAME] == 0 and fresh["proxied_attempt_completed"] is False

    classes = {name: classify(name)["route"] for name in ROUTES}
    assert classes["ollama"] == "local" and classes["wizard"] == "local"
    assert classes["google"] == "nym-eligible"
    assert classes["youtube"] == classes["chatgpt"] == classes["claude"] == classes["gemini"] == "direct"
    for row in (classify(name) for name in ROUTES):
        assert "confirmed" not in row["reason"] and "protected" not in row["reason"]
    try:
        classify("history")
        raise AssertionError("unknown communication accepted")
    except ValueError:
        pass

    for enabled, require, socks, binary, process in itertools.product((False, True), repeat=5):
        got = google_decision(
            enabled, require,
            socks_listening=socks, binary_detected=binary, process_running=process,
        )
        assert got["decision"] in DECISIONS
        if require:
            assert got["decision"] != "direct"
        if require and not socks:
            assert got["decision"] == "skip" and got["reason"] == "require-nym"
            assert got["missing"] in MISSING
            if not binary:
                assert got["missing"] == "binary"
            elif not process:
                assert got["missing"] == "process"
            else:
                assert got["missing"] == "socks"
        elif socks and (enabled or require):
            assert got["decision"] == "reduced-proxy" and got["missing"] is None
        else:
            assert got["decision"] == "direct" and got["missing"] is None

    assert google_decision(False, False, socks_listening=True)["reason"] == "nym-not-enabled"
    assert google_decision(True, False, socks_listening=False)["reason"] == "listener-down"
    assert google_decision(True, True, socks_listening=True, binary_detected=False)["decision"] == "reduced-proxy"

    assert proxied_attempt("reduced-proxy", completed=True) == {"proxied_attempts": 1, "proxied_attempt_completed": True}
    assert proxied_attempt("reduced-proxy", completed=False)[COUNTER_NAME] == 1
    assert proxied_attempt("reduced-proxy", completed=False)["proxied_attempt_completed"] is False
    for decision in ("direct", "skip", "proxy-configured"):
        assert proxied_attempt(decision)[COUNTER_NAME] == 0
    assert "confirmed_nym" not in proxied_attempt("reduced-proxy", True)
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
