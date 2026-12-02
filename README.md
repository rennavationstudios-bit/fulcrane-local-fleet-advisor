# Fulcrane Local Fleet Advisor

![ChatGPT and Claude connected to an NVIDIA DGX Spark, AMD Ryzen AI Halo, GeForce RTX 3090 and Radeon AI PRO R9700](assets/fleet-banner.webp)

Ask your coding agent to **“use my local fleet to do this.”** Your selected agent plans the work. Your own model servers can write code, run a test-and-repair loop, or review a finished patch. A single laptop works. Add more workers when you have independent tasks to give them.

## Coding-agent onboarding

Clone this repository, open it in your coding agent and paste this request:

> Set up Fulcrane Local Fleet Advisor on this machine. Discover the local hardware and serving tools, ask me for any other hosts I want to include, and build my private worker profile. Check what each worker can actually do. Run a small end-to-end task, then show me how to invoke the skill from another project.

The setup agent should follow this sequence:

1. **Inventory.** Run `python fleet.py discover` in the checkout (Python 3.10+, Git for coding jobs). This inspects the current OS, architecture, RAM and GPUs. On other operator-identified machines, run the same command there or ask for their inventory. Missing tools or unknown VRAM leave gaps. Shared system RAM and free VRAM have different meanings.
2. **Find the serving layer.** Check the operator's running local server or existing agent runner for the model ID, API format, effective context, output limit, concurrency, reservations and tools. Ask before starting services or changing models. Only probe addresses supplied or confirmed by the operator. If multiple cards serve one model, register one worker with the server's actual shared capacity.
3. **Create a private profile.** Copy `fleet.example.json` to `fleet.local.json`. Replace the example aliases and roles, remove unused workers, and set the named environment variables in the dispatcher's environment. For chat, the URL is a numeric loopback or private IP ending in `/v1`, and the model ID must match the server. Add `"key_env": "FLEET_BUILDER_API_KEY"` only for a server requiring authentication. Keep credentials in a secret store. For a remote worker carrying a bearer token, configure trusted HTTPS or an existing encrypted tunnel to loopback. Set `max_output_tokens` from the server's effective limits with room left for the prompt.
4. **Qualify.** Run `python fleet.py list` and `python fleet.py probe WORKER_ALIAS` from this checkout. A chat probe checks the configured model against the local server's model list. Try an actual packet, then a small code change with a test. For an agent adapter, verify every advertised tool with a harmless test. Record observations, preferred jobs and limits in the private profile's `notes`. Keep data, hostnames, API keys and test output out of commits.
5. **Register the skill.** Copy or link the `skills/local-fleet` directory into your host's user skill directory. Codex users can choose `$CODEX_HOME/skills/local-fleet`. Claude Code users can use `~/.claude/skills/local-fleet`. Preserve an existing installation and compare it before replacing anything. Save the absolute checkout and private profile paths in the user's private agent instructions. A client that reads project instructions can also follow the skill directly. Open a fresh chat and confirm “use my local fleet” resolves to this copy.
6. **Prove dispatch.** Send one synthetic task, verify the chosen worker's returned result, then request an independent review. Where multiple workers exist, run two disjoint packets concurrently. With one slot, start a second short packet during the first and confirm it waits. Tell the operator which paths and abilities you actually verified.

## Dispatch a packet

Put a bounded task and its required source excerpts in a local text file. With a private profile in the install checkout:

```sh
python fleet.py probe builder
python fleet.py run builder --packet .fleet/task.txt
python fleet.py run reviewer --packet .fleet/review.txt --wait 900 --timeout 300
```

Use `python /path/to/fleet.py --profile /path/to/fleet.local.json run ...` from another project. Start separate calls concurrently for independent tasks. Each process waits up to `--wait` seconds to acquire a slot and releases it on exit. All chats on one machine must use the **same profile path and alias** to share that limit. Lock files may remain after exit. They occupy no slot without a live OS lock. Admission is best-effort, without FIFO ordering. For multiple dispatch hosts or other clients such as a desktop runner, use an existing shared scheduler through the agent adapter.

## Implement, test and repair

For a chat endpoint, the included coding loop edits one existing tracked UTF-8 file. Supply relevant context files and the exact test command. This example assumes a Python target project with those paths, a committed HEAD and standard-library tests. Create the private output directory first.

```sh
python coding.py --profile fleet.local.json --worker builder --repo /path/to/project --file src/formatting.py --context tests/test_formatting.py --task "Preserve empty lines when formatting a paragraph" --patch .fleet/formatting.patch --check python -m unittest discover -s tests
```

The dispatcher checks out the target project's current commit into a disposable clone, sends only the requested source files to the model, tests its proposed edit locally, and returns failed check output to the same worker for up to three attempts. A successful run writes a new patch and reports its base commit, SHA-256 and test exit code. The target project's worktree stays untouched. Dependencies must already be available to the chosen test executable. Run this on a trusted development machine or in your existing sandbox: tests can execute generated code with the dispatcher's user permissions. For larger jobs, use a trusted tool-enabled runner with a dedicated workspace.

The leader reviews the patch, checks it against the intended revision with `git apply --check`, integrates it, runs the combined project checks and gives the result to a fresh local reviewer. One worker can do those steps sequentially. A reviewer can work concurrently on a separate completed change.

## Connect an existing agent runner

A tool-capable local runner can own a complete multi-file coding, browser or vision job and use its existing scheduler. Add a private worker entry like this:

```json
{"transport":"agent","adapter_env":"FLEET_AGENT_EXECUTABLE","roles":["implementation","tests"],"slots":1}
```

Set the variable to an absolute path to your own trusted executable or Python adapter. The dispatcher invokes it directly and sends one UTF-8 JSON object on stdin. A probe receives `{"action":"probe"}`. A job receives `{"action":"run","task":"..."}`. Return one JSON object on stdout with `"ok": true` and capabilities or a result, test evidence and the underlying job ID. Exit nonzero on failure. Keep stdout for results and local logs for diagnostics. The adapter is a trusted program running as your user. Configure it for local-only inference, workspace authorization, leases, timeouts and worker-side cancellation or reattachment. A timed-out adapter may have already submitted a job.

## What stays local

The dispatcher sends chat packets directly to the configured private or loopback address. It bypasses HTTP proxies, rejects redirects and has no paid fallback. Hardware inventory makes no network requests. A hosted leader still uses its provider and sees whatever enters that conversation, including tool results. Use a local leader for fully local handling. Quiet wait keeps a dispatch pending; automatic wakeup after ending a turn requires support in the host. Provider billing depends on the host.

This is an independent, portable adaptation. Personal worker profiles, the original installation's Hermes bridge, account integrations and savings ledger are installation-specific. The hardware pictured is illustrative. Any compatible worker can be configured. Software is licensed under MIT. The generated banner is separate artwork. Product names and logos belong to their respective owners.
