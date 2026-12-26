# Sarathi

<p align="center">
  <img src="docs/assets/sarathi-wheel.png" alt="Sarathi orchestration wheel" width="220" />
</p>

Sarathi is a local-first AI delivery cockpit for software teams. It gives AI
agents a governed lifecycle for planning, building, verifying, reviewing, and
learning, then exposes that same work through the CLI, terminal UI, web cockpit,
Electron desktop shell, MCP server, and Python API.

The core idea is simple: one local Sarathi service owns state, policy, evidence,
and approvals. Every surface is a client over that same source of truth.

```text
                 Local Sarathi service
              HTTP API + SQLite + policy runtime
                            |
        +-------------------+-------------------+
        |                   |                   |
      CLI/TUI           Web cockpit       Electron shell
    sarathi ...          web/ SPA           desktop/
        |
      MCP server + Python API integrations
```

**CLI/TUI service awareness.** When the local service is running
(``~/.sarathi/service.json`` is present and reachable), ``sarathi run``,
``sarathi status``, ``sarathi log``, ``sarathi list``, and the TUI data
layer automatically route through the service — creating PRD/AC task drafts
and reading live service state. When the service is unavailable, every
surface falls back transparently to the existing in-process engine and
local JSON persistence.  No flag or environment variable is needed.

## Why Sarathi Exists

AI coding tools are powerful, but most runs are still loose conversations:
unclear context, unclear permissions, unclear evidence, unclear handoff.
Sarathi wraps those runs in a harness:

- policy packs declare context, commands, providers, review rules, escalation,
  permissions, and workflow patterns before execution starts
- tasks move through a fixed lifecycle from route to learn
- complex work can fan out into task graphs with approvals and evidence
- provider calls record usage, artifacts, diffs, review traces, and handoffs
- policy proposals are generated from measured execution data, not vibes

Sarathi works without cloud services. NCP ships as the local context-management
path, and optional MCP clients layer on top of the local runtime.

## Surfaces

| Surface | Command or path | Use it for |
| --- | --- | --- |
| CLI | `sarathi` | Init projects, validate policy, run tasks, inspect status, resume, review proposals, list recipes, attach/fork sessions |
| TUI | `sarathi tui` or `sarathi dashboard` | Chat-first terminal workflow with live task dashboard, phase logs, approvals, and proposal review |
| Chat | `sarathi chat` | Inline terminal REPL for free-form chat with agent CLIs |
| Web cockpit | `web/` served by the local service or Vite | Dashboard, Needs You, Task Studio, History, Agents, Knowledge Center, Wiki, Proposals, Skills, Usage, Settings |
| Local desktop stack | `sarathi desktop` | Starts the Python service and Vite web UI together for development/local use |
| Electron shell | `desktop/` | Native wrapper that loads the service-hosted web cockpit and can build a macOS `.dmg` |
| MCP server | `sarathi-mcp` | Lets MCP clients run tasks, inspect status/logs/history, and manage policy proposals |
| Python API | `src.*` | Embed the engine, harness config, scheduler, roles, and runtime helpers in scripts or tests |

## Install

Sarathi targets Python 3.11+.

### One-line installer

The installer creates an isolated virtual environment under `$SARATHI_HOME`
(default `~/.sarathi`) and installs the CLI plus desktop launcher.

```bash
curl -fsSL https://raw.githubusercontent.com/kulkarni2u/Sarathi/main/scripts/install.sh | bash
```

Preview without changing anything:

```bash
curl -fsSL https://raw.githubusercontent.com/kulkarni2u/Sarathi/main/scripts/install.sh | bash -s -- --dry-run
```

### Install from GitHub

```bash
python3 -m pip install "git+https://github.com/kulkarni2u/Sarathi.git"
```

### Developer install

```bash
git clone https://github.com/kulkarni2u/Sarathi.git
cd Sarathi

python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -e ".[tui,mcp,dev]"
```

For a guided local setup after install:

```bash
sarathi setup
```

Useful extras:

| Extra | Installs |
| --- | --- |
| `tui` | Textual/Rich terminal UI dependencies |
| `mcp` | MCP server dependency |
| `dev` | Test and formatting tools |

## Quick Start

Initialize Sarathi in a project:

```bash
cd /path/to/your/repo
sarathi init .
sarathi validate ./policy-pack --verbose
```

Run a governed task:

```bash
sarathi run "Fix the failing checkout test" --policy-pack ./policy-pack
```

See the lifecycle without dispatching:

```bash
sarathi run "Add OAuth2 authentication" --policy-pack ./policy-pack --dry-run
```

Open the terminal cockpit:

```bash
sarathi tui
```

Start the local service plus WebUI dev stack:

```bash
cd /path/to/Sarathi
cd web && npm install
cd ..
sarathi desktop
```

Build and serve the web cockpit from the Python service:

```bash
cd web
npm install
npm run build
cd ..
python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765
```

Then open `http://127.0.0.1:8765/`. The service injects the browser runtime
config through `/sarathi-runtime.js`, including the local bearer token.

## CLI

The CLI is the fastest way to bootstrap and inspect work.

```bash
sarathi setup                          # guided TUI/WebUI/NCP/Desktop setup
sarathi init .                         # create policy-pack and local repo wiki
sarathi init . --no-wiki               # skip generated .sarathi/wiki output
sarathi validate ./policy-pack         # validate required policy files
sarathi validate ./policy-pack -v      # include detailed validation results

sarathi run "Add search filters"       # auto-discover policy-pack when possible
sarathi run "Add search filters" --dry-run
sarathi run "Refactor auth" --complexity high
sarathi run "Compare providers" --recipe policy-pack/RECIPES/debate

sarathi status <task_id>
sarathi watch <task_id>
sarathi resume <task_id>
sarathi list
sarathi log <task_id>

sarathi proposals
sarathi proposals --accept <proposal_id> --policy-pack ./policy-pack
sarathi proposals --reject <proposal_id> --reason "Already covered"
sarathi proposals --rollback <proposal_id> --policy-pack ./policy-pack
                                       # restore the pre-accept text; --force if the file changed since

sarathi reuse
sarathi agents
sarathi recipes
sarathi attach <share_token> --role observer
sarathi fork <session_id>

sarathi autoresearch register --hypothesis "..." --prediction "..." --tier MICRO \
  --method "..." --quality-gate "..."
sarathi autoresearch evidence <experiment_id> --summary "..." --metric key=value
sarathi autoresearch verdict <experiment_id> --verdict confirmed --summary "..."
sarathi autoresearch list
```

Running `sarathi` with no subcommand prints the local home screen, including
service discovery status when a Sarathi service is already running.

## Terminal UI

`sarathi tui` is a chat-first terminal interface backed by the same task state as
the CLI and service.

```bash
python3 -m pip install -e ".[tui]"
sarathi tui
sarathi tui --workspace /path/to/repo
sarathi tui --task <task_id>
```

![Sarathi terminal UI chat view](docs/assets/tui-chat.svg)

![Sarathi terminal UI task dashboard](docs/assets/tui-tasks.svg)

What it supports:

- centered chat prompt that docks into an ongoing conversation
- provider chat through service-connected SDK/API providers, OpenAI-compatible
  gateways, or `claude`/`opencode`/`codex` CLIs on PATH
- `/run <task>` to launch a governed task with recent chat context
- `/cd [path]` to switch active workspace/repo
- `/init [path]` to create a policy pack from inside the TUI
- `/providers` to inspect service-managed provider health and local CLI fallbacks
- `/connect <provider> [key=value ...]` to test, save, and select a provider;
  gateways use `type=gateway base_url=... model=... api_key_env=ENV_NAME`
- `/model [name]` to show or switch the provider used for chat
- `/context <task_id>` to attach task status to the conversation
- `/tasks`, `/clear`, `/cancel`, `/help`, and `/quit`
- `Ctrl+T` to switch between chat and task dashboard

The task panel monitors `.sarathi/tasks`, phase transitions, graph state,
escalations, and proposal review. Cancellation is cooperative: tasks stop at the
next phase boundary and can be resumed later.

Provider credentials are referenced by environment-variable name and are not
accepted as raw TUI arguments. Export the variable before starting the Sarathi
service so the service process inherits it. If the service is offline, native
CLI providers remain available directly from `PATH` for the current TUI session.

## Web Cockpit

The WebUI is a Vite/React cockpit under `web/`. It consumes the local service API
and uses the same projections as the other clients.

Top-level routes today:

- Dashboard
- Needs You
- History
- Agents
- Knowledge Center
- Wiki
- Proposals
- Skills
- Usage Stats
- Settings
- Manage Workspace
- Task Studio (`/task/:id`)

Screenshots from the local WebUI:

![Sarathi WebUI dashboard](docs/assets/screenshots/webui-dashboard.png)

![Sarathi WebUI task studio](docs/assets/screenshots/webui-task-studio.png)

![Sarathi WebUI knowledge center](docs/assets/screenshots/webui-knowledge.png)

For WebUI development:

```bash
cd web
npm install
npm run dev
```

For the normal same-origin app path, build `web/dist` and run the Python service:

```bash
cd web
npm run build
cd ..
python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765
```

API documentation is served by the same service:

```text
http://127.0.0.1:8765/docs
http://127.0.0.1:8765/openapi.json
```

## Desktop

There are two desktop-related pieces.

`sarathi desktop` starts the local Python service and the Vite WebUI together.
It writes a temporary runtime config script so the browser app knows the service
base URL and bearer token.

```bash
sarathi desktop

# Useful dev options:
sarathi desktop --service-port 0 --vite-port 0
sarathi desktop --service-only
sarathi desktop --ui-only --service-port 8765 --token <token>
sarathi desktop --print-config
```

The Electron shell lives in `desktop/`. It opens the service-hosted cockpit in a
native window and can package a macOS artifact.

```bash
cd web
npm install
npm run build

cd ../desktop
npm install
npm start
npm run dist:mac
```

The Electron packaging path currently expects Node.js 22.12+ and a host Python
3.11+ runtime with Sarathi importable. It does not bundle a standalone Python
runtime yet.

## Local Service

The service is the shared state layer for the CLI, TUI, WebUI, desktop shell, and
MCP integrations.

```bash
python3 -m src.service --db ~/.sarathi/sarathi.db --port 8765
```

It provides:

- HTTP JSON API under `/api/...`, with same-origin aliases for the WebUI client
- same-origin static hosting for `web/dist`
- `/sarathi-runtime.js` runtime config injection
- SSE event replay for live views
- SQLite-backed workspaces, projects, tasks, sessions, approvals, dispatches,
  evidence, reviews, handoffs, proposals, and usage stats
- service discovery in `~/.sarathi/service.json` with `0600` permissions

The local API is bearer-token protected. In the default single-user mode, the
shared service token is enough. Setting `SARATHI_AUTH_ENABLED=1` enables per-user
tokens while still allowing the service admin token.

## MCP Server

Expose Sarathi to MCP clients:

```bash
python3 -m pip install -e ".[mcp]"
sarathi-mcp
```

Register with Claude Code:

```bash
claude mcp add sarathi -- sarathi-mcp
```

The server exposes task execution, status, resume, history/log inspection,
policy validation, and proposal review tools.

## Policy Packs

`sarathi init .` creates or reconciles a project policy pack:

```text
policy-pack/
  commands.md
  complexity.md
  conventions.md
  escalation.md
  model-routing.md
  notifications.md
  permissions.md
  review.md
  skills.md
  task-tracking.md
  workflow-patterns.md
```

It also generates local bootstrap artifacts, including a deterministic
`.sarathi/wiki` repo map unless `--no-wiki` is passed. The generated wiki is
local and model-free.

### Importing Policy Packs

Use `sarathi init . --from <source>` to bootstrap a policy pack from an existing pack
instead of generating defaults. Sources can be:

- **Local directory**: `sarathi init . --from ./path/to/pack`
- **Recipe name**: `sarathi init . --from bakeoff` (uses an installed recipe)
- **Git URL**: `sarathi init . --from https://github.com/user/repo` (clones and extracts pack)

Missing standard files are filled with generated defaults, so partial packs still
yield complete, valid ones. Pass `--force` to overwrite an existing non-empty pack.

Policy files control:

- what commands can run during verification
- how tasks are classified and escalated
- which providers are used
- provider-native permission config for Claude, Codex, and OpenCode
- review gates and handoff rules
- reusable workflow patterns such as fanout, judge, and loop gates

Provider permissions are declared in `policy-pack/permissions.md` as
`read_only`, `read_write`, and `full` grants. Sarathi writes native config files
for supported CLIs and refreshes them from the current permission mode before
dispatch. Runtime permission bypass flags are not used.

## Providers

Sarathi can run with the built-in local provider, native CLI providers, SDK
providers, or custom command-backed providers.

Common routing shape:

```yaml
# policy-pack/model-routing.md
provider: claude
providers:
  local: {}
  claude:
    type: command
    command: "python3 -m src.runtime.providers.cli_bridge --provider claude --path /path/to/claude --workspace-root ."
    timeout_seconds: 300
  codex:
    type: command
    command: "python3 -m src.runtime.providers.cli_bridge --provider codex --path /path/to/codex --workspace-root ."
    timeout_seconds: 300
  opencode:
    type: command
    command: "python3 -m src.runtime.providers.cli_bridge --provider opencode --path /path/to/opencode --workspace-root ."
    timeout_seconds: 300
```

Set a longer dispatch timeout for real provider calls when needed:

```bash
export SARATHI_DISPATCH_TIMEOUT=300
```

Provider dispatch evidence can include usage, session IDs, workspace deltas,
review traces, diff traces, spec traces, retry context, and recovery
classification. The review phase uses structured evidence when available instead
of treating a provider response as blanket proof.

### Adding a native CLI provider

The four shipped native CLI providers (`claude`, `codex`, `opencode`,
`copilot`) are declared, not hardcoded: `src/runtime/providers/registry.py`
defines a `NativeProviderSpec` dataclass capturing everything the rest of the
codebase used to branch on per provider — dispatch function, prompt
transport, permission modes and writer, version/auth probes, TUI chat
support, and fallback priority. `cli_bridge.py`, `service/providers.py`,
`preflight.py`, `tui_data.py`, and `harness.py` all consult
`registry.get_spec()` / `registry.all_specs()` instead of listing provider
names.

Adding a new agentic CLI (cursor-agent, gemini-cli, amp, ...) means building
one `NativeProviderSpec` and calling `register_spec` — no other file needs to
change. See `tests/test_provider_registry.py` for a worked example that
registers a throwaway fifth provider and proves it flows through the
dispatch chain, the permission-writer wiring, the preflight version probe,
and the TUI chat provider list.

**Copilot status**: `gh copilot` is registered but marked experimental —
its `permission_writer` is `None` because the CLI exposes no non-interactive
permission/config surface (no config file it reads, no flag to pre-approve
tool use before a run, unlike claude's `settings.json`, codex's
`config.yaml`, or opencode's `opencode.json`). It is also excluded from the
TUI chat provider list (`tui_chat_support=False`): `gh copilot -p` is a
one-shot suggestion command, not a session-oriented chat CLI, so it has no
resumable session id or streaming output shape. Both facts are documented on
its spec (`permission_writer_unavailable_reason`) and surfaced in the
service catalog's `degraded_reason` for the desktop UI.

## Slack Socket Mode

Sarathi's Slack integration is outbound-only Socket Mode. It does not expose
Slack callback routes, accept request URLs, use incoming webhooks, or require a
tunnel. The shared workspace invite URL is never parsed or persisted.

Install the optional transport:

```bash
python3 -m pip install -e '.[slack]'
```

In your Slack app, enable Socket Mode, create an app-level token with
`connections:write`, subscribe the bot to message events, and grant the bot
the command, message-read, and `chat:write` scopes needed by your selected
channels. Install the app to the workspace and invite it only to allowlisted
channels.

Set configuration through environment variables. Do not place token values in
source files, CLI arguments, logs, or Sarathi storage:

```bash
export SARATHI_SLACK_APP_TOKEN
export SARATHI_SLACK_BOT_TOKEN
export SARATHI_SLACK_TEAM_ID
export SARATHI_SLACK_CHANNEL_IDS
export SARATHI_SLACK_APPROVER_IDS
export SARATHI_SLACK_WORKSPACE_ID
sarathi-slack --db .sarathi/sarathi.db
```

`SARATHI_SLACK_CHANNEL_IDS` and `SARATHI_SLACK_APPROVER_IDS` are comma-separated
allowlists. Every envelope must match the configured team, channel, actor, and
task thread before state can change. Human text is normalized, bounded, checked
for prompt-injection and secret-extraction patterns, and carried to providers
only as typed `untrusted_external` data behind a fixed Sarathi-owned security
preamble.

No live connection is made by the test suite; Socket Mode and Web API clients
are injected fakes. Starting `sarathi-slack` is the only operation that opens
the outbound Slack connection.

## Verification Commands

By default, Verify does not execute shell commands and reports the phase as
`unverified`. To run the `test.command` declared in `commands.md`:

```bash
export SARATHI_EXEC_COMMANDS=1
export SARATHI_WORKDIR=/path/to/repo
export SARATHI_COMMAND_TIMEOUT=600
sarathi run "Run the real test gate" --policy-pack ./policy-pack
```

To run commands inside a local container sandbox:

```bash
export SARATHI_SANDBOX=docker

# Or:
export SARATHI_SANDBOX=podman

# Optional when the binary is not on PATH:
export SARATHI_SANDBOX_RUNTIME=/path/to/docker-or-podman
```

## Lifecycle

Every standard task walks the same outer phase chain:

```text
ROUTE -> BRAINSTORM -> PLANNING_ADVISOR -> PLAN -> BUILD -> VERIFY
      -> REVIEW -> TASK_TRACKING -> RISK_CHECK -> ELEGANCE -> PHASE_LOG -> LEARN
```

The outer order is fixed and auditable. Low and medium tasks skip
`PLANNING_ADVISOR`. A phase can still pause for approval or redirect via an
explicit override.

Inside that outer lifecycle, PLAN can generate a task graph. BUILD and the
service scheduler can execute graph units with patterns declared in
`workflow-patterns.md`:

| Pattern | Purpose |
| --- | --- |
| `classify_and_act` | Route work to typed downstream branches |
| `fanout_and_synthesize` | Run multiple branches and merge results |
| `adversarial_verification` | Use independent verifier nodes |
| `generate_and_filter` | Generate multiple candidates, score, then keep the best |
| `loop_until_done` | Retry until a stop condition or max iteration limit |

Example:

```yaml
patterns:
  classify_and_act: { enabled: true }
  fanout_and_synthesize: { enabled: true, max_branches: 3 }
  adversarial_verification: { enabled: true, verifier_count: 2, pass_threshold: 2 }
  loop_until_done: { enabled: true, max_iterations: 5 }
```

The service can also auto-schedule ready graph nodes when policy allows it:

```yaml
graph_execution:
  auto_schedule_ready_nodes: true
```

## Harness Engine

Sarathi compiles a `HarnessConfig` during ROUTE. That artifact pre-declares:

- task class
- context scope
- permission scope
- primary agent binding
- assembly mode
- role plan with policy-selected domain subroles
- quality targets
- cost/latency signals

Example:

```python
from src.harness import HarnessConfig
from src.task_class import TaskClass

hc = HarnessConfig.from_task_class(TaskClass.CODEGEN_PATCH, task_id="task-001")
print(hc.context_scope)
print(hc.permission_scope)
print(hc.primary_agent.agent_id)
print(hc.role_plan)
print(hc.quality_signals)
```

Role subroles are extensible overlays declared in `policy-pack/skills.md`.
They preserve Sarathi's stable lifecycle roles while letting ROUTE mark the
specialist lens a task needs, such as `security_review`, `data_migration`, or a
project-defined domain review.

Sarathi measures outcomes after execution:

```python
from src.harness import measure_outcome

outcome = measure_outcome(task, harness_config)
print(outcome.quality_signals)
print(outcome.token_cost_actual)
print(outcome.latency_ms)
print(outcome.agent_used)
```

Signals are extracted from real artifacts where available: verify command
results, review verdicts, dispatch usage, recovery markers, and phase evidence.
The Learn phase feeds those outcomes into policy proposal generation.

A proposal is generated when a signal degrades by more than the configured
threshold against that task class's baseline. The baseline is the mean of recent
values, persisted in `.sarathi/evolve_baselines.json`, so it carries across runs.
Tune this in the `learn_evolve` block of `escalation.md`:

```yaml
learn_evolve:
  deviation_threshold: 0.1       # relative to the baseline's size
  baseline_window: 20            # values averaged per task class and signal
  baseline_min_samples: 1
  failure_outcomes: [fail, escalate]
  post_accept_min_outcomes: 5    # see NCP Integration
  post_accept_gate_ratio: 0.9
```

## NCP Integration

Sarathi is moving to an **NCP-first context path**. Native adapters still work, but a workspace initialized with NCP becomes the preferred/default runtime for context assembly, memory, artifact storage, whispers, and token/cost tracking.

NCP (Neural Context Protocol) runs as a local sidecar. In direct mode, Sarathi talks to it through the project-local `.ncp/run.py` bridge created by `sarathi init --ncp`.

- **Persistent cross-session memory** — agents recall findings from prior runs
- **Cross-agent whispers** — with `--ncp-router`, FANOUT, CLASSIFY and JUDGE signals go only to their target node within that task (direct mode; MCP mode sends them but does not read them back)
- **Pattern-aware context** — SYNTHESIZE and JUDGE nodes fetch sibling outputs automatically
- **Pipeline cost tracking** — per-node token spend logged back to NCP
- **Outcome feedback** — LEARN records each task's measured result in NCP and credits the chunks the task read and wrote, so NCP raises or lowers their trust
- **Improvement records** (direct mode) — policy proposals are kept as NCP improvement attempts, and each new one carries the earlier attempts at the same problem

### Learning from outcomes

A task counts as a failure if a phase fails or escalates, a rollback happens, or
a VERIFY command fails. The set of failing phase outcomes is
`failure_outcomes`. A result backed by a real VERIFY command counts at full
weight; anything else counts at half.

In direct mode, Sarathi also checks accepted proposals. Once enough tasks of the
proposal's task class have run before and after acceptance, it compares success
rates. If the rate falls below `post_accept_gate_ratio` times the earlier rate,
LEARN reports the regression with a rollback command. Sarathi never rolls back
on its own.

### Setup

NCP is available on PyPI — **[kulkarni2u/neural-context-protocol](https://github.com/kulkarni2u/neural-context-protocol)**

```bash
# Install Sarathi from GitHub; NCP (>=1.9.7,<2.0) is included as a Python dependency
python3 -m pip install "git+https://github.com/kulkarni2u/Sarathi.git"

# Or, from a local checkout
python3 -m pip install -e .

# Bootstrap NCP into your project:
# - .ncp/config.toml
# - .ncp/run.py direct bridge
# - .ncp/WELCOME.md
sarathi init --ncp

# Run normally; Sarathi auto-detects the NCP bridge
sarathi run "task description"

# Force NCP and fail if it is unavailable
sarathi run --ncp "task description"

# Opt out for a run and use native adapters
sarathi run --no-ncp "task description"
```

Sarathi auto-detects NCP only when `.ncp/config.toml` and an executable `.ncp/run.py` are present and the bridge answers `status`. A config-only `.ncp/` directory is treated as not ready, so Sarathi uses native adapters instead of announcing a false NCP runtime.

After upgrading Sarathi, run `sarathi init` again. It upgrades a `.ncp/run.py`
bridge generated by an earlier release (the old copy is kept as `run.py.bak`).
Improvement records and targeted whispers need the current bridge.

Transport options:

- `--ncp-mode direct`: fork `.ncp/run.py` as a subprocess
- `--ncp-mode mcp`: send JSON-RPC to an NCP server endpoint
- `--ncp-router`: enable whisper-based cross-phase signaling

## Python API

After installation, import from the `src` package:

```python
from src.engine import Engine, TaskContext, Complexity, Phase

engine = Engine(policy_pack_path="./policy-pack", enforce_preflight=True)
task = engine.run_task("Add user authentication", complexity=Complexity.MEDIUM)
print(task.task_id)
```

Runtime role helpers expose the Sanskrit-inspired agent registry:

```python
from src.runtime import get_agent_role, list_agent_roles

planner = get_agent_role("planner")
roles = list_agent_roles()
```

## Live Provider Tests

`tests/live/` exercises real provider CLIs end to end. It is opt-in because it
can make billed API calls.

```bash
SARATHI_LIVE_TESTS=1 python3 -m pytest tests/live -q
```

Each provider test skips if the provider CLI is not on PATH. The suite validates
Sarathi integration behavior: envelope parsing, usage capture, cost/session
artifacts, workspace delta measurement, and resume continuity.

## Repository Layout

```text
Sarathi/
  src/                 Python CLI, service, engine, runtime, policy, TUI, MCP
  web/                 Vite/React web cockpit
  desktop/             Electron shell and packaging config
  policy-pack/         Example policy packs and workflow recipes
  skill/               Portable Sarathi skill pack for agent hosts
  docs/                Design notes, OpenAPI spec, integration docs
  tests/               Unit, service, UI-contract, integration, and live tests
```

## Companion Skill Pack

The repo includes a portable skill pack for agent hosts:

- `skill/SKILL.md`
- `skill/sarathi-init.md`
- `skill/sarathi-implementer-prompt.md`
- `skill/reference/`
- `skill/policy-pack/`

Published source and wheel builds carry the companion files so release artifacts
stay aligned with the repository layout.

## Development Checks

Useful local checks:

```bash
python3 -m pytest -q
python3 -m build --sdist --wheel

cd web
npm run typecheck
npm run build

cd ../desktop
npm run dist:mac
```

Run only the checks relevant to your change. Web and Electron commands require
the Node toolchain.

## Contributing

See [CONTRIBUTING.md](./CONTRIBUTING.md).

## License

MIT. See [LICENSE](./LICENSE).
