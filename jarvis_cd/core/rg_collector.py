"""
Resource graph collector: storage devices, performance metrics and network
interfaces of the current machine, printed as JSON.

``jarvis rg build`` runs it on every node as
``<python> -m jarvis_cd.core.rg_collector`` with the absolute interpreter of
the running JARVIS, so it works from a venv, pipx or module install that is
not on ``PATH``. ``bin/jarvis_resource_graph`` is a thin wrapper around it.
"""
import json
import os
import sys
import time
import threading
import tempfile
import shutil
import socket
from pathlib import Path
from typing import Dict, List, Any, Optional

from jarvis_cd.util.argparse import ArgParse
from jarvis_cd.util.network import collect_local_interfaces
from jarvis_cd.shell import LocalExec, LocalExecInfo


def _find_accessible_mount_path(mount_point: str) -> Optional[str]:
    """
    Find an accessible path for a mount point by trying common user locations.
    
    :param mount_point: Base mount point to check
    :return: Accessible path or None if no access possible
    """
    # Get current user
    current_user = os.getenv('USER', os.getenv('USERNAME', 'unknown'))
    
    # List of paths to try in order of preference
    paths_to_try = [
        mount_point,  # Try original mount point first
        f"{mount_point}/{current_user}",  # Try /$USER
        f"{mount_point}/home/{current_user}",  # Try /home/$USER
    ]
    
    for test_path in paths_to_try:
        try:
            test_path_obj = Path(test_path)
            if test_path_obj.exists() and os.access(test_path, os.W_OK):
                return test_path
        except Exception:
            # Continue to next path if this one fails
            continue
    
    # No accessible path found
    return None


def get_mount_info() -> List[Dict[str, Any]]:
    """Get information about mounted filesystems accessible to current user."""
    mounts = []
    
    try:
        # Read /proc/mounts for mount information
        with open('/proc/mounts', 'r') as f:
            mount_lines = f.readlines()
    except Exception as e:
        print(f"Error reading mount info: {e}", file=sys.stderr)
        return mounts
    
    for line in mount_lines:
        parts = line.strip().split()
        if len(parts) < 6:
            continue
            
        device, mount_point, fs_type, options = parts[0], parts[1], parts[2], parts[3]
        
        # Skip virtual filesystems and special mounts
        if device.startswith('/dev/') and fs_type not in ['proc', 'sysfs', 'devpts', 'tmpfs', 'devtmpfs']:
            # Check if current user has write access to mount point or common user paths
            accessible_path = _find_accessible_mount_path(mount_point)
            if accessible_path:
                mount_info = {
                    'device': device,
                    'mount': accessible_path,
                    'fs_type': fs_type,
                    'options': options.split(','),
                    'needs_root': False
                }
                mounts.append(mount_info)
            else:
                # Skip inaccessible mount points entirely
                continue
                
    return mounts


def get_device_info(device_path: str) -> Dict[str, Any]:
    """Get detailed device information using system tools."""
    info = {
        'parent': None,
        'model': None,
        'uuid': None,
        'dev_type': 'unknown'
    }
    
    try:
        # Get parent device (e.g., /dev/sdb1 -> /dev/sdb)
        if device_path.endswith(tuple('0123456789')):
            # Remove partition number
            import re
            info['parent'] = re.sub(r'\d+$', '', device_path)
        else:
            info['parent'] = device_path
            
        # Get filesystem UUID using blkid
        try:
            exec_info = LocalExecInfo(collect_output=True, hide_output=True)
            result = LocalExec(f'blkid {device_path}', exec_info)
            if result.exit_code.get('localhost', 1) == 0:
                # Parse UUID from blkid output
                import re
                output = result.stdout.get('localhost', '')
                uuid_match = re.search(r'UUID="([^"]+)"', output)
                if uuid_match:
                    info['uuid'] = uuid_match.group(1)
        except Exception:
            pass
            
        # Get device model using lsblk
        try:
            exec_info = LocalExecInfo(collect_output=True, hide_output=True)
            result = LocalExec(f'lsblk -no MODEL {info["parent"]}', exec_info)
            if result.exit_code.get('localhost', 1) == 0:
                model = result.stdout.get('localhost', '').strip()
                if model:
                    info['model'] = model
        except Exception:
            pass
            
        # Determine device type (SSD vs HDD)
        try:
            parent_name = os.path.basename(info['parent'])
            rotational_path = f'/sys/block/{parent_name}/queue/rotational'
            if os.path.exists(rotational_path):
                with open(rotational_path, 'r') as f:
                    is_rotational = f.read().strip() == '1'
                    info['dev_type'] = 'hdd' if is_rotational else 'ssd'
        except Exception:
            pass
            
    except Exception as e:
        print(f"Error getting device info for {device_path}: {e}", file=sys.stderr)
        
    return info


def get_filesystem_space(mount_point: str) -> Optional[str]:
    """Get available space for filesystem."""
    try:
        stat = shutil.disk_usage(mount_point)
        # Convert to human readable format
        available_bytes = stat.free
        
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if available_bytes < 1024.0:
                return f"{available_bytes:.1f}{unit}"
            available_bytes /= 1024.0
        return f"{available_bytes:.1f}PB"
    except Exception as e:
        print(f"Error getting filesystem space for {mount_point}: {e}", file=sys.stderr)
        return None


def benchmark_storage(mount_point: str, duration: int = 25) -> Dict[str, str]:
    """
    Benchmark storage performance using dd commands.
    
    :param mount_point: Mount point to benchmark
    :param duration: Duration in seconds to run benchmark
    :return: Dictionary with benchmark results
    """
    results = {
        '4k_randwrite_bw': 'unknown',
        '1m_seqwrite_bw': 'unknown'
    }
    
    try:
        # Create a temporary test directory
        test_dir = Path(mount_point) / f'jarvis_bench_{os.getpid()}'
        test_dir.mkdir(exist_ok=True)
        
        def benchmark_4k_randwrite():
            """Benchmark 4KB random write performance."""
            try:
                test_file = test_dir / 'test_4k_rand'
                # Use dd with small block size for random-like behavior
                cmd = f'dd if=/dev/zero of={test_file} bs=4K count=1000 oflag=direct,sync'
                
                start_time = time.time()
                exec_info = LocalExecInfo(collect_output=True, hide_output=True)
                result = LocalExec(cmd, exec_info)
                end_time = time.time()
                
                if result.exit_code.get('localhost', 1) == 0:
                    # Calculate bandwidth
                    elapsed = end_time - start_time
                    bytes_written = 4 * 1024 * 1000  # 4KB * 1000 blocks
                    bw_bps = bytes_written / elapsed
                    bw_mbps = bw_bps / (1024 * 1024)
                    results['4k_randwrite_bw'] = f"{bw_mbps:.1f}mbps"
                    
                # Clean up
                test_file.unlink(missing_ok=True)
                
            except Exception as e:
                print(f"4K benchmark error: {e}", file=sys.stderr)
                
        def benchmark_1m_seqwrite():
            """Benchmark 1MB sequential write performance."""
            try:
                test_file = test_dir / 'test_1m_seq'
                # Use dd with large block size for sequential writes
                cmd = f'dd if=/dev/zero of={test_file} bs=1M count=100 oflag=direct'
                
                start_time = time.time()
                exec_info = LocalExecInfo(collect_output=True, hide_output=True)
                result = LocalExec(cmd, exec_info)
                end_time = time.time()
                
                if result.exit_code.get('localhost', 1) == 0:
                    # Calculate bandwidth
                    elapsed = end_time - start_time
                    bytes_written = 1024 * 1024 * 100  # 1MB * 100 blocks
                    bw_bps = bytes_written / elapsed
                    bw_mbps = bw_bps / (1024 * 1024)
                    results['1m_seqwrite_bw'] = f"{bw_mbps:.1f}mbps"
                    
                # Clean up
                test_file.unlink(missing_ok=True)
                
            except Exception as e:
                print(f"1M benchmark error: {e}", file=sys.stderr)
        
        # Run benchmarks in parallel threads
        thread_4k = threading.Thread(target=benchmark_4k_randwrite)
        thread_1m = threading.Thread(target=benchmark_1m_seqwrite)
        
        thread_4k.start()
        thread_1m.start()
        
        # Wait for completion with timeout
        thread_4k.join(timeout=duration//2 + 5)
        thread_1m.join(timeout=duration//2 + 5)
        
        # Clean up test directory
        test_dir.rmdir()
        
    except Exception as e:
        print(f"Benchmark error for {mount_point}: {e}", file=sys.stderr)
        
    return results


def collect_storage_resources(benchmark: bool = True) -> Dict[str, Any]:
    """Collect all storage resources for this machine."""
    # Get hostname using LocalExec
    exec_info = LocalExecInfo(collect_output=True, hide_output=True)
    hostname_result = LocalExec('hostname', exec_info)
    hostname = hostname_result.stdout.get('localhost', 'unknown').strip()
    
    resources = {
        'hostname': hostname,
        'fs': []
    }
    
    # Get mount information
    mounts = get_mount_info()
    
    for mount_info in mounts:
        device_path = mount_info['device']
        mount_point = mount_info['mount']
        
        print(f"Collecting info for {device_path} mounted at {mount_point}", file=sys.stderr)
        
        # Get device details
        device_info = get_device_info(device_path)
        
        # Get filesystem space
        avail_space = get_filesystem_space(mount_point)
        
        # Combine all information
        fs_entry = {
            'device': device_path,
            'mount': mount_point,
            'fs_type': mount_info['fs_type'],
            'needs_root': mount_info['needs_root'],
            'shared': False,  # Will be determined by resource graph analysis
            **device_info,
            'avail': avail_space  # Set after device_info to avoid being overwritten
        }
        
        # Add performance benchmarks if requested
        if benchmark:
            print(f"Benchmarking {mount_point}...", file=sys.stderr)
            bench_results = benchmark_storage(mount_point)
            fs_entry.update(bench_results)
        else:
            fs_entry.update({
                '4k_randwrite_bw': 'not_measured',
                '1m_seqwrite_bw': 'not_measured'
            })
            
        resources['fs'].append(fs_entry)
        
    return resources


class ResourceGraphCLI(ArgParse):
    """CLI for resource graph collection"""
    
    def define_options(self):
        """Define command line options"""
        self.add_menu('')
        self.add_cmd('', keep_remainder=False)
        self.add_args([
            {
                'name': 'no_benchmark',
                'msg': 'Skip performance benchmarking',
                'type': bool,
                'default': False
            },
            {
                'name': 'net_only',
                'msg': 'Collect only network interfaces (fast, no storage scan)',
                'type': bool,
                'default': False
            },
            {
                'name': 'output',
                'msg': 'Output file (default: stdout)',
                'type': str,
                'aliases': ['o']
            },
            {
                'name': 'duration',
                'msg': 'Benchmark duration in seconds',
                'type': int,
                'default': 25,
                'aliases': ['d']
            }
        ])
        
    def main_menu(self):
        """Handle the resource collection"""
        try:
            # Collect resources
            benchmark = not self.kwargs.get('no_benchmark', False)
            if self.kwargs.get('net_only', False):
                resources = {'hostname': socket.gethostname(), 'fs': []}
            else:
                resources = collect_storage_resources(benchmark=benchmark)
            resources['net'] = collect_local_interfaces()
            from jarvis_cd.util.placement import cpu_topology

            resources['cpu'] = cpu_topology()
            
            # Output results
            output_data = json.dumps(resources, indent=2)
            
            output_file = self.kwargs.get('output')
            if output_file:
                with open(output_file, 'w') as f:
                    f.write(output_data)
                print(f"Resource data written to {output_file}", file=sys.stderr)
            else:
                print(output_data)
                
        except KeyboardInterrupt:
            print("\nCollection interrupted by user", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"Error during collection: {e}", file=sys.stderr)
            sys.exit(1)


def collector_command(
    *,
    net_only: bool = False,
    benchmark: bool = True,
    duration: int = 25,
    ucx_info: Optional[str] = None,
) -> str:
    """The shell command that runs this collector on any node of the cluster.

    It names the running interpreter by absolute path (not realpath: a venv's
    ``python`` is a symlink whose target has no JARVIS on it) and puts the
    directory holding ``jarvis_cd`` on ``PYTHONPATH``, so a remote shell
    needs neither an activated environment nor ``jarvis_resource_graph`` on
    ``PATH``. The install must be on a filesystem the nodes share.
    """
    import shlex

    package_root = Path(__file__).resolve().parent.parent.parent
    parts = [
        "env",
        f"PYTHONPATH={shlex.quote(str(package_root))}",
    ]
    # Every node checks UCX with the explicit override, else the MPI's own
    # linked ucx_info, else whatever ucx_info this (job) environment resolves.
    resolved_ucx = os.environ.get("JARVIS_UCX_INFO") or ucx_info or shutil.which("ucx_info")
    if resolved_ucx:
        parts.append(f"JARVIS_UCX_INFO={shlex.quote(os.path.abspath(resolved_ucx))}")
    parts += [
        shlex.quote(os.path.abspath(sys.executable)),
        "-m",
        "jarvis_cd.core.rg_collector",
    ]
    if net_only:
        parts.append("+net_only")
    elif not benchmark:
        parts.append("+no_benchmark")
    if duration != 25 and not net_only:
        parts.extend(["--duration", str(int(duration))])
    return " ".join(parts)


def collect_net_facts(
    hosts: List[str],
    *,
    ssh_port: Optional[int] = None,
    ucx_info: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the net-only collector on ``hosts`` (this node locally, others by ssh).

    Returns ``{"facts": {host: net facts}, "failures": {host: failure}}``.
    Read-only: the collector reads ``ip``, sysfs and ``ucx_info``.
    """
    from concurrent.futures import ThreadPoolExecutor

    cmd = collector_command(net_only=True, ucx_info=ucx_info)
    me = socket.gethostname()
    local = {"localhost", "127.0.0.1", me, me.split(".", 1)[0]}
    facts: Dict[str, Dict[str, Any]] = {}
    failures: Dict[str, Dict[str, Any]] = {}

    def tail(text: Any, limit: int = 2000) -> str:
        text = str(text or "")
        return text if len(text) <= limit else "…" + text[-limit:]

    def one(host: str) -> None:
        via = "local" if host in local else "ssh"
        exit_code, stderr = None, ""

        def failed(reason: str) -> None:
            failures[host] = {"host": host, "via": via, "reason": reason,
                              "exit_code": exit_code, "stderr": tail(stderr),
                              "command": cmd}

        try:
            if via == "local":
                executor = LocalExec(cmd, LocalExecInfo(collect_output=True,
                                                        hide_output=True))
            else:
                from jarvis_cd.shell import Exec, PsshExecInfo
                from jarvis_cd.util.hostfile import Hostfile

                info = PsshExecInfo(
                    hostfile=Hostfile(hosts=[host], find_ips=False),
                    collect_output=True, hide_output=True,
                    **({"port": ssh_port} if ssh_port else {}),
                )
                executor = Exec(cmd, info)
                executor.run()
            key = host if host in executor.exit_code else "localhost"
            exit_code = executor.exit_code.get(key, 1)
            stderr = executor.stderr.get(key, "")
            if exit_code != 0:
                return failed("collector exited non-zero")
            output = executor.stdout.get(key, "")
            if not output.strip():
                return failed("collector printed nothing")
            try:
                net = json.loads(output).get("net")
            except (ValueError, AttributeError) as error:
                return failed(f"collector output is not JSON: {error}")
            if not isinstance(net, dict):
                return failed("collector returned no net facts")
            facts[host] = net
        except Exception as error:
            failed(f"error running the collector: {error}")

    unique = list(dict.fromkeys(hosts))
    with ThreadPoolExecutor(max_workers=max(1, min(len(unique), 16))) as pool:
        list(pool.map(one, unique))
    return {"facts": facts, "failures": failures}


def collect_failure_issue(
    nodes: List[str],
    collected: List[str],
    failures: List[Dict[str, Any]],
    *,
    stage: Optional[str] = None,
) -> Dict[str, Any]:
    """The typed issue for a net collection that missed some or all nodes.

    ``stage="launch"`` is the collection an MPI launch runs on its hosts
    first: the launch is refused rather than sent out with no network.
    """
    from jarvis_cd.core.issues import make_jarvis_issue

    failed_hosts = [item["host"] for item in failures]
    partial = bool(collected)
    kind = "resource_graph_collect_partial" if partial else "resource_graph_collect_failed"
    if partial:
        message = (f"The resource graph collector failed on {len(failed_hosts)} of "
                   f"{len(nodes)} nodes ({', '.join(failed_hosts)})")
    else:
        message = (f"The resource graph collector returned no data from any of the "
                   f"{len(nodes)} nodes")
    if stage == "launch":
        message += ("; the MPI launch was refused, because these hosts have no "
                    "network facts and a launch without them can hang or fail.")
    else:
        message += "; the graph was not changed."
    stderr = "; ".join(
        f"{item['host']}: {str(item.get('stderr') or item.get('reason')).strip()[:200]}"
        for item in failures
    )
    if stderr:
        message += f" Per-host errors: {stderr}"
    details: Dict[str, Any] = {"nodes": list(nodes), "collected_hosts": list(collected),
                               "failed_hosts": list(failures)}
    if stage:
        details["stage"] = stage
    return make_jarvis_issue(
        kind=kind,
        subject="resource graph collection",
        message=message,
        identity={"nodes": sorted(nodes), "failed_hosts": sorted(failed_hosts),
                  **({"stage": stage} if stage else {})},
        field="resource_graph.net",
        details=details,
        remedy=(
            "Check that the JARVIS install is on a filesystem every node "
            "mounts and that ssh to each failed host works, then "
            + ("submit the pipeline again" if stage == "launch"
               else "submit builtin.resource_graph again")
        ),
    )


def main():
    """Main entry point for resource collection."""
    cli = ResourceGraphCLI()
    cli.define_options()
    cli.parse(sys.argv[1:])


if __name__ == '__main__':
    main()