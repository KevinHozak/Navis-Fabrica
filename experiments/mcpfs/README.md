# FAB-S018 | MCPFS feasibility, December 19, 2026

**Defer the pilot.** Direct retrieval worked with a constrained prompt. There is no measured benefit yet for adding a Linux mount to a Windows runner. Revisit when a specific shell-only agent needs MCP tools and an isolated user distro is available. Require matching answers on repeated paired runs, no additional failed calls, measured latency and token overhead acceptable to the project, and verified cleanup after cancellation before considering integration.

## Host and evidence

Windows 10.0.26300.10253, WSL 3.0.5.0, kernel 6.18.58.1-1. Run `wsl.exe --version` and `wsl.exe -l -v` from PowerShell. Only the stopped Docker Desktop WSL2 appliance was registered. We left it stopped. No suitable user distro existed to check /dev/fuse or run Linux binaries. This leaves WSL2 compatibility unknown. No mount, build, shutdown or provisioning occurred.

[Upstream README at 48b359f](https://github.com/openai/mcpfs/blob/48b359f59fb58b7d679594d42dadaa205fd2e62c/README.md) was reviewed at the observed Git HEAD. No MCPFS revision was executed. Upstream labels this a developer demo. Its alternative virtio-fs path requires a VMM connection, private socket and Linux guest helper, adding another lifecycle to manage.

## Reproduce direct access

From this directory run `python -I test_fixture.py` for the offline stdio test. With a trusted loopback Ollama and the pinned model already present, run `python -I fixture.py direct`. Python 3.14.8, Ollama 0.40.8, qwen2.5-coder:7b digest `dae161e27b0e90dd1856c8bb3209201fd6736d8eb66298e75ed87571486f4364`. No downloads. JSON mode, temperature 0, seed 18, context 2048, output cap 64 per generation.

Each question asks for a project's locker color. The harness fixes the sequence. The model supplies a search query, selects a note ID and gives an exact JSON answer. Direct access calls the same in-memory handlers exposed over stdio. This measures guided retrieval, excluding tool discovery and shell planning. Each row is one attempt. Time spans all generations and calls including any model load. Counts sum Ollama prompt_eval_count and eval_count. Failed calls count rejected tool invocations. No retries.

| Run | Task and expected answer | Correct | Failed / attempted | ms | Input / output tokens |
|---|---|---|---|---:|---|
| Initial | Orchid amber | No | 1/2 | 27825 | 106 / 23 |
| Initial | Comet indigo | No | 1/2 | 8019 | 104 / 21 |
| Initial | Finch coral | No | 1/2 | 7611 | 104 / 22 |
| Revised | Orchid amber | Yes | 0/2 | 12514 | 223 / 22 |
| Revised | Comet indigo | Yes | 0/2 | 13187 | 218 / 22 |
| Revised | Finch coral | Yes | 0/2 | 11511 | 217 / 22 |
| MCPFS | Same three tasks blocked | N/A | N/A | N/A | N/A |

Initial reproduction uses "Search by title only." for query instruction and omits the NoHits branch. All three IDs were unknown. Arguments were not logged so the reason is uncertain. The checked-in revision asks explicitly for the project name alone and stops on empty results. Revised totals were 3/3, 0/6 failures, 658 input and 66 output tokens, median 12514 ms. Different prompts, response lengths and uncontrolled model residency preclude speed conclusions.

## Future isolated FUSE check (untested)

Use a dedicated unprivileged Linux user in a disposable WSL2 distro with Windows drive mounts and interop disabled, no secrets, private home and no production data. Stage reviewed sources and dependencies there first. Require Bash, Python 3, Rust/Cargo, C compiler, pkg-config, OpenSSL development headers, FUSE 3 and an accessible kernel FUSE device. From the pinned MCPFS checkout with fixture.py copied to the root, run in Bash after checking prerequisites. Stop on any failure.

```bash
set -eu
test "$(git rev-parse HEAD)" = 48b359f59fb58b7d679594d42dadaa205fd2e62c
test -c /dev/fuse && test -r /dev/fuse && test -w /dev/fuse || exit 1
command -v fusermount3
cargo build --workspace --locked --release --offline
umask 077
mnt=$(mktemp -d)
echo "$mnt"
env -i PATH=/usr/bin:/bin target/release/mcpfs-fusefs mount stdio:// "$mnt" -- /usr/bin/python3 -I "$PWD/fixture.py" serve
```

In a second Bash terminal set mnt to the printed directory. Verify the mount and smoke-test the two approved paths.

```bash
mountpoint -q "$mnt" || exit 1
"$mnt/tools/search" --query Orchid
"$mnt/tools/get_note" --id n17
```

On completion, failure or cancellation close readers, run `fusermount3 -u -- "$mnt"` if mounted, verify the foreground daemon and fixture exit and `mountpoint -q "$mnt"` reports no mount, then `rmdir -- "$mnt"` on the empty directory. On busy mounts inspect open handles and retry after closing them. Stop and isolate any unresolved mount. Never recursively remove a mount or shut down shared WSL.

## Costs and boundaries

A read-only tree still runs tools with server authority. Catalog processing begins at mount time. Use one trusted tools-only fixture per run, no credentials, write tools, shared mount access or private files. Treat tool output as data. The model controls no executable or shell. The stdio test checks discovery, search, retrieval and rejection of writes, path-like IDs, extra fields and resource reads. The fixture assumes a trusted local protocol peer.

A future comparison needs a fixed argv adapter replacing only call() in baseline with the two paths above. Validate the same single field, bound stdout, reject nonzero exits and invalid results, and time out startup and calls. Keep the same model endpoint and prompts across arms, alternate order, record mount time separately and count transport failures. Avoid exposing Windows Ollama to the LAN. Budget ongoing work for Linux packaging, version pins, kernel/FUSE upgrades, Windows cancellation across WSL, stale catalog remounts and orphan cleanup. No production integration changed.
