import fcntl
import time
import json
import concurrent.futures
import os

import applog
import poolstore
from provision import build_config, get_proxmox_client, ensure_not_template, wait_for_task
from dotenv import load_dotenv

load_dotenv()

# Safety net: only VMs with this name prefix are ever touched
WORKSHOP_PREFIX = "workshop-"


def list_workshop_vms(proxmox, node):
    all_vms = proxmox.nodes(node).qemu.get()
    return [vm for vm in all_vms if vm.get('name', '').startswith(WORKSHOP_PREFIX) and not vm.get('template')]


TRANSIENT_DESTROY_ERRORS = ("got timeout", "lock", "busy", "did not stop", "warnings")


def destroy_worker(proxmox, node_name, vmid, vm_name, log):
    node = proxmox.nodes(node_name)

    for attempt in range(3):
        try:
            ensure_not_template(node, vmid)
            current_status = node.qemu(vmid).status.current.get()

            identity = current_status.get("name")
            if identity != vm_name:
                raise RuntimeError(f"VM {vmid} is now {identity!r}, aborting destroy")

            # Proxmox won't delete a running VM
            if current_status.get("status") == "running":
                log(f"[{vmid}] 🛑 Stopping {vm_name}...")
                node.qemu(vmid).status.stop.post()

                deadline = time.time() + 120
                while time.time() < deadline:
                    time.sleep(2)
                    status = node.qemu(vmid).status.current.get().get("status")
                    if status == "stopped":
                        break
                else:
                    raise TimeoutError(f"VM {vmid} did not stop within 120 seconds")

            identity = node.qemu(vmid).status.current.get().get("name")
            if identity != vm_name:
                raise RuntimeError(f"VM {vmid} is now {identity!r}, aborting destroy")

            log(f"[{vmid}] 💥 Destroying {vm_name}...")
            wait_for_task(node, node.qemu(vmid).delete(), 120)
            return f"✅ Successfully destroyed {vm_name} ({vmid})"

        except Exception as e:
            text = str(e).lower()
            if "does not exist" in text or "no such" in text:
                return f"VM {vm_name} ({vmid}) already gone"
            if attempt < 2 and any(marker in text for marker in TRANSIENT_DESTROY_ERRORS):
                time.sleep(15)
                continue
            raise RuntimeError(f"❌ Failed to destroy {vm_name} ({vmid}): {e}") from e


def load_pool(pool_output_file):
    if pool_output_file and os.path.exists(pool_output_file):
        with open(pool_output_file, "r") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return json.load(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return []


def run_teardown(config, mode="all", vmids=None, log=applog.log.info,
                 skip_pool_codes=()):
    """mode: 'all', 'expired', or 'specific' (vmids required for 'specific')."""
    proxmox = get_proxmox_client(config)
    pool_output_file = config["url_output_file"]

    log(f"\n--- Scanning for VMs with prefix '{WORKSHOP_PREFIX}' ---")

    target_vms = list_workshop_vms(proxmox, config["proxmox_node"])

    pool = load_pool(pool_output_file)
    # VMs another pass (the reaper or a release) is already destroying.
    marked_vmids = {entry['vmid'] for entry in pool if entry.get('destroying')}

    picked = set()
    if mode == "specific":
        wanted = {int(v) for v in (vmids or [])}
        target_vms = [vm for vm in target_vms if vm.get('vmid') in wanted]
    elif mode == "expired":
        now = time.time()
        live_vmids = {vm['vmid'] for vm in target_vms}
        paused = {str(code) for code in (skip_pool_codes or ())}

        def mark(entries):
            for entry in entries:
                if entry.get('pool_code') in paused or entry.get('pool') in paused:
                    continue
                if (entry.get('vmid') in live_vmids and not entry.get('reserved')
                        and not entry.get('destroying')
                        and entry.get('expires_at') is not None and entry['expires_at'] < now):
                    entry['destroying'] = True
                    picked.add(entry['vmid'])
            return entries

        poolstore.update(pool_output_file, mark)
        target_vms = [vm for vm in target_vms if vm.get('vmid') in picked]
    else:
        tracked_vmids = {entry['vmid'] for entry in pool}
        # Untracked workshop VMs are left alone (they may belong to another
        # portal), but say so in the job log instead of skipping silently.
        for vm in target_vms:
            if vm.get('vmid') not in tracked_vmids:
                log(f"[{vm['vmid']}] {vm.get('name')} is not tracked in the pool file; "
                    f"leaving it alone (it may belong to another portal)")
        target_vms = [vm for vm in target_vms if vm.get('vmid') in tracked_vmids]

    # Never double-destroy: skip VMs another pass is already destroying.
    if marked_vmids:
        for vm in target_vms:
            if vm.get('vmid') in marked_vmids:
                log(f"[{vm['vmid']}] already being destroyed by another pass; skipping")
        target_vms = [vm for vm in target_vms if vm.get('vmid') not in marked_vmids]

    if not target_vms:
        log("No matching workshop VMs found. Nothing to destroy!")
        return []

    log(f"Found {len(target_vms)} workshop VMs to destroy.")

    results = []
    deferred_vmids = set()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = {
                executor.submit(destroy_worker, proxmox, config["proxmox_node"], vm['vmid'], vm['name'], log): vm
                for vm in target_vms
            }

            for future in concurrent.futures.as_completed(futures):
                vm = futures[future]
                try:
                    results.append(future.result())
                    if pool_output_file:
                        try:
                            remaining_pool = poolstore.update(
                                pool_output_file,
                                lambda entries: [entry for entry in entries if entry.get('vmid') != vm['vmid']])
                            log(f"Removed {vm['name']} ({vm['vmid']}) from pool ({len(remaining_pool)} entries remaining)")
                        except Exception as exc:
                            deferred_vmids.add(vm['vmid'])
                            log(f"Pool write deferred, will retry at end ({exc})")
                except Exception as exc:
                    results.append(str(exc))
    finally:
        # Clear only this pass's own destroying marks (also when the pass
        # failed), and retry the removal of VMs whose pool write was
        # deferred. Marks owned by other passes are left untouched.
        if pool_output_file and (picked or deferred_vmids):
            def finalize_pool(entries):
                kept = []
                for entry in entries:
                    if entry.get('vmid') in deferred_vmids:
                        continue
                    if entry.get('vmid') in picked and entry.get('destroying'):
                        entry = {k: v for k, v in entry.items() if k != 'destroying'}
                    kept.append(entry)
                return kept
            try:
                remaining_pool = poolstore.update(pool_output_file, finalize_pool)
                log(f"\nUpdated pool file: {pool_output_file} ({len(remaining_pool)} entries remaining)")
            except Exception as exc:
                log(f"Pool final update failed ({exc}); destroying marks are cleared on restart")

    log("\n=== TEARDOWN COMPLETE ===")
    for result in results:
        log(result)

    return results


if __name__ == "__main__":
    cli_config = build_config()
    choice = input("Destroy ALL workshop VMs (A), only EXPIRED VMs (E), or anything else to quit: ").strip().lower()

    if choice == 'a':
        confirm = input("⚠️ WARNING: This will immediately power off and destroy ALL workshop VMs. Type 'yes' to proceed: ")
        if confirm.strip().lower() == 'yes':
            run_teardown(cli_config, mode="all")
        else:
            applog.log.info("Teardown aborted.")
    elif choice == 'e':
        confirm = input("⚠️ WARNING: This will immediately power off and destroy EXPIRED workshop VMs. Type 'yes' to proceed: ")
        if confirm.strip().lower() == 'yes':
            run_teardown(cli_config, mode="expired")
        else:
            applog.log.info("Teardown aborted.")
    else:
        applog.log.info("Teardown aborted.")
