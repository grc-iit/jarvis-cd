"""
MPI execution classes for Jarvis shell execution.
"""
import re
from abc import abstractmethod
from typing import Union, List, Dict, Any
from .core_exec import LocalExec
from .exec_info import ExecInfo, MpiExecInfo, ExecType
from ..util.hostfile import Hostfile

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_DOUBLE_QUOTE_SPECIAL = re.compile(r'["$`\\]')


def _env_flags(flag: str, env: Dict[str, Any]) -> List[str]:
    """``flag KEY="VALUE"`` per variable, escaping what double quotes would expand.

    Names no shell can export, such as exported functions (BASH_FUNC_f%%), are skipped.
    """
    flags = []
    for key, val in (env or {}).items():
        if _ENV_NAME.match(str(key)):
            quoted = _DOUBLE_QUOTE_SPECIAL.sub(lambda match: "\\" + match.group(0), str(val))
            flags.append(f'{flag} {key}="{quoted}"')
    return flags


class LocalMpiExec(LocalExec):
    """
    Base class used by all MPI implementations.
    """

    def __init__(self, cmd: Union[str, List[Dict[str, Any]]], exec_info: MpiExecInfo):
        """
        Initialize MPI execution.

        :param cmd: Command to execute with MPI. Can be:
                   - A string: single command
                   - A list of dicts: multiple commands with format:
                     [{'cmd': str, 'nprocs': int, 'disable_preload': bool (optional)}, ...]
                     If 'disable_preload' is True, LD_PRELOAD will be removed for that command
        :param exec_info: MPI execution information
        """
        self.nprocs = exec_info.nprocs
        self.ppn = exec_info.ppn
        self.hostfile = exec_info.hostfile or Hostfile(hosts=['localhost'])
        self.mpi_env = exec_info.env
        self.ssh_port = exec_info.port if exec_info.port else None
        # Pipeline-YAML-level override for the MPI launcher. Defaults
        # to None -> subclass picks "mpiexec".
        self.mpi_cmd = getattr(exec_info, 'mpi_cmd', None)
        # The MPI the Spack installer chose (JARVIS_MPI_PREFIX) supplies
        # the launcher when the pipeline YAML sets no mpi_cmd, so a run
        # never picks up a different mpiexec from PATH.
        self.mpi_prefix = (self.mpi_env or {}).get('JARVIS_MPI_PREFIX') or None
        if not self.mpi_cmd and self.mpi_prefix:
            import os
            launcher = os.path.join(self.mpi_prefix, 'bin', 'mpiexec')
            if os.path.isfile(launcher):
                self.mpi_cmd = launcher
        # Pipeline-YAML-level override for the rsh agent that OpenMPI's
        # prted / MPICH's hydra_pmi_proxy use to spawn remote ranks.
        # Same use case as ssh_cmd (wrap ssh in env -u LD_LIBRARY_PATH
        # so the host openssh links the right libcrypto).
        self.ssh_cmd = getattr(exec_info, 'ssh_cmd', None)

        # Process command format
        if isinstance(cmd, str):
            # Single command format
            self.original_cmd = cmd
            self.cmd_list = None
        else:
            # Multi-command format: list of dicts
            self.cmd_list = self._process_cmd_list(cmd)
            self.original_cmd = None

        # Inside a JARVIS execution, record the launch (launcher and binary
        # realpaths, ldd) and wrap ranks for hostname and /proc maps capture.
        launcher_env = dict(exec_info.basic_env or {})
        self.network = self._apply_launch_network(launcher_env)
        # The site-fact advisories of this launch, on the object, so a
        # package that records its launch (e.g. a service's launch file)
        # carries them top-level, as jarvis's launch.json does.
        site_facts = (self.network or {}).get('site_facts') if isinstance(
            self.network, dict) else None
        self.site_facts = site_facts if isinstance(site_facts, dict) else None
        self.advisories = list((self.network or {}).get('advisories') or []) \
            if isinstance(self.network, dict) else []
        self.launch_json = None
        self.placement = self._resolve_placement()
        self.threads = self._apply_rank_threads()
        self.binding = self._apply_rank_binding()
        if isinstance(self.placement, dict) and self.threads is not None:
            self.placement['threads'] = self.threads
            self.placement['binding'] = self.binding
        self._report_rank_layout()

        from ..core.provenance import capture_launch
        capture_launch(self, cwd=getattr(exec_info, 'cwd', None))

        # Build MPI command
        mpi_cmd = self.mpicmd()

        # Create modified exec_info for LocalExec
        local_info = exec_info.mod(
            env=launcher_env
        )

        super().__init__(mpi_cmd, local_info)

    def _slot_name(self) -> str:
        """``<launcher> on <host>``: the launcher's one exit status is for every rank."""
        import os
        import shlex
        try:
            words = shlex.split(self.cmd or '')
        except ValueError:
            words = (self.cmd or '').split()
        words = [word for word in words if word != 'env' and not _ENV_ASSIGN.match(word)]
        launcher = os.path.basename(words[0]) if words else 'the MPI launcher'
        return f'{launcher} on {super()._slot_name()}'

    #: resource-graph network flavour of this launcher (see util.network)
    network_flavour = None

    LAUNCH_RECORD_SCHEMA = 'jarvis.mpi-launch.v1'

    def launch_record(self):
        """A JSON-ready summary of this launch for a package to store.

        Packages that write their own launch file (e.g. a service's
        ``<name>-launch.json``) should dump this rather than pick attributes,
        so the site-fact ``advisories`` stay top-level. jarvis's own record
        is ``launch_json`` (``provenance/launch-NNN/launch.json``).
        """
        hostfile = getattr(self, 'hostfile', None)
        return {
            'schema_version': self.LAUNCH_RECORD_SCHEMA,
            'built_by': f"{type(self).__module__}.{type(self).__name__}",
            'command': getattr(self, 'cmd', None),
            'nprocs': self.nprocs,
            'ppn': self.ppn,
            'hosts': list(getattr(hostfile, 'hosts', []) or []),
            'network': self.network,
            'advisories': list(self.advisories or []),
            'site_facts': self.site_facts,
            'placement': self.placement,
            'threads': getattr(self, 'threads', None),
            'binding': getattr(self, 'binding', None),
            'launch_json': self.launch_json,
        }

    def _apply_rank_threads(self):
        """Thread counts per rank from the allocation's CPUs per rank.

        Sets OMP/OPENBLAS/MKL_NUM_THREADS in the rank env unless the rank
        env or the launcher's environment has them; see
        ``jarvis_cd.util.placement.rank_threads``.
        """
        import os
        from ..util.placement import rank_threads

        rank_env = dict(self.mpi_env or {})
        record = rank_threads(self.nprocs, self.ppn, list(self.hostfile.hosts),
                              rank_env, os.environ)
        if record is None:
            return None
        self.mpi_env = rank_env
        return record

    #: launcher options and environment names that already set a binding,
    #: which JARVIS then keeps (see ``_binding_preset``)
    BIND_OPTIONS: tuple = ()
    BIND_ENV = re.compile(r'(?!)')

    def bind_args(self, record):
        """``(options, rank env)`` binding each rank to ``record['cores_per_rank']``
        whole cores (``cpus_per_rank`` hardware threads).

        Launchers JARVIS can bind override this; one that cannot bind the
        rank to its cores sets ``record['bound_to']`` and ``record['note']``.
        """
        return [], {}

    def _binding_preset(self):
        """The binding the pipeline's mpi_cmd, the rank env or the environment sets."""
        import os
        for token in (self.mpi_cmd or '').split()[1:]:
            name = token.split('=', 1)[0]
            if name in self.BIND_OPTIONS:
                return {'setting': name, 'from': 'mpi_cmd'}
        for source, env in (('rank_env', self.mpi_env or {}), ('environment', os.environ)):
            for name, value in env.items():
                if self.BIND_ENV.match(str(name)) and str(value).strip():
                    return {'setting': f'{name}={value}', 'from': source}
        return None

    def _apply_rank_binding(self):
        """Bind each rank to its own cores; see ``jarvis_cd.util.placement.rank_binding``."""
        import os
        from ..util.placement import rank_binding

        if self.threads is None:
            return None
        rank_env = dict(self.mpi_env or {})
        binds = type(self).bind_args is not LocalMpiExec.bind_args
        record = rank_binding(self.threads, rank_env, os.environ,
                              self.network_flavour if binds else None,
                              self._binding_preset())
        if record is None or not record.get('applied'):
            return record
        record['bound_to'] = 'cores'
        args, env = self.bind_args(record)
        for name, value in env.items():
            if rank_env.get(name) in (None, ''):
                rank_env[name] = value
                record['set'][name] = value
        record['args'] = list(args)
        self.mpi_env = rank_env
        return record

    def _report_rank_layout(self):
        """One ``jarvis:`` stderr line: the thread counts set and the rank binding."""
        import sys
        threads, binding = self.threads or {}, self.binding or {}
        parts = []
        if threads.get('set'):
            values = ' '.join(f"{k}={v}" for k, v in threads['set'].items())
            parts.append(f"{values} per rank ({threads['ranks_per_node']} ranks/node, "
                         f"cpus from {(threads.get('cpus') or {}).get('source')})")
        if binding.get('applied'):
            if binding.get('bound_to') == 'node':
                text = (f"each rank's threads pinned one per core of its node "
                        f"({binding['note']})")
            else:
                text = (f"each rank bound to its own {binding['cores_per_rank']} cores "
                        f"({binding['cpus_per_rank']} CPUs)")
            if binding.get('args'):
                text += f" by {' '.join(binding['args'])}"
            omp = {**{k: v['value'] for k, v in binding['kept'].items()}, **binding['set']}
            if omp:
                text += ', ' + ' '.join(f"{k}={v}" for k, v in omp.items())
            parts.append(text)
        elif binding.get('kept'):
            kept = binding['kept']
            parts.append(f"rank binding kept: {kept['setting']} (from {kept['from']})")
        if parts:
            print('jarvis: ' + '; '.join(parts), file=sys.stderr)

    def _bound(self):
        """The binding options for the command line ([] when ranks are not bound)."""
        binding = getattr(self, 'binding', None) or {}
        return list(binding.get('args') or []) if binding.get('applied') else []

    def _resolve_placement(self):
        """Check ranks per node against the allocation; see ``jarvis_cd.util.placement``.

        A package ``ppn`` that cannot place every rank or exceeds the tasks
        per node granted is refused, never changed.
        """
        import os
        from ..util.placement import resolve_ppn

        self.ppn, record = resolve_ppn(
            self.nprocs, self.ppn, list(self.hostfile.hosts), os.environ
        )
        return record

    def _apply_launch_network(self, launcher_env: Dict[str, Any]):
        """Apply the resource graph's data/control network to this launch.

        The graph's ``net`` section (or a person's override in it) picks the
        networks; the flavour turns them into its own settings. Settings the
        pipeline already made win, and ``JARVIS_MPI_NETWORK=off`` disables
        it.

        A launch that crosses nodes never goes out blind: when the graph has
        no net section, misses some launch hosts, or predates UCX
        verification, the net facts are collected on the launch hosts first
        (read-only, inside the allocation) and saved as the graph's net
        section, or, with a site graph, recorded as a ``net`` proposal. A
        collection that misses a host with no facts, or a
        ``block`` site fact in the fresh facts, refuses the launch with a
        typed issue.
        """
        import os
        from ..core.issues import JarvisIssueError
        from ..util import network as net_util

        self.network_args = {}
        if not self.network_flavour or net_util.network_disabled(
            self.mpi_env, os.environ
        ):
            return None
        hosts = list(self.hostfile.hosts)
        collected = None
        record = None
        mpi_transport = None
        try:
            prefix = net_util.resolve_mpi_prefix(
                self.mpi_prefix, mpi_cmd=self.mpi_cmd, env=self.mpi_env
            )
            mpi_transport = net_util.probe_mpi_transport(
                self.network_flavour, prefix, env=self.mpi_env
            )
            ucx_info = net_util.mpi_ucx_info(mpi_transport)
            net_status = net_util.net_section_status()
            net = net_status['net']
            if self.network_flavour != 'cray':
                collected = self._collect_launch_net(
                    net, hosts, form=net_status['form'],
                    ucx_info=ucx_info, mpi_transport=mpi_transport,
                )
                if collected and collected.get('net'):
                    net = collected['net']
            choice = net_util.resolve_launch_network(net, hosts)
            if choice:
                # Never mutate the package's env dict; ranks get a copy.
                self.mpi_env = dict(self.mpi_env or {})
                record = net_util.apply_launch_network(
                    self.network_flavour,
                    choice,
                    launcher_env=launcher_env,
                    rank_env=self.mpi_env,
                    mpi_transport=mpi_transport,
                )
            elif collected and collected.get('net'):
                # Fresh facts with no usable network: the gate below decides.
                record = {
                    'schema_version': net_util.LAUNCH_NETWORK_SCHEMA,
                    'data': None, 'control': None,
                    'hosts': sorted({net_util._short(h) for h in hosts}),
                    'hosts_not_in_graph': [],
                    'flavour': self.network_flavour,
                    'applied': {'launcher_env': {}, 'rank_env': {}, 'args': {}},
                    'kept_from_caller': {},
                    **({'mpi_transport': mpi_transport} if mpi_transport else {}),
                }
        except JarvisIssueError:
            raise
        except Exception as error:  # never block a launch on graph errors
            failed = {'error': str(error)}
            if collected:
                failed['collected_at_launch'] = collected.get('summary')
            return failed
        if collected:
            record = dict(record or {}, collected_at_launch=collected.get('summary'))
        if not record:
            return None
        self.network_args = dict((record or {}).get('applied', {}).get('args', {}))
        gate = bool(collected and collected.get('net'))
        report = None
        try:
            from ..core.site_facts import launch_site_facts

            # Facts the pre-launch check already saw are advisory here; facts
            # collected by this launch pass the same block rules as a check.
            report = launch_site_facts(
                self.network_flavour, net, record, collected=gate,
                mpi_transport=mpi_transport,
            )
            if report:
                # Recorded even with no issues: the launch's evaluation on its
                # hosts supersedes the check's graph-wide prediction.
                record['site_facts'] = report
            from ..core.site_facts import launch_advisories

            record['advisories'] = launch_advisories(report)
        except Exception as error:
            record['site_facts'] = {'error': str(error)[:500]}
        if gate and report and report.get('blocking'):
            from ..core.site_facts import EXIT_SITE_FACT

            blocking = []
            for issue in report['issues']:
                if issue.get('blocking'):
                    issue = dict(issue)
                    issue['details'] = dict(
                        issue.get('details') or {},
                        collected_at_launch=record.get('collected_at_launch'))
                    blocking.append(issue)
            raise JarvisIssueError(
                blocking,
                exit_code=EXIT_SITE_FACT,
                document={'site_facts': report,
                          'collected_at_launch': record.get('collected_at_launch')},
            )
        return record

    def _collect_launch_net(self, net, hosts, form=None, *, ucx_info=None,
                            mpi_transport=None):
        """Collect the launch hosts' net facts when the graph lacks them.

        Returns None when the graph covers the launch, else
        ``{"summary": ..., "net": <fresh net section or None>}``.
        """
        import time
        from ..core.issues import JarvisIssueError
        from ..util import network as net_util

        if not net_util.launch_crosses_network(hosts):
            return None
        reasons = net_util.net_collect_reasons(
            net, hosts=hosts, form=form, ucx_info=ucx_info,
            mpi_transport=mpi_transport,
        )
        if not reasons:
            return None
        from ..core.rg_collector import collect_failure_issue, collect_net_facts

        unique = list(dict.fromkeys(hosts))
        started = time.time()
        try:
            result = collect_net_facts(unique, ssh_port=self.ssh_port, ucx_info=ucx_info)
        except Exception as error:  # a launch that needs facts never goes blind
            result = {'facts': {}, 'failures': {
                host: {'host': host, 'via': None, 'exit_code': None, 'stderr': '',
                       'reason': f'error running the collector: {error}'}
                for host in unique}}
        facts, failures = result['facts'], result['failures']
        summary = {
            'reasons': reasons,
            'hosts': unique,
            'collected': sorted(facts),
            'failed': sorted(failures),
            'seconds': round(time.time() - started, 3),
        }
        if failures:
            if set(reasons) <= {'graph_predates_ucx_verification', 'mpi_ucx_changed'}:
                # Every host has facts already; only the UCX pin waits.
                summary['fallback'] = ('the stored graph; its UCX device stays '
                                       'withheld (cause unverified_graph)')
                summary['failures'] = [failures[h] for h in sorted(failures)]
                return {'summary': summary, 'net': None}
            raise JarvisIssueError(
                [collect_failure_issue(unique, sorted(facts),
                                       [failures[h] for h in sorted(failures)],
                                       stage='launch')],
                document={'collected_at_launch': summary},
            )
        try:
            fresh = net_util.analyze_net(facts, override=(net or {}).get('override'))
        except Exception as error:
            from ..core.issues import make_jarvis_issue

            raise JarvisIssueError([make_jarvis_issue(
                kind='resource_graph_net_invalid',
                subject='resource graph net',
                message=('The net facts collected on the launch hosts could not be '
                         f'analyzed ({error}); the MPI launch was refused rather '
                         'than sent out with no network.'),
                identity={'hosts': sorted(unique)},
                field='resource_graph.net',
                details={'stage': 'launch', 'error': str(error)[:500],
                         'collected_at_launch': summary},
            )]) from error
        # Merge per host into the stored net (other hosts' facts and the
        # person's override stay); the launch uses the merged selection.
        # With a site graph the merged section is a proposal, not a write.
        persisted = net_util.persist_net_section(fresh, facts=facts, reasons=reasons)
        merged = persisted.pop('net', None)
        if merged is None:
            try:
                merged, persisted['merge'] = net_util.merge_net_facts(
                    net, facts, override=(net or {}).get('override'))
            except Exception:
                merged = fresh
        summary['persisted'] = persisted
        summary['selected'] = {
            role: (choice or {}).get('cidr')
            for role, choice in (merged.get('selected') or {}).items()
        }
        return {'summary': summary, 'net': merged}

    def _process_cmd_list(self, cmd_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Process list of command dicts, calculating final nprocs for each.

        :param cmd_list: List of dicts with 'cmd', 'nprocs', and optional 'disable_preload' keys
        :return: Processed list with calculated nprocs and environment settings
        """
        if not cmd_list:
            raise ValueError("Command list cannot be empty")

        processed = []
        total_nprocs_allocated = 0

        # Process all but the last command
        for i, cmd_dict in enumerate(cmd_list[:-1]):
            nprocs = cmd_dict.get('nprocs', 0)
            processed.append({
                'cmd': cmd_dict['cmd'],
                'nprocs': nprocs,
                'disable_preload': cmd_dict.get('disable_preload', False)
            })
            total_nprocs_allocated += nprocs

        # Process last command - calculate remaining nprocs
        last_cmd = cmd_list[-1]
        remaining_nprocs = self.nprocs - total_nprocs_allocated

        if remaining_nprocs < 0:
            raise ValueError(f"Total nprocs ({total_nprocs_allocated}) exceeds available ({self.nprocs})")

        processed.append({
            'cmd': last_cmd['cmd'],
            'nprocs': remaining_nprocs,
            'disable_preload': last_cmd.get('disable_preload', False)
        })

        return processed

    @abstractmethod
    def mpicmd(self) -> str:
        """Build MPI command. Must be implemented by subclasses."""
        pass


class OpenMpiExec(LocalMpiExec):
    """
    Execute commands using OpenMPI.
    """

    network_flavour = 'openmpi'

    BIND_OPTIONS = ('--bind-to', '-bind-to', '--map-by', '-map-by', '--rankfile', '-rf',
                    '--cpu-set', '--cpu-list', '--cpus-per-rank', '--cpus-per-proc',
                    '--report-bindings')
    BIND_ENV = re.compile(r'(OMPI|PRTE)_MCA_(hwloc_\w*binding_policy|rmaps_\w*mapping_policy)\Z')

    def bind_args(self, record):
        """``--map-by ppr:<ranks per node>:node:PE=<cores>`` and ``--bind-to
        core``: each rank on its own cores, the ranks per node the thread
        counts assumed. This mapping replaces ``-npernode`` and
        ``--oversubscribe`` (Open MPI 5 refuses a second mapping directive),
        keeping oversubscription as a qualifier. PRRTE binds no rank across
        CPU packages, so a rank needing more cores than one package has is
        left unbound (``--bind-to none``) on its node's CPUs, its threads
        pinned one per core by ``OMP_PLACES``/``OMP_PROC_BIND``.
        """
        from ..util.placement import node_cores_per_package
        cores = record['cores_per_rank']
        per_node = self.ppn or (self.threads or {}).get('ranks_per_node') or 1
        package = node_cores_per_package()
        if package and cores > package:
            note = (f"{cores} cores span more than one {package}-core package, which "
                    "Open MPI does not bind: --bind-to none")
            if per_node > 1:
                note += f"; the node's {per_node} ranks share its cores"
            record.update(bound_to='node', cores_per_package=package, note=note)
            return [f'--map-by ppr:{per_node}:node:OVERSUBSCRIBE', '--bind-to none'], {}
        return [f'--map-by ppr:{per_node}:node:PE={cores}:OVERSUBSCRIBE',
                '--bind-to core'], {}

    def mpicmd(self) -> str:
        """Build OpenMPI command"""
        params = self.mpi_cmd.split() if self.mpi_cmd else ['mpiexec']
        bound = self._bound()
        if not bound:
            params.append('--oversubscribe')
        params.append('--allow-run-as-root')  # For docker
        # Forward the pipeline-level ssh_cmd to OpenMPI's rsh agent
        # so prted spawns remote daemons via the wrapped ssh. With none,
        # inside a Slurm allocation the daemons start through srun.
        agent = self.ssh_cmd or self._slurm_agent()
        if agent:
            params.append(f'--mca plm_rsh_agent "{agent}"')

        # --prefix lets remote nodes (daemons started over ssh, as with an
        # Open MPI built without Slurm) find prted/orted: the chosen MPI's
        # prefix, else derived from PATH.
        env_path = self.mpi_env.get('PATH', '')
        if self.mpi_prefix:
            params.append(f'--prefix {self.mpi_prefix}')
        elif env_path:
            import os
            for path_dir in env_path.split(os.pathsep):
                if os.path.isfile(os.path.join(path_dir, 'prted')):
                    prefix = os.path.dirname(path_dir)
                    params.append(f'--prefix {prefix}')
                    break

        # Set SSH port if explicitly specified (SSH config will be used otherwise)
        if self.ssh_port and self.ssh_port != 22:
            params.append(f'--mca plm_rsh_args "-p {self.ssh_port}"')


        if bound:
            params.extend(bound)
        elif self.ppn is not None:
            params.append(f'-npernode {self.ppn}')

        if len(self.hostfile):
            if self.hostfile.path is None:
                params.append(f'--host {",".join(self._host_slots())}')
            else:
                params.append(f'--hostfile {self.hostfile.path}')

        # Handle multi-command format
        if self.cmd_list:
            cmd_parts = []
            for cmd_dict in self.cmd_list:
                nprocs = cmd_dict['nprocs']
                cmd = cmd_dict['cmd']
                disable_preload = cmd_dict.get('disable_preload', False)

                # Skip commands with 0 nprocs
                if nprocs > 0:
                    # Build per-command environment variables
                    cmd_env = self.mpi_env.copy()
                    if disable_preload and 'LD_PRELOAD' in cmd_env:
                        del cmd_env['LD_PRELOAD']

                    # Add environment variables for this command
                    env_args = ' '.join(_env_flags('-x', cmd_env))
                    cmd_parts.append(f'{env_args} -n {nprocs} {cmd}')
            # Join with ' : ' for multiple commands
            params.append(' : '.join(cmd_parts))
        else:
            # Single command format - add global environment variables
            params.extend(_env_flags('-x', self.mpi_env))
            params.append(f'-n {self.nprocs}')
            params.append(self.original_cmd)

        return ' '.join(params)

    def _host_slots(self):
        """``--host`` entries with their slot counts. Open MPI gives a
        ``--host`` entry one slot, so a node running several ranks (one
        node's ``localhost`` included) would refuse the launch; each host
        gets the ranks per node, else its share of the ranks."""
        hosts = list(self.hostfile.hosts)
        per_node = (self.ppn or (self.threads or {}).get('ranks_per_node')
                    or -(-max(int(self.nprocs or 1), 1) // len(hosts)))
        return [host if ':' in host else f'{host}:{per_node}' for host in hosts]

    def _slurm_agent(self):
        """The srun agent for remote daemons inside a Slurm allocation.

        An Open MPI built without a Slurm launcher starts its remote daemons
        over ssh, which needs every node's host key and a key pair between
        nodes. Inside an allocation srun can start them instead, with Slurm's
        own authentication; an Open MPI with a Slurm launcher ignores this.
        A pipeline ``ssh_cmd`` (or an ssh port) keeps ssh.
        """
        import os
        import shutil
        import sys
        if not os.environ.get('SLURM_JOB_ID') or not shutil.which('srun'):
            return None
        # ExecInfo gives every launch port 22 when none is named, so only
        # another port is the pipeline's choice of ssh.
        if self.ssh_port and self.ssh_port != 22:
            _say_once(f'JARVIS: Open MPI starts its remote daemons over ssh '
                      f'on port {self.ssh_port}, as the pipeline names')
            return None
        script = _srun_agent_script()
        if script is None:
            print('JARVIS: Open MPI starts its remote daemons over ssh: the '
                  'srun agent has no path without a space or colon, which '
                  'Open MPI splits an agent on; every node then needs a known '
                  'host key', file=sys.stderr, flush=True)
            return None
        _say_once(f'JARVIS: Open MPI starts its remote daemons through srun '
                  f'({script})')
        return f'/bin/sh {script}'


_SAID = set()


def _say_once(text):
    if text not in _SAID:
        _SAID.add(text)
        print(text, flush=True)


def _srun_agent_script():
    """The srun agent at a path Open MPI can name, or None.

    Open MPI splits ``plm_rsh_agent`` on spaces and colons, so a package
    path holding either is copied once into a per-user folder that holds
    neither.
    """
    import os
    import shutil
    import tempfile
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'srun_ssh_agent.sh')
    if not os.path.isfile(script):
        return None
    if not any(c in script for c in ' :'):
        return script
    uid = os.getuid() if hasattr(os, 'getuid') else 'user'
    for root in (tempfile.gettempdir(), '/tmp', os.path.expanduser('~')):
        folder = os.path.join(root, f'.jarvis-agent-{uid}')
        if any(c in folder for c in ' :'):
            continue
        target = os.path.join(folder, 'srun_ssh_agent.sh')
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            partial = f'{target}.{os.getpid()}'
            shutil.copyfile(script, partial)
            os.replace(partial, target)
        except OSError:
            continue
        return target
    return None


class MpichExec(LocalMpiExec):
    """
    Execute commands using MPICH.
    """

    network_flavour = 'mpich'

    BIND_OPTIONS = ('-bind-to', '--bind-to', '-binding', '--binding', '-map-by', '--map-by')
    BIND_ENV = re.compile(r'HYDRA_(BINDING|MAPPING)\Z')

    def bind_args(self, record):
        """Hydra's ``-bind-to core:<cores>``; ``-map-by`` follows it."""
        return [f"-bind-to core:{record['cores_per_rank']}"], {}

    def mpicmd(self) -> str:
        """Build MPICH command"""
        params = self.mpi_cmd.split() if self.mpi_cmd else ['mpiexec']

        # Hydra's -iface from the resource graph's control network.
        for flag, value in getattr(self, 'network_args', {}).items():
            params.append(f'{flag} {value}')

        # Forward the pipeline-level ssh_cmd as the bootstrap exec
        # for MPICH/hydra (default is ssh).
        if self.ssh_cmd:
            params.append(f'-bootstrap-exec "{self.ssh_cmd}"')

        # Set SSH port if explicitly specified (SSH config will be used otherwise)
        if self.ssh_port and self.ssh_port != 22:
            params.append(f'-bootstrap-exec-args "-p {self.ssh_port}"')

        if self.ppn is not None:
            params.append(f'-ppn {self.ppn}')
        params.extend(self._bound())

        if len(self.hostfile):
            if self.hostfile.path is None:
                params.append(f'--host {",".join(self.hostfile.hosts)}')
            else:
                params.append(f'--hostfile {self.hostfile.path}')

        # Handle multi-command format
        if self.cmd_list:
            cmd_parts = []
            for cmd_dict in self.cmd_list:
                nprocs = cmd_dict['nprocs']
                cmd = cmd_dict['cmd']
                disable_preload = cmd_dict.get('disable_preload', False)

                # Skip commands with 0 nprocs
                if nprocs > 0:
                    # Build per-command environment variables
                    cmd_env = self.mpi_env.copy()
                    if disable_preload and 'LD_PRELOAD' in cmd_env:
                        del cmd_env['LD_PRELOAD']

                    # Add environment variables for this command
                    env_args = ' '.join(_env_flags('-env', cmd_env))
                    cmd_parts.append(f'{env_args} -n {nprocs} {cmd}')
            # Join with ' : ' for multiple commands
            params.append(' : '.join(cmd_parts))
        else:
            # Single command format - add global environment variables
            params.extend(_env_flags('-genv', self.mpi_env))
            params.append(f'-n {self.nprocs}')
            params.append(self.original_cmd)

        return ' '.join(params)


class IntelMpiExec(MpichExec):
    """
    Execute commands using Intel MPI (similar to MPICH).
    """
    network_flavour = 'intel'

    BIND_OPTIONS = MpichExec.BIND_OPTIONS
    BIND_ENV = re.compile(r'I_MPI_PIN\w*\Z')

    def bind_args(self, record):
        """Intel MPI pins by ``I_MPI_PIN_DOMAIN=<cpus>:compact``: each rank a
        domain of ``cpus_per_rank`` logical processors, its whole cores."""
        return [], {'I_MPI_PIN_DOMAIN': f"{record['cpus_per_rank']}:compact"}


class CrayMpichExec(LocalMpiExec):
    """
    Execute commands using Cray MPICH.
    """

    network_flavour = 'cray'

    BIND_OPTIONS = ('--cpu-bind', '--depth', '-d')
    BIND_ENV = re.compile(r'PALS_(CPU_BIND|DEPTH)\Z')

    def bind_args(self, record):
        """PALS ``--depth=<cores> --cpu-bind depth``: each rank ``cores``
        consecutive CPU ids, one hardware thread per core where the site
        numbers hyperthread siblings after the cores (HPE Cray EX, ALCF)."""
        return [f"--depth={record['cores_per_rank']}", '--cpu-bind depth'], {}

    def mpicmd(self) -> str:
        """Build Cray MPICH command"""
        params = self.mpi_cmd.split() if self.mpi_cmd else ['mpiexec']

        if self.ppn is not None:
            params.append(f'--ppn {self.ppn}')
        params.extend(self._bound())

        if len(self.hostfile):
            if (self.hostfile.hosts[0] == 'localhost' and
                len(self.hostfile) == 1):
                pass  # Skip hostfile for localhost-only
            elif self.hostfile.path is None:
                params.append(f'--hosts {",".join(self.hostfile.hosts)}')
            else:
                params.append(f'--hostfile {self.hostfile.path}')

        # Handle multi-command format
        if self.cmd_list:
            cmd_parts = []
            for cmd_dict in self.cmd_list:
                nprocs = cmd_dict['nprocs']
                cmd = cmd_dict['cmd']
                disable_preload = cmd_dict.get('disable_preload', False)

                # Skip commands with 0 nprocs
                if nprocs > 0:
                    # Build per-command environment variables
                    cmd_env = self.mpi_env.copy()
                    if disable_preload and 'LD_PRELOAD' in cmd_env:
                        del cmd_env['LD_PRELOAD']

                    # Add environment variables for this command
                    env_args = ' '.join(_env_flags('--env', cmd_env))
                    cmd_parts.append(f'{env_args} -n {nprocs} {cmd}')
            # Join with ' : ' for multiple commands
            params.append(' : '.join(cmd_parts))
        else:
            # Single command format - add global environment variables
            params.extend(_env_flags('--env', self.mpi_env))
            params.append(f'-n {self.nprocs}')
            params.append(self.original_cmd)

        return ' '.join(params)


