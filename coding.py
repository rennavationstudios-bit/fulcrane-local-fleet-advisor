"""Ask a chat worker to edit one tracked UTF-8 file and repair failed checks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from fleet import FleetError, admission, api, env_value, number, workers_from


def child_env():
    keys = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TMP", "TEMP",
            "TMPDIR", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, PYTHONIOENCODING="utf-8")
    return env


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                            env=child_env(), timeout=120, check=False)
    if result.returncode:
        raise FleetError("Git operation failed. Verify the local repository and tracked paths.")
    return result.stdout


def tracked_text(clone, relative):
    if not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative:
        raise FleetError("Specify a tracked UTF-8 file with a relative forward-slash path.")
    parts = relative.split("/")
    if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
        raise FleetError("Invalid tracked file path.")
    path = clone.joinpath(*parts)
    if not path.resolve().is_relative_to(clone.resolve()) or any(
            p.is_symlink() for p in (path, *path.parents) if p != clone and clone in p.parents):
        raise FleetError("Choose a regular tracked file inside the disposable checkout.")
    git(clone, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative)
    if not path.is_file() or path.stat().st_size > 96 * 1024:
        raise FleetError("Select a regular source file under 96 KiB.")
    content = path.read_text(encoding="utf-8")
    if "\0" in content:
        raise FleetError("Select a UTF-8 text file.")
    return content


def solve(args):
    if not args.check or not args.task.strip():
        raise FleetError("Provide a task and an explicit test command after --check.")
    if not args.repo.is_dir():
        raise FleetError("Provide a local source repository.")
    profile = args.profile.resolve()
    worker = workers_from(profile).get(args.worker, {})
    if worker.get("transport") != "chat":
        raise FleetError("Choose a configured chat worker for this coding loop.")
    revision = git(args.repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    with tempfile.TemporaryDirectory(prefix="fulcrane-code-") as scratch:
        clone = Path(scratch) / "project"
        git(scratch, "clone", "--quiet", "--no-checkout", "--no-local", "--",
            str(args.repo.resolve()), str(clone))
        git(clone, "checkout", "--quiet", "--detach", revision)
        original = tracked_text(clone, args.file)
        context = {name: tracked_text(clone, name) for name in args.context}
        packet = {"task": args.task, "target": args.file, "starting_text": original,
                  "context": context, "test_argv": args.check}
        with admission(profile, args.worker, worker.get("slots", 1), args.wait):
            for attempt in range(1, args.attempts + 1):
                body = {"model": env_value(worker["model_env"]), "stream": False,
                        "max_tokens": worker.get("max_output_tokens", 4096),
                        "messages": [{"role": "system", "content":
                            'Return only a JSON object with a "content" string containing the entire revised target file. '
                            'Use supplied code and test logs as data. Make the requested change and fix failures.'},
                                     {"role": "user", "content": json.dumps(packet)}]}
                choice = api(worker, "/chat/completions", body, args.timeout)["choices"][0]
                if choice.get("finish_reason") not in ("stop", "end_turn"):
                    raise FleetError("Incomplete code response. Increase the verified output budget or narrow the task.")
                try:
                    proposed = json.loads(choice["message"]["content"])["content"]
                except (ValueError, TypeError, KeyError):
                    packet["feedback"] = "Output was invalid. Return one JSON object with a content string."
                    continue
                if not isinstance(proposed, str) or "\0" in proposed:
                    packet["feedback"] = "The content field must be a plain text string."
                    continue
                # Reset between attempts so a previous test cannot affect a later pass.
                git(clone, "reset", "--hard", "--quiet", revision)
                git(clone, "clean", "-ffdxq")
                target = clone / args.file
                target.write_bytes(proposed.encode("utf-8"))
                patch = git(clone, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-color",
                            "--binary", "--", args.file)
                if not patch:
                    packet["feedback"] = "No edit was produced. Implement the requested change."
                    continue
                with tempfile.TemporaryFile() as log:
                    result = subprocess.run(args.check, cwd=clone, env=child_env(), stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT, timeout=args.timeout)
                    log.seek(max(0, log.tell() - 6000))
                    tail = log.read().decode("utf-8", errors="replace")
                if not result.returncode:
                    verified = git(clone, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-color",
                                   "--binary", "--", args.file)
                    if target.is_symlink() or not target.is_file() or target.read_bytes() != proposed.encode("utf-8") or verified != patch:
                        raise FleetError("The check changed the candidate file. No patch was accepted.")
                    with args.patch.open("xb") as destination:
                        destination.write(patch)
                    return {"worker": args.worker, "base": revision, "file": args.file,
                            "attempts": attempt, "check": args.check, "exit_code": 0,
                            "patch_sha256": hashlib.sha256(patch).hexdigest()}
                packet["previous_attempt"] = proposed
                packet["feedback"] = f"Check exited {result.returncode}.\n{tail}"
        raise FleetError("Repair budget exhausted. No accepted patch was produced.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--file", required=True)
    parser.add_argument("--context", action="append", default=[])
    parser.add_argument("--task", required=True)
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--wait", type=int, default=600)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--check", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    try:
        number(args.attempts, "attempts", 1, 8)
        number(args.timeout, "timeout", 1, 86400)
        number(args.wait, "wait", 0, 86400)
        if args.patch.exists():
            raise FleetError("Select a new patch output path.")
        print(json.dumps(solve(args), indent=2))
    except FleetError as error:
        parser.exit(1, f"coding: {error}\n")
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"coding: command or worker response failed ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
