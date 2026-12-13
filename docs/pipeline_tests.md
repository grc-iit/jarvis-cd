# Pipeline Tests

Pipeline tests are used to run experiment sets using a grid search. They allow you to systematically explore parameter spaces by varying package configurations across multiple runs.

## Table of Contents

1. [Overview](#overview)
2. [Multiple Pipelines in a Single YAML File](#multiple-pipelines-in-a-single-yaml-file)
3. [Multiple Experiments (Suite)](#multiple-experiments-suite)
4. [YAML Format](#yaml-format)
5. [Installers](#installers)
6. [Example Files](#example-files)
7. [Variables and Loop](#variables-and-loop)
   - [Scheduler Variables](#scheduler-variables)
8. [Launcher Overrides](#launcher-overrides)
9. [Output and Statistics](#output-and-statistics)
10. [CLI Commands](#cli-commands)
11. [Resume and Progress](#resume-and-progress)
12. [Custom Statistics](#custom-statistics)
13. [Scheduling](#scheduling)
14. [Combined Example: SLURM + Spack + Multiple Experiments](#combined-example-slurm--spack--multiple-experiments)

## Overview

A pipeline test consists of:
- A **config** section containing the base pipeline definition
- A **vars** section defining variables to sweep
- A **loop** section defining how variables are iterated
- A **repeat** count for running each configuration multiple times
- An **output** directory for storing results

## Multiple Pipelines in a Single YAML File

A pipeline test **is** the mechanism for expressing many pipelines in
one file. A single test YAML contains one `config:` skeleton plus a
`vars:`/`loop:` grid; loading it expands that grid into one distinct
pipeline per `(combination × repeat)`.

Each generated pipeline is materialized independently at run time:

- It is renamed `"{test_name}_run{N}"` (`N` is the global run index,
  starting at 1), so every iteration is a separate Jarvis pipeline
  with its own name and config/shared/private directories — they do
  not collide.
- Its config is `config:` with that combination's variable values
  patched in (`pkg_name.var_name` onto the matching package;
  `scheduler.var_name` onto the scheduler block — see
  [Scheduler Variables](#scheduler-variables)).
- It is written to a temporary YAML, loaded as an ordinary pipeline,
  then either run in-process (`start()` → `stop()`) or, if it has a
  scheduler block, submitted as its own batch job and waited on.

So a 5×4 grid with `repeat: 3` is "60 pipelines in one YAML file":

```yaml
config:
  name: ior_sweep            # pipelines: ior_sweep_run1 .. ior_sweep_run60
  pkgs:
    - pkg_type: builtin.ior
      pkg_name: ior
vars:
  ior.nprocs: [1, 2, 4, 8, 16]
  ior.block:  [512M, 1G, 2G, 4G]
loop:
  - [ior.nprocs]
  - [ior.block]
repeat: 3
output: "${HOME}/ior_results"
```

Detection is automatic (see [Auto-Detection](#auto-detection)): a file
with a `config:` section plus any of `vars`/`loop`/`repeat`/`output`
is a multi-pipeline test; a file with top-level `name`/`pkgs` is a
single regular pipeline. The same `jarvis ppl load|run|submit yaml
<file>` commands work for both.

## Multiple Experiments (Suite)

The `vars:`/`loop:` grid above expands **one** `config:` skeleton into
many runs — every run is the *same* pipeline with different parameter
values. When you instead want several **distinct** configurations in one
file — different packages, different sweeps, even different installers or
schedulers — list them under a top-level `experiments:` key. This makes
the file a **suite**: one `jarvis ppl run yaml <file>` runs each
experiment's full grid in order.

```yaml
name: storage_sweeps          # suite name (optional)

experiments:
  - config:                   # experiment 1 — its own packages + sweep
      name: ior_sweep
      pkgs:
        - pkg_type: builtin.ior
          pkg_name: ior
    vars:
      ior.xfer:   ["256k", "1m", "4m"]
      ior.nprocs: [1, 2, 4]
    loop:
      - [ior.xfer]
      - [ior.nprocs]
    output: ${HOME}/ior_test/results

  - config:                   # experiment 2 — a completely different pipeline
      name: redis_sweep
      pkgs:
        - pkg_type: builtin.redis
          pkg_name: redis
        - pkg_type: builtin.redis-benchmark
          pkg_name: redis_bench
    vars:
      redis_bench.req_size: [64, 1024, 4096]
      redis_bench.nthreads: [1, 2, 4]
    loop:
      - [redis_bench.req_size]
      - [redis_bench.nthreads]
    output: ${HOME}/redis_test/results
```

Key points:

- **Each entry is a full pipeline test.** An experiment accepts every
  key a standalone test does — `config`, `vars`, `loop`, `repeat`,
  `output`, and a nested `scheduler:` (see
  [Scheduling](#scheduling)). They run sequentially in listed order.
- **Independent outputs.** Give each experiment its own `output:`
  directory so their `results.csv` files don't overwrite each other.
- **Detection.** A file containing `experiments:` is always a suite. As
  with single tests, `jarvis ppl load|run yaml <file>` auto-detects it
  (`jarvis ppl load` prints the experiment count and total runs).
- **Grid vs. suite.** Use `vars`/`loop` to sweep one experiment; use
  `experiments:` to combine several experiments. The two compose — every
  experiment in a suite has its own grid.

A runnable example lives at
[`builtin/pipelines/examples/storage_sweep_test.yaml`](../builtin/pipelines/examples/storage_sweep_test.yaml)
(IOR + Redis sweeps in Docker). For a suite that also adds Spack and
SLURM, see
[Combined Example](#combined-example-slurm--spack--multiple-experiments).

## YAML Format

Pipeline tests use a specific YAML format that differs from regular pipelines:

```yaml
config:
  name: my_experiment
  env: my_environment
  pkgs:
    - pkg_type: my_package
      pkg_name: my_pkg
      param1: default_value
      param2: default_value

vars:
  my_pkg.param1: [value1, value2, value3]
  my_pkg.param2: [10, 20, 30]

loop:
  - [my_pkg.param1, my_pkg.param2]

repeat: 3

output: "${HOME}/experiment_results"
```

### config

This section contains the skeleton of a pipeline. It has the same exact parameters as a regular pipeline script, including:
- `name`: Pipeline name
- `env`: Environment reference (optional)
- `pkgs`: List of packages with their configurations
- `interceptors`: List of interceptors (optional)
- Container configuration (optional)

### vars

Defines the variables to vary during the experiment. Each variable follows the format:

```
pkg_name.var_name: [value1, value2, ...]
```

Where:
- `pkg_name` is the name of the package (from `pkg_name` field or derived from `pkg_type`)
- `var_name` is any configuration parameter the package accepts

### loop

Defines how variables should be iterated. The loop is a list of groups:
- Variables in the **same group** vary together (zip)
- Variables in **different groups** are independent (cartesian product)

### repeat

The number of times each experiment configuration should be run. This is useful for:
- Calculating averages across runs
- Understanding variability and noise in experiments
- Statistical significance testing

### output

The directory where results are stored. You can use environment variables:
- `${SHARED_DIR}` - Pipeline's shared directory
- `${PRIVATE_DIR}` - Pipeline's private directory
- `${CONFIG_DIR}` - Pipeline's config directory
- `${HOME}` - User's home directory

### scheduler (optional)

A top-level `scheduler:` block plays one of two roles depending on
whether the `vars:` section contains any `scheduler.*` entries. See
[scheduler.md](scheduler.md) for the full scheduler key reference.

**Mode A — single-job wrapper (no `scheduler.*` vars):**
the whole test runs inside one allocation; every variable combination
and repeat executes sequentially in that one job.

```yaml
scheduler:
  name: slurm
  nodes: 2
  ntasks_per_node: 4
  partition: cpu
  time: "01:00:00"

config:
  name: my_test
  pkgs: [...]

vars: {...}
loop: [...]
```

Submit with `jarvis ppl submit path/to/test.yaml`.

**Mode B — per-iteration template (`scheduler.*` vars present):**
the top-level scheduler becomes a set of *defaults* that every
iteration's scheduler inherits, and each iteration is submitted as its
own job and waited on through PSI/J (so the test runner blocks on each job
before moving on). See [Scheduler Variables](#scheduler-variables).

In Mode B, `jarvis ppl submit` is rejected; use `jarvis ppl run` so
each iteration submits independently.

## Installers

Before a pipeline runs, Jarvis can **install** the software each package
needs. Because the `config:` block is an ordinary pipeline definition,
the same installer keys apply inside a pipeline test, and they are picked
up for every iteration the test generates.

An installer is selected per package, in this order:

1. The package's explicit **`install_method`** — one of `pip`, `conda`,
   `spack`, `container` or `site`.
2. Otherwise the pipeline-level **`base_deploy_mode`** — when it is
   `container` or `spack`, it doubles as the default install method for
   every package that doesn't set its own.
3. Otherwise no installer runs (the binary is assumed already on `PATH`).

The thing to install is named by **`install_query`** (the legacy alias
`install` also works). Its meaning depends on the method:

| `install_method` | `install_query` is …                    | Action |
|------------------|------------------------------------------|--------|
| `spack`          | a Spack spec, e.g. `ior@3.3.0 +hdf5`     | find-first: reuse what Spack already has, build only missing nodes, then `spack load /<hash>` its env into the run |
| `pip`            | one or more pip requirements             | find-first into a venv at `<jarvis root>/envs/pip/<install_env or pipeline>` (or `$JARVIS_INSTALL_ENV_DIR/pip/<install_env or env>`); its `bin` goes first on `PATH` |
| `conda`          | conda package specs                      | find-first into an env at `<jarvis root>/envs/conda/<install_env or pipeline>` (or `$JARVIS_INSTALL_ENV_DIR/conda/...`), from `install_channels` |
| `container`      | the image to pull (or empty: built from the package Dockerfiles) | find-first: reuse the image if the engine has it, else pull or build it |
| `site`           | a Spack spec when searching/matching a site copy (or empty when `install_site` / `install_modules` already names the copy). Site-copy choice ids (`spack:/<hash>`, `module:<name>`, `graph:<name>@<ver>`) are `answers.json` / `decisions.yaml` values, not `install_query` values | load the site's copy (`module load`, or `spack load` with the site Spack) into the run's env; nothing is built, see [Site copies](#site-copies-before-a-spack-build-site_copy) |

JARVIS validates `install_query` (and `install_methods[*].query`) against the package's `install_method` at configure, YAML load, `ppl check`, and install time. An unreadable query is refused immediately (`install_query_invalid`, exit 5) with the query text, the unreadable part, and what that `install_method` accepts, without running site search or asking a `site_copy` question.

Every method has a check (`jarvis ppl install +check`) that reports what is
missing as `not_installed` without installing, and an install that builds
only that, inside an allocation. A failure is typed (`pip_install_failed`,
`conda_install_failed`, `conda_bootstrap_failed`, `container_pull_failed`,
`container_image_not_ready`, `venv_failed`). What JARVIS cannot detect is a question in `issues.jsonl`,
answered through `answers.json` and recorded in `decisions.yaml`, never a
silent default:

| Issue | When | Answer |
|-------|------|--------|
| `python_missing` | no Python with `venv` and `ensurepip` for the pip venv. JARVIS tries the Python it runs on first (it is on every node JARVIS runs on), then `python3` on `PATH` | a Python (or set `install_python`) |
| `conda_select` | several condas | one of them (or set `install_conda`) |
| `conda_missing` | no conda | `miniforge`: JARVIS installs Miniforge into its site home (`<site home>/miniforge3`; never the site graph's directory, see [Site-level graph](resource_graph.md#site-level-graph-jarvis_resource_graph)) in the install job |
| `container_engine` | the pipeline names no `container_engine` and several engines run as this user | one of them |
| `container_engine_missing` | no apptainer, rootless podman or rootless docker | none: install one, or name `container_engine` |
| `container_engine_unusable` | the engine is installed but cannot run here (`podman info` fails, or a pull fails on its store); the engine's own error is the detail | none: the remedy says what to fix on the node |
| `install_method` | the package lists several `install_methods` and more than one fits this site. A method fits when its tool is here: for Spack, a Spack JARVIS already uses or a site Spack it finds (then a `spack_missing` question, or the site's recorded answer, picks which) | one of the fitting methods |

Pip and conda never install an MPI: a query naming one (conda's `mpi4py`
too) is refused as `mpi_from_package_manager`. MPI codes use Spack, which
reuses the site's MPI. A shared rootful docker daemon is never picked on its
own; podman gets a private `XDG_RUNTIME_DIR` on batch nodes that have none.

When rootless podman's default store is on a network file system (the home
on most clusters), JARVIS gives each node its own store under the node's
temp dir (`JARVIS_PODMAN_STORE=node|default` overrides the detection; a
user `storage.conf` wins) and archives the image once on the shared file
system for the other nodes to load. A matching archive satisfies the check
on any host, whatever its own store (a login node that serves the home
locally keeps the default store, so an image a compute node pulled is only
in the archive), and every run passes it to the nodes. Rootless podman 3.x ignores
`CONTAINERS_STORAGE_CONF`, so every podman call JARVIS makes or starts
(podman-compose included, on every node) goes through a node-local `podman`
wrapper first on `PATH`. It passes the store as `--root`, `--runroot`,
`--storage-driver` and `--tmpdir`. When podman's default OCI runtime is
missing on a node (a login node may have `crun` while compute nodes only
have `runc`), the wrapper finds one that node has and passes `--runtime`.
It probes once per node and caches the result in the node's store dir. With
the node-local store the wrapper also gives podman one runtime dir per node,
under the node's temp dir, in every session: the OCI runtime keeps each
container's state there, so `podman exec` over ssh (a session with
`/run/user/<uid>`) finds a container a batch step (no user session) started.
That dir has no systemd user bus, so the wrapper also passes
`--cgroup-manager cgroupfs` there (a batch step falls back to it anyway).
A node whose temp dir cannot hold the store (full, read-only, or missing, so
that Python would fall back to the working directory on the shared file
system) is `container_engine_unusable`, never a store in the working
directory.

A prebuilt image runs as SSH-ready containers, one per node: JARVIS starts
them with `/bin/sh` and runs `sshd` in each, and packages reach them over
SSH or `podman exec` (`bash -c`). At install, JARVIS probes the image for
`bash`, `sshd`, `ssh` and `ssh-keygen`. An image that lacks any of them
(plain `alpine`, say) gets a local image made from it,
`localhost/jarvis-ready/<image>`, that adds them with the image's own
package manager (apk, apt-get, dnf, microdnf, yum or zypper). JARVIS makes
it with `run` then `commit`, not `build` (rootless podman 3 cannot run a
build step without a systemd user session), and keeps the script it ran in
`<container env>/ready/ready.sh`. That image is
the one the nodes run and the one archived. The install records which image
runs in `<container env>/deploy.json`, so the check knows it without running
a container. An image installed before this record existed is
`not_installed` ("make ... ready to run") until one install makes it. An
image JARVIS cannot make ready (no `/bin/sh`, no known package manager, or
no mirror) is `container_image_not_ready`, with a remedy, before any job
runs.

The start first checks that every run node has the engine (`<engine>
--version` on each node; for podman through JARVIS's wrapper, which exits
127 when the node has no real podman). A node without it refuses the start
as `container_engine_missing`, naming the nodes, before any image is loaded
or moved and before `up` on any node; the stop then brings nothing down
(no `compose down` on any node). The nodes run
`podman-compose` from JARVIS's own environment, by absolute
path (that `bin` is not on a node's `PATH`), then from `PATH`, then
`podman compose`. With none of these, the start is refused as
`container_compose_missing`. A failed `up`, or a container that is not
running on every node right after it, refuses the start as
`container_start_failed`, with the engine's error or the container's last
log, before any package starts. A command a package runs in the container
(`Exec(..., container=..., container_image=...)`) that the engine's `exec`
could not run there (exit 125, the engine's own error; 126 or 127, a command
not executable or not found) fails that package's start as
`container_exec_failed`, with the hosts, the exit code and the engine's
error. Any other exit code is the command's own; a package checks it from
the finished `Exec`'s `exit_code`, a dict of host to code (see
`builtin/ior`). Each execution starts from its own compose
file in its shared directory, which mounts that execution's shared and
private directories; the start writes it when the install ran before the
execution existed (`jarvis ppl run yaml`).

A package that installs several ways lists them, and leaves `install_method`
empty:

```yaml
install_methods:
  - {method: spack, query: py-rich}
  - {method: pip, query: "rich==13.7"}
```

JARVIS uses the one whose tool this site has (Spack, a `python3`, a conda, a
container engine), asks when several do, and records the answer for the
package.

Spack packages are resolved one by one (below).

### Spack example

```yaml
config:
  name: ior_spack
  base_deploy_mode: spack          # default installer for the whole pipeline
  pkgs:
    - pkg_type: builtin.ior
      pkg_name: ior
      install_method: spack        # explicit; redundant with base_deploy_mode
      install_query: "ior +hdf5"   # the Spack spec to build + load
      api: posix
      block: 32m
      xfer: 1m

vars:
  ior.xfer: ["256k", "1m", "4m"]
loop:
  - [ior.xfer]
output: ${HOME}/ior_spack_results
```

Which Spack runs:

- With `JARVIS_SPACK_ROOT=<root>`, JARVIS calls `<root>/bin/spack` by path
  for every command (`find`, `spec`, `concretize`, `install`, `load`). The
  `spack` on `PATH` is never used, and it is an error when `<root>/bin/spack`
  is missing. The Spack is also isolated from the user's `~/.spack` and the
  machine's `/etc/spack`: JARVIS exports `SPACK_DISABLE_LOCAL_CONFIG=1` and
  drops any inherited `SPACK_ENV`. That variable removes Spack's `system`
  and `user` scopes (Spack 0.23 `spack.config.create`), so the Spack reads
  only `<root>/etc/spack/defaults`, the site scope `<root>/etc/spack` (each
  with its `linux/` subdirectory), and the `-C`/`-e` scopes JARVIS passes.
  Put the site's `upstreams.yaml`, `packages.yaml`, `compilers.yaml` and
  `config.yaml` in `<root>/etc/spack`. This is the layout
  [`jarvis spack prepare`](spack.md) creates: a private Spack whose upstream
  is the site Spack, with `mpi: buildable: false`, the site's compiler
  preference and its module and tool externals. `install-record.json`
  (`spack_config_scopes`) and the run's
  [provenance record](executions.md#provenance-record) (`config_scopes`)
  list the scopes that were in effect.
- Without it, `$SPACK_ROOT/share/spack/setup-env.sh` is sourced when
  `SPACK_ROOT` is set, and `spack` comes from `PATH`.

`JARVIS_SPACK_CONFIG=<dir>` is still accepted. It is exported as
`SPACK_USER_CONFIG_PATH` and turns on the same isolation, but Spack ignores
that directory while local config is disabled, so it never adds
configuration. Older releases of this branch defaulted it to
`<root>/../spack-user-config`, which was never read either. Nothing is set by
default now.

After installation, the environment that `spack load --sh /<hash>` prints is
merged into the run, so the resolved binaries are on
`PATH`/`LD_LIBRARY_PATH`.

### Find-first Spack installs

For each Spack package, JARVIS first looks for a copy the site already has
(see [Site copies](#site-copies-before-a-spack-build-site_copy)). Then it:

1. Collects every package's `install_repos` (see
   [Package Spack repos](#package-spack-repos-install_repos)).
2. Resolves the spec with `spack spec --json <install_query> <recorded
   constraints>`. Every node is marked installed or upstream (its hash is in
   `spack find`), external (Spack's `external` field) or missing. Only the
   nodes Spack needs count, the way Spack itself treats an install: every
   dependency of a node it must build, and only the link and run
   dependencies of a node already installed, upstream or external. Spack
   keeps no build-only dependency of a spec it already has (a reused upstream
   `mesa` has no `py-mako`), so such a node is neither missing nor in the
   node counts, the install ask or the build estimate. Every
   virtual edge of the DAG is recorded in the entry's `providers` list, as
   `{virtual, name, version, hash, status}`: which `fftw-api`, `blas`, `mpi`
   and so on Spack picked, before anything is built. A caller that disagrees
   pins the provider in the query (`^fftw@3`).
3. Picks the MPI, the provider on the DAG's `mpi` edge, when the query doesn't
   pin it with `^<name>`. A recorded site decision wins. The candidates are
   every installed or upstream MPI (`spack find mpi`, merged by prefix) plus
   every MPI external configured in `packages.yaml` (`spack config get
   packages`, for the packages `spack providers mpi` names). Spack only lists an
   external in `spack find` once something has used it, so a site module MPI
   such as `mpich: externals: [{spec: mpich@4.1.1, modules: [mpich/4.1.1]}]`
   is found here. An external with the same prefix as an install (or, for a
   module-only external, the same name and version) is merged into that
   install. When a site registers its MPI install again as a `packages.yaml`
   external at the same prefix, `spack find` shows two hashes for one
   prefix. The candidate then pins the real install's hash, the one whose
   `{external_path}` is empty, because upstream dependents such as adios2
   link that one. Pinning the external hash would make Spack rebuild them.
   The external hash is pinned only when no real install shares the prefix.
   With exactly one candidate, JARVIS pins it: `^<name>/<hash7>`
   for an install, or `^<external spec>` for an unused external. With
   several, it asks with `ambiguous_provider` and never takes `spack spec`'s
   silent default. This applies to `ppl install +check`, to install mode,
   and to an install-on-load (`JARVIS_INSTALL_ON_LOAD=check` or `install`)
   in a `ppl submit` job. All of them exit `3`. Nothing is asked when the
   query already names the MPI: a `^openmpi…` dependency, or a spec whose
   root is itself an MPI (e.g. `install: openmpi/smvs5sq`).
4. Reuses everything already present. Only in install mode, and only for
   what is missing, it builds through the pipeline's Spack environment (see
   [Per-pipeline Spack environment](#per-pipeline-spack-environment)). It
   then verifies the DAG it built, each package's root in the environment's
   `spack.lock`, against `spack find` (without an environment it re-resolves
   the spec).
5. Writes `install-record.json` (`jarvis.install-record.v1`): the resolved
   spec, root hash and `lock_hash`, node counts by status, what was built,
   the MPI with its source, version and prefix, the provider of every virtual
   edge (`providers`, also in the install check's report), and the
   `spack_env` block.
6. Loads the result with `spack load /<lock hash>` (the root hash when no
   lock exists yet) and exports the chosen MPI to the run (see
   [MPI selection](#mpi-selection)).

Spack output goes to an append-only `install.log`. Outside a scheduler job,
the files live in `<pipeline_shared_dir>/install/`. In a `ppl install +submit`
job they live in `<execution>/install/` (see
[scheduler.md → Install jobs](scheduler.md#install-jobs)).

JARVIS doesn't guess choices it can't resolve. Each one becomes a line in
`issues.jsonl` (`jarvis.install-issue.v1`), and the command exits with code
`3`. These are decisions on known facts only; anything JARVIS ran that
failed (a concretize, a build, a probe, a load) is a `failure` record and
exits `6` (see [Install failures](#install-failures)):

| `kind` | When | Answerable |
|--------|------|------------|
| `ambiguous_provider` | several MPI candidates (installed, upstream or `packages.yaml` externals) and neither the query nor a recorded answer pins one (`subject: mpi`, `scope: site`); `candidates[]` lists `{id, key, constraint, aliases, source, prefix, hashes, implies}` (`hashes` puts the pinned real install first), plus `modules` for module externals; see [Stable MPI candidates](#stable-mpi-candidates) | yes, with one candidate's `constraint` (or an `aliases` entry, its `id` or its `key`) |
| `spack_missing` | the pipeline has Spack packages but JARVIS has no Spack to run (`subject: spack`, `scope: site`, `package: "*"`); `site_spacks[]` (also `candidates[]`) lists the Spack checkouts found on the host, see [Missing Spack](#missing-spack-spack_missing) | yes, with one `site_spacks` `root` |
| `compiler_unavailable` | a compiler the install would use can't run on the build host (`subject: compiler`, `scope: site`): `compiler`, `host`, `missing_executables` (the paths that are not executable files there), `usable_compilers`, `origin`, plus `to_build` and `reused_specs` when reused upstream specs pull the DAG onto it. With `compiler: null` and `missing_languages`/`needed_languages`, no usable compiler on the build host has every language (`c`, `cxx`, `fortran`) the nodes to build need; see [spack.md → Compilers on the build host](spack.md#compilers-on-the-build-host) | yes, with one usable compiler (`candidates[]`), which becomes a binding `require`; the language form has no candidates (add a compiler, or pin the install job's nodes) |
| `not_installed` | `+check` found nodes that still need building | no: run `jarvis ppl install` |
| `site_copy` | the site already has a copy of the package (a module, a site Spack install or a resource graph `software` entry); see [Site copies](#site-copies-before-a-spack-build-site_copy) | yes: a site candidate's `id` or `constraint`, or `spack` |
| `install_unchecked` | a scheduled pipeline's check on its submitting host found no matching `install-check.json` (JARVIS runs no Spack there); `packages`, `reason`, `record`, `remedy[]`; see [scheduler.md → Light checks](scheduler.md#light-checks-on-the-submitting-host) | no: check in a job, `jarvis ppl install +check +submit` (or `+submit` to also build) |
| `install_placement` | where a scheduled pipeline's full check or build runs at this site is not chosen yet (or the site chose `ask_each_time`). One site question per phase (`install_placement.check` / `install_placement.build`) covers every package; `phase`, `cost_class` (the costliest package's), `cost_classes`, `covers`, `once`, `recommended`, `recommendation_reason`, `recommendation_basis` (a site answer recorded in this home or the resource graph's `install_placement`, with who, when and `basis`; else cost and load; a check never timed here recommends `login_limited`), `packages[]` (with `estimate`), `login_host`, `limits`, `queue`, `site_policy`, `package_overrides[]` (each with its own recommendation); see [scheduler.md → Install placement](scheduler.md#install-placement-where-checks-and-builds-run) | yes: `login_limited`, `compute_job` or `ask_each_time` (an `install_placement.<phase>.occasion` question: the first two, this run only); recorded per site, or per package for an override; `basis` records why |

The `issue_id` is a stable `sha256:` digest of the question's content, so it
stays the same across re-runs. Answer by writing `answers.json`:

```json
{"sha256:3f…": {"constraint": "^mpich/fffffff", "answered_by": "jaime", "ask_id": "a-17"}}
```

A plain string value (`{"sha256:3f…": "^mpich/fffffff"}`) also works. Then
re-run with `--answers answers.json`, or export
`JARVIS_INSTALL_ANSWERS=answers.json` for an install-on-load. An answer must
name one of the issue's candidates when it has any: its `constraint`, one of
its `aliases`, its `id` or its `key`. It is stored as the candidate's current
`constraint`. Applied answers
are recorded in `<pipeline shared>/install/decisions.yaml`
(`jarvis.install-decisions.v1`: `site:` entries such as `mpi`, and
per-package constraint lists). The file is per pipeline, not per execution,
so an answer given to an install job is reused by every later run job of
that pipeline. That is how the chosen MPI reaches a run (see
[MPI selection](#mpi-selection)). Set `JARVIS_SPACK_DECISIONS` to share one
decisions file across pipelines on a site.

Writes to `decisions.yaml` (recording an answer, re-keying one, `--forget`)
hold an exclusive lock on `.decisions.yaml.lock` beside it. They re-read the
file under that lock before changing it and replace it atomically. So
answers that land at the same time, from several jobs, pipelines sharing
`JARVIS_SPACK_DECISIONS`, or threads, all keep their entries, and none is
lost and re-asked. The lock is `flock` (on Windows, `msvcrt.locking`), so on a
shared filesystem it needs working `flock`, the same as the Spack env lock.

#### Decision provenance

A recorded answer stands while what it chose still fits. Each
entry in `decisions.yaml` stores the `issue_id`, `constraint`, `answered_by`,
`ask_id` and `answered_at`. An MPI answer also stores the chosen
`candidate_key` and `candidate_id`, and `candidate_keys`, the set the
question offered. When the question changes (for example a third MPI
appears, so the candidate set changes), the new issue gets a new `issue_id`.
The earlier answer still stands when its choice is still on offer and fits:
the chosen MPI is still a candidate, the chosen Spack root still has
`bin/spack`, the chosen compiler is still usable on the build host, the
chosen copy (`site_copy`) is still found and still fits the package's needs
(the check behind each option's `fits`), or a method choice (pip python,
conda, container engine, install method) is still among the options and
fits. It is then recorded under the new `issue_id` with `carried_from` (or
`rekeyed_from` for an MPI), `carried_at` and `carried_because`, keeping
`answered_by` and `answered_at`. Only when the choice is gone or no longer
fits does JARVIS ask again. The new issue carries `supersedes` (the old
`issue_id`), `previous_answer`, and `previous_reason`: which need the
recorded choice fails, or that it is gone. When the
earlier choice is still offered, it also carries `previous_candidate_id` and
`previous_candidate_key`, so a caller can preselect it.

#### Stable MPI candidates

Spack lists one MPI differently over time. Before anything is built against
a site's `packages.yaml` external, the external is not in `spack find`, so the
candidate pins its spec (`^openmpi@5.0.5-cphqvsy`). After the first install,
`spack find` lists it as an external hash at the same prefix
(`^openmpi/smvs5sq`). Through an upstream it may also show a real install
hash. The `ambiguous_provider` question is therefore keyed on each candidate's
`key`, not its constraint:

| `key` | When |
|-------|------|
| `prefix:<normalized prefix>` | the candidate has a prefix (installs, upstreams, prefix externals) |
| `modules:<name>@<version>:<modules>` | a module-only external, before and after it enters `spack find` |
| `spec:<spec>` | neither (rare) |

The `issue_id` digests the sorted keys. The `id` comes only from the key: for
a Spack layout prefix (`.../openmpi-5.0.5-<32-char hash>`) it is
`openmpi-5.0.5-cphqvsy`. So the same MPIs keep the same `issue_id` and
candidate ids before and after an external enters `spack find`. Each
candidate's `aliases` lists every constraint it can be pinned with (each
hash at its prefix and each `packages.yaml` spec).

A replayed answer uses the chosen candidate's current `constraint`. The
entry in `applied_decisions` then has `resolved_by: issue_id` and
`recorded_constraint` (what was stored), and `decisions.yaml` is re-keyed
in place (`rekeyed_at`), keeping `answered_by`, `ask_id` and `answered_at`.
An entry written by an older JARVIS has a constraint-based `issue_id` and no
`candidate_keys`. That id can't be recomputed reliably: older listings
offered each same-prefix `packages.yaml` external as its own candidate. So
JARVIS accepts such an entry once, when its `constraint` names exactly one
current candidate (as its constraint, an alias, its id or its key). The
answer is applied with `resolved_by: legacy_issue_id` and
`recorded_issue_id` (the old id), and the entry is re-keyed (`rekeyed_from`
holds the old id). From then on, the rule above applies (`resolved_by:
still_on_offer` when the set changed and the chosen MPI is still a
candidate). A legacy
entry whose constraint names no single candidate is listed in
`stale_decisions` and asked again.

Several `packages.yaml` externals at one prefix (for example two module
names for the same install) are one candidate. Their specs are its
`aliases`, and their `modules` are merged, whether or not the prefix is in
`spack find` yet.

Every `jarvis.install-report.v1` (`ppl install [+check] +json`) reports:

| Field | Content |
|-------|---------|
| `applied_decisions[]` | each answer this run used: `issue_id`, `kind`, `subject`, `scope`, `package`, `constraint`, `answered_by`, `ask_id`, `answered_at`, `source` (`answers_file` for a `--answers`/`JARVIS_INSTALL_ANSWERS` answer, `decisions_file` for a replayed one), `path` (the file it came from), and `recorded_to` (the decisions file it was written to); for an MPI also `candidate_id`, `candidate_key`, `resolved_by` (`issue_id`, `still_on_offer` or `legacy_issue_id`), and `recorded_constraint`/`recorded_issue_id` when the stored entry differed |
| `stale_decisions[]` | recorded answers that no longer stand (their choice is gone or no longer fits): `issue_id`, `constraint`, `candidate_key`, `path`, `answered_at`, `superseded_by`, `reason` (the concrete one), and `added_candidates`/`removed_candidates` (keys) when the old set is known |
| `open_issues[]` | the `issue_id`s still unanswered |
| `decisions_path` | the decisions file in use |
| `last_install` | `+check` only: what the last install wrote, even as a `+submit` job under `<execution>/install` (see [Install records](#install-records)) |
| `answer_with` | how to answer: `flag` (`--answers <answers.json>`), `env` (`JARVIS_INSTALL_ANSWERS`), the answers `format`, and the `replay` rule |

A caller therefore needs no store of its own. It shows `applied_decisions` as
"chosen before", asks the person about `open_issues`, and passes the answers
back with `--answers`.

#### Install records

A check outside a job writes its own files to `<pipeline shared>/install/`.
An install job writes to `<execution>/install/`. So every install, in a job
or not, also writes `<pipeline shared>/install/last-install.json`
(`jarvis.install-pointer.v1`), with `execution_id`, `phase` (`done`,
`needs_decision`, `refused` or `failed`), `install_dir`, `record`, `log`,
`issues`, `decisions` and `written_at`. `ppl install +check +json` reads it
and reports `last_install`: the pointer, plus the record's `finished_at`,
per-package `status`, `spec` and `mpi` (`hash`, `prefix`, `candidate_id`,
`candidate_key`), `applied_decisions`, `open_issues`, `resolved_issues` and
`spack_env`. `open_issues` lists only the record's questions that are still
open, so a resumed caller never re-presents a stale ask. A question the
current check raises again stays open. The others move to
`resolved_issues[]`, each with `issue_id` and `resolved_by`:

| `resolved_by` | When | Extra fields |
|---------------|------|--------------|
| `decision` | `decisions.yaml` answers it (by `issue_id` or `rekeyed_from`) | `constraint`, `decision_issue_id`, `scope` |
| `answer` | this round's `answers.json` answers it | |
| `superseded` | a newer question replaced it (`supersedes`, or a `stale_decisions` entry) | `superseded_by` |
| `not_raised` | the current check no longer raises it | `note` |

A pip, conda or container install job that stops for a question
(`phase: needs_decision`) writes no record, only its `issues.jsonl`; the check
reads the questions from there. Those questions depend on the host that asked:
a compute node's Python, conda or container engine can differ from the login
host's. So a check that does not raise one again does not resolve it
(`not_raised` never applies). It stays in `open_issues`, its document is in
`last_install.open_questions[]`, and the check adds it to its own `issues[]`
with `raised_by: install_job` and the job's `execution_id`. The check then
exits for a decision, and the caller asks the person.

When no pointer exists, because the install ran under an older JARVIS, the
newest install-mode
`<pipeline shared>/executions/*/install/install-record.json` is used instead
(`found_by: scan`). Decisions are never split this way: `decisions.yaml` is
always `<pipeline shared>/install/decisions.yaml` (or
`JARVIS_SPACK_DECISIONS`), for checks, local installs and install jobs alike.
Provenance reads the same record.

#### Install failures

When something JARVIS runs fails (a `spack spec`, `concretize` or
`install`, the compiler probe, the Spack check, a site copy's load, the
verify after an install), JARVIS returns the error itself. It doesn't read
a cause into it, offer fixed choices or suggest a remedy. It appends one
`failure` record to `issues.jsonl`, marks the package `status: failed`
with its `issue_id`, and exits `6`. A failure wins over open questions: the
install exits `6` with every issue. A failure record is never answerable,
so it is not asked as a question. The caller reads the evidence, finds out
why (on the node, in the logs), and acts through the usual verbs and
config: excluding a node (`scheduler.install.exclude`), Spack's own config
variables, `JARVIS_SPACK_ROOT`, a changed spec, or
`jarvis ppl install --forget`. Then it retries.

A record (`kind: failure`, `failure_schema: jarvis.failure.v1`,
`answerable: false`, `scope: run`) carries:

| Field | Meaning |
|-------|---------|
| `stage` | what failed: `spec`, `concretize`, `install`, `verify`, `compiler_probe`, `spack_health` or `site_copy_load` |
| `doing` | what JARVIS was doing, in words (`message` and `question` say it with the host, the command and where the output is) |
| `host` | the node it ran on |
| `command`, `cwd` | the command line and its working directory (`null` when nothing ran, e.g. a missing prefix) |
| `exit_code`, `error` | the exit code; `null` with `error` when it could not start, stalled (no output, CPU time or I/O for the stall window on each attempt; see [Long commands and stalls](spack.md#long-commands-and-stalls)), or did not run |
| `packages` | the packages it concerned |
| `output_path`, `output_bytes` | the full output, in `<install>/failures/<stage>-<host>-<id>.log`, with a header naming the command, host and exit code. When it could not be written (a full disk), `output_path` is `null`, `output_write_error` says why, and `output` holds up to 64 KiB of it |
| `output_tail` | a preview: the last 40 lines (4 KiB at most). Nothing is lost; the file has it all |
| `paths` | the files involved: `install_log`, `issues`, plus `build_log` (a Spack build log), `probe_dir` and `build_compilers` (a probe), `spack_root` and `scopes` (a Spack check), `prefix` (a site copy) |

Some stages add their own facts: `failed_node` (the last `==> Installing`
line) for `install`; `compiler`, `language`, `probe_step`, `node` and
`origin` for `compiler_probe`; `spack_root`, `config_env` and `seconds`
for `spack_health`; `failing_kind` (`module`, `spack` or `other`),
`load_step` and `site` for `site_copy_load`. The `issue_id` digests the
stage, host, command, exit code, error and packages, so the same failure on
two nodes gives two records.

One failure stays a question: a `CompilerAccessError` (Spack says a
compiler's executables are missing) is `compiler_unavailable` (exit `3`)
with the usable compilers as candidates, and it carries the raw error too
(`command`, `exit_code`, `output_tail`, `output_path`, `build_log`).

In a `ppl install +submit` job the execution ends `failed` with return code
`6`, and its `metadata.install` progress has `phase: failed`,
`failures` (the failure records' `issue_id`s, as in the report),
`open_issues` and `issue_kinds`, so a caller can pass the record on
without reading the log. Key on `failures` or `kind: failure`, not on
`answerable: false`: a check also writes unanswerable facts such as
`not_installed`.

#### Install temp dir (`install_tmpdir`)

The directory an install job uses for temporary files is an install
setting the person chooses per site. That covers JARVIS's compiler check,
the compilers Spack runs, and Spack's unpack and build directory
(`config:build_stage`). JARVIS never decides it from free space or a
guess, and never writes it into the person's Spack scopes (`~/.spack`, the
Spack's `etc/spack`). Every failure record of the install job (a compiler
check, `spack spec` or `spack install`) carries a `settings` list offering
it, whatever the error says. The caller reads the compiler's or Spack's own
text and, if the temp dir is the cause, asks the person for a directory:

| Field | Meaning |
|-------|---------|
| `setting` | `install_tmpdir` |
| `issue_id` | the stable id to answer in `--answers` (`{"<issue_id>": "/scratch/$USER/tmp"}`) |
| `question`, `answer` | what to ask, and what the answer is: an absolute directory; `~` and `$VARS` are expanded on the build node |
| `value`, `tmpdir`, `build_stage` | the recorded answer, its expansion here, and the Spack stage derived from it (`<tmpdir>/spack-stage`) |
| `source` | where it came from (`decisions_file` or `answers_file`); `null` with `unset` when the job's own `TMPDIR` and Spack's own `config:build_stage` apply |
| `recorded_in`, `forget` | the site's `decisions.yaml`, and the command that clears it |

The answer is recorded in the site's `decisions.yaml` (`site:
install_tmpdir`), like the build-placement choice; resending it leaves the
entry as it is. In every later install JARVIS creates the directory, sets
`TMPDIR` to it for the Spack part of the job (and restores it afterwards),
and writes `build_stage:: [<tmpdir>/spack-stage]` (an override, so Spack
cannot fall back to its default `$tempdir` entries) into the pipeline's
Spack environment (`spack.yaml`) and into a JARVIS-owned scope
`<install>/spack-stage-scope` for per-package builds
(`JARVIS_SPACK_ENV=off`). If the directory cannot be created or written
there, the error itself comes back as a failure record (`stage:
install_tmpdir`) and nothing else runs. The install record shows the setting under
`install_settings`. Changing only the temp dir does not re-concretize a
locked environment; the next build reads it. `jarvis ppl install --forget
install_tmpdir` clears it.
#### Missing Spack (`spack_missing`)

Before planning, JARVIS checks that it has a Spack to run. These are light
file checks and a `PATH` lookup; nothing is executed. Spack counts as
missing when `JARVIS_SPACK_ROOT` has no `bin/spack`, when `SPACK_ROOT` has no
`share/spack/setup-env.sh`, or when neither is set and `spack` is not on
`PATH`. Then `ppl install [+check]` (and a check- or install-mode
install-on-load in a `ppl submit` job) exits `3` with one `spack_missing`
issue, instead of failing on the first `spack` call. Every Spack package in
`install-record.json` shows `status: blocked, blocked_by: spack_missing`.

The issue lists the Spack checkouts the host offers in `site_spacks[]` (the
same list is in `candidates[]`). They are probed in this order, and each one
must have `bin/spack`:

1. `JARVIS_SITE_SPACKS`, an `os.pathsep`-separated list a site sets;
2. `<dir of JARVIS_RESOURCE_GRAPH>/spack`, a Spack the site keeps next to
   its published resource graph;
3. the Spack behind each Spack module tree (`<root>/share/spack/lmod` or
   `<root>/share/spack/modules`) on the login `MODULEPATH`, which is how a
   site publishes the software it built with Spack;
4. the well-known locations `/opt/spack`, `/usr/local/spack`,
   `/opt/apps/spack`, `/apps/spack`, `/sw/spack`, `/shared/spack` and
   `~/spack`;
5. a `spack` next to a broken `JARVIS_SPACK_ROOT` or `SPACK_ROOT`.

| Field of a `site_spacks` entry | Meaning |
|--------------------------------|---------|
| `id` | `spack-1`, `spack-2`, … |
| `root`, `constraint` | the checkout's absolute path (the value to answer with) |
| `version` | the release read from `lib/spack/spack/__init__.py` (nothing is run), or `null` |
| `executable` | `<root>/bin/spack` |
| `source` | `JARVIS_SITE_SPACKS`, `resource_graph_site`, `site_modules`, `well_known`, `JARVIS_SPACK_ROOT_sibling` or `SPACK_ROOT_sibling` |
| `use` | the environment setting that selects it (`JARVIS_SPACK_ROOT=<root>`) |
| `prepare` | the command that makes a JARVIS Spack chained to it (`jarvis spack prepare --site_spack <root>`, see [spack.md](spack.md)) |

`site_spacks` is empty when nothing was found. The question then asks for a
root, and any directory with `bin/spack` is accepted. Answer like any other
issue:

```json
{"sha256:9c…": {"constraint": "/opt/spack", "answered_by": "jaime"}}
```

An answer without `bin/spack` is refused. The answer is recorded as the site
decision `spack` in `decisions.yaml` and becomes `JARVIS_SPACK_ROOT` for that
process, so the install, the run's `spack load` and the provenance record all
use it. A shared site Spack is usually read-only, and Spack cannot run from a
root whose site scope (`etc/spack`) or install tree (`opt/spack`) this user
cannot write. When the answer is such a root, JARVIS keeps the answer and
uses its own Spack instead: `<site home>/spacks/<release>-<digest>`, where
the site home is `JARVIS_SITE_HOME`, else `~/.ppi-jarvis/site` when
`JARVIS_RESOURCE_GRAPH` names a site graph (never that graph's directory),
else `JARVIS_ROOT`, else `~/.ppi-jarvis`. It prepares that root once, as
`jarvis spack prepare --site_spack <answer>` would, with the answer as its
upstream, so find-first reuses what the site built. When the root's own
install tree or bootstrap store would make Spack's sbang line too long, both
live under `~/.jarvis-spack/<digest>` (see
[The install tree](spack.md#the-install-tree)).
Concurrent installs wait
on one lock, and later ones find `site-prep.json` and skip the work. An
`ambiguous_compiler` question from that preparation is raised like any other
install issue. A later run replays it (`applied_decisions[].source:
decisions_file`). When the set of candidates changes, for example a new
checkout appears, the question gets a new `issue_id`. The old answer is then
listed in `stale_decisions` and offered as `previous_answer`, with
`supersedes` naming the old issue. A caller that prefers a prepared JARVIS
Spack runs the entry's `prepare` command inside a job and answers with the
prepared root. [`jarvis sched info +json`](sched.md) reports the same issue
without a pipeline.

A refusal from that preparation (`spack_compiler_find_failed`, say; see
[spack.md](spack.md#refusals)) is written to `issues.jsonl` too. It keeps
its `kind`, `issue_id`, message and details, and adds
`refusal_schema: jarvis.issue.v1`, `stage: spack_site_prep`,
`answerable: false`, `host` and `paths`. The install exits `5`, and its
document carries `refused: true` and the original refusal as `refusal`. A
typed refusal raised by any installer lands there the same way, with
`stage: <method>_install`. The preparation's Spack commands, the compiler
probe and the health check have no time limit; they are watched for stalls
instead (see
[Long commands and stalls](spack.md#long-commands-and-stalls)).

`JARVIS_SPACK_CONFIG=<dir>` (or `JARVIS_SPACK_ROOT`) turns on
`SPACK_DISABLE_LOCAL_CONFIG=1`, so Spack reads no user or system
configuration. Put site configuration in `<root>/etc/spack` (see above).

### Site copies before a Spack build (`site_copy`)

Before JARVIS plans a Spack build of a package, it looks for copies the site
already has of the package itself (the root name of `install_query`, any
version):

- **Modules.** In a login shell (where `module` is defined), JARVIS reads
  the module system's own record of every module: with Lmod, `$LMOD_DIR/spider
  -o jsonSoftwarePage $MODULEPATH`; with Environment Modules (4.5 and later),
  `module avail --json`. Each record gives the module's package name, its
  version, its full name, its module file and the modules to load first
  (Lmod's `parent`, Modules' `via`). A module is a copy of `<name>` only when
  the package name it records is `<name>`: on a site whose MODULEPATH holds
  both a Spack Lmod root and a hierarchy directory inside it,
  `openmpi/5.0.5-cphqvsy/gcc/11.4.0/adios2/2.10.2-sf7srjv` is recorded as
  package `…/adios2` and is not an openmpi copy. A module file reached by
  several names is one copy (the shortest name, with what it needs loaded
  first). `module show` gives what the module loads and its install prefix.
  Each copy's `identity` says where its name and version came from
  (`module_system_record`, with the command, package and version). Only
  when there is no record (an older or Tcl-only module system, or a record
  that does not parse) are `module -t avail <name>`, Lmod's `module -t
  spider <name>` and `module spider <module>` used and the package and
  version parsed from the module name; those copies say
  `parsed_from_module_path`, and the search says why.
- **Site Spacks.** Every site Spack JARVIS finds (those under the site home
  and the JARVIS root are JARVIS's own and are skipped): `spack find --json
  <name>` and `spack find -d --format '{hash} {name} {version} {prefix}'`.
  A module that a site Spack wrote, with the same install prefix or hash, is
  one copy: the module, with that Spack record's variants, dependencies and
  MPI.
- **The resource graph.** Its `software:` section lists copies the person
  confirmed for the site, as `{name, version, label, modules, modulepath,
  prefix, variants, implies: {mpi: ...}, basis}`. `jarvis rg build` keeps
  the section.

When at least one copy is found, JARVIS raises an answerable `site_copy`
issue, "use the site's copy or build with Spack", and does not plan that
package with Spack in this run. The issue (`scope: package`, `package`: the
Spack name, `schema_site_copies: jarvis.site-copies.v1`) carries `needs`
(the query's versions, variants, compiler, MPI and `^` dependencies, the
root's repo `namespace`, and the site's recorded MPI), `searched[]` (every
command run and what it found), `pkg_ids`, `recommended`,
`recommendation_reason` and `candidates[]`. Each site candidate has `id`
(`site-1`, ...), `constraint` (`module:<module>`, `spack:/<hash7>` or
`graph:<name>@<version>`), `label`, `version`, `modules` (in load order),
`implies` (`mpi`, `loads`, `load_first`, `depends_on`), `prefix`, `fits`,
`why` and `does`. Where they are known it also has `module_dir`,
`module_file`, `spack_root`, `spack_hash`, `namespace` (the Spack repo that
built it), `compiler` and `flavor`. The last candidate is always
`{id: spack_build, constraint: spack}`.

The Spack name is the query's root read the way Spack reads it: an optional
repo namespace, then the package name. So
`semba.semba-fdtd@2026.12.01 build_type=Debug` searches for `semba-fdtd`
(`spack find --json semba-fdtd`, modules named `semba-fdtd`), and finds
copies from any repo. A Spack copy built from another repo than the one
the query names doesn't fit; a copy whose repo is not recorded (a module)
is not held against it.

A copy fits when its version satisfies the query's versions (Spack rules:
`3.3` matches 3.3.0, `=3.3` is exact, `4:5` is a range), it has the variants
the query names, its MPI is the one the query names (`^openmpi@5:`), and its
`^` dependencies match. Without an MPI in the query, the copy's MPI must be
the site's recorded MPI (`decisions.yaml` site `mpi`, same name and version,
and the same prefix when both are known). A module copy whose variants are
unknown doesn't fit a query that names variants. `recommended` is the best
fitting copy: one from the resource graph first, then a module, then a site
Spack install, newest version first. When no copy fits, `recommended` is
`spack_build`, and `recommendation_reason` says why each copy doesn't fit.

The answer is a candidate `id` or `constraint` (a site-copy choice id such
as `spack:/<hash>`, `module:<name>`, or `graph:<name>@<ver>`; these are
choice ids for `answers.json` and `decisions.yaml`, not `install_query`
values). It is recorded per package
in `decisions.yaml`, with `candidate_id`, the `needs` it answered and the
chosen copy, and later runs replay it without searching again. A changed
query or site MPI makes a new question, which carries `supersedes`. Choosing
a site copy sets the package's `install_method: site` (below). Choosing
`spack` keeps the Spack path. `jarvis ppl install --forget <package>` (or
the chosen `constraint`) forgets the answer, resets a saved pipeline's
choice, and asks again.

JARVIS's own builds are not site copies. A found install whose hash is a
root of the pipeline's `spack.lock` (`JARVIS_SPACK_ENV_DIR`, or
`<pipeline shared>/spack-env`), or a root in the last install's
`install-record.json` (`packages.*.lock_hash`, `spack_env.roots`), is what
JARVIS built for this pipeline, for example into a site Spack it was told to
use. Nothing is asked about it. The report's `site_copies.packages` entry
has `status: own_build`, with `hash`, `spack_root` and `recorded_in` (the
file that records the hash), and the package stays on the Spack path, so a
check after an install finds it installed.

When nothing is found, nothing is asked. The install report's
`site_copies.facts[]` holds a `site_copy_none` fact (`answerable: false`,
`fact: true`, `method: spack`, `searched[]`), and the Spack path runs as
before. A later `not_installed` for the package carries the fact as its
evidence.

When copies are found but each is known to be another build (another
variant, version, hash, repo or MPI, each read from the copy itself),
nothing is asked either. `site_copies.facts[]` holds a `site_copy_mismatch`
fact (`answerable: false`, `fact: true`, `method: spack`). Its question
says the site has the package but not the one asked for, names each copy
with its variants and hash and why it doesn't fit, and says the query is
not installed here and JARVIS installs it with Spack. `installed[]` lists
each copy (`label`, `source`, `version`, `namespace`, `spack_hash`,
`spack_root`, `modules`, `variants`, `why`). The package's
`site_copies.packages` entry has `status: mismatch`, and the Spack path
runs. A copy whose fit can't be read, such as a module whose variants are
unknown or a copy that doesn't load, keeps the `site_copy` question.

An earlier JARVIS stopped the Spack name at the first dot, so it filed a
namespaced query's answers and costs under the repo namespace (`semba`).
These are still read: a `site_copy` answer for the same query is re-filed
under the package name (the log says so), a placement answer is used with
`decision_filed_under` on its item, and a check or build time the package
name lacks is used with a basis that names the old key.

The search runs once per package and query, on the host that plans the
Spack install. A fresh env capture (a load after an install) and a plan-only
run search nothing. `install_site_search: false` in a package's config, or
`JARVIS_SITE_COPIES=off`, turns the search off.

#### A broken Spack

A Spack can fail for reasons that have nothing to do with the package. For
example, a repo listed in the person's `~/.spack/repos.yaml` with an invalid
package directory breaks the provider index. Then every `spack load /<hash>`
and every concretize fails, while `spack find` still works. So before JARVIS
offers copies from a site Spack, loads one, or plans a build with a Spack,
it runs `spack providers mpi` once with that Spack. That command builds the
provider index of every configured repo and needs no package.

When that fails, JARVIS returns a `failure` record (`stage:
spack_health`, exit `6`; see [Install failures](#install-failures)) with
the Spack (`spack_root`), the command, its exit code and full output, the
config variables in effect (`config_env`), and the Spack's config scope
directories (`paths.scopes`: `defaults`, `site`, `user`, `system`). It uses
nothing from that Spack while the check fails: a package whose site copy
search needed it is `status: failed`, `blocked_by: spack_health`. JARVIS
does not work around the failure or edit the person's `~/.spack`.

Every Spack command JARVIS runs inherits its environment, so Spack's own
variables are the levers: `SPACK_DISABLE_LOCAL_CONFIG=1` (leave out the user
and system scopes), `SPACK_USER_CONFIG_PATH` (another user scope, such as a
copy without a broken repo), and `SPACK_SYSTEM_CONFIG_PATH`. So are
JARVIS's `JARVIS_SPACK_ROOT` and `JARVIS_SITE_SPACKS`. In an install job,
`scheduler.install.pre_cmds` can export them. The check is cached per Spack
and per value of those variables, so a changed variable is checked again. A
check that can't run (a timeout, a missing executable) is not judged.
`JARVIS_SPACK_HEALTH=off` turns it off. Answers recorded for the
`spack_broken` question of 1.9.8 to 1.9.11 are no longer read.

#### The `site` install method

A `site` package builds nothing. Its check and its install load the copy in
a login shell (`module use` of its `modulepath`, `module load` of its
`modules` in order, or `spack load --sh /<hash>` with the site Spack for a
Spack copy without modules). What that changes goes on the pipeline's env:
path lists are prepended, other variables are set. So the package's run sees
the modules. Every install method puts its loads on the pipeline's env the
same way, so one package's path lists (`PYTHONPATH`, `LD_LIBRARY_PATH`,
`SPACK_LOADED_HASHES`, ...) never replace another's. Before the install
groups run, JARVIS loads each `site`
package's copy once. A Spack copy's Spack is checked first (see
[A broken Spack](#a-broken-spack)).

A copy that doesn't load, or whose prefix is gone, is a `failure` record
(`stage: site_copy_load`, exit `6`; see [Install failures](#install-failures)),
and the package is held. It carries the load's command (for example
`bash -lc 'module use X && module load A B'`, or `spack load /<hash>` with
the site Spack for a Spack copy), its exit code, its full output,
`failing_kind` (`module` or `spack`, matching the copy), `load_step`, and
the copy (`site`). The recorded `site_copy` choice stays until
`jarvis ppl install --forget <package>` forgets it; then the `site_copy`
question is asked again. When the pipeline config sets the copy
(`install_modules`), change the package's `install_modules` or
`install_method`.

A package can also name its modules directly:

```yaml
- pkg_type: builtin.ior
  install_method: site
  install_modules: "openmpi/5.0.5 ior/3.3.0"
  install_modulepath: /opt/site/modules   # optional, `module use`d first
```

### Package Spack repos (`install_repos`)

A package can ship its own Spack recipes. `install_repos` is a list of Spack
repo directories (each holding a `repo.yaml`). Relative entries are relative to
the package's directory, and `~` and `${VAR}` are expanded:

```yaml
pkgs:
  - pkg_type: clio.xcompact3d
    install_method: spack
    install_query: xcompact3d@5.0
    install_repos: [spack]        # <clio repo>/xcompact3d/spack/repo.yaml
```

The repos never touch the user's or the site's Spack configuration. There is
no `spack repo add`. Instead:

- The pipeline environment's `spack.yaml` lists them under `spack: repos:`,
  so `concretize` and `install` see them. A change in the repos counts as a
  change in the environment and triggers a re-concretize.
- For commands outside the environment (`spec`, `find`, `load`), JARVIS
  writes a config scope `<install dir>/spack-scope/repos.yaml` and passes it
  as `spack -C <scope>`.
- `install-record.json` records the absolute paths (`spack_repos`) and the
  scope (`spack_scope`).

A missing directory, or one without `repo.yaml`, is an error before Spack
runs.

### Per-pipeline Spack environment

Each pipeline owns an anonymous Spack environment at
`<pipeline_shared_dir>/spack-env/`. It lives in the pipeline's persistent
shared directory, not an execution's, so the lock an install job writes is the
one later run jobs load:

```yaml
# <pipeline_shared_dir>/spack-env/spack.yaml (generated)
spack:
  specs:
  - xcompact3d ^openmpi/abc1234     # each package's resolved spec, in order
  view: false
  concretizer:
    reuse: true                     # keep installed, upstream and external nodes
    unify: false                    # each root concretizes as the planner resolved it
```

When something is missing, or the lock was concretized from different specs,
an install runs `spack -e <dir> concretize -f` and then `spack -e <dir>
install --fail-fast`. `spack.lock` is the install record. Its root hashes are
stored as each package's `lock_hash`, its path and `sha256` go into
`install-record.json → spack_env`, and a copy is saved as
`<install dir>/spack.lock` for that execution. If nothing is missing and the
lock matches the specs, Spack is not run again, and a run only does
`spack load /<lock hash>`. The environment is built only when every package
resolved. If any package needs a decision, nothing is built until it's
answered. `JARVIS_SPACK_ENV=off` falls back to one `spack install
<spec>` per package, with no lock.

#### Shared environments (`JARVIS_SPACK_ENV_DIR`)

Set `JARVIS_SPACK_ENV_DIR=<dir>` to use `<dir>` in place of
`<pipeline_shared_dir>/spack-env`. The check, the install and a run's load all
use it, so several pipelines with the same packages can share one environment
and one lock. For example, a caller can key the directory on the package
digests (`<site home>/jarvis-cd/spack-envs/<sha256 of the sorted package
digests>`). Set it on the submitting process, as with `JARVIS_INSTALL_ON_LOAD`.
The job inherits it.

`JARVIS_INSTALL_ENV_DIR=<dir>` does the same for the pip venvs and conda envs:
they go to `<dir>/<method>/<install_env or env>` in place of the JARVIS root's
`envs`, so a caller that gives each job its own JARVIS root still has the
install job's env in the run.

Every environment operation holds a `flock` on `<dir>/.jarvis-env.lock`:

- An install holds it **exclusively** around the manifest write, `concretize`,
  `install`, and reading and copying `spack.lock`.
- A check, or a load that only reads the lock, holds it **shared**.

A second install that finds the lock held logs `waiting for
<dir>/.jarvis-env.lock` to `install.log` and reports `phase:
waiting_env_lock`. It blocks until the holder finishes. It then re-runs `spack
spec --json` for the packages it saw as missing. If the holder built them and the
lock matches its specs, it reuses the lock (`lock_hash`) and makes no `spack
-e` call. If the specs differ, it re-concretizes the shared environment in
turn. Put the directory on a file system that honours `flock` across nodes;
Linux NFS clients map it to NFS byte-range locks.

### MPI selection

After loading, the installer exports the MPI that the packages resolved to.
That is the answered `ambiguous_provider` decision, the single installed
candidate, or the query's own `^mpi`:

| Variable | Example (a site Open MPI 5.0.5) |
|----------|---------------------------------|
| `JARVIS_MPI_NAME` | `openmpi` |
| `JARVIS_MPI_SPEC` | `openmpi@5.0.5/abc1234` |
| `JARVIS_MPI_TYPE` | `openmpi` (also `mpich`, `intel_mpi`, `cray_mpich`) |
| `JARVIS_MPI_PREFIX` | `/opt/site/openmpi-5.0.5` |

`<prefix>/bin` is also put first on `PATH`, because `spack load` does not
add externals such as a site MPI. Every `MpiExecInfo` launch then uses that
MPI:

- `JARVIS_MPI_TYPE` picks the launcher class without probing `mpiexec
  --version`.
- When the pipeline sets no `mpi_cmd`, the launcher is
  `<prefix>/bin/mpiexec`.
- For Open MPI, `--prefix <prefix>` is passed with the package's
  `--hostfile`, so daemons that `mpirun` starts over ssh find the same
  install on the other nodes. This is what an Open MPI built without Slurm
  (such as Ares's 5.0.5) needs.

Nothing is exported when no package uses MPI or packages resolved to
different MPIs. In that case the launcher falls back to detecting the
`mpiexec` on `PATH`. An explicit `mpi_cmd` still wins.

### `jarvis ppl install`

```bash
jarvis ppl install +check +json                 # installed vs missing, no builds
jarvis ppl install +json                        # build what is missing
jarvis ppl install --answers answers.json +json # apply answers, then build
jarvis ppl install yaml pipeline.yaml +check    # a YAML instead of the current pipeline
jarvis ppl install +submit +json                # the same, as a 1-node scheduler job
jarvis ppl install +allow_local +json           # build on this host outside an allocation
jarvis ppl install --forget mpi +json           # forget a recorded answer, then ask again
```

With `+json`, stdout carries exactly one JSON document: the install report,
or with `+submit` the `jarvis.execution.handle.v1` handle. Submit progress
lines (job description path, hostfile, the submit command) go to stderr.

`--forget <selector>` removes recorded answers from `decisions.yaml` and
prints a `jarvis.install-forget.v1` document with `decisions_path`,
`forgotten[]` (each with `selector` and `forgotten_at`) and `remaining[]`.
It only forgets; with `+check` or `+submit` it then continues, and the
report carries the forget document as `forgotten`. The selector is one of:

- `all`;
- an `issue_id`, or a prefix of at least 8 hex digits (`rekeyed_from`
  matches too);
- a site subject: `mpi`, `compiler`, `spack`, or an install placement
  subject such as `install_placement.check` (which also forgets the older
  per-class `install_placement.check.short` / `.long` entries; see
  [scheduler.md → Install placement](scheduler.md#install-placement-where-checks-and-builds-run));
- a package name;
- a recorded `constraint`, `candidate_id` or `candidate_key`.

A selector that matches nothing refuses with `decision_not_found` (exit 5),
whose `details.recorded` lists what is recorded, and nothing is removed. The
next `ppl install +check` asks the question again. Forgetting a `site_copy`
answer also resets the pipeline's saved choice (its `install_method` goes
back to `spack`), listed as `site_copy_reset`.

The final stdout line with `+json` is a `jarvis.install-report.v1` document:
`mode`, `satisfied`, per-installer `status`/`packages`, `issues`,
`issues_path`, `log`, `record_path`, `exit_code`, and the decision fields
`applied_decisions`, `stale_decisions`, `open_issues`, `decisions_path`,
`last_install` (`+check` only) and
`answer_with` (see [Decision provenance](#decision-provenance)). With `+json`,
stdout carries only the document; logs and Spack output go to stderr. The exit code is `0`
when everything is satisfied, `3` when a decision is needed or `+check`
found missing packages, `4` when a build was refused because it would run
outside a scheduler allocation, `6` when Spack itself failed (the report
then has `failed: true` and `failures[]`, the typed issues' `issue_id`s; see
[Install failures](#install-failures)), and `1` on other errors.
Installers other than Spack report `unchecked` under `+check`.

Without `+submit` or `+allow_local`, `ppl install` refuses to build, run
`spack install` or concretize the Spack environment unless it already runs
inside an allocation (`SLURM_JOB_ID`, `PBS_JOBID`, `LSB_JOBID` or
`FLUX_JOB_ID`). This keeps builds off site login nodes. Nothing is refused
when everything is already installed. For a pipeline with a `scheduler:`
block, `ppl install` and `ppl install +check` outside an allocation run no
Spack command at all: they answer from the last full check's
`install-check.json`, or raise `install_unchecked` (exit 3) / refuse (exit 4)
when there is none. Where the site's install placement is `login_limited`
they run the full check (and an allowed build) on the submitting host
instead, niced and bounded, and while no placement is chosen they ask an
`install_placement` question (exit 3). See
[scheduler.md → Install placement](scheduler.md#install-placement-where-checks-and-builds-run),
[scheduler.md → Light checks](scheduler.md#light-checks-on-the-submitting-host) and
[scheduler.md → Login nodes](scheduler.md#login-nodes-no-builds-outside-an-allocation).

`ppl load` and `ppl run yaml` still run the install phase on load. Set
`JARVIS_INSTALL_ON_LOAD` to `install` (default), `check` (verify, exit 3 when
something is missing) or `skip`. With `install`, the same refusal (exit 4)
applies when a scheduler client (`sbatch`, `qsub`, `bsub`, `flux`) is on
`PATH`. A scheduled pipeline's load outside an allocation instead defers the
check to the job (`activation.method: deferred`), and exits 3 only for
questions the record already holds. Set `JARVIS_ALLOW_LOCAL_BUILD=1` to opt
in to local Spack work.

## Example Files

### Basic Example

```yaml
config:
  name: ior_scaling_test
  env: hpc_env
  pkgs:
    - pkg_type: builtin.ior
      pkg_name: ior
      nprocs: 4
      block: 1G
      xfer: 1M

vars:
  ior.nprocs: [1, 2, 4, 8, 16]
  ior.block: [512M, 1G, 2G, 4G]

loop:
  - [ior.nprocs]
  - [ior.block]

repeat: 3

output: "${HOME}/ior_results"
```

This example:
- Varies `nprocs` independently (5 values)
- Varies `block` independently (4 values)
- Creates 5 x 4 = 20 unique configurations
- Runs each configuration 3 times
- Total: 60 runs

### Spark KMeans Example

```yaml
config:
  name: mm_kmeans_spark
  env: mega_mmap
  pkgs:
    - pkg_type: spark_cluster
      pkg_name: spark_cluster
      num_nodes: 1
    - pkg_type: mm_kmeans_df
      pkg_name: mm_kmeans_df
      path: ${HOME}/mm_data/parquet/kmeans.parquet
      window_size: 4g
      df_size: 4g
      nprocs: 1
      ppn: 16
      type: parquet
      k: 1000
    - pkg_type: mm_kmeans
      pkg_name: mm_kmeans
      path: ${HOME}/mm_data/parquet/*
      window_size: 30g
      api: spark
      max_iter: 4
      k: 8
      do_dbg: False
      dbg_port: 4001

vars:
  mm_kmeans_df.window_size: [16m, 64m, 128m, 1g, 2g, 4g]
  mm_kmeans_df.df_size: [16m, 64m, 128m, 1g, 2g, 4g]
  spark_cluster.num_nodes: [4]

loop:
  - [mm_kmeans_df.window_size, mm_kmeans_df.df_size]
  - [spark_cluster.num_nodes]

repeat: 1

output: "${SHARED_DIR}/output_multi"
```

This example:
- Varies `window_size` and `df_size` **together** (they change in lockstep)
- Varies `num_nodes` independently
- Creates 6 configurations (from the zipped window_size/df_size pairs)
- Runs each configuration 1 time
- Total: 6 runs

The resulting test cases are:
| window_size | df_size | num_nodes |
|-------------|---------|-----------|
| 16m         | 16m     | 4         |
| 64m         | 64m     | 4         |
| 128m        | 128m    | 4         |
| 1g          | 1g      | 4         |
| 2g          | 2g      | 4         |
| 4g          | 4g      | 4         |

## Variables and Loop

### Variable Naming

Variables use one of two prefixes:

- `pkg_name.var_name` — set `var_name` on the matching package.
  - `pkg_name` must match the `pkg_name` field of a package in the config
  - `var_name` is any configuration parameter that package accepts
- `scheduler.var_name` — set `var_name` on this iteration's scheduler
  block. See [Scheduler Variables](#scheduler-variables) below.

### Loop Groups

Loop groups define iteration patterns:

```yaml
loop:
  - [var_a, var_b]     # Group 1: var_a and var_b change together
  - [var_c]            # Group 2: var_c changes independently
  - [var_d, var_e]     # Group 3: var_d and var_e change together
```

**Rules:**
1. Variables in the same group must have the same number of values
2. Groups are combined using cartesian product
3. Within a group, variables are zipped (paired by index)

### Example: Complex Loop

```yaml
vars:
  pkg_a.x: [1, 2, 3]
  pkg_a.y: [10, 20, 30]
  pkg_b.z: [100, 200]
  pkg_c.w: [a, b]

loop:
  - [pkg_a.x, pkg_a.y]  # 3 combinations (zipped)
  - [pkg_b.z]           # 2 combinations
  - [pkg_c.w]           # 2 combinations
```

Total combinations: 3 x 2 x 2 = 12

### Scheduler Variables

Variables prefixed with `scheduler.` are applied to this iteration's
scheduler block instead of a package. This is the right way to sweep
node counts, partitions, time limits, or anything else the scheduler
understands (see [scheduler.md](scheduler.md) for the SLURM key list).

The effective scheduler for each iteration is built by merging, in
order:

1. The test's top-level `scheduler:` block (defaults / template).
2. Any `scheduler:` block nested inside `config:` (per-test override).
3. The `scheduler.*` values from this combination's `vars:`.

When the merged block exists, the iteration is submitted as its own
job and waited on through PSI/J; the test runner blocks on each job before
collecting stats and moving on.

#### Example: Scaling Sweep

```yaml
scheduler:
  name: slurm
  partition: compute
  time: "00:30:00"
  ntasks_per_node: 16
  # stdout/stderr default to each iteration's execution directory;
  # PSI/J writes exact paths, so %j patterns are refused

config:
  name: ior_scaling
  pkgs:
    - pkg_type: builtin.ior
      pkg_name: ior
      block: 1G
      xfer: 1M

vars:
  scheduler.nodes: [1, 2, 4, 8, 16]
  ior.nprocs:     [16, 32, 64, 128, 256]

loop:
  - [scheduler.nodes, ior.nprocs]   # zipped: nodes * 16 procs

repeat: 3
output: "${HOME}/ior_scaling_results"
```

This sweeps a 5-point scaling curve. Each iteration submits its own
SLURM job with the matching `--nodes=...`, inheriting `partition`,
`time`, `ntasks_per_node`, etc. from the top-level template.

## Launcher Overrides

The `config:` block is loaded as an ordinary pipeline, so it accepts
the same top-level launcher-override keys a regular pipeline does —
`ssh_cmd`, `pssh_cmd`, and `mpi_cmd`. Place them **inside `config:`**
(not at the test's top level), and every iteration generated from the
test inherits them:

```yaml
config:
  name: ior_sweep
  ssh_cmd:  "env -u LD_LIBRARY_PATH ssh"   # host openssh, not conda's
  pssh_cmd: "env -u LD_LIBRARY_PATH ssh"
  mpi_cmd:  "mpiexec"
  pkgs:
    - pkg_type: builtin.ior
      pkg_name: ior

vars:
  ior.nprocs: [1, 2, 4, 8, 16]
loop:
  - [ior.nprocs]
repeat: 3
output: "${HOME}/ior_results"
```

These swap the SSH / parallel-SSH / MPI launchers without modifying
any package. The canonical use is `env -u LD_LIBRARY_PATH ssh`, which
keeps a conda environment's `libcrypto` out of the host `ssh` (an ABI
mismatch otherwise makes `ssh` exit 255 before forwarding the remote
command). See [shell.md → Launcher Overrides](shell.md#launcher-overrides)
for the full mechanism and the per-MPI-backend bootstrap forwarding.

When a Spack install chose the MPI, `JARVIS_MPI_*` select the launcher
without an `mpi_cmd`; see [MPI selection](#mpi-selection).

## Output and Statistics

### Output Directory

Results are written to the specified output directory:
- `results.csv` - CSV file with all results (easy to import into Excel/pandas)
- `results.yaml` - YAML file with full result details

### CSV Format

The CSV file contains columns for:
1. `run_idx` - Sequential run number
2. `combination_idx` - Index of the parameter combination
3. `repeat_idx` - Repeat index (0 to repeat-1)
4. `status` - Success or failed
5. `runtime` - Execution time in seconds
6. All variable values (one column per variable)
7. All collected statistics (from `_get_stat()`)
8. `error` - Error message if failed

### YAML Format

The YAML file contains the complete test configuration and results:

```yaml
test_name: my_experiment
total_runs: 60
variables:
  ior.nprocs: [1, 2, 4, 8, 16]
  ior.block: [512M, 1G, 2G, 4G]
loop:
  - [ior.nprocs]
  - [ior.block]
repeat: 3
results:
  - combination_idx: 0
    repeat_idx: 0
    variables:
      ior.nprocs: 1
      ior.block: 512M
    status: success
    runtime: 45.2
    start_time: "2024-01-15T10:30:00"
    end_time: "2024-01-15T10:30:45"
    stats:
      ior.throughput: 1200.5
      ior.latency: 0.5
  # ... more results
```

## CLI Commands

### Loading a Pipeline Test

```bash
# Load a pipeline test (auto-detected from YAML structure)
jarvis ppl load yaml /path/to/test.yaml

# This outputs:
# Loaded pipeline test: my_experiment
#   Total combinations: 20
#   Repeat count: 3
#   Total runs: 60
# Run with 'jarvis ppl run' to execute the test
```

### Running a Pipeline Test

```bash
# Run a previously loaded test
jarvis ppl run

# Or load and run in one command
jarvis ppl run yaml /path/to/test.yaml
```

### Auto-Detection

The system automatically detects whether a YAML file is a pipeline test or a regular pipeline:

- **Pipeline Test**: Has a `config` section plus `vars`, `loop`, `repeat`, or `output`
- **Regular Pipeline**: Has `name` or `pkgs` at the top level

This means you can use the same commands for both:

```bash
# Both work the same way:
jarvis ppl load yaml regular_pipeline.yaml
jarvis ppl load yaml pipeline_test.yaml
```

## Resume and Progress

### Incremental CSV Logging

Pipeline test results are written to CSV incrementally after each run completes. This means that if a long-running test crashes or is interrupted mid-way, all completed results are preserved in `results.csv`.

### Resuming a Test

To resume an interrupted test, simply re-run the same command:

```bash
jarvis ppl run yaml /path/to/test.yaml
```

The test runner will:
1. Check for an existing `results.csv` in the output directory
2. Load any previously completed results
3. Skip runs that are already done
4. Continue from the next incomplete run

When resuming, you'll see output like:

```
Resuming pipeline test: my_experiment
  Found 15/60 completed runs, resuming from run 16
```

### Progress Output

During execution, the test runner prints progress information for each run:

```
Run 16/60: Combination 6, Repeat 1 (44 remaining)
  Parameters: ior.nprocs=4, ior.block=2G
  Status: success, Runtime: 45.20s
```

This includes:
- Current run number and total
- Combination and repeat indices
- Number of remaining runs
- Parameter values for the current run
- Result status and runtime after completion

### Notes

- The YAML results file (`results.yaml`) is written once at the end of all runs
- If the CSV has more rows than the test's total runs (e.g., the test configuration changed), the test starts fresh
- Resume works by matching run count, so the test configuration (vars, loop, repeat) should remain the same between runs

## Custom Statistics

Packages can define custom statistics by implementing the `_get_stat()` method:

```python
class MyBenchmark(Application):
    def _get_stat(self, stat_dict):
        """
        Get statistics from the application.

        :param stat_dict: A dictionary to populate with statistics.
        :return: None
        """
        # Parse output for results
        output = self.exec.stdout.get('localhost', '')

        # Extract throughput
        if 'throughput' in output:
            throughput = self._parse_throughput(output)
            stat_dict[f'{self.pkg_id}.throughput'] = throughput

        # Record runtime
        stat_dict[f'{self.pkg_id}.runtime'] = self.runtime
```

### YCSB Example

```python
class Ycsb(Application):
    def _get_stat(self, stat_dict):
        """
        Get statistics from the YCSB benchmark.

        :param stat_dict: A dictionary of statistics.
        :return: None
        """
        output = self.exec.stdout['localhost']

        # Extract throughput from YCSB output
        if 'throughput(ops/sec)' in output:
            match = re.search(r'throughput\(ops\/sec\): ([0-9.]+)', output)
            if match:
                throughput = match.group(1)
                stat_dict[f'{self.pkg_id}.throughput'] = throughput

        # Record runtime
        stat_dict[f'{self.pkg_id}.runtime'] = self.start_time
```

### Best Practices for Statistics

1. **Prefix with package ID**: Use `f'{self.pkg_id}.stat_name'` to avoid conflicts
2. **Convert to appropriate types**: Store numbers as numbers, not strings
3. **Handle missing data**: Check for existence before parsing
4. **Store timing information**: Include start/end times and runtime
5. **Parse structured output**: Use regex or structured parsing for reliability

### Common Statistics to Collect

| Statistic Type | Example Key | Description |
|---------------|-------------|-------------|
| Throughput | `pkg.throughput` | Operations per second |
| Bandwidth | `pkg.bandwidth` | Data transfer rate (MB/s) |
| Latency | `pkg.latency_avg` | Average latency (ms) |
| IOPS | `pkg.iops` | I/O operations per second |
| Runtime | `pkg.runtime` | Execution time (seconds) |
| Memory | `pkg.memory_peak` | Peak memory usage (MB) |
| Error Rate | `pkg.error_rate` | Percentage of failures |

## Scheduling

Pipeline tests integrate with the batch scheduler (any PSI/J executor) in two
mutually exclusive modes, selected automatically by whether `vars:`
contains any `scheduler.*` entries. Both are introduced under
[scheduler (optional)](#scheduler-optional) above; this section
summarizes them and points at the full reference.

### Mode A — one job wraps the whole test

No `scheduler.*` vars. A top-level `scheduler:` block wraps **every**
combination and repeat in a single allocation. The PSI/J job's
entry builds a hostfile from the allocation, then runs
`jarvis ppl run yaml <test>` once so all iterations reuse the same
nodes sequentially.

```bash
jarvis ppl submit path/to/test.yaml          # writes + submits through PSI/J
jarvis ppl submit path/to/test.yaml +no_submit   # job description only
```

The job description is written to `<test_shared_dir>/psij-job.json`.

### Mode B — one job per iteration

Any `scheduler.<key>` entry in `vars:` flips the test into
per-iteration submission. The effective scheduler for each iteration is
merged in order:

```
top-level scheduler  ⊕  config.scheduler (if any)  ⊕  scheduler.* vars
```

Each iteration is submitted on its own and waited on through PSI/J, so the
test runner **blocks** on each job (capturing its runtime/stats)
before moving to the next. Run these with `jarvis ppl run yaml
<test>`; `jarvis ppl submit` is rejected in this mode because wrapping
a per-iteration template in one job would freeze the swept values.

This is the natural way to drive scaling sweeps (node count,
partition, time limit, ...) — see
[Scheduler Variables](#scheduler-variables) for a worked scaling
example.

### Reference

See **[scheduler.md](scheduler.md)** for: the full SLURM key table
(`nodes`, `ntasks_per_node`, `partition`, `time`, `gres`, ...),
pass-through of arbitrary `--flag=value` directives, `pre_cmds` /
`post_cmds` hooks, the hostname `suffix:` (secondary-NIC) feature, and
how the allocation-built hostfile flows back into every package via
`self.hostfile`.

## Combined Example: SLURM + Spack + Multiple Experiments

The three features above compose. This suite runs **two experiments**
([Multiple Experiments](#multiple-experiments-suite)), each installing
its software with **Spack** ([Installers](#installers)) and submitting
every iteration as its own **SLURM** job ([Scheduling](#scheduling)).
The full file is
[`builtin/pipelines/examples/ior_spack_slurm_suite.yaml`](../builtin/pipelines/examples/ior_spack_slurm_suite.yaml).

```yaml
name: ior_spack_slurm_suite

experiments:
  # Experiment 1: IOR over the POSIX API
  - config:
      name: ior_posix
      base_deploy_mode: spack            # Spack installer for all pkgs
      scheduler:                         # nested -> one SLURM job per iteration
        name: slurm
        job_name: ior_posix
        nodes: 2
        ntasks_per_node: 8
        partition: cpu
        time: "00:30:00"
      pkgs:
        - pkg_type: builtin.ior
          pkg_name: ior
          install_method: spack
          install_query: ior             # the Spack spec
          api: posix
          ppn: 8
          block: 512m
          out: ${HOME}/ior_spack_test/posix.bin
          log: ${HOME}/ior_spack_test/posix.log
          write: true
          read: true
    vars:
      ior.xfer:   ["1m", "4m"]           # I/O size
      ior.nprocs: [8, 16]                # number of MPI processes
    loop:
      - [ior.xfer]
      - [ior.nprocs]
    output: ${HOME}/ior_spack_test/posix_results

  # Experiment 2: IOR over the MPI-IO API (same spack-built binary)
  - config:
      name: ior_mpiio
      base_deploy_mode: spack
      scheduler:
        name: slurm
        job_name: ior_mpiio
        nodes: 2
        ntasks_per_node: 8
        partition: cpu
        time: "00:30:00"
      pkgs:
        - pkg_type: builtin.ior
          pkg_name: ior
          install_method: spack
          install_query: ior
          api: mpiio
          ppn: 8
          block: 512m
          out: ${HOME}/ior_spack_test/mpiio.bin
          log: ${HOME}/ior_spack_test/mpiio.log
          write: true
          read: true
    vars:
      ior.xfer:   ["1m", "4m"]
      ior.nprocs: [8, 16]
    loop:
      - [ior.xfer]
      - [ior.nprocs]
    output: ${HOME}/ior_spack_test/mpiio_results
```

```bash
jarvis ppl run yaml builtin/pipelines/examples/ior_spack_slurm_suite.yaml
```

How the pieces interact:

- **Suite** → the two experiments run in order; each writes its own
  `results.csv` under its `output:` directory.
- **Spack** → before each experiment's pipeline deploys, Jarvis runs
  `spack install ior` and loads its environment. The install is
  idempotent, so the second experiment reuses the first's build.
- **SLURM** → because the `scheduler:` block is **nested inside
  `config:`**, every iteration is submitted as its own job and
  waited on through PSI/J; the runner blocks on each job, records its
  runtime/stats, then continues. (A nested `config.scheduler` is the
  per-iteration form — see [Scheduling](#scheduling). A suite does not
  wrap all experiments in one allocation; scheduling is expressed
  per experiment.)
