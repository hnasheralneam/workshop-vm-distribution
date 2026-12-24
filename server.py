import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import shlex
import threading
import time
import uuid
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_from_directory
from flask_limiter import Limiter
from flask_limiter.errors import RateLimitExceeded
from flask_limiter.util import get_remote_address

import applog
import destroy
import guest
import poolstore
import provision

load_dotenv()

BASE_DIR = Path(__file__).parent
POOL_FILE = BASE_DIR / "pool.json"
CONFIGS_FILE = BASE_DIR / "configs.json"
REAP_INTERVAL_SECONDS = int(os.getenv("REAP_INTERVAL_SECONDS", "60"))
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
# The Basic-auth username is part of the credential too (default matches the
# long-standing "admin" login); an empty setting falls back to the default so
# the username check can never be configured away.
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME") or "admin"
MAX_VMS = int(os.getenv("MAX_VMS", "2"))
# Prebind handoff: a trusted caller sends a one-time join code with a claim;
# the portal runs the configured join command inside the VM when the player
# opens the link. Disabled unless PORTAL_API_SECRET is set and a command is
# configured.
PREBIND_SECRET = os.getenv("PORTAL_API_SECRET", "")
# Shell-style command template, ``{code}`` is replaced by the join code. Use
# PREBIND_COMMAND_WINDOWS for RDP (Windows) pools.
PREBIND_COMMAND = os.getenv("PREBIND_COMMAND", "")
PREBIND_COMMAND_WINDOWS = os.getenv("PREBIND_COMMAND_WINDOWS", PREBIND_COMMAND)
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
JOIN_CODE_RE = re.compile(r"^[A-Z0-9]{4,64}$")

app = Flask(__name__, static_folder=None)
# Reject oversized request bodies with a JSON 413 instead of reading them.
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
VISITOR_COOKIE = "visitor"


def browser_key():
    """Who a request counts against: one browser, not its whole network.

    The User-Agent alone is identical across a lab of managed laptops, so a
    random cookie set by the portal page separates those. The key feeds the
    rate limits (kept in memory) and the per-visitor VM cap (only a short
    hash of it is stored on claimed pool entries). A client can fake both,
    so this shares capacity fairly but does not stop a determined attacker."""
    parts = (request.headers.get("User-Agent", ""),
             request.cookies.get(VISITOR_COOKIE, ""))
    digest = hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
    return f"{get_remote_address()}:{digest}"


def admin_key():
    """Rate-limit key for /admin and /api/admin/*: the client address alone.

    The browser key is built from client-controlled inputs (User-Agent and
    the visitor cookie), so keying admin auth by it let a password guesser
    rotate either and mint a fresh bucket per request — the admin limit never
    fired. Admin traffic is one operator behind one address, so a per-address
    cap is both simple and a real brute-force backstop."""
    return get_remote_address()


limiter = Limiter(app=app, key_func=browser_key, default_limits=[])
ADMIN_LIMIT = "60/minute"

ticket_lock = threading.Lock()
job_lock = threading.Lock()
jobs = {"provision": None, "destroy": None, "pause": None, "resume": None}


@app.errorhandler(RateLimitExceeded)
def rate_limited(exc):
    # Retry-After so well-behaved clients back off instead of retrying blind.
    # flask-limiter exposes the reset delay differently across versions, so
    # read it defensively and fall back to the message's one minute.
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is None:
        limit = getattr(exc, "limit", None)
        reset_at = getattr(limit, "reset_at", None) if limit is not None else None
        if reset_at:
            try:
                retry_after = max(1, int(reset_at - time.time()))
            except (TypeError, ValueError):
                retry_after = None
    try:
        seconds = max(1, int(retry_after)) if retry_after is not None else 60
    except (TypeError, ValueError):
        seconds = 60
    resp = jsonify(detail="Too many requests. Please wait a minute and try again.")
    resp.status_code = 429
    resp.headers["Retry-After"] = str(seconds)
    return resp


@app.errorhandler(413)
def body_too_large(exc):
    return jsonify(detail="Request body too large."), 413


CLAIM_GRACE_SECONDS = 120

#: A VM's default lifetime (and the lifetime of the Guacamole session minted
#: for it) when its pool config has no ``guac_link_ttl_seconds``.
DEFAULT_VM_TTL_SECONDS = 7200

#: Bounds on one lease renewal (POST /api/admin/lease). A renewal can only
#: raise a VM's deadline up to this far ahead; a caller that keeps renewing
#: keeps the VM alive, one that stops lets it expire.
LEASE_SECONDS_MIN = 60
LEASE_SECONDS_MAX = 24 * 3600

#: Cap on how many VMs one admin action may request (env-overridable).
MAX_VM_COUNT = int(os.getenv("MAX_VM_COUNT", "500"))

#: Bounds on POST /api/admin/extend's ``hours``.
MAX_EXTEND_HOURS = 720

#: Cap on the pause credit POST /api/admin/pools/<code>/resume adds back to
#: each VM's lease (30 days).
PAUSED_S_MAX = 30 * 86400


def is_expired(entry, grace=0):
    return entry.get("expires_at") is not None and time.time() + grace >= entry["expires_at"]


def is_available(entry):
    # A retired VM was already used by someone and only waits for the reaper;
    # extending its deadline must never put it back in circulation.
    return not entry["claimed"] and not entry.get("retired") and not entry.get("reserved") and not entry.get("destroying") and not is_expired(entry, CLAIM_GRACE_SECONDS)


def entry_ref(entry):
    return entry.get("pool_code") or entry.get("pool")


def pool_config(code):
    return load_configs().get(code) or {}


def pool_paused(code):
    return bool(pool_config(code).get("paused_at"))


def paused_response(back_url=""):
    return jsonify(valid=False, paused=True,
                   detail="The organizers have paused this competition. "
                          "Your VM and score are safe; access returns when "
                          "they resume.", back_url=back_url), 423


def identity_match(entry, uid, url):
    if entry.get("uid"):
        return isinstance(uid, str) and uid == entry["uid"]
    return isinstance(url, str) and bool(url) and url in (entry.get("url"), entry.get("prev_url"))


def find_entry(entries, uid, url):
    return next((e for e in entries if identity_match(e, uid, url)), None)


class ConfigsCorruptError(RuntimeError):
    """configs.json exists but does not parse as JSON."""


class PoolCorruptError(RuntimeError):
    """pool.json exists but does not parse as JSON."""


def load_pool():
    """load_pool() with the configs.json error shape.

    A corrupt pool.json used to surface from public endpoints as an
    unhandled 500 HTML page; translate it so every route answers the same
    clean 503 JSON as a corrupt configs.json."""
    try:
        return poolstore.load(POOL_FILE)
    except json.JSONDecodeError as exc:
        applog.log.error(f"pool.json is corrupt: {exc}")
        raise PoolCorruptError(f"pool.json is corrupt: {exc}") from exc


def update_pool(fn, factory=list):
    """update_pool(...) with the same error translation."""
    try:
        return poolstore.update(POOL_FILE, fn, factory)
    except json.JSONDecodeError as exc:
        applog.log.error(f"pool.json is corrupt: {exc}")
        raise PoolCorruptError(f"pool.json is corrupt: {exc}") from exc


def load_configs():
    if not CONFIGS_FILE.exists():
        return {}
    with open(CONFIGS_FILE, "r") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError as exc:
            applog.log.error(f"configs.json is corrupt: {exc}")
            raise ConfigsCorruptError(f"configs.json is corrupt: {exc}") from exc


@app.errorhandler(ConfigsCorruptError)
def configs_corrupt(exc):
    # A corrupt configs.json must never look like "no pools, nothing paused":
    # fail loudly instead of serving claims or reaping paused pools.
    return jsonify(detail="The portal configuration is unreadable right now. "
                          "Please contact the administrator."), 503


@app.errorhandler(PoolCorruptError)
def pool_corrupt(exc):
    # Same contract as a corrupt configs.json: fail loudly, never serve
    # claims or reaps from a pool state that could not be read.
    return jsonify(detail="The portal's VM pool state is unreadable right now. "
                          "Please contact the administrator."), 503


def update_configs(fn, factory=dict):
    """poolstore.update on configs.json with the read path's error shape.

    poolstore loads the file before applying ``fn``; on a corrupt configs.json
    that load raises a plain json.JSONDecodeError, which used to surface from
    the admin write routes as an unhandled 500 HTML page. Translate it into
    ConfigsCorruptError so writes answer the same clean 503 JSON as reads."""
    try:
        return poolstore.update(CONFIGS_FILE, fn, factory)
    except json.JSONDecodeError as exc:
        applog.log.error(f"configs.json is corrupt: {exc}")
        raise ConfigsCorruptError(f"configs.json is corrupt: {exc}") from exc


def entry_ttl(entry):
    """The lifetime a pool gives a VM (initial lease and idle timeout).

    Clamped to the range the admin routes accept, so a pre-existing
    out-of-range ``guac_link_ttl_seconds`` in configs.json cannot mint
    absurdly short or long leases; an unparseable value falls back to the
    default."""
    config = load_configs().get(entry_ref(entry))
    ttl = (config or {}).get("guac_link_ttl_seconds", DEFAULT_VM_TTL_SECONDS)
    try:
        ttl = int(ttl)
    except (TypeError, ValueError):
        ttl = DEFAULT_VM_TTL_SECONDS
    return min(max(ttl, provision.GUAC_LINK_TTL_MIN), provision.GUAC_LINK_TTL_MAX)


def remaining_ttl(entry, now=None):
    """Seconds of life left on a VM's lease, floored at the mint minimum."""
    now = time.time() if now is None else now
    expires = entry.get("expires_at")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return entry_ttl(entry)
    return max(60, int(expires - now))


def config_os(config):
    return "Windows" if config.get("template_vm_access_method") == "rdp" else "Linux"


def config_pool_name(config):
    # Never hand a non-string name to the sorted() pool listings: a legacy or
    # hand-edited configs.json holding e.g. an integer pool_name must not
    # crash /api/types and /api/admin/pools — fall back to the OS label.
    name = config.get("pool_name")
    return name if isinstance(name, str) and name else config_os(config)


def ref_label(configs, ref):
    config = configs.get(ref)
    return config_pool_name(config) if config else ref


CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def generate_pool_code(used):
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(5))
        if code not in used:
            return code


def normalize_code(code):
    return code.strip().upper() if isinstance(code, str) else ""


class InvalidJsonBody(Exception):
    """The request body is not a JSON object (or holds NaN/Infinity)."""


@app.errorhandler(InvalidJsonBody)
def invalid_json_body(exc):
    return jsonify(detail=str(exc)), 400


def _reject_non_finite(value):
    """Reject NaN/Infinity anywhere in a parsed JSON body.

    Python's json accepts them as literals; without this, int(Infinity)
    raises OverflowError and a client error becomes a 500."""
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidJsonBody("Non-finite numbers (NaN/Infinity) are not allowed.")
    if isinstance(value, dict):
        for item in value.values():
            _reject_non_finite(item)
    elif isinstance(value, list):
        for item in value:
            _reject_non_finite(item)


def json_body():
    """The request's JSON object body; {} for a body-less request.

    A non-empty body that does not parse to a JSON object is a client
    error, not an empty request."""
    if not request.get_data():
        return {}
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise InvalidJsonBody("Request body must be a JSON object.")
    _reject_non_finite(body)
    return body


def prebind_authorized():
    supplied = request.headers.get("X-Portal-Secret", "")
    return bool(PREBIND_SECRET) and hmac.compare_digest(
        supplied.encode(), PREBIND_SECRET.encode())


def prebind_refused():
    detail = ("Prebind is disabled: PORTAL_API_SECRET is not set on the portal."
              if not PREBIND_SECRET else "Missing or wrong X-Portal-Secret.")
    return jsonify(detail=detail), 403


def clean_back_url(value):
    """The caller's return link, or "" unless it is a plain web address."""
    url = str(value or "").strip()[:500]
    return url if re.match(r"https?://", url, re.IGNORECASE) else ""


def engine_request():
    """Rate-limit exemption for trusted backend callers (shared-secret).

    A class joining at once makes one backend claim and poll for everyone; the
    limits are for individual browsers, not for one trusted backend."""
    return prebind_authorized()


def claimant_key():
    """The claim-counting identity for this request, or None for trusted
    backends (exempt from the per-visitor VM cap). Only a short hash is
    stored on pool entries — never the raw address or cookie."""
    if engine_request():
        return None
    return hashlib.sha256(browser_key().encode()).hexdigest()[:16]


def active_claims(key):
    """VMs this visitor currently holds: claimed, and not released, retired,
    being destroyed or expired."""
    return sum(1 for e in load_pool()
               if e.get("claimant") == key and e.get("claimed")
               and not e.get("released") and not e.get("retired")
               and not e.get("destroying") and not is_expired(e))


def over_claim_limit(key):
    # Soft limit: clearing cookies mints a new identity, so this shares
    # capacity fairly instead of stopping a determined attacker.
    return key is not None and active_claims(key) >= MAX_VMS


def claim_limit_response():
    return jsonify(detail=f"You already have {MAX_VMS} machines. "
                          "Release one to claim another."), 403


def parse_prebind(body):
    """Validated prebind state for a claim, or None when not requested."""
    raw = body.get("prebind")
    if not isinstance(raw, dict) or not raw.get("code"):
        return None
    code = str(raw["code"]).strip().upper()
    if not JOIN_CODE_RE.match(code):
        return None
    return {"code": code,
            "back_url": clean_back_url(raw.get("back_url")),
            "done": False, "error": None, "attempt_at": 0.0}


def open_base():
    return PUBLIC_URL or request.host_url.rstrip("/")


def open_url_for(uid):
    return f"{open_base()}/r/{uid}" if uid else None


def attach_prebind(uid, prebind):
    """Attach (or refresh) the prebind state on the pool entry for uid."""
    if not uid or not prebind:
        return

    def apply(entries):
        for entry in entries:
            if entry.get("uid") == uid:
                current = entry.get("prebind")
                if isinstance(current, dict):
                    current.update(prebind)
                else:
                    entry["prebind"] = dict(prebind)
        return entries

    update_pool(apply)


def update_prebind(uid, **fields):
    def apply(entries):
        for entry in entries:
            if entry.get("uid") == uid and isinstance(entry.get("prebind"), dict):
                entry["prebind"].update(fields)
        return entries

    update_pool(apply)


def prebind_argv(entry, code):
    """The join command for this machine's OS, from PREBIND_COMMAND(_WINDOWS).

    The template may contain ``{code}``; it is split shell-style, so quote any
    path containing spaces. Backslashes are literal in the Windows template,
    where they are path separators rather than escapes."""
    windows = (entry.get("access_method") or "").lower() == "rdp"
    template = PREBIND_COMMAND_WINDOWS if windows else PREBIND_COMMAND
    if not template:
        return None
    lexer = shlex.shlex(template.replace("{code}", code), posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if windows:
        lexer.escape = ""
    return list(lexer)


#: Guest-exec budget for one prebind join command. Sized to the agent join's
#: worst case (huitz agent/join.py: _post_join makes up to 6 attempts at 15 s
#: each with ~22 s of backoff, then up to three schtasks calls at 20 s each
#: plus a 2 s settle and the 25 s first-checkin wait -- about 200 s) with
#: margin for the cold-clone DNS/AD warm-up seen on fresh DC templates, and
#: kept bounded because the open job holds a portal thread while it runs.
#: The engine's console-open budget (huitz engine/workshop.py
#: OPEN_TOTAL_WAIT_S = 420 s) covers guest.py wait_ready's 120 s boot wait +
#: this window + a mint margin with headroom, so the engine never gives up
#: on an open job the portal is still legitimately running.
PREBIND_JOIN_TIMEOUT_S = 240.0


def run_prebind_join(entry, prebind):
    """Run the configured join command in the guest once. Returns (ok, detail)."""
    now = time.time()
    if now - float(prebind.get("attempt_at") or 0) < 15 and prebind.get("error"):
        return False, prebind["error"]  # don't hammer a VM that just failed
    try:
        argv = prebind_argv(entry, prebind["code"])
        detail = "no prebind command is configured on the portal"
    except ValueError as exc:
        argv = None
        detail = f"the portal's prebind command is malformed: {exc}"
    if not argv:
        update_prebind(entry["uid"], error=detail)
        applog.log.info(f"Prebind {entry['uid']}: {detail}")
        return False, detail
    update_prebind(entry["uid"], attempt_at=now)
    try:
        config = destroy.build_config()
        proxmox = destroy.get_proxmox_client(config)
        status = guest.run(proxmox, config["proxmox_node"], entry["vmid"],
                           argv, timeout_s=PREBIND_JOIN_TIMEOUT_S)
    except Exception as exc:
        detail = f"automatic join failed: {exc}"
        update_prebind(entry["uid"], error=detail)
        applog.log.info(f"Prebind {entry['uid']}: {detail}")
        return False, detail
    out = ((status.get("out-data") or "") + (status.get("err-data") or "")).strip()
    # A process killed by a signal reports "signal" and no exitcode at all.
    if status.get("exitcode") == 0:
        update_prebind(entry["uid"], done=True, error=None)
        applog.log.info(f"Prebind {entry['uid']}: joined")
        return True, None
    detail = out[-400:] or (
        f"prebind command was killed (signal {status.get('signal')})"
        if status.get("exitcode") is None
        else f"prebind command exited {status['exitcode']}")
    update_prebind(entry["uid"], error=detail)
    applog.log.info(f"Prebind {entry['uid']} failed: {detail}")
    return False, detail


def unreserve(entries, vmid):
    for entry in entries:
        if entry["vmid"] == vmid and entry.get("reserved"):
            del entry["reserved"]
    return entries


def remove_dead_entry(entries, vmid):
    return [e for e in entries if e["vmid"] != vmid]


def finalize_reservation(entries, vmid, url, state, ttl):
    for entry in entries:
        if entry["vmid"] == vmid and entry.get("reserved"):
            del entry["reserved"]
            entry["claimed"] = True
            entry["url"] = url
            entry["expires_at"] = time.time() + ttl
            if "uid" not in entry:
                entry["uid"] = uuid.uuid4().hex
            if state.get("claimant"):
                entry["claimant"] = state["claimant"]
            state["uid"] = entry["uid"]
            state["expires_at"] = entry["expires_at"]
            state["done"] = True
    return entries


def finalize_claim(final_entry, url, state, ttl):
    update_pool(lambda es: finalize_reservation(es, final_entry["vmid"], url, state, ttl))
    return bool(state.get("done"))


#: How long a web request may wait for a VM to report its address. Longer waits
#: belong on a background thread, or a few dead VMs would hold every server thread.
REQUEST_IP_TIMEOUT = 5


def mint_session_url(entry, ttl, **kwargs):
    """Mint a session URL, refreshing the per-pool guac_security override from
    the live pool config (configs.json). Entries carry the value from
    provisioning time, but an admin PUT /api/admin/pools/<code> may have
    changed or cleared it since; provision.mint_session_url rebuilds its
    config from the entry alone, so without this refresh the override never
    reaches guacd and every minted token falls back to security="tls"."""
    enriched = dict(entry)
    try:
        enriched["guac_security"] = pool_config(entry_ref(entry)).get("guac_security") or ""
    except Exception:
        pass  # keep the entry's stored value; config errors fail loudly in entry_ttl
    return provision.mint_session_url(enriched, ttl, **kwargs)


def mint_or_prune(entry, ttl, pool_predicate, log_prefix, ip_timeout=REQUEST_IP_TIMEOUT):
    """Mint a session URL for entry. If its VM was removed externally, prune
    it from pool.json and retry once against another matching entry. Any other
    failure keeps the reservation and is reported as transient."""
    current = entry
    for _ in range(2):
        try:
            return mint_session_url(current, ttl, ip_timeout=ip_timeout), current, False
        except provision.VMNotFoundError:
            applog.log.info(
                f"{log_prefix}: VM {current['vmid']} not found on Proxmox "
                f"(removed externally); pruned from pool.json"
            )
            state = {}

            def prune_and_pick(entries, cur=current, state=state):
                entries = remove_dead_entry(entries, cur["vmid"])
                candidates = [e for e in entries if pool_predicate(e)]
                if candidates:
                    nxt = random.choice(candidates)
                    nxt["reserved"] = True
                    state["next"] = nxt
                return entries

            update_pool(prune_and_pick)
            if "next" not in state:
                return None, None, False
            current = state["next"]
        except Exception as exc:
            applog.log.info(f"{log_prefix}: mint failed for VM {current['vmid']}: {exc}")
            return None, current, True
    return None, current, True


def prune_removed(prefix, entry):
    applog.log.info(f"{prefix}: VM {entry['vmid']} not found on Proxmox (removed externally); pruned from pool.json")
    update_pool(lambda es: remove_dead_entry(es, entry["vmid"]))


GHOST_SWEEP_GRACE_SECONDS = 120


def proxmox_target_for_pool(ref):
    config = load_configs().get(ref) or {}
    return provision.build_config(config)


def sweep_ghost_vms():
    configs = load_configs()
    entries = load_pool()
    eligible = [e for e in entries if entry_ref(e) in configs and time.time() - e.get("created_at", 0) >= GHOST_SWEEP_GRACE_SECONDS]

    by_target = {}
    for entry in eligible:
        config = proxmox_target_for_pool(entry_ref(entry))
        key = (config["proxmox_host"], config["proxmox_node"])
        by_target.setdefault(key, (config, []))[1].append(entry)

    ghost_vmids = set()
    for (host, node), (config, target_entries) in by_target.items():
        try:
            proxmox = destroy.get_proxmox_client(config)
            live_vmids = {vm["vmid"] for vm in destroy.list_workshop_vms(proxmox, node)}
        except Exception as exc:
            applog.log.info(f"Sweep: could not list live VMs for {host}/{node}: {exc}; skipping this target")
            continue
        for entry in target_entries:
            if entry["vmid"] not in live_vmids:
                ghost_vmids.add(entry["vmid"])

    # 2026-10-30 fix: pool configs can be deleted while dead VMs they once
    # spawned stay tracked in pool.json; those entries are invisible to the
    # per-target sweep above and stick in the UI forever as "expired" ghosts.
    orphaned = [e for e in entries if entry_ref(e) not in configs
                and time.time() - e.get("created_at", 0) >= GHOST_SWEEP_GRACE_SECONDS]
    if orphaned:
        try:
            default_cfg = destroy.build_config()
            proxmox = destroy.get_proxmox_client(default_cfg)
            all_vmids = {int(v["vmid"]) for v in proxmox.nodes(default_cfg["proxmox_node"]).qemu.get()}
            for entry in orphaned:
                if entry.get("vmid") not in all_vmids:
                    ghost_vmids.add(entry["vmid"])
        except Exception as exc:
            applog.log.info(f"Sweep: could not check orphaned-pool entries: {exc}; skipping")


    if not ghost_vmids:
        return
    for vmid in ghost_vmids:
        applog.log.info(f"Sweep: VM {vmid} not found on Proxmox (removed externally); pruned from pool.json")
    update_pool(lambda es: [e for e in es if e["vmid"] not in ghost_vmids])
    applog.log.info(f"Sweep: pruned {len(ghost_vmids)} ghost VM(s) from pool.json")


def clean_abandoned_builds():
    """Destroy VMs whose build was cut off by a restart or crash."""
    records = provision.abandoned_builds()
    if not records:
        return
    tracked = {entry["vmid"] for entry in load_pool()}
    config = destroy.build_config()
    proxmox = destroy.get_proxmox_client(config)
    node_name = config["proxmox_node"]
    for record in records:
        vmid, name = record["vmid"], record["name"]
        try:
            if vmid not in tracked:
                try:
                    vm = proxmox.nodes(node_name).qemu(vmid).config.get()
                except Exception as exc:
                    if not provision._looks_like_missing_vm(exc):
                        raise
                    vm = None
                if vm is None and time.time() - record["created_at"] < 120:
                    continue  # the clone request may still be on its way
                if vm is not None and vm.get("lock"):
                    continue  # still cloning; its name is not set yet
                if vm is not None and vm.get("name") == name:
                    applog.log.info(f"[{vmid}] Build of {name} was interrupted; destroying it")
                    destroy.destroy_worker(proxmox, node_name, vmid, name, applog.log.info)
            provision.end_build(vmid)
        except Exception as exc:
            applog.log.info(f"[{vmid}] Cleaning up an interrupted build failed, will retry: {exc}")


def reap_expired_vms():
    """run_teardown also prunes the VMs it destroys from pool.json. It runs
    alongside admin jobs: each pass marks the VMs it takes."""
    while True:
        time.sleep(REAP_INTERVAL_SECONDS)
        try:
            entries = load_pool()
        except (OSError, json.JSONDecodeError):
            continue
        if any(is_expired(entry) for entry in entries):
            try:
                paused_codes = {code for code, cfg in load_configs().items()
                                if cfg.get("paused_at")}
                results = destroy.run_teardown(
                    destroy.build_config(), mode="expired",
                    skip_pool_codes=paused_codes)
                applog.log.info(f"Reaper: destroyed {len(results)} expired VM(s)")
            except ConfigsCorruptError as exc:
                applog.log.error(f"Reaper: {exc}; skipping teardown this cycle")
            except Exception as exc:
                applog.log.info(f"Reaper: teardown failed, will retry next cycle: {exc}")
        try:
            sweep_ghost_vms()
        except ConfigsCorruptError as exc:
            applog.log.error(f"Sweep: {exc}; skipping this cycle")
        except Exception as exc:
            applog.log.info(f"Sweep: failed, will retry next cycle: {exc}")
        try:
            clean_abandoned_builds()
        except Exception as exc:
            applog.log.info(f"Abandoned builds: check failed, will retry next cycle: {exc}")


def remember_visitor(response):
    if not request.cookies.get(VISITOR_COOKIE):
        response.set_cookie(VISITOR_COOKIE, secrets.token_hex(8), max_age=86400,
                            httponly=True, samesite="Lax", secure=request.is_secure)
    return response


def portal_page():
    return remember_visitor(send_from_directory(BASE_DIR / "static", "index.html"))


@app.route("/")
def index():
    return portal_page()


@app.route("/claim")
def claim_page():
    return portal_page()


@app.route("/claim/<path:label>")
def claim_link(label):
    return portal_page()


@app.route("/style.css")
def style():
    return send_from_directory(BASE_DIR / "static", "style.css")


@app.route("/scripts/<path:filename>")
def scripts(filename):
    return send_from_directory(BASE_DIR / "static" / "scripts", filename)


@app.route("/images/<path:filename>")
def images(filename):
    return send_from_directory(BASE_DIR / "images", filename)


@app.route("/api/types")
def types():
    configs = load_configs()
    # Private pools are claimable only by code or by the engine (secret
    # header); listing their names and free-VM counts to anonymous visitors
    # leaks competition existence and capacity. The public claim UI filters
    # them client-side anyway; keep them visible to the engine's own calls.
    show_private = engine_request()
    pools = {}
    for code, config in configs.items():
        if config.get("private") and not show_private:
            continue
        pools[code] = {"name": config_pool_name(config), "code": None if config.get("private") else code, "available": 0, "dispenser": bool(config.get("dispenser")), "private": bool(config.get("private")), "os": config_os(config)}
    for entry in load_pool():
        ref = entry_ref(entry)
        # ref not in pools covers both unknown refs and private pools hidden
        # above; a setdefault here would re-leak a hidden pool's code as its
        # display name.
        if ref not in pools or not is_available(entry):
            continue
        pools[ref]["available"] += 1
    return jsonify(pools=sorted(pools.values(), key=lambda p: str(p["name"])), coded=len(configs), max_vms=MAX_VMS)


@app.route("/api/claim", methods=["POST"])
@limiter.limit("15/minute", exempt_when=engine_request)
def claim():
    body = json_body()
    prebind = parse_prebind(body)
    if body.get("prebind") and prebind is None:
        return jsonify(detail="Invalid prebind payload."), 400
    if prebind and not prebind_authorized():
        return prebind_refused()
    if body.get("code"):
        config = find_pool_by_code(body.get("code"))
        if config is None:
            return jsonify(detail="Unknown code."), 404
        return claim_from_pool(config, prebind)

    key = claimant_key()
    if over_claim_limit(key):
        return claim_limit_response()

    configs = load_configs()
    public_refs = {code for code, cfg in configs.items() if not cfg.get("private")}

    state = {"claimant": key}

    def reserve(entries):
        available = [entry for entry in entries if is_available(entry) and entry_ref(entry) in public_refs]
        if available:
            entry = random.choice(available)
            entry["reserved"] = True
            state["entry"] = entry
        return entries

    update_pool(reserve)
    if "entry" not in state:
        return jsonify(detail="No VMs available right now. Please contact your instructor."), 404

    entry = state["entry"]

    def predicate(e):
        return is_available(e) and entry_ref(e) in public_refs

    ttl = entry_ttl(entry)
    url, final_entry, transient = mint_or_prune(entry, ttl, predicate, "Claim")
    if url is None:
        if transient:
            ticket = start_ticket(stage="connecting", prebind=prebind, claimant=key)
            threading.Thread(target=run_mint_retry, args=(ticket, final_entry, predicate, "Claim"), daemon=True).start()
            return jsonify(status="provisioning", stage="connecting", ticket=ticket), 202
        return jsonify(detail="VM is not reachable right now. Please contact your instructor."), 502

    if not finalize_claim(final_entry, url, state, ttl):
        return jsonify(detail="That machine was just reclaimed. Please try again."), 503
    if prebind and state.get("uid"):
        attach_prebind(state["uid"], prebind)
    return jsonify(url=url, open_url=open_url_for(state.get("uid")),
                   expires_at=state.get("expires_at"), uid=state.get("uid"))


def provision_running_for(code):
    with job_lock:
        job = jobs["provision"]
        return bool(job and job["status"] == "running" and job.get("pool_code") == code)


def start_ticket(stage="cloning", prebind=None, claimant=None):
    ticket = str(uuid.uuid4())
    info = {"status": "provisioning", "stage": stage, "created_at": time.time()}
    if prebind:
        info["prebind"] = prebind
    if claimant:
        info["claimant"] = claimant
    with ticket_lock:
        prune_tickets_locked(time.time())
        redeem_tickets[ticket] = info
    return ticket


def run_claim_wait(ticket, config):
    code = normalize_code(config.get("pool_code"))
    claimant = ticket_claimant(ticket)
    state = {}
    try:
        while True:
            if pool_paused(code):
                set_ticket(ticket, status="error",
                           detail="The organizers have paused this competition.")
                return
            running = provision_running_for(code)
            state = {"claimant": claimant}

            def reserve(entries):
                available = [e for e in entries if is_available(e) and entry_ref(e) == code]
                if available:
                    entry = random.choice(available)
                    entry["reserved"] = True
                    state["entry"] = entry
                return entries

            update_pool(reserve)
            if "entry" in state:
                entry = state["entry"]

                def predicate(e):
                    return is_available(e) and entry_ref(e) == code

                ttl = entry_ttl(entry)
                url, final_entry, transient = mint_or_prune(entry, ttl, predicate, "Claim", ip_timeout=None)
                if url is not None and finalize_claim(final_entry, url, state, ttl):
                    set_ticket(ticket, status="ready", url=url, expires_at=state.get("expires_at"), uid=state.get("uid"))
                    return
                if transient and final_entry is not None:
                    update_pool(lambda es: unreserve(es, final_entry["vmid"]))
            if not running:
                break
            time.sleep(3)

        if config.get("dispenser"):
            threading.Thread(target=run_redeem_provision, args=(ticket, config), daemon=True).start()
        else:
            set_ticket(ticket, status="error", detail=f"No VMs available in pool {config_pool_name(config)!r} right now.")
    except Exception as exc:
        applog.log.info(f"Claim wait failed: {exc}")
        if state.get("entry"):
            entry_vmid = state["entry"]["vmid"]
            update_pool(lambda es: unreserve(es, entry_vmid))
        set_ticket(ticket, status="error", detail="Provisioning failed. Please try again.")


MINT_RETRY_SECONDS = 600


def run_mint_retry(ticket, entry, pool_predicate, log_prefix):
    """Retry minting for a reserved entry in the background after a transient
    failure. Gives up after MINT_RETRY_SECONDS and releases the reservation."""
    vmid = entry["vmid"]
    detail = "VM is not reachable right now. Please contact your instructor."
    try:
        deadline = time.time() + MINT_RETRY_SECONDS
        while time.time() < deadline:
            time.sleep(20)
            current = next((e for e in load_pool() if e["vmid"] == vmid), None)
            if current is None:
                set_ticket(ticket, status="error", detail=detail)
                return
            ttl = entry_ttl(current)
            try:
                url = mint_session_url(current, ttl)
            except provision.VMNotFoundError:
                prune_removed(log_prefix, current)
                set_ticket(ticket, status="error", detail=detail)
                return
            except Exception as exc:
                applog.log.info(f"{log_prefix}: mint retry for VM {vmid}: {exc}")
                continue
            state = {"claimant": ticket_claimant(ticket)}
            update_pool(lambda es: finalize_reservation(es, vmid, url, state, ttl))
            if state.get("done"):
                set_ticket(ticket, status="ready", url=url, expires_at=state.get("expires_at"), uid=state.get("uid"))
                return
            set_ticket(ticket, status="error", detail=detail)
            return
        update_pool(lambda es: unreserve(es, vmid))
        set_ticket(ticket, status="error", detail=detail)
    except Exception as exc:
        applog.log.info(f"{log_prefix}: mint retry failed for VM {vmid}: {exc}")
        update_pool(lambda es: unreserve(es, vmid))
        set_ticket(ticket, status="error", detail=detail)


def claim_from_pool(config, prebind=None):
    code = normalize_code(config.get("pool_code"))
    pool_name = config_pool_name(config)
    if config.get("private") and not prebind_authorized():
        # Private (competition) pools are claimed by the engine, which
        # identifies itself with the X-Portal-Secret header. To anyone else
        # the pool is invisible: answer exactly like an unknown code, so the
        # private flag is enforced at the claim and not just hidden in
        # /api/types — and a guessed code gets no confirmation oracle.
        return jsonify(detail="Unknown code."), 404
    if pool_paused(code):
        return jsonify(detail="The organizers have paused this competition. "
                              "Your VM and score are safe; claiming returns "
                              "when they resume.", paused=True), 423
    key = claimant_key()
    if over_claim_limit(key):
        return claim_limit_response()
    state = {"claimant": key}

    def reserve(entries):
        available = [entry for entry in entries if is_available(entry) and entry_ref(entry) == code]
        if available:
            entry = random.choice(available)
            entry["reserved"] = True
            state["entry"] = entry
        return entries

    update_pool(reserve)
    if "entry" in state:
        entry = state["entry"]

        def predicate(e):
            return is_available(e) and entry_ref(e) == code

        ttl = entry_ttl(entry)
        url, final_entry, transient = mint_or_prune(entry, ttl, predicate, "Claim")
        if url is None:
            if transient:
                ticket = start_ticket(stage="connecting", prebind=prebind, claimant=key)
                threading.Thread(target=run_mint_retry, args=(ticket, final_entry, predicate, "Claim"), daemon=True).start()
                return jsonify(status="provisioning", stage="connecting", ticket=ticket, pool=pool_name), 202
            return jsonify(detail="VM is not reachable right now. Please try again."), 502
        if not finalize_claim(final_entry, url, state, ttl):
            return jsonify(detail="That machine was just reclaimed. Please try again."), 503
        if prebind and state.get("uid"):
            attach_prebind(state["uid"], prebind)
        return jsonify(status="ready", url=url, open_url=open_url_for(state.get("uid")),
                       pool=pool_name, expires_at=state.get("expires_at"),
                       uid=state.get("uid"))

    if provision_running_for(code):
        ticket = start_ticket(prebind=prebind, claimant=key)
        threading.Thread(target=run_claim_wait, args=(ticket, config), daemon=True).start()
        return jsonify(status="provisioning", ticket=ticket, pool=pool_name), 202

    if not config.get("dispenser"):
        return jsonify(detail=f"No VMs available in pool {pool_name!r} right now."), 404
    ticket = start_ticket(prebind=prebind, claimant=key)
    threading.Thread(target=run_redeem_provision, args=(ticket, config), daemon=True).start()
    return jsonify(status="provisioning", ticket=ticket, pool=pool_name), 202


@app.route("/api/validate", methods=["POST"])
@limiter.limit("40/minute")
def validate():
    body = json_body()
    uid = body.get("uid")
    url = body.get("url", "")
    entries = load_pool()
    entry = find_entry(entries, uid, url)
    if entry is None or entry.get("released"):
        return jsonify(valid=False)
    if pool_paused(entry_ref(entry)):
        return paused_response((entry.get("prebind") or {}).get("back_url", ""))
    if not entry.get("claimed"):
        return jsonify(valid=False, expired=is_expired(entry))
    if not is_expired(entry):
        try:
            fresh = mint_session_url(entry, remaining_ttl(entry), ip_timeout=REQUEST_IP_TIMEOUT)
        except provision.VMNotFoundError:
            prune_removed("Validate", entry)
            return jsonify(valid=False)
        except Exception as exc:
            applog.log.info(f"Validate: mint failed for VM {entry['vmid']}: {exc}")
            return jsonify(valid=True, stale=True, uid=entry.get("uid"), expires_at=entry.get("expires_at"))
        # The VM may have been released, destroyed or expired while the
        # session was being minted; hand out the URL only if it is still
        # servable.
        state = {}

        def recheck(entries):
            current = next((e for e in entries if identity_match(e, uid, url)), None)
            if (current is not None and current.get("claimed")
                    and not current.get("released") and not current.get("destroying")
                    and not is_expired(current)):
                state["ok"] = True
            return entries

        update_pool(recheck)
        if not state.get("ok"):
            return jsonify(valid=False)
        return jsonify(valid=True, url=fresh, uid=entry.get("uid"), expires_at=entry.get("expires_at"))

    state = {}

    def replace_expired(current):
        expired = next((e for e in current if identity_match(e, uid, url) and e.get("claimed") and not e.get("released")), None)
        if expired is None:
            state["gone"] = True
            return current
        expired["claimed"] = False
        expired["retired"] = True
        state["expired_vmid"] = expired["vmid"]
        # The replacement inherits the old machine's claim-counting identity
        # so the swap does not change how many VMs this visitor holds.
        state["claimant"] = expired.get("claimant")
        ref = entry_ref(expired)
        available = [e for e in current if is_available(e) and entry_ref(e) == ref]
        if available:
            replacement = random.choice(available)
            replacement["reserved"] = True
            state["entry"] = replacement
        return current

    update_pool(replace_expired)
    if state.get("gone"):
        return jsonify(valid=False)
    if "entry" not in state:
        return jsonify(valid=False, expired=True)

    replacement = state["entry"]
    ref = entry_ref(replacement)

    def predicate(e):
        return is_available(e) and entry_ref(e) == ref

    ttl = entry_ttl(replacement)
    fresh, final_entry, transient = mint_or_prune(replacement, ttl, predicate, "Validate")
    if fresh is None:
        # No replacement could be prepared. Put the old machine back to
        # claimed (keeping retired=True so it never re-circulates) and release
        # the replacement's reservation, so the player can retry. This works
        # only until the reaper destroys the expired VM (~1 minute); after
        # that the entry is gone and validation reports it unavailable.
        def restore(entries):
            for e in entries:
                if e["vmid"] == state["expired_vmid"] and e.get("retired"):
                    e["claimed"] = True
            if final_entry is not None:
                entries = unreserve(entries, final_entry["vmid"])
            return entries

        update_pool(restore)
        return jsonify(valid=False, expired=True, retry=True,
                       detail="Could not prepare a replacement machine. Please try again.")

    update_pool(lambda es: finalize_reservation(es, final_entry["vmid"], fresh, state, ttl))
    if not state.get("done"):
        return jsonify(valid=False, expired=True)
    return jsonify(valid=False, expired=True, url=fresh, expires_at=state.get("expires_at"), uid=state.get("uid"))


@app.route("/api/reconnect", methods=["POST"])
@limiter.limit("15/minute")
def reconnect():
    """Stored ?token= URLs idle out (~60min), so re-mint a fresh session with the VM's current IP."""
    body = json_body()
    uid = body.get("uid")
    url = body.get("url", "")
    entry = find_entry(load_pool(), uid, url)
    if entry is None:
        return jsonify(valid=False), 404
    if pool_paused(entry_ref(entry)):
        return paused_response((entry.get("prebind") or {}).get("back_url", ""))
    if not entry.get("claimed"):
        if is_expired(entry):
            return jsonify(valid=False, expired=True), 410
        return jsonify(valid=False), 404
    if is_expired(entry):
        return jsonify(valid=False, expired=True), 410
    try:
        fresh = mint_session_url(entry, remaining_ttl(entry), ip_timeout=REQUEST_IP_TIMEOUT)
    except provision.VMNotFoundError:
        prune_removed("Reconnect", entry)
        return jsonify(valid=False, expired=True)
    except Exception as exc:
        applog.log.info(f"Reconnect: mint failed for VM {entry['vmid']}: {exc}")
        return jsonify(valid=False, detail="VM is not reachable right now. Please try again."), 502

    state = {}

    def finalize(entries):
        for e in entries:
            if identity_match(e, uid, url):
                # Recheck under the lock: the VM may have been released,
                # destroyed or expired while the session was being minted.
                if (e.get("claimed") and not e.get("released")
                        and not e.get("destroying") and not is_expired(e)):
                    e["prev_url"] = e.get("url")
                    e["url"] = fresh
                    state["done"] = True
                else:
                    state["gone"] = e
        return entries

    update_pool(finalize)
    if not state.get("done"):
        gone = state.get("gone")
        if gone is not None and (gone.get("released") or gone.get("destroying")
                                 or is_expired(gone)):
            return jsonify(valid=False, expired=True), 410
        return jsonify(valid=False), 404
    return jsonify(valid=True, url=fresh, uid=entry.get("uid"), expires_at=entry.get("expires_at"))


@app.route("/api/release", methods=["POST"])
@limiter.limit("15/minute", exempt_when=engine_request)
def release():
    body = json_body()
    uid = body.get("uid")
    url = body.get("url", "")
    state = {}

    def mark_released(entries):
        for entry in entries:
            if identity_match(entry, uid, url) and entry.get("claimed"):
                if entry.get("released") or entry.get("destroying"):
                    # Repeat release while the entry still exists: already
                    # handled, stay idempotent and never re-destroy.
                    state["entry"] = entry
                    state["again"] = True
                    continue
                entry["expires_at"] = time.time()
                entry["released"] = True
                # Claim the destroy so the reaper and other teardown passes
                # skip this VM while the background thread works on it.
                entry["destroying"] = True
                state["entry"] = entry
        return entries

    update_pool(mark_released)
    if "entry" not in state:
        return jsonify(detail="No assigned machine found."), 404
    if state.get("again"):
        return jsonify(released=True)
    entry = state["entry"]

    def clear_destroying(entries):
        for e in entries:
            if e.get("vmid") == entry["vmid"] and e.get("destroying"):
                del e["destroying"]
        return entries

    def destroy_released():
        try:
            config = destroy.build_config()
            proxmox = destroy.get_proxmox_client(config)
            destroy.destroy_worker(proxmox, config["proxmox_node"], entry["vmid"], f"workshop-{entry.get('student_id')}", applog.log.info)
        except Exception as exc:
            # Drop our mark so the reaper retries the destroy next cycle.
            applog.log.info(f"Release: destroying VM {entry['vmid']} failed, cleared destroying mark for reaper retry: {exc}")
            try:
                update_pool(clear_destroying)
            except Exception as update_exc:
                applog.log.info(f"Release: could not clear the destroying mark of VM {entry['vmid']}: {update_exc}")
            return
        update_pool(lambda es: [e for e in es if e.get("vmid") != entry["vmid"]])

    threading.Thread(target=destroy_released, daemon=True).start()
    return jsonify(released=True)


redeem_tickets = {}
ticket_drop_at = {}


def ticket_claimant(ticket):
    """The claim-counting identity a ticket was created with, if any."""
    with ticket_lock:
        info = redeem_tickets.get(ticket)
        return info.get("claimant") if info else None

#: A ticket with no explicit retention (one still stuck in "provisioning"
#: never reaches ready/error, so no drop time is ever set) is dropped this
#: long after its creation, so redeem_tickets cannot grow without bound.
TICKET_MAX_AGE_SECONDS = 86400


def prune_tickets_locked(now):
    for ticket in list(redeem_tickets):
        drop_at = ticket_drop_at.get(ticket)
        if drop_at is None:
            created = redeem_tickets[ticket].get("created_at")
            if created is None:
                continue
            drop_at = created + TICKET_MAX_AGE_SECONDS
        if drop_at <= now:
            redeem_tickets.pop(ticket, None)
            ticket_drop_at.pop(ticket, None)


def set_ticket(ticket, **fields):
    with ticket_lock:
        if ticket in redeem_tickets:
            redeem_tickets[ticket].update(fields)
            status = fields.get("status")
            if status in ("ready", "error"):
                retention = 86400 if status == "ready" else 600
                ticket_drop_at[ticket] = time.time() + retention


def find_pool_by_code(code):
    code = normalize_code(code)
    if not code:
        return None
    return load_configs().get(code)


def run_redeem_provision(ticket, config):
    vmid = None
    code = normalize_code(config.get("pool_code"))
    claimant = ticket_claimant(ticket)
    if pool_paused(code):
        set_ticket(ticket, status="error",
                   detail="The organizers have paused this competition.")
        return

    def log(message):
        applog.log.info(message)
        text = str(message).lower()
        if "booting" in text:
            set_ticket(ticket, stage="booting")
        elif "waiting for ip" in text:
            set_ticket(ticket, stage="network")

    try:
        config = provision.build_config(config)
        pool_name = config_pool_name(config)
        student_id = provision.allocate_student_ids(config, 1)[0]
        vmid, student_id, url, expires_at = provision.provision_one(config, student_id, log)
        set_ticket(ticket, stage="adding")
        entry = {
            "vmid": vmid,
            "student_id": student_id,
            "uid": uuid.uuid4().hex,
            "url": url,
            "claimed": True,
            "expires_at": expires_at,
            "access_method": config["template_vm_access_method"],
            "pool_code": normalize_code(config.get("pool_code")),
            "template_vm_username": config["template_vm_username"],
            "template_vm_password": config["template_vm_password"],
            "template_vm_domain": config.get("template_vm_domain") or "",
            "created_at": time.time(),
        }
        if claimant:
            entry["claimant"] = claimant
        provision.append_pool_entries(config["url_output_file"], [entry])
        provision.end_build(vmid)
        set_ticket(ticket, status="ready", url=url, expires_at=expires_at, uid=entry["uid"])
    except Exception as exc:
        applog.log.info(f"Redeem provisioning failed: {exc}")
        if vmid is not None:
            try:
                dconfig = destroy.build_config()
                proxmox = destroy.get_proxmox_client(dconfig)
                destroy.destroy_worker(proxmox, dconfig["proxmox_node"], vmid, f"workshop-{student_id}", applog.log.info)
                provision.end_build(vmid)
            except Exception as cleanup_exc:
                applog.log.info(f"Redeem cleanup: destroying VM {vmid} failed, will retry: {cleanup_exc}")
                provision.abandon_build(vmid)
        set_ticket(ticket, status="error", detail="Provisioning failed. Please try again.")


@app.route("/api/redeem", methods=["POST"])
@limiter.limit("15/minute")
def redeem():
    body = json_body()
    config = find_pool_by_code(body.get("code"))
    if config is None:
        return jsonify(detail="Unknown code."), 404
    return claim_from_pool(config, None)


@app.route("/api/redeem/<ticket>", methods=["GET"])
@limiter.limit("60/minute", exempt_when=engine_request)
def redeem_status(ticket):
    pending_attach = None
    with ticket_lock:
        prune_tickets_locked(time.time())
        info = redeem_tickets.get(ticket)
        snapshot = dict(info) if info is not None else None
        if info is not None and info.get("status") == "ready":
            prebind = info.get("prebind")
            if prebind and not info.get("prebind_attached"):
                info["prebind_attached"] = True
                pending_attach = (info.get("uid"), dict(prebind))
    if snapshot is None:
        return jsonify(detail="Unknown ticket."), 404
    # Never hand the join code back to ticket holders.
    snapshot.pop("prebind", None)
    snapshot.pop("prebind_attached", None)
    snapshot.pop("claimant", None)
    if snapshot.get("status") == "ready" and snapshot.get("uid"):
        if pending_attach:
            try:
                attach_prebind(*pending_attach)
            except Exception as exc:
                # The flag was set before the attach; reset it under the lock
                # so the next poll retries (open_vm also runs the join at open
                # time as a fallback).
                applog.log.info(f"Redeem {ticket}: prebind attach failed: {exc}")
                with ticket_lock:
                    info = redeem_tickets.get(ticket)
                    if info is not None:
                        info["prebind_attached"] = False
        snapshot["open_url"] = open_url_for(snapshot["uid"])
    return jsonify(snapshot)


@app.route("/api/prebind", methods=["POST"])
@limiter.limit("30/minute", exempt_when=engine_request)
def prebind_update():
    """Rotate the join code the portal holds for an already-claimed VM."""
    if not prebind_authorized():
        return prebind_refused()
    body = json_body()
    uid = str(body.get("uid") or "")
    code = str(body.get("code") or "").strip().upper()
    if not uid or not JOIN_CODE_RE.match(code):
        return jsonify(detail="uid and a valid one-time code are required."), 400
    entry = next((e for e in load_pool() if e.get("uid") == uid), None)
    if entry is None:
        return jsonify(detail="No machine with that uid."), 404
    if pool_paused(entry_ref(entry)):
        return jsonify(detail="The organizers have paused this competition.",
                       paused=True), 423
    if (entry.get("prebind") or {}).get("done"):
        return jsonify(ok=True, ignored="already joined")
    attach_prebind(uid, {"code": code,
                         "back_url": clean_back_url(body.get("back_url")),
                         "done": False, "error": None, "attempt_at": 0.0})
    applog.log.info(f"Prebind {uid}: code rotated")
    return jsonify(ok=True)


def open_gone(entry, prebind):
    """The (body, status) for a VM that cannot be opened, or None when it can."""
    back_url = prebind.get("back_url", "") if isinstance(prebind, dict) else ""
    if entry is None:
        return {"valid": False, "detail": "This VM is no longer available."}, 404
    if entry.get("released"):
        return {"valid": False, "detail": "This VM was released.",
                "back_url": back_url}, 410
    if entry.get("destroying") or not entry.get("claimed") or is_expired(entry):
        return {"valid": False, "expired": True,
                "detail": "This VM has expired. Go back to the competition page and get a new one.",
                "back_url": back_url}, 410
    return None


def entry_prebind(entry):
    prebind = (entry or {}).get("prebind")
    return prebind if isinstance(prebind, dict) else {}


def find_uid(uid):
    return next((e for e in load_pool() if e.get("uid") == uid), None)


def prepare_open(uid):
    """Mint a fresh session for a claimed VM and join it if not yet joined.

    Returns (body, status). May wait minutes for a booting VM, so it runs on
    an open job's thread and never on a web request's."""
    entry = find_uid(uid)
    prebind = entry_prebind(entry)
    gone = open_gone(entry, prebind)
    if gone is not None:
        return gone
    try:
        url = mint_session_url(entry, remaining_ttl(entry))
    except Exception as exc:
        applog.log.info(f"Open {uid}: mint failed: {exc}")
        return {"valid": False, "detail": "Could not reach the VM. Try again in a moment.",
                "back_url": prebind.get("back_url", "")}, 502

    state = {}

    def refresh(entries):
        for candidate in entries:
            if candidate.get("uid") == uid:
                # Re-mint the session, not the machine's lease: reopening a
                # link must not extend how long the box itself lives. The VM
                # may have been released or destroyed while the session was
                # being minted, so recheck its state under the lock.
                state["entry"] = candidate
                if open_gone(candidate, prebind) is None:
                    candidate["url"] = url
        return entries

    update_pool(refresh)
    current = state.get("entry")
    gone = open_gone(current, prebind)
    if gone is not None:
        return gone
    prebind = entry_prebind(current)
    joined, detail = True, None
    if prebind.get("code") and not prebind.get("done"):
        joined, detail = run_prebind_join(current, prebind)
    return {"valid": True, "url": url, "joined": joined, "detail": detail,
            "back_url": prebind.get("back_url", "")}, 200


#: The portal's own page (?poll=1) waits this long, so a healthy VM usually opens
#: in one round trip, and then polls with the job id.
OPEN_WAIT_SECONDS = 2
#: Other callers, such as a scoring engine, expect one complete answer. They wait
#: longer (under the engine's 45s timeout), but may hold only part of the threads.
OPEN_FULL_WAIT_SECONDS = 40
_open_waiters = threading.BoundedSemaphore(
    max(1, int(os.getenv("GUNICORN_THREADS") or 32) * 5 // 8))
OPEN_RESULT_SECONDS = 120

_open_jobs = {}  # job id -> job
_open_running = {}  # uid -> job id
_open_lock = threading.Lock()


def start_open_job(uid):
    """(job, started): the VM's running open job, or a new one.

    One at a time per VM: two rapid opens would otherwise both run the join
    command, and the loser would show a false 'already joined' error."""
    now = time.time()
    with _open_lock:
        for old in [k for k, j in _open_jobs.items()
                    if j["result"] and now - j["finished_at"] > OPEN_RESULT_SECONDS]:
            del _open_jobs[old]
        if uid in _open_running:
            return _open_jobs[_open_running[uid]], False
        job = {"id": uuid.uuid4().hex, "uid": uid, "finished": threading.Event(),
               "finished_at": 0.0, "result": None}
        _open_jobs[job["id"]] = job
        _open_running[uid] = job["id"]

    def work():
        try:
            result = prepare_open(uid)
        except Exception as exc:
            applog.log.error(f"Open {uid} failed: {exc}")
            result = {"valid": False, "detail": "Could not open the VM. Try again in a moment."}, 502
        with _open_lock:
            job["result"] = result
            job["finished_at"] = time.time()
            _open_running.pop(uid, None)
        job["finished"].set()

    threading.Thread(target=work, daemon=True).start()
    return job, True


@app.route("/api/open/<uid>", methods=["POST"])
@limiter.limit("30/minute")
def open_vm(uid):
    """Open a VM: 200 with the session. With ?poll=1 a slow VM gives 202 and a
    job id to poll with; without it, 503 after a long wait."""
    entry = find_uid(uid)
    prebind = entry_prebind(entry)
    if entry is not None and not entry.get("released") and pool_paused(entry_ref(entry)):
        return paused_response(prebind.get("back_url", ""))
    gone = open_gone(entry, prebind)
    if gone is not None:
        body, status = gone
        return jsonify(body), status
    with _open_lock:
        job = _open_jobs.get(request.args.get("job", ""))
    if job is None or job["uid"] != uid:
        job, started = start_open_job(uid)
        if request.args.get("poll"):
            if started:
                job["finished"].wait(OPEN_WAIT_SECONDS)
        elif _open_waiters.acquire(blocking=False):
            try:
                job["finished"].wait(OPEN_FULL_WAIT_SECONDS)
            finally:
                _open_waiters.release()
    if job["result"] is None:
        if request.args.get("poll"):
            return jsonify(status="preparing", job=job["id"]), 202
        return jsonify(valid=False, detail="The VM is still starting. Try again in a moment.",
                       back_url=prebind.get("back_url", "")), 503
    body, status = job["result"]
    return jsonify(body), status


OPEN_PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Starting your VM</title>
<style>
:root{--bg:#181410;--panel:#211b16;--line:#4a3c2e;--fg:#f2e8d8;--muted:#b9a98f;--accent:#c99a62}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;padding:2rem}
main{max-width:34rem;background:var(--panel);border:1px solid var(--line);padding:2rem}
h1{margin:0 0 .75rem;font-size:1.35rem}
p{color:var(--muted);margin:0 0 1rem}
.sub{color:var(--muted);font-size:.85rem;word-break:break-word}
.spin{width:1.1rem;height:1.1rem;border:.15rem solid var(--line);border-top-color:var(--accent);
border-radius:50%;display:inline-block;vertical-align:-.2rem;margin-right:.5rem;animation:s 1s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}
a.btn{display:inline-block;margin:.4rem .5rem 0 0;padding:.5rem .9rem;border:1px solid var(--accent);
color:var(--accent);text-decoration:none}
a.btn:hover{background:var(--accent);color:#1f1a14}
</style></head><body><main>
<h1>Starting your VM</h1>
<p id="msg"><span class="spin"></span><span id="wait">Preparing your session…</span></p>
<p id="sub" class="sub" style="display:none"></p>
<div id="actions"></div>
</main>
<script>
(function(){
  var uid=(__UID__);
  var msg=document.getElementById("msg"), actions=document.getElementById("actions"),
      sub=document.getElementById("sub"), wait=document.getElementById("wait");
  function show(text, links, detail){
    msg.textContent=text; actions.textContent="";
    if(detail){ sub.textContent=detail; sub.style.display="block"; }
    else{ sub.textContent=""; sub.style.display="none"; }
    (links||[]).forEach(function(l){
      if(!l.href) return;
      var a=document.createElement("a"); a.className="btn";
      a.href=l.href; a.textContent=l.text; actions.appendChild(a);
    });
  }
  var started=Date.now(), job="";
  function again(){ setTimeout(open, 3000); }
  function open(){
    if(Date.now()-started>420000){
      show("Your VM is taking too long to start. Reload to try again.",[]); return;
    }
    fetch("/api/open/"+encodeURIComponent(uid)+"?poll=1"+(job?"&job="+job:""),
          {method:"POST",headers:{"Accept":"application/json"}})
      .then(function(r){
        if(r.status===429){ again(); return; }
        return r.json().catch(function(){return {};}).then(function(d){
          if(r.status===202){
            job=d.job||"";
            if(Date.now()-started>8000) wait.textContent="Waiting for your VM to finish starting…";
            again(); return;
          }
          finish(d);
        });
      })
      .catch(function(){ show("Could not reach the portal. Reload to try again.",[]); });
  }
  function finish(d){
    if(d.valid&&d.url&&d.joined){ location.replace(d.url); return; }
    if(d.valid&&d.url){
      show("The VM itself is ready — you can open it now. Reopen this link in a moment to retry the automatic join.",
           [{href:d.url,text:"Open the VM anyway"},{href:d.back_url,text:"Back to the competition"}],
           d.detail||"");
      return;
    }
    show(d.detail||"This VM is no longer available.",
         [{href:d.back_url,text:"Back to the competition"}]);
  }
  open();
})();
</script></body></html>"""


@app.route("/r/<uid>")
def open_page(uid):
    """Stable per-VM link: always mints a fresh session, then redirects."""
    page = OPEN_PAGE.replace("(__UID__)", json.dumps(uid))
    return remember_visitor(Response(page, mimetype="text/html",
                                     headers={"Cache-Control": "no-store"}))


def _same_origin(origin):
    """True when an Origin header matches this request's host."""
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if not parts.hostname:
        return False
    host = request.host.lower()
    origin_host = parts.netloc.lower()
    # Browsers omit default ports from one side or the other.
    for suffix in (":80", ":443"):
        if host.endswith(suffix):
            host = host[:-len(suffix)]
        if origin_host.endswith(suffix):
            origin_host = origin_host[:-len(suffix)]
    return origin_host == host


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not ADMIN_PASSWORD:
            return jsonify(detail="ADMIN_PASSWORD is not set on the server."), 503
        auth = request.authorization
        username = (auth.username or "") if auth else ""
        password = (auth.password or "") if auth else ""
        # Both halves of the credential are compared, constant-time: the
        # username is part of the secret, not decoration (any or empty
        # username with the right password used to be accepted).
        user_ok = hmac.compare_digest(username.encode(), ADMIN_USERNAME.encode())
        password_ok = hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())
        if not (user_ok & password_ok):
            return jsonify(detail="Authentication required."), 401, {
                "WWW-Authenticate": 'Basic realm="Admin"'
            }
        # Browsers auto-attach cached Basic credentials to cross-site
        # requests, so state-changing methods also check the fetch metadata.
        # Requests with neither header (curl, trusted backends) still work.
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            site = request.headers.get("Sec-Fetch-Site", "").lower()
            if site == "cross-site":
                return jsonify(detail="Cross-site request refused."), 403
            origin = request.headers.get("Origin", "")
            if origin and site != "same-origin" and not _same_origin(origin):
                return jsonify(detail="Cross-origin request refused."), 403
        return f(*args, **kwargs)
    return wrapper


#: A job's log keeps only its last lines; a long provisioning run must not
#: grow jobs[kind]["log"] without bound.
JOB_LOG_MAX_LINES = 2000


def job_log_append(job, message):
    job["log"].append(str(message))
    if len(job["log"]) > JOB_LOG_MAX_LINES:
        del job["log"][:len(job["log"]) - JOB_LOG_MAX_LINES]


def job_log_appender(job):
    def append(message):
        applog.log.info(message)
        job_log_append(job, message)
    return append


def start_job(kind, target, *target_args, pool_code=None):
    """One job per kind."""
    with job_lock:
        job = jobs[kind]
        if job is not None and job["status"] == "running":
            return None
        job = {
            "id": str(uuid.uuid4()),
            "kind": kind,
            "pool_code": pool_code,
            "status": "running",
            "log": [],
            "started_at": time.time(),
            "finished_at": None,
            "error": None,
        }
        jobs[kind] = job

    def runner():
        try:
            target(*target_args, log=job_log_appender(job))
            job["status"] = "done"
        except Exception as exc:
            applog.log.error(f"Job failed: {exc}")
            job_log_append(job, f"❌ Job failed: {exc}")
            job["error"] = str(exc)
            job["status"] = "error"  # last: pollers stop reading here
        finally:
            job["finished_at"] = time.time()

    threading.Thread(target=runner, daemon=True).start()
    return job


@app.route("/admin")
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_page():
    return send_from_directory(BASE_DIR / "static", "admin.html")


@app.route("/api/admin/pool")
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_pool():
    entries = []
    configs = load_configs()
    for entry in load_pool():
        config = configs.get(entry_ref(entry))
        entries.append({
            "vmid": entry.get("vmid"),
            "student_id": entry.get("student_id"),
            "pool": ref_label(configs, entry_ref(entry)),
            "os": config_os(config) if config else None,
            "claimed": entry.get("claimed") or entry.get("reserved"),
            "expired": is_expired(entry),
            "paused": bool(entry.get("paused")),
            "expires_at": entry.get("expires_at"),
        })
    return jsonify(entries)


def template_check_error(config):
    try:
        provision.ensure_template(provision.get_proxmox_client(config), config)
    except Exception as exc:
        return f"Template check failed: {exc}"
    return None


@app.route("/api/admin/provision", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_provision():
    body = {k: v for k, v in json_body().items() if k not in provision.GLOBAL_FIELDS}
    try:
        config = provision.build_config(body)
        provision.require_template_fields(config)
        provision.require_string_fields(config)
        provision.require_config_ranges(config, MAX_VM_COUNT)
    except (ValueError, TypeError) as exc:
        return jsonify(detail=f"Invalid configuration: {exc}"), 400

    error = template_check_error(config)
    if error:
        return jsonify(detail=error), 400

    count = config["vm_count"]

    def save(configs):
        config["modified_at"] = time.time()
        config["pool_code"] = generate_pool_code({normalize_code(c.get("pool_code")) for c in configs.values()})
        configs[config["pool_code"]] = {k: v for k, v in config.items() if k not in provision.GLOBAL_FIELDS}
        return configs

    update_configs(save)

    job = start_job("provision", provision.run_parallel_provisioning, config, count, pool_code=normalize_code(config.get("pool_code")))
    if job is None:
        update_configs(lambda cs: {k: v for k, v in cs.items() if k != config["pool_code"]})
        return jsonify(detail="A provision job is already running."), 409
    return jsonify(job_id=job["id"])


def entry_activity(entry, now):
    if (entry.get("claimed") or entry.get("reserved")) and not is_expired(entry):
        return now
    if entry.get("claimed") or entry.get("expires_at"):
        return entry.get("expires_at") or 0
    return entry.get("created_at") or 0


@app.route("/api/admin/pools")
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_pools():
    configs = load_configs()
    now = time.time()
    stats = {}
    for entry in load_pool():
        ref = entry_ref(entry)
        info = stats.setdefault(ref, {"total": 0, "available": 0, "in_use": 0, "last_used": 0})
        info["total"] += 1
        if is_available(entry):
            info["available"] += 1
        active = (entry.get("claimed") or entry.get("reserved")) and not is_expired(entry)
        if active:
            info["in_use"] += 1
        info["last_used"] = max(info["last_used"], entry_activity(entry, now))
    pools = [
        {
            "name": ref_label(configs, code),
            "code": code,
            "available": stats.get(code, {}).get("available", 0),
            "total": stats.get(code, {}).get("total", 0),
            "in_use": stats.get(code, {}).get("in_use", 0),
            "last_used": stats.get(code, {}).get("last_used", 0),
            "count": cfg.get("vm_count", 5),
            "paused": bool(cfg.get("paused_at")),
            "paused_at": cfg.get("paused_at"),
            "pause_state": cfg.get("pause_state"),
            "config": {k: v for k, v in cfg.items() if k not in provision.SECRET_FIELDS},
        }
        for code, cfg in sorted(configs.items(), key=lambda item: str(ref_label(configs, item[0])))
    ]
    return jsonify(pools)


#: Pool fields where an explicit null/empty in PUT /api/admin/pools/<code>
#: clears the saved value back to the default (see admin_update_pool).
CLEARABLE_FIELDS = {"guac_security", "template_vm_domain"}


@app.route("/api/admin/pools/<code>", methods=["PUT"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_update_pool(code):
    body = json_body()
    saved = load_configs().get(code)
    if saved is None:
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    if pool_paused(code):
        return jsonify(detail="This pool is paused; resume it before "
                              "reconfiguring it.", paused=True), 423

    # Fields where an explicit null/empty clears the saved value back to the
    # default. The old filter dropped None/"" for every key, so an admin could
    # set guac_security="nla" but never clear it again through the API — PUT
    # {"guac_security": null} was a silent no-op (wave-4 live finding).
    overrides = {
        k: v for k, v in body.items()
        if k != "pool_code" and k not in provision.GLOBAL_FIELDS
        and (v not in (None, "") or k in CLEARABLE_FIELDS)
    }
    try:
        config = provision.build_config({**saved, **overrides})
        provision.require_template_fields(config)
        # Only type- and range-check the keys this request actually overrides,
        # so a pre-existing bad value it does not touch keeps working (and can
        # be repaired by an update that does touch it).
        provision.require_string_fields(
            config, fields=overrides.keys() & provision.STRING_FIELDS)
        provision.require_config_ranges(
            config, MAX_VM_COUNT,
            fields=overrides.keys() & {"vm_count", "guac_link_ttl_seconds"})
    except (ValueError, TypeError) as exc:
        return jsonify(detail=f"Invalid configuration: {exc}"), 400

    error = template_check_error(config)
    if error:
        return jsonify(detail=error), 400

    new_name = config_pool_name(config)
    if new_name != config_pool_name(saved) and any(ref != code and config_pool_name(other) == new_name for ref, other in load_configs().items()):
        return jsonify(detail=f"A pool named {new_name!r} already exists."), 400

    state = {}

    def replace(configs):
        if code in configs:
            config["modified_at"] = time.time()
            configs[code] = {k: v for k, v in config.items() if k not in provision.GLOBAL_FIELDS}
            state["done"] = True
        return configs

    update_configs(replace)
    if not state.get("done"):
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    # Mirror the save path and GET /api/admin/pools: the response carries the
    # pool's own settings only, never the env-derived infrastructure fields
    # (Proxmox host/user/token name, internal Guacamole URL, server paths).
    return jsonify({k: v for k, v in config.items()
                    if k not in provision.SECRET_FIELDS
                    and k not in provision.GLOBAL_FIELDS})


@app.route("/api/admin/pools/<code>", methods=["DELETE"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_delete_pool(code):
    state = {}

    def remove(configs):
        if code in configs:
            del configs[code]
            state["done"] = True
        return configs

    update_configs(remove)
    if not state.get("done"):
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    return jsonify(deleted=code)


@app.route("/api/admin/redeploy", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_redeploy():
    body = json_body()
    code = body.get("code")
    config = load_configs().get(code) if isinstance(code, str) else None
    if config is None:
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    if pool_paused(code):
        return jsonify(detail="This pool is paused; resume it before "
                              "deploying more VMs.", paused=True), 423

    count = body.get("count")
    try:
        count = int(count) if count not in (None, "") else config["vm_count"]
    except (ValueError, TypeError):
        return jsonify(detail="count must be an integer."), 400
    if count < 1:
        return jsonify(detail="count must be at least 1."), 400
    if count > MAX_VM_COUNT:
        return jsonify(detail=f"count must be at most {MAX_VM_COUNT}."), 400

    state = {}

    def save(configs):
        if code in configs:
            # Remember the previous values so a busy job slot can roll the
            # save back (mirroring admin_provision's rollback).
            state["previous"] = {k: configs[code][k]
                                 for k in ("vm_count", "modified_at")
                                 if k in configs[code]}
            configs[code]["vm_count"] = count
            configs[code]["modified_at"] = time.time()
            state["done"] = True
        return configs

    config["vm_count"] = count
    try:
        config = provision.build_config(config)
        provision.require_template_fields(config)
    except (ValueError, TypeError) as exc:
        return jsonify(detail=f"Invalid configuration: {exc}"), 400

    error = template_check_error(config)
    if error:
        return jsonify(detail=error), 400

    update_configs(save)
    if not state.get("done"):
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404

    job = start_job("provision", provision.run_parallel_provisioning, config, count, pool_code=normalize_code(config.get("pool_code")))
    if job is None:
        # The job slot is busy: nothing was deployed, so restore the previous
        # vm_count/modified_at instead of leaving the new count saved.
        previous = state.get("previous") or {}

        def rollback(configs):
            if code in configs:
                for key in ("vm_count", "modified_at"):
                    if key in previous:
                        configs[code][key] = previous[key]
                    else:
                        configs[code].pop(key, None)
            return configs

        update_configs(rollback)
        return jsonify(detail="A provision job is already running."), 409
    return jsonify(job_id=job["id"])


@app.route("/api/admin/destroy", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_destroy():
    body = json_body()
    mode = body.get("mode")
    if mode not in ("all", "specific"):
        return jsonify(detail="mode must be 'all' or 'specific'."), 400

    vmids = body.get("vmids") or []
    if mode == "specific" and not vmids:
        return jsonify(detail="vmids is required when mode is 'specific'."), 400

    config = destroy.build_config()
    job = start_job("destroy", destroy.run_teardown, config, mode, vmids)
    if job is None:
        return jsonify(detail="A destroy job is already running."), 409
    return jsonify(job_id=job["id"])


@app.route("/api/admin/extend", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_extend():
    body = json_body()
    hours = body.get("hours")
    if not isinstance(hours, int) or isinstance(hours, bool):
        return jsonify(detail="hours must be an integer."), 400
    if not 1 <= hours <= MAX_EXTEND_HOURS:
        return jsonify(detail=f"hours must be between 1 and {MAX_EXTEND_HOURS}."), 400
    vmid = body.get("vmid")
    state = {}

    def extend(entries):
        for entry in entries:
            if entry["vmid"] == vmid and not entry.get("destroying") and not entry.get("retired"):
                entry["expires_at"] = max(entry.get("expires_at") or 0, time.time()) + hours * 3600
                state["entry"] = entry
        return entries

    update_pool(extend)
    if "entry" not in state:
        return jsonify(detail=f"No VM with vmid {vmid!r}, or it is being destroyed."), 404
    return jsonify(vmid=vmid, expires_at=state["entry"]["expires_at"])


@app.route("/api/admin/lease", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_lease():
    """Renew the lease of VMs, raising their deadline to at least now+seconds.

    Select by ``pool_code`` (every non-released VM in that pool, claimed or
    idle) and/or ``uids``. Monotone: a renewal never shortens a deadline. A
    caller that keeps renewing keeps the VMs alive; a caller that stops lets
    them expire on the pool's clock."""
    body = json_body()
    seconds = body.get("seconds")
    if (not isinstance(seconds, int) or isinstance(seconds, bool)
            or seconds < LEASE_SECONDS_MIN or seconds > LEASE_SECONDS_MAX):
        return jsonify(detail=f"seconds must be an integer between "
                              f"{LEASE_SECONDS_MIN} and {LEASE_SECONDS_MAX}."), 400
    pool_code = normalize_code(body.get("pool_code")) if body.get("pool_code") else ""
    raw_uids = body.get("uids")
    if raw_uids is not None and not isinstance(raw_uids, list):
        return jsonify(detail="uids must be a list."), 400
    uids = {u for u in (raw_uids or []) if isinstance(u, str) and u}
    if not pool_code and not uids:
        return jsonify(detail="pool_code or uids is required."), 400
    deadline = time.time() + seconds
    renewed = []

    def apply(entries):
        for entry in entries:
            if entry.get("destroying") or entry.get("released") or entry.get("retired"):
                continue
            if pool_code and entry_ref(entry) != pool_code:
                continue
            if uids and entry.get("uid") not in uids:
                continue
            entry["expires_at"] = max(float(entry.get("expires_at") or 0),
                                      deadline)
            renewed.append({"uid": entry.get("uid"),
                            "vmid": entry.get("vmid"),
                            "expires_at": entry["expires_at"]})
        return entries

    update_pool(apply)
    return jsonify(renewed=len(renewed), entries=renewed)


def _pause_pool_state(code, **fields):
    def update(configs):
        config = configs.get(code)
        if config is not None:
            config.update(fields)
        return configs
    update_configs(update)


def _mark_pause_entry(vmid, paused, paused_at=None, mode=None):
    def update(entries):
        for entry in entries:
            if entry.get("vmid") == vmid:
                if paused:
                    entry["paused"] = True
                    entry["paused_at"] = paused_at
                    entry["pause_mode"] = mode
                else:
                    entry.pop("paused", None)
                    entry.pop("paused_at", None)
                    entry.pop("pause_mode", None)
        return entries
    update_pool(update)


def _pause_target(code):
    config = load_configs().get(code)
    if config is None:
        raise RuntimeError(f"No saved configuration for pool {code!r}.")
    return config, provision.build_config(config)


def pause_worker(code, mode, todisk, paused_at, log=applog.log.info):
    config, target = _pause_target(code)
    proxmox = provision.get_proxmox_client(target)
    node = proxmox.nodes(target["proxmox_node"])
    entries = [e for e in load_pool()
               if entry_ref(e) == code and not e.get("destroying")]
    errors = []
    if not entries:
        log(f"Pool {code}: no VMs to cut")
    for entry in entries:
        vmid = entry.get("vmid")
        try:
            state = node.qemu(vmid).status.current.get().get("status")
            if state == "running":
                if mode == "stop":
                    upid = node.qemu(vmid).status.stop.post()
                else:
                    upid = node.qemu(vmid).status.suspend.post(todisk=1 if todisk else 0)
                provision.wait_for_task(node, upid, timeout=300)
                log(f"[{vmid}] {'stopped' if mode == 'stop' else 'suspended'} "
                    f"({'disk' if todisk else 'ram'})")
            else:
                log(f"[{vmid}] already {state}; marked paused")
            _mark_pause_entry(vmid, True, paused_at, mode)
        except Exception as exc:
            errors.append(f"{vmid}: {exc}")
            log(f"[{vmid}] pause failed: {exc}")
    if errors:
        _pause_pool_state(code, pause_state="cut_failed")
        raise RuntimeError("; ".join(errors)[:1500])
    _pause_pool_state(code, pause_state="paused")
    log(f"Pool {code}: all VMs cut")


def resume_worker(code, paused_s, log=applog.log.info):
    config, target = _pause_target(code)
    proxmox = provision.get_proxmox_client(target)
    node = proxmox.nodes(target["proxmox_node"])
    entries = [e for e in load_pool()
               if entry_ref(e) == code and e.get("paused")
               and not e.get("destroying")]
    errors = []
    for entry in entries:
        vmid = entry.get("vmid")
        mode = entry.get("pause_mode") or config.get("pause_mode") or "suspend"
        try:
            state = node.qemu(vmid).status.current.get().get("status")
            if state in ("paused", "suspended") or (state == "stopped" and mode == "suspend"):
                try:
                    upid = node.qemu(vmid).status.resume.post()
                    provision.wait_for_task(node, upid, timeout=300)
                    log(f"[{vmid}] resumed")
                except Exception as exc:
                    if state != "stopped":
                        raise
                    upid = node.qemu(vmid).status.start.post()
                    provision.wait_for_task(node, upid, timeout=300)
                    log(f"[{vmid}] resume failed ({exc}); started fresh")
            elif state == "stopped":
                upid = node.qemu(vmid).status.start.post()
                provision.wait_for_task(node, upid, timeout=300)
                log(f"[{vmid}] started")
            else:
                log(f"[{vmid}] already {state}")

            def clear(entries, vmid=vmid):
                for e in entries:
                    if e.get("vmid") == vmid:
                        e.pop("paused", None)
                        e.pop("paused_at", None)
                        e.pop("pause_mode", None)
                        if paused_s and e.get("expires_at") is not None:
                            e["expires_at"] = max(float(e["expires_at"]),
                                                  time.time()) + float(paused_s)
                return entries
            update_pool(clear)
        except Exception as exc:
            errors.append(f"{vmid}: {exc}")
            log(f"[{vmid}] resume failed: {exc}")
    if errors:
        _pause_pool_state(code, pause_state="resume_failed")
        raise RuntimeError("; ".join(errors)[:1500])
    _pause_pool_state(code, paused_at=None, pause_state="none", pause_mode=None)
    log(f"Pool {code}: resumed")


def _pool_job_running(code):
    with job_lock:
        return any(job and job.get("status") == "running"
                   and job.get("pool_code") == code for job in jobs.values())


@app.route("/api/admin/pools/<code>/pause", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_pause_pool(code):
    code = normalize_code(code)
    config = load_configs().get(code)
    if config is None:
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    body = json_body()
    mode = str(body.get("mode") or "suspend").lower()
    if mode not in ("suspend", "stop"):
        return jsonify(detail="mode must be 'suspend' or 'stop'."), 400
    todisk = bool(body.get("todisk", True))
    try:
        paused_at = float(config.get("paused_at")
                          or body.get("paused_at") or time.time())
    except (TypeError, ValueError):
        paused_at = time.time()
    _pause_pool_state(code, paused_at=paused_at, pause_mode=mode,
                      pause_state="pausing")
    if _pool_job_running(code):
        return jsonify(detail="A job is already running for this pool; the "
                              "pool is marked paused and the cut will retry."), 409
    job = start_job("pause", pause_worker, code, mode, todisk, paused_at,
                    pool_code=code)
    if job is None:
        return jsonify(detail="A pause job is already running."), 409
    return jsonify(job_id=job["id"], paused_at=paused_at, status="running")


@app.route("/api/admin/pools/<code>/resume", methods=["POST"])
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_resume_pool(code):
    code = normalize_code(code)
    config = load_configs().get(code)
    if config is None:
        return jsonify(detail=f"No saved configuration for pool {code!r}."), 404
    paused_at = config.get("paused_at")
    if not paused_at:
        return jsonify(already=True, status="done", paused_s=0), 200
    body = json_body()
    try:
        paused_s = float(body.get("paused_s")
                         if body.get("paused_s") is not None
                         else max(0.0, time.time() - float(paused_at)))
    except (TypeError, ValueError):
        paused_s = max(0.0, time.time() - float(paused_at))
    paused_s = max(0.0, paused_s)
    # Clamp, don't reject: a pool legitimately paused longer than 30 days
    # must still be able to resume — only the credit added back to each
    # VM's lease is capped at 30 days.
    paused_s = min(paused_s, PAUSED_S_MAX)
    if _pool_job_running(code):
        return jsonify(detail="A job is already running for this pool."), 409
    _pause_pool_state(code, pause_state="resuming")
    job = start_job("resume", resume_worker, code, paused_s, pool_code=code)
    if job is None:
        return jsonify(detail="A resume job is already running."), 409
    return jsonify(job_id=job["id"], status="running", paused_s=paused_s)


@app.route("/api/admin/job")
@app.route("/api/admin/job/<job_id>")
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_job(job_id=None):
    with job_lock:
        candidates = [j for j in jobs.values() if j]
        job = next((j for j in candidates if job_id and j["id"] == job_id), None)
        if job is None and not job_id:
            job = next((j for j in candidates if j["status"] == "running"), None)
            if job is None:
                job = max(candidates, key=lambda j: j["started_at"], default=None)
        if job is None:
            return jsonify(detail="No such job."), 404
        job_snapshot = {k: v for k, v in job.items()}
    return jsonify(job_snapshot)


@app.route("/api/admin/logs")
@limiter.limit(ADMIN_LIMIT, key_func=admin_key)
@admin_required
def admin_logs():
    try:
        with open(applog.LOG_FILE, errors="replace") as f:
            lines = f.readlines()[-1000:]
    except OSError:
        lines = []
    return jsonify(lines=[re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip("\n")) for line in lines])


def normalize_configs(configs):
    normalized = {}
    used = set()
    for cfg in configs.values():
        cfg = {**{k: v for k, v in cfg.items() if k not in provision.GLOBAL_FIELDS}, "dispenser": cfg.get("dispenser", True), "private": bool(cfg.get("private")), "group": cfg.get("group") if cfg.get("group") in provision.GROUPS else "Generic", "modified_at": cfg.get("modified_at", 0)}
        code = normalize_code(cfg.get("pool_code"))
        if not code:
            applog.log.warning(f"Pool {config_pool_name(cfg)!r} has no pool code; add one in configs.json to make it claimable.")
            normalized.setdefault(f"?{config_pool_name(cfg)}", cfg)
            continue
        if code in used:
            old = code
            code = generate_pool_code(used)
            applog.log.warning(f"Duplicate pool code {old} regenerated as {code}.")
        cfg["pool_code"] = code
        used.add(code)
        normalized[code] = cfg
    return normalized


def migrate_pool_entries(entries, configs):
    by_name = {cfg.get("pool_name"): ref for ref, cfg in configs.items() if cfg.get("pool_name") and not ref.startswith("?")}
    for entry in entries:
        ref = by_name.get(entry.get("pool"))
        if ref:
            entry["pool_code"] = ref
            del entry["pool"]
    return entries


def ensure_uids(entries):
    for entry in entries:
        if "uid" not in entry:
            entry["uid"] = uuid.uuid4().hex
    return entries


def startup():
    try:
        configs = update_configs(normalize_configs)
    except ConfigsCorruptError as exc:
        # Refuse to start on a corrupt configs.json: running with an empty
        #-looking configuration would unpause pools and misreap VMs.
        applog.log.error(f"configs.json is corrupt ({exc}); refusing to start. "
                         f"Repair or restore {CONFIGS_FILE} and restart the service.")
        raise SystemExit(f"configs.json is corrupt: {exc}; refusing to start") from exc
    update_pool(lambda entries: ensure_uids(migrate_pool_entries([{k: v for k, v in e.items() if k not in ("reserved", "destroying", "claim_ttl_seconds")} for e in entries], configs)))
    applog.log.info(f"Loaded {len(load_pool())} VM(s) from {POOL_FILE}")
    if provision.VERIFY_SSL is False:
        applog.log.warning("Proxmox API TLS verification is DISABLED (VERIFY_SSL=false): "
                           "API traffic, including the token, can be intercepted. Set "
                           "VERIFY_SSL=true or VERIFY_SSL=/path/to/ca-bundle.pem in .env.")
    if REAP_INTERVAL_SECONDS > 0:
        threading.Thread(target=reap_expired_vms, daemon=True).start()


startup()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
