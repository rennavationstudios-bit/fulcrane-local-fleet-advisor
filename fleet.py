"""Dispatch local fleet packets. Requires Python 3.10+ and the standard library."""
import argparse
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from discover import inventory


class FleetError(Exception):
    pass


def env_value(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise FleetError("Invalid environment variable name in profile.")
    value = os.environ.get(name)
    if not value:
        raise FleetError(f"Set {name} in the dispatcher's environment.")
    return value


PRIVATE = tuple(ipaddress.ip_network(net) for net in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))


def local_base(value):
    parts = urllib.parse.urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or parts.port == 0
            or parts.path.rstrip("/") != "/v1" or any(ch.isspace() for ch in value)):
        raise FleetError("Supply an http(s) local IP base URL ending in /v1.")
    try:
        addr = ipaddress.ip_address(parts.hostname)
    except ValueError:
        raise FleetError("Use a numeric loopback or private LAN IP for the endpoint.") from None
    if not (addr.is_loopback or any(addr in network for network in PRIVATE)):
        raise FleetError("Endpoint is outside the supported local address ranges.")
    return value.rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(worker, route, body, timeout):
    url = local_base(env_value(worker["endpoint_env"])) + route
    headers = {"Content-Type": "application/json"}
    if "key_env" in worker:
        address = urllib.parse.urlsplit(url)
        if address.scheme == "http" and not ipaddress.ip_address(address.hostname).is_loopback:
            raise FleetError("Use trusted HTTPS or a loopback tunnel for a bearer token.")
        headers["Authorization"] = "Bearer " + env_value(worker["key_env"])
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers)
    # Private traffic must stay on the configured connection, including on HTTP errors.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(16 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        raise FleetError(f"Worker returned HTTP {error.code}.") from None
    except (urllib.error.URLError, OSError) as error:
        raise FleetError(f"Worker connection failed ({type(error).__name__}).") from None
    if len(raw) > 16 * 1024 * 1024:
        raise FleetError("Worker response exceeded 16 MiB.")
    return json.loads(raw)


def number(value, label, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise FleetError(f"{label} must be an integer from {lower} to {upper}.")
    return value


def workers_from(profile):
    document = json.loads(profile.read_text(encoding="utf-8-sig"))
    workers = document.get("workers")
    if not isinstance(workers, dict) or not workers:
        raise FleetError("Profile must define a nonempty workers object.")
    for name, worker in workers.items():
        if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", name) or not isinstance(worker, dict):
            raise FleetError("Invalid worker entry.")
        if not isinstance(worker.get("roles"), list) or not worker["roles"] or not all(
                isinstance(x, str) and x for x in worker["roles"]):
            raise FleetError(f"{name} requires a nonempty list of roles.")
        number(worker.get("slots", 1), "slots", 1, 128)
        if worker.get("transport") == "chat":
            if not worker.get("endpoint_env") or not worker.get("model_env"):
                raise FleetError(f"{name} needs endpoint_env and model_env.")
            number(worker.get("max_output_tokens", 4096), "max_output_tokens", 1, 1000000)
        elif worker.get("transport") == "agent":
            if not worker.get("adapter_env"):
                raise FleetError(f"{name} needs adapter_env for its trusted local executable.")
        else:
            raise FleetError(f"Unknown transport for {name}.")
    return workers


def try_lock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno not in (11, 13, 35, 36):
                raise
            return False
    else:
        import fcntl
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


@contextlib.contextmanager
def admission(profile, name, slots, wait):
    # All local chats using the same profile and worker share this slot pool.
    pool = profile.parent / ".fleet" / "slots" / profile.name / name
    pool.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    while True:
        for index in range(slots):
            with (pool / f"{index}.lock").open("a+b") as handle:
                if try_lock(handle):
                    yield
                    return  # closing the descriptor releases its OS lock
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FleetError("Worker is busy. Queue wait expired.")
        time.sleep(min(0.25, remaining))


def adapter(worker, packet, timeout):
    path = Path(env_value(worker["adapter_env"]))
    if not path.is_absolute() or not path.is_file():
        raise FleetError("Adapter must be a trusted absolute executable or Python script path.")
    if path.suffix.lower() in (".cmd", ".bat"):
        raise FleetError("Use an executable or Python adapter.")
    argv = [sys.executable, str(path)] if path.suffix.lower() == ".py" else [str(path)]
    try:
        result = subprocess.run(argv, input=json.dumps(packet), capture_output=True,
                                encoding="utf-8", timeout=timeout, check=False, shell=False)
    except subprocess.TimeoutExpired:
        raise FleetError("Adapter timed out. Check its job status before retrying.") from None
    if result.returncode:
        raise FleetError(f"Adapter exited with code {result.returncode}. Check its local logs.")
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("ok") is not True:
        raise FleetError("Adapter did not confirm success. Check its local status.")
    return value


def execute(args):
    if args.command == "discover":
        return inventory()
    profile = args.profile.resolve()
    workers = workers_from(profile)
    if args.command == "list":
        return {k: {f: v for f, v in w.items() if f in ("roles", "transport", "slots", "notes")}
                for k, w in workers.items()}
    worker = workers.get(args.worker)
    if worker is None:
        raise FleetError("Unknown worker. Run list for configured aliases.")
    if args.command == "probe":
        if worker["transport"] == "agent":
            return adapter(worker, {"action": "probe"}, args.timeout)
        data = api(worker, "/models", None, args.timeout)
        models = [row["id"] for row in data["data"]]
        if env_value(worker["model_env"]) not in models:
            raise FleetError("Server answered but did not advertise the configured model.")
        return {"ok": True, "models": models}
    packet_text = args.packet.read_text(encoding="utf-8-sig")
    if not packet_text.strip():
        raise FleetError("Task packet is empty.")
    with admission(profile, args.worker, worker.get("slots", 1), args.wait):
        if worker["transport"] == "agent":
            return adapter(worker, {"action": "run", "task": packet_text}, args.timeout)
        body = {"model": env_value(worker["model_env"]),
                "messages": [{"role": "user", "content": packet_text}],
                "max_tokens": worker.get("max_output_tokens", 4096), "stream": False}
        result = api(worker, "/chat/completions", body, args.timeout)
        choice = result["choices"][0]
        if choice.get("finish_reason") not in ("stop", "end_turn"):
            raise FleetError("Worker returned an incomplete response. Check output budget and context.")
        message = choice["message"]["content"]
        if not isinstance(message, str) or not message.strip():
            raise FleetError("Worker returned empty content.")
        return {"worker": args.worker, "model": result.get("model"), "result": message,
                "usage": result.get("usage")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=Path("fleet.local.json"))
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("discover")
    subs.add_parser("list")
    for name in ("probe", "run"):
        sub = subs.add_parser(name)
        sub.add_argument("worker")
        sub.add_argument("--timeout", type=int, default=300)
        if name == "run":
            sub.add_argument("--packet", type=Path, required=True)
            sub.add_argument("--wait", type=int, default=600)
    args = parser.parse_args()
    try:
        if hasattr(args, "timeout"):
            number(args.timeout, "timeout", 1, 86400)
        if hasattr(args, "wait"):
            number(args.wait, "wait", 0, 86400)
        print(json.dumps(execute(args), ensure_ascii=True, indent=2))
    except FleetError as error:
        parser.exit(1, f"fleet: {error}\n")
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError) as error:
        parser.exit(1, f"fleet: invalid configuration, file or worker response ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
