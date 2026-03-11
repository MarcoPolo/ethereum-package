#!/usr/bin/env python3
"""
Export a Kurtosis Ethereum devnet into a Shadow simulation.

Phases:
  1. Launch Kurtosis with configured participants
  2. Inspect enclave & collect runtime data (IPs, commands, enodes, peer IDs)
  3. Stop containers & extract full rootfs as overlay dirs
  3b. Extract genesis time & rebuild Shadow with matching start time
  4. Translate commands for Shadow (DNS→IP, remap datadirs, static peers)
  5. Generate shadow.yaml
  6. Run Shadow
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

try:
    import yaml
except ImportError:
    print("ERROR: pyyaml is required. Install with: pip install pyyaml")
    sys.exit(1)

ENCLAVE_NAME = "shadow-devnet"
WORKDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shadow-workdir")
SHADOW_SRC = os.path.expanduser("~/shadow-overlay-dir")
SHADOW_BIN = os.path.join(SHADOW_SRC, "build/src/main/shadow")

# Start times (seconds) — staggered so EL is up before CL, CL before VC
START_TIMES = {
    "el": 1,
    "cl": 5,
    "vc": 10,
    "dora": 15,
}

# How many seconds before simulation end to take the dora snapshot
SNAPSHOT_LEAD_TIME = 30


def _assign_shadow_ips(services):
    """Dynamically assign Shadow IPs based on discovered services."""
    shadow_ips = {}
    ip_counter = 1
    for svc_name in sorted(services):
        slot = _service_slot(svc_name)
        if slot not in shadow_ips:
            shadow_ips[slot] = f"11.0.0.{ip_counter}"
            ip_counter += 1
    return shadow_ips


def _service_slot(svc_name):
    """Return the short slot key like 'el-1', 'cl-2', 'vc-1', or 'dora'."""
    if svc_name == "dora":
        return "dora"
    parts = svc_name.split("-")
    return f"{parts[0]}-{parts[1]}"


def _cl_type(svc_name):
    """Extract the CL client type from a cl- service name like 'cl-1-prysm-geth'."""
    parts = svc_name.split("-")
    if len(parts) >= 3:
        return parts[2]
    return "unknown"


def _vc_type(svc_name):
    """Extract the VC client type from a vc- service name like 'vc-1-geth-prysm'."""
    # VC naming: vc-{idx}-{el_type}-{cl_type} — the CL type is the VC type
    parts = svc_name.split("-")
    if len(parts) >= 4:
        return parts[3]
    return "unknown"


def run(cmd, capture=True, check=True, **kwargs):
    """Run a shell command and return stdout."""
    print(f"  $ {cmd}")
    result = subprocess.run(
        cmd, shell=True, capture_output=capture, text=True, check=check, **kwargs
    )
    if capture:
        return result.stdout.strip()
    return None


def run_json(cmd):
    """Run a command and parse JSON output."""
    out = run(cmd)
    return json.loads(out)


# ---------------------------------------------------------------------------
# Phase 1: Launch Kurtosis
# ---------------------------------------------------------------------------
def phase1_launch_kurtosis():
    print("\n=== Phase 1: Launch Kurtosis ===")

    config = {
        "participants": [
            {
                "el_type": "geth",
                "cl_type": "prysm",
                "vc_type": "prysm",
                "count": 2,
            },
            {
                "el_type": "geth",
                "cl_type": "lighthouse",
                "vc_type": "lighthouse",
                "count": 1,
            },
        ],
        "network_params": {"network": "kurtosis"},
        "additional_services": ["dora"],
    }

    config_file = os.path.join(WORKDIR, "kurtosis-config.yaml")
    os.makedirs(WORKDIR, exist_ok=True)
    with open(config_file, "w") as f:
        yaml.dump(config, f)

    # Clean up any existing enclave
    run(f"kurtosis enclave rm -f {ENCLAVE_NAME}", check=False)

    run(
        f"kurtosis run --enclave {ENCLAVE_NAME} "
        f"github.com/ethpandaops/ethereum-package "
        f"--args-file {config_file}",
        capture=False,
    )
    print("Kurtosis enclave launched.")


# ---------------------------------------------------------------------------
# Phase 2: Inspect enclave & collect runtime data
# ---------------------------------------------------------------------------
def phase2_inspect_enclave():
    print("\n=== Phase 2: Inspect enclave ===")

    # Get service info from enclave inspect
    inspect_out = run(f"kurtosis enclave inspect {ENCLAVE_NAME}")

    # Find the enclave UUID from kurtosis enclave inspect output
    # The UUID appears in the output header
    enclave_uuid = None
    for line in inspect_out.splitlines():
        # Look for UUID pattern in the enclave info
        uuid_match = re.search(r"([0-9a-f]{32})", line)
        if uuid_match:
            enclave_uuid = uuid_match.group(1)
            break

    if not enclave_uuid:
        # Fallback: get UUID from docker labels on any kurtosis container
        fallback = run(
            'docker ps --filter "label=com.kurtosistech.app-id=kurtosis" '
            '--filter "label=com.kurtosistech.container-type=user-service" '
            '--format "{{.ID}}"'
        )
        if fallback:
            first_id = fallback.splitlines()[0]
            labels_json = run(
                f"docker inspect --format '{{{{json .Config.Labels}}}}' {first_id}"
            )
            labels = json.loads(labels_json)
            enclave_uuid = labels.get("com.kurtosistech.enclave-id", "")

    print(f"  Enclave UUID: {enclave_uuid}")

    # Find all user-service containers for this enclave (include stopped)
    docker_ps = run(
        f'docker ps -a --filter "label=com.kurtosistech.enclave-id={enclave_uuid}" '
        f'--filter "label=com.kurtosistech.container-type=user-service" '
        f'--format "{{{{.ID}}}}"'
    )

    services = {}  # service_name -> {container_id, cmd, env, entrypoint, kurtosis_ip}

    for container_id in docker_ps.splitlines():
        if not container_id.strip():
            continue

        # Get container details
        inspect_data = run_json(f"docker inspect {container_id}")
        cfg = inspect_data[0]["Config"]
        labels = cfg.get("Labels", {})
        network_settings = inspect_data[0]["NetworkSettings"]

        service_name = labels.get("com.kurtosistech.id", "")
        if not service_name:
            continue

        # Only care about el-, cl-, vc-, and dora services
        if not any(service_name.startswith(p) for p in ("el-", "cl-", "vc-")) and service_name != "dora":
            continue

        # Find the container's IP within the Kurtosis network
        kurtosis_ip = labels.get("com.kurtosistech.private-ip", "")
        if not kurtosis_ip:
            for net_name, net_data in network_settings.get("Networks", {}).items():
                if net_data.get("IPAddress"):
                    kurtosis_ip = net_data["IPAddress"]
                    break

        services[service_name] = {
            "container_id": container_id,
            "cmd": cfg.get("Cmd", []),
            "env": cfg.get("Env", []),
            "entrypoint": cfg.get("Entrypoint", []),
            "working_dir": cfg.get("WorkingDir", ""),
            "kurtosis_ip": kurtosis_ip,
        }
        print(f"  Found service: {service_name} ({container_id[:12]}) @ {kurtosis_ip}")

    if not services:
        print("ERROR: No services found in enclave")
        sys.exit(1)

    # Sort services by name for deterministic ordering
    services = dict(sorted(services.items()))

    # Restart stopped containers so we can query their APIs
    stopped_ids = []
    for svc_name, svc in services.items():
        status = run(
            f"docker inspect --format '{{{{.State.Running}}}}' {svc['container_id']}"
        )
        if status == "false":
            stopped_ids.append(svc["container_id"])
    if stopped_ids:
        print(f"  Restarting {len(stopped_ids)} stopped containers for API queries...")
        run(f"docker start {' '.join(stopped_ids)}")
        # Give services a moment to initialize
        time.sleep(5)

    # Find host-mapped ports for querying APIs
    # Query geth nodes for enode info
    enodes = {}
    for svc_name, svc in services.items():
        if not svc_name.startswith("el-"):
            continue
        # Get the host-mapped port for JSON-RPC (container port 8545)
        port_mapping = run(
            f"docker port {svc['container_id']} 8545/tcp", check=False
        )
        if not port_mapping:
            print(f"  WARNING: Could not get port mapping for {svc_name}:8545")
            continue
        host_addr = port_mapping.splitlines()[0]  # e.g., 0.0.0.0:32771
        rpc_url = f"http://{host_addr}"
        try:
            result = run(
                f"curl -s -X POST {rpc_url} "
                f'-H "Content-Type: application/json" '
                f"-d '{{\"jsonrpc\":\"2.0\",\"method\":\"admin_nodeInfo\",\"params\":[],\"id\":1}}'"
            )
            node_info = json.loads(result)
            enode = node_info["result"]["enode"]
            enodes[svc_name] = enode
            print(f"  {svc_name} enode: {enode[:60]}...")
        except Exception as e:
            print(f"  WARNING: Could not get enode for {svc_name}: {e}")

    # Query beacon nodes for peer identity
    # Try common HTTP ports: Prysm uses 3500, Lighthouse uses 4000
    peer_ids = {}
    for svc_name, svc in services.items():
        if not svc_name.startswith("cl-"):
            continue
        for http_port in (3500, 4000):
            port_mapping = run(
                f"docker port {svc['container_id']} {http_port}/tcp", check=False
            )
            if not port_mapping:
                continue
            host_addr = port_mapping.splitlines()[0]
            try:
                result = run(f"curl -s http://{host_addr}/eth/v1/node/identity")
                identity = json.loads(result)
                peer_id = identity["data"]["peer_id"]
                peer_ids[svc_name] = peer_id
                print(f"  {svc_name} peer_id: {peer_id[:30]}...")
                break
            except Exception:
                continue
        if svc_name not in peer_ids:
            print(f"  WARNING: Could not get peer_id for {svc_name}")

    return services, enodes, peer_ids


# ---------------------------------------------------------------------------
# Phase 3: Stop containers & extract rootfs
# ---------------------------------------------------------------------------
def phase3_extract(services):
    print("\n=== Phase 3: Extract container filesystems ===")

    overlays_dir = os.path.join(WORKDIR, "overlays")
    data_dir = os.path.join(WORKDIR, "data")
    os.makedirs(overlays_dir, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)

    # Stop all containers first (but don't remove them)
    container_ids = " ".join(svc["container_id"] for svc in services.values())
    run(f"docker stop {container_ids}", check=False)

    for svc_name, svc in services.items():
        cid = svc["container_id"]
        overlay_path = os.path.join(overlays_dir, svc_name)

        if os.path.exists(overlay_path):
            print(f"  Removing existing overlay: {overlay_path}")
            # Fix permissions first — previous extraction may have created
            # files with restrictive container permissions
            run(f"chmod -R u+rwX {overlay_path}", check=False)
            shutil.rmtree(overlay_path)

        os.makedirs(overlay_path)
        print(f"  Exporting {svc_name} ({cid[:12]}) -> {overlay_path}")
        run(f"docker export {cid} | tar -xf - -C {overlay_path}")

        # Fix permissions — docker export may create dirs with restrictive
        # permissions (e.g., secrets dirs with 700) that prevent docker cp
        # from writing into them when running as a non-root user.
        run(f"chmod -R u+rwX {overlay_path}")

        # docker export doesn't include volume-mounted data.
        # Use docker cp (works on stopped containers) to copy volume contents.
        inspect_data = run_json(f"docker inspect {cid}")
        mounts = inspect_data[0].get("Mounts", [])
        for mount in mounts:
            dest = mount.get("Destination", "")
            if not dest:
                continue
            overlay_dest = os.path.join(overlay_path, dest.lstrip("/"))
            os.makedirs(overlay_dest, exist_ok=True)
            # docker cp via tar stream — avoids permission issues from
            # restrictive container directory modes (e.g., secrets dirs
            # with 0700 owned by root that docker cp preserves).
            if os.path.isdir(overlay_dest):
                shutil.rmtree(overlay_dest)
            os.makedirs(overlay_dest, exist_ok=True)
            run(
                f"docker cp {cid}:{dest} - | tar -xf - --no-same-permissions --strip-components=1 -C {overlay_dest}",
                check=False,
            )
            # Fix permissions — container may have restrictive modes
            # (e.g., secrets dirs with mode 0600). Use tar's --mode flag
            # doesn't exist in all versions, so fix after extraction.
            _fix_permissions(overlay_dest)
            count = len(os.listdir(overlay_dest)) if os.path.isdir(overlay_dest) else 0
            print(f"    Copied volume {dest} ({count} items)")

    # Write a dummy resolv.conf into all overlays — docker export produces empty
    # ones since Docker injects resolv.conf at runtime. Lighthouse needs this.
    for svc_name in services:
        resolv_path = os.path.join(overlays_dir, svc_name, "etc", "resolv.conf")
        os.makedirs(os.path.dirname(resolv_path), exist_ok=True)
        with open(resolv_path, "w") as f:
            f.write("nameserver 127.0.0.1\n")
    print("  Wrote resolv.conf into all overlays")

    # Create writable home directories for each service.
    # Shadow's overlay_dir only intercepts reads; writes to /root go to
    # the real filesystem which isn't writable. We create per-service home
    # dirs and set HOME to point there in shadow.yaml.
    for svc_name in services:
        home_dir = os.path.join(data_dir, f"home-{_service_slot(svc_name)}")
        os.makedirs(home_dir, exist_ok=True)
        # Copy overlay's /root contents if present (e.g., .eth2, .lighthouse dirs)
        overlay_root = os.path.join(overlays_dir, svc_name, "root")
        if os.path.isdir(overlay_root):
            for item in os.listdir(overlay_root):
                src_item = os.path.join(overlay_root, item)
                dst_item = os.path.join(home_dir, item)
                if os.path.isdir(src_item):
                    if os.path.exists(dst_item):
                        shutil.rmtree(dst_item)
                    shutil.copytree(src_item, dst_item)
                else:
                    shutil.copy2(src_item, dst_item)
            print(f"  Created writable home for {_service_slot(svc_name)}")

    # Copy Lighthouse VC validator keys to writable location.
    # Lighthouse creates validator_definitions.yml inside the keys dir,
    # which fails via overlay since writes go to the real FS.
    for svc_name in services:
        if not svc_name.startswith("vc-"):
            continue
        vc = _vc_type(svc_name)
        if vc != "lighthouse":
            continue
        slot = _service_slot(svc_name)
        overlay = os.path.join(overlays_dir, svc_name)
        # Copy validator-keys to writable data dir
        src_keys = os.path.join(overlay, "validator-keys", "keys")
        src_secrets = os.path.join(overlay, "validator-keys", "secrets")
        dst_keys = os.path.join(data_dir, f"lh-vc-{slot}", "keys")
        dst_secrets = os.path.join(data_dir, f"lh-vc-{slot}", "secrets")
        for src, dst in [(src_keys, dst_keys), (src_secrets, dst_secrets)]:
            if os.path.isdir(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
                print(f"  Copied {src} -> {dst}")

    # Pre-copy writable data directories dynamically based on discovered services
    for svc_name in services:
        # Skip non-indexed services (dora, etc.)
        if not any(svc_name.startswith(p) for p in ("el-", "cl-", "vc-")):
            continue
        slot = _service_slot(svc_name)
        idx = slot.split("-")[1]
        overlay = os.path.join(overlays_dir, svc_name)

        if svc_name.startswith("el-"):
            # Geth execution data
            src = os.path.join(overlay, "data", "geth", "execution-data")
            dst = os.path.join(data_dir, f"geth-{idx}", "execution-data")
            if os.path.exists(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                print(f"  Copying geth-{idx} execution data")
                shutil.copytree(src, dst)
            else:
                print(f"  WARNING: {src} not found, creating empty dir")
                os.makedirs(dst, exist_ok=True)

        elif svc_name.startswith("cl-"):
            cl = _cl_type(svc_name)
            # Beacon data directory varies by client
            if cl == "prysm":
                src = os.path.join(overlay, "data", "prysm", "beacon-data")
            elif cl == "lighthouse":
                src = os.path.join(overlay, "data", "lighthouse", "beacon-data")
            else:
                src = os.path.join(overlay, "data", cl, "beacon-data")
            dst = os.path.join(data_dir, f"beacon-{idx}", "beacon-data")
            if os.path.exists(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                print(f"  Copying beacon-{idx} ({cl}) beacon data")
                shutil.copytree(src, dst)
            else:
                print(f"  WARNING: {src} not found, creating empty dir")
                os.makedirs(dst, exist_ok=True)

    # Shadow requires dynamically linked ELFs. If geth is static, rebuild it.
    # Find the first geth binary to check
    first_el = None
    for svc_name in services:
        if svc_name.startswith("el-"):
            first_el = svc_name
            break
    if first_el:
        geth_bin = os.path.join(overlays_dir, first_el, "usr", "local", "bin", "geth")
        if os.path.isfile(geth_bin) and _is_static_elf(geth_bin):
            print("  Geth is statically linked — building dynamic version...")
            dynamic_geth = os.path.join(WORKDIR, "geth-dynamic")
            if not os.path.isfile(dynamic_geth):
                run(
                    "docker build -t geth-dynamic -f - /tmp << 'DOCKERFILE'\n"
                    "FROM golang:1.24-bookworm AS builder\n"
                    "RUN apt-get update && apt-get install -y git build-essential\n"
                    "RUN git clone --depth 1 https://github.com/ethereum/go-ethereum.git /go-ethereum\n"
                    "WORKDIR /go-ethereum\n"
                    "RUN CGO_ENABLED=1 go build -o /geth ./cmd/geth\n"
                    "FROM scratch\n"
                    "COPY --from=builder /geth /geth\n"
                    "DOCKERFILE",
                    check=True,
                )
                cid = run("docker create --entrypoint /bin/true geth-dynamic")
                run(f"docker cp {cid}:/geth {dynamic_geth}")
                run(f"docker rm {cid}", check=False)
            for svc_name in services:
                if svc_name.startswith("el-"):
                    target = os.path.join(overlays_dir, svc_name, "usr", "local", "bin", "geth")
                    if os.path.isfile(target):
                        shutil.copy2(dynamic_geth, target)
                        print(f"  Replaced geth in {svc_name} with dynamic build")

    print("  Filesystem extraction complete.")


# ---------------------------------------------------------------------------
# Phase 3b: Extract genesis time & rebuild Shadow with matching start time
# ---------------------------------------------------------------------------
def _get_genesis_time(services):
    """Extract genesis time from the Kurtosis enclave's config files."""
    overlays_dir = os.path.join(WORKDIR, "overlays")
    # Try to find genesis.json or config.yaml in any EL/CL overlay
    for svc_name in sorted(services):
        overlay = os.path.join(overlays_dir, svc_name)
        # Check CL config.yaml for MinGenesisTime
        for root, dirs, files in os.walk(overlay):
            for fname in files:
                if fname == "config.yaml":
                    fpath = os.path.join(root, fname)
                    try:
                        with open(fpath) as f:
                            content = f.read()
                        for line in content.splitlines():
                            if "MIN_GENESIS_TIME" in line:
                                val = line.split(":")[-1].strip().strip("'\"")
                                genesis_time = int(val)
                                print(f"  Found MIN_GENESIS_TIME={genesis_time} in {fpath}")
                                return genesis_time
                    except Exception:
                        pass
                # Check genesis.json for timestamp
                if fname == "genesis.json":
                    fpath = os.path.join(root, fname)
                    try:
                        with open(fpath) as f:
                            data = json.load(f)
                        ts_hex = data.get("timestamp", "")
                        if ts_hex:
                            genesis_time = int(ts_hex, 16) if ts_hex.startswith("0x") else int(ts_hex)
                            print(f"  Found genesis timestamp={genesis_time} in {fpath}")
                            return genesis_time
                    except Exception:
                        pass
    return None


def phase3b_update_shadow_start_time(services):
    """Update Shadow's SIMULATION_START_SEC to match the devnet genesis time and rebuild."""
    print("\n=== Phase 3b: Update Shadow start time ===")

    genesis_time = _get_genesis_time(services)
    if genesis_time is None:
        print("  ERROR: Could not find genesis time in overlays")
        sys.exit(1)

    # Start Shadow 30 seconds before genesis so services have time to initialize
    start_sec = genesis_time - 30
    start_nanos = start_sec * 1_000_000_000
    simtime_max = (2**64 - 2) - start_nanos  # EMUTIME_MAX - EMUTIME_SIMULATION_START

    print(f"  Genesis time:         {genesis_time}")
    print(f"  Shadow start time:    {start_sec} ({start_sec - genesis_time}s before genesis)")
    print(f"  EMUTIME_SIM_START:    {start_nanos}")
    print(f"  SIMTIME_MAX:          {simtime_max}")

    # Update emulated_time.rs
    emu_time_rs = os.path.join(
        SHADOW_SRC, "src/lib/shadow-shim-helper-rs/src/emulated_time.rs"
    )
    with open(emu_time_rs) as f:
        content = f.read()

    import re as _re
    original = content
    content = _re.sub(
        r"(pub const SIMULATION_START_SEC: u64 = )\d+u64;",
        f"\\g<1>{start_sec}u64;",
        content,
    )
    content = _re.sub(
        r"(pub const EMUTIME_SIMULATION_START: CEmulatedTime = )\d+u64 \* 1_000_000_000u64;",
        f"\\g<1>{start_sec}u64 * 1_000_000_000u64;",
        content,
    )
    if content != original:
        with open(emu_time_rs, "w") as f:
            f.write(content)
        print(f"  Updated {emu_time_rs}")

    # Update simulation_time.rs
    sim_time_rs = os.path.join(
        SHADOW_SRC, "src/lib/shadow-shim-helper-rs/src/simulation_time.rs"
    )
    with open(sim_time_rs) as f:
        content = f.read()

    original = content
    content = _re.sub(
        r"(pub const SIMTIME_MAX: CSimulationTime = )\d+u64;",
        f"\\g<1>{simtime_max}u64;",
        content,
    )
    if content != original:
        with open(sim_time_rs, "w") as f:
            f.write(content)
        print(f"  Updated {sim_time_rs}")

    # Rebuild Shadow
    print("  Rebuilding Shadow (this may take a minute)...")
    build_dir = os.path.join(SHADOW_SRC, "build")
    run(f"cmake --build {build_dir} --parallel $(nproc)", capture=False, check=True)
    print("  Shadow rebuilt successfully.")


# ---------------------------------------------------------------------------
# Phase 4: Translate commands for Shadow
# ---------------------------------------------------------------------------
def _build_dns_map(services, shadow_ips):
    """Map Kurtosis service DNS names to Shadow IPs."""
    dns_map = {}
    for svc_name in services:
        slot = _service_slot(svc_name)
        shadow_ip = shadow_ips.get(slot)
        if shadow_ip:
            dns_map[svc_name] = shadow_ip
    return dns_map


def _extract_command_string(svc):
    """Extract the actual command string from Docker entrypoint+cmd."""
    entrypoint = svc.get("entrypoint", []) or []
    cmd = svc.get("cmd", []) or []

    full = entrypoint + cmd

    # Join into single string
    cmd_str = " ".join(full)

    # Unwrap sh -c '...' or sh -c "..."
    sh_c_match = re.match(r"^.*?sh\s+-c\s+(.+)$", cmd_str, re.DOTALL)
    if sh_c_match:
        inner = sh_c_match.group(1).strip()
        # Remove outer quotes if present
        if (inner.startswith("'") and inner.endswith("'")) or (
            inner.startswith('"') and inner.endswith('"')
        ):
            inner = inner[1:-1]
        cmd_str = inner

    # Remove exec prefix
    cmd_str = re.sub(r"^\s*exec\s+", "", cmd_str)

    return cmd_str.strip()


def _replace_dns(cmd_str, dns_map):
    """Replace all DNS service names with Shadow IPs in a command string.

    Uses word-boundary-aware replacement to avoid replacing substrings
    (e.g., 'dora' inside 'dora-explorer').
    """
    for dns_name, ip in sorted(dns_map.items(), key=lambda x: -len(x[0])):
        # Replace dns_name when it appears as a hostname (preceded by // or @
        # or space or start-of-string, followed by : or / or space or end)
        pattern = r'(?<=[/: @=,])' + re.escape(dns_name) + r'(?=[:/\s,]|$)'
        cmd_str = re.sub(pattern, ip, cmd_str)
    return cmd_str


def _fix_permissions(path):
    """Recursively fix permissions on a directory tree.

    Handles the case where directories have restrictive permissions (e.g.,
    mode 0600 from container secrets dirs) that prevent normal chmod -R
    or find from traversing.
    """
    import stat
    if os.path.isfile(path):
        os.chmod(path, os.stat(path).st_mode | stat.S_IRUSR | stat.S_IWUSR)
        return
    if not os.path.isdir(path):
        return
    # Fix this directory first so we can list its contents
    os.chmod(path, os.stat(path).st_mode | stat.S_IRWXU)
    for entry in os.listdir(path):
        child = os.path.join(path, entry)
        _fix_permissions(child)


def _is_static_elf(path):
    """Check if a binary is a statically linked ELF."""
    try:
        result = subprocess.run(
            ["file", path], capture_output=True, text=True, check=True
        )
        return "statically linked" in result.stdout
    except Exception:
        return False


def _generate_dora_config(services, shadow_ips, dora_data_dir):
    """Generate a dora-config.yaml for running inside Shadow."""
    cl_endpoints = []
    el_endpoints = []
    for svc_name in sorted(services):
        slot = _service_slot(svc_name)
        ip = shadow_ips.get(slot)
        if not ip:
            continue
        if svc_name.startswith("cl-"):
            cl = _cl_type(svc_name)
            http_port = 3500 if cl == "prysm" else 4000
            cl_endpoints.append({
                "url": f"http://{ip}:{http_port}",
                "name": svc_name,
                "archive": True,
            })
        elif svc_name.startswith("el-"):
            el_endpoints.append({
                "url": f"http://{ip}:8545",
                "name": svc_name,
                "archive": True,
            })

    return {
        "logging": {"outputLevel": "info"},
        "chain": {"displayName": "shadow-devnet"},
        "server": {"host": "0.0.0.0", "port": "8080"},
        "frontend": {
            "enabled": True,
            "debug": False,
            "pprof": False,
            "minimize": False,
            "disablePageCache": True,
            "siteName": "Dora the Explorer",
            "siteSubtitle": "Shadow Devnet",
            "showSensitivePeerInfos": True,
            "showValidatorSummary": True,
        },
        "api": {"enabled": True, "corsOrigins": ["*"]},
        "beaconapi": {
            "endpoints": cl_endpoints,
            "localCacheSize": 10,
        },
        "executionapi": {
            "genesisConfig": "/network-configs/genesis.json",
            "endpoints": el_endpoints,
        },
        "indexer": {
            "inMemoryEpochs": 8,
            "disableSynchronizer": False,
            "syncEpochCooldown": 1,
            "maxParallelValidatorSetRequests": 2,
        },
        "mevIndexer": {"relays": []},
        "database": {
            "engine": "sqlite",
            "sqlite": {"file": os.path.join(dora_data_dir, "dora-database.sqlite")},
        },
        "blockDb": {
            "engine": "pebble",
            "pebble": {
                "path": os.path.join(dora_data_dir, "dora-blockdb.peb"),
                "cacheSize": 100,
            },
        },
    }


def phase4_translate(services, enodes, peer_ids, shadow_ips):
    print("\n=== Phase 4: Translate commands ===")

    dns_map = _build_dns_map(services, shadow_ips)
    data_dir = os.path.join(WORKDIR, "data")

    # Build static-nodes.json for geth
    # Remap enode IPs to Shadow IPs
    shadow_enodes = {}
    for svc_name, enode in enodes.items():
        slot = _service_slot(svc_name)
        shadow_ip = shadow_ips[slot]
        # Replace the IP portion of enode://pubkey@IP:port?discport=port
        remapped = re.sub(
            r"@[\d.]+:", f"@{shadow_ip}:", enode
        )
        shadow_enodes[svc_name] = remapped

    # Write static-nodes.json for each geth
    enode_list = list(shadow_enodes.values())
    for svc_name in services:
        if not svc_name.startswith("el-"):
            continue
        idx = svc_name.split("-")[1]
        static_nodes_path = os.path.join(
            data_dir, f"geth-{idx}", "execution-data", "geth", "static-nodes.json"
        )
        os.makedirs(os.path.dirname(static_nodes_path), exist_ok=True)
        # Each geth gets ALL enodes (geth ignores its own)
        with open(static_nodes_path, "w") as f:
            json.dump(enode_list, f, indent=2)
        print(f"  Wrote {static_nodes_path}")

    # Find the first prysm beacon to use as the attestation funnel
    # (gossipsub mesh doesn't form with few peers, so we funnel all
    # validator attestations through one beacon via gRPC/HTTP)
    first_cl_slot = None
    first_cl_type = None
    for svc_name in sorted(services):
        if svc_name.startswith("cl-"):
            first_cl_slot = _service_slot(svc_name)
            first_cl_type = _cl_type(svc_name)
            break
    first_cl_ip = shadow_ips.get(first_cl_slot, "11.0.0.3")

    # Translate each service's command
    translated = {}
    for svc_name, svc in services.items():
        slot = _service_slot(svc_name)
        shadow_ip = shadow_ips.get(slot)
        if not shadow_ip:
            print(f"  WARNING: No Shadow IP for {svc_name}, skipping")
            continue

        cmd_str = _extract_command_string(svc)
        cmd_str = _replace_dns(cmd_str, dns_map)

        # Replace Kurtosis IP placeholders and actual IPs
        kurtosis_ip = svc.get("kurtosis_ip", "")
        if kurtosis_ip:
            cmd_str = cmd_str.replace(kurtosis_ip, shadow_ip)
        cmd_str = cmd_str.replace("KURTOSIS_IP_ADDR_PLACEHOLDER", shadow_ip)

        # Service-specific transformations
        if svc_name.startswith("el-"):
            idx = int(svc_name.split("-")[1])
            writable_datadir = os.path.join(
                data_dir, f"geth-{idx}", "execution-data"
            )
            cmd_str = re.sub(
                r"--datadir=[^\s]+",
                f"--datadir={writable_datadir}",
                cmd_str,
            )
            # Remove --bootnodes (replaced by static-nodes.json)
            cmd_str = re.sub(r"\s*--bootnodes=[^\s]*", "", cmd_str)
            # Disable IPC — Shadow doesn't support Unix domain sockets
            cmd_str += " --ipcdisable"

        elif svc_name.startswith("cl-"):
            idx = int(svc_name.split("-")[1])
            cl = _cl_type(svc_name)
            writable_datadir = os.path.join(
                data_dir, f"beacon-{idx}", "beacon-data"
            )
            cmd_str = re.sub(
                r"--datadir=[^\s]+",
                f"--datadir={writable_datadir}",
                cmd_str,
            )

            if cl == "prysm":
                # Replace --bootstrap-node flags with --peer flags (TCP)
                cmd_str = re.sub(r"\s*--bootstrap-node=[^\s]*", "", cmd_str)
                # Add --peer flags for all OTHER beacon nodes using TCP
                for other_name, other_peer_id in peer_ids.items():
                    if other_name == svc_name:
                        continue
                    other_slot = _service_slot(other_name)
                    other_ip = shadow_ips[other_slot]
                    other_cl = _cl_type(other_name)
                    tcp_port = 13000 if other_cl == "prysm" else 9000
                    cmd_str += f" --peer=/ip4/{other_ip}/tcp/{tcp_port}/p2p/{other_peer_id}"
                # Subscribe to all attestation subnets
                if "--subscribe-all-subnets" not in cmd_str:
                    cmd_str += " --subscribe-all-subnets"
                cmd_str += " --disable-peer-scorer"
                cmd_str += " --p2p-colocation-whitelist=11.0.0.0/8"

            elif cl == "lighthouse":
                # Replace --boot-nodes with --libp2p-addresses for static peers (TCP)
                cmd_str = re.sub(r"\s*--boot-nodes=[^\s]*", "", cmd_str)
                # Add --libp2p-addresses for all OTHER beacon nodes using TCP
                libp2p_addrs = []
                trusted_peers = []
                for other_name, other_peer_id in peer_ids.items():
                    if other_name == svc_name:
                        continue
                    other_slot = _service_slot(other_name)
                    other_ip = shadow_ips[other_slot]
                    other_cl = _cl_type(other_name)
                    tcp_port = 13000 if other_cl == "prysm" else 9000
                    libp2p_addrs.append(f"/ip4/{other_ip}/tcp/{tcp_port}/p2p/{other_peer_id}")
                    trusted_peers.append(other_peer_id)
                if libp2p_addrs:
                    cmd_str += f" --libp2p-addresses={','.join(libp2p_addrs)}"
                if trusted_peers:
                    cmd_str += f" --trusted-peers={','.join(trusted_peers)}"
                # Supernode mode (all subnets)
                if "--supernode" not in cmd_str:
                    cmd_str += " --supernode"
                # Disable discovery (static peering only)
                if "--disable-discovery" not in cmd_str:
                    cmd_str += " --disable-discovery"
                # Disable QUIC — Shadow doesn't support it
                if "--disable-quic" not in cmd_str:
                    cmd_str += " --disable-quic"

        elif svc_name.startswith("vc-"):
            vc = _vc_type(svc_name)
            idx = int(svc_name.split("-")[1])
            # Point all validators at the first beacon so it has all attestations.
            # gossipsub mesh doesn't form for attestation subnets with few peers.
            if vc == "prysm":
                cmd_str = re.sub(
                    r"--beacon-rpc-provider=[^\s]+",
                    f"--beacon-rpc-provider={first_cl_ip}:4000",
                    cmd_str,
                )
            elif vc == "lighthouse":
                # Lighthouse VC uses HTTP --beacon-nodes
                # Prysm HTTP API is on 3500, Lighthouse on 4000
                http_port = 3500 if first_cl_type == "prysm" else 4000
                cmd_str = re.sub(
                    r"--beacon-nodes=[^\s]+",
                    f"--beacon-nodes=http://{first_cl_ip}:{http_port}",
                    cmd_str,
                )
                # Remap validators-dir and secrets-dir to writable paths
                writable_keys = os.path.join(data_dir, f"lh-vc-{slot}", "keys")
                writable_secrets = os.path.join(data_dir, f"lh-vc-{slot}", "secrets")
                cmd_str = re.sub(
                    r"--validators-dir=[^\s]+",
                    f"--validators-dir={writable_keys}",
                    cmd_str,
                )
                cmd_str = re.sub(
                    r"--secrets-dir=[^\s]+",
                    f"--secrets-dir={writable_secrets}",
                    cmd_str,
                )
                # Update validator_definitions.yml to use writable paths
                vd_path = os.path.join(writable_keys, "validator_definitions.yml")
                if os.path.isfile(vd_path):
                    with open(vd_path) as vdf:
                        vd_content = vdf.read()
                    vd_content = vd_content.replace(
                        "/validator-keys/keys/", f"{writable_keys}/"
                    )
                    vd_content = vd_content.replace(
                        "/validator-keys/secrets/", f"{writable_secrets}/"
                    )
                    with open(vd_path, "w") as vdf:
                        vdf.write(vd_content)
                    print(f"    Updated validator_definitions.yml paths")

        elif svc_name == "dora":
            # Generate dora config with Shadow IPs and writable paths
            dora_data_dir = os.path.join(data_dir, "dora")
            os.makedirs(dora_data_dir, exist_ok=True)
            dora_config = _generate_dora_config(services, shadow_ips, dora_data_dir)
            dora_config_path = os.path.join(dora_data_dir, "dora-config.yaml")
            with open(dora_config_path, "w") as f:
                yaml.dump(dora_config, f, default_flow_style=False, sort_keys=False)
            # Replace the -config path in command, keep the binary
            cmd_str = re.sub(
                r"-config\s+[^\s]+",
                f"-config {dora_config_path}",
                cmd_str,
            )
            print(f"    Generated dora config at {dora_config_path}")

        # Extract binary path (first token)
        tokens = cmd_str.split()
        binary = tokens[0]
        args = " ".join(tokens[1:]) if len(tokens) > 1 else ""

        # Resolve binary path to the real filesystem path inside the overlay.
        # Shadow's config-time resolution uses which::which() on the real FS,
        # so we must point to the actual overlay file, not the container path.
        overlay_path = os.path.join(WORKDIR, "overlays", svc_name)
        if not binary.startswith("/"):
            # Relative binary — first try container's working directory
            working_dir = svc.get("working_dir", "").lstrip("/")
            if working_dir:
                candidate = os.path.join(overlay_path, working_dir, binary.lstrip("./"))
                if os.path.isfile(candidate):
                    binary = candidate
            if not os.path.isfile(binary):
                # Search PATH-like dirs in overlay
                search_dirs = [
                    "usr/local/bin", "usr/bin", "bin", "usr/local/sbin",
                    "usr/sbin", "sbin", "opt/bin",
                ]
                for d in search_dirs:
                    candidate = os.path.join(overlay_path, d, binary)
                    if os.path.isfile(candidate):
                        binary = candidate
                        break
        else:
            # Absolute binary — resolve to overlay real path
            real_binary = os.path.join(overlay_path, binary.lstrip("/"))
            if os.path.isfile(real_binary):
                binary = real_binary

        # Shadow can't spawn statically linked ELFs (posix_spawn fails
        # without LD_PRELOAD shim). Wrap in a bash script so Shadow spawns
        # bash (dynamically linked) which then exec's the static binary.
        if _is_static_elf(binary):
            wrapper_path = binary + ".shadow-wrapper.sh"
            with open(wrapper_path, "w") as wf:
                wf.write(f"#!/bin/bash\nexec {binary} \"$@\"\n")
            os.chmod(wrapper_path, 0o755)
            print(f"  Created wrapper for static binary: {wrapper_path}")
            binary = wrapper_path

        translated[svc_name] = {
            "binary": binary,
            "args": args,
            "shadow_ip": shadow_ip,
        }
        print(f"  {svc_name}: {binary} {args[:80]}...")

    return translated


# ---------------------------------------------------------------------------
# Phase 5: Generate shadow.yaml
# ---------------------------------------------------------------------------
def phase5_generate_shadow_yaml(translated, services):
    print("\n=== Phase 5: Generate shadow.yaml ===")

    hosts = {}
    for svc_name, info in sorted(translated.items()):
        slot = _service_slot(svc_name)
        prefix = slot.split("-")[0]  # el, cl, or vc

        # Shadow host name: geth-1, beacon-1, validator-1, dora etc.
        if svc_name == "dora":
            host_name = "dora"
        else:
            idx = slot.split("-")[1]
            if prefix == "el":
                host_name = f"geth-{idx}"
            elif prefix == "cl":
                host_name = f"beacon-{idx}"
            elif prefix == "vc":
                host_name = f"validator-{idx}"
            else:
                host_name = svc_name

        overlay_rel = f"./overlays/{svc_name}"

        # Writable home dir — overlay only intercepts reads, writes to
        # /root go to real FS which isn't writable by the user.
        home_path = os.path.join(
            os.path.abspath(os.path.join(WORKDIR, "data")),
            f"home-{slot}",
        )

        hosts[host_name] = {
            "network_node_id": 0,
            "ip_addr": info["shadow_ip"],
            "processes": [
                {
                    "path": info["binary"],
                    "args": info["args"],
                    "environment": {"HOME": home_path},
                    "start_time": f"{START_TIMES[prefix]}s",
                    "expected_final_state": "running",
                    "overlay_dir": overlay_rel,
                }
            ],
        }

    # Add snapshot host to capture dora HTML before simulation ends
    stop_time_s = 1950
    dora_ip = None
    for svc_name, info in translated.items():
        if svc_name == "dora":
            dora_ip = info["shadow_ip"]
            break

    if dora_ip:
        snapshot_dir = os.path.join(WORKDIR, "dora-snapshot")
        os.makedirs(snapshot_dir, exist_ok=True)
        snapshot_time = stop_time_s - SNAPSHOT_LEAD_TIME
        dora_url = f"http://{dora_ip}:8080"

        # Create snapshot script — curl HTML pages, then extract and fetch
        # referenced static assets (JS, CSS, webfonts) from the HTML
        snapshot_script = os.path.join(WORKDIR, "snapshot-dora.sh")
        with open(snapshot_script, "w") as f:
            f.write(f"""#!/bin/bash
sleep {snapshot_time}
echo "Starting dora snapshot at simtime {snapshot_time}s" >&2
for page in "" "validators" "slots" "epochs"; do
    outfile="{snapshot_dir}/${{page:-index}}.html"
    curl -s -o "$outfile" "{dora_url}/$page" 2>/dev/null
    if [ -s "$outfile" ]; then
        echo "Saved $outfile ($(wc -c < "$outfile") bytes)" >&2
    else
        echo "Failed to fetch {dora_url}/$page" >&2
    fi
done
# Extract asset URLs from HTML (absolute paths like /js/foo.js, /css/bar.css)
grep -ohE '(src|href)="/(js|css|webfonts)/[^"]*"' "{snapshot_dir}"/*.html | \
    sed 's/.*="\\///;s/"$//' | sort -u | \
    while read asset; do
        dir=$(dirname "$asset")
        mkdir -p "{snapshot_dir}/$dir"
        curl -s -o "{snapshot_dir}/$asset" "{dora_url}/$asset" 2>/dev/null
        if [ -s "{snapshot_dir}/$asset" ]; then
            echo "  Asset: $asset ($(wc -c < "{snapshot_dir}/$asset") bytes)" >&2
        fi
    done
echo "Snapshot complete:" >&2
find "{snapshot_dir}" -type f 2>/dev/null | wc -l >&2
du -sh "{snapshot_dir}" >&2
sleep 30
""")
        os.chmod(snapshot_script, 0o755)

        # Assign IP for snapshot host (next available)
        max_ip = max(
            int(info["shadow_ip"].split(".")[-1])
            for info in translated.values()
        )
        snapshot_ip = f"11.0.0.{max_ip + 1}"

        hosts["snapshot"] = {
            "network_node_id": 0,
            "ip_addr": snapshot_ip,
            "processes": [
                {
                    "path": "/bin/bash",
                    "args": snapshot_script,
                    "start_time": "1s",
                    "expected_final_state": "running",
                }
            ],
        }
        print(f"  Snapshot host at {snapshot_ip}, will capture dora at {snapshot_time}s")

    shadow_config = {
        "general": {
            "stop_time": f"{stop_time_s}s",
            "model_unblocked_syscall_latency": True,
            "log_level": "info",
        },
        "network": {
            "graph": {
                "type": "1_gbit_switch",
            }
        },
        "hosts": hosts,
    }

    shadow_yaml_path = os.path.join(WORKDIR, "shadow.yaml")
    with open(shadow_yaml_path, "w") as f:
        yaml.dump(shadow_config, f, default_flow_style=False, sort_keys=False)

    print(f"  Written to {shadow_yaml_path}")
    return shadow_yaml_path


# ---------------------------------------------------------------------------
# Phase 6: Run Shadow
# ---------------------------------------------------------------------------
def phase6_run_shadow(shadow_yaml_path, services):
    print("\n=== Phase 6: Run Shadow ===")

    if not os.path.isfile(SHADOW_BIN):
        print(f"  WARNING: Shadow binary not found at {SHADOW_BIN}")
        print(f"  To run manually:\n    cd {WORKDIR} && {SHADOW_BIN} shadow.yaml")
        return

    # Clean old data directory if present
    shadow_data = os.path.join(WORKDIR, "shadow.data")
    if os.path.exists(shadow_data):
        shutil.rmtree(shadow_data)

    # Clean writable data dirs so genesis initializes fresh, but preserve
    # beacon network-keys so that peer IDs match the --peer flags in shadow.yaml
    data_dir = os.path.join(WORKDIR, "data")
    overlays_dir = os.path.join(WORKDIR, "overlays")
    for d in os.listdir(data_dir) if os.path.isdir(data_dir) else []:
        subdir = os.path.join(data_dir, d)
        if os.path.isdir(subdir):
            shutil.rmtree(subdir)
            os.makedirs(subdir)

    # Restore beacon network-keys from overlays for all CL services
    for svc_name in services:
        if not svc_name.startswith("cl-"):
            continue
        idx = svc_name.split("-")[1]
        cl = _cl_type(svc_name)
        if cl == "prysm":
            src_keys = os.path.join(overlays_dir, svc_name, "data", "prysm", "beacon-data", "network-keys")
            dst_dir = os.path.join(data_dir, f"beacon-{idx}", "beacon-data")
            if os.path.isfile(src_keys):
                os.makedirs(dst_dir, exist_ok=True)
                shutil.copy2(src_keys, os.path.join(dst_dir, "network-keys"))
                print(f"  Restored network-keys for beacon-{idx} (prysm)")
        elif cl == "lighthouse":
            # Lighthouse stores network key in <datadir>/beacon/network/
            src_key_dir = os.path.join(overlays_dir, svc_name, "data", "lighthouse", "beacon-data", "beacon", "network")
            dst_key_dir = os.path.join(data_dir, f"beacon-{idx}", "beacon-data", "beacon", "network")
            if os.path.isdir(src_key_dir):
                os.makedirs(dst_key_dir, exist_ok=True)
                for f in os.listdir(src_key_dir):
                    src_f = os.path.join(src_key_dir, f)
                    if os.path.isfile(src_f):
                        shutil.copy2(src_f, os.path.join(dst_key_dir, f))
                print(f"  Restored network keys for beacon-{idx} (lighthouse)")

    # Restore Lighthouse VC validator keys to writable dirs
    for svc_name in services:
        if not svc_name.startswith("vc-"):
            continue
        vc = _vc_type(svc_name)
        if vc != "lighthouse":
            continue
        slot = _service_slot(svc_name)
        overlay = os.path.join(overlays_dir, svc_name)
        src_keys = os.path.join(overlay, "validator-keys", "keys")
        src_secrets = os.path.join(overlay, "validator-keys", "secrets")
        dst_keys = os.path.join(data_dir, f"lh-vc-{slot}", "keys")
        dst_secrets = os.path.join(data_dir, f"lh-vc-{slot}", "secrets")
        for src, dst in [(src_keys, dst_keys), (src_secrets, dst_secrets)]:
            if os.path.isdir(src):
                if os.path.exists(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
        # Update validator_definitions.yml paths to writable locations
        vd_path = os.path.join(dst_keys, "validator_definitions.yml")
        if os.path.isfile(vd_path):
            with open(vd_path) as vdf:
                vd_content = vdf.read()
            vd_content = vd_content.replace(
                "/validator-keys/keys/", f"{dst_keys}/"
            )
            vd_content = vd_content.replace(
                "/validator-keys/secrets/", f"{dst_secrets}/"
            )
            with open(vd_path, "w") as vdf:
                vdf.write(vd_content)
        print(f"  Restored LH validator keys for {slot}")

    # Re-create writable home directories from overlay /root contents
    for svc_name in services:
        slot = _service_slot(svc_name)
        home_dir = os.path.join(data_dir, f"home-{slot}")
        os.makedirs(home_dir, exist_ok=True)
        overlay_root = os.path.join(overlays_dir, svc_name, "root")
        if os.path.isdir(overlay_root):
            for item in os.listdir(overlay_root):
                src_item = os.path.join(overlay_root, item)
                dst_item = os.path.join(home_dir, item)
                if os.path.isdir(src_item):
                    if not os.path.exists(dst_item):
                        shutil.copytree(src_item, dst_item)
                else:
                    shutil.copy2(src_item, dst_item)
            print(f"  Restored home dir for {slot}")

    # Regenerate dora config (wiped by cleanup above)
    if "dora" in services:
        shadow_ips = _assign_shadow_ips(services)
        dora_data_dir = os.path.join(data_dir, "dora")
        os.makedirs(dora_data_dir, exist_ok=True)
        dora_config = _generate_dora_config(services, shadow_ips, dora_data_dir)
        dora_config_path = os.path.join(dora_data_dir, "dora-config.yaml")
        with open(dora_config_path, "w") as f:
            yaml.dump(dora_config, f, default_flow_style=False, sort_keys=False)
        print(f"  Regenerated dora config")

    print("  Cleaned writable data dirs for fresh genesis")

    log_file = os.path.join(WORKDIR, "shadow-run.log")
    print(f"  Running: {SHADOW_BIN} shadow.yaml")
    print(f"  Working directory: {WORKDIR}")
    print(f"  Shadow log: {log_file}")
    print(f"  Host logs: {WORKDIR}/shadow.data/hosts/*/")
    run(f"cd {WORKDIR} && {SHADOW_BIN} shadow.yaml 2>&1 | tee shadow-run.log",
        capture=False, check=False)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Export Kurtosis Ethereum devnet to Shadow simulation"
    )
    parser.add_argument(
        "--skip-kurtosis",
        action="store_true",
        help="Skip Phase 1 (assume enclave already running)",
    )
    parser.add_argument(
        "--skip-run",
        action="store_true",
        help="Skip Phase 6 (don't run Shadow, just generate config)",
    )
    parser.add_argument(
        "--skip-extract",
        action="store_true",
        help="Skip Phase 3 (reuse existing overlays)",
    )
    args = parser.parse_args()

    os.makedirs(WORKDIR, exist_ok=True)

    if not args.skip_kurtosis:
        phase1_launch_kurtosis()

    services, enodes, peer_ids = phase2_inspect_enclave()
    print(f"\n  Discovered {len(services)} services, {len(enodes)} enodes, {len(peer_ids)} peer IDs")

    # Dynamically assign Shadow IPs based on discovered services
    shadow_ips = _assign_shadow_ips(services)
    print(f"  Shadow IPs: {shadow_ips}")

    if not args.skip_extract:
        phase3_extract(services)

    phase3b_update_shadow_start_time(services)

    translated = phase4_translate(services, enodes, peer_ids, shadow_ips)
    shadow_yaml_path = phase5_generate_shadow_yaml(translated, services)

    # Summary
    print("\n=== Summary ===")
    print(f"  Workdir:     {WORKDIR}")
    print(f"  Shadow YAML: {shadow_yaml_path}")
    print(f"  Overlays:    {WORKDIR}/overlays/")
    print(f"  Data dirs:   {WORKDIR}/data/")

    if not args.skip_run:
        phase6_run_shadow(shadow_yaml_path, services)
    else:
        print(f"\n  To run Shadow manually:")
        print(f"    cd {WORKDIR} && {SHADOW_BIN} shadow.yaml")


if __name__ == "__main__":
    main()
