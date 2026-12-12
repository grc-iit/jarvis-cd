"""The one program of a JARVIS batch job: ``python -m jarvis_cd.submit.entry``.

PSI/J starts it as a single process on the first node of the allocation.
It writes the JARVIS hostfile from ``PSIJ_NODEFILE`` (every allocated node,
in allocation order, once), or, for the local executor, from the hosts the
submission sealed (``--nodefile``), binds the scheduler identity to the execution
record, runs the pipeline (or its install) as a child, and stops it on
scheduler TERM or on the stop-request file ``jarvis execution stop`` writes.
It finalizes the execution record and writes the return code to
``<work-dir>/exit_code``, which status reads first.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from jarvis_cd.core.scheduler import EXIT_CODE_NAME, STOP_REQUEST_NAME, _write_atomic
from jarvis_cd.core.queues import allocation_identity


def allocation_hosts(nodefile: Optional[str], suffix: str = "") -> List[str]:
    """Allocated hosts, once each, in allocation order (``host_slice`` indexes them).

    ``PSIJ_NODEFILE`` names a file with one line per process slot; LSF sets
    it to the host list itself. No allocation means this host.
    """
    text = ""
    if nodefile:
        path = Path(nodefile)
        text = path.read_text(encoding="utf-8") if path.is_file() else nodefile
    hosts: List[str] = []
    for host in text.split():
        if host and host not in hosts:
            hosts.append(host)
    return [host + suffix for host in hosts] or ["localhost"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class _Termination:
    def __init__(self) -> None:
        self.signal_name: Optional[str] = None

    def __call__(self, signum: int, _frame: object) -> None:
        self.signal_name = signal.Signals(signum).name.removeprefix("SIG")


def _pipeline_commands(arguments: argparse.Namespace, action: str) -> List[List[str]]:
    yaml_path = (
        str(Path(arguments.snapshot_dir) / "pipeline.yaml")
        if arguments.snapshot_dir
        else arguments.pipeline_yaml
    )
    if action == "stop":
        return [[sys.executable, "-m", "jarvis_cd.submit.stop", yaml_path]]
    cli = [sys.executable, "-m", "jarvis_cd.core.cli"]
    extra = list(arguments.action_arg or [])
    return [cli + ["ppl", action, "yaml", yaml_path] + extra]


def _environment(arguments: argparse.Namespace, action: str) -> dict:
    env = dict(os.environ)
    if arguments.snapshot_dir:
        env["JARVIS_PIPELINE_SNAPSHOT_DIR"] = str(arguments.snapshot_dir)
        if arguments.jarvis_root:
            env["JARVIS_ROOT"] = str(arguments.jarvis_root)
        if arguments.install_on_load and action == "run":
            env["JARVIS_INSTALL_ON_LOAD"] = arguments.install_on_load
    return env


def _kill_and_reap(proc: subprocess.Popen, reap_timeout: float) -> bool:
    """Kill ``proc`` and its process group/tree, then wait up to ``reap_timeout`` s."""
    _signal_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
    try:
        proc.wait(timeout=reap_timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def _run_steps(commands: List[List[str]], env: dict,
               timeout: Optional[float] = None, *,
               reap_timeout: float = 2.0) -> int:
    deadline = None if timeout is None else time.monotonic() + timeout
    interrupted = _Termination() if timeout is not None else None
    previous_sigterm = (
        signal.signal(signal.SIGTERM, interrupted)
        if interrupted is not None
        else None
    )
    try:
        for command in commands:
            if interrupted is not None and interrupted.signal_name:
                return 143
            if deadline is not None and deadline - time.monotonic() <= 0:
                return 124
            popen_kwargs: dict = {"env": env}
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(command, **popen_kwargs)
            while True:
                if interrupted is not None and interrupted.signal_name:
                    _kill_and_reap(proc, reap_timeout)
                    return 143
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        reaped = _kill_and_reap(proc, reap_timeout)
                        if not reaped:
                            print(
                                f"JARVIS: step pid={proc.pid} still running after KILL "
                                f"({reap_timeout:g}s); abandoning and returning rc=124",
                                file=sys.stderr,
                                flush=True,
                            )
                        return 124
                    wait_for: Optional[float] = (
                        min(remaining, 1.0) if interrupted is not None else remaining
                    )
                else:
                    wait_for = 1.0 if interrupted is not None else None
                try:
                    code = proc.wait(timeout=wait_for)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if code:
                return code
        return 0
    finally:
        if interrupted is not None and previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)


def _signal_tree(child: subprocess.Popen, signum: int) -> None:
    # Avoid importing psutil during an emergency kill on POSIX: if the shared
    # filesystem is stalled, importing from site-packages can block on NFS.
    # Use psutil if it is already loaded or on hosts without process groups.
    killpg = getattr(os, "killpg", None)
    psutil_mod = sys.modules.get("psutil")
    if psutil_mod is None and killpg is None:
        try:
            import psutil as psutil_mod
        except Exception:
            psutil_mod = None
    if psutil_mod is not None:
        try:
            for process in psutil_mod.Process(child.pid).children(recursive=True):
                try:
                    process.send_signal(signum)
                except psutil_mod.Error:
                    pass
        except Exception:
            pass
    try:
        if killpg is None:
            raise OSError("no process groups on this host")
        killpg(child.pid, signum)
    except OSError:
        try:
            if signum == getattr(signal, "SIGKILL", None):
                child.kill()
            else:
                child.send_signal(signum)
        except OSError:
            pass


class Entry:
    def __init__(self, arguments: argparse.Namespace):
        self.arguments = arguments
        self.work_dir = Path(arguments.work_dir)
        self.stop_file = self.work_dir / STOP_REQUEST_NAME
        snapshot = Path(arguments.snapshot_dir) if arguments.snapshot_dir else None
        self.root = snapshot.parent if snapshot is not None else None

    def stop_requested(self) -> bool:
        """Whether the stop-request file exists, as the filesystem's server sees it.

        The file is usually written on another host (the login node). An NFS
        client answers ``stat`` of a missing name from its negative-lookup
        cache until its cached attributes of the directory expire (acdirmin
        to acdirmax, 30 to 60 s by default), so ``exists()`` lags the write.
        Opening the directory makes the client revalidate it (close-to-open),
        and the listing then read is current.
        """
        try:
            with os.scandir(self.work_dir) as entries:
                return any(entry.name == STOP_REQUEST_NAME for entry in entries)
        except OSError:
            return self.stop_file.exists()

    def _stop_requested_at(self) -> str:
        try:
            stamp = json.loads(self.stop_file.read_text(encoding="utf-8")).get("requested_at")
        except (OSError, ValueError, AttributeError):
            stamp = None
        return str(stamp or "at an unknown time")

    def _seen_lag(self) -> Optional[dict]:
        """When the stop request was written and when this job saw it, on one clock.

        ``requested_at`` is the writer's clock (usually the login node's) and this
        job runs on another host, so the two are never compared. Both ends are the
        filesystem's own times instead: the request file's mtime and that of a
        probe this job writes beside it now. Returns ``written_at``, ``seen_at``
        and ``lag_s``, all on the file server's clock.
        """
        probe = self.work_dir / f".stop-seen-{os.getpid()}"
        try:
            written = self.stop_file.stat().st_mtime
            probe.write_bytes(b"")
            seen = probe.stat().st_mtime
        except OSError:
            return None
        finally:
            try:
                probe.unlink()
            except OSError:
                pass

        def stamp(epoch: float) -> str:
            return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")

        seen = max(seen, written)
        return {"clock": "file_server", "written_at": stamp(written), "seen_at": stamp(seen),
                "lag_s": round(seen - written, 1)}

    def _stop_reached(self) -> List[str]:
        """The packages whose ``stop()`` finished in this execution (``stopped-packages.json``)."""
        if not self.arguments.snapshot_dir:
            return []
        path = Path(self.arguments.snapshot_dir) / "stopped-packages.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [str(item) for item in (data.get("packages") or [])] if isinstance(data, dict) else []

    def _stop_window(self) -> Optional[dict]:
        """The latest end the stopped packages declared (``Pkg.stopping_within``), if any."""
        if not self.arguments.snapshot_dir:
            return None
        from jarvis_cd.core.stop_window import read_stop_windows, stop_window_summary

        return stop_window_summary(read_stop_windows(Path(self.arguments.snapshot_dir)))

    def _record_termination(self, phase: str, signal_name: Optional[str] = None,
                            stop_return_code: Optional[int] = None,
                            child_reaped: Optional[bool] = None,
                            child_ended: Optional[str] = None,
                            child_return_code: Optional[int] = None,
                            stop_wait: Optional[int] = None,
                            stop_window: Optional[dict] = None,
                            stop_timed_out: Optional[bool] = None,
                            stop_timeout: Optional[float] = None,
                            stop_reached: Optional[List[str]] = None,
                            seen_lag_s: Optional[float] = None,
                            request_seen: Optional[dict] = None) -> Optional[str]:
        if self.root is None:
            return None
        from jarvis_cd.core.execution import record_scheduler_termination

        try:
            return record_scheduler_termination(
                self.root, self.root.name, phase=phase, signal_name=signal_name,
                stop_return_code=stop_return_code, child_reaped=child_reaped,
                child_ended=child_ended, child_return_code=child_return_code,
                stop_wait=stop_wait, stop_window=stop_window,
                stop_timed_out=stop_timed_out, stop_timeout=stop_timeout,
                stop_reached=stop_reached, seen_lag_s=seen_lag_s,
                request_seen=request_seen)
        except Exception as exc:
            print(f"JARVIS: could not record termination: {exc}", file=sys.stderr)
            return None

    def activate(self) -> None:
        if self.root is None:
            return
        from jarvis_cd.core.execution import activate_scheduler_execution

        identity = allocation_identity()
        provider = self.arguments.provider
        if identity is not None and identity[0] == provider:
            native_id, cluster = identity[1], identity[2]
        else:
            # the local executor's job id is the launcher's pid
            native_id, cluster = str(os.getppid()), None
        activate_scheduler_execution(self.root, self.root.name, provider, native_id, cluster)

    def write_hostfile(self) -> None:
        hosts = allocation_hosts(self.arguments.nodefile or os.environ.get("PSIJ_NODEFILE"),
                                 self.arguments.suffix or "")
        if len(hosts) < self.arguments.nodes:
            raise RuntimeError(
                f"the allocation has {len(hosts)} nodes but the pipeline needs "
                f"{self.arguments.nodes}")
        hostfile = Path(self.arguments.hostfile)
        _write_atomic(hostfile, "".join(f"{host}\n" for host in hosts), 0o644)
        print(f"Wrote hostfile: {hostfile}")
        print("".join(f"{host}\n" for host in hosts), end="", flush=True)

    def _wait_for_exit(self, child: subprocess.Popen, seconds: int) -> bool:
        """Wait up to ``seconds`` for the child to exit without a signal from JARVIS.

        A package's ``stop()`` asks its application to end; many do so
        asynchronously (a file they poll, a signal handled at the next step),
        so ``ppl stop`` returning does not mean the application has ended.
        A scheduler TERM arriving meanwhile ends the wait early.
        """
        interrupted = _Termination()
        previous = signal.signal(signal.SIGTERM, interrupted)
        try:
            deadline = time.monotonic() + seconds
            while child.poll() is None:
                if interrupted.signal_name:
                    print(f"JARVIS: {interrupted.signal_name} received while waiting "
                          "for the pipeline child to exit", flush=True)
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    child.wait(timeout=min(remaining, 1.0))
                except subprocess.TimeoutExpired:
                    pass
            return True
        finally:
            signal.signal(signal.SIGTERM, previous)

    def terminate(self, child: subprocess.Popen, signal_name: Optional[str],
                  by_file: bool) -> int:
        """Stop the pipeline child on a stop request or a scheduler TERM.

        For a stop request on a run, ``ppl stop`` calls each package's
        ``stop()``, and when it succeeds the child gets ``stop_wait`` seconds
        to exit on its own before it is signalled, or longer when a package
        said its application ends later (``Pkg.stopping_within``; recorded
        as ``termination.stop_window``, and still bounded by the job's time
        limit). Otherwise (a failed or
        timed-out ``ppl stop``, a cancel, a scheduler TERM) the child and its
        descendants are TERMed at once. A TERMed child gets ``stop_grace``
        seconds before KILL. ``termination.child_ended`` records which
        happened.
        """
        written = self._stop_requested_at() if by_file else None
        seen = self._seen_lag() if by_file else None
        lag = seen["lag_s"] if seen else None
        reason = self._record_termination(phase="received",
                                          signal_name=signal_name or "TERM",
                                          seen_lag_s=lag, request_seen=seen)
        if reason is None:
            reason = "stop_request" if by_file else "scheduler"
        print(f"JARVIS: termination reason={reason}", flush=True)
        if by_file:
            # Two hosts' clocks: the writer's stamp and this job's, each said for itself.
            after = f" ({lag:.1f} s after the write, on the file server's clock)" if lag is not None else ""
            print(f"JARVIS: stop request written {written} (writer's clock), "
                  f"seen {_utc_now()} (this job's clock){after}", flush=True)
        stop_rc: Optional[int] = None
        stop_wait: Optional[int] = None
        ended_on_its_own = False
        action = self.arguments.action
        if reason == "stop_request" and action == "run":
            print("JARVIS: ppl stop BEGIN", flush=True)
            stop_rc = _run_steps(_pipeline_commands(self.arguments, "stop"),
                                 _environment(self.arguments, "stop"),
                                 timeout=self.arguments.stop_timeout)
            print(f"JARVIS: ppl stop END rc={stop_rc}", flush=True)
            # Kept before any signal: a cancel that cuts the rest short leaves it on record.
            timed_out = stop_rc == 124
            reached = self._stop_reached()
            self._record_termination(phase="stop_ended", stop_return_code=stop_rc,
                                     stop_timed_out=timed_out,
                                     stop_timeout=self.arguments.stop_timeout,
                                     stop_reached=reached)
            if stop_rc:
                done = ", ".join(reached) if reached else "none"
                print(("JARVIS: ppl stop did not finish within "
                       f"{self.arguments.stop_timeout}s" if timed_out
                       else f"JARVIS: ppl stop failed rc={stop_rc}")
                      + f"; packages whose stop() finished: {done}; "
                      "this is not a clean stop, TERMing the pipeline child", flush=True)
            if stop_rc == 0:
                wait_seconds: int = self.arguments.stop_wait
                window = self._stop_window()
                if window is not None:
                    left = int(window["until_epoch"] - time.time() + 0.999)
                    print(f"JARVIS: the application is stopping; it said it ends by "
                          f"{window['until']}", flush=True)
                    self._record_termination(phase="stopping", stop_window=window)
                    wait_seconds = max(wait_seconds, min(left, 86400))
                stop_wait = wait_seconds
                print(f"JARVIS: waiting up to {wait_seconds}s for the pipeline child "
                      "to exit on its own", flush=True)
                ended_on_its_own = self._wait_for_exit(child, wait_seconds)
        if ended_on_its_own:
            reaped = True
            child_ended = "on_its_own"
            print(f"JARVIS: pipeline child exited on its own rc={child.returncode}",
                  flush=True)
            # Orphans left in the child's process group, if any; the reaped
            # child's pid is not walked, since it may already be reused.
            killpg = getattr(os, "killpg", None)
            if killpg is not None:
                try:
                    killpg(child.pid, signal.SIGTERM)
                except OSError:
                    pass
        else:
            if child.poll() is None and stop_wait is not None:
                print("JARVIS: pipeline child still running after stop; sending TERM",
                      flush=True)
            child_ended = "on_its_own" if child.poll() is not None else "after_term"
            reaped = True
            _signal_tree(child, signal.SIGTERM)
            try:
                child.wait(timeout=self.arguments.stop_grace)
            except subprocess.TimeoutExpired:
                print("JARVIS: pipeline child ignored TERM; sending KILL", flush=True)
                _signal_tree(child, getattr(signal, "SIGKILL", signal.SIGTERM))
                child_ended = "after_kill"
                # A process stuck in uninterruptible I/O (a stalled shared filesystem)
                # outlives KILL; the record must not wait on it forever.
                try:
                    child.wait(timeout=self.arguments.stop_grace)
                except subprocess.TimeoutExpired:
                    reaped = False
                    print("JARVIS: pipeline child still running after KILL "
                          f"({self.arguments.stop_grace}s); recording and leaving it",
                          flush=True)
        print(f"JARVIS: pipeline child {'reaped' if reaped else 'not reaped'} "
              f"({child_ended})", flush=True)
        self._record_termination(phase="stopped", stop_return_code=stop_rc,
                                 child_reaped=reaped, child_ended=child_ended,
                                 child_return_code=child.returncode,
                                 stop_wait=stop_wait)
        if reason == "stop_request":
            return 0 if not stop_rc else 1
        return 143

    def run_pipeline(self) -> int:
        action = self.arguments.action
        env = _environment(self.arguments, action)
        commands = _pipeline_commands(self.arguments, action)
        code = _run_steps(commands[:-1], env)
        if code:
            return code
        termination = _Termination()
        signal.signal(signal.SIGTERM, termination)
        child = subprocess.Popen(commands[-1], env=env, start_new_session=True)
        while True:
            try:
                code: Optional[int] = child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                code = None
            by_file = code is None and self.stop_requested()
            # A scheduler TERM reaches the child too, and it can exit first;
            # the termination is still recorded, not the child's own code.
            if termination.signal_name or by_file:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                return self.terminate(child, termination.signal_name, by_file)
            if code is not None:
                return code

    def main(self) -> int:
        code = 1
        try:
            self.activate()
            self.write_hostfile()
            code = self.run_pipeline()
        except Exception as exc:
            print(f"JARVIS: {exc}", file=sys.stderr, flush=True)
            code = 1
        finally:
            if self.root is not None:
                from jarvis_cd.core.execution import finalize_execution

                print(f"JARVIS: finalizing execution record (exit {code})", flush=True)
                try:
                    finalize_execution(self.root, self.root.name, code)
                except Exception as exc:
                    print(f"Could not persist JARVIS execution state: {exc}",
                          file=sys.stderr, flush=True)
                    code = code or 1
            _write_atomic(self.work_dir / EXIT_CODE_NAME, f"{code}\n", 0o644)
        return code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m jarvis_cd.submit.entry")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--hostfile", required=True)
    # local executor: the hosts sealed at submit, since PSIJ_NODEFILE is only localhost
    parser.add_argument("--nodefile")
    parser.add_argument("--suffix")
    parser.add_argument("--nodes", type=int, default=1)
    parser.add_argument("--stop-timeout", type=int, default=60)
    parser.add_argument("--stop-wait", type=int, default=120)
    parser.add_argument("--stop-grace", type=int, default=20)
    parser.add_argument("--action", choices=("run", "install"), default="run")
    parser.add_argument("--action-arg", action="append")
    # The job never resolves the mutable current pipeline: concurrent jobs on
    # one JARVIS root would race on it.
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot-dir")
    source.add_argument("--pipeline-yaml")
    parser.add_argument("--jarvis-root")
    parser.add_argument("--install-on-load", choices=("install", "check", "skip"))
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    return Entry(_parser().parse_args(argv)).main()


if __name__ == "__main__":
    raise SystemExit(main())
