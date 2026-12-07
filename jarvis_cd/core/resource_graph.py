"""
Resource graph management for Jarvis.
Coordinates resource collection across nodes and provides analysis capabilities.
"""

import hashlib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Any, Optional, cast
from concurrent.futures import ThreadPoolExecutor, as_completed

from jarvis_cd.core.config import Jarvis
from jarvis_cd.util.resource_graph import ResourceGraph
from jarvis_cd.util.logger import logger
from jarvis_cd.shell import PsshExecInfo, LocalExec, LocalExecInfo


MAX_BUILTIN_RESOURCE_GRAPH_BYTES = 64 * 1024 * 1024


def _read_regular_file(path: Path) -> tuple[bytes, str]:
    """Read one bounded graph while binding the opened file to its path."""

    def identity(details: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
        # Windows can advance ctime merely by opening the file, so descriptor
        # binding there relies on the stable volume/file identity plus the
        # reparse-point rejection. POSIX ctime is included because an
        # unprivileged alternate hardlink writer cannot restore it.
        stable_ctime_ns = 0 if os.name == "nt" else details.st_ctime_ns
        return (
            details.st_mode,
            details.st_dev,
            details.st_ino,
            details.st_nlink,
            details.st_size,
            details.st_mtime_ns,
            stable_ctime_ns,
        )

    def is_reparse_point(details: os.stat_result) -> bool:
        attributes = cast(int, getattr(details, "st_file_attributes", 0))
        reparse_flag = cast(int, getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        return bool(attributes & reparse_flag)

    linked_before = path.lstat()
    if (
        not stat.S_ISREG(linked_before.st_mode)
        or is_reparse_point(linked_before)
        or linked_before.st_nlink < 1
        or linked_before.st_size <= 0
        or linked_before.st_size > MAX_BUILTIN_RESOURCE_GRAPH_BYTES
    ):
        raise ValueError("builtin resource graph source must be one bounded regular file")
    flags = (
        os.O_RDONLY
        | cast(int, getattr(os, "O_BINARY", 0))
        | cast(int, getattr(os, "O_CLOEXEC", 0))
        | cast(int, getattr(os, "O_NOFOLLOW", 0))
    )
    descriptor = os.open(path, flags)
    try:
        opened_before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened_before.st_mode)
            or is_reparse_point(opened_before)
            or identity(opened_before) != identity(linked_before)
        ):
            raise ValueError("builtin resource graph source changed before activation")
        chunks: list[bytes] = []
        remaining = MAX_BUILTIN_RESOURCE_GRAPH_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        opened_after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    linked_after = path.lstat()
    if (
        len(payload) != opened_before.st_size
        or is_reparse_point(linked_after)
        or identity(opened_after) != identity(opened_before)
        or identity(linked_after) != identity(opened_after)
    ):
        raise ValueError("builtin resource graph source changed during activation")
    return payload, hashlib.sha256(payload).hexdigest()


class ResourceGraphManager:
    """
    Manages resource graph collection and analysis across the Jarvis cluster.
    """

    def __init__(self):
        """
        Initialize resource graph manager.
        Gets Jarvis singleton internally.
        """
        self.jarvis = Jarvis.get_instance()
        self.resource_graph = ResourceGraph()

        # Load the one graph JARVIS acts on (site_state.graph_file)
        try:
            self._load_effective(self.resource_graph)
        except Exception:
            # Silently continue if load fails
            pass

    def _load_effective(self, graph: ResourceGraph) -> None:
        """Fill ``graph`` from the one graph file JARVIS reads."""
        path = self.jarvis.resource_graph_file
        if not path.exists():
            raise FileNotFoundError(f"Resource graph file not found: {path}")
        graph.load_from_dict(self.jarvis.load_resource_graph(), hostname=path.stem,
                             source=str(path))

    def build(
        self,
        benchmark: bool = True,
        duration: int = 25,
        net_only: bool = False,
        hosts: Optional[List[str]] = None,
    ):
        """
        Build resource graph by collecting information from all nodes in hostfile.

        Run it on the compute nodes (inside an allocation, or as the
        ``builtin.resource_graph`` package through ``jarvis ppl submit``):
        the ``net`` section describes the nodes that ran the collector.

        :param benchmark: Whether to run performance benchmarks
        :param duration: Benchmark duration in seconds
        :param net_only: Collect only the ``net`` section; keep the stored fs
        :param hosts: Nodes to collect from (default: the active hostfile)
        """
        from jarvis_cd.util.network import analyze_net

        nodes = list(hosts or [])
        if not nodes:
            jarvis = Jarvis.get_instance()
            if not jarvis.hostfile:
                raise ValueError(
                    "No hostfile set. Use 'jarvis hostfile set <path>' first."
                )
            nodes = jarvis.hostfile.hosts

        if not nodes:
            raise ValueError("Hostfile contains no hosts")

        logger.pipeline(f"Building resource graph for {len(nodes)} nodes...")

        previous = self.resource_graph
        previous_override = (previous.net or {}).get("override")

        # Clear existing resource graph (net-only keeps the stored storage view)
        self.resource_graph = ResourceGraph()
        if net_only:
            self.resource_graph.nodes = previous.nodes
            self.resource_graph.common_mounts = previous.common_mounts
        self._net_facts: Dict[str, Dict[str, Any]] = {}
        self._cpu_facts: Dict[str, Dict[str, Any]] = {}

        # Collect resources from all nodes in parallel
        self._collected_hosts: List[str] = []
        self._collect_from_nodes(nodes, benchmark, duration, net_only=net_only)
        failed_hosts = [host for host in nodes if host not in self._collected_hosts]
        if failed_hosts:
            # Never publish a partial graph: a net view built from some nodes
            # would steer MPI onto a network the others may not reach.
            self.resource_graph = previous
            raise self._collect_error(nodes, failed_hosts)
        if self._net_facts:
            if net_only:
                from jarvis_cd.util.network import merge_net_facts

                # A net-only collect merges per host: hosts it did not reach
                # keep their facts (a full build replaces the graph).
                self.resource_graph.net, merge = merge_net_facts(
                    previous.net, self._net_facts, override=previous_override
                )
                logger.info(
                    f"net merge ({merge['mode']}): collected "
                    f"{sorted(self._net_facts)}, kept {merge['kept_hosts']}"
                )
            else:
                self.resource_graph.net = analyze_net(
                    self._net_facts, override=previous_override
                )
        else:
            self.resource_graph.net = previous.net
        from jarvis_cd.util.resource_graph import merge_cpu_facts

        # Per host, like a net-only merge: hosts not reached keep their facts.
        self.resource_graph.cpu = merge_cpu_facts(previous.cpu, self._cpu_facts)
        # confirmed placement answers are the person's, not collected facts
        self.resource_graph.install_placement = self._stored_install_placement(previous)

        # Save resource graph (with a site graph: net and cpu become proposals;
        # a net-only collect proposes only what it collected)
        self._save(sections=("net", "cpu") if net_only else None)

        # Display summary
        if not net_only:
            self.resource_graph.print_summary()
            self.resource_graph.print_common_storage()
        if self.resource_graph.net:
            selected = self.resource_graph.net.get("selected") or {}
            for role in ("data", "control"):
                choice = selected.get(role) or {}
                logger.info(
                    f"net {role}: {choice.get('cidr')} "
                    f"({choice.get('interface')}, {choice.get('speed_mbps')} Mb/s)"
                )

    def _collect_from_nodes(
        self,
        nodes: List[str],
        benchmark: bool,
        duration: int,
        net_only: bool = False,
    ):
        """
        Collect resource information from multiple nodes in parallel.

        :param nodes: List of node hostnames/IPs
        :param benchmark: Whether to run benchmarks
        :param duration: Benchmark duration
        """

        from jarvis_cd.core.rg_collector import collector_command

        cmd = collector_command(net_only=net_only, benchmark=benchmark, duration=duration)
        self._collect_failures: Dict[str, Dict[str, Any]] = {}

        def tail(text: Any, limit: int = 2000) -> str:
            text = str(text or "")
            return text if len(text) <= limit else "…" + text[-limit:]

        def collect_from_node(hostname: str) -> Dict[str, Any]:
            """Collect from a single node."""
            via = "local"
            try:
                logger.package(f"Collecting resources from {hostname}...")

                # Get current hostname using LocalExec to compare
                exec_info_hostname = LocalExecInfo(
                    collect_output=True, hide_output=True
                )
                hostname_result = LocalExec("hostname", exec_info_hostname)
                current_hostname = hostname_result.stdout.get("localhost", "").strip()

                # Use local execution for localhost, otherwise use SSH
                if (
                    hostname in ["localhost", "127.0.0.1"]
                    or hostname == current_hostname
                ):
                    exec_info = LocalExecInfo(collect_output=True, hide_output=True)
                else:
                    via = "ssh"
                    # Create a temporary hostfile for this specific node
                    from jarvis_cd.util.hostfile import Hostfile

                    single_host_hostfile = Hostfile(
                        hosts=[hostname], find_ips=False
                    )

                    # Create execution info for this node
                    exec_info = PsshExecInfo(
                        hostfile=single_host_hostfile,
                        collect_output=True,
                        hide_output=True,
                    )

                logger.debug(f"Command to execute: {cmd}")

                # Execute resource collection based on execution type
                if exec_info.exec_type.name == "LOCAL":
                    executor = LocalExec(cmd, exec_info)
                else:
                    from jarvis_cd.shell import Exec

                    executor = Exec(cmd, exec_info)
                    executor.run()

                # Results are keyed by the host, or "localhost" for LocalExec.
                key = hostname if hostname in executor.exit_code else "localhost"
                exit_code = executor.exit_code.get(key, 1)
                stderr = executor.stderr.get(key, "")

                logger.debug(f"Exit codes: {executor.exit_code}")
                logger.debug(f"Stdout: {executor.stdout}")
                logger.debug(f"Stderr: {executor.stderr}")

                def failed(reason: str) -> None:
                    self._collect_failures[hostname] = {
                        "host": hostname,
                        "via": via,
                        "reason": reason,
                        "exit_code": exit_code,
                        "stderr": tail(stderr),
                        "command": cmd,
                    }
                    logger.error(f"Failed to collect from {hostname}: {reason}: {tail(stderr, 400)}")

                if exit_code != 0:
                    failed("collector exited non-zero")
                    return None

                # Parse JSON output
                json_output = executor.stdout.get(key, "")
                if not json_output.strip():
                    failed("collector printed nothing")
                    return None
                try:
                    resource_data = json.loads(json_output)
                except ValueError as error:
                    failed(f"collector output is not JSON: {error}")
                    return None
                logger.package(
                    f"Collected {len(resource_data.get('fs', []))} storage devices from {hostname}"
                )

                return resource_data

            except Exception as e:
                self._collect_failures[hostname] = {
                    "host": hostname,
                    "via": via,
                    "reason": f"error running the collector: {e}",
                    "exit_code": None,
                    "stderr": "",
                    "command": cmd,
                }
                logger.error(f"Error collecting from {hostname}: {e}")
                return None

        # Use ThreadPoolExecutor for parallel collection
        max_workers = min(len(nodes), 10)  # Limit concurrent connections

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Submit all collection tasks
            future_to_hostname = {
                executor.submit(collect_from_node, hostname): hostname
                for hostname in nodes
            }

            # Process results as they complete
            for future in as_completed(future_to_hostname):
                hostname = future_to_hostname[future]
                try:
                    resource_data = future.result()
                    if resource_data:
                        self._collected_hosts.append(hostname)
                        net_facts = resource_data.pop("net", None)
                        if isinstance(net_facts, dict):
                            self._net_facts[hostname] = net_facts
                        cpu_facts = resource_data.pop("cpu", None)
                        if isinstance(cpu_facts, dict):
                            self._cpu_facts[hostname] = cpu_facts
                        # Add to resource graph
                        if not net_only:
                            self.resource_graph.add_node_data(hostname, resource_data)
                        logger.success(f"Added resources from {hostname} to graph")
                    else:
                        logger.warning(f"No resource data collected from {hostname}")

                except Exception as e:
                    self._collect_failures.setdefault(
                        hostname,
                        {
                            "host": hostname,
                            "via": None,
                            "reason": f"error processing the collector output: {e}",
                            "exit_code": None,
                            "stderr": "",
                            "command": cmd,
                        },
                    )
                    logger.error(f"Exception processing {hostname}: {e}")

    def _collect_error(self, nodes: List[str], failed_hosts: List[str]):
        """The typed error for a collection that missed some or all nodes."""
        from jarvis_cd.core.issues import JarvisIssueError
        from jarvis_cd.core.rg_collector import collect_failure_issue

        failures = [
            self._collect_failures.get(
                host,
                {"host": host, "via": None, "reason": "no data returned"},
            )
            for host in failed_hosts
        ]
        collected = [host for host in nodes if host in self._collected_hosts]
        return JarvisIssueError([collect_failure_issue(nodes, collected, failures)])

    def _save(self, *, source: Optional[str] = None,
              sections: Optional[Any] = None) -> Dict[str, Any]:
        """Save the graph through the JARVIS state boundary.

        With a site graph nothing is written: what differs from the graph
        becomes a proposal from ``source`` (only ``sections`` when given).
        """
        self.resource_graph.install_placement = self._stored_install_placement(
            self.resource_graph
        )
        self.resource_graph.software = self._stored_software(self.resource_graph)
        self.resource_graph.node_facts = self._stored_node_facts(self.resource_graph)
        result = self.jarvis.save_resource_graph(self.resource_graph.to_dict(),
                                                 source=source, sections=sections)
        self._log_proposals(result)
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _log_proposals(result: Any) -> None:
        if not isinstance(result, dict) or "proposals" not in result:
            return
        if result.get("proposed"):
            logger.info(
                f"The site graph is the cluster's: recorded {', '.join(result['proposed'])} "
                f"as proposals in {result['proposals']} (see jarvis rg proposals; "
                f"jarvis rg confirm SECTION writes one into the graph)"
            )
        else:
            logger.info("The site graph already holds what was collected; nothing to propose")

    def _stored_software(
        self, fallback: Optional[ResourceGraph] = None
    ) -> Optional[List[Dict[str, Any]]]:
        """The graph's confirmed ``software`` copies (kept across rebuilds)."""
        stored = self._stored_document()
        if isinstance(stored, dict):
            section = stored.get("software")
            return ([dict(item) for item in section if isinstance(item, dict)]
                    if isinstance(section, list) else None)
        return fallback.software if fallback is not None else None

    def _stored_node_facts(
        self, fallback: Optional[ResourceGraph] = None
    ) -> Optional[Dict[str, Any]]:
        """The graph's person-confirmed ``node_facts`` (kept across rebuilds)."""
        stored = self._stored_document()
        if isinstance(stored, dict):
            section = stored.get("node_facts")
            return section if isinstance(section, dict) else None
        return fallback.node_facts if fallback is not None else None

    def _stored_document(self) -> Optional[Dict[str, Any]]:
        """The stored graph (the one file JARVIS reads), or None."""
        from jarvis_cd.util.site_state import read_graph_file

        return read_graph_file(self.jarvis.resource_graph_file)

    def _stored_install_placement(
        self, fallback: Optional[ResourceGraph] = None
    ) -> Optional[Dict[str, Any]]:
        """The graph's confirmed placement answers (kept across rebuilds).

        Read at save time, so an answer recorded while a build collected is
        kept; ``fallback``'s copy applies when the file has none.
        """
        stored = self._stored_document()
        if isinstance(stored, dict):
            section = stored.get("install_placement")
            return section if isinstance(section, dict) else None
        return fallback.install_placement if fallback is not None else None

    def _activate(self, loaded_graph: ResourceGraph) -> None:
        """Publish a graph while keeping every live view coherent on failure.

        With a site graph nothing is written: the loaded graph's sections
        that differ from the site graph become ``rg_load`` proposals, and
        the live view stays the site graph.
        """
        if loaded_graph.install_placement is None:
            loaded_graph.install_placement = self._stored_install_placement(
                self.resource_graph
            )
        if loaded_graph.software is None:
            loaded_graph.software = self._stored_software(self.resource_graph)
        if loaded_graph.node_facts is None:
            loaded_graph.node_facts = self._stored_node_facts(self.resource_graph)
        try:
            result = self.jarvis.save_resource_graph(loaded_graph.to_dict(), source="rg_load")
        except Exception:
            # The Jarvis cache changes immediately after the atomic replace. A
            # later directory-fsync error therefore means the file and cache are
            # new even though activation reports an error. Reload the active file
            # so this manager cannot remain a third, stale live view.
            active_graph = ResourceGraph()
            try:
                self._load_effective(active_graph)
            except Exception as recovery_error:
                # A failure before replace leaves this manager's previous view
                # correct. Preserve the publication error, adding recovery
                # evidence without masking the primary failure.
                publication_error = sys.exception()
                if publication_error is not None:
                    publication_error.add_note(
                        "Could not reload the active resource graph after failed "
                        f"activation: {recovery_error}"
                    )
            else:
                self.resource_graph = active_graph
            raise
        self._log_proposals(result)
        if isinstance(result, dict) and "proposals" in result:
            return
        self.resource_graph = loaded_graph

    def _activated_at(self) -> str:
        if getattr(self.jarvis, "site_graph_file", None) is not None:
            return "proposed what differs from the site graph (jarvis rg proposals)"
        return f"activated it at {self.jarvis.resource_graph_file}"

    def load(self, file_path: Optional[Path] = None):
        """
        Load resource graph from file.

        :param file_path: Source graph, or the configured active graph when omitted
        """
        loaded_graph = ResourceGraph()
        if file_path is None:
            file_path = self.jarvis.resource_graph_file
            self._load_effective(loaded_graph)
        else:
            if not file_path.exists():
                raise FileNotFoundError(f"Resource graph file not found: {file_path}")
            loaded_graph.load_from_file(file_path)
        self._activate(loaded_graph)
        logger.success(f"Loaded resource graph from {file_path} and {self._activated_at()}")

    def list_builtins(self) -> List[str]:
        """Return the exact packaged resource-graph profile catalog."""
        return list(self.jarvis.list_builtin_resource_graphs())

    def load_builtin(self, profile: str) -> tuple[Path, str]:
        """Activate one exact packaged resource-graph profile."""
        source = self.jarvis.get_builtin_resource_graph_path(profile)
        payload, source_sha256 = _read_regular_file(source)
        with tempfile.TemporaryDirectory(prefix="jarvis-builtin-graph-") as directory:
            snapshot = Path(directory) / source.name
            snapshot.write_bytes(payload)
            loaded_graph = ResourceGraph()
            loaded_graph.load_from_file(snapshot)
        self._activate(loaded_graph)
        logger.success(f"Loaded builtin resource graph from {source} and {self._activated_at()}")
        return source, source_sha256

    def net_report(self) -> Dict[str, Any]:
        """Return the ``net`` query: selection, override, effective choice."""
        from jarvis_cd.util.network import NET_SCHEMA, resolve_launch_network
        from jarvis_cd.util.site_state import graph_status

        net = self.resource_graph.net
        net_status = getattr(self.resource_graph, "net_status", None) or {}
        status = graph_status()
        document: Dict[str, Any] = {
            "schema_version": "jarvis.resource-graph.net-report.v1",
            "graph": status["graph"],
            "graph_status": status,
            "site_graph": bool(getattr(self.jarvis, "resource_graph_is_site", False)),
            "site_graph_file": (str(self.jarvis.site_graph_file)
                                if getattr(self.jarvis, "site_graph_file", None) else None),
            "present": bool(net),
            "form": "v1" if net else net_status.get("form", "absent"),
        }
        if not net:
            if document["form"] == "absent":
                from jarvis_cd.util.network import net_section_status

                # the graph files may exist but not parse: say so, not "missing"
                status = net_section_status()
                if status["form"] == "unreadable":
                    net_status = {"form": "unreadable", "error": status["error"],
                                  "graph_errors": status["graph_errors"]}
                    document["form"] = "unreadable"
            if document["form"] == "legacy_list":
                document.update(present=True, legacy=net_status.get("legacy"),
                                effective=None)
                document["issues"] = [self._net_legacy_issue(net_status.get("legacy"))]
            elif document["form"] == "unreadable":
                document.update(present=True, readable=False, error=net_status.get("error"))
                document["issues"] = [self._net_unreadable_issue(net_status)]
            else:
                document["issues"] = [self._net_missing_issue()]
            return document
        effective = resolve_launch_network(net, net.get("collected_on") or [])
        document.update(
            {
                "net_schema": net.get("schema_version", NET_SCHEMA),
                "collected_at": net.get("collected_at"),
                "collected_on": net.get("collected_on"),
                "collected_in": net.get("collected_in"),
                "selected": net.get("selected"),
                "override": net.get("override"),
                "effective": {
                    "data": (effective or {}).get("data"),
                    "control": (effective or {}).get("control"),
                    "sources": (effective or {}).get("sources"),
                },
                "networks": net.get("networks"),
            }
        )
        if not net.get("collected_in"):
            document["warnings"] = [
                "net was not collected inside a scheduler allocation; rebuild it "
                "on the compute nodes (jarvis rg build +net_only in a job)"
            ]
        return document

    @staticmethod
    def _net_missing_issue() -> Dict[str, Any]:
        from jarvis_cd.core.issues import make_jarvis_issue

        return make_jarvis_issue(
            kind="resource_graph_net_missing",
            subject="resource graph net",
            message=(
                "The resource graph has no 'net' section. Collect it on the "
                "compute nodes: submit the builtin.resource_graph package with "
                "'jarvis ppl submit', or run 'jarvis rg build +net_only' inside "
                "an allocation."
            ),
            field="resource_graph.net",
            remedy="jarvis ppl submit of builtin.resource_graph (net_only=true)",
        )

    @staticmethod
    def _net_legacy_issue(legacy: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        from jarvis_cd.core.issues import make_jarvis_issue

        fabrics = [entry.get("fabric") for entry in (legacy or {}).get("fabrics") or []]
        issue = make_jarvis_issue(
            kind="resource_graph_net_legacy",
            subject="resource graph net",
            message=(
                "The resource graph's 'net' section is in the legacy list form "
                f"(libfabric entries for fabrics {fabrics}), read as it is. It has "
                "no per-node facts and no data/control selection, so before a "
                "multi-node MPI launch JARVIS collects those facts on the launch "
                "hosts, as it does with no net section. Nothing to answer now."
            ),
            field="resource_graph.net",
            details={"form": "legacy_list", "fabrics": fabrics, "severity": "advisory",
                     "blocking": False},
            remedy=("none needed; to collect ahead of time, submit builtin.resource_graph "
                    "with net_only=true over the compute nodes"),
        )
        issue["severity"] = "advisory"
        issue["blocking"] = False
        return issue

    @staticmethod
    def _net_unreadable_issue(status: Dict[str, Any]) -> Dict[str, Any]:
        from jarvis_cd.core.issues import make_jarvis_issue

        return make_jarvis_issue(
            kind="resource_graph_net_unreadable",
            subject="resource graph net",
            message=(
                "The resource graph's 'net' section can't be read: "
                f"{status.get('error')}. Fix or remove it in the graph file, or "
                "collect the net facts again (builtin.resource_graph net_only=true)."
            ),
            field="resource_graph.net",
            details={"error": status.get("error"),
                     "graph_errors": status.get("graph_errors") or []},
            remedy="fix the graph file, or jarvis ppl submit of builtin.resource_graph "
                   "(net_only=true)",
        )

    def net_set(
        self,
        *,
        data: Optional[str],
        control: Optional[str],
        reason: Optional[str],
        set_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a person's override of the data/control networks."""
        from jarvis_cd.core.issues import JarvisIssueError
        from jarvis_cd.util.network import make_override

        if data is None and control is None:
            raise ValueError("rg net set needs --data and/or --control")
        net = self.resource_graph.net
        if not net:
            # an override needs the v1 facts: say why they are not there
            raise JarvisIssueError(self.net_report().get("issues")
                                   or [self._net_missing_issue()])
        previous = net.get("override") or {}
        override = make_override(
            net, data=data, control=control, reason=reason, set_by=set_by
        )
        for role in ("data", "control"):
            if role not in override and role in previous:
                override[role] = previous[role]
        if previous:
            override["previous"] = {
                key: previous.get(key)
                for key in ("data", "control", "set_at", "set_by", "reason")
            }
        net["override"] = override
        return self._net_saved(self._save(source="net_set", sections=("net",)))

    def net_clear(self) -> Dict[str, Any]:
        """Drop the person's override; the graph selection applies again."""
        net = self.resource_graph.net
        if net and net.get("override"):
            net["override"] = None
            return self._net_saved(self._save(source="net_set", sections=("net",)))
        return self.net_report()

    def _net_saved(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """The net report after a save; with a site graph, says it is a proposal."""
        report = self.net_report()
        if "proposals" in result:
            report["proposed"] = {
                "sections": result.get("proposed") or [],
                "proposals": result["proposals"],
                "note": "the site graph is the cluster's: this change is a proposal "
                        "until jarvis rg confirm net writes it",
            }
        return report

    def show(self):
        """Display the current resource graph YAML: the one file JARVIS reads."""
        default_path = self.jarvis.resource_graph_file
        if not default_path.exists():
            logger.warning("No resource graph found. Run 'jarvis rg build' first.")
            return
        if getattr(self.jarvis, "site_graph_file", None) is not None:
            print(f"# site graph: {default_path}")

        # Read and print raw YAML file contents
        with open(default_path, "r") as f:
            print(f.read())

    def show_node_details(self, hostname: str):
        """
        Show detailed storage information for a specific node.

        :param hostname: Hostname to show details for
        """
        if not self.resource_graph.get_all_nodes():
            # Try to load the current resource graph
            try:
                self.load()
            except FileNotFoundError:
                logger.warning("No resource graph loaded. Run 'jarvis rg build' first.")
                return

        self.resource_graph.print_node_details(hostname)

    def list_nodes(self):
        """List all nodes in the resource graph."""
        if not self.resource_graph.get_all_nodes():
            # Try to load the current resource graph
            try:
                self.load()
            except FileNotFoundError:
                logger.warning(
                    "No nodes in resource graph. Run 'jarvis rg build' first."
                )
                return

        nodes = self.resource_graph.get_all_nodes()

        logger.info(f"Nodes in resource graph ({len(nodes)}):")
        for node in sorted(nodes):
            storage_count = len(self.resource_graph.get_node_storage(node))
            logger.info(f"  {node}: {storage_count} storage devices")

    def filter_by_type(self, dev_type: str):
        """
        Show storage devices filtered by type.

        :param dev_type: Device type to filter by (ssd, hdd, etc.)
        """
        if not self.resource_graph.get_all_nodes():
            logger.warning("No resource graph loaded. Run 'jarvis rg build' first.")
            return

        filtered = self.resource_graph.filter_by_type(dev_type)

        if not filtered:
            logger.warning(f"No {dev_type} devices found")
            return

        logger.info(f"=== {dev_type.upper()} Storage Devices ===")
        for hostname, devices in filtered.items():
            logger.info(f"\n{hostname}:")
            for device in devices:
                perf_info = ""
                if (
                    device.randwrite_4k_bw != "unknown"
                    and device.seqwrite_1m_bw != "unknown"
                ):
                    perf_info = (
                        f" [4K: {device.randwrite_4k_bw}, 1M: {device.seqwrite_1m_bw}]"
                    )
                logger.info(f"  {device.mount}: {device.avail}{perf_info}")

    def get_common_mounts(self) -> List[str]:
        """Get list of common mount points."""
        return list(self.resource_graph.get_common_storage().keys())

    def show_path(self):
        """Show the path to the one resource graph file JARVIS reads."""
        default_path = self.jarvis.resource_graph_file

        if default_path.exists():
            # Print only the path for shell command substitution
            print(default_path)
        else:
            # Exit with error code for missing file
            print(f"Error: No resource graph found at {default_path}", file=sys.stderr)
            print("Run 'jarvis rg build' to create a resource graph", file=sys.stderr)
            sys.exit(1)
