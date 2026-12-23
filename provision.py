import time
import json
import hmac
import hashlib
import base64
import uuid
import threading
import concurrent.futures
import socket
import requests
import os
import re
from pathlib import Path

import applog
import poolstore

from dotenv import load_dotenv
from proxmoxer import ProxmoxAPI
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import padding as crypto_padding

load_dotenv()

INT_FIELDS = {"template_vm_id", "guac_link_ttl_seconds", "vm_count"}

#: Bounds on ``guac_link_ttl_seconds`` (a pool's per-VM lifetime): one minute
#: to 30 days. The admin routes reject values outside this range and the
#: portal clamps pre-existing ones to it.
GUAC_LINK_TTL_MIN = 60
GUAC_LINK_TTL_MAX = 30 * 86400

SECRET_FIELDS = {"proxmox_token_secret", "template_vm_password", "guacamole_key"}

GLOBAL_FIELDS = {
    "proxmox_url", "proxmox_user", "proxmox_token_name", "proxmox_token_secret",
    "proxmox_node", "proxmox_host", "proxmox_scheme",
    "guacamole_url", "guacamole_internal_url", "guacamole_key", "url_output_file",
}

TEMPLATE_FIELDS = {
    "template_vm_access_method",
    "template_vm_id",
    "template_vm_username",
    "template_vm_password",
    "vm_count",
    "guac_link_ttl_seconds",
}

GROUPS = ("Workshop", "Challenge", "Generic")


class VMNotFoundError(RuntimeError):
    pass


class CloneError(RuntimeError):
    def __init__(self, vmid, exc):
        super().__init__(str(exc))
        self.vmid = vmid


def _looks_like_missing_vm(exc):
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    return status == 500 and ("does not exist" in text or "no such" in text)

def _parse_verify_ssl(raw):
    """VERIFY_SSL: true/1/yes verify against the default CAs; false/0/no/unset
    disable verification; any other value is a path to a CA bundle file
    (proxmoxer forwards it to requests' ``verify``, which accepts a path)."""
    value = (raw or "").strip()
    low = value.lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("", "false", "0", "no"):
        return False
    return value


VERIFY_SSL = _parse_verify_ssl(os.getenv("VERIFY_SSL", "false"))
WORKSHOP_POOL = os.getenv("WORKSHOP_POOL", "")

RECONNECT_IP_TIMEOUT = 30

IP_TIMEOUTS = {"ssh": 120, "vnc": 180, "rdp": 600}

PORT_TIMEOUTS = {"ssh": 300, "vnc": 300, "rdp": 900}

RECLAIM_IP_TIMEOUT_CAP = 180

# Shared range estates scope the API token to one resource pool;
# cloning into no pool needs /vms VM.Allocate, which it does not have.
WORKSHOP_POOL = os.getenv("WORKSHOP_POOL", "")


def default_config():
    return {
        "proxmox_url": os.getenv("PROXMOX_URL"),
        "proxmox_user": os.getenv("PROXMOX_USER"),
        "proxmox_token_name": os.getenv("PROXMOX_TOKEN_NAME"),
        "proxmox_token_secret": os.getenv("PROXMOX_TOKEN_SECRET"),
        "proxmox_node": os.getenv("PROXMOX_NODE"),
        "template_vm_access_method": None,
        "template_vm_id": None,
        "template_vm_username": None,
        "template_vm_password": None,
        "guacamole_url": os.getenv("GUACAMOLE_URL"),
        "guacamole_internal_url": os.getenv("GUACAMOLE_INTERNAL_URL") or os.getenv("GUACAMOLE_URL"),
        "guacamole_key": os.getenv("GUACAMOLE_KEY"),
        "guac_link_ttl_seconds": None,
        "url_output_file": str(Path(__file__).parent / "pool.json"),
        "vm_count": None,
        "pool_name": "",
        "pool_code": "",
        "dispenser": "",
        "private": "",
        "group": "Generic",
        "modified_at": 0,
    }


def build_config(overrides=None):
    config = default_config()
    if overrides:
        for key, value in overrides.items():
            if key in config and value is not None and value != "":
                config[key] = value

    # Mint tokens against the internal/direct Guacamole address (fast, no
    # Cloudflare hairpin / shared rate-limit bucket); students still get the
    # public URL. Falls back to the public URL when no internal one is set.
    if not config.get("guacamole_internal_url"):
        config["guacamole_internal_url"] = config["guacamole_url"]

    for field in INT_FIELDS:
        if config[field] is not None:
            config[field] = int(config[field])

    proxmox_host = config["proxmox_url"]
    proxmox_scheme = "https"
    if proxmox_host.startswith("http://"):
        proxmox_scheme = "http"
        proxmox_host = proxmox_host[len("http://"):]
    elif proxmox_host.startswith("https://"):
        proxmox_host = proxmox_host[len("https://"):]
    config["proxmox_host"] = proxmox_host
    config["proxmox_scheme"] = proxmox_scheme

    return config


def require_template_fields(config):
    missing = sorted(f for f in TEMPLATE_FIELDS if not config.get(f) and config.get(f) != 0)
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")


def require_config_ranges(config, max_vm_count, fields=None):
    """Range caps on a built config; presence is require_template_fields' job.

    ``max_vm_count`` is injected by the caller (the portal's MAX_VM_COUNT) so
    the cap stays env-overridable in one place. ``fields`` restricts the
    check to the named keys — an update route passes the keys the request
    actually overrides, so a pre-existing out-of-range value it does not
    touch keeps working."""
    check = set(fields) if fields is not None else {"vm_count", "guac_link_ttl_seconds"}
    if "vm_count" in check:
        count = config.get("vm_count")
        if (not isinstance(count, int) or isinstance(count, bool)
                or not 1 <= count <= max_vm_count):
            raise ValueError(
                f"vm_count must be an integer between 1 and {max_vm_count}.")
    if "guac_link_ttl_seconds" in check:
        ttl = config.get("guac_link_ttl_seconds")
        if ttl is not None and (not isinstance(ttl, int) or isinstance(ttl, bool)
                                or not GUAC_LINK_TTL_MIN <= ttl <= GUAC_LINK_TTL_MAX):
            raise ValueError(
                f"guac_link_ttl_seconds must be an integer between "
                f"{GUAC_LINK_TTL_MIN} and {GUAC_LINK_TTL_MAX}.")


def get_proxmox_client(config):
    proxmox = ProxmoxAPI(
        config["proxmox_host"],
        user=config["proxmox_user"],
        token_name=config["proxmox_token_name"],
        token_value=config["proxmox_token_secret"],
        verify_ssl=VERIFY_SSL,
        timeout=30
    )
    if config["proxmox_scheme"] == "http":
        proxmox._store["base_url"] = proxmox._store["base_url"].replace("https://", "http://", 1)
    return proxmox


def get_port(access_method):
    if access_method == "ssh":
        return "22"
    elif access_method == "vnc":
        return "5900"
    elif access_method == "rdp":
        return "3389"
    else:
        raise ValueError(f"Unrecognized TEMPLATE_VM_ACCESS_METHOD: {access_method!r}")


def generate_guac_url(config, target_ip, student_id):
    secret_key = bytes.fromhex(config["guacamole_key"])
    expires_at = time.time() + config["guac_link_ttl_seconds"]
    access_method = config["template_vm_access_method"]

    payload = {
        "username": student_id,
        "expires": int(expires_at * 1000),
        "connections": {
            f"Workshop VM - {student_id}": {
                "id": str(uuid.uuid4()),
                "protocol": access_method,
                "parameters": {
                    "hostname": target_ip,
                    "port": get_port(access_method),
                    "username": config["template_vm_username"],
                    "password": config["template_vm_password"],
                    "ignore-cert": "true",
                    "security": "any"
                }
            }
        }
    }

    json_data = json.dumps(payload, separators=(',', ':'))
    signature = hmac.new(secret_key, json_data.encode('utf-8'), hashlib.sha256).digest()
    signed_data = signature + json_data.encode('utf-8')

    # zero IV is what Guacamole's client-encryption spec mandates
    iv = b'\x00' * 16
    cipher = Cipher(algorithms.AES(secret_key), modes.CBC(iv), backend=default_backend())
    encryptor = cipher.encryptor()

    padder = crypto_padding.PKCS7(algorithms.AES.block_size).padder()
    padded_data = padder.update(signed_data) + padder.finalize()
    encrypted_data = encryptor.update(padded_data) + encryptor.finalize()

    base64_encrypted = base64.b64encode(encrypted_data).decode('utf-8')

    api_url = config.get("guacamole_internal_url") or config["guacamole_url"]
    last_error = "unknown error"
    for attempt in range(3):
        try:
            response = requests.post(
                f"{api_url}/api/tokens",
                data={"data": base64_encrypted},
                timeout=15
            )
        except requests.RequestException as exc:
            last_error = str(exc)
        else:
            if response.status_code == 200:
                return f"{config['guacamole_url']}/?token={response.json().get('authToken')}", expires_at
            last_error = f"{response.status_code} {response.text}"
            if response.status_code < 500:
                break
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Guacamole token request failed: {last_error}")


def get_vm_ip(proxmox, config, vmid, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            interfaces = proxmox.nodes(config["proxmox_node"]).qemu(vmid).agent.get("network-get-interfaces")
            for interface in interfaces.get('result', []):
                if interface['name'] in ['lo', 'docker0']:
                    continue

                for ip_info in interface.get('ip-addresses', []):
                    if ip_info['ip-address-type'] == 'ipv4':
                        ip = ip_info['ip-address']

                        if ip.startswith("127.") or ip.startswith("169.254") or ip.startswith("172.17"):
                            continue

                        return ip
        except Exception:
            pass
        time.sleep(3)
    raise TimeoutError(f"VM {vmid} did not obtain a valid IP within {timeout} seconds")


def wait_for_port(ip, port, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((ip, port), timeout=2):
                pass
            time.sleep(4)
            with socket.create_connection((ip, port), timeout=2):
                pass
            time.sleep(2)
            return True
        except (ConnectionRefusedError, socket.timeout, OSError):
            time.sleep(3)
    raise TimeoutError(f"Port {port} on {ip} did not open within {timeout} seconds")


def wait_for_task(node, upid, timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = node.tasks(upid).status.get()
        if status.get("status") != "running":
            if status.get("exitstatus") != "OK":
                raise RuntimeError(f"Task {upid} failed: {status.get('exitstatus')}")
            return
        time.sleep(5)
    raise TimeoutError(f"Task {upid} did not finish within {timeout} seconds")


def ensure_not_template(node, vmid):
    if node.qemu(vmid).config.get().get("template"):
        raise RuntimeError(f"VM {vmid} is a template and will never be destroyed")


def ensure_template(proxmox, config):
    vmid = config["template_vm_id"]
    try:
        status = proxmox.nodes(config["proxmox_node"]).qemu(vmid).status.current.get()
    except Exception as exc:
        raise RuntimeError(f"Template VM {vmid} not found on node {config['proxmox_node']}: {exc}") from exc
    if not status.get("template"):
        raise RuntimeError(f"VM {vmid} is not a template, convert it with 'qm template {vmid}'")


vmid_lock = threading.Lock()
clone_lock = threading.Lock()
last_allocated_vmid = int(os.getenv("VMID_START", "100")) - 1


def allocate_vmid(proxmox, node):
    global last_allocated_vmid
    with vmid_lock:
        vmid = max(int(proxmox.cluster.nextid.get()), last_allocated_vmid + 1)
        used = {vm["vmid"] for vm in proxmox.cluster.resources.get(type="vm")}
        while vmid in used:
            vmid += 1
        last_allocated_vmid = vmid
        return vmid


#: VMs being built, written before Proxmox is asked to create them. A record
#: whose process is gone marks a VM that a restart left half-built.
BUILDING_FILE = Path(__file__).resolve().parent / "building.json"


def _process_token(pid):
    """An id for one running process that a reused pid cannot match."""
    try:
        started = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except (OSError, IndexError):
        return None
    return f"{pid}:{started}:{boot}"


def begin_build(vmid, name):
    owner = _process_token(os.getpid())
    if owner is None:
        return  # no /proc: ownership cannot be checked, so never auto-destroy
    record = {"vmid": vmid, "name": name, "owner": owner, "created_at": time.time()}
    poolstore.update(BUILDING_FILE, lambda rs: [r for r in rs if r["vmid"] != vmid] + [record])


def end_build(vmid):
    """The VM is in the pool file, or gone. Best effort: a leftover record of a
    pooled VM is harmless, but failing here would undo a finished build."""
    try:
        poolstore.update(BUILDING_FILE, lambda rs: [r for r in rs if r["vmid"] != vmid])
    except (OSError, ValueError) as exc:
        applog.log.info(f"[{vmid}] Could not clear the build record: {exc}")


def abandon_build(vmid):
    """Cleaning up a failed build failed too: leave the VM to the reaper."""
    poolstore.update(BUILDING_FILE, lambda rs: [
        {**r, "owner": ""} if r["vmid"] == vmid else r for r in rs])


def abandoned_builds():
    """Records whose process no longer runs (the CLI may be building as well)."""
    try:
        records = poolstore.load(BUILDING_FILE)
    except FileNotFoundError:
        return []
    return [r for r in records
            if not r["owner"] or _process_token(r["owner"].split(":")[0]) != r["owner"]]


def clone_template(proxmox, config, student_id, log):
    node = proxmox.nodes(config["proxmox_node"])
    for attempt in range(3):
        vmid = allocate_vmid(proxmox, node)
        try:
            log(f"[{vmid}] Cloning template...")
            begin_build(vmid, f"workshop-{student_id}")
            # sometimes, if the pool is not defined, permissions issues will ensure
            upid = node.qemu(config["template_vm_id"]).clone.post(
                    newid=vmid,
                    name=f"workshop-{student_id}",
                    full=0,
                    **({"pool": WORKSHOP_POOL} if WORKSHOP_POOL else {}),
            )
            return vmid, upid
        except Exception as exc:
            taken = "already exists" in str(exc).lower()
            if taken:
                end_build(vmid)  # someone else's VM
            if attempt == 2 or not taken:
                raise CloneError(vmid, exc) from exc


def switch_windows_nic_to_dhcp(proxmox, config, vmid, log):
    """Windows clone NIC repair: flip static-in-guest config to DHCP.

    A template sealed with a static IP from its build realm keeps
    answering ``network-get-interfaces`` with an address this host can
    never route (the workshop realm here is 192.168.100.0/24, but e.g. the
    gavelport DC template ships its build site's 10.250.250.10/24 static).
    The port probe then cannot succeed no matter the timeout, and every
    failed provision became a clone + 10-minute wait + destroy loop. Switch
    every guest NIC to DHCP through the qemu guest agent (the bridge's DHCP
    server leases reachable addresses -- every other Windows workshop
    template boots that way) and return the freshly leased IP. Raises on
    failure so the caller keeps its normal provision-failure semantics.
    """
    import guest
    node = config["proxmox_node"]
    listing = guest.run(proxmox, node, vmid,
                        ["cmd.exe", "/c", "netsh", "interface", "show", "interface"],
                        timeout_s=90)
    text = listing.get("out-data") or ""
    names = []
    for line in text.splitlines():
        parts = line.split(None, 3)
        # data rows look like: Enabled   Connected   Dedicated   Ethernet
        if len(parts) == 4 and parts[0] in ("Enabled", "Disabled") \
                and parts[1] in ("Connected", "Disconnected"):
            names.append(parts[3].strip())
    if not names:
        raise RuntimeError(f"no guest NICs reported by netsh ({text[:120]!r})")
    for name in names:
        log(f"[{vmid}] Guest NIC {name!r}: switching static config to DHCP")
        tail = ["netsh", "interface", "ip", "set", "address"]
        result = guest.run(proxmox, node, vmid,
                           ["cmd.exe", "/c"] + tail + ["name=" + name, "dhcp"],
                           timeout_s=120)
        code = result.get("exitcode")
        if code not in (0, None):
            # spaced adapter names may lose quoting when the agent joins the
            # argv into one Windows command line; retry with quotes embedded.
            result = guest.run(proxmox, node, vmid,
                               ["cmd.exe", "/c"] + tail + ["name=" + '"' + name + '"', "dhcp"],
                               timeout_s=120)
            if result.get("exitcode") not in (0, None):
                raise RuntimeError(f"netsh set address on {name!r} failed "
                                   f"(exitcode={result.get('exitcode')})")
    # DNS should follow the lease too; refusal here is non-fatal.
    for name in names:
        try:
            guest.run(proxmox, node, vmid,
                      ["cmd.exe", "/c", "netsh", "interface", "ip", "set", "dns",
                       "name=" + '"' + name + '"', "dhcp"],
                      timeout_s=120)
        except Exception:
            pass
    deadline = time.time() + 150
    last_error = None
    while time.time() < deadline:
        time.sleep(5)
        try:
            return get_vm_ip(proxmox, config, vmid, timeout=30)
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"guest has no usable IP after switching to DHCP: {last_error}")


def provision_worker(proxmox, config, student_id, log):
    node = proxmox.nodes(config["proxmox_node"])
    access_method = config["template_vm_access_method"]
    vmid = None
    upid = None

    try:
        ensure_template(proxmox, config)

        with clone_lock:
            vmid, upid = clone_template(proxmox, config, student_id, log)
            wait_for_task(node, upid)

        log(f"[{vmid}] Booting VM...")
        node.qemu(vmid).status.start.post()

        log(f"[{vmid}] Waiting for IP...")
        vm_ip = get_vm_ip(proxmox, config, vmid, timeout=IP_TIMEOUTS.get(access_method, 120))

        log(f"[{vmid}] Waiting for {access_method}...")
        try:
            wait_for_port(vm_ip, int(get_port(access_method)), timeout=PORT_TIMEOUTS.get(access_method, 300))
        except TimeoutError:
            if access_method != "rdp":
                raise
            # A Windows template sealed in a foreign network realm keeps
            # announcing an unreachable static IP (qemu-ga reports it
            # verbatim, e.g. 10.250.250.10), so the probe above can never
            # connect regardless of the wait. Flip the guest NIC to DHCP and
            # probe the freshly leased address instead; if even that fails,
            # raise into the normal cleanup path.
            log(f"[{vmid}] {access_method} never opened on {vm_ip}; "
                f"switching guest NIC to DHCP and re-probing")
            new_ip = switch_windows_nic_to_dhcp(proxmox, config, vmid, log)
            if not new_ip or new_ip == vm_ip:
                raise
            log(f"[{vmid}] Guest acquired lease {new_ip}; waiting again")
            wait_for_port(new_ip, int(get_port(access_method)), timeout=PORT_TIMEOUTS.get(access_method, 300))
            vm_ip = new_ip

        guac_url, expires_at = generate_guac_url(config, vm_ip, student_id)
        return vmid, student_id, guac_url, expires_at
    except Exception as exc:
        if vmid is None and isinstance(exc, CloneError):
            vmid = exc.vmid
            deadline = time.time() + 900
            while time.time() < deadline:
                try:
                    if not node.qemu(vmid).config.get().get("lock"):
                        break
                except Exception:
                    break
                time.sleep(5)
        log(f"[{vmid}] Provision failed: {exc}")
        if upid:
            try:
                wait_for_task(node, upid)
            except Exception:
                pass
        if vmid is None:
            raise
        log(f"[{vmid}] Cleaning up VM...")
        try:
            from destroy import destroy_worker
            destroy_worker(proxmox, config["proxmox_node"], vmid, f"workshop-{student_id}", log)
            end_build(vmid)
        except Exception as cleanup_exc:
            log(f"[{vmid}] ⚠️ Cleanup failed, the portal will retry: {cleanup_exc}")
            abandon_build(vmid)
        raise


def append_pool_entries(output_file, entries):
    return poolstore.update(output_file, lambda pool: pool + entries)


def pool_slug(pool_name):
    slug = re.sub(r"[^a-z0-9]+", "-", (pool_name or "").lower()).strip("-")
    return slug or "pool"


student_id_lock = threading.Lock()
student_id_counters = {}


def allocate_student_ids(config, count):
    slug = pool_slug(config["pool_name"])
    with student_id_lock:
        if slug not in student_id_counters:
            entries = poolstore.load(config["url_output_file"]) if config["url_output_file"] and os.path.exists(config["url_output_file"]) else []
            nums = []
            for e in entries:
                head, _, tail = e.get("student_id", "").rpartition("-")
                if head == slug and tail.isdigit():
                    nums.append(int(tail))
            try:
                proxmox = get_proxmox_client(config)
                for vm in proxmox.nodes(config["proxmox_node"]).qemu.get():
                    name = vm.get("name", "")
                    if name.startswith("workshop-"):
                        head, _, tail = name[len("workshop-"):].rpartition("-")
                        if head == slug and tail.isdigit():
                            nums.append(int(tail))
            except Exception as exc:
                applog.log.info(f"Live VM scan for student id numbering failed, using pool file only: {exc}")
            student_id_counters[slug] = max(nums, default=0)
        ids = []
        for _ in range(count):
            student_id_counters[slug] += 1
            ids.append(f"{slug}-{student_id_counters[slug]}")
        return ids


def provision_one(config, student_id, log=applog.log.info):
    proxmox = get_proxmox_client(config)
    return provision_worker(proxmox, config, student_id, log)


def run_parallel_provisioning(config, count=None, log=applog.log.info):
    proxmox = get_proxmox_client(config)
    count = count if count is not None else config["vm_count"]

    student_ids = allocate_student_ids(config, count)
    tasks = student_ids

    log("\n--- Firing off Proxmox Clones in Parallel ---")
    results = []
    entries = []
    pending = []
    pool_output_file = config["url_output_file"]
    access_method = config["template_vm_access_method"]

    def make_entry(vmid, student_id, url, expires_at):
        return {"vmid": vmid, "student_id": student_id, "uid": uuid.uuid4().hex,
                "url": url, "claimed": False, "expires_at": expires_at,
                "access_method": access_method, "pool_code": config.get("pool_code") or "",
                "template_vm_username": config["template_vm_username"],
                "template_vm_password": config["template_vm_password"],
                "created_at": time.time()}

    # keep max_workers low or parallel clones hammer the Proxmox API
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = {
            executor.submit(provision_worker, proxmox, config, sid, log): sid
            for sid in tasks
        }

        for future in concurrent.futures.as_completed(futures):
            try:
                vmid, student_id, url, expires_at = future.result()
                results.append((vmid, student_id, url, expires_at))
                entry = make_entry(vmid, student_id, url, expires_at)
                entries.append(entry)
                try:
                    full_pool = append_pool_entries(pool_output_file, [entry])
                    end_build(vmid)
                    log(f"✅ {student_id} is ready! Added to pool (now {len(full_pool)} total)")
                except Exception as exc:
                    pending.append(entry)
                    log(f"â {student_id} is ready! Pool write deferred, will retry at end ({exc})")
            except Exception as exc:
                log(f"â VM creation failed: {exc}")

    if pending:
        full_pool = append_pool_entries(pool_output_file, pending)
        for entry in pending:
            end_build(entry["vmid"])
        log(f"Flushed {len(pending)} deferred pool write(s) (now {len(full_pool)} total)")

    if results:
        log("\n=== ALL WORKSHOP VMS PROVISIONED ===")
        results.sort(key=lambda x: int(x[1].rsplit('-', 1)[1]))
        for _, student, _, _ in results:
            log(f"{student}) ready")
    else:
        log("\n=== NO WORKSHOP VMS WERE PROVISIONED ===")

    log(f"\nAdded {len(entries)} of {count} VM(s) to pool")
    return entries


if __name__ == "__main__":
    cli_config = build_config({
        "template_vm_access_method": input("Access method (ssh/vnc/rdp): ").strip(),
        "template_vm_id": input("Template VM ID: ").strip(),
        "template_vm_username": input("Template username: ").strip(),
        "template_vm_password": input("Template password: ").strip(),
        "vm_count": input("VM count: ").strip(),
        "guac_link_ttl_seconds": input("Link TTL (seconds): ").strip(),
    })
    require_template_fields(cli_config)
    applog.log.info(f"=== Creating {cli_config['vm_count']} workshop VMs ===")
    run_parallel_provisioning(cli_config)


def mint_session_url(entry, guac_link_ttl_seconds, log=applog.log.info, ip_timeout=None):
    """vm_count is a placeholder; build_config coerces it to int regardless.

    ``ip_timeout`` caps the wait for the guest agent to report an address; web
    requests keep it short because the wait holds a server thread."""
    config = build_config({
        "template_vm_access_method": entry.get("access_method"),
        "template_vm_username": entry.get("template_vm_username"),
        "template_vm_password": entry.get("template_vm_password"),
        "guac_link_ttl_seconds": guac_link_ttl_seconds,
        "vm_count": 1,
    })
    missing = [f for f in ("template_vm_access_method", "template_vm_username", "template_vm_password")
               if not config.get(f)]
    if missing:
        raise ValueError(f"Entry missing stored field(s): {', '.join(missing)}")
    proxmox = get_proxmox_client(config)
    vmid = entry["vmid"]
    try:
        status = proxmox.nodes(config["proxmox_node"]).qemu(vmid).status.current.get()
    except Exception as exc:
        if _looks_like_missing_vm(exc):
            raise VMNotFoundError(f"VM {vmid} not found on Proxmox: {exc}") from exc
        raise RuntimeError(f"VM {vmid} status check failed: {exc}") from exc
    if status.get("status") != "running":
        raise RuntimeError(f"VM {vmid} is not running (status={status.get('status')})")
    ip_timeout = ip_timeout or min(IP_TIMEOUTS.get(config["template_vm_access_method"], RECONNECT_IP_TIMEOUT), RECLAIM_IP_TIMEOUT_CAP)
    vm_ip = get_vm_ip(proxmox, config, vmid, timeout=ip_timeout)
    url, _ = generate_guac_url(config, vm_ip, entry.get("student_id") or f"vm-{vmid}")
    log(f"[{vmid}] Minted fresh session URL (ip={vm_ip})")
    return url
