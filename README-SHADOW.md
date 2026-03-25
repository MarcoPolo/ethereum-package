# Running Ethereum Devnets in Shadow

`kurtosis_to_shadow.py` exports a [Kurtosis](https://github.com/kurtosis-tech/kurtosis) Ethereum devnet into a deterministic [Shadow](https://shadow.github.io/docs/guide/) network simulation. It automates the full pipeline from launching a multi-client devnet to running it inside Shadow with faithful network emulation.

## Prerequisites

- **Python 3** with `pyyaml`
- **Kurtosis CLI** and **Docker**
- **Shadow** fork with `overlay_dir` support built at `~/shadow-overlay-dir`
- **Go** and **cmake** (for rebuilding geth with dynamic linking and patching Shadow timestamps)
- Standard tools: `curl`, `tar`, `jq`, `grep`

## Quick Start

```bash
# Full run: launch Kurtosis, extract, translate, simulate
python3 kurtosis_to_shadow.py

# Skip Kurtosis launch (reuse existing enclave)
python3 kurtosis_to_shadow.py --skip-kurtosis

# Skip filesystem extraction (reuse existing overlays)
python3 kurtosis_to_shadow.py --skip-extract

# Generate config only, don't run Shadow
python3 kurtosis_to_shadow.py --skip-run
```

## Pipeline Phases

### Phase 1: Launch Kurtosis

Starts a Kurtosis enclave (`shadow-devnet`) with a hardcoded config:

- 2x Geth + Prysm nodes
- 1x Geth + Lighthouse node
- Dora block explorer

### Phase 2: Inspect Enclave

Discovers all running containers via Docker labels and queries runtime data:

- **Geth**: JSON-RPC on port 8545 for enode URLs
- **Prysm**: HTTP API on port 3500 for libp2p peer IDs
- **Lighthouse**: HTTP API on port 4000 for libp2p peer IDs

### Phase 3: Extract Container Filesystems

Exports each container's rootfs into `shadow-workdir/overlays/` for use as Shadow's `overlay_dir` (read-only filesystem layer). Also:

- Creates per-service writable data and home directories
- Copies Lighthouse VC validator keys to writable locations
- Rebuilds statically-linked geth with `CGO_ENABLED=1` (Shadow requires dynamic linking for LD_PRELOAD shim injection)
- Extracts `MIN_GENESIS_TIME` from configs and patches Shadow's time constants to align with genesis

### Phase 4: Translate Commands

Rewrites container commands for Shadow's network environment:

- Replaces DNS service names with Shadow IPs (11.0.0.x) using word-boundary-aware regex
- Remaps datadirs to writable paths
- Configures static TCP peering (bootstrap/discovery disabled)
- Points all validators at the first beacon node (ensures gossipsub mesh formation with few peers)
- Generates Dora config with Shadow-local endpoints
- Resolves binary paths and wraps static ELFs in bash scripts

### Phase 5: Generate shadow.yaml

Produces the Shadow configuration with:

- Staggered start times: EL at 1s, CL at 5s, VC at 10s, Dora at 15s
- 1 Gbps switch network topology
- 1950s simulation time
- A snapshot host that captures Dora HTML + static assets at t=1920s

### Phase 6: Run Shadow

Cleans writable state (preserving beacon network-keys for peer ID stability), regenerates ephemeral configs, and executes Shadow.

## Output Structure

```
shadow-workdir/
├── shadow.yaml                 # Shadow configuration
├── shadow-run.log              # Execution log
├── overlays/                   # Read-only container filesystems
│   ├── el-1-geth-prysm/
│   ├── cl-1-prysm-geth/
│   ├── vc-1-geth-prysm/
│   └── dora/
├── data/                       # Writable per-service state
│   ├── geth-{n}/               # Execution data + static-nodes.json
│   ├── beacon-{n}/             # Beacon chain data + network-keys
│   ├── home-{slot}/            # Writable HOME dirs
│   ├── lh-vc-{slot}/           # Lighthouse validator keys
│   └── dora/                   # Dora DB + config
├── dora-snapshot/              # Captured explorer site
│   ├── index.html
│   ├── validators.html
│   ├── slots.html
│   ├── epochs.html
│   ├── css/
│   ├── js/
│   └── webfonts/
└── shadow.data/                # Shadow output (per-host stdout/stderr)
    └── hosts/
```

## Supported Clients

| Layer | Client | Notes |
|-------|--------|-------|
| Execution | Geth | Rebuilt with `CGO_ENABLED=1` for dynamic linking |
| Consensus | Prysm | TCP peering on port 13000 |
| Consensus | Lighthouse | TCP peering on port 9000, QUIC disabled |
| Validator | Prysm | gRPC to beacon on port 4000 |
| Validator | Lighthouse | HTTP to beacon (port 3500 for Prysm, 4000 for Lighthouse) |
| Explorer | Dora | Connects to all CL/EL endpoints |

## Shadow Limitations

These are the key constraints when running Ethereum clients in Shadow:

| Limitation | Impact | Workaround |
|------------|--------|------------|
| **No QUIC** | `ENOPROTOOPT` on listen, DF bit `setsockopt` failures on dial | TCP-only peering, `--disable-quic` for Lighthouse |
| **No Unix sockets** | Geth IPC fails | `--ipcdisable` |
| **No inotify** | `ENOSYS` returned | Clients log warnings but continue |
| **overlay_dir is read-only** | Writes to overlay paths fail | Remap datadirs/HOME to writable `data/` paths |
| **Static ELFs** | LD_PRELOAD shim can't inject into static binaries | Rebuild with dynamic linking or wrap in bash |
| **wget broken** | "Malformed status line" errors | Use curl instead |
| **No `fchdir` in subprocesses** | `find` fails to restore working directory | Non-fatal, works despite warning |

## Typical Results

A successful run produces:

- ~160 slots over 1950s of simulated time
- Finalized epoch 2 with 100% vote participation
- All 3 beacon nodes synced (2 peers each via TCP)
- Dora explorer snapshot with full HTML + JS/CSS/webfonts (~1.5MB)
- Deterministic execution in ~9 minutes wall-clock time
