# MyLowAgent

**English** | [简体中文](README.zh-CN.md)

A local AI agent that **plans first, then executes, and automatically splits any task it can't finish**, showing the progress of the entire task tree live in your browser.

By default it connects to your existing Ollama:

- URL: `http://192.168.3.39:11434`
- Model: `bonsai-2:latest`

The UI is a purely local web app (`127.0.0.1:8770`), and the backend uses only the Python standard library — **no third-party dependencies required**.

---

## Quick Start

```bash
cd /home/cpf/proj/mylowagent

# Start directly (workspace defaults to the current directory, opens the browser automatically)
python3 -m mylowagent

# Specify the agent's workspace and port
python3 -m mylowagent --workspace ~/proj/demo --port 8770

# Disallow shell commands (file reads/writes only)
python3 -m mylowagent --no-shell
```

Open <http://127.0.0.1:8770>, describe your task in the input box, and click “开始执行” (Start).

### Choosing a Model

The top of the page lets you edit the **model server URL** and **model** directly:

- Enter your Ollama URL, e.g. `http://192.168.3.39:11434`; `http://` is added automatically when omitted.
- The model dropdown lists every model on that server (from `/api/tags`).
- To use a model that isn't listed, choose “自定义 / 手动输入…” and type the model name (e.g. `qwen2.5-coder:7b`).
- Changing the URL refreshes the model list and the connection indicator; you can also click “Refresh model list” to retry.
- The URL and model apply to runs started afterwards; concurrent runs can each use their own model.

> Your selection is stored in browser localStorage and restored next time.

### LAN Access

By default the server only listens on localhost. To let other devices on the same LAN access it:

```bash
# Find your local IP first (e.g. 192.168.3.12)
hostname -I

# Listen on all interfaces and set an access token (strongly recommended)
python3 -m mylowagent --bind 0.0.0.0 --token 'replace-with-your-own-token'
```

The startup output prints the available LAN addresses. On other devices, open:

```
http://192.168.3.12:8770/?token=replace-with-your-own-token
```

Once the token is validated, it is written to an HttpOnly cookie and the browser is redirected to the URL without the token. Subsequent pages and SSE connections carry it automatically.

- If you don't want to open a listener, a safer alternative is an SSH tunnel:
  ```bash
  ssh -L 8770:127.0.0.1:8770 user@192.168.3.12
  # Then open http://127.0.0.1:8770 on your local machine
  ```
- If a firewall is enabled, only allow trusted subnets:
  ```bash
  sudo ufw allow from 192.168.3.0/24 to any port 8770 proto tcp
  ```
- **Note**: the token is transmitted over plain HTTP, so this is only suitable for trusted LANs. Do not use it on the public internet or untrusted Wi-Fi; prefer an SSH tunnel. Even with a token, point `--workspace` at a dedicated directory — never your home directory or an important project.

You can also install it as a command:

```bash
pip install -e .
mylowagent --workspace ~/proj/demo
```

---

## How It Works

```
User goal
   │
   ├─ 1. Plan: ask the model to split the goal into 3~6 executable steps
   │      Each step must be something "a model with limited capability can finish within N tool calls"
   │      The planner marks steps that are still too large with complex=true
   │
   ├─ 2. Pre-split: before executing a complex step, automatically split it into 2~4 smaller substeps
   │
   ├─ 3. Execute leaf steps: ReAct loop (observe → act → verify)
   │      Tools: list_dir / read_file / write_file / run_command / finish
   │      After a self-reported success, run an independent verification: hand the model
   │      the "completion criteria + actual tool output" and let it decide
   │      Verification fails → treat as failure and continue splitting
   │
   ├─ 4. Auto-split on failure: if a leaf step isn't completed,
   │      give the failure reason to the model → split into substeps → execute them in order
   │      Recursion depth is configurable (default 3 levels), total node cap defaults to 60
   │
   └─ 5. Summarize: mark the goal complete when all leaves are done; otherwise report the failure reason
```

Key points:

- **Steps are small enough**: the planning prompt explicitly limits the scope of each step and requires verifiable completion criteria (`done_when`).
- **Failure means split**: if the model calls `finish(success=false, summary=reason)`, exceeds the action limit, or fails independent verification, a split-and-retry is triggered instead of giving up.
- **Don't trust self-reported success**: before marking a leaf step that used tools as complete, a lightweight verification call checks the "completion criteria" against the "actual tool output". If the verification result can't be parsed, the self-reported result is kept to avoid getting stuck.
- **Visible progress**: planning, splitting, model calls, every tool call, independent verification, command output, and token usage are all streamed to the browser in real time.
- **Stop**: clicking “停止” (Stop) aborts the in-flight Ollama request (closes the HTTP stream) and marks unfinished nodes as cancelled.

---

## Configuration

Every setting can be overridden with an environment variable or a command-line argument.

| Environment Variable | Default | Description |
| --- | --- | --- |
| `MYLOWAGENT_OLLAMA_HOST` | `http://192.168.3.39:11434` | Ollama URL |
| `MYLOWAGENT_MODEL` | `bonsai-2:latest` | Model name |
| `MYLOWAGENT_WORKSPACE` | Current directory | Agent workspace |
| `MYLOWAGENT_MAX_DEPTH` | `3` | Maximum recursive split depth |
| `MYLOWAGENT_MAX_STEPS` | `6` | Maximum steps in the root task plan |
| `MYLOWAGENT_MAX_SPLIT_STEPS` | `4` | Maximum substeps per split |
| `MYLOWAGENT_MAX_ACTIONS` | `8` | Maximum tool calls per leaf step |
| `MYLOWAGENT_MAX_NODES` | `60` | Maximum total nodes in the task tree |
| `MYLOWAGENT_VERIFY` | `true` | Whether to run independent verification before success |
| `MYLOWAGENT_NUM_PREDICT_VERIFY` | `200` | Maximum output tokens for verification calls |
| `MYLOWAGENT_ALLOW_SHELL` | `true` | Whether command execution is allowed |
| `MYLOWAGENT_COMMAND_TIMEOUT` | `60` | Timeout per command (seconds) |
| `MYLOWAGENT_THINK` | `false` | Whether to enable model thinking |
| `MYLOWAGENT_NUM_CTX` | `16384` | Context length |
| `MYLOWAGENT_PORT` | `8770` | Web port |
| `MYLOWAGENT_BIND` | `127.0.0.1` | Listen address; use `0.0.0.0` for LAN access |
| `MYLOWAGENT_TOKEN` | Empty | Access token; empty disables authentication |
| `MYLOWAGENT_STATE_DIR` | `~/.local/state/mylowagent` | Run records directory |

> `bonsai-2:latest` is a thinking model. Measured speed is about 3~4 tok/s with thinking disabled and noticeably slower with it enabled, so it is off by default.

### Tuning Tips

- Tasks always "almost finish" → increase `--max-actions` or make planning steps finer (reducing `--max-depth` won't make steps finer; it only reduces the number of split levels).
- Tasks are split too finely and make too many calls → decrease `--max-depth` or increase `--max-actions`.
- Verification feels too slow → start with `--no-verify`, at the cost of possibly trusting self-reported success.
- Model 404 → run `ollama pull bonsai-2:latest` first.

---

## Security Boundaries

- File tool paths are confined to the `workspace`; symlink escapes are rejected.
- `run_command` executes in the working directory with a 60-second default timeout, and blocks denylisted commands (`rm -rf /`, `mkfs`, `dd` writing to block devices, shutdown, `sudo`, `curl | sh`, `git push`, `ssh`, etc.) and interactive commands.
- The web server listens only on `127.0.0.1` by default. **Do not** expose it directly to the public internet or an untrusted LAN: the agent can read/write files and execute commands within the workspace.
- For LAN access, use `--bind 0.0.0.0 --token <token>`, or use an SSH tunnel instead; the token travels over plain HTTP, so a tunnel is mandatory on untrusted networks.
- The API accepts three token forms: the URL query parameter `?token=` (only when first opening the page), the `X-Auth-Token` header, and `Authorization: Bearer`; after the page passes authentication, an HttpOnly cookie is used.
- Run it in a dedicated directory or container, and back up important data first.

---

## Directory Structure

```
mylowagent/
  config.py      Configuration
  llm.py         Ollama client (streaming / JSON / tool calling / abort)
  planner.py     Planning and JSON parsing
  executor.py    ReAct tool loop for leaf tasks
  verifier.py    Independent verification before success
  tools.py       File and command tools (including path and command security policies)
  agent.py       Orchestrator for recursive planning/splitting/execution
  tasktree.py    Task tree, run state, event bus
  server.py      HTTP + SSE + static pages
  web/           Frontend (vanilla HTML/CSS/JS, no build step)
  __main__.py    Command-line entry point
```

When a run ends, the full task tree is saved to `~/.local/state/mylowagent/runs/<run_id>.json` for later review.

---

## HTTP API (Optional)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/info` | Default model, workspace, and budgets |
| `GET` | `/api/health?host=&model=` | Connectivity and whether the model exists |
| `GET` | `/api/models?host=` | List models on the given Ollama URL |
| `POST` | `/api/runs` | `{"task": "...", "options": {...}}` starts a run |
| `GET` | `/api/runs/<id>` | Run snapshot (task tree + stats) |
| `GET` | `/api/runs/<id>/events` | SSE event stream with replay after disconnects |
| `POST` | `/api/runs/<id>/cancel` | Cancel a run |

`options` supports `max_depth`, `max_actions`, `allow_shell`, `model`, and `ollama_host`; the last two fall back to the startup defaults.

Event types: `run` (state change), `node` (node added/updated), `log`, `stats`, `token` (streamed model text), `done`.

---

## Known Limitations

- Planning, execution, and verification are all done by the same 9B model, so complex tasks can still fail; recursive splitting is a fallback, not a silver bullet.
- Independent verification significantly reduces "false successes", but verification itself can misjudge; for critical tasks, write executable checks in `done_when`/the task description, e.g. "run `pytest` and the exit code is 0".
- Model speed is about 3~4 tok/s, so long tasks require patience; the UI continuously shows the current phase and elapsed time.
- Only sequential execution is supported; parallel subtasks are not yet available.

## Testing

```bash
python3 -m unittest discover -s tests -v
```

The tests do not access Ollama and cover planning JSON parsing, recursive splitting, verification integration, path escapes, and dangerous command blocking.
