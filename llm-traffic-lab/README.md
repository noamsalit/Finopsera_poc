# llm-traffic-lab

A small research lab for capturing and comparing what AI-agent API traffic
actually looks like on the wire. It runs three capture modes **in parallel** so a
single prompt is recorded three ways at once — letting you compare fidelity vs.
multi-vendor structure vs. ease of use.

## Quick start — mitm live ingest (Postgres)

The fastest path if what you want is captured Claude Code traffic landing
live in Postgres (`sessions` + `raw_data`, no manual load step). This is
`Mode D` below, condensed into one copy-paste block. Full design:
`attribution/docs/specs/08-mitm-live-ingest.md`.

**Prerequisites**

| Need | Version / notes |
|---|---|
| Docker Desktop, or Docker Engine + Compose plugin | Compose v2 — check with `docker compose version` |
| ~500 MB free disk | Postgres data volume + capture files |
| `claude` CLI | logged in with a Pro/Max subscription (not API-key mode) |
| Python 3.10+ | **optional** — only needed to run `mitmproxy/tests/` |

Only two ports are used, both bound to `127.0.0.1` (nothing exposed
publicly): `5432` (Postgres), `8080` (mitm proxy).

**1. Bring the stack up** — Postgres first, it owns the shared Docker
network the mitm container depends on:

```powershell
git clone <this-repo-url>
cd llm-traffic-lab
docker compose -f attribution/docker-compose.yml up -d
docker compose -f docker-compose.subscription.yml up -d --build
```

Verify both are healthy before continuing:

```powershell
docker compose -f attribution/docker-compose.yml ps      # expect finops-postgres: healthy
docker compose -f docker-compose.subscription.yml ps     # expect mitm-subscription-1: running
```

**2. Point Claude Code at the proxy** (keeps subscription billing, not
API-key billing):

```powershell
$env:HTTPS_PROXY = "http://localhost:8080"
$env:HTTP_PROXY  = "http://localhost:8080"
$env:NO_PROXY    = "localhost,127.0.0.1"
$env:NODE_EXTRA_CA_CERTS = (Resolve-Path .\mitmproxy\certs\mitmproxy-ca-cert.pem).Path
Remove-Item Env:ANTHROPIC_BASE_URL, Env:ANTHROPIC_API_KEY, Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
claude
```

**3. Confirm it landed in Postgres:**

```powershell
docker compose -f attribution/docker-compose.yml exec -T postgres `
  psql -U finops -d finops -c "select session_id, turn_count, updated_at from sessions order by updated_at desc limit 5;"
```

Full manual QA checklist (multi-turn sessions, idempotency, outage
fallback): `attribution/docs/plans/2026-07-10-mitm-live-ingest-qa-plan.md`.
Deploying to a remote server instead of local Docker? Same two compose
files, reached over an SSH tunnel — see "Deployment (remote server,
SSH-only access)" further down.

---

## Topology (fan-out — default)

```
Claude CLI / SDK   (ANTHROPIC_API_KEY = LiteLLM master key)
      │
      ▼
 raw-proxy :8081 ───────────────────────────► logs A  (data/raw-proxy.jsonl)
      │
      ├─ PRIMARY ─► litellm-passthrough :4001 ─► logs B ─► api.anthropic.com ─┐ real response
      │                                          (data/litellm-passthrough.jsonl) ├─► client
      └─ MIRROR  ─► litellm-normalized  :4000 ─► logs C ─► api.anthropic.com ─┘ (discarded)
                                                 (data/litellm-normalized.jsonl)
```

| Mode | Component | Captures | Fidelity |
|------|-----------|----------|----------|
| **A** | custom raw proxy (:8081) | exact bytes, headers, reassembled SSE | **highest** — true wire format |
| **B** | LiteLLM passthrough (:4001) | forwarded ~verbatim, logged | high-ish |
| **C** | LiteLLM normalized (:4000) | unified schema + exact provider payload | normalized (cross-vendor) |

**One prompt → all three captures.** Point any client at the raw proxy (`:8081`)
and A, B, and C are all written.

> **Cost note:** fan-out makes **2 real Anthropic calls per prompt** (passthrough
> primary + normalized mirror). Capturing both B and C inherently requires two
> upstream calls; A rides the primary path for free. The mirror is fire-and-forget,
> so it adds **no latency** to your session.

You can also hit any single backend directly (no fan-out, 1 call) — see scripts below.

## Setup

```powershell
cd llm-traffic-lab
Copy-Item .env.example .env
notepad .env            # put your real ANTHROPIC_API_KEY (lives only in the LiteLLM containers)
docker compose up --build -d
```

Sanity check: open `http://localhost:8081/__lab/health` — it shows the primary +
mirror wiring.

## Generate traffic

### SDK probe (recommended first)
```powershell
pip install -r sdk-probe/requirements.txt
. .\scripts\use-raw.ps1          # fan-out: captures A + B + C
python sdk-probe/probe.py
```

### Claude Code CLI
In a **separate** terminal:
```powershell
. .\scripts\use-raw.ps1          # fan-out
claude
```
> Setting `ANTHROPIC_API_KEY` forces Claude Code into API-key mode (not subscription
> OAuth), which is what makes interception clean. In fan-out the client uses the
> **LiteLLM master key** (`sk-lab-master` by default); the real Anthropic key lives
> only inside the LiteLLM containers. To restore normal Claude Code, open a fresh
> terminal or `Remove-Item Env:ANTHROPIC_BASE_URL, Env:ANTHROPIC_API_KEY`.

### Single-backend (no fan-out, 1 call each)
```powershell
. .\scripts\use-litellm-passthrough.ps1   # Mode B only  (:4001)
. .\scripts\use-litellm-normalized.ps1    # Mode C only  (:4000)
```

## Where the data goes — 3 files, JSONL (one record per line)

| File | Mode | Contains |
|------|------|----------|
| `data/raw-proxy.jsonl` | A | `{request:{...}, response:{...}}` — verbatim bytes + reassembled SSE |
| `data/litellm-passthrough.jsonl` | B | LiteLLM passthrough view (tagged `service:passthrough`) |
| `data/litellm-normalized.jsonl` | C | normalized request + `request_to_provider` + response |

Both **requests and responses** are captured in every mode.

Inspect:
```powershell
python tools/show.py                                 # last raw-proxy record
python tools/show.py litellm-normalized.jsonl 3      # last 3 normalized records
python tools/show.py litellm-passthrough.jsonl 3
```

## What identifying data already exists (pure observation — no injection)

This lab captures only what the client and server already put on the wire — it
does **not** add tracking IDs of its own. The correlation data you can observe:

| Field | Comes from | Scope |
|-------|------------|-------|
| response `request-id` header + body `id` (`msg_…`) | Anthropic, per call | one request/response |
| `client_session_id` (`x-claude-code-session-id`) | Claude Code client | one Claude Code session |
| `client_agent_id` / `client_parent_agent_id` | Claude Code client | (sub)agent hierarchy |

The raw Anthropic API is **stateless** — there's no native cross-request session
id. The one you see only exists because the **Claude Code client** adds the
`x-claude-code-*` headers (the SDK/curl don't). Joining the *same prompt* across
A/B/C isn't possible from native data alone — fan-out makes two separate Anthropic
calls with different `request-id`s, and this lab deliberately doesn't inject a
shared id to bridge them.

### Example — `raw-proxy.jsonl` (streaming)
```jsonc
{
  "request":  { "method":"POST", "path":"/v1/messages",
                "headers": {"x-api-key":"sk-lab-mas…REDACTED", "anthropic-version":"2023-06-01"},
                "primary":"http://litellm-passthrough:4001/anthropic",
                "mirrors":["http://litellm-normalized:4000"],
                "body": {"model":"claude-sonnet-4-6","messages":[...],"tools":[...]} },
  "response": { "status":200, "is_stream":true,
                "sse_events":[ {"event":"message_start","data":{...}},
                               {"event":"content_block_delta","data":{"delta":{"text":"hel"}}},
                               {"event":"message_stop","data":{...}} ],
                "raw":"event: message_start\ndata: {...}\n\n…" }
}
```

## Mode D — capture on your subscription (no per-token billing)

Modes A/B/C all force **API-key billing** (they set `ANTHROPIC_API_KEY`). To capture
Claude Code on your **Pro/Max subscription** instead, use the mitmproxy forward proxy
— Claude Code keeps its OAuth login and still talks to `api.anthropic.com`; mitmproxy
just intercepts in the middle. This is the documented `HTTPS_PROXY` + `NODE_EXTRA_CA_CERTS`
path (same mechanism as corporate TLS-inspection proxies).

```powershell
# 1. Postgres first (owns the shared network the mitm container needs), then mitm
#    (first run writes the CA cert into ./mitmproxy/certs/)
docker compose -f attribution/docker-compose.yml up -d
docker compose -f docker-compose.subscription.yml up -d --build

# 2. in a separate terminal, route Claude Code through it (subscription preserved)
$env:HTTPS_PROXY = "http://localhost:8080"
$env:HTTP_PROXY  = "http://localhost:8080"
$env:NO_PROXY    = "localhost,127.0.0.1"
$env:NODE_EXTRA_CA_CERTS = (Resolve-Path .\mitmproxy\certs\mitmproxy-ca-cert.pem).Path
Remove-Item Env:ANTHROPIC_BASE_URL, Env:ANTHROPIC_API_KEY, Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
claude

# 3. inspect — either the fallback file, or Postgres directly (see Quick start above)
python tools/show.py mitm-subscription.jsonl
```

Key points:
- **Do NOT set `ANTHROPIC_BASE_URL` or `ANTHROPIC_API_KEY`** — the script unsets them so
  Claude Code falls back to subscription OAuth (its #6 credential). Setting a key would
  flip you to per-token API billing.
- **Don't use the fan-out for this** — LiteLLM injects its own `x-api-key`, overwriting
  your OAuth token. Subscription capture is mitmproxy-only.
- Output → `data/mitm-subscription.jsonl` (same record shape as Mode A: request +
  response + reassembled SSE; auth/cookie headers masked).
- **Caveat:** mitmproxy buffers each response, so live token streaming appears in bursts.
  Faithful for capture, slightly less smooth interactively.

Since `08-mitm-live-ingest.md`, this mode also writes straight to Postgres
(`sessions` + `raw_data`) as it captures — see "Deployment" below for the
remote-server access pattern, or `attribution/docs/specs/08-mitm-live-ingest.md`
for the full design.

## What about Claude Desktop?

Out of scope for v1 by design — it talks to the claude.ai backend (not the public
API) and likely uses TLS cert pinning, so it ignores `ANTHROPIC_BASE_URL`.
Capturing it needs mitmproxy + a custom CA and may still fail on pinning. Ask and
I'll add a mitmproxy-based Mode D.

## Caveats & honest limitations

- **Secrets:** the raw proxy masks `x-api-key`/`authorization` values by default
  (header name + short prefix kept). Set `REDACT_SECRETS=false` for full fidelity.
- **Compression:** the raw proxy forces `accept-encoding: identity` so logged
  bodies are always plaintext.
- **Passthrough logging (B):** callback coverage varies by LiteLLM version; trust
  A for raw bytes, use B to see how a gateway forwards them.
- **Adding other vendors:** add entries to `litellm/normalized.config.yaml`
  `model_list` (OpenAI, Gemini, …) — that's the payoff of the LiteLLM modes.
- **Pure Mode A (1 call, straight to Anthropic):** set the raw-proxy compose env to
  `PRIMARY_UPSTREAM=https://api.anthropic.com` and `MIRROR_UPSTREAMS=` (empty).

## Deployment (remote server, SSH-only access)

For running capture on a shared VM (AWS/GCP, whatever) instead of locally:

1. **Provision a VM** (any distro Docker runs on) and set up SSH key access —
   out of scope for this repo, but standard `ssh-copy-id` / cloud console
   key setup.
2. **Clone and start the stack** on the VM:
   ```bash
   git clone <this-repo-url>
   cd llm-traffic-lab
   docker compose -f attribution/docker-compose.yml up -d
   docker compose -f docker-compose.subscription.yml up -d --build
   ```
3. **Nothing is exposed publicly.** Both Postgres (`5432`) and the mitm proxy
   (`8080`) are bound to `127.0.0.1` on the VM — reachable only from the VM
   itself. The only way in is SSH, using the same key you already used to
   provision the box:
   ```bash
   ssh -L 5432:localhost:5432 -L 8080:localhost:8080 user@your-vm-host
   ```
   Leave that running while you work. Point local tools at `localhost` as
   usual through the tunnel:
   - DB clients (DBeaver, `psql`, etc.) → `localhost:5432`, same
     `finops`/`finops`/`finops` credentials as local dev.
   - Claude Code → `HTTPS_PROXY=http://localhost:8080` (same mechanism as
     `scripts/use-mitm-subscription.ps1`, just pointed at the tunnel instead
     of a local container) — **plus the CA cert step below**, which is still
     required even over the tunnel.
4. **Trust the proxy's CA cert (one-time per client machine).** mitmproxy
   generates its own self-signed CA the first time the container starts,
   written to `mitmproxy/certs/mitmproxy-ca-cert.pem` **on the VM**. The SSH
   tunnel forwards traffic but does not establish TLS trust, so each
   developer needs a local copy of that specific cert:
   ```bash
   scp user@your-vm-host:~/llm-traffic-lab/mitmproxy/certs/mitmproxy-ca-cert.pem .
   ```
   Then, alongside `HTTPS_PROXY` above:
   ```powershell
   $env:NODE_EXTRA_CA_CERTS = (Resolve-Path .\mitmproxy-ca-cert.pem).Path
   ```
   Without this, every intercepted HTTPS request fails with a certificate
   error — this is not optional. The cert is safe to copy around (it's a
   locally-generated CA, not a secret credential), but treat it as
   VM-specific: if the container's volume is ever wiped, it regenerates a
   *new* CA and every client needs the updated file.
5. **Updating:** `git pull` on the VM, then re-run the two `docker compose up
   -d` commands above (`--build` on the subscription one if `mitmproxy/`
   changed).

This avoids any public listener or proxy-auth setup beyond SSH, which is the
only network trust boundary. TLS trust for the mitm proxy's own interception
(step 4) is a separate, still-required concern — SSH gets you to the proxy,
the CA cert is what lets your client accept its intercepted connections.

## Layout

```
llm-traffic-lab/
  docker-compose.yml             raw-proxy + 2 litellm containers (fan-out)
  raw-proxy/                     Mode A — verbatim proxy w/ fan-out mirroring
  litellm/normalized.config.yaml Mode C config
  litellm/passthrough.config.yaml Mode B config
  litellm/custom_logger.py       JSONL logger (per-service file via SERVICE_TAG)
  litellm/config.yaml            legacy single-instance combined config (optional)
  sdk-probe/                     controllable sample-traffic generator
  scripts/                       dot-source to switch a shell between modes
  tools/show.py                  pretty-print captured records
  data/                          JSONL output (gitignored)
  attribution/                   Postgres + loader + workers (token attribution, see attribution/docs/)
  mitmproxy/                     Mode D addon (writes to Postgres directly, see attribution/docs/specs/08-mitm-live-ingest.md)
```
