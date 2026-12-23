# Workshop VM Distribution

Provisions per-student workshop VMs on Proxmox and hands them out through a web portal, using Guacamole for browser-based access.
Great for students to follow along with a hands-on box during a workshop, or to give take-home practice VMs.


## Requirements
- Python 3
- A Proxmox cluster with an API token
- A Guacamole server
- A template VM (with `qemu-guest-agent` installed) to clone from

## Setup
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with your Proxmox and Guacamole details:

- `PROXMOX_URL`, `PROXMOX_USER`, `PROXMOX_TOKEN_NAME`, `PROXMOX_TOKEN_SECRET`, `PROXMOX_NODE`, `VERIFY_SSL`
- `GUACAMOLE_URL`, `GUACAMOLE_INTERNAL_URL`, `GUACAMOLE_KEY`
- `ADMIN_PASSWORD`, `ADMIN_USERNAME` (optional, default `admin`), `LOG_FILE`, `PORT`
- `VMID_START` (optional, default 100): the first VMID a provisioned VM gets; later VMs count up from there
- `WORKSHOP_POOL` (optional): Proxmox resource pool to place new VMs in, for API tokens whose permissions are scoped to a pool
- `PUBLIC_URL` (optional): address players use for this portal, when a trusted caller reaches it by a different host name
- `PORTAL_API_SECRET` (optional): shared secret for trusted callers (prebind claims, the rate-limit exemption)
- `PREBIND_COMMAND` / `PREBIND_COMMAND_WINDOWS` (optional): shell-style command template with `{code}`, run inside the guest after a prebound claim is opened (Windows/RDP pools use the `_WINDOWS` one)

Template VM id/username/password, access method, VM count, and link duration aren't in `.env`; they're entered per pool, either in the admin "New pool" form or interactively when running `provision.py` directly.

## CLI Usage
1. Provision VMs (writes `pool.json`; prompts for access method, template VM id/username/password, VM count, and link TTL):
   ```bash
   python provision.py
   ```
2. Start the portal (serves `index.html` on `http://0.0.0.0:5000`, students claim a VM at `/api/claim`):
   ```bash
   gunicorn -w 1 --threads 32 -b 0.0.0.0:5000 server:app
   ```
   `-w 1` is required: pool/job state and the VM-reaper thread live in process memory, so extra worker processes would each keep their own out-of-sync copy. `--threads` gives concurrency within that one process instead; requests mostly wait on Proxmox and Guacamole, so the thread count isn't tied to cores (`deploy/run.sh` reads `GUNICORN_THREADS`, default 32). (`python server.py` still works for quick local testing, but runs Flask's unhardened dev server.)
3. Tear down workshop VMs when done (interactive confirmation, only removes `workshop-`-prefixed VMs that are still tracked in `pool.json`):
   ```bash
   python destroy.py
   ```

## Deployment
You can deploy the whole stack with the deploy script: `sudo bash deploy/setup.sh`. It prompts for the Proxmox host, user, API token name and secret, node, and the public Guacamole URL; for a non-interactive run export those first (along with overrides like `APP_DIR` or `PORT`), with `PROXMOX_TOKEN_NAME` and `PROXMOX_TOKEN_SECRET` required. It installs the Guacamole docker stack, clones and sets up the app, writes `.env`, and installs `deploy/workshop-vm.service`, a `workshop-vm` systemd service that runs the portal via `deploy/run.sh` (the gunicorn command above). Guacamole runs with encrypted JSON auth only, so it has no login accounts. Stacks deployed before this had a Postgres-backed `guacadmin`/`guacadmin` account; re-running the script removes the `guac_postgres` container, and `docker volume rm guacamole_stack_postgres_data` removes the leftover data.

## Student portal
The main page shows one button per saved pool; picking one claims a free VM from that pool and redirects to its Guacamole session. Claim links (`/claim?code=CODE`) identify a pool by code alone and claim (or provision) immediately on load. When a claim lands on a pool with none free and the pool is a dispenser, a fresh VM is provisioned on the spot while the page shows progress, then redirects. The "Enter code" button is an alternate way to claim: type a pool's code and you get a machine from that pool without picking it by name. Pools with no free VMs that are not dispensers don't show a button. Private pools are hidden from the page entirely and can only be claimed by entering their code. Each browser can hold up to `MAX_VMS` machines at once (default 2, set it in `.env`). The page lists your machines with per-machine Reconnect and Release buttons: Reconnect re-opens one with a fresh session token, Release immediately destroys it and frees the seat, and an expired machine is swapped for a free replacement from the same pool on the next visit. Every portal load silently re-mints a fresh session link for each held machine (new token, current VM IP), so links keep working after the workshop VMs or Guacamole restart; just reopen the portal. Old links opened directly can still idle out, the portal is the way back in.

### How long a VM lives

Every VM carries a **lease deadline** (`expires_at`). A claim sets it to the
pool's lifetime — `guac_link_ttl_seconds`, 2 h by default — and the reaper
destroys any VM past its deadline, **claimed or not**. The Guacamole session
minted for a VM lives for the time left on its lease, so reopening a link never
outlives the VM.

A caller that intends to keep VMs in use renews their lease with
`POST /api/admin/lease` (Basic admin auth), body
`{"pool_code": "ABCDE", "seconds": 1800}` and/or `{"uids": ["..."]}`. A
renewal raises the deadline to `max(current, now + seconds)` and never shortens
it; `seconds` must be between 60 and 86400. A client that keeps renewing keeps
its VMs alive indefinitely; a client that stops (or a crashed one) lets them
expire on the last deadline it set. `pool_code` covers every non-released VM in
that pool (claimed and idle spares alike); `uids` targets individual VMs. The
endpoint never calls Proxmox and never mints a session, so it is safe while a
pool is paused.

The browser portal does not renew: a browser-claimed VM keeps its original
pool lifetime. `POST /api/admin/extend` (`{"vmid": 301, "hours": 3}`) remains
the manual way to give one VM more time, and `PUT /api/admin/pools/<code>`
changes the lifetime future claims on that pool get.

### Rate limits
Limits are per person, never per network, so a class behind one address is not blocked by its own size. Per minute: 15 each for claiming, entering a code, reconnecting and releasing; 30 for opening a prebound link; 40 for refreshing held machines on page load; 60 for polling a VM being provisioned; 60 per admin action.

A person is a hash of their address, User-Agent and a random `visitor` cookie that lasts a day; it keys the rate limits and the per-person VM cap (`MAX_VMS`), with only a short hash of it stored on claimed pool entries. Clearing cookies mints a new person, so the cap is a fair-share limit, not a hard boundary. Callers sending a valid `X-Portal-Secret` skip the limits on claims, polling, join-code changes and releases. The `/admin` and `/api/admin/*` routes are the exception: they key on the client address alone (60 per minute), because the browser key is client-controlled and keying admin auth by it left password guessing unthrottled. Use a long random `ADMIN_PASSWORD` anyway.

## Prebound claims

A trusted caller (a scoring engine, for example) can claim a VM that joins itself to a competition. It sends the header `X-Portal-Secret` (the value of `PORTAL_API_SECRET`) and adds `"prebind": {"code": "<one-time join code>", "back_url": "<http(s) page>"}` to `POST /api/claim`. The response includes `open_url` (`/r/<uid>`) next to the raw Guacamole `url`; a claim answered with a ticket returns it from `GET /api/redeem/<ticket>`, which the caller must poll, since that is also when the code is attached to the VM.

Opening the link mints a fresh session and first runs `PREBIND_COMMAND` (`PREBIND_COMMAND_WINDOWS` for RDP pools) in the guest through qemu-guest-agent. Backslashes in the Windows command are literal. The work runs in the background: `POST /api/open/<uid>` returns the finished session, or 503 if the VM is not ready within 40 seconds (the work continues, so a retry picks it up). With `?poll=1`, as the page uses, it answers 202 with a `job` id after two seconds; repeat with `&job=<id>` until it returns the result. If the join fails, the page says why and links to the VM anyway and back to `back_url`. `POST /api/prebind` with `{"uid", "code", "back_url"}` replaces a code that is about to expire. An expired or released VM returns 410 with the link back; once it has been destroyed, 404 without one.

`/r/<uid>` is a capability URL: anyone holding it can open the VM. The Proxmox token needs `VM.GuestAgent.Unrestricted` to run the command, in addition to the `VM.GuestAgent.Audit` used for IP discovery.

## Admin portal
The admin page provides a web UI for provisioning and destroying VMs. You can set the `ADMIN_PASSWORD` (and optionally `ADMIN_USERNAME`, default `admin`) in `.env`; Basic auth checks both, constant-time. Saved pools are listed as rows in a single panel, sorted by most recent use or edit, and organized under tabs (all, workshop, challenge, generic) with per-tab counts. The search bar and filters (all, in use, free, dispenser, private) apply within the active tab, and typing in the search box jumps to the all tab. Each row lines up the pool name, claim code (click to copy), OS, group, in-use/total counts, a claim-link copy button and edit button that appear on hover, a lock that toggles the pool between public and private, a delete button, and a one-click Deploy with a VM count (blue for Windows pools, green for Linux). On touch screens the buttons are always visible and the rows stack.

You create pools with the New pool dialog: a name and group, the template (access method, VM ID, username, password), and the claim behavior (VM count, VM lifetime in hours, Dispenser and Private switches). A dispenser pool provisions a fresh VM whenever someone claims from it and the pool has none free. A private pool is hidden from the main page and can only be claimed by trusted callers sending `X-Portal-Secret` — a player-facing claim or code redemption of a private pool is refused like an unknown code. The same dialog renames, reconfigures, or deletes an existing pool. Every pool is assigned a 5-character claim code automatically; the code is the pool's permanent ID, so claim links keep working and pool names can be changed at any time without touching existing VMs.

Below the pools is the live VM table (grouped by pool) with destroy actions for selected or all VMs, extend for selected VMs, plus a job log while provisioning or destroying runs. A View server logs button at the bottom of the page opens the last 1000 lines of `server.log` in a modal with a search box that filters lines as you type.

## Pause / resume a pool (competition break)

A manager can freeze a pool and cut VM access for a between-period break, then
give the same VMs back. The portal owns the cut because it holds the Proxmox
credentials and the VM/claim state; the manager calls these endpoints.

- `POST /api/admin/pools/<code>/pause` body
  `{"mode": "suspend"|"stop", "todisk": true, "paused_at": <epoch>}` — marks the
  pool paused immediately (new claims, opens, reconnects and pre-deploys are
  refused with 423), starts a pause job, and suspends/stops every VM in the
  pool. `suspend` (default, to disk) preserves the guest state; `stop` is a
  harder reset that can lose in-memory state. Returns `{job_id, paused_at}`;
  poll `GET /api/admin/job/<job_id>`.
- `POST /api/admin/pools/<code>/resume` body `{"paused_s": <seconds>}` — resumes
  or starts every paused VM, extends each claim's `expires_at` by the pause,
  clears the paused flag, and returns the job. The pool stays gated until the
  job finishes.
- While paused the reaper skips the pool, so no VM is destroyed; claims/opens
  return `423`; admin `redeploy`/pool edits are refused; admin destroy/delete
  still work for teardown.
- Both endpoints are idempotent and need the same `ADMIN_PASSWORD` Basic auth
  used elsewhere under `/api/admin/*`. The pause job suspends in place; it
  never deletes or re-clones anything.
- Existing Guacamole sessions are cut from the guest side by the suspend; new
  sessions are refused by the gates. An explicit Guacamole admin-token close is
  optional and not required.

Automation can call these endpoints to keep its own freeze active until the
cut is complete and retry a failed portal call.

## Tests
`pip install pytest`, then `python -m pytest`. They run offline and never contact Proxmox or Guacamole.

## Notes
Prefer a least-privilege Proxmox API token over `root@pam`: a dedicated user with `PVEVMAdmin` on the workshop VMs and template plus `Datastore.AllocateSpace` on the clone storage (and `SDN.Use` on the bridge on PVE 8+) is the usual starting point; confirm with a test deploy.

State lives in `pool.json` (claims + per-VM credentials), `configs.json` (saved pools, keyed by pool code) and `building.json` (VMs being built); all are gitignored. If the portal restarts during a build, it destroys the half-built VM about a minute later. On startup the server re-keys `configs.json` by pool code (regenerating any duplicates) and migrates `pool.json` entries that still reference pools by name. Server, provisioning, and teardown output also goes to `server.log`; set `LOG_FILE` to change the location.
