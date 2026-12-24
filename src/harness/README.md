# DaraOS harness runtime

A general agent runtime written to the group spec "Harness 架构与开发说明"
(2026-11-10): Main and Proactive roles share one TaskService, AgentRunner,
ToolGateway, Verifier and DeliveryService. It is developed next to the existing
hermes loop (`run_agent.py`), which it does not change.

This README is the agreement between the people working on the runtime. If a
rule here and the code disagree, fix one of them in the same PR.

## Status

| Module (spec section 2) | Interface | Implementation | PR |
|---|---|---|---|
| `contracts.py` shared types, task state machine | — | done | PR-A |
| `config.py` (env `DARAOS_HARNESS_*`) | — | done | PR-A |
| `interfaces.py` module Protocols (spec 5.2) | done | — | PR-A |
| `storage/` repositories | done | in-memory and PostgreSQL (`PgRepositories`, Alembic migrations through [the deployment head](../../docker/harness/README.md#database-head)), selected by `build_system` from `database_dsn` | PR-A / PR-B / Proactive Q1–Q3 / #36 |
| `tasks/` TaskService + worker | done | `python -m harness.worker`; PostgreSQL workers can claim tasks submitted by a separate API process | PR-C / PR-B (2b) |
| `app.py` wiring, permissions file | — | `build_system`, `HarnessSystem.lifespan`, `DARAOS_HARNESS_POLICY_FILE` | PR-C / PR-B (2b) |
| `trace.py` task timeline | — | done (`--trace`) | PR-C |
| `runtime/` AgentRunner, ModelAdapter, budget | done | done | PR-D |
| `context/` ContextBuilder | done | builds the task brief and restores checkpoint history with current instructions, permissions and additional inputs | PR-D / P1 |
| `tools/` ToolGateway, Policy, connectors | done | done (P0: `files.read`, `artifacts.read`, `artifacts.write`) | PR-E |
| `results/` ArtifactStore, Verifier | done | done (`FileArtifactStore`, `CapabilityVerifier` with `artifact_readable`, `required_sections`) | PR-E / PR-F |
| `agents/`, `capabilities/` profiles, capability packs | done (AgentRegistry) | done (Main profile, `document_draft@1`) | PR-F |
| `api/` tasks, approvals, reconciliation, SSE events, trace, artifacts | — | `python -m harness.api` with token auth, using PostgreSQL for separate workers or `--with-worker` in one process | PR-G / PR-B (2b) / P1 |
| P0 acceptance scenarios | — | passed on the integrated branch: real API/Worker + PostgreSQL scenarios and runtime/transaction boundary tests; [acceptance record](../../docs/plans/2026-11-17-harness-p0-acceptance.md) | PR-H / #22 |
| P1 R1: checkpoints, replay and expired leases | done | tool-step checkpoints, `ResumingContextBuilder`, original-key replay and expired-lease recovery | #27 |
| P1 R2 approvals and input recovery | done | find pending actions, decide by request hash and resume a task waiting for input by version | #36 / R2b |
| P1 R3: reconciliation and manual decisions | done | Reconcile uncertain side effects, record the decision and settle reservations atomically, and expose cancellation cleanup through the API | #28 |
| P1 R4 approved Feishu messages | done | `feishu_message@1` sends text to an allowed recipient and verifies a message receipt | R4 |
| P1 S1 scheduled recovery | done | `Scheduler.tick` runs recovery for Main and Proactive tasks | #26 |
| `delivery/`, ProactiveController, subscriptions (P2) | done for Q1–Q3 | trusted events/subscriptions, rules-only admission, scheduler, verified data cards, inbox and Main handoff; [runbook and acceptance](../../docs/plans/2026-11-17-proactive-agent-implementation.md) | `feat/proactive-agent` |

## Who does what

Each row has exactly one owner. A module that is not the owner does not do it.

| Responsibility | Owner | Not |
|---|---|---|
| Change task status | `TaskRepository` owns lifecycle transitions, including `release_reconciliation` for empty waiting tasks. `ActionRepository.decide` may requeue a waiting task when it settles the last unresolved side effect. Both repositories write the status event in the same transaction. | Runner, Gateway, API |
| Attempt lifecycle (`worker_id`, lease, profile/capability versions, `ended_at`, `exit_reason`) | `TaskRepository.claim` / `commit` | Runner |
| Attempt run record (`model_version`, `context_ref`) | Runner, via `TaskRepository.record_run` (spec 3: "Runner 提交运行记录") | TaskService, ModelAdapter |
| Choose `agent_role`, `run_lane`, trigger | Trusted entry (API, ProactiveController) via `TaskOrigin` | `TaskRequest`, the model |
| Set `deadline` | `TaskRepository.claim`, on the first claim; later claims keep it | Runner, API |
| Assemble the model input | `ContextBuilder` | Runner |
| Reserve and settle **model** usage | Runner: `UsageRepository.reserve` before each call, `settle` after | ModelAdapter, `commit` |
| Reserve **tool** usage | ToolGateway reserves at registration for new local calls and after approval for external side effects. | Runner, Connector |
| Generate `logical_key` | Runner, from the durable step number (`step-<n>.<call>`, counted over the whole task, never the attempt ID) | the model, Gateway |
| Check grants and approvals | ToolGateway (`tools/policy.py`) | Runner, Connector |
| Call external services | Connector, only from an `AuthorizedCall` | anything else |
| Write `model_call`, `context_built` and `budget_reminder` events | Runner | ModelAdapter |
| Write `tool_action` events, update `actions` | ToolGateway | Runner |
| Write `task_created` / `task_status_changed` events | The repository that creates the task or changes its status, in the same transaction | Runner, Gateway, API |
| Decide passed / failed / inconclusive | Verifier | the model, Runner |
| Store content | ArtifactStore (file first, then row); everyone else keeps refs | database rows, events |

## Rules the code follows

- Status changes follow `contracts.TASK_TRANSITIONS` (spec 4.3).
- A task becomes `succeeded` only with a passed verification of the same
  `result_ref`; `failed` keeps the artifacts made so far.
- `Limits` accumulate over the whole task; a new attempt does not reset usage
  or the deadline. Each charge is reserved then settled once per `call_id`.
- Every read by ID also checks `scope_id`.
- Model, tool and network calls never run inside a storage transaction.
- Secrets never appear in task arguments, events, logs or model context; only
  credential references do.

## How to add to this

**Where a new type goes**
- Used by one module only: put it in that module.
- Used across modules, or stored in a table: `contracts.py`.

**Changing shared files.** `contracts.py`, `interfaces.py` and
`storage/repositories.py` are what everyone builds on. A change to them goes
in its own small PR, separate from feature work, and is merged first; other
branches rebase onto it. Adding an optional field is fine; renaming or
removing one needs the other people working on the runtime to agree in that
PR.

**A new storage implementation** must pass `tests/harness_runtime/unit/test_repositories.py`:
add it to the `repos` fixture params.

**Tests** live in `tests/harness_runtime/{unit,integration,scenarios}`. Not
`tests/harness`: several older tests put `tests/` on `sys.path`, and a
`tests/harness` package would hide `src/harness`. Async test modules need
`pytestmark = pytest.mark.asyncio` (the repo runs pytest-asyncio in strict
mode). Database tests carry the `integration` mark so the default run skips
them.

## Where this differs from the spec

**Fields and types the spec does not have.** Added in the first version so the
tables do not change later; most come from review comments on the spec.

| Field / type | Why |
|---|---|
| `Action.read_only` | The Verifier can replay read-only calls to check numbers in a conclusion |
| `EventType.MODEL_CALL` + `ModelCallRecord` | Exact model input/output per call, for trajectory export and training data |
| `EventType.BUDGET_REMINDER` + `BudgetReminderRecord` | Reminders before the budget runs out are part of the trajectory |
| `EventType.CONTEXT_BUILT` + `ContextBuiltRecord` | Size of each part of every model input (system, task brief, history, tool results, reminders, tool specs), so a costly call can be explained from events alone |
| `ContextBundle.injected_materials` + `InjectedMaterial` | Short (~100 token) pointers to background results for Main (P2) |
| `AdmissionDecision` | Proactive admission decisions with policy version, input snapshot and later label (P2); it is also the per-(subscription, event) dedup record, so there is no separate `SubscriptionEvent` |
| `Subscription` | A standing goal: trigger (event filter or schedule), capability, limits, delivery mode, result TTL and the resources it may read (P2) |
| `NoticeRequest` / `NoticeReservation` | Asking to tell the user: cross-channel dedup key and a user-level quota checked atomically; reserved / already reserved / suppressed (P1/P2) |
| `OutboxItem` / `DeliveryOutcome` | Queued delivery and what one attempt established; only DELIVERED carries a receipt (P1/P2) |
| `Approval` / `Grant` | An approval records the owner's decision for an action ID and request hash. Tool grants come from the role and user whitelists. |
| `MemoryRecord` | Versioned fact / preference / result with CONFIRMED vs CANDIDATE; text lives in ArtifactStore (P2) |
| `UsageReservation` (`usage_records` table) | The spec asks for idempotent accounting per call ID but names no table |
| `Task.lease_epoch`, `Task.current_attempt_id` | Reject a stale worker by checking one row |
| `RemainingBudget.for_task` | One place that turns a task into its remaining budget, time included |

**Signatures that differ from spec 5.2** (the reason is in each docstring in
`interfaces.py`):

- `TaskService.create` takes `origin` as well, so the role comes from the caller.
- `TaskService.heartbeat` returns the task, so a worker sees a cancel request.
- `TaskService.get` and `request_cancel` are added for the API.
- `AgentRunner.run` takes `ExecutionContext` (lease + actor + grants) instead of the bare lease.
- `ArtifactStore.read` takes optional `offset` / `length` for paging.
- `AgentRunner.run` (implementation) takes an optional `lease_lost` callback:
  the Worker's heartbeat result, so the Runner stops when the lease is gone.
- `ModelAdapter.next_step` may take an optional `max_output_tokens`, so the
  Runner can keep the answer inside the remaining token budget. The Runner
  checks the signature; an adapter written to the spec's signature still works.
- `TaskRepository.record_run` / `get_attempt` are added so the Runner can
  write the attempt's `model_version` and `context_ref` (spec 3).

**Runner behaviour the spec does not spell out** (PR-D):

- The model ends its work by calling `submit_result` (or answering in plain
  text); the adapter turns that into a `candidate_result` step. It never
  reaches ToolGateway.
- Wrap-up turn: `BudgetReminderConfig.reserve_model_calls` (default 1) model
  calls are kept for returning the result. On that turn only `submit_result`
  is offered. Set it to 0 to turn this off.
- New model-step numbers continue across attempts, counted from earlier
  `model_call` events. Checkpoint replay uses the original tool-call keys
  and step number, without reusing a model-usage `call_id`.
- `inconclusive` verification ends in `waiting` / `input` without
  `result_ref` (decided 2026-11-12: spec 6.3 "待确认结果" means the user
  confirms); `failed` ends the task (no repair rounds, spec 6.3).
- A model call that got an HTTP error is released; one that got no answer
  (timeout) is charged at the reserved amount. Retryable failures are tried
  again up to `model_retries` times in a row, inside the same budget.

## Tool gateway

`tools/gateway.py` follows the five steps of spec 6.2 for every call:

1. **Same key seen before?** Same `logical_key` with other arguments raises
   `ActionConflict`; an earlier success is reused without running the tool
   (same `action_id`, stored summary and artifacts); an earlier `unknown`
   is answered `unknown` again, never re-run blindly.
2. **May it run?** Current lease (else `StaleLease`), no cancel request, not
   past the deadline, known tool, permission check, arguments valid against
   the tool's `input_schema`, file paths inside the allowed directories and
   `RECIPIENT_ARGS` targets inside the deployment and user whitelists.
   Refusals here return `denied` (or `failed` for bad arguments) with no
   `action_id` and charge nothing.
3. **Register the action.** Calls with external side effects wait for a valid
   approval before reserving tool budget. Other new calls reserve at registration.
4. **Run the connector** with an `AuthorizedCall`. Just before running, the
   task is read again: a cancel that arrived after step 2 still stops the call
   (spec 4.4), releasing the reservation. The call is bounded by the task
   deadline. A crash or timeout in a read-only connector is `failed`; in any
   other connector it is `unknown` (a timeout does not mean it did not run).
5. **Settle and record**: usage is settled (an `unknown` keeps its
   reservation), the action gets its status, `args_ref` / `result_ref`, and a
   `tool_action` event is written.

**Permissions** (`tools/policy.py`, decided in the review of #12). Two
whitelists from config stand in for the grants table:

| Layer | Keyed by | Says |
|---|---|---|
| Role whitelist | `AgentProfile.tool_policy_ref` | which tools this kind of agent may call (the floor) |
| User whitelist | `scope_id` → role → `UserGrant` | which of those tools this user allows, and which directories `files.read` may read |
| Capability | `Task.capability_ref` | which tools the pack needs (narrows only) |
| Deployment | `disabled_tools` in the permissions file | tools the operator turned off for everyone (spec 7, the fourth layer) |

A call is allowed only by the intersection; a user entry can only narrow its
role list, and a scope without an entry gets nothing. Files named in a
task's `input_refs` get no exemption: whoever creates a task chooses its
`input_refs`, so they must sit in the user's directories like any other path
(review of #16). Paths are resolved first, so `../` and symlinks out of a
directory are refused. `PolicyToolCatalog` gives ContextBuilder exactly the
allowed tools, so the model never sees a tool it may not call.

**Connectors**

| Tool | Read-only | Notes |
|---|---|---|
| `files.read` | yes | text only, 5 MB cap, line paging; a page over 6,000 chars is stored as an artifact and returned as a preview plus its ID |
| `artifacts.read` | yes | this scope's artifacts, text / JSON only, line paging |
| `artifacts.write` | no | writes a named artifact of this task; no outside side effects |
| `feishu.send_message` | no | sends approved text through `tools/connectors/feishu.py`; the receipt is the Feishu message ID |

For Feishu, `RECIPIENT_ARGS` identifies the pair `receive_id_type:receive_id`.
Set `DARAOS_HARNESS_FEISHU_ALLOWED_RECIPIENTS` to comma-separated pairs. An empty
deployment list denies every recipient. A user's optional `recipients` list under
`users.<scope>.<role>` can narrow this list further. An empty user list denies all.
The Gateway checks the pair before registering an action, requesting approval or reserving budget.

The connector reads credentials at request time from the environment variables
named by `DARAOS_HARNESS_FEISHU_APP_ID_ENV` and `DARAOS_HARNESS_FEISHU_APP_SECRET_ENV`
(defaults `DARAOS_HARNESS_FEISHU_APP_ID` and `DARAOS_HARNESS_FEISHU_APP_SECRET`).
`DARAOS_HARNESS_FEISHU_BASE_URL` defaults to `https://open.feishu.cn`, and
`DARAOS_HARNESS_FEISHU_TIMEOUT_SEC` defaults to 10 seconds and accepts finite
values greater than zero and at most 60 seconds.

#### Website sign-in with Feishu

Serve the frontend and the Harness API on the same origin, proxying
`/api/harness/*` to the API with the prefix stripped and the original Host
preserved. In the Feishu application's Security Settings, register the exact
callback `<origin>/api/harness/auth/feishu/callback`. The local frontend uses
`http://127.0.0.1:5187`. Use the public HTTPS origin on a hosted website.

For `python -m harness.api`, configure the following on the server:

- `DARAOS_LOGIN_FEISHU_APP_ID` and `DARAOS_LOGIN_FEISHU_APP_SECRET` for the website application.
- `DARAOS_LOGIN_FEISHU_ORIGIN` for the frontend origin.
- `DARAOS_LOGIN_FEISHU_DATABASE` for the private persistent SQLite file.
- Optional `DARAOS_LOGIN_FEISHU_BINDINGS` for administrator-verified existing accounts. Its JSON shape is
  `{"app_id":"cli_example","accounts":{"ou_example":{"scope_id":"existing-scope","actor_id":"existing-actor"}}}`.
  Verify the user's open ID for this particular Feishu application before mapping it.
  Configure mappings before enabling first sign-in. Other Feishu identities get their own stable scope with the deployment's default permissions.

The SQLite file stores both the pending OAuth flows and the authenticated sessions.
For one API process, use a private directory on a persistent local filesystem.
Multiple API processes on the same host may use the same local file with the same
service account, Feishu application, origin and account mapping. For multiple
hosts, send OAuth start, callback, session and logout requests and all API traffic
authenticated with that cookie to one configured Feishu login API on its host.
Independent files split the login flow and session state. This implementation has
no distributed OAuth session store. Keep the SQLite database on a local filesystem
for the login API.

Provision the directory before starting the service. On POSIX, set owner to the
service account, directory mode to `0700`, file mode to `0600`, and run the service
with `umask 077` so SQLite can create private journal files in that directory.
Apply the same owner and permissions to existing sidecars (`-journal`, `-wal` or
`-shm`, if present) and backups. On Windows use equivalent ACLs that restrict the
directory, database and sidecars to the service account. SQLite needs write
access to both the directory and database. The current application uses SQLite's
normal file creation behavior and does not set ownership or permissions itself.

The website sets an HttpOnly session cookie for 30 days. Logout revokes the
session on the server. Keep OAuth callback query strings out of proxy logs.
Robot delivery, its credentials and recipient verification are configured separately.

For a new Feishu user, copy the full account ID from **设置 → 个人信息 → 复制账号标识**.
To allow checks on public webpages, add this ID to the top-level `web_watch_accounts` list
in the Harness permissions YAML, then reload the API and scheduler with the same file.
Existing identities listed under `tokens` retain their webpage access. This grant only enables
webpage scheduling. Robot delivery and file access have their own permissions.

#### Account-managed Feishu robots

The account settings page keeps each user's verified application robots in PostgreSQL.
Upgrade to the current head (robot settings require at least `0012`) and give the API and scheduler the same stable
`DARAOS_HARNESS_ACTOR_MODEL_KEY` to encrypt saved credentials. See the
[credential backup and rotation procedure](../../docs/plans/2026-12-09-dara-web-integration.md#个人凭据密钥的备份与轮换).
Enable `DARAOS_HARNESS_FEISHU_AUTO_DISPATCH` on the deployment that delivers reminders.
An identity with a verified `tokens[].feishu_recipient` already has access. To provision
a new personal account for self-service, set `personal_feishu: true` on its dedicated
token entry in `DARAOS_HARNESS_POLICY_FILE` and allow the Proactive role to send
personal reminders. Leave this flag off for shared demo identities. The Proactive
grant for a self-service account without an existing recipient binding must omit
the optional `recipients` constraint. Existing deployment bindings retain their
recipient allow-list check.

In **设置 → 飞书**, the user enters their application's App ID, App Secret and their
own Feishu email or application-specific Open ID, then confirms the code in the
bot's private chat. Verification selects that robot for future reminders. Disconnect
keeps its record and credentials. Removing a robot clears its record and stops its
delivery. Availability checks read application status without sending a message.

Feishu has no read-only lookup by UUID. Replaying an accepted send with its
original UUID returns its receipt. If the original never arrived, replay can
deliver the message for the first time. Before replay the Gateway checks
cancellation, current tool and recipient grants, and the hash of the stored
arguments. Cancellation, revoked access or unusable arguments require manual
confirmation and generate zero Feishu HTTP requests. If a task is cancelled
with an `unknown` Feishu send, the Gateway blocks replay and the task stays
at `cleanup=pending_reconciliation`. Once the owner resolves the last
uncertain action via `POST /tasks/{id}/actions/{action_id}/resolve`,
cleanup changes to `done`.

Automatic replay stops at an action age of 55 minutes, allowing five minutes
of margin in Feishu's one-hour UUID window. The connector checks the clock
again after fetching a token. If approval takes 55 minutes or longer and the
subsequent send is uncertain, recovery goes directly to manual confirmation.
Missing creation time also requires manual confirmation.

A first send fails on a definitive rejection or a failed token exchange.
After an uncertain send, only an HTTP 200 response with code 0 and a nonempty
message ID confirms delivery. Any other reply or transport error during
replay leaves the prior delivery unknown.

The `feishu_message@1` result schema requires a summary, a named `receipt`
artifact and a cited receipt. The pack declares `required_checks: [feishu_receipt]`.
A create request that omits it from `acceptance.checks` receives HTTP 400
(`invalid_request`). The Verifier also runs this check for historical tasks
that omitted it. The cited ID must match both a successful Feishu send by
this task and the text of its receipt artifact.

**ArtifactStore** (`results/artifacts.py`, `FileArtifactStore`): content goes
to `<root>/<scope_id>/<sha256[:2]>/<sha256>` with an atomic write (temp file +
rename), then the `artifacts` row is added. Identical content is one file but
each `put` is its own artifact. `read` checks the scope through the repository
first, then re-checks the content hash (a changed file raises
`ArtifactIntegrityError`). `root` comes from `HarnessConfig.artifact_root`;
object storage can replace it behind the same interface. Tool arguments and
results are stored as trajectory artifacts (`task_id` empty, name
`<task_id>/tool_args/<key>` and `<task_id>/tool_result/<key>`), like the
Runner's model inputs.

## Verification, capability packs, profiles

**Capability packs** (`capabilities/`). One YAML file per pack, fixed per task
by `capability_ref` (`document_draft@1`); `resolve` returns that exact
version. A pack lists the tools it needs (fed to
`WhitelistPolicy.capabilities` via `CapabilityRegistry.tool_map()`; it can
only narrow), the checkers it offers, an optional `result_schema` for the
`CandidateResult`, the name of its deliverable artifact (`result_artifact`),
and instructions that ContextBuilder adds to the system prompt. Adding a
scenario means adding a pack and, if needed, connectors (spec 7).

**Verifier** (`results/verifier.py`, `CapabilityVerifier`). Which checks run
comes from the task's acceptance and the capability pack's `required_checks`.

| Check | Source | Fails when |
|---|---|---|
| `required_artifacts` | `acceptance.required_artifacts` (always) | a named artifact is missing from the result |
| `result_schema` | the pack (always, if it has one) | the result does not match the schema |
| `evidence_refs` | the result's `evidence_refs` and `required_action_receipts` (always, if any) | a reference is not a readable artifact of this scope or a succeeded action / receipt of this task |
| `required_actions` | `acceptance.required_actions` | never fails in P0; it is `inconclusive` (receipts cannot be checked yet) |
| `artifact_readable` | `acceptance.checks` | an artifact is missing, in another scope, not text, empty, or its file changed |
| `required_sections` | `acceptance.checks` with `sections` | a section is not a Markdown heading of the draft |
| `feishu_receipt` | `acceptance.checks` / pack `required_checks` | this task has no succeeded `feishu.send_message` receipt matching both the candidate's cited receipt and the `receipt` artifact's text |

Overall status: any `failed` → `failed`; otherwise any `inconclusive`, an
unverified item, or a task with no acceptance conditions at all →
`inconclusive`; otherwise `passed`. A check the pack does not offer, a
checker that is missing or crashes, and an unknown pack are all
`inconclusive`, never `passed`. `required_sections` matches headings
outside code fences, ignoring leading numbering ("1.", "一、"), emphasis,
spaces and case; the heading must be the section name, not just contain it.
Every result is stored and a `verification_recorded` event is written;
`result_ref` is the pack's deliverable.

**Profiles** (`agents/`). `AgentRegistry` resolves `main@1` exactly;
`tool_policies()` feeds `ToolGateway(profiles=...)` and
`main_role_whitelist()` the role whitelist. `PackageInstructions` loads
`instructions_ref` paths relative to `src/harness` (refusing anything outside
it). Prompts live in `prompts/`; YAML, schema and prompts ship as package data.

Wiring: `app.build_system(config, model)` puts all real modules together
(repositories, `FileArtifactStore`, registries, `WhitelistPolicy`,
`ToolGateway`, `CapabilityVerifier`, `SimpleContextBuilder`, `AgentRunner`,
`TaskService`). The worker CLI, the API and the tests all use it, so there
is one place to change the wiring.

Without an explicit `repos=...`, `build_system` selects PostgreSQL when
`config.database_dsn` is set and an in-memory store otherwise. Use
`async with system.lifespan():` around an embedded system: it checks the
owned PostgreSQL store at startup and closes its connection pool on exit,
including startup failure. The API and worker entry points do this already.
An explicitly injected repository overrides that selection and remains
owned by its caller, which must manage its initialization and closure.
Database migrations are a separate deployment step; startup does not apply
them or silently fall back to an in-memory store.

## Data analysis pack

`capabilities/data_analysis.yaml` is the second pack: connect a local table,
query it with read-only SQL, report the numbers with the queries that produced
them. It adds three tools and one checker; no core module changes.
The `harness` extra installs DuckDB and the JSON Schema validator.

| Tool | Does |
|---|---|
| `data.list` | List the data files under the directories the user allows (path, size, mtime), optionally filtered by `pattern`. The gateway fills `AuthorizedCall.allowed_paths` from the user grant; the model never supplies the directories. |
| `data.connect` | Register a CSV, TSV, XLSX, Parquet, DuckDB, SQLite or restricted `.pgdump` source in this task's DuckDB session. Returns table aliases, columns and row counts. Paths use the same policy check as `files.read` (`gateway.PATH_ARGS`). Choose `delimited_text` on first connect to preserve exact values with a distinct single-line header. Use `xlsx_grid` for irregular worksheet headers. |
| `data.query` | Run one SELECT over those views. Returns the exact row count and a bounded preview, and stores `query/<id>.json` (SQL, columns, row_count) plus `query/<id>.csv` (up to 10k rows) as artifacts. The summary starts with `query_ref: <id>`, which is what the result cites as evidence. |

The `.pgdump` reader accepts a narrow pg_dump 17 UTF-8 text format with one ordinary public table,
matching column order and a single COPY data section. It supports text, bigint and double precision.
It preserves NULL and empty text separately, reads the rows into Arrow, and never executes the dump.
Use DuckDB semantics for subsequent queries. Extra SQL, unsupported types and ambiguous names fail closed.

Safety rules in `tools/connectors/data.py`:

* Each task attempt owns a session. The worker closes it when the attempt ends.
  DuckDB disables external access and allows only the files registered in this
  session, including the read-only log sidecar for a DuckDB database.
* The SQL must parse as exactly one `SELECT`. Refused before it runs: other
  statement types, multi-statement text, `PRAGMA` / `SET` / `ATTACH` / `COPY`,
  file-reading table functions (`read_csv`, `read_parquet`, `read_text`, `*_scan`
  ...) and string literals that look like paths. The model queries the tables
  `data.connect` registered and nothing else.
* Regular queries capture up to 10k rows. Explicit `full_csv` exports require a
  complete result of at most 50k rows and 5 MiB.

`query_evidence` (`results/checkers/__init__.py`) is the checker behind
"numbers must come from real queries": every `evidence_refs` entry must be a
stored query record in this scope with a SQL text that only reads, and a result
that cites nothing fails. It cannot prove the prose used the number; it proves
the evidence exists and is a read, which is the part a machine can check.

## Optional science calculations

Install the locked `harness-science` extra **in the SQL executor** alongside
the existing extras. For a local analysis environment, use
`uv sync --locked --extra harness --extra data --extra harness-science`.
When using the parser daemon the isolated parser image needs the extra.
Ordinary SQL does not import scikit-learn. Missing model dependencies fail
the calculation before a query artifact is written.

On `data_analysis@4` and `@5`, pass `science` to `data.query`. One example
with a connected table named `observations` follows.

```json
{
  "sql": "SELECT id, x, y, part FROM observations ORDER BY id",
  "science": {
    "method": "linear_regression", "features": ["x"], "target": "y",
    "key": "id", "split": "part", "output": "estimate"
  },
  "full_csv": true
}
```

* The isolated Python process accepts fixed operations only. `describe`
  computes sample statistics per feature. `pearson` takes two features and
  returns the correlation and two-sided p-value. Both need only `features`
  and `method`. Use finite numeric inputs and handle missing data explicitly.
* For a paired event comparison, supply one row per subject and observed
  calendar day. For example, use
  `{"method":"paired_window","key":"person","day":"dt","group":"event","window_days":7,"features":["units"]}`.
  Dates must be ISO calendar days in a consistent timezone. Use a direction
  label on the anchor day, SQL NULL on other days and `mixed` on conflicts.
  Default selection requires a single unambiguous event day per subject.
  Optional `event_policy:"first_isolated"` takes the earliest unambiguous
  event separated by more than twice the window length from all other
  events. Selection precedes checking coverage. Exclude the anchor day,
  sum each additive measure on either side and average the paired changes
  (after minus before). Absent days or NULL measurements invalidate that
  pair. Only fill zeros when collection is known to be complete. Event and
  subject counts repeat globally. Candidate and incomplete counts refer to
  each direction and measure. Intervals use a paired t statistic and assume
  independent subjects. Disclose any proxy definition and its limitations.
* To standardize binary exposure differences on one dated cohort, use
  `{"method":"stratified","key":"person","group":"baseline_band","target":"outcome","features":["last_use"],"diagnostics":true,"window":{"start":"2024-02-01","end":"2024-03-01","active_on":"last_active","observed":"tracked","candidate":"item"}}`.
  Left join a full roster to the latest dated use per key and candidate
  as of the exclusive end. Keep one row with NULL item and use date for
  subjects with no records. Activity and use dates share the same inclusive
  start. A later snapshot cannot establish earlier absence. Only declare
  tracking complete (integer 1) when absent pairs really imply nonuse.
  Unknown coverage (0 or NULL) is outside the eligible denominator. Verify
  outcome timing separately. Inspect conflicts between activity and use
  before interpreting results. The descriptive correlation includes only
  candidates with both arms in every stratum. Limits are 256 candidates
  and one million expanded key-candidate pairs within the SQL input limits.
* Models fit in stable unique key order. A `split` column holds `train` or
  `predict`. Only prediction rows return, in SQL order. Alternatively set
  `test_size` to a holdout fraction and `seed` (default zero) for an
  unstratified shuffle. This returns held-out rows unless `score_all` is
  true, in which case the output includes in-sample predictions. Use an
  explicit split for time, group or stratification constraints. Ensure SQL
  features and preprocessing cannot leak targets or future observations.
* `gaussian_nb` (optional `var_smoothing`) and `logistic_regression` predict
  class labels. Set `probability_for` to a column containing the desired
  class per row to get probabilities. `calibrate_sigmoid` uses three folds
  inside training only. `keep` lists retained columns (default key).
  `output` names the appended prediction. For a weighted composite,
  `components` lists extra numeric columns and `weights` assigns nonnegative
  weights to the numeric prediction first, then each component, totaling one.
* Inputs must fit 50k rows, 64 columns, one million cells and 5 MiB of CSV.
  The limits are 32 features, 64 classes and 12 million row-feature-class
  combinations. Outputs must fit 5 MiB and require `full_csv` above 10k rows.
  The query JSON records source versions, SQL, parameters, library versions,
  fit and scoring key hashes and CSV digests. Reuse the successful
  `query_ref`. SQL alone cannot replay a fit, so these results are excluded
  from automatic SQL watch baselines.

## Versioned data transformations

`data_transform@1` freezes registered inputs at creation. The model can use
`de.run_pipeline` to run a read-only DAG over those inputs. Each model is one
read-only query over a named `source()` or a prior `ref()`. The engine
version, source mapping, SQL and bound parameters identify the pipeline.
SQL functions are checked against a deterministic allowlist. Bind explicit
values for time or other inputs that vary between runs.

The sandbox streams bounded Parquet with DuckDB 1.5.6 and PyArrow 23.0.1.
The `harness` extra pins both engines for reproducible Parquet bytes. The
versions also identify the engine recorded in pipeline lineage. Install or
resync the environment from the repository root:

```bash
uv sync --locked --extra harness
```

Use `uv run --locked --extra harness` for Harness commands, or activate
the resulting virtual environment. In a pip-managed virtual environment,
run `python -m pip install -e '.[harness]'` to install or restore the pins.

The Linux parser container and native Linux transforms enforce OS-level
network isolation. Native development on other platforms retains the SQL
and input restrictions. Set `DARAOS_HARNESS_SQL_NETWORK_ISOLATION=1` to
require OS-level isolation explicitly. A native transform on a non-Linux
host then returns an error before launching the job. Run it in the Linux
Harness Compose deployment or on a Linux worker.

The API stages the file from the parser's private socket. The commit verifies
the task attempt, input vector, current authorization and transfer receipt
before publishing the version and successful outcome together. The stable
publication key includes scope, logical output, pipeline version and the full
input vector.

A successful transform can be registered explicitly for automatic execution.
`data_transform_rerun@1` uses the registered pipeline with the current vector
and consumes zero model calls. Watch and manual checks use the current inputs
as well as the output revision. Failures identify the actual failing task and
remain visible to authorized users through the existing Inbox. The failure
item uses the same persisted acknowledgement and feedback lifecycle as other
Inbox results. See the [pilot API contract](../../docs/plans/harness-pilot-contract.md#转换下游分析与手动检查).

### Multi-file workspace questions

Enable `features.<scope>.workspace_multi_source` on the API and worker after
upgrading both. It defaults to false and requires `local_devices`,
`workspace_pages` and the foreground Main grant for `workspace.read_page`.
Pair the device, register the local directory and confirm its binding in the
project. Use the project owner's bearer token when prompted, or supply
`DARA_DEVICE_USER_TOKEN` for piped input. The CLI also uses the paired device
credential from its state file. See the [Compose TLS setup](../../docker/harness/README.md#设备可信-https-入口)
for access through the web ingress.

```bash
QUESTION='Compare the two inventory notes for the latest shipment.'
printf '%s\n' "$QUESTION" | python -m harness.device_cli workspace ask-many \
  --conversation "$CONV" --binding "$BINDING" --preview

# Set each path and SHA-256 from the preview before approving the upload.
printf '%s\n' "$QUESTION" | python -m harness.device_cli workspace ask-many \
  --conversation "$CONV" --binding "$BINDING" \
  --select "$FIRST_PATH" "$FIRST_SHA256" --select "$SECOND_PATH" "$SECOND_SHA256" \
  --idempotency-key inventory-notes-1
```

Preview checks the binding and lists local matches with relative paths, SHA-256
values, snippets and page counts. It creates no task and uploads no file content.
Each `--select` approves the full text of the chosen version. Use `/` in
relative paths. From a terminal, run without `--preview` or `--select` to review
matches and confirm interactively.

If a file changes before upload, preview again. After a lost response, repeat
the same question, binding, paths, hashes and operation key to recover the
original submission. Use a new key for a new question or selection.

Select up to four eligible UTF-8 `.txt` or `.md` files, with up to 24 KiB per
file, 32 KiB combined and eight UTF-8 pages of up to 4096 bytes across the
selection. The bounded local search reports an error at its scan limits. The
original conversation reply lists the selected versions and their read byte
ranges under `workspace_snapshot.sources`. Access follows the live binding
and snapshot expiry.

For rollback, stop new submissions and drain or cancel queued multi-file
turns with updated workers. Disable the feature, then remove its policy field
before starting an older binary. Older readers cannot decrypt multi-file
snapshots or their protected replies. `ask` and `workspace ask-long` retain
their existing formats. No migration is required.

### Paired-device CSV column counts

Upgrade the foreground workers and any parser containers before enabling
`features.<scope>.device_fixed_jobs`. It defaults to false. The scope also needs
`local_devices`, `table_sync`, version storage, and its usual foreground
`de.run_pipeline` grant.

For a local trial, run the direct Harness API bound to loopback on the same
machine as the device CLI. Pair against a literal loopback URL such as
`http://127.0.0.1:8090`, confirm the workspace, and bind one CSV with the
existing table sync commands.

The Compose web ingress serves account and project device management under
`/api/harness`. For the device CLI, enable the optional TLS listener and
pair against a URL such as `https://device.example:8443/api/harness` with a
certificate trusted by the CLI. The base Compose listener keeps browser access
on loopback HTTP. Device-authenticated requests through Compose use HTTPS.
See the [Compose deployment notes](../../docker/harness/README.md#设备可信-https-入口).

```bash
python -m harness.device_cli fixed-job run --conversation CONV --source SOURCE --column Warehouse --idempotency-key inventory-1
python -m harness.device_cli fixed-job status --conversation CONV --source SOURCE --idempotency-key inventory-1
```

Review the local count and confirm the submission. For a non-interactive
device, use the existing project bearer environment variable and explicitly
pass `--confirm`. The local bytes must match the current synced revision.
The `column_counts@1` recipe accepts UTF-8 CSV (optional BOM), up to 1 MiB,
10,000 records and 100 groups. Output retains exact text, including spacing
and leading zeroes. An empty field has its own group. The device submits
only the result, selected column and version coordinates.

The worker independently recomputes the complete result from the synced
server copy without a model call. The ordinary W7 attempt and verification
publish one project data source and the original conversation result in a
single commit. Query the original operation key after a lost response.
For rollback, disable the feature before downgrading, drain or cancel queued
fixed jobs, and remove the new feature field from a policy file read by an
older binary. No new migration is required.

## Tasks and the worker

`TaskService` (`tasks/service.py`) owns task submission and worker lifecycle. On
`create` it checks the limits against the deployment caps, that the
capability pack and the agent profile exist, and that every
`acceptance.checks[].id` is a verifier of that pack (`UnknownCheck`
otherwise, so a typo fails at submit time, not after the run). `checkpoint`
stores the checkpoint as a JSON artifact and points the task at it.

`Worker` (`tasks/worker.py`) runs one attempt per claim:

1. `claim` a queued task in its lanes (lease TTL `lease_ttl_sec`);
2. a background heartbeat every `heartbeat_interval_sec` extends the lease
   and notices a cancel request;
3. resolve the profile, build `ExecutionContext` and the context bundle,
   run `AgentRunner` with `lease_lost` wired to the heartbeat;
4. `commit` the outcome. If the lease was lost (`StaleLease` from a
   heartbeat or from the Runner) it commits nothing and reports
   `lease_lost`. A missing profile
   or a context-build error is committed as `failed`
   (`internal`) so the task does not hang.

**Checkpoint recovery (P1 R1).** The Runner saves a checkpoint before each
tool step with its pending calls, then another with the tool results and
no pending calls. Both update `tasks.checkpoint_ref`. `ResumingContextBuilder`
rebuilds current system instructions and permissions before restoring the
saved conversation. The Runner replays pending calls with their original
keys, so the Gateway reuses earlier successes. An unreadable checkpoint
fails the task with its reference instead of restarting its work.

After replay, a restored run that exceeds its input budget keeps the current
authorized context and as many complete recent assistant rounds as fit.
Tool calls stay with their replies. If the required context alone exceeds the
budget, the normal budget check rejects the model call. This behavior needs
no feature flag.

`Recovery.tick(now)` reclaims expired running or cancelling attempts in
memory and PostgreSQL. Cancellation wins; unresolved side effects wait for
reconciliation; other tasks requeue until `max_attempts` (default 3) is
reached, then fail with `lease_lost`. Recovery preserves cumulative usage,
deadline and artifacts. The scheduler runs this tick before processing
subscriptions on each pass.

```bash
python -m harness.worker --once --submit task.json --model-config model.yaml --print-result
python -m harness.worker --once --submit task.json --scripted script.json   # no network
```

Without a database DSN, the store is in memory and `--submit` creates the
task in the same process (as the API would, role `main`, trusted origin).
With PostgreSQL, omit `--submit` to claim a task already queued by the API;
`--once --scripted /absolute/path/script.json` also works this way without
model calls. The worker's default lane is **foreground**: use
`--lanes foreground background` to also handle `prefer_background` tasks.
`model.yaml` holds `ModelConfig` fields; the key
comes from the environment variable named by `api_key_env`. The command
prints one JSON line and exits 0 when the attempt was committed.

`--trace` prints the task's timeline to stderr (`--trace FILE.json` writes
it as JSON): each status change, context size, model call (tokens, latency,
stored input), tool action, refused tool call, verification and budget
reminder, then usage against the limits. It is built by `trace.py` from the
records already written and calls no model. Refused calls have no action by
design; the trace takes them from the tool message the model saw next, and
copies only the status and error line. With the in-memory store it covers
the current process only; with PostgreSQL the same `build_trace` works for
any past task.

**Permissions file** (`DARAOS_HARNESS_POLICY_FILE`, read by
`app.load_policy_file`; unknown keys or roles are refused at start):

```yaml
disabled_tools: []            # deployment policy: off for everyone
users:                        # user whitelist, per scope_id
  s1:
    main:
      paths: [/data/s1]       # directories files.read may read
      tools: [files.read, artifacts.read, artifacts.write]   # optional, narrows the role list
      ref: grant:s1:main      # optional, recorded on each action
```

With no file, no scope has any tool.

## HTTP API

Run the HTTP API in `api/app.py` with `python -m harness.api` (spec 5.1).

| Route | Does |
|---|---|
| `POST /tasks` | `Idempotency-Key` header required; 202 with `task_id`, `agent_role`, `run_lane`, `status`, `events_url` |
| `GET /tasks/{id}` | status, `version`, `wait_condition`, `pending_approvals`, `cleanup`, `unsettled_actions`, usage, remaining budget, `result_ref` and error |
| `GET /tasks/{id}/events` | SSE; `Last-Event-ID` resumes; one `final` event after the task stops (succeeded, failed, cancelled or waiting); a dropped client does not cancel the task |
| `POST /tasks/{id}/cancel` | idempotent, with optional body `{"reason": "..."}`. Cancelling a queued or waiting task marks its `needs_approval` actions `failed` in the same transaction. |
| `POST /tasks/{id}/resume` | requeue a task waiting for input with `expected_version` from GET and optional `input_refs`. Returns 200 with the updated task view. |
| `POST /tasks/{id}/approvals/{action_id}` | submit `decision` (`approve` or `reject`) and `request_hash`, with optional `reason` and `expires_in_sec`. Returns the decision, task status and `expires_at`. |
| `POST /tasks/{id}/actions/{action_id}/resolve` | record the owner's confirmation about an uncertain side effect. Send `outcome` as `happened` or `not_happened`. |
| `GET /tasks/{id}/trace` | `trace.build_trace` JSON |
| `GET /artifacts/{id}` | whole content (200), or a byte range (206); 5 MiB max per call |

Proactive Q1–Q3 also exposes `POST/GET /subscriptions`,
`DELETE /subscriptions/{id}`, `GET /subscriptions/{id}/decisions` (JSONL),
`POST /events`, `GET /inbox`, and `POST /inbox/{id}/ack`.
These use the same bearer-token identity and scope isolation. See the
[Proactive runbook](../../docs/plans/2026-11-17-proactive-agent-implementation.md)
for event payloads, permissions, the scheduler and separate background workers.

**Resuming with input.** The task owner can resume a `waiting/input` task
with the version returned by GET. New references are appended once, in request
order. The worker includes them in the initial task brief. When restoring a
checkpoint with no pending calls, it appends them to the saved conversation.
A stale version returns 409 `version_conflict`. Other task states return
409 `invalid_transition`.

**Deciding an approval.** Only a task in `waiting/approval` lists
actions in `pending_approvals`. All other states return an empty list.
Each entry gives the
`action_id`, `tool`, `logical_key`, `request_hash`, `args_ref` and `created_at`.
Read the arguments through `GET /artifacts/{args_ref}` and send the matching
hash with the decision. The `approval_requested` event also carries the hash.
Either decision requeues the task. On replay, the gateway executes an approved
call and returns a denial for a rejected call.

An approval defaults to 86,400 seconds. Set `DARAOS_HARNESS_APPROVAL_TTL_SEC`
to a positive integer to change the default, or pass `expires_in_sec` on the
request. A rejection has `expires_at: null` and stays in force. After the task
is requeued, the same actor can repeat a valid decision for the same action and
hash with a 200 response, a single decision event and no version increment.
A conflicting decision or a decision on a `cancelled` task returns 409. If a
worker finds an expired approval while replaying the call, it parks the task
for approval again. The owner can then submit a fresh decision for the same
action and hash. This also covers a retry after reconciliation marked the
action `failed`.

Every transition into `cancelled` voids the task's pending approvals in the
same transaction, including cancellation at commit, subscription revocation
and recovery of an expired lease. The status event lists the affected action
IDs in sorted order under `voided_action_ids` when any were voided.

**Artifact downloads** support `offset` / `length` query parameters or one
`Range: bytes=start-end` header (open-ended and suffix ranges also work).
Partial responses include `Content-Range` and `Accept-Ranges: bytes`; clients
can use the returned end offset to fetch the next chunk. Each chunk is capped
at 5 MiB. A whole-artifact request above that limit returns 413 and must be
retried with a range. A complete empty artifact is 200; unsatisfiable ranges
are 416 with `Content-Range: bytes */size`. Zero-length queries, malformed or
multiple ranges, and combining header/query range selectors are 400. Unknown
range units are ignored. `ETag` uses the stored content hash; `If-Range` only
enables a range when its strong ETag matches, otherwise normal whole-download
rules apply. Scoped lookup precedes Range-header parsing and 416 responses,
so another scope still sees
404 without the artifact's size.

**Identity** comes only from the bearer token. The permissions file lists
callers by the token's sha256 (the token itself is never stored):

```yaml
tokens:
  - sha256: <printf %s "$TOKEN" | sha256sum>
    scope_id: s1
    actor_id: u1
```

With no tokens every request is 401, so the API is closed by default. The
token is checked before the body is read. The body may not carry
`scope_id`, `actor_id`, `agent_role` or `run_lane` (400): the role is always
`main`, and `prefer_background` only picks the lane. Another scope's task or
artifact is 404, the same answer as a missing one. Files in `input_refs`
must sit in the caller's whitelisted directories (400 at submission or resume).
Another actor in the same scope receives 403 for resume, approval and manual resolution.

**Request bounds.** `goal` is 1–32,768 Unicode characters. `input_refs`
contains at most 128 references, each at most 4,096 characters. The merged
list after a resume also has a 128-reference limit. Exceeding these bounds
returns 400 `invalid_request`.

**SSE capacity.** Each API process accepts at most 64 active event streams,
with at most 4 per authenticated scope (shared across that scope's tokens).
Set `DARAOS_HARNESS_SSE_MAX_CONNECTIONS` and
`DARAOS_HARNESS_SSE_MAX_CONNECTIONS_PER_SCOPE` to positive integers to change
these limits. Excess connections receive 429 `limits_exceeded`,
`retryable: true` and `Retry-After: 1`. Slots are released on completion,
disconnect, cancellation and stream errors. These are process-local limits;
multiple API processes multiply the capacity. While a stream is idle, polling
backs off from 0.5 to 5 seconds and resets when events arrive. Keep-alives
continue every 15 seconds of idle waiting; new events can take up to one
poll interval to appear.

**Errors** all have `{error_code, message, retryable, request_id}` and an
`X-Request-ID` header: 400 bad body, unknown capability or profile, unknown
check, limits over the caps; 401 token; 404 not found or not yours; 409
same key with other content; 413 full artifact too large; 416 unsatisfiable
range; 429 event-stream capacity exceeded; 500 `internal` only, details in the log.

**Running it.** The API never runs model or tool calls in a request. With
PostgreSQL it can run on its own without `--model-config` or `--scripted`;
a separate worker performs the model and tool calls. Without a database
DSN, tasks live in the process's memory, so run a worker in that process:

```bash
python -m harness.api --port 8090 --with-worker --model-config model.yaml
```

It binds 127.0.0.1 by default. See the PostgreSQL example below for separate
processes.

### Conversation recovery

Enable `features.<scope>.dialogue_recovery` to let the conversation owner
inspect one operation. It defaults to false. The route uses the normal bearer
token and accepts the full `message_id` or `reply_id` from the submission
receipt. Prefix the path with `/api/harness` through Compose.

```http
GET /conversations/{cid}/messages/{message_id}/recovery
Authorization: Bearer <project-user-token>
```

The read-only view includes current and prior task attempts, input revisions,
output and `next_action`. Top-level `inputs` describe the requested message.
For a DE-to-DA workflow, `workflow.transform.inputs` and
`workflow.analysis.inputs` show the inputs for each stage. Both stages inform
the next action. If an original input advances to a new revision, either
message can suggest selecting current inputs while preserving the verified
historical result. Re-read the view after a 409 caused by a concurrent change.

For a fixed job, `output` combines the recorded verification with the
published project table's current availability. An unbound table can still
show as previously published. To check a known export or revision, append
`?device_operation_id=<export_id>` for that message's operation. A write
without a final receipt can be `unknown`. A `written` receipt records what the
device reported at that time. `local_file_current: null` means the service
has no current observation of that file. Cleared turns and revoked inputs
follow the usual access checks.

## Model adapters

`runtime/models/`. One adapter per wire protocol; a provider preset fills in
the endpoint, protocol and key variable. Any preset value can be overridden.

| Protocol | Adapter | Presets |
|---|---|---|
| `openai_chat` (Chat Completions) | `OpenAIChatAdapter` | gemini, deepseek, qwen, kimi, glm, doubao, xai, mistral, openrouter, siliconflow, ollama, vllm, custom |
| `openai_responses` | `OpenAIResponsesAdapter` | openai |
| `anthropic_messages` | `AnthropicMessagesAdapter` | anthropic, minimax |

```python
from harness.runtime.models import ModelConfig, create_adapter

create_adapter(ModelConfig(provider="deepseek", model="deepseek-chat"))
create_adapter(ModelConfig(provider="custom", model="my-model",
                           base_url="https://relay.example.com/v1", api_key_env="RELAY_API_KEY"))
create_adapter(ModelConfig(provider="custom", model="claude-x", protocol="anthropic_messages",
                           base_url="https://relay.example.com", api_key_env="RELAY_API_KEY"))
```

Or from the environment: `DARAOS_HARNESS_MODEL_{PROVIDER,NAME,PROTOCOL,BASE_URL,API_KEY_ENV,...}`
(see `ModelConfig.from_env`). The key is read from the variable named by
`api_key_env` when the adapter is built and is never stored or logged.

The transcript in `ContextBundle.messages` is provider-neutral
(`runtime/messages.py`), so a task can change model between attempts. What
a protocol needs sent back unchanged (Anthropic thinking signatures,
Responses reasoning items, DeepSeek/Kimi `reasoning_content`) is kept in the
message's `native` field and replayed only to the same protocol.

`ScriptedModelAdapter` is the fake model for tests. `scripts/harness_runner_smoke.py`
runs one real model through the Runner with fake tools, for a manual check.

### Workflow cost diagnostics

Call the internal read-only report from a running harness with the
conversation owner's `Actor`, conversation ID and workflow ID.

```python
from harness.workflow_costs import workflow_cost_report

report = await workflow_cost_report(system.dialogue, actor, conversation_id, workflow_id)
```

The report follows the transform and analysis tasks, including failed analysis
attempts. A full workflow restart has its own workflow ID and report.
Read `settled_task_budget` alongside `visible_model_call_events`,
`missing_model_call_events_lower_bound` and `http_dispatch_lower_bound`.
Successful subtask and delivered workflow denominators are separate.
Optional Runner measurements are enabled by
`DARAOS_HARNESS_MODEL_CALL_MEASUREMENT=1` and grouped by protocol and model
fingerprint. Native counters carry their reporting coverage, so unknown
values remain distinguishable from reported zeroes. The report covers Runner
model calls. Provider billing, connectivity checks and direct adapter calls
are outside that coverage. It has no public HTTP endpoint.

## PostgreSQL

`storage/postgres.py` (`PgRepositories`) behaves like the in-memory store:
every test in `unit/test_repositories.py` runs on both. Tables are defined
once in `storage/schema.py`; the migration in `storage/migrations/versions/`
creates them, and a test checks the two match.

| Guarantee | How |
|---|---|
| Two workers never take the same task | claim selects queued rows `FOR UPDATE SKIP LOCKED`, highest priority then oldest, using the partial index `ix_tasks_queue` (`WHERE status = 'queued'`) |
| A stale worker cannot heartbeat, checkpoint, record or commit | each of those locks the task row and checks `current_attempt_id`, `lease_epoch`, status and the attempt's expiry in the same transaction |
| The budget is never overspent | reserve locks the task row, then checks settled + open reservations + this one against the limits and inserts the reservation |
| One task per `(scope_id, request_key)`, one action per `(task_id, logical_key)`, one reservation per `call_id`, one outside event per `(scope_id, source, source_event_id)` | unique constraints, `INSERT ... ON CONFLICT DO NOTHING` |
| Status and its event commit together | same transaction; `events.seq` is an identity column (the SSE cursor) |
| Incremental event readers do not skip late commits | every event insertion takes a transaction advisory lock for its scope before allocating `seq`, including events without a task; other scopes remain independent |
| An accepted cancel wins over a late outcome | commit checks cancellation while holding the task row lock, finishes the attempt as cancelled, and retains partial artifacts and usage without publishing a result |

Each repository method is one short transaction. Take task/usage locks
before the event-scope lock, and acquire no task/usage locks after appending
an event; standalone event appends take only the scope lock. Nested values
(acceptance, limits, usage, errors, payloads, checks) are `jsonb`, validated
by the models in `contracts.py`.

```bash
pip install -e '.[harness]'                       # sqlalchemy 2.0.x, asyncpg, alembic
export DARAOS_HARNESS_DATABASE_DSN='postgresql://<user>:<password>@<host>:5432/<database>'
python -m harness.storage.migrate upgrade         # also: downgrade, current, heads, revision
```

There is no `alembic.ini`; the config is built in `storage/migrate.py` and
the URL comes from the environment only. A new migration: change
`schema.py`, run `revision -m "..." --autogenerate`, then read the script
(Alembic misses renames and partial indexes). `test_one_migration_head`
fails when two branches each added a migration; merge them before landing.

### API and worker in separate processes

Install the harness in the Python environment used by both processes and
run the migration before starting either. The paths below are examples;
prepare the permissions file (including API token hashes), input material,
API request body and scripted steps first.

Both shells must use the same DSN, **the same absolute artifact root**, and
the same permissions configuration. On one host they may have different
working directories, but must be able to access the same input files at
the absolute paths allowed by `users.<scope>.main.paths`. Use absolute paths
in `input_refs`, script arguments and configuration. The default relative
`./harness_artifacts` is unsuitable for processes with different working
directories: PostgreSQL stores artifact metadata, while the file store
still holds the content on disk. A shared database alone does not share
files between hosts.

```bash
# Set these in both shells; replace the DSN placeholders locally.
export DARAOS_HARNESS_DATABASE_DSN='postgresql://<user>:<password>@<host>:5432/<database>'
export DARAOS_HARNESS_ARTIFACT_ROOT=/srv/daraos/artifacts
export DARAOS_HARNESS_POLICY_FILE=/srv/daraos/policy.yaml

# Once, before startup:
python -m harness.storage.migrate upgrade

# Shell 1: API only; no model credentials or model configuration needed.
python -m harness.api --port 8090
```

Submit a task through `POST /tasks` using its bearer token and
`Idempotency-Key`. After it is queued, run in the second shell:

```bash
# Shares the settings above; claims the API task without --submit.
python -m harness.worker --once --scripted /srv/daraos/script.json --lanes foreground background --print-result

# For a continuously polling worker with a real model:
python -m harness.worker --model-config /srv/daraos/model.yaml --lanes foreground background
```

The API can then read the task, events, trace and artifact content from the
same stores, including after a normal API restart. A queued task remains
available to a later worker. Run `python -m harness.scheduler` to schedule
subscriptions, revisit deferred events and run the shared `Recovery.tick` for
expired leases and actions awaiting reconciliation.

## Open items

| Item | Decided | When |
|---|---|---|
| Proactive external delivery / outbox | Q1–Q3 subscriptions, scheduler, verified data cards and inbox are implemented; external sends, receipts, unknown reconciliation and notification quotas remain unimplemented | Q4 / P1 |
| Memory beyond the spec's minimal MemoryStore | Waiting on the stability question in the spec review | after P0 |
| Wrap-up turn (keep one model call for returning the result) | Implemented, on by default; needs the spec author's OK | PR-D review |
| ContextBuilder token cut and memory | `ResumingContextBuilder` restores checkpoint history; token cutting and memory remain open | after P1 |
| Parallel tool calls in one step | Run one after another in P0 | later |

## Tests

```bash
.venv/bin/python -m pytest tests/harness_runtime -q                     # no database needed
.venv/bin/python -m pytest tests/harness_runtime -q -m integration -n0  # PostgreSQL tests
```

The PostgreSQL tests (the `postgres` half of `test_repositories.py` and
`integration/test_postgres.py`) are marked `integration`. They use
`DARAOS_HARNESS_TEST_DSN` if set (that database is wiped), otherwise they
start a throwaway `postgres:16` container with docker, one per test session,
and remove it afterwards. Without docker or the harness extra they skip.
Use `-n0` for database tests: the repository defaults to `-n auto`, which
starts one container per xdist worker and can exhaust Docker resources.
Tests still race separate database connections within a single worker.
`integration/test_postgres.py` races separate connections against each
other (claims, the last budget unit, one action key, one request key, old
and new worker committing); removing the row locks makes those tests fail.
## Current public facts and screenshots

On a time-sensitive public question in an ordinary or Dara chat, the runner can perform a bounded search through the same audited gateway before the first model response. A short follow-up can reuse a recent public topic in that conversation. Ask to stay offline to opt out. Do not include private information in public queries. The mainland index lookup uses fixed public sources for the Shanghai Composite, Shenzhen Component and ChiNext. It distinguishes the trading day and observation time from the retrieval time. Observations can be delayed.

For general topics the runner tries a bounded set of complementary queries, then reads up to three distinct publisher domains before synthesis. The model can request an additional permitted facet. Messages expose an optional `search_trace` with a phase, public queries and source links reconstructed from the action history. Search hits, read pages, structured snapshots and unavailable pages have distinct states. Only a finished answer appears as the final response. Web opens HTTPS citations in a separate tab. Desktop passes explicitly clicked public HTTPS references to the system browser.

Paste a screenshot in the composer or choose a PNG, JPEG or WebP up to 4 MiB. The preview stays local until you send. Desktop enables image input for active personal models by default. On hosted instances set `DARAOS_HARNESS_VISION_ENABLED=1` on the API and worker and select a model that supports image inputs.

## Feishu private messaging

The deployment bot can receive scheduled reminders without being a personal chat route. If the account already has an app-specific Open ID binding, choose **Verify personal chat** from that bot’s menu. Enter the corresponding app secret, then verify the code delivered to the original account. The verified personal route replaces the deployment entry only after successful verification. Receiving incoming messages requires separate consent. See [Find your Open ID](https://open.feishu.cn/document/faq/trouble-shooting/how-to-obtain-openid).

Use **Settings → Feishu** to save your own bot and verify the private destination through its one-time code. To send from a conversation, choose **Send to Feishu** or type a direct command such as `给飞书发：你好`. Check the exact text and verified destination before confirming. A successful send shows the provider's receipt. If the result is unknown, check the original record before sending again. Scheduled messages require a separate opt-in on each rule.

To receive private messages in **Your Dara**, verify the personal Open ID for that Feishu app and then explicitly allow private chat. An email-verified recipient can use outgoing features and must complete Open ID verification before turning on receive. In the Feishu console, enable the bot, grant private message receive/send permissions, subscribe to `im.message.receive_v1` using a persistent connection, and publish the configuration. Keep the Dara Scheduler, Worker and a configured chat model running. The installed Windows app runs those services while open. Hosted Harness enables the feature only after setting `DARAOS_HARNESS_FEISHU_PRIVATE_INBOUND=1` on its API, Worker and Scheduler, with the same actor vault key and explicitly permitted accounts. This adds no public callback route. Moving to a different selected bot requires opting in again. [Feishu persistent connection documentation](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)

## Research evaluation API

The connected workspace opens **科研 → 评测** at `/research/evaluations`.
Both desktop and browser read `GET /research/evaluations/workbench`.
Only the managed desktop window can use `POST /research/evaluations/workbench`.
The native directory picker issues short-lived references. The client chooses
a registered suite, a range and an optional output location, then confirms
the model call limit before starting. An interrupted batch keeps its local
receipts and does not automatically resubmit tasks. For setup, see the
[desktop workflow](../../environments/benchmarks/harness_product/README.md#local-workbench).

A browser only displays scores available to its authenticated account.
Hosted API instances can read [operator-imported results](../../docker/harness/README.md#score-import).
They do not receive a desktop's result folders or run tasks on page load.

### Internal regression API

The following fixed-case routes are for internal clients. The public gateway
and browser session adapters reject evaluation writes.

| Method and path | Purpose |
| --- | --- |
| `GET /research/evaluations/catalog` | Available cards and reasons for disabled cards |
| `POST /research/evaluations/runs` | Queue a run and return 202. Supply `Idempotency-Key` and a body containing only `cases`, with one or two distinct registered IDs after deduplication |
| `GET /research/evaluations/runs` | Recent account history, newest first. The `limit` query parameter accepts 1 to 50 |
| `GET /research/evaluations/runs/{id}` | Run status and the validated receipt |
| `POST /research/evaluations/runs/{id}/cancel` | Cancel a queued run or request cancellation of an active one |

The registered IDs are `data`, `memory`, `sheet`, `events`, and `replan`. The API and
Scheduler use the same absolute `DARA_EVAL_ROOT` and need the workbench module in
their source bundle. The Scheduler writes artifacts under that root's `runs`
directory. The Excel card also requires `spreadsheet/case.json`,
`spreadsheet/input.xlsx`, and `DARA_EVAL_SOFFICE`. The catalog explains
unavailable configuration.

Migration 0029 adds account-scoped run records. The Scheduler runs one offline
job at a time across enabled instances, with a 150-second subprocess deadline.
During cancellation it retains the slot until the subprocess exits. On shutdown
it stops the child and retains the 180-second lease from the time of claim.
After a restart, queued runs may wait out that lease. The next enabled Scheduler
records the interrupted run as timed out, or cancelled if cancellation had
already been requested. Interrupted runs require a fresh submission.
Completed offline history contains scripted validation receipts.

### Formal evaluation

The internal single-sample API under `/research/evaluations/formal` supports
catalog, history, detail and cancellation. Its POST `/runs` accepts
one registered `suite`, `confirm_paid: true` and the `Idempotency-Key` header.
Read `GET /research/evaluations/formal/catalog` as the signed-in user. Select
from `benchmarks` and use that entry's `available`, `inputs`, `assessment_kind`
and `max_model_calls`. The legacy `cards` list and top-level two-call limit
cover only AppWorld and SpreadsheetBench. The other 22 fixed samples have
their own limits in [research_benchmarks.py](research_benchmarks.py).
The solver uses `gpt-6.2-sol` with low reasoning effort. A completed run can
still have a failed or absent grade. Check `result.grading` for the task and
`result.assessment` for component checks, pending reviews and their scope.
Migration 0030 adds the separate formal table.

Formal evaluation is disabled by default. On matching API and Scheduler
deployments, set `DARA_EVAL_FORMAL_ENABLED=1`, a nonempty JSON array in
`DARA_EVAL_FORMAL_ACTORS` containing objects with only `scope_id` and
`actor_id`, and `DARA_EVAL_FORMAL_KEY_ENV` to the name
`OPENAI_API_KEY` or `OPENAI_OFFICIAL_KEY`. The selected credential is mapped
only into the solve process. The four samples in `PERSONAL` require the
`OPENAI_OFFICIAL_KEY` selection. Configure an absolute `DARA_EVAL_ROOT`,
provide Git in a checkout or the packaged revision marker, and supply
`DARA_APPWORLD_PYTHON` for AppWorld or
`DARA_EVAL_SOFFICE` for SpreadsheetBench. The API shows a fixed reason when
the account or environment is ineligible. A configured Scheduler checks the
actor allowlist again before execution. See the [benchmark setup and assessment
guide](../../environments/benchmarks/harness_product/README.md) for simulation
runtimes, the optional `DARA_METRIC_PYTHON` CSV grader and data requirements.

`DARA_EVAL_FORMAL_MAX_RUNS` defaults to 2 and accepts 1–20. It limits the
number of distinct formal runs ever admitted by the database. A retry with
the same key does not reserve another run. Failure and cancellation preserve
the audit record and reservation. Queued confirmations expire after ten
minutes. Once claimed, solve and grade each have a 240-second deadline and
share a 540-second lease. A restart waits out an abandoned claim and records
the interrupted attempt as ungraded. It never retries a paid attempt.

The solve process creates its own output directory under `DARA_EVAL_ROOT/runs`.
An independent process grades a verified submission with a key-free environment.
Both write local artifacts. The API publishes only allowlisted receipt fields,
and accepts a grade only if it matches the registered suite, task and model
submission digest. Formal runs do not publish a leaderboard entry.
