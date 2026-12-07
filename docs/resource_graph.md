# Jarvis-CD Resource Graph

The Resource Graph is a comprehensive system for discovering, analyzing, and querying storage resources across compute clusters. It collects detailed information about storage devices, filesystems, and performance characteristics from all nodes in the cluster.

## Table of Contents

1. [Overview](#overview)
2. [Building the Resource Graph](#building-the-resource-graph)
3. [Querying Storage Devices](#querying-storage-devices)
4. [Resource Graph CLI Commands](#resource-graph-cli-commands)
5. [Programmatic API](#programmatic-api)
6. [Storage Device Information](#storage-device-information)
7. [Performance Benchmarking](#performance-benchmarking)
8. [Common Use Cases](#common-use-cases)
9. [File Formats](#file-formats)

## Overview

The Resource Graph provides:

- **Automatic Discovery**: Identifies all accessible storage devices across cluster nodes
- **Performance Metrics**: Benchmarks storage performance (4K random write, 1M sequential write)
- **Common Storage Analysis**: Finds storage mount points available across multiple nodes (or all mounts for single-node clusters)
- **Device Classification**: Categorizes storage by type (SSD, HDD, etc.) and filesystem
- **Programmatic Access**: Query storage resources from packages and applications
- **Persistent Storage**: Save and load resource graphs for reuse
- **Network Selection**: A `net` section from which every MPI launch picks its data and control networks (see [Resource graph network](resource-graph-network.md))

### Site-level graph (`JARVIS_RESOURCE_GRAPH`)

Set `JARVIS_RESOURCE_GRAPH=<path>` to name a graph the site publishes, shared
by every JARVIS root on the site (including the per-job roots a relay
creates). It is then **the** graph: JARVIS reads that one file and nothing
else, with no overlay and no merge. It may live in a shared admin location
the person can't or shouldn't write to, so JARVIS never writes the file or
anything in its directory on its own (no lock, temporary or state files).
Only `jarvis rg confirm` writes it, one section at a time, when the person
asks (see [Proposals and confirm](#proposals-and-confirm)).

There is one graph per site:

| Setting | The graph JARVIS reads |
|---------|------------------------|
| `JARVIS_RESOURCE_GRAPH=<path>` | `<path>`; or the person's site copy (`<site home>/site-graph-copy.yaml`) when it exists and its origin record names this same `<path>` |
| no site graph | `<site home>/resource_graph.yaml`, which JARVIS writes directly (`rg build`, net collections, placement answers) |

JARVIS keeps its own per-site state in the **site home**:

| Setting | Site home |
|---------|-----------|
| `JARVIS_SITE_HOME=<dir>` | `<dir>`, with or without a site graph. It must not be the site graph's directory; JARVIS refuses that. Without a site graph, `<dir>/resource_graph.yaml` is the graph, shared by every root that sets the same `<dir>`; `jarvis init` never creates or resets it. |
| site graph named, `JARVIS_SITE_HOME` unset | `~/.ppi-jarvis/site`, shared by every JARVIS root of this person |
| neither | the JARVIS root (`JARVIS_ROOT`, default `~/.ppi-jarvis`), as before. |

The site home holds the graph proposals (`graph-proposals.yaml`), the site
copy and its origin record (`site-graph-copy.yaml`, `site-graph-copy.json`),
JARVIS's [skills](site-skills.md) (`skills/`), the confirmed
[site-fact answers](site-facts.md) (`site-facts/`), the Miniforge it installs
(`miniforge3/`) and the Spacks it chains to a read-only site Spack
(`spacks/`). Without a site graph it also holds the graph itself.

A `resource_graph.yaml` that an earlier release wrote into the site home
beside a site graph is no longer read. JARVIS never changes or deletes it;
`jarvis rg proposals` and `jarvis sched info` name it under `unused` with
its sections, so a person can confirm what they still want into the graph.

`jarvis rg path` prints the one graph file and `jarvis rg show` prints it.
A graph file that exists but can't be parsed is reported with its parse
error.

The site may also publish, beside its graph and read-only:

- `skills/` (same layout as JARVIS's own), listed with `source: site`;
- `site-facts/answers.yaml`, confirmed answers tagged `published_in`;
- `spack/`, a site Spack, which a `spack_missing` question offers as a
  candidate (see [Missing Spack](pipeline_tests.md#missing-spack-spack_missing)).

A skill or answer JARVIS has with the same name wins. Removing a published
skill or forgetting a published fact is refused (`skill_published`,
`site_fact_published`): change it where the site publishes it.

Migration from 1.9.15: earlier releases wrote JARVIS's state into the site
graph and beside it (`skills/`, `site-facts/`, `miniforge3/`, `spacks/`).
JARVIS now reads only what the site publishes there (the graph, `skills/`,
`site-facts/answers.yaml`, `spack/`) and no longer uses the Miniforge or
chained Spacks it left in that directory. A conda or chained-Spack install
asks again and installs into the site home.

The graph may also carry an `install_placement` section: the person's
confirmed answers to where Spack checks and builds run at this site, per
phase, with `basis`, `answered_by` and `answered_at`. Without a site graph
JARVIS writes it into the graph when the person answers, and recommends it
(it never applies it unasked) to any home that reads this graph. With a
site graph JARVIS writes nothing there: the answer stays in the decisions
file, and answers the site graph holds are read, marked `site_graph: true`.
`forget-decisions` drops only answers JARVIS wrote and reports the site
graph's answers it keeps under `site_graph_kept`. `rg build`, `rg load` and
`rg net set|clear` keep the section. See
[scheduler.md ? Install placement](scheduler.md#install-placement-where-checks-and-builds-run).

### Proposals and confirm

With a site graph, what JARVIS collects never goes into the graph by
itself. When a collection finds a gap (a top-level section that is
missing, in the legacy form, missing some hosts, or different from what
was collected) the collected value becomes a **proposal** in
`<site home>/graph-proposals.yaml` (mode 0600). Proposals come from:

| Source | When |
|--------|------|
| `collector` | a multi-node launch collected the net because the graph's `net` is missing, in the legacy list form or missing hosts; `jarvis rg build` (`net`) |
| `sysfs` | `jarvis rg build` read each node's CPU topology (`cpu`) |
| `scheduler_config` | `jarvis sched info` found no CPU shape in the graph and read the scheduler's partitions instead (`cpu`; also without a site graph) |
| `rg_build`, `rg_load`, `net_set` | `jarvis rg build`, `rg load` or `rg net set|clear` produced any other section that differs from the graph |

Proposals are never read as graph data, so until a person confirms a
missing or legacy `net`, each multi-node launch collects it again.

```bash
# What is proposed, and which graph it is for
jarvis rg proposals
jarvis rg proposals +json

# Write one proposed section into the graph
jarvis rg confirm net
jarvis rg confirm cpu --source sysfs +json
```

`jarvis rg proposals +json` prints
`{"schema_version": "jarvis.graph-proposals.v1", "graph_status", "sections"}`.
`graph_status` (`jarvis.graph-status.v1`) has `graph` (the file read),
`origin` (`site`, `site_copy` or `jarvis`), `site_graph`, `copy`
(`copy_of`, `copied_at`, `source_changed`, or null), `unused` (`path`,
`sections`, `why`) and `proposals` (the proposals file). Each section has
`why` (`missing`, `legacy_form`, `missing_hosts` or `differs`), `reasons`,
`alternatives` (per source: `value`, `proposed_at`, `detail`) and `agree`
(for `cpu`, whether the alternatives agree on
`smallest.threads_per_core`, `smallest.physical_cores` and
`heterogeneous`; for other sections, whether they are equal). A section the
graph already holds with nothing new is left out.

`jarvis rg confirm SECTION` writes that one section and keeps every other
byte of the file (comments, order, other sections) and its mode and owner:
it replaces the section's top-level block, or appends it, and checks that
the result parses to the old graph with only that section changed;
otherwise it refuses and writes nothing. It also refuses a file with more
than one YAML document or whose top level is not a mapping. A JSON graph
is rewritten with two-space indentation. When the alternatives disagree it
refuses with `graph_proposal_conflict` and lists them; name one with
`--source`. The written section carries its provenance in a `confirmed`
key (`source`, `proposed_at`, `confirmed_at`, `detail`); a list section
gets a top-level `<section>_confirmed` key instead. It prints
`{"schema_version": "jarvis.graph-confirm.v1", "section", "source",
"graph", "written", "mode", "proposals"}`, where `written` is `replaced`
(a new file renamed over the old one), `in_place` (only the file is
writable) or `site_copy`.

When the person can't write the cluster's file, confirm writes the
**site copy** instead: `<site home>/site-graph-copy.yaml`, the cluster
file's exact bytes with the section spliced in and the cluster file's
mode, plus the origin record `<site home>/site-graph-copy.json`
(`schema_version: jarvis.site-graph-copy.v1`, `copy_of`, `copied_at`,
`source_sha256`, `confirmed`). From then on the copy is the graph, as long
as `JARVIS_RESOURCE_GRAPH` names the file it copies; later confirms splice
into the copy. `graph_status.copy.source_changed` says when the cluster's
file has changed since the copy was made.

### Node facts

A `node_facts` section records what was measured about single nodes: a
clock, that a node is slow or unhealthy, anything else. Keys are open
dotted names (`cpu.clock_ghz`, `health`); the value is any JSON value, and
`null` records an explicit unknown. A node or key that is not listed is
unknown. Each fact carries its provenance: `measured` (`by`, `method`,
`at`, and the `evidence` verbatim), `recorded` (`by`, `at`, `reason`) and,
when it replaced one, the `previous` fact.

```yaml
node_facts:
  schema_version: jarvis.resource-graph.node-facts.v1
  nodes:
    node-07:
      cpu.clock_ghz:
        value: 0.8
        measured: {by: agent, method: "cat /proc/cpuinfo", at: ..., evidence: "cpu MHz : 800.000"}
        recorded: {by: person, at: ..., reason: "slower pilot rank"}
```

A fact is the person's record, never a collected one, so it is never
proposed, and `rg build`, `rg load` and `rg net set|clear` keep it. It is
written through the same path as `jarvis rg confirm`: every other byte is
kept, and when the person can't write the cluster's file it goes into the
site copy. JARVIS never acts on a fact itself; reading it and choosing a
placement (for example a Slurm exclude) stays the caller's.

```bash
jarvis rg nodefacts show [NODE] [+json]
jarvis rg nodefacts set NODE KEY VALUE evidence=... method=... measured_by=... \
    [measured_at=...] [recorded_by=...] [reason=...] [+json]
jarvis rg nodefacts clear NODE KEY [recorded_by=...] [reason=...] [+json]
```

`show +json` prints `{"schema_version": "jarvis.node-facts.v1", "graph",
"origin", "nodes", "count", "unknown"}`. `set` and `clear` print
`jarvis.node-fact-record.v1` (`action`, `node`, `key`, `fact` or
`dropped`, `graph`, `written`). A missing value, evidence, method or
`measured_by` is refused with `node_fact_invalid`; clearing a fact that is
not there is refused with `node_fact_missing`.

### Key Components

- **ResourceGraphManager**: Coordinates resource collection across the cluster
- **ResourceGraph**: Manages storage resource data and provides query methods
- **CLI Commands**: User-friendly commands for building and querying the resource graph

## Building the Resource Graph

### Prerequisites

1. **Set Hostfile**: Configure the cluster nodes to scan
2. **Network Access**: Ensure SSH connectivity to all nodes
3. **Storage Access**: Verify user permissions on target storage devices

### Basic Usage

```bash
# Set the hostfile first
jarvis hostfile set /path/to/hostfile

# Build resource graph with performance benchmarking
jarvis rg build

# Build without benchmarking (faster)
jarvis rg build +no_benchmark

# Build with custom benchmark duration
jarvis rg build duration=60
```

### Hostfile Format

```
node1.cluster.local
node2.cluster.local  
node3.cluster.local
192.168.1.100
localhost
```

### Collection Process

1. **Parallel Collection**: Resource data is collected from all nodes simultaneously. Each node runs `<python> -m jarvis_cd.core.rg_collector`, where `<python>` is the absolute interpreter of the running JARVIS, so the collector doesn't have to be on `PATH` (see [How the collector runs on each node](resource-graph-network.md#how-the-collector-runs-on-each-node))
2. **Storage Discovery**: Identifies mounted filesystems accessible to the current user
3. **Device Analysis**: Determines device type, model, and capacity
4. **Performance Benchmarking**: Measures I/O performance (optional)
5. **Common Storage Analysis**: Identifies shared mount points across nodes
6. **Persistent Storage**: Saves results into the graph (`~/.ppi-jarvis/resource_graph.yaml` or the site home's); when `JARVIS_RESOURCE_GRAPH` names a site graph, the sections that differ from it become proposals instead, which `jarvis rg confirm` writes (see [Proposals and confirm](#proposals-and-confirm)). If any node returns no data, nothing is saved and the build fails with a typed issue (`resource_graph_collect_failed` or `resource_graph_collect_partial`, see [Collection failures](resource-graph-network.md#collection-failures))

## Querying Storage Devices

### Get All Storage Devices

```python
from jarvis_cd.core.resource_graph import ResourceGraphManager
from jarvis_cd.core.config import JarvisConfig

# Initialize (automatically loads resource graph if it exists)
jarvis_config = JarvisConfig()
rg_manager = ResourceGraphManager(jarvis_config)

# Or explicitly load resource graph from a specific file
rg_manager.load('/path/to/resource_graph.yaml')

# Get all nodes
nodes = rg_manager.resource_graph.get_all_nodes()
print(f"Cluster nodes: {nodes}")

# Get storage for specific node
storage_devices = rg_manager.resource_graph.get_node_storage('node1')
for device in storage_devices:
    print(f"{device['mount']}: {device['avail']} ({device['dev_type']})")
```

### Filter by Device Type

```python
# Get only SSD devices across all nodes
ssd_devices = rg_manager.resource_graph.filter_by_type('ssd')
for hostname, devices in ssd_devices.items():
    print(f"\n{hostname} SSDs:")
    for device in devices:
        print(f"  {device['mount']}: {device['avail']}")

# Get HDD devices
hdd_devices = rg_manager.resource_graph.filter_by_type('hdd')
```

### Get Common Storage

```python
# Find storage mount points available on multiple nodes
# Note: For single-node clusters, all mount points are considered "common"
common_storage = rg_manager.resource_graph.get_common_storage()
for mount_point, devices in common_storage.items():
    print(f"\nMount {mount_point} available on {len(devices)} nodes:")
    for device in devices:
        print(f"  {device['hostname']}: {device['avail']}")
```

### Filter by Mount Pattern

```python
# Find all /tmp or temporary storage
tmp_storage = rg_manager.resource_graph.filter_by_mount_pattern('/tmp')

# Find home directories  
home_storage = rg_manager.resource_graph.filter_by_mount_pattern('/home')

# Find specific mount points
scratch_storage = rg_manager.resource_graph.filter_by_mount_pattern('/scratch')
```

## Resource Graph CLI Commands

### Build Commands

```bash
# Build complete resource graph
jarvis rg build

# Build without performance benchmarking  
jarvis rg build +no_benchmark

# Build with custom benchmark duration
jarvis rg build duration=30

# Collect only the network section (keeps the stored storage view);
# run it on compute nodes, see resource-graph-network.md
jarvis rg build +net_only
```

The `jarvis rg net show|set|clear` menu manages the network selection and a
person's override. See [Resource graph network](resource-graph-network.md).

### Query Commands

```bash
# Show resource graph summary
jarvis rg show

# List all nodes in resource graph
jarvis rg nodes

# Show detailed information for specific node
jarvis rg node hostname1

# Filter storage devices by type
jarvis rg filter ssd
jarvis rg filter hdd
jarvis rg filter nvme

# Show resource graph file path (output only the path)
jarvis rg path
```

### Management Commands

```bash
# Load resource graph from custom file
jarvis rg load /path/to/custom_resource_graph.yaml

# List profiles shipped by the active JARVIS builtin repository
jarvis rg builtins

# Activate an exact shipped profile through JARVIS-owned resolution
jarvis rg load-builtin ares

# Emit one bounded JSON result for orchestration clients. An unavailable exact
# profile is an expected result; corrupt/unreadable profiles remain hard errors.
jarvis rg load-builtin ares +json

# Show path to current resource graph file (prints only the path)
jarvis rg path

# Use in shell command substitution
cd $(dirname $(jarvis rg path))  # Navigate to resource graph directory
ls -la $(jarvis rg path)         # List resource graph file details

# Resource graph is automatically saved to ~/.ppi-jarvis/resource_graph.yaml
# after building
```

## Programmatic API

### ResourceGraph Class

```python
from jarvis_cd.util.resource_graph import ResourceGraph

# Create and populate resource graph
rg = ResourceGraph()

# Add node data (typically done during collection)
node_data = {
    'fs': [
        {
            'device': '/dev/sda1',
            'mount': '/home',
            'fs_type': 'ext4', 
            'avail': '100GB',
            'dev_type': 'ssd',
            'model': 'Samsung SSD 970',
            '4k_randwrite_bw': '50MB/s',
            '1m_seqwrite_bw': '500MB/s'
        }
    ]
}
rg.add_node_data('node1', node_data)
```

### Query Methods

```python
# Get all nodes
nodes = rg.get_all_nodes()

# Get storage for specific node
devices = rg.get_node_storage('node1')

# Get summary statistics
summary = rg.get_storage_summary()
print(f"Total devices: {summary['total_devices']}")
print(f"Device types: {summary['device_types']}")

# Filter by type
ssd_devices = rg.filter_by_type('ssd')
hdd_devices = rg.filter_by_type('hdd')

# Filter by mount pattern
tmp_mounts = rg.filter_by_mount_pattern('/tmp')

# Get common storage across nodes
common = rg.get_common_storage()
```

### Device Dictionary Structure

Storage devices are represented as dictionaries with the following fields:

```python
device = devices[0]  # Get first device (dict)

# Basic properties
print(f"Device: {device['device']}")           # /dev/sda1
print(f"Mount: {device['mount']}")             # /home
print(f"Type: {device['dev_type']}")           # ssd
print(f"Filesystem: {device['fs_type']}")      # ext4
print(f"Available: {device['avail']}")         # 100GB
print(f"Hostname: {device['hostname']}")       # node1

# Optional properties (use .get() with defaults)
print(f"Model: {device.get('model', 'unknown')}")        # Samsung SSD 970
print(f"Shared: {device.get('shared', False)}")          # True if on multiple nodes

# Performance metrics (optional, present if benchmarking was performed)
print(f"4K Random Write: {device.get('4k_randwrite_bw', 'unknown')}")  # 50MB/s
print(f"1M Sequential: {device.get('1m_seqwrite_bw', 'unknown')}")     # 500MB/s

# System properties (optional)
print(f"UUID: {device.get('uuid', 'unknown')}")               # Filesystem UUID
print(f"Parent: {device.get('parent', 'unknown')}")           # Parent device
print(f"Needs Root: {device.get('needs_root', False)}")       # Requires root access
```

## Storage Device Information

### Device Detection

The resource graph automatically detects:

- **Physical Devices**: `/dev/sda`, `/dev/nvme0n1`, etc.
- **Mount Points**: `/`, `/home`, `/tmp`, `/scratch`, etc.
- **Filesystem Types**: `ext4`, `xfs`, `btrfs`, `tmpfs`, etc.
- **Device Types**: `ssd`, `hdd`, `nvme`, `unknown`
- **Access Permissions**: Whether current user can write to the mount

### Device Classification

Storage devices are classified by type:

- **`ssd`**: Solid State Drives
- **`hdd`**: Hard Disk Drives  
- **`nvme`**: NVMe devices
- **`unknown`**: Unidentified device types

### Capacity Information

Available space is reported in human-readable format:
- `1.2TB` - Terabytes
- `500GB` - Gigabytes
- `10MB` - Megabytes

## Performance Benchmarking

### Benchmark Types

The resource graph can measure storage performance using:

1. **4K Random Write**: Small random I/O performance
2. **1M Sequential Write**: Large sequential I/O performance

### Benchmark Configuration

```bash
# Enable benchmarking (default)
jarvis rg build

# Disable benchmarking for faster collection
jarvis rg build +no_benchmark

# Custom benchmark duration (default: 25 seconds)
jarvis rg build duration=60
```

### Performance Metrics

```python
# Access performance data
for device in devices:
    if device.get('4k_randwrite_bw', 'unknown') != 'unknown':
        print(f"4K Random Write: {device['4k_randwrite_bw']}")
    if device.get('1m_seqwrite_bw', 'unknown') != 'unknown':
        print(f"1M Sequential: {device['1m_seqwrite_bw']}")
```

### Performance Considerations

- **Benchmarking Time**: Longer durations provide more accurate results
- **I/O Impact**: Benchmarks perform actual write operations
- **Permissions**: Some benchmarks may require specific mount point access
- **Concurrent Access**: Multiple nodes benchmark simultaneously

## Common Use Cases

### 1. Find High-Performance Storage

```python
# Find SSDs with good performance across the cluster
ssd_devices = rg.filter_by_type('ssd')
high_perf_storage = {}

for hostname, devices in ssd_devices.items():
    good_devices = []
    for device in devices:
        # Parse bandwidth (simplified)
        seq_bw = device.get('1m_seqwrite_bw', '')
        if seq_bw and 'GB/s' in seq_bw:
            good_devices.append(device)
    if good_devices:
        high_perf_storage[hostname] = good_devices

print(f"High-performance storage found on {len(high_perf_storage)} nodes")
```

### 2. Find Common Scratch Space

```python
# Get scratch directories available on all nodes
common_storage = rg.get_common_storage()
scratch_spaces = {mount: devices for mount, devices in common_storage.items() 
                  if '/scratch' in mount or '/tmp' in mount}

print("Available scratch spaces:")
for mount, devices in scratch_spaces.items():
    print(f"  {mount}: available on {len(devices)} nodes")
```

### 3. Package Storage Selection

```python
# In a package's _configure method
class MyApp(Application):
    def _configure(self, **kwargs):
        # Configuration automatically updated

        # Get resource graph (automatically loaded on init)
        from jarvis_cd.core.resource_graph import ResourceGraphManager
        rg_manager = ResourceGraphManager(self.jarvis.jarvis_config)

        # Find fast storage for output
        ssd_storage = rg_manager.resource_graph.filter_by_type('ssd')
        if ssd_storage:
            # Use first available SSD
            hostname, devices = next(iter(ssd_storage.items()))
            output_dir = devices[0]['mount'] + '/my_app_output'
            self.setenv('OUTPUT_DIR', output_dir)
            print(f"Using fast storage: {output_dir}")
```

### 4. Storage Capacity Planning

```python
# Calculate total available storage by type
summary = rg.get_storage_summary()
print(f"Cluster storage summary:")
print(f"  Total devices: {summary['total_devices']}")
print(f"  Device types: {summary['device_types']}")

# Find nodes with large storage
large_storage_nodes = {}
for hostname in rg.get_all_nodes():
    devices = rg.get_node_storage(hostname)
    for device in devices:
        # Parse capacity (simplified - actual parsing would be more robust)
        if 'TB' in device['avail']:
            if hostname not in large_storage_nodes:
                large_storage_nodes[hostname] = []
            large_storage_nodes[hostname].append(device)

print(f"Nodes with large storage: {list(large_storage_nodes.keys())}")
```

### 5. Validate Storage Access

```python
# Check that required storage is available
required_mounts = ['/scratch', '/tmp', '/home']
available_mounts = set()

for hostname in rg.get_all_nodes():
    devices = rg.get_node_storage(hostname)
    node_mounts = {device['mount'] for device in devices}
    available_mounts.update(node_mounts)

missing_mounts = set(required_mounts) - available_mounts
if missing_mounts:
    print(f"Warning: Missing required storage: {missing_mounts}")
else:
    print("All required storage mounts available")
```

## File Formats

### YAML Format (Default)

```yaml
nodes:
  node1:
    - device: /dev/sda1
      mount: /home
      fs_type: ext4
      avail: 100GB
      dev_type: ssd
      model: Samsung SSD 970
      shared: true
      4k_randwrite_bw: 50MB/s
      1m_seqwrite_bw: 500MB/s
      
common_mounts:
  /home:
    - device: /dev/sda1
      mount: /home
      # ... device details
      
summary:
  total_nodes: 3
  total_devices: 12
  common_mount_points: 2
  device_types:
    ssd: 8
    hdd: 4
  filesystem_types:
    ext4: 10
    xfs: 2
```

### JSON Format

```python
# Save as JSON
rg.save_to_file(Path('resource_graph.json'), format='json')

# Load JSON
rg.load_from_file(Path('resource_graph.json'))
```

### Loading Custom Resource Graphs

```bash
# Load from custom location
jarvis rg load /shared/cluster_storage.yaml

# Default location (automatically loaded)
# ~/.ppi-jarvis/resource_graph.yaml
```

### Shell Integration

The `jarvis rg path` command outputs only the file path, making it perfect for shell command substitution:

```bash
# Navigate to the resource graph directory
cd $(dirname $(jarvis rg path))

# Edit the resource graph file
vim $(jarvis rg path)

# Copy resource graph to another location
cp $(jarvis rg path) /backup/

# Check file details
ls -la $(jarvis rg path)

# View resource graph contents
cat $(jarvis rg path)

# Backup resource graph with timestamp
cp $(jarvis rg path) $(jarvis rg path).backup.$(date +%Y%m%d)
```

**Error Handling**: If no resource graph exists, the command will exit with status code 1 and print error messages to stderr, ensuring command substitution fails gracefully.

### Integration with Packages

```python
# Access resource graph in package code
class StorageAwareApp(Application):
    def _configure(self, **kwargs):
        # Configuration automatically updated

        # Get resource graph (automatically loaded on init if it exists)
        rg_manager = ResourceGraphManager(self.jarvis.jarvis_config)
        if not rg_manager.resource_graph.get_all_nodes():
            print("No resource graph found. Run 'jarvis rg build' first.")
            return

        # Find optimal storage for this application
        storage_choice = self._select_storage(rg_manager.resource_graph)
        self.setenv('APP_STORAGE_PATH', storage_choice)

    def _select_storage(self, rg):
        """Select optimal storage based on requirements"""
        # Example: prefer SSDs for output
        ssd_storage = rg.filter_by_type('ssd')
        if ssd_storage:
            hostname, devices = next(iter(ssd_storage.items()))
            return devices[0]['mount'] + '/app_output'

        # Fallback to any available storage
        all_nodes = rg.get_all_nodes()
        if all_nodes:
            devices = rg.get_node_storage(all_nodes[0])
            if devices:
                return devices[0]['mount'] + '/app_output'

        return '/tmp/app_output'  # Final fallback
```

The Resource Graph provides a powerful foundation for storage-aware application deployment and performance optimization across heterogeneous clusters.
