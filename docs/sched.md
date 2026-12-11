# Site scheduler facts (`jarvis sched`)

The `sched` menu reports what a site offers before anything is submitted:
the scheduler's partitions and their limits, the MPIs an install would
choose from, the network from the site resource graph, and the site skills.
A caller such as relay reads it instead of running `sinfo`, `scontrol` and
`spack find` itself.

| Command | Purpose |
|---------|---------|
| `jarvis sched info [--provider P] [+no_mpi] [+scheduler_only] [+json]` | One `jarvis.sched-info.v1` document |

## `jarvis sched info`

```bash
jarvis sched info +json
jarvis sched info +scheduler_only +json
jarvis sched info --provider slurm +no_mpi +json
```

| Option | Meaning |
|--------|---------|
| `--provider` | The scheduler provider. The default is the first client found on `PATH`: `sbatch` (slurm), `qsub` (pbs), `bsub` (lsf), `flux` (flux) |
| `+no_mpi` | Skip the MPI discovery (`spack find`) |
| `+scheduler_only` | Return only reach (`host`, `observed_at`, `in_allocation`), scheduler (`provider`, `providers_supported`, `providers_queues_readable`, `account`), `partitions`, and `issues` — without any Spack, module-system, resource-graph, or site-skill work. Works the same way for every supported scheduler (`slurm`, `pbs`, `lsf`, `flux`, `cobalt`, `local`). |
| `+json` | Print the document as one JSON line |

It runs only light, short reads, so it is safe on a login node: on Slurm
`sinfo` and `scontrol show partition -o`; on PBS `qstat -Qf`, `qstat -Bf` and
`pbsnodes -a` (`-F json` first); on LSF `bqueues -l`, `bparams`, `bhosts -w`,
`lshosts -w` and `lshosts -gpu -w`; on Flux `flux queue list`,
`flux resource list` and `flux resource R`. Full `sched info` also reads
Spack MPI candidates and installed specs, caching them in
`<site home>/spack-facts-cache.json` keyed on a SHA-256 fingerprint of the
Spack checkout pin, active config scopes, Spack environment variables, and
`.spack-db/index_verifier` + `index.json` (including upstreams) so repeat
calls avoid Spack's cold start while any DB, config, or pin change
invalidates the cache automatically (unverifiable configs bypass the cache
and run Spack live). It also reads the module system's
record (Lmod's spider record, else Environment Modules' `module -t avail`),
plus file reads of the resource graph and the
site skills. It never submits, concretizes or builds. A missing piece
becomes an entry in `issues`, never a failure, and the command exits `0`.

When the environment names no Spack (`JARVIS_SPACK_ROOT`, `SPACK_ROOT`,
`spack` on `PATH`), `sched info` replays the site's recorded `spack` answer
from `JARVIS_SPACK_DECISIONS`, as an install does, and uses that root for
the whole document. So `spack_missing` is raised only when an install would
raise it too.

### The document

| Field | Meaning |
|-------|---------|
| `schema_version` | `jarvis.sched-info.v1` |
| `provider` | the provider used, or `null` when none was found |
| `providers_supported` | the PSI/J executors JARVIS can submit to (`cobalt`, `flux`, `local`, `lsf`, `pbs`, `slurm`) |
| `providers_queues_readable` | the providers whose queues and limits `sched info` reads (`flux`, `lsf`, `pbs`, `slurm`) |
| `host`, `observed_at` | where and when it was read |
| `in_allocation` | the allocation this process runs in (the same check the [login-node build guard](scheduler.md#install-jobs) uses), or `null` on a login node |
| `account` | the submit defaults set in the environment: `SBATCH_ACCOUNT`, `SLURM_ACCOUNT`, `SBATCH_QOS`, `SBATCH_PARTITION`, `PBS_ACCOUNT`, `LSB_DEFAULTPROJECT` |
| `partitions[]` | see below |
| `mpi` | see below (absent with `+no_mpi`) |
| `installed` | what the site already has installed: every Spack's installed specs and the module system's modules, see below |
| `net` | the resource graph's network: `graph` (the one graph file read), `site_graph`, `graph_status` (which graph is read and what is beside it, see [Proposals and confirm](resource_graph.md#proposals-and-confirm)), `present`, `form` (`v1`, `legacy_list`, `unreadable`, `absent`), `effective` (`data` and `control`), `override`, `collected_at`, `collected_in`, `legacy` (a legacy list as read) and `error` (why it is unreadable) (see [resource-graph-network.md](resource-graph-network.md)) |
| `cpu` | the resource graph's `cpu` section (`jarvis.resource-graph.cpu.v1`): the topology the collector read on each node it ran on, or `null` before a collection (see [Whole cores per rank](scheduler.md#whole-cores-per-rank)) |
| `site_skills[]` | the site's skills: `name`, `description`, `path`, `sha256`, `source` (`site` when the site publishes it beside its graph, `jarvis` for JARVIS's own; see [site-skills.md](site-skills.md)) |
| `issues[]` | what is missing, see below |

Each `partitions[]` entry is one partition or queue. Its node fields come
from the scheduler's node command (Slurm `sinfo`, with the per-node rows of
one partition merged; PBS, LSF and Flux [below](#pbs-lsf-and-flux-queues)),
with the same keys and meaning on every scheduler:

| Field | Meaning |
|-------|---------|
| `partition`, `default`, `available` | the name, whether it is the default (`*`), and its state (`up`) |
| `allocated_nodes`, `idle_nodes`, `other_nodes`, `total_nodes` | node counts: allocated (busy or partly used), idle (free), other (down, drained, offline, unreachable) |
| `max_time`, `max_time_s` | the time limit as the scheduler prints it, and in seconds |
| `cpus_per_node`, `memory_mb_per_node` | per-node resources. `cpus_per_node` counts what the scheduler hands out (Slurm CPUs are hardware threads) |
| `gpus_per_node` | GPUs per node (Slurm: the `gpu` counts in `gres`) |
| `gres` | Slurm's generic resources as `sinfo` prints them (Slurm only) |
| `heterogeneous` | `true` when the nodes differ. The per-node fields then give the smallest node, so a job sized from them fits on any node counted |
| `nodes_scope` | `partition` when the counts are this queue's own nodes; `scheduler` when the queue maps to no node set and the counts are every node the node command lists; `null` when the node read failed |
| `nodes_unknown` | the node fields above that were not read: they are `null`, never `0` |
| `nodes_source` | where the node fields came from: `provider`, `command`, `fields` (each known key's native field) and, when the read failed, `error` (`command`, `exit_code`, `output`) |
| `limits` | the per-job limits, with the same keys for every scheduler (see [Queue limits](#queue-limits)) |
| `limits_unknown` | the `limits` keys the scheduler did not report |
| `limits_source` | where the limits came from: `provider`, `command`, `fields` (each known key's native field) and, when the read failed, `error` (`command`, `exit_code`, `output`) |

Partitions carry scheduler facts only, never the nodes' topology. The
sockets, cores per socket and threads per core come from one place, the
resource graph JARVIS places ranks from: `cpu_topology`
(`jarvis.cpu-topology.v1`) gives its smallest node (`sockets_per_node`,
`cores_per_socket`, `threads_per_core`, `physical_cores_per_node`,
`cpus_per_node`, `heterogeneous`) with `source: resource_graph.cpu` and the
`graph` it read. A graph without a `cpu` section, or one that names no
`threads_per_core`, is unknown: `source` is `null`, `unknown` says why, and
`scheduler_reports` carries what the scheduler's configuration says (Slurm
`sinfo` `%X|%Y|%Z` per partition) with `confirmed: false`. That is evidence,
never a size: JARVIS records it as a `cpu` proposal (source
`scheduler_config`, the smallest partition, `heterogeneous` when partitions
differ) and `proposal` names the proposals file. A person checks it with
`jarvis rg proposals` and writes it into the graph with
`jarvis rg confirm cpu` (see
[Proposals and confirm](resource_graph.md#proposals-and-confirm)).

#### PBS, LSF and Flux queues

JARVIS submits to PBS, LSF and Flux through PSI/J, and `sched info` reads their
queues and nodes. Each queue is one `partitions[]` entry with the same fields.

| Scheduler | Queues and limits from | Default queue from | Extra fields |
|-----------|------------------------|--------------------|--------------|
| PBS Pro, OpenPBS, Torque | `qstat -Qf` (a queue limit the queue leaves unset falls back to the server's in `qstat -Bf`) | `qstat -Bf` `default_queue` | `queue_type` (`Execution` or `Route`), `route_destinations`, `from_route_only` |
| LSF | `bqueues -l` | `bparams` `Default Queues` (it can name several) | none |
| Flux | `flux queue list` with an explicit format (older flux-core: the `policy` format, then the default table, whose node range is the effective one) | the `*` on the queue name | `parent` (virtual queues) |

`default` is `null` when the default queue could not be read. Flux without
named queues has a single anonymous queue: `partition` is `null` and
`default` is `true`.

The node fields come from each scheduler's own node command:

| Scheduler | Command | Node state | CPUs, memory, GPUs | Queue's own nodes |
|-----------|---------|------------|--------------------|-------------------|
| PBS | `pbsnodes -a -F json`, else `pbsnodes -a` (Torque) | `state`: `free` is idle, unless the node has `jobs` or assigned CPUs; `job-busy`, `job-exclusive`, `job-sharing`, `resv-exclusive` are allocated; anything else (`down`, `offline`, `busy`, `stale`, `unknown`...) is other | `resources_available.ncpus`, `.mem`, `.ngpus` (Torque: `np`, `status` `physmem`, `gpus`). Vnodes sharing `resources_available.host` add up to one node | the nodes whose `queue` names it |
| LSF | `bhosts -w`, `lshosts -w`, `lshosts -gpu -w` | `STATUS`: `ok` is idle, or allocated when `NJOBS` > 0; `closed_Full`, `closed_Excl`, `closed_cu_excl` are allocated; other `closed_*`, `unavail`, `unreach` are other | `lshosts` `ncpus`, `maxmem`; GPUs from `lshosts -gpu` | the hosts its `HOSTS` names, when it names only hosts |
| Flux | `flux resource list -o "{state} {ranks} {queue}"` (older flux-core: without `{queue}`), `flux resource R` | per broker rank: `free` is idle, partly or wholly `allocated` is allocated, `down` (drained, offline) is other | cores and GPUs from `R` `R_lite` (`cpus_per_node` = cores). Flux tracks no memory: `memory_mb_per_node` is unknown | the ranks `{queue}` lists for it |

A queue that maps to no node set gets the whole scheduler's nodes, with
`nodes_scope: scheduler`, never an invented split. That covers a PBS routing
queue, a queue whose nodes are chosen by resource or hook rather than by
`queue`, an LSF queue on `all` hosts, host groups or exclusions, and a Flux
virtual or anonymous queue. Its own node count, where the scheduler gives one,
stays in `limits.total_nodes`.

A node that lists its resources but no GPUs has `gpus_per_node: 0`
(`nodes_source.fields` names it `... absent`): the scheduler has no GPU to
hand out there. When the node command fails, or prints no nodes, every node
field is `null` and in `nodes_unknown`, `nodes_source.error` holds the raw
error, and a `scheduler_query_failed` issue names the command. A
`total_nodes` the queue read gave stays.

#### Queue limits

Every `limits` holds all of these keys:

| Key | Slurm (`scontrol`) | PBS (`qstat -Qf`) | LSF (`bqueues -l`) | Flux (`flux queue list`) |
|-----|--------------------|-------------------|--------------------|--------------------------|
| `max_time`, `max_time_s` | `MaxTime` | `resources_max.walltime` | `MAXIMUM LIMITS` `RUNLIMIT` (as printed, e.g. `2880.0 min of HOST_MODEL`) | `TLIMIT` |
| `default_time`, `default_time_s` | `DefaultTime` | `resources_default.walltime` | `DEFAULT LIMITS` `RUNLIMIT` | `TDEFAULT` |
| `min_nodes` | `MinNodes` | `resources_min.nodect` | unknown | `NNODES` low end |
| `max_nodes` | `MaxNodes` | `resources_max.nodect` (Torque: the count in `resources_max.nodes`) | `HOSTLIMIT_PER_JOB` | `NNODES` high end |
| `state` | `State` | `enabled` and `started` | `STATUS` | `EN` and `ST` |
| `priority_tier` | `PriorityTier` | `Priority` | `PRIO` | unknown |
| `allow_groups` | `AllowGroups` | `acl_groups` when `acl_group_enable` is set, else `["ALL"]` | `USERS` when it is `all` or only groups | unknown |
| `total_nodes`, `total_cpus` | `TotalNodes`, `TotalCPUs` | `resources_available.nodect`, `.ncpus` | unknown | unknown |
| `max_cpus_per_node`, `default_mem_per_cpu_mb`, `max_mem_per_node_mb`, `qos`, `allow_accounts`, `allow_qos`, `oversubscribe`, `exclusive_user` | the `scontrol` field of that name | unknown | unknown | unknown |

The values mean:

* A number or a string is the scheduler's value. `_s` keys are seconds.
* `UNLIMITED` means unlimited (Slurm `UNLIMITED`, Flux `inf`).
* `null` with the key **not** in `limits_unknown` means the scheduler reports
  no value (Slurm `NONE` or `N/A`).
* `null` with the key in `limits_unknown` means unknown, never unlimited. The
  scheduler does not expose it, or printed nothing for it, or the read
  failed (`limits_source.error`). PBS and LSF print only the limits a queue
  sets, so an unknown there is often unset, but other site policy (hooks,
  application profiles, QoS) may still limit jobs.

`state` uses Slurm's words: `UP` (accepts and runs jobs), `DOWN` (accepts, does
not run), `DRAIN` (runs, does not accept new jobs), `INACTIVE`. PBS and Flux
map enabled/started, and LSF maps `Open`/`Closed` and `Active`/`Inact`.
`available` is the same state in lower case (`up`, `down`, `drain`, `inact`).

The `mpi` block:

| Field | Meaning |
|-------|---------|
| `launchers` | the MPI launchers JARVIS can drive (`openmpi`, `mpich`, `intel_mpi`, `cray_mpich`) |
| `path_mpiexec` | the `mpiexec` (or `mpirun`) on `PATH`, if any |
| `spack_available` | whether JARVIS has a Spack to run |
| `spack_candidates[]` | the MPI candidates a Spack install would offer, with the same `id`, `name`, `version`, `constraint`, `prefix`, `hashes`, `external_hashes`, `modules` and `source` as an `ambiguous_provider` question (see [MPI selection](pipeline_tests.md#mpi-selection)) |
| `choice_needed` | always present: `true` when there is more than one candidate, so an install will ask unless a package or a recorded answer pins one |
| `note` | a sentence explaining `choice_needed` when it is `true` |
| `spack_error` | set when Spack itself failed |

The `installed` block (`schema_version` `jarvis.site-installed.v1`) says
what is installed, whole and uncut, so a package can name an install that
already exists instead of building it again. Every installed spec and every
module is one line of `installed.jsonl` in JARVIS's site home, which each
`sched info` rewrites. The block holds that file and the counts:

| Field | Meaning |
|-------|---------|
| `file` | the absolute path of the file (`null` when it could not be written: then `error` and a `site_installed_unwritable` issue say why) |
| `format` | a sentence naming the format and the fields of each line |
| `sha256`, `bytes`, `lines` | the file's digest, size and line count |
| `spack[]`, `modules` | each Spack root and the module system, with counts |

Each line of the file is one JSON object. `kind` `spack_spec` is one
installed spec: `spack_root`, then `hash`, `name`, `version`, `namespace`,
`prefix`, `variants` (as `spack find` prints them) and `explicit` (installed
on its own, not only as a dependency). `kind` `module` is one module:
`system`, `module`, `package`, `version`, `module_file`, `load_first` (the
modules it needs loaded first) and `spack_hash7` (the Spack hash in its path,
when a Spack wrote it). A line search such as `grep '"name": "openems"'`
returns whole records.

`spack[]` has one entry per Spack root: first the Spack JARVIS builds with,
then every other Spack JARVIS finds on the site (the same list as
`spack_missing`'s `site_spacks[]`).

| Field | Meaning |
|-------|---------|
| `root`, `version`, `source` | the Spack root, its version, and where JARVIS found it |
| `builds_with` | `true` for the Spack JARVIS builds with (the environment's, or the site's recorded `spack` answer) |
| `command` | the `spack find` that was read |
| `spec_count` | how many of the file's `spack_spec` lines are this root's |
| `error` | why the root could not be read (also a `site_installed_unreadable` issue) |

`modules` is the module system's record:

| Field | Meaning |
|-------|---------|
| `system`, `modulepath` | `Lmod`, `Environment Modules` or `null`, and the login `MODULEPATH` |
| `record` | the command the record came from |
| `module_count` | how many `module` lines the file holds |

To reuse an install, set the package's `install_query` to its name and
version. The [`site_copy`
question](pipeline_tests.md#site-copies-before-a-spack-build-site_copy)
offers every matching install of a site Spack or module, and its recorded
answer loads that install with no build. A Spack JARVIS keeps in its own
site home is not asked about: Spack's reuse answers from it.

### Issues

`issues[]` uses two schemas, told apart by `schema_version`:

| `kind` | Schema | When |
|--------|--------|------|
| `scheduler_missing` | `jarvis.issue.v1` | no scheduler client on `PATH` and no `--provider` |
| `scheduler_unsupported` | `jarvis.issue.v1` | JARVIS cannot submit to this provider (`details.supported` lists the ones it can) |
| `scheduler_query_failed` | `jarvis.issue.v1` | the provider reported no partitions, or a queue, limits or node read failed (`details` holds the raw `command`, `exit_code` and `output`; a failed node read leaves the node fields in `nodes_unknown`) |
| `resource_graph_net_missing` (and the other network issues) | `jarvis.issue.v1` | the resource graph has no usable `net` section, as `jarvis rg net +json` reports it. A legacy list-form `net` is read and gives the advisory `resource_graph_net_legacy` instead; a `net` or graph file that can't be read gives `resource_graph_net_unreadable` with the error (see [Resource graph network](resource-graph-network.md)). `net.form` says which |
| `spack_missing` | `jarvis.install-issue.v1` | JARVIS has no Spack. It is the same issue, with the same `issue_id` and `site_spacks[]`, that `ppl install +check` raises (see [Missing Spack](pipeline_tests.md#missing-spack-spack_missing)) |
| `jarvis_not_initialized` | `jarvis.issue.v1` | `JARVIS_ROOT` has no `jarvis_config.yaml`. The rest of the document is still filled in, and the command still exits 0; `field` is `JARVIS_ROOT` and `remedy` says to run `jarvis init` once on that root. Pipeline commands refuse until then |

`sched info` does not need an initialized root. It reads the site graph
named by `JARVIS_RESOURCE_GRAPH` when that is set (or the person's site
copy of it), read alone (see
[Site-level graph](resource_graph.md#site-level-graph-jarvis_resource_graph)),
and otherwise the site home's `resource_graph.yaml` (by default
`<JARVIS_ROOT>/resource_graph.yaml`) if it exists.

The `spack_missing` issue can be answered here too. Write the answer to
`answers.json` and pass it to `ppl install --answers`, or prepare a JARVIS
Spack with the candidate's `prepare` command (see [spack.md](spack.md)).
