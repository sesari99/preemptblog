# file: func.py
import json
import os
import time
import base64

import oci
from oci.pagination import list_call_get_all_results

# --------- Config from env ---------
DESIRED_COUNT     = int(os.getenv("DESIRED_COUNT", "3"))
DISPLAY_PREFIX    = os.getenv("DISPLAY_PREFIX", "preemptible-app-")
COMPARTMENT_OCID  = os.getenv("COMPARTMENT_OCID")
SUBNET_OCID       = os.getenv("SUBNET_OCID")
IMAGE_OCID        = os.getenv("IMAGE_OCID")
LB_OCID           = os.getenv("LB_OCID")
BACKEND_SET_NAME  = os.getenv("BACKEND_SET_NAME", "backendset1")
BACKEND_PORT      = int(os.getenv("BACKEND_PORT", "80"))

SHAPE             = os.getenv("SHAPE", "VM.Standard.E4.Flex")
OCPUS             = float(os.getenv("OCPUS", "1"))
MEMORY_GB         = float(os.getenv("MEMORY_GB", "4"))

# Optional: cloud-init user-data (base64 encoded below)
USER_DATA_BASH = os.getenv("USER_DATA_BASH", """#!/bin/bash
echo "$(date -Is) booted" | sudo tee -a /var/log/orchestrator.log
# your app bootstrap here (systemd, docker, etc.)
""").encode("utf-8")

WAIT_INSTANCE_AVAILABLE_SECS = int(os.getenv("WAIT_INSTANCE_AVAILABLE_SECS", "120"))
WAIT_IP_POLL_INTERVAL_SECS   = int(os.getenv("WAIT_IP_POLL_INTERVAL_SECS", "4"))


def handler(ctx, data: bytes = None):
    signer = oci.auth.signers.get_resource_principals_signer()

    compute = oci.core.ComputeClient(config={}, signer=signer)
    vnc     = oci.core.VirtualNetworkClient(config={}, signer=signer)
    lb      = oci.load_balancer.LoadBalancerClient(config={}, signer=signer)

    # --- (A) Read event (optional, we mostly ignore specifics) ---
    try:
        event = json.loads(data) if data else {}
        print(f"Received event: {event.get('eventType', 'n/a')}")
    except Exception as e:
        print(f"Event parse error: {e}")

    # --- (B) Discover current running managed instances ---
    running = get_running_managed_instances(compute)
    print(f"Running managed instances: {len(running)} / target {DESIRED_COUNT}")

    # --- (C) Launch replacements if needed ---
    if len(running) < DESIRED_COUNT:
        to_launch = DESIRED_COUNT - len(running)
        print(f"Launching {to_launch} preemptible instance(s)")
        for _ in range(to_launch):
            inst = launch_preemptible_instance(compute)
            # Wait (briefly) for IP so we can register to LB
            ip = wait_for_primary_private_ip(compute, vnc, inst.id)
            if ip:
                add_backend_if_missing(lb, ip)
            else:
                print(f"Warning: could not find IP for {inst.display_name} yet")

    # Refresh list after potential launches
    running = get_running_managed_instances(compute)

    # --- (D) Sync LB backends with currently running instances ---
    sync_lb_backends(lb, vnc, running)

    return {"status": "ok", "managed_running": len(running)}


# ---------------- Helpers ----------------

def get_running_managed_instances(compute: oci.core.ComputeClient):
    """Return list of RUNNING instances that this function manages (by prefix)."""
    all_instances = list_call_get_all_results(
        compute.list_instances,
        compartment_id=COMPARTMENT_OCID,
        lifecycle_state="RUNNING"
    ).data
    return [i for i in all_instances if (i.display_name or "").startswith(DISPLAY_PREFIX)]


def launch_preemptible_instance(compute: oci.core.ComputeClient):
    """Launch a single preemptible instance with required networking + metadata."""
    # Pick a unique-ish name (timestamp suffix); collisions don’t matter but look nicer
    name = f"{DISPLAY_PREFIX}{int(time.time())}"

    launch_details = oci.core.models.LaunchInstanceDetails(
        compartment_id=COMPARTMENT_OCID,
        display_name=name,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS, memory_in_gbs=MEMORY_GB
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=SUBNET_OCID,
            assign_public_ip=False
        ),
        metadata={
            # Add your SSH keys if needed
            # "ssh_authorized_keys": "ssh-rsa AAAA... user@host",
            "user_data": base64.b64encode(USER_DATA_BASH).decode("utf-8")
        },
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image", image_id=IMAGE_OCID
        ),
        is_preemptible=True
    )

    inst = compute.launch_instance(launch_details).data
    print(f"Launched {inst.display_name} ({inst.id}), waiting briefly for provisioning…")
    # Optionally wait for state transitions (AVAILABLE) before looking for IP
    wait_until_available(compute, inst.id)
    return inst


def wait_until_available(compute: oci.core.ComputeClient, instance_id: str):
    """Best-effort short wait for provisioning to progress."""
    deadline = time.time() + WAIT_INSTANCE_AVAILABLE_SECS
    while time.time() < deadline:
        try:
            s = compute.get_instance(instance_id).data.lifecycle_state
            if s in ("RUNNING", "STARTING"):
                return
        except Exception:
            pass
        time.sleep(3)


def wait_for_primary_private_ip(compute, vnc, instance_id: str):
    """Poll the VNIC attachments, return primary private IP if found."""
    deadline = time.time() + WAIT_INSTANCE_AVAILABLE_SECS
    while time.time() < deadline:
        try:
            vnic_attachments = list_call_get_all_results(
                compute.list_vnic_attachments,
                compartment_id=COMPARTMENT_OCID,
                instance_id=instance_id
            ).data
            for att in vnic_attachments:
                vnic = vnc.get_vnic(att.vnic_id).data
                if vnic.is_primary:
                    return vnic.private_ip
        except Exception:
            pass
        time.sleep(WAIT_IP_POLL_INTERVAL_SECS)
    return None


def list_current_backend_ips(lb: oci.load_balancer.LoadBalancerClient):
    """Return set of IPs currently registered in the backend set."""
    try:
        backends = lb.list_backends(
            load_balancer_id=LB_OCID,
            backend_set_name=BACKEND_SET_NAME
        ).data
        return {b.ip_address for b in backends}
    except oci.exceptions.ServiceError as e:
        print(f"LB list_backends error: {e}")
        return set()


def add_backend_if_missing(lb: oci.load_balancer.LoadBalancerClient, ip: str):
    """Idempotently add an IP as a backend (if not already present)."""
    existing = list_current_backend_ips(lb)
    if ip in existing:
        print(f"LB backend already present: {ip}")
        return
    try:
        lb.create_backend(
            load_balancer_id=LB_OCID,
            backend_set_name=BACKEND_SET_NAME,
            create_backend_details=oci.load_balancer.models.CreateBackendDetails(
                ip_address=ip,
                port=BACKEND_PORT,
                backup=False,
                drain=False,
                offline=False,
                weight=1
            )
        )
        print(f"LB backend added: {ip}:{BACKEND_PORT}")
    except oci.exceptions.ServiceError as e:
        # Handle race where it appeared after our initial list
        if e.status == 409:
            print(f"LB backend add conflict (already exists): {ip}")
        else:
            print(f"LB create_backend error for {ip}: {e}")


def remove_backend(lb: oci.load_balancer.LoadBalancerClient, ip: str):
    """Remove a backend by IP (ignore if missing)."""
    try:
        lb.delete_backend(
            load_balancer_id=LB_OCID,
            backend_set_name=BACKEND_SET_NAME,
            backend_name=f"{ip}:{BACKEND_PORT}"
        )
        print(f"LB backend removed: {ip}:{BACKEND_PORT}")
    except oci.exceptions.ServiceError as e:
        if e.status == 404:
            print(f"LB backend not found when removing: {ip}")
        else:
            print(f"LB delete_backend error for {ip}: {e}")


def sync_lb_backends(lb, vnc, running_instances):
    """Bring LB backend set in sync with RUNNING managed instances:
       - add IPs that are missing
       - remove IPs that belong to non-running/non-managed instances
    """
    # Collect desired IPs for managed RUNNING instances
    desired_ips = set()
    # Need a compute client to list attachments (but handler passes only vnc & lb here),
    # so we re-create a short-lived compute client:
    signer = oci.auth.signers.get_resource_principals_signer()
    compute = oci.core.ComputeClient(config={}, signer=signer)

    for inst in running_instances:
        ip = wait_for_primary_private_ip(compute, vnc, inst.id)
        if ip:
            desired_ips.add(ip)

    current_ips = list_current_backend_ips(lb)

    # Add missing
    for ip in (desired_ips - current_ips):
        add_backend_if_missing(lb, ip)

    # Remove stale
    for ip in (current_ips - desired_ips):
        print(f"Stale LB backend detected: {ip} (no corresponding RUNNING managed instance)")
        remove_backend(lb, ip)
