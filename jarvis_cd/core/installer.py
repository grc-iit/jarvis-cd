"""
Installer base class + factory for Jarvis-CD.

An Installer turns the pipeline's packages into an installation plan and
executes it. The factory iterates a pipeline's packages, groups them by
each package's ``install_method`` (pip / conda / spack / container), and
hands each group to the matching Installer.

Installers update ``pipeline.env`` so subsequent ``run()`` calls see the
binaries / libraries the installer produced.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Any, Mapping, Optional, Tuple, Type


class Installer(ABC):
    """Base class for installation backends (pip / conda / spack / container)."""

    install_method: str = ""  # Subclasses set this to register with the factory.

    @abstractmethod
    def install(self, ppl, pkg_list: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Run the installer over ``pkg_list`` (the packages from ``ppl``
        whose ``install_method`` matches this class) and update ``ppl.env``
        with the resulting environment.
        """

    @staticmethod
    def _resolve_install_method(ppl, pkg_def: Dict[str, Any]) -> Optional[str]:
        """Determine the install_method for ``pkg_def``.

        Resolution order:
        1. Explicit ``install_method`` in the package config.
        2. Pipeline ``base_deploy_mode`` — when 'container' or 'spack',
           it doubles as the default install_method so legacy YAMLs that
           only set the pipeline-level mode still install.
        3. None (no installer runs).
        """
        cfg = pkg_def.get('config', {}) or {}
        method = cfg.get('install_method')
        if method:
            return str(method)
        if cfg.get('install_methods'):
            # A choice still open (its question is pending) installs nothing yet.
            return None
        base_mode = getattr(ppl, 'base_deploy_mode', None)
        if base_mode in ('container', 'spack'):
            return base_mode
        return None

    @staticmethod
    def get_installers(ppl) -> Dict[str, List[Dict[str, Any]]]:
        """Group ``ppl.packages`` by install_method.

        :return: ``{install_method: [pkg_def, ...]}`` with stable per-method
                 ordering preserved from ``ppl.packages``. Packages with
                 no install_method are omitted.
        """
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for pkg_def in getattr(ppl, 'packages', []) or []:
            method = Installer._resolve_install_method(ppl, pkg_def)
            if not method:
                continue
            grouped.setdefault(method, []).append(pkg_def)
        return grouped

    @staticmethod
    def _registry() -> Dict[str, Type['Installer']]:
        """Map ``install_method`` string -> concrete Installer subclass.

        Built by walking ``Installer.__subclasses__()`` so adding a new
        backend is just defining a subclass with ``install_method``.
        """
        reg: Dict[str, Type[Installer]] = {}

        def _walk(cls: Type[Installer]):
            for sub in cls.__subclasses__():
                if sub.install_method:
                    reg[sub.install_method] = sub
                _walk(sub)

        _walk(Installer)
        return reg

    @staticmethod
    def for_method(method: str) -> 'Installer':
        """Instantiate the Installer subclass registered for ``method``."""
        reg = Installer._registry()
        if method not in reg:
            raise ValueError(
                f"No Installer registered for install_method '{method}'. "
                f"Known methods: {sorted(reg)}"
            )
        return reg[method]()

    @staticmethod
    def install_all(ppl, mode: str = "install", context=None,
                    use_capture: bool = False,
                    defer_unchecked: bool = False) -> Dict[str, Any]:
        """Run (or, with ``mode='check'``, only verify) every installer.

        Returns a ``jarvis.install-report.v1`` document. Raises
        ``InstallDecisionNeeded`` (CLI exit 3) when any installer wrote an
        issue: a choice to make, or in check mode a package still missing.
        ``use_capture`` (a pipeline load) lets the Spack group apply the env
        the last install captured instead of resolving and loading again;
        ``report["activation"]`` says which happened and how long it took.
        On a submitting host of a scheduled pipeline the Spack group runs no
        Spack at all and answers from the recorded check (see
        :func:`light_install_host`); ``defer_unchecked`` (a pipeline load)
        turns "no matching record" into a deferral to the allocation instead
        of an ``install_unchecked`` issue.
        """
        from jarvis_cd.core.issues import JarvisIssueError
        from jarvis_cd.core.spack_install import (
            FAILURE_KIND,
            REPORT_SCHEMA,
            InstallDecisionNeeded,
            InstallFailed,
            refusal_failure,
        )

        if mode not in ("install", "check"):
            raise ValueError("install mode must be 'install' or 'check'")
        from jarvis_cd.core import site_copies
        from jarvis_cd.core.install_query import validate_package_install_queries
        from jarvis_cd.core.method_install import needs_method_choice, resolve_method_choices

        base_deploy_mode = getattr(ppl, "base_deploy_mode", None)
        for pkg_def in getattr(ppl, "packages", []) or []:
            pkg_id = str(pkg_def.get("pkg_id") or pkg_def.get("pkg_name") or "pkg")
            try:
                validate_package_install_queries(
                    pkg_def.get("config"),
                    subject=pkg_id,
                    base_deploy_mode=base_deploy_mode,
                )
            except JarvisIssueError as refused:
                if context is None:
                    raise
                raise refusal_failure(
                    context, refused, stage="install_query", packages=[pkg_id]
                ) from refused

        started = time.monotonic()
        given_context = context is not None
        owns_context = False
        method_choices: Optional[Dict[str, Any]] = None
        if any(needs_method_choice(pkg_def) for pkg_def in getattr(ppl, 'packages', []) or []):
            if context is None:
                context = install_context_for(ppl, mode)
                context.open()
                owns_context = True
            try:
                method_choices = resolve_method_choices(ppl, context)
            except BaseException:
                if owns_context:
                    context.close()
                raise
        grouped = Installer.get_installers(ppl)
        report: Dict[str, Any] = {
            "schema_version": REPORT_SCHEMA,
            "pipeline_id": getattr(ppl, 'name', None),
            "mode": mode,
            "installers": {},
        }
        if method_choices:
            report["method_choices"] = method_choices
        activation: Optional[Dict[str, Any]] = None
        captured_keys: set = set()
        # Both load policies (install and check) apply a fresh capture: it was
        # written by an install that ended satisfied, so it is what a check
        # would confirm, without minutes of spack spec/find/load.
        if use_capture and not given_context and grouped.get("spack"):
            captured = SpackInstaller.activate_captured(ppl, grouped["spack"])
            activation = captured["activation"]
            if captured["result"] is not None:
                report["installers"]["spack"] = captured["result"]
                captured_keys = {site_copies.pkg_key(d) for d in grouped["spack"]}
                grouped = {m: pkgs for m, pkgs in grouped.items() if m != "spack"}
        site_summary: Optional[Dict[str, Any]] = None
        needs_site_search = any(site_copies.needs_search(ppl, pkg_def)
                                for method in ("spack", "site")
                                for pkg_def in grouped.get(method) or [])
        if needs_site_search or grouped.get("site"):
            # Before Spack plans a build: does the site already have the package?
            # And does each chosen site copy load here?
            if context is None:
                context = install_context_for(ppl, mode)
                context.open()
                owns_context = True
            try:
                site_summary = (site_copies.resolve_site_copies(ppl, context)
                                if needs_site_search else
                                {"schema_version": site_copies.SCHEMA, "packages": {},
                                 "facts": [], "held": []})
                verified = site_copies.verify_site_choices(ppl, context,
                                                           skip=site_summary["held"])
            except BaseException:
                if owns_context:
                    context.close()
                raise
            held = set(site_summary["held"]) | set(verified["held"])
            for resolved in verified["resolved"]:
                held |= set(resolved["held"])
                site_summary["packages"].update(resolved["packages"])
                site_summary["facts"].extend(resolved["facts"])
            site_summary["held"] = sorted(held)
            if verified["packages"]:
                site_summary["verified"] = verified["packages"]
            if needs_site_search or verified["packages"]:
                report["site_copies"] = site_summary
            # the re-read sees methods site resolution changed; the capture
            # already answered its packages
            grouped = Installer.get_installers(ppl)
            for method in ("spack", "site"):
                kept = [pkg_def for pkg_def in grouped.get(method) or []
                        if site_copies.pkg_key(pkg_def) not in held | captured_keys]
                grouped.pop(method, None)
                if kept:
                    grouped[method] = kept
        if context is None and grouped:
            context = install_context_for(ppl, mode)
            context.open()
            owns_context = True
        if context is not None and captured_keys:
            # the Spack packages the capture loaded count toward the pipeline's MPI
            setattr(context, "spack_packages",
                    dict(report["installers"]["spack"].get("packages") or {}))
        failure: Optional[InstallFailed] = None
        held_questions: List[Dict[str, Any]] = []
        try:
            for method, pkg_list in grouped.items():
                installer = Installer.for_method(method)
                installer.context = context
                installer.defer_unchecked = defer_unchecked
                if mode == "check":
                    print(f"Installer '{method}': checking {len(pkg_list)} pkg(s)")
                else:
                    print(f"Installer '{method}': installing {len(pkg_list)} pkg(s)")
                method_started = time.monotonic()
                try:
                    result = (installer.check(ppl, pkg_list) if mode == "check"
                              else installer.install(ppl, pkg_list))
                except InstallFailed as failed:
                    failure = failed
                    report["installers"][method] = {
                        "status": "failed",
                        "issues": [issue["issue_id"] for issue in failed.issues],
                    }
                    break
                except JarvisIssueError as refused:
                    if context is None:
                        raise
                    # a typed refusal under an install lands in issues.jsonl too
                    failure = refusal_failure(
                        context, refused, stage=f"{method}_install",
                        packages=[str(d.get("pkg_id") or d.get("pkg_name") or "pkg")
                                  for d in pkg_list])
                    report["installers"][method] = {
                        "status": "refused",
                        "issues": [issue["issue_id"] for issue in failure.issues],
                    }
                    break
                method_elapsed = round(time.monotonic() - method_started, 3)
                recorded_result = result or {"status": "done"}
                report["installers"][method] = recorded_result
                if method != "spack" and not plan_only_active():
                    _record_method_install_costs(
                        method, pkg_list, mode, method_elapsed, recorded_result, context)
        finally:
            if owns_context:
                context.close()
        if context is not None:
            report["install_dir"] = str(context.install_dir)
            report["log"] = str(context.log_path)
            report["issues_path"] = str(context.issues_path)
            report["issues"] = list(context.issues)
            report["open_issues"] = [issue["issue_id"] for issue in context.issues]
            report["applied_decisions"] = list(context.applied_decisions)
            report["stale_decisions"] = list(context.stale_decisions)
            if context.rejected_answers:
                report["rejected_answers"] = list(context.rejected_answers)
            report["decisions_path"] = str(context.decisions_path)
            if mode == "check":
                try:
                    report["last_install"] = read_last_install(ppl, context=context)
                except Exception as exc:  # reporting must never fail a check
                    report["last_install"] = {"error": str(exc)[:512]}
                last = report["last_install"] or {}
                seen = {issue.get("issue_id") for issue in report["issues"]}
                for doc in last.get("open_questions") or []:
                    if doc.get("issue_id") in seen:
                        continue
                    # an install job's question this host cannot raise (HELD_METHODS)
                    held_questions.append({**doc, "raised_by": "install_job",
                                           "execution_id": last.get("execution_id")})
                report["issues"].extend(held_questions)
                report["open_issues"].extend(doc["issue_id"] for doc in held_questions)
                spack_pkgs = Installer.get_installers(ppl).get("spack")
                if spack_pkgs:
                    try:
                        captured, stale = load_spack_env_capture(ppl, spack_pkgs)
                        report["env_capture"] = {
                            "path": str(spack_env_capture_path(ppl)),
                            "fresh": captured is not None,
                            "captured_at": (captured or {}).get("captured_at"),
                            "stale_reason": stale,
                        }
                    except Exception as exc:
                        report["env_capture"] = {"error": str(exc)[:512]}
            report["answer_with"] = {
                "format": "answers.json: {issue_id: constraint | "
                          "{constraint, answered_by, ask_id, basis}}",
                "flag": "--answers <answers.json>",
                "env": "JARVIS_INSTALL_ANSWERS",
                "replay": "a recorded answer applies to the same issue_id; MPI "
                          "questions are keyed on each candidate's stable key "
                          "(its prefix), so the same MPIs listed differently keep "
                          "the issue_id. A changed candidate set gets a new "
                          "issue_id; an answer may name a candidate by "
                          "constraint, alias, id or key",
            }
        report["satisfied"] = (
            not (context is not None and context.issues) and not held_questions and all(
                result.get("status") in ("done", "satisfied", "installed", "unchecked")
                for result in report["installers"].values()
            )
        )
        spack_result = report["installers"].get("spack") or {}
        if spack_result.get("check"):
            report["check"] = spack_result["check"]
        if spack_result.get("placement"):
            # where the check/build runs on this submitting host, and why
            report["placement"] = spack_result["placement"]
        if activation is not None or spack_result:
            final = dict(activation or {})
            ran = spack_result.get("activation") or {}
            if final.get("method") != "captured":
                if spack_result.get("check", {}).get("light"):
                    light = spack_result["check"]
                    final.update(method="deferred", deferred_to="allocation",
                                 check_status=spack_result.get("status"),
                                 why_not_loaded=light.get("host_reason"))
                elif ran:
                    final.update(method="spack_load",
                                 resolve_seconds=ran.get("resolve_seconds"),
                                 spack_load_seconds=ran.get("seconds"),
                                 capture_written=ran.get("capture"))
                else:
                    final.update(method="none",
                                 resolve_seconds=spack_result.get("resolve_seconds"),
                                 why_not_loaded=spack_result.get("not_loaded")
                                 or "the Spack installer loaded nothing")
            final["seconds"] = round(time.monotonic() - started, 3)
            report["activation"] = final
        elif not Installer.get_installers(ppl).get("spack"):
            report["activation"] = {"method": "none",
                                    "why_not_loaded": "no Spack packages"}
        if failure is None and context is not None:
            failed_records = [issue for issue in context.issues
                              if issue.get("kind") == FAILURE_KIND]
            if failed_records:
                # something JARVIS ran failed: the error goes back as it is
                # (exit 6), never as a question
                failure = InstallFailed(failed_records, context.issues_path)
        if failure is not None:
            # A failure wins over open questions: exit 6 with all issues.
            failure.report = report
            raise failure
        if (context is not None and context.issues) or held_questions:
            issues = [*(context.issues if context is not None else []), *held_questions]
            raise InstallDecisionNeeded(issues, context.issues_path if context else None,
                                        report)
        return report

    #: set by ``install_all`` before ``install``/``check`` run
    context = None
    defer_unchecked = False

    def _ensure_may_build(self, ppl, what: str, packages=()) -> None:
        """Refuse heavy work on the submitting host (see ``ensure_may_build``)."""
        context = self.context or install_context_for(ppl, "install")
        context.ensure_may_build(what, packages)

    def _with_context(self, ppl, mode: str, run):
        """``run(context)`` with ``install_all``'s context, else an opened one."""
        if self.context is not None:
            return run(self.context)
        context = install_context_for(ppl, mode).open()
        try:
            return run(context)
        finally:
            context.close()

    def check(self, ppl, pkg_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Verify without building. Backends without a check report 'unchecked'."""
        return {"status": "unchecked", "packages": [p.get('pkg_id') for p in pkg_list]}

    # ------------------------------------------------------------------
    # helpers shared by concrete installers
    # ------------------------------------------------------------------

    @staticmethod
    def _aggregate_queries(pkg_list: List[Dict[str, Any]]) -> List[str]:
        """Pull ``install_query`` (or legacy ``install``) from each pkg_def.
        Empty / missing queries are skipped.
        """
        queries = []
        for pkg_def in pkg_list:
            cfg = pkg_def.get('config', {}) or {}
            query = cfg.get('install_query') or cfg.get('install') or ''
            if query:
                queries.append(str(query).strip())
        return queries


# ---------------------------------------------------------------------------
# Concrete installers
# ---------------------------------------------------------------------------


class _MethodInstaller(Installer):
    """Shared find-first check/install for the pip and conda backends."""

    def _run(self, ppl, pkg_list, mode):
        from jarvis_cd.core import method_install

        runner = (method_install.pip_run if self.install_method == "pip"
                  else method_install.conda_run)
        return self._with_context(
            ppl, mode, lambda context: runner(ppl, pkg_list, context, mode))

    def check(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "check")

    def install(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "install")


class PipInstaller(_MethodInstaller):
    """Install packages with pip into a venv JARVIS owns.

    Each package's ``install_query`` is one or more pip requirements
    (anything ``pip install`` accepts). The venv is
    ``<jarvis root>/envs/pip/<install_env or pipeline name>``, or
    ``$JARVIS_INSTALL_ENV_DIR/pip/<install_env or env>`` when set; a check reads
    the installed versions there and only a missing or mismatched
    requirement is installed. The venv's ``bin`` goes first on the
    pipeline's ``PATH``. A query naming an MPI is refused.
    """

    install_method = "pip"


class CondaInstaller(_MethodInstaller):
    """Install packages with conda into an env JARVIS owns.

    The env is ``<jarvis root>/envs/conda/<install_env or pipeline name>``
    (or under ``$JARVIS_INSTALL_ENV_DIR/conda/`` when set), with
    ``install_channels`` as its channels. The conda is the one this
    host has; several are a ``conda_select`` question, and none is a
    ``conda_missing`` question whose answer installs Miniforge into the site
    home. A query naming an MPI (or mpi4py) is refused.
    """

    install_method = "conda"


class SiteInstaller(Installer):
    """Use a copy the site already has (modules or a site Spack install).

    A package gets this method when the person answers a ``site_copy``
    question with one of the site's copies (see :mod:`jarvis_cd.core.site_copies`),
    or when its config sets ``install_method: site`` with ``install_modules``
    (and optionally ``install_modulepath``). Nothing is built: the check and
    the install load the copy in a login shell and put what it sets on the
    pipeline's env, so the package's run sees those modules.
    """

    install_method = "site"

    def _run(self, ppl, pkg_list, mode):
        from jarvis_cd.core import site_copies

        return self._with_context(
            ppl, mode, lambda context: site_copies.site_run(ppl, pkg_list, context, mode))

    def check(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "check")

    def install(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "install")


class SpackInstaller(Installer):
    """Find-first Spack installer.

    Each package's ``install_query`` is resolved with ``spack spec --json``;
    nodes Spack already has (local, upstream or external) are reused and only
    missing ones are built. Choices JARVIS must not make (several installed
    MPIs, variant conflicts) become ``issues.jsonl`` questions. The resolved
    root hashes are recorded and loaded with ``spack load /<hash>``. See
    ``jarvis_cd.core.spack_install``.
    """

    install_method = "spack"

    def _run(self, ppl, pkg_list, mode: str) -> Dict[str, Any]:
        context = self.context
        owns_context = context is None
        if owns_context:
            context = install_context_for(ppl, mode)
            context.open()
        try:
            light = light_install_host(ppl, context)
            if light is None and plan_only_active():
                light = "plan_only: `ppl submit +plan` runs no Spack"
            if light is not None:
                return self._run_submit_host(ppl, pkg_list, mode, context, light)
            return self._run_full(ppl, pkg_list, mode, context)
        finally:
            if owns_context:
                context.close()

    # -- the submitting host of a scheduled pipeline -------------------------

    @staticmethod
    def _pending_answers(document, mode: str, context) -> List[str]:
        """Recorded blocking issues the current answers answer."""
        from jarvis_cd.core.spack_install import match_candidate

        pending = []
        for issue in document.get("issues") or []:
            if not isinstance(issue, dict) or not issue.get("issue_id"):
                continue
            if mode == "install" and issue.get("kind") == "not_installed":
                continue
            answer = context.answers.get(str(issue["issue_id"]))
            if answer is None:
                continue
            candidates = issue.get("candidates") or []
            if candidates and match_candidate(candidates, answer["constraint"]) is None:
                raise ValueError(
                    f"answer for {issue['issue_id']} must be one of the candidate "
                    "constraints (or a candidate id or key)")
            pending.append(str(issue["issue_id"]))
        return pending

    def _run_submit_host(self, ppl, pkg_list, mode: str, context, host_reason: str
                         ) -> Dict[str, Any]:
        """A check or install on the submitting host of a scheduled pipeline.

        A matching ``install-check.json`` answers it with no Spack call. When
        none does (or answers must be applied, or an install has to build),
        the install placement decides: ``login_limited`` runs the full check
        (and a build whose placement allows it) here under limits sized from
        this host's load; ``compute_job`` keeps today's job path; an open
        choice is an ``install_placement`` question (exit 3).
        """
        from jarvis_cd.core import install_placement as placement

        document, stale = read_install_check(ppl, pkg_list)
        capture = None
        if document is None:
            capture, _capture_stale = load_spack_env_capture(ppl, pkg_list)
        resolver = placement.PlacementResolver(ppl, context)
        note: Dict[str, Any] = {"schema_version": placement.PLACEMENT_SCHEMA,
                                "host_reason": host_reason}
        need_check = None
        if document is None and capture is None:
            need_check = stale
        elif document is not None and self._pending_answers(document, mode, context):
            need_check = "answers_pending: a full check applies and records the answers"
        if need_check is not None:
            plan = resolver.resolve("check", pkg_list)
            note["check"] = plan
            if plan["choice"] == placement.LOGIN_LIMITED:
                limits = resolver.limits
                if not limits["defer"] and plan_only_active():
                    # ``ppl submit +plan`` never runs Spack: say what the real
                    # submit will do and answer from the records.
                    note["plan_only"] = {
                        "at_submit": "login_limited_check",
                        "limits": limits,
                        "why": stale or need_check,
                    }
                    note["fallback"] = ("plan_only: the submit runs the full check on "
                                        f"this host under limits ({stale or need_check})")
                elif not limits["defer"]:
                    return self._run_login(ppl, pkg_list, mode, context, resolver, note,
                                           why=need_check)
                else:
                    note["fallback"] = ("login_busy: " + "; ".join(limits["defer_reasons"])
                                        + f" ({stale or need_check})")
            elif plan["choice"] == placement.COMPUTE_JOB:
                names = [pkg_id for pkg_id, item in plan["packages"].items()
                         if item.get("choice") == placement.COMPUTE_JOB]
                note["fallback"] = (f"placement_compute_job: the check placement of "
                                    f"{', '.join(names)} is compute_job "
                                    f"({stale or need_check})")
            note["evidence"] = resolver.evidence()
        elif document is not None:
            missing = _recorded_missing(document)
            blocking = [issue for issue in document.get("issues") or []
                        if isinstance(issue, dict) and issue.get("kind") != "not_installed"]
            if missing and not blocking and not (mode == "install" and self.defer_unchecked):
                plan = resolver.resolve(
                    "build", [d for d in pkg_list if str(d.get("pkg_id")) in missing],
                    missing)
                _annotate_build_plan(plan)
                note["build"] = plan
                note["evidence"] = resolver.evidence()
                if (mode == "install" and plan["choice"] == placement.LOGIN_LIMITED
                        and not resolver.limits["defer"]):
                    if plan_only_active():
                        note["plan_only"] = {"at_submit": "login_limited_build",
                                             "limits": resolver.limits,
                                             "missing": sorted(missing)}
                    else:
                        return self._run_login(ppl, pkg_list, mode, context, resolver,
                                               note, why="build_placement: login_limited",
                                               build_only=missing)
        result = self._run_light(ppl, pkg_list, mode, context, host_reason, placement=note)
        result["placement"] = note
        return result

    def _run_login(self, ppl, pkg_list, mode: str, context, resolver, note,
                   *, why: str, build_only=None) -> Dict[str, Any]:
        """Run the full check (and an allowed build) here, under the limits."""
        from jarvis_cd.core import install_placement as placement
        from jarvis_cd.core.spack_install import BuildOutsideAllocation

        limits = resolver.limits
        login = {"where": placement.LOGIN_LIMITED, "why": why, "limits": limits,
                 "login_host": resolver.sample, "queue": resolver.queue}
        context.login_placement = login
        note["ran_here"] = login
        print(f"SpackInstaller: install placement login_limited on "
              f"{resolver.sample.get('host')}: {limits['jobs']} job(s), nice "
              f"{limits['nice']}, memory {limits['memory_mb']} MB ({why})")
        context.log(f"install placement: running here ({why}); limits "
                    f"{json.dumps(limits, sort_keys=True)}\n")
        missing = build_only
        result: Optional[Dict[str, Any]] = None
        if build_only is None:
            saved_mode = context.mode
            context.mode = "check"
            try:
                with placement.applied_limits(limits) as usage:
                    result = self._run_full(ppl, pkg_list, "check", context)
            finally:
                context.mode = saved_mode
            login["check_usage"] = usage
            missing = {
                name: [str(item.get("name")) for item in entry.get("missing") or []]
                for name, entry in (result.get("packages") or {}).items()
                if entry.get("status") == "missing"
            }
            blocking = [i for i in context.issues if i.get("kind") != "not_installed"]
            if mode == "check" or not missing or blocking:
                if mode == "check" and missing and not blocking:
                    plan = resolver.resolve(
                        "build", [d for d in pkg_list if str(d.get("pkg_id")) in missing],
                        missing)
                    _annotate_build_plan(plan)
                    note["build"] = plan
                return self._finish_login(result, note, login)
            if self.defer_unchecked:
                # A load: the run job builds inside the allocation.
                context.drop_issues("not_installed")
                result["status"] = "missing"
                result["check"]["deferred_to"] = "allocation"
                result["check"]["missing"] = sorted(missing)
                return self._finish_login(result, note, login)
            plan = resolver.resolve(
                "build", [d for d in pkg_list if str(d.get("pkg_id")) in missing], missing)
            _annotate_build_plan(plan)
            note["build"] = plan
            if plan["choice"] != placement.LOGIN_LIMITED:
                if plan["choice"] == placement.COMPUTE_JOB:
                    raise BuildOutsideAllocation(
                        "build missing Spack packages (build placement compute_job: "
                        "`jarvis ppl install yaml FILE +submit`)", sorted(missing))
                return self._finish_login(result, note, login)
            context.drop_issues("not_installed")
        names = ", ".join(sorted(missing or {}))
        context.login_build = f"install placement build=login_limited for {names}"
        with placement.applied_limits(limits) as usage:
            result = self._run_full(ppl, pkg_list, "install", context)
        login["build_usage"] = usage
        return self._finish_login(result, note, login)

    @staticmethod
    def _finish_login(result: Dict[str, Any], note, login) -> Dict[str, Any]:
        check = result.setdefault("check", {})
        check.update(where="login_limited", light=False, limits=login["limits"],
                     login_host=login["login_host"],
                     usage=login.get("build_usage") or login.get("check_usage"))
        result["placement"] = note
        return result

    # -- the full (Spack-running) path ---------------------------------------

    def _run_full(self, ppl, pkg_list, mode: str, context) -> Dict[str, Any]:
        from jarvis_cd.core.environment import EnvironmentManager
        from jarvis_cd.core.spack_install import (
            InstallFailed,
            run_spack_install,
            spack_env_enabled,
        )

        env_dir = spack_env_dir_for(ppl) if spack_env_enabled() else None
        raw_pkg_list = pkg_list
        pkg_list = _with_absolute_repos(ppl, pkg_list)
        resolve_started = time.monotonic()
        try:
            record = run_spack_install(pkg_list, context, env_dir=env_dir)
        except InstallFailed as failed:
            write_install_check(ppl, raw_pkg_list, context=context, outcome="failed",
                                issues=failed.issues)
            raise
        resolve_seconds = round(time.monotonic() - resolve_started, 3)
        _record_install_costs(raw_pkg_list, record, resolve_seconds, context)
        statuses = {
            name: entry.get("status") for name, entry in record["packages"].items()
        }
        for name, entry in record["packages"].items():
            status = entry.get("status")
            line = f"SpackInstaller: {name}: {status}"
            if entry.get("root"):
                line += f" /{entry['root']['hash']}"
            if entry.get("missing"):
                line += f" (missing {len(entry['missing'])})"
            print(line)
        failed = [name for name, status in statuses.items() if status == "failed"]
        compilers = record.get("build_compilers") or {}
        if mode == "check" and compilers.get("per_node"):
            print(f"SpackInstaller: compilers: {compilers['per_node']}")
        for excluded in compilers.get("language_excluded") or []:
            print(f"SpackInstaller: compiler {excluded['reason']}; left out of this build")
        if failed:
            from jarvis_cd.core.spack_install import failure_record

            failure_ids = []
            for name in failed:
                entry = record["packages"][name]
                if not entry.get("issue_id"):
                    issue = failure_record(
                        context, stage="verify", doing=f"verifying the install of {name}",
                        command=entry.get("spec"), exit_code=None,
                        output=str(entry.get("error") or ""), packages=[name],
                        error=str(entry.get("error") or "") or None,
                    )
                    context.raise_issue(issue)
                    entry["issue_id"] = issue["issue_id"]
                if entry["issue_id"] not in failure_ids:
                    failure_ids.append(entry["issue_id"])
            failures = [i for i in context.issues if i["issue_id"] in failure_ids]
            by_id = {i["issue_id"]: i for i in failures}
            details = "; ".join(
                f"{name}: " + str(
                    record["packages"][name].get("error")
                    or by_id.get(record["packages"][name].get("issue_id"), {}).get("message")
                    or "failed")
                for name in failed
            )
            print(
                f"SpackInstaller: spack install failed for {', '.join(failed)}. {details} "
                f"(log: {context.log_path})"
            )
            write_install_check(ppl, raw_pkg_list, context=context, outcome="failed",
                                issues=failures)
            raise InstallFailed(failures, context.issues_path)
        hashes = [
            "/" + (entry.get("lock_hash") or entry["root"]["hash"])
            for entry in record["packages"].values()
            if entry.get("status") in ("satisfied", "installed") and entry.get("root")
        ]
        mpi_env: Dict[str, str] = {}
        if hashes and not context.issues:
            from jarvis_cd.core.spack_install import spack_subprocess_environment

            env_manager = EnvironmentManager(ppl.jarvis)
            base_env = spack_subprocess_environment()
            loaded = time.monotonic()
            spack_env = env_manager.capture_spack_environment(
                hashes,
                config_scopes=[record["spack_scope"]] if record.get("spack_scope") else (),
            )
            load_seconds = round(time.monotonic() - loaded, 3)
            print(f"SpackInstaller: merged {len(spack_env)} env vars from spack load")
            mpi_env = pipeline_mpi_env(ppl, context, record["packages"])
            filtered = _filtered_env(base_env)
            _apply_spack_env(ppl, filtered, _env_delta(filtered, spack_env), mpi_env)
            if mpi_env:
                print(f"SpackInstaller: MPI {mpi_env.get('JARVIS_MPI_SPEC')}"
                      f" ({mpi_env.get('JARVIS_MPI_TYPE', 'probe')})")
        if context.issues:
            overall = "needs_decision"
        elif any(status == "missing" for status in statuses.values()):
            overall = "missing"
        elif any(status == "installed" for status in statuses.values()):
            overall = "installed"
        else:
            overall = "satisfied"
        result = {
            "status": overall,
            "record": str(context.record_path),
            "resolve_seconds": resolve_seconds,
            "spack_env": record.get("spack_env"),
            "mpi_env": mpi_env or None,
            "build_compilers": {
                key: compilers.get(key)
                for key in ("source", "host", "checked_at", "usable", "languages",
                            "language_excluded", "build_languages", "blocked_by",
                            "per_node")
                if compilers.get(key) is not None
            } or None,
            "packages": {
                name: {
                    key: entry.get(key)
                    for key in ("status", "spec", "root", "lock_hash", "missing",
                                "built", "mpi", "providers")
                    if entry.get(key) is not None
                }
                for name, entry in record["packages"].items()
            },
        }
        if hashes and not context.issues:
            # A check that confirmed every package loaded the same env an
            # install would, so it captures too (the next load is cheap).
            result["activation"] = {
                "method": "spack_load", "seconds": load_seconds,
                "resolve_seconds": resolve_seconds,
                "capture": write_spack_env_capture(
                    ppl, raw_pkg_list, base_env=base_env, spack_env=spack_env,
                    mpi_env=mpi_env, hashes=hashes, result=result,
                    record_path=context.record_path),
            }
        else:
            result["not_loaded"] = (
                "open install issues" if context.issues
                else "no package is installed yet")
        if context.issues:
            kinds = {issue.get("kind") for issue in context.issues}
            outcome = "missing" if kinds == {"not_installed"} else "needs_decision"
        elif overall == "missing":
            outcome = "missing"
        else:
            outcome = "satisfied"
        result["check"] = {
            "where": "here", "light": False,
            "record": write_install_check(ppl, raw_pkg_list, context=context,
                                          outcome=outcome, issues=context.issues,
                                          result=result),
        }
        return result

    def _run_light(self, ppl, pkg_list, mode: str, context, host_reason: str,
                   placement: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Answer a check or install on a submitting host with no Spack calls.

        The result comes from the last full check's ``install-check.json``
        (or, failing that, a fresh env capture) when its inputs still match:
        a satisfied record is satisfied, recorded open issues are raised again
        (exit 3). With no matching record a check raises ``install_unchecked``
        (exit 3), an install refuses (exit 4), and a load with
        ``defer_unchecked`` defers the check to the allocation. Open
        ``install_placement`` questions (already raised) replace those: the
        person first chooses where the check or build runs.
        """
        from jarvis_cd.core.spack_install import (
            BuildOutsideAllocation,
            match_candidate,
        )

        placement = placement or {}
        asking = any((placement.get(phase) or {}).get("questions")
                     for phase in ("check", "build"))
        build_plan = placement.get("build") or {}
        context.light = host_reason
        names = [str(pkg_def.get("pkg_id")) for pkg_def in pkg_list]
        check: Dict[str, Any] = {
            "where": "recorded", "light": True, "host_reason": host_reason,
            "record": str(install_check_path(ppl)),
        }
        document, stale = read_install_check(ppl, pkg_list)
        if placement.get("fallback"):
            stale = placement["fallback"]
        capture = None
        if document is None:
            capture, _capture_stale = load_spack_env_capture(ppl, pkg_list)
        context.log(f"light check on the submitting host ({host_reason}); no Spack calls\n")
        result: Dict[str, Any] = {"status": "satisfied", "check": check}
        if document is not None:
            check.update(source="install_check", checked_at=document.get("checked_at"),
                         checked_where=document.get("where"),
                         outcome=document.get("outcome"))
            result["packages"] = document.get("packages") or {}
            if document.get("mpi_env"):
                result["mpi_env"] = document["mpi_env"]
            recorded = [dict(issue) for issue in document.get("issues") or []
                        if isinstance(issue, dict) and issue.get("issue_id")]
            if mode == "install":
                # An install builds what is missing; only choices block it.
                blocking = [i for i in recorded if i.get("kind") != "not_installed"]
                missing = [i for i in recorded if i.get("kind") == "not_installed"]
            else:
                blocking, missing = recorded, []
            pending = []
            for issue in blocking:
                answer = context.answers.get(str(issue["issue_id"]))
                if answer is None:
                    continue
                candidates = issue.get("candidates") or []
                if candidates and match_candidate(candidates, answer["constraint"]) is None:
                    raise ValueError(
                        f"answer for {issue['issue_id']} must be one of the candidate "
                        "constraints (or a candidate id or key)")
                pending.append(str(issue["issue_id"]))
            if pending and not asking:
                check["pending_answers"] = pending
                context.raise_issue(install_unchecked_issue(
                    ppl, names, "answers_pending",
                    "the answers are applied and recorded by a check inside the "
                    "allocation: pass the same --answers to `jarvis ppl install "
                    "yaml FILE +submit` (add +check to only check)"))
            elif pending:
                check["pending_answers"] = pending
            for issue in blocking:
                if str(issue["issue_id"]) not in pending:
                    context.raise_issue(issue)
            if missing:
                result["status"] = "missing"
                check["missing"] = [i.get("package") for i in missing]
                if build_plan:
                    check["build_placement"] = build_plan.get("choice")
                if not self.defer_unchecked and not context.issues:
                    raise BuildOutsideAllocation(
                        "build missing Spack packages"
                        + (" (build placement compute_job: `jarvis ppl install yaml "
                           "FILE +submit`)"
                           if build_plan.get("choice") == "compute_job" else ""),
                        check["missing"])
            elif blocking:
                result["status"] = (
                    "missing" if all(i.get("kind") == "not_installed" for i in blocking)
                    else "needs_decision")
            if asking:
                result["status"] = "needs_decision"
        elif capture is not None:
            check.update(source="env_capture", checked_at=capture.get("captured_at"),
                         outcome="satisfied")
            result.update({key: value for key, value in (capture.get("result") or {}).items()
                           if key in ("packages", "mpi_env", "spack_env")})
        else:
            check.update(source=None, outcome="unchecked", reason=stale)
            result["status"] = "deferred" if self.defer_unchecked else "unchecked"
            if asking:
                # The person first chooses where the check runs.
                result["status"] = check["outcome"] = "needs_decision"
            elif self.defer_unchecked:
                check["deferred_to"] = "allocation"
            elif mode == "install":
                raise BuildOutsideAllocation(
                    "check and build Spack packages (spack spec/install)", names)
            else:
                context.raise_issue(install_unchecked_issue(ppl, names, stale))
        print(f"SpackInstaller: light check on the submitting host: "
              f"{result['status']} ({check.get('source') or check.get('reason')}); "
              "no spack calls")
        result["not_loaded"] = "light check on the submitting host; the allocation loads"
        return result

    @staticmethod
    def activate_captured(ppl, pkg_list) -> Dict[str, Any]:
        """Apply the env captured by the last install, without running Spack.

        Returns ``{"activation": {...}, "result": <installer result> | None}``;
        ``result`` is None when the capture is missing or stale (then the
        caller runs the normal resolve and ``spack load``).
        """
        started = time.monotonic()
        document, stale = load_spack_env_capture(ppl, pkg_list)
        activation: Dict[str, Any] = {"capture": str(spack_env_capture_path(ppl))}
        if document is None:
            activation.update(method="spack_load", stale_reason=stale)
            return {"activation": activation, "result": None}
        from jarvis_cd.core.spack_install import spack_subprocess_environment

        delta = document["env_delta"]
        _apply_spack_env(ppl, _filtered_env(spack_subprocess_environment()), delta,
                         document.get("mpi_env") or {})
        result = dict(document.get("result") or {})
        result["status"] = "satisfied"
        activation.update(method="captured", captured_at=document.get("captured_at"),
                          seconds=round(time.monotonic() - started, 3))
        result["activation"] = activation
        print(f"SpackInstaller: activated the install's captured env "
              f"({len(delta)} vars, captured {document.get('captured_at')}); "
              "no spack calls")
        return {"activation": activation, "result": result}

    def install(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "install")

    def check(self, ppl, pkg_list):
        return self._run(ppl, pkg_list, "check")


def _recorded_missing(document: Mapping[str, Any]) -> Dict[str, List[str]]:
    """``{pkg_id: [missing node names]}`` from an ``install-check.json``."""
    missing: Dict[str, List[str]] = {}
    for name, entry in (document.get("packages") or {}).items():
        if isinstance(entry, Mapping) and entry.get("status") == "missing":
            missing[str(name)] = [str(item.get("name")) for item in entry.get("missing") or []
                                  if isinstance(item, Mapping)]
    for issue in document.get("issues") or []:
        if isinstance(issue, Mapping) and issue.get("kind") == "not_installed" \
                and issue.get("package"):
            missing.setdefault(str(issue["package"]), [])
    return missing


def _annotate_build_plan(plan: Dict[str, Any]) -> None:
    """Name the command that builds each package under its build placement."""
    from jarvis_cd.core.install_placement import build_command

    for item in (plan.get("packages") or {}).values():
        item["build_command"] = build_command(item.get("choice"))


def _record_install_costs(pkg_list, record: Mapping[str, Any], resolve_seconds: float,
                          context) -> None:
    """Record measured check and build times for the next placement estimate."""
    from jarvis_cd.core import install_placement as placement
    from jarvis_cd.core.spack_install import _utc_now

    if context.decisions_path is None:
        return
    host = socket.gethostname()
    now = _utc_now()
    built_any = any(entry.get("status") == "installed"
                    for entry in (record.get("packages") or {}).values())
    updates: Dict[str, Dict[str, Any]] = {}
    for pkg_def in pkg_list:
        pkg_id = str(pkg_def.get("pkg_id"))
        entry = (record.get("packages") or {}).get(pkg_id) or {}
        name = placement.spec_name(pkg_def)
        if not name:
            continue
        update: Dict[str, Any] = {}
        if not built_any:
            update.update(check_seconds=resolve_seconds, check_host=host, checked_at=now,
                          check_packages=len(pkg_list))
        if entry.get("status") == "installed" and entry.get("build_seconds") is not None:
            update.update(build_seconds=entry["build_seconds"], build_host=host,
                          built_at=now,
                          built_nodes=len(entry.get("built") or entry.get("missing") or []))
        if update:
            updates.setdefault(name, {}).update(update)
        # each node Spack built, even in a build that failed later, so a later
        # build sharing these nodes estimates from what they took here
        for node, seconds in (entry.get("node_build_seconds") or {}).items():
            updates.setdefault(str(node), {}).update(
                node_build_seconds=seconds, node_build_host=host, node_built_at=now)
    if not updates:
        return
    try:
        placement.record_costs(placement.costs_path(context.decisions_path), updates)
    except OSError as error:
        context.log(f"install costs not recorded: {error}\n")


def _record_method_install_costs(method: str, pkg_list, mode: str,
                                 elapsed_seconds: float,
                                 result: Mapping[str, Any], context) -> None:
    """Record measured check or install duration for a non-Spack method."""
    from jarvis_cd.core import install_placement as placement, site_copies
    from jarvis_cd.core.spack_install import _utc_now

    if context is None or context.decisions_path is None:
        return
    status = str(result.get("status") or "")
    valid = (("done", "satisfied", "installed", "missing") if mode == "check"
             else ("done", "satisfied", "installed"))
    if status not in valid:
        return
    host = socket.gethostname()
    now = _utc_now()
    pre_loads = getattr(context, "site_load_seconds", None)
    updates: Dict[str, Dict[str, Any]] = {}
    for pkg_def in pkg_list:
        key = placement.package_cost_key(method, pkg_def)
        pre = 0.0
        if method == site_copies.METHOD and isinstance(pre_loads, dict):
            pre = float(pre_loads.pop(site_copies.pkg_key(pkg_def), 0.0))
        seconds = round(elapsed_seconds + pre, 3)
        if mode == "check":
            updates[key] = {
                "check_seconds": seconds,
                "check_host": host,
                "checked_at": now,
                "check_packages": len(pkg_list),
            }
        else:
            updates[key] = {
                "install_seconds": seconds,
                "install_host": host,
                "installed_at": now,
                "install_packages": len(pkg_list),
            }
    if not updates:
        return
    try:
        placement.record_costs(placement.costs_path(context.decisions_path), updates)
    except OSError as error:
        context.log(f"install costs not recorded: {error}\n")


def _with_absolute_repos(ppl, pkg_list):
    """Copies of ``pkg_list`` whose ``install_repos`` are absolute paths.

    Relative entries are under the package's own directory (the one holding
    its ``pkg.py``), so a package can ship its Spack recipes.
    """
    from jarvis_cd.core.spack_install import _package_repos, resolve_package_repos

    result = []
    for pkg_def in pkg_list:
        repos = _package_repos(pkg_def)
        if not repos:
            result.append(pkg_def)
            continue
        package_dir = None
        if any(not os.path.isabs(os.path.expanduser(os.path.expandvars(r))) for r in repos):
            instance = ppl._load_package_instance(pkg_def, ppl.env)
            package_dir = Path(instance.pkg_dir) if instance.pkg_dir else None
        copy = dict(pkg_def)
        copy["config"] = dict(pkg_def.get("config") or {})
        copy["config"]["install_repos"] = resolve_package_repos(repos, package_dir)
        result.append(copy)
    return result


def spack_env_dir_for(ppl) -> Path:
    """The pipeline's Spack environment directory.

    ``JARVIS_SPACK_ENV_DIR`` wins when set (check, install and the run's
    load all use it), so several pipelines can share one env, e.g. one per
    set of package digests; writes are serialized by a flock on the dir.
    Otherwise it is ``<pipeline shared>/spack-env``, in the pipeline's
    persistent shared dir (not the execution's), so an install job's
    ``spack.lock`` is what later run jobs load.
    """
    configured = os.environ.get("JARVIS_SPACK_ENV_DIR", "").strip()
    if configured:
        return Path(os.path.expandvars(os.path.expanduser(configured)))
    return Path(ppl.jarvis.get_pipeline_shared_dir(ppl.name)) / "spack-env"


def default_require_allocation(ppl) -> bool:
    """Whether builds for ``ppl`` must happen inside an allocation.

    True for scheduled pipelines (a ``scheduler:`` block) and on hosts that
    have a scheduler client on PATH (a site login node), so install-on-load
    never builds on the submitting host. A workstation without either is
    unaffected.
    """
    from jarvis_cd.core.spack_install import host_is_cluster_login

    return bool(getattr(ppl, 'scheduler', None)) or host_is_cluster_login()


LAST_INSTALL_NAME = "last-install.json"
LAST_INSTALL_SCHEMA = "jarvis.install-pointer.v1"

SPACK_ENV_CAPTURE_NAME = "spack-load-env.json"
SPACK_ENV_CAPTURE_SCHEMA = "jarvis.spack-load-env.v2"
_PATH_VARS = frozenset({
    "PATH", "LD_LIBRARY_PATH", "LIBRARY_PATH", "DYLD_LIBRARY_PATH", "CPATH",
    "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "MANPATH", "INFOPATH",
    "PKG_CONFIG_PATH", "CMAKE_PREFIX_PATH", "ACLOCAL_PATH", "PYTHONPATH",
    "SPACK_LOADED_HASHES",
})


def spack_env_capture_enabled() -> bool:
    """``JARVIS_SPACK_ENV_CAPTURE=off`` re-resolves Spack on every load."""
    value = os.environ.get("JARVIS_SPACK_ENV_CAPTURE", "").strip().lower()
    return value not in ("off", "0", "false", "no", "none")


def spack_env_capture_path(ppl) -> Path:
    """``<pipeline shared>/install/spack-load-env.json``.

    With ``JARVIS_SPACK_ENV_DIR`` set it lives in that shared env dir, so
    every pipeline and operation sharing the env shares the capture (its
    ``inputs`` still have to match before it is applied).
    """
    if os.environ.get("JARVIS_SPACK_ENV_DIR", "").strip():
        return spack_env_dir_for(ppl) / SPACK_ENV_CAPTURE_NAME
    return shared_install_dir(ppl) / SPACK_ENV_CAPTURE_NAME


def _file_digest(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def decisions_digest_without_placement(path: Path) -> Optional[str]:
    from jarvis_cd.core.install_placement import decisions_digest_without_placement as digest

    return digest(path)


def _install_settings(config: Mapping[str, Any]) -> Dict[str, Any]:
    """A package's install settings as written, for the ``packages`` digest.

    A check applies the site-copy answer to the package config (the job that
    asked, as "the person's answer"); a later ``+plan`` replays it as "the
    site's recorded answer" and the wall-time estimate not at all. That answer
    is an input of its own (``decisions``), so it is undone here. A method
    choice is applied on every host, but its ``why`` names the host's tools,
    so only the chosen method counts.
    """
    settings = {key: value for key, value in config.items() if str(key).startswith("install")}
    site_choice = settings.pop("install_site_choice", None)
    if isinstance(site_choice, Mapping):
        settings.pop("install_site", None)
        previous = site_choice.get("previous_method")
        if previous:
            settings["install_method"] = previous
        else:
            settings.pop("install_method", None)
    method_choice = settings.get("install_method_choice")
    if isinstance(method_choice, Mapping):
        settings["install_method_choice"] = {"method": method_choice.get("method")}
    return dict(sorted(settings.items(), key=lambda item: str(item[0])))


def _capture_inputs(ppl, pkg_list) -> Dict[str, Optional[str]]:
    """Digests of everything that decides what an install loads.

    The packages' install settings, the recorded decisions (answers given to
    an install are recorded there, so an answers file is not an input), the
    Spack that runs, and (with a Spack env) its ``spack.lock``.
    """
    from jarvis_cd.core.spack_install import (
        Decisions,
        _resolved_spack_root,
        recorded_spack_root,
        spack_env_enabled,
    )

    packages = sorted(
        (
            {
                "pkg_id": pkg_def.get("pkg_id"),
                "pkg_type": pkg_def.get("pkg_type"),
                "install": _install_settings(pkg_def.get("config") or {}),
            }
            for pkg_def in pkg_list
        ),
        key=lambda item: str(item["pkg_id"]),
    )
    configured = os.environ.get("JARVIS_SPACK_DECISIONS", "").strip()
    decisions = Path(configured) if configured else shared_install_dir(ppl) / "decisions.yaml"
    try:
        root = _resolved_spack_root()
    except Exception:
        root = None
    explicit = os.environ.get("JARVIS_SPACK_ROOT")
    try:
        # a job sets JARVIS_SPACK_ROOT from the recorded site answer; the
        # submitting host resolves the same answer so both see one identity
        replayed = recorded_spack_root(Decisions(decisions))
    except (OSError, ValueError):
        replayed = None
    if replayed is not None:
        root, explicit = replayed, str(replayed)
    spack_identity = {
        "root": str(root) if root else None,
        "JARVIS_SPACK_ROOT": explicit,
        "JARVIS_SPACK_CONFIG": os.environ.get("JARVIS_SPACK_CONFIG"),
    }
    lock = None
    if spack_env_enabled():
        lock = _file_digest(spack_env_dir_for(ppl) / "spack.lock") or "absent"
    return {
        "packages": "sha256:" + hashlib.sha256(
            json.dumps(packages, sort_keys=True, default=str).encode()).hexdigest(),
        # placement answers decide where a check runs, not what it finds
        "decisions": decisions_digest_without_placement(decisions),
        "spack": "sha256:" + hashlib.sha256(
            json.dumps(spack_identity, sort_keys=True).encode()).hexdigest(),
        "spack_lock": lock,
    }


def _filtered_env(environment: Dict[str, str]) -> Dict[str, str]:
    """The variables ``capture_spack_environment`` keeps."""
    from jarvis_cd.core.environment import EnvironmentManager

    kept = {name: environment[name] for name in EnvironmentManager.COMMON_ENV_VARS
            if name in environment}
    kept.update({k: v for k, v in environment.items() if k.startswith("SPACK_")})
    return kept


def _env_delta(base: Dict[str, str], loaded: Dict[str, str]) -> Dict[str, Any]:
    """What a load changed: entries prepended to path lists, else values."""
    delta: Dict[str, Any] = {}
    for name, value in loaded.items():
        before = base.get(name)
        if value == before:
            continue
        if name in _PATH_VARS:
            old = [p for p in (before or "").split(os.pathsep) if p]
            new = [p for p in value.split(os.pathsep) if p]
            if all(p in new for p in old):
                delta[name] = {"prepend": [p for p in new if p not in old]}
                continue
        delta[name] = {"set": value}
    return delta


def apply_env_delta(env: Dict[str, str], delta: Mapping[str, Any]) -> List[str]:
    """Apply ``delta`` to ``env``: path lists are prepended to, others set.

    A path list ``env`` lacks starts from this process's value. Returns the
    changed names.
    """
    for name, change in delta.items():
        if "set" in change:
            env[name] = change["set"]
            continue
        added = list(change.get("prepend") or [])
        current = [p for p in str(env.get(name) or os.environ.get(name, "")).split(os.pathsep)
                   if p]
        env[name] = os.pathsep.join(added + [p for p in current if p not in added])
    return sorted(delta)


def _apply_spack_env(ppl, base: Dict[str, str], delta: Dict[str, Any],
                     mpi_env: Dict[str, str]) -> None:
    """Put a Spack load (``delta`` over ``base``) and the MPI's variables on ``ppl.env``.

    ``base`` fills only what ``ppl.env`` lacks, and path lists are prepended
    to, so what another package's install put there stays.
    """
    for name, value in base.items():
        ppl.env.setdefault(name, value)
    apply_env_delta(ppl.env, delta)
    apply_mpi_env(ppl.env, mpi_env)


def apply_mpi_env(env: Dict[str, str], mpi_env: Mapping[str, str]) -> None:
    """Replace ``env``'s ``JARVIS_MPI_*`` with ``mpi_env``; its prefix's ``bin`` goes first on PATH."""
    for name in ("JARVIS_MPI_NAME", "JARVIS_MPI_SPEC", "JARVIS_MPI_TYPE",
                 "JARVIS_MPI_PREFIX"):
        env.pop(name, None)
    env.update(mpi_env)
    prefix = mpi_env.get("JARVIS_MPI_PREFIX")
    if prefix:
        # Externals (site MPIs) are not put on PATH by spack load.
        mpi_bin = os.path.join(prefix, "bin")
        path = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        if mpi_bin not in path:
            env["PATH"] = os.pathsep.join([mpi_bin, *path])


def pipeline_mpi_env(ppl, context, spack_packages: Optional[Mapping[str, Any]] = None
                     ) -> Dict[str, str]:
    """``JARVIS_MPI_*`` for the MPI the pipeline's packages use.

    The packages are this install's Spack record entries (``spack_packages``,
    kept on ``context`` for the installers that run after) and each ``site``
    package whose copy's MPI is known, so a site copy tells launchers its MPI
    as a Spack install of it would. Packages that disagree set none.
    """
    from jarvis_cd.core.site_copies import site_mpi_packages
    from jarvis_cd.core.spack_install import mpi_environment

    known = getattr(context, "spack_packages", None)
    if not isinstance(known, dict):
        known = {}
        setattr(context, "spack_packages", known)
    known.update(spack_packages or {})
    return mpi_environment({"packages": {**site_mpi_packages(ppl), **known}})


def write_spack_env_capture(ppl, pkg_list, *, base_env, spack_env, mpi_env, hashes,
                            result, record_path) -> Optional[str]:
    """Store what this install's ``spack load`` did, for cheap later loads.

    Written after every successful install-mode resolve to
    ``<pipeline shared>/install/spack-load-env.json``. Returns its path, or
    None when disabled or not writable (never fails the install).
    """
    from jarvis_cd.core.spack_install import _atomic_write_text, _utc_now

    if not spack_env_capture_enabled():
        return None
    delta = _env_delta(_filtered_env(base_env), spack_env)
    # Directories spack load added; a removed install drops its prefix.
    watched = sorted({
        entry
        for name in ("PATH", "LD_LIBRARY_PATH")
        for entry in (delta.get(name) or {}).get("prepend") or []
        if os.path.isdir(entry)
    })
    if mpi_env.get("JARVIS_MPI_PREFIX") and os.path.isdir(mpi_env["JARVIS_MPI_PREFIX"]):
        watched.append(mpi_env["JARVIS_MPI_PREFIX"])
    document = {
        "schema_version": SPACK_ENV_CAPTURE_SCHEMA,
        "pipeline_id": getattr(ppl, "name", None),
        "captured_at": _utc_now(),
        "captured_in": os.environ.get("JARVIS_EXECUTION_ID"),
        "hashes": list(hashes),
        "inputs": _capture_inputs(ppl, pkg_list),
        "env_delta": delta,
        "mpi_env": dict(mpi_env or {}),
        "watched_paths": watched,
        "record": str(record_path),
        "result": {key: value for key, value in result.items() if key != "activation"},
    }
    path = spack_env_capture_path(ppl)
    try:
        _atomic_write_text(path, json.dumps(document, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"SpackInstaller: env capture not written ({exc})")
        return None
    return str(path)


def load_spack_env_capture(ppl, pkg_list) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The last install's env capture if still valid, else ``(None, why)``.

    Stale when the packages' install settings, the decisions or answers, the
    Spack root, or the env's ``spack.lock`` changed, or when a directory the
    load added no longer exists.
    """
    if not spack_env_capture_enabled():
        return None, "disabled (JARVIS_SPACK_ENV_CAPTURE=off)"
    path = spack_env_capture_path(ppl)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "no capture (no install has finished yet)"
    except (OSError, ValueError) as exc:
        return None, f"unreadable capture: {exc}"
    if not isinstance(document, dict) or document.get("schema_version") != SPACK_ENV_CAPTURE_SCHEMA:
        return None, "capture schema differs"
    stored = document.get("inputs") or {}
    current = _capture_inputs(ppl, pkg_list)
    changed = sorted(key for key in current if stored.get(key) != current[key])
    if changed:
        return None, "inputs changed: " + ", ".join(changed)
    missing = [entry for entry in document.get("watched_paths") or []
               if not os.path.isdir(entry)]
    if missing:
        return None, "installed path gone: " + missing[0]
    if not isinstance(document.get("env_delta"), dict):
        return None, "capture has no env"
    return document, None


INSTALL_CHECK_NAME = "install-check.json"
INSTALL_CHECK_SCHEMA = "jarvis.install-check.v1"


_PLAN_ONLY_DEPTH = 0


def plan_only_active() -> bool:
    """True inside :func:`plan_only` (``jarvis ppl submit +plan``)."""
    return _PLAN_ONLY_DEPTH > 0


@contextmanager
def plan_only():
    """Resolve installs from records only: never run Spack, even when allowed.

    ``ppl submit +plan`` loads the pipeline under this. The Spack group
    answers on the light path (records, env capture, placement questions)
    and a placement that would run the full check on this host at submit is
    reported as ``placement.plan_only.at_submit`` instead of running.
    """
    global _PLAN_ONLY_DEPTH
    _PLAN_ONLY_DEPTH += 1
    try:
        yield
    finally:
        _PLAN_ONLY_DEPTH -= 1


def light_install_host(ppl, context) -> Optional[str]:
    """Why Spack must not run in this process, or ``None`` when it may.

    A scheduled pipeline (a ``scheduler:`` block) outside an allocation is on
    its submitting host, typically a login node: concretizing there
    (``spack spec``) costs minutes of CPU. Such a check reads the recorded
    result instead. Inside a job, with ``+allow_local`` /
    ``JARVIS_ALLOW_LOCAL_BUILD=1``, or for a pipeline without a scheduler the
    full check runs as before.
    """
    from jarvis_cd.core.spack_install import current_allocation, local_build_allowed

    if not getattr(ppl, "scheduler", None):
        return None
    if context is not None and not getattr(context, "require_allocation", True):
        return None
    if current_allocation() is not None or local_build_allowed():
        return None
    return ("scheduled pipeline on its submitting host (outside an allocation); "
            "Spack runs here only under a login_limited install placement, "
            "otherwise inside the allocation")


def install_check_path(ppl) -> Path:
    """``install-check.json`` next to the env capture (shared env dir aware)."""
    return spack_env_capture_path(ppl).with_name(INSTALL_CHECK_NAME)


def write_install_check(ppl, pkg_list, *, context, outcome: str, issues,
                        result: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Record what a full (Spack-running) check or install concluded.

    A submitting host answers from it without running Spack while its
    ``inputs`` (the same digests the env capture uses) still match. Never
    fails the install.
    """
    import socket
    from jarvis_cd.core.spack_install import _atomic_write_text, _utc_now, current_allocation

    packages = (result or {}).get("packages") or {}
    watched = sorted({
        str(entry["root"]["prefix"])
        for entry in packages.values()
        if isinstance(entry, dict) and isinstance(entry.get("root"), dict)
        and entry["root"].get("prefix") and os.path.isdir(str(entry["root"]["prefix"]))
    })
    document = {
        "schema_version": INSTALL_CHECK_SCHEMA,
        "pipeline_id": getattr(ppl, "name", None),
        "checked_at": _utc_now(),
        "where": {
            "host": socket.gethostname(),
            "allocation": current_allocation(),
            "execution_id": getattr(ppl, "_execution_id", None)
            or os.environ.get("JARVIS_EXECUTION_ID"),
        },
        "mode": getattr(context, "mode", None),
        "outcome": outcome,
        "inputs": _capture_inputs(ppl, pkg_list),
        "issues": [dict(issue) for issue in issues or []],
        "issue_kinds": sorted({str(issue.get("kind")) for issue in issues or []}),
        "packages": packages,
        "mpi_env": (result or {}).get("mpi_env"),
        "watched_paths": watched,
        "log": str(context.log_path) if context is not None else None,
        "record": str(context.record_path) if context is not None else None,
        # set when the submitting host ran this check under install placement
        # limits: the choice, measurements and limits (what the person saw)
        "placement": getattr(context, "login_placement", None),
    }
    path = install_check_path(ppl)
    try:
        _atomic_write_text(path, json.dumps(document, indent=2, sort_keys=True,
                                            default=str) + "\n")
    except OSError as exc:
        print(f"SpackInstaller: install check record not written ({exc})")
        return None
    return str(path)


#: inputs whose change leaves a check's missing nodes a fair build estimate:
#: answers recorded after the check (often to its own questions) and the
#: Spack env lock, not a different Spack or different package settings
_ESTIMATE_TOLERATES = frozenset({"decisions", "spack_lock"})


def read_install_check(ppl, pkg_list, *, for_estimate: bool = False
                       ) -> Tuple[Optional[Dict[str, Any]], str]:
    """The last full check's record if it still applies, else ``(None, why)``.

    Stale when its inputs changed (packages' install settings, recorded
    decisions, the Spack root or ``spack.lock``), a package prefix it saw is
    gone, or it ended ``failed`` (a failure is rechecked, not replayed).

    ``for_estimate`` (the install job's wall time) still returns a record
    whose only changed inputs are the recorded decisions or ``spack.lock``,
    with ``why`` naming them: its missing nodes still size the build.
    """
    path = install_check_path(ppl)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "no_record: no check has run inside an allocation yet"
    except (OSError, ValueError) as exc:
        return None, f"unreadable_record: {exc}"
    if not isinstance(document, dict) or document.get("schema_version") != INSTALL_CHECK_SCHEMA:
        return None, "unreadable_record: schema differs"
    stored = document.get("inputs") or {}
    current = _capture_inputs(ppl, pkg_list)
    changed = sorted(key for key in current if stored.get(key) != current[key])
    tolerated = ""
    if changed and for_estimate and set(changed) <= _ESTIMATE_TOLERATES:
        tolerated, changed = "inputs_changed: " + ", ".join(changed), []
    if changed:
        return None, "inputs_changed: " + ", ".join(changed)
    gone = [entry for entry in document.get("watched_paths") or [] if not os.path.isdir(entry)]
    if gone:
        return None, "installed_path_gone: " + gone[0]
    if document.get("outcome") == "failed":
        return None, ("last_check_failed: " + ", ".join(document.get("issue_kinds") or [])
                      + f" (log {document.get('log')})")
    return document, tolerated


def install_unchecked_issue(ppl, packages, reason: str, detail: str = "") -> Dict[str, Any]:
    """The typed ``install_unchecked`` issue: no record answers this check here."""
    from jarvis_cd.core.spack_install import make_issue

    code = reason.split(":", 1)[0]
    issue = make_issue(
        kind="install_unchecked",
        package=str(getattr(ppl, "name", None) or ""),
        subject="install_check",
        scope="site",
        question=(
            f"Install state of {', '.join(packages) or 'the packages'} is not known "
            f"on this host ({reason}); JARVIS does not run Spack on the submitting host "
            "of a scheduled pipeline."
        ),
        detail=f"{code}: {', '.join(sorted(packages))}",
        evidence=[reason] + ([detail] if detail else []),
        answerable=False,
        hint=detail or (
            "check inside an allocation: `jarvis ppl install yaml FILE +check +submit` "
            "(check only), `jarvis ppl install yaml FILE +submit` (check and build what "
            "is missing), or `jarvis ppl submit yaml FILE` (the job checks at load)"
        ),
    )
    issue.update(packages=list(packages), reason=code, light_check=True,
                 record=str(install_check_path(ppl)),
                 remedy=[
                     {"command": "jarvis ppl install yaml FILE +check +submit",
                      "does": "full check in a 1-node job; writes the record"},
                     {"command": "jarvis ppl install yaml FILE +submit",
                      "does": "check and build what is missing in a 1-node job"},
                     {"command": "jarvis ppl submit yaml FILE",
                      "does": "the run job checks (and with policy install builds) at load"},
                 ])
    return issue


def shared_install_dir(ppl) -> Path:
    """``<pipeline shared>/install``, as the submitting host sees it.

    Inside a scheduler job the execution lives at
    ``<pipeline shared>/executions/<id>``, so that path is derived from the
    execution root (the job and the submitting host agree on it).
    """
    execution_root = getattr(ppl, '_execution_root', None)
    if execution_root is not None:
        return Path(execution_root).parent.parent / "install"
    return Path(ppl.jarvis.get_pipeline_shared_dir(ppl.name)) / "install"


def write_last_install(ppl, context, *, execution_id=None, phase: str) -> Optional[Path]:
    """Point ``<shared>/install/last-install.json`` at the record an install wrote.

    An install job writes under ``<execution>/install``; a later check
    (``<shared>/install``) reads the pointer to report what that job did.
    """
    import json
    from jarvis_cd.core.spack_install import _atomic_write_text, _utc_now

    if context is None or context.mode != "install" or getattr(context, "light", None):
        return None
    document = {
        "schema_version": LAST_INSTALL_SCHEMA,
        "pipeline_id": getattr(ppl, 'name', None),
        "execution_id": execution_id,
        "phase": phase,
        "install_dir": str(context.install_dir),
        "record": str(context.record_path),
        "log": str(context.log_path),
        "issues": str(context.issues_path),
        "decisions": str(context.decisions_path),
        "written_at": _utc_now(),
    }
    path = shared_install_dir(ppl) / LAST_INSTALL_NAME
    try:
        _atomic_write_text(path, json.dumps(document, indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        context.log(f"WARNING: could not write {path}: {exc}\n")
        return None
    return path


HELD_METHODS = ("pip", "conda", "container")
"""Methods whose install-job questions a later check keeps open until answered.

Their questions depend on the host that asks (a compute node's Python, conda
or container engine), so a check on the login host not raising one does not
resolve it. Spack's job questions reach the check through ``install-check.json``.
"""


def _last_issue_docs(pointer: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The last install's questions from its ``issues.jsonl``, by issue id."""
    import json

    docs: Dict[str, Dict[str, Any]] = {}
    try:
        lines = Path(str(pointer.get("issues") or "")).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return docs
    for line in lines.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("issue_id"):
            docs[str(doc["issue_id"])] = doc
    return docs


def _classify_last_issues(issue_ids, record, decisions_path, context, held=()):
    """Split the last install's questions into still-open and resolved ones.

    A question is resolved when a recorded decision or this round's answers
    answer it (directly or by ``rekeyed_from``), when a newer question
    superseded it, or, during a check, when the current check no longer
    raises it, unless it is ``held`` (see :data:`HELD_METHODS`). Only open
    ones are re-presented.
    """
    from jarvis_cd.core.spack_install import Decisions

    answered: Dict[str, Dict[str, Any]] = {}
    if decisions_path:
        try:
            for entry in Decisions(Path(decisions_path)).entries():
                for key in (entry.get("issue_id"), entry.get("rekeyed_from")):
                    if key:
                        answered[str(key)] = entry
        except Exception:
            pass
    superseded: Dict[str, Optional[str]] = {}
    for stale in record.get("stale_decisions") or []:
        if isinstance(stale, dict) and stale.get("issue_id"):
            superseded[str(stale["issue_id"])] = stale.get("superseded_by")
    current: Optional[set] = None
    if context is not None and getattr(context, "mode", None) == "check":
        current = set()
        for issue in context.issues:
            current.add(issue.get("issue_id"))
            if issue.get("supersedes"):
                superseded.setdefault(str(issue["supersedes"]), issue.get("issue_id"))
        for stale in context.stale_decisions:
            if isinstance(stale, dict) and stale.get("issue_id"):
                superseded.setdefault(str(stale["issue_id"]), stale.get("superseded_by"))
    open_ids: List[str] = []
    resolved: List[Dict[str, Any]] = []
    given = getattr(context, "answers", None) or {}
    for issue_id in issue_ids:
        issue_id = str(issue_id)
        if current is not None and issue_id in current:
            open_ids.append(issue_id)
        elif issue_id in answered:
            entry = answered[issue_id]
            resolved.append({"issue_id": issue_id, "resolved_by": "decision",
                             "constraint": entry.get("constraint"),
                             "decision_issue_id": entry.get("issue_id"),
                             "scope": entry.get("scope")})
        elif issue_id in given:
            resolved.append({"issue_id": issue_id, "resolved_by": "answer"})
        elif issue_id in superseded:
            resolved.append({"issue_id": issue_id, "resolved_by": "superseded",
                             "superseded_by": superseded[issue_id]})
        elif current is not None and issue_id not in held:
            resolved.append({"issue_id": issue_id, "resolved_by": "not_raised",
                             "note": "the current check no longer raises it"})
        else:
            open_ids.append(issue_id)
    return open_ids, resolved


def last_install_pointer(ppl) -> Optional[Dict[str, Any]]:
    """The last install's pointer (``record``, ``install_dir``, ...), or ``None``.

    Without a pointer (an install from an older jarvis) the newest
    ``<shared>/executions/*/install/install-record.json`` in install mode is
    used.
    """
    import json

    shared = shared_install_dir(ppl)
    pointer_path = shared / LAST_INSTALL_NAME
    pointer: Optional[Dict[str, Any]] = None
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        pointer["pointer"] = str(pointer_path)
    except (OSError, ValueError):
        pointer = None
    if not isinstance(pointer, dict):
        newest = None
        for record_path in (shared.parent / "executions").glob("*/install/install-record.json"):
            try:
                document = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if document.get("mode") != "install":
                continue
            stamp = str(document.get("finished_at") or document.get("started_at") or "")
            if newest is None or stamp > newest[0]:
                newest = (stamp, record_path)
        if newest is None:
            return None
        record_path = newest[1]
        pointer = {
            "schema_version": LAST_INSTALL_SCHEMA,
            "execution_id": record_path.parent.parent.name,
            "install_dir": str(record_path.parent),
            "record": str(record_path),
            "log": str(record_path.parent / "install.log"),
            "pointer": None,
            "found_by": "scan",
        }
    return pointer


def own_build_hashes(ppl) -> Dict[str, str]:
    """The Spack hashes JARVIS built or locked for ``ppl``, with where each is recorded.

    These are the roots of the pipeline's ``spack.lock`` and the roots in the
    last install's ``install-record.json`` (``lock_hash``, ``spack_env.roots``).
    A site copy with one of these hashes is JARVIS's own build, not a site copy.
    """
    import json

    found: Dict[str, str] = {}
    lock = spack_env_dir_for(ppl) / "spack.lock"
    try:
        roots = json.loads(lock.read_text(encoding="utf-8")).get("roots") or []
    except (OSError, ValueError, AttributeError):
        roots = []
    for root in roots if isinstance(roots, list) else []:
        if isinstance(root, dict) and isinstance(root.get("hash"), str) and root["hash"]:
            found.setdefault(root["hash"], str(lock))
    pointer = last_install_pointer(ppl)
    record_path = (pointer or {}).get("record")
    try:
        record = json.loads(Path(str(record_path)).read_text(encoding="utf-8")) \
            if record_path else None
    except (OSError, ValueError):
        record = None
    if isinstance(record, dict):
        hashes = [entry.get("lock_hash") for entry in (record.get("packages") or {}).values()
                  if isinstance(entry, dict)]
        raw_env = record.get("spack_env")
        env: Dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
        hashes += [root.get("hash") for root in env.get("roots") or []
                   if isinstance(root, dict)]
        for value in hashes:
            if isinstance(value, str) and value:
                found.setdefault(value, str(record_path))
    return found


def read_last_install(ppl, context=None) -> Optional[Dict[str, Any]]:
    """The last install's pointer plus a summary of the record it wrote.

    Without a pointer (an install from an older jarvis) the newest
    ``<shared>/executions/*/install/install-record.json`` in install mode is
    used. Returns ``None`` when no install has run. ``open_issues`` holds only
    the record's questions that are still open (see
    :func:`_classify_last_issues`); the others are in ``resolved_issues``.
    ``context`` is the running check, whose own questions decide what is
    still open.
    """
    import json

    pointer = last_install_pointer(ppl)
    if pointer is None:
        return None
    try:
        record = json.loads(Path(pointer["record"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError):
        record = None
    pointer["record_readable"] = record is not None
    docs = _last_issue_docs(pointer)
    if record is None:
        # pip, conda and container installs that stop for a question write no
        # record, only the questions; those are still the install's to present.
        if pointer.get("phase") != "needs_decision" or not docs:
            return pointer
        record = {"issues": list(docs)}
    pointer["finished_at"] = record.get("finished_at")
    pointer["packages"] = {
        name: {
            key: value
            for key, value in {
                "status": entry.get("status"),
                "spec": entry.get("spec"),
                "mpi": (
                    {k: entry["mpi"].get(k) for k in
                     ("name", "hash", "prefix", "candidate_id", "candidate_key")}
                    if isinstance(entry.get("mpi"), dict) else None
                ),
            }.items()
            if value is not None
        }
        for name, entry in (record.get("packages") or {}).items()
        if isinstance(entry, dict)
    }
    pointer["applied_decisions"] = record.get("applied_decisions") or []
    held = {
        issue_id for issue_id, doc in docs.items()
        if pointer.get("phase") == "needs_decision" and doc.get("answerable")
        and doc.get("method") in HELD_METHODS
    }
    open_issues, resolved = _classify_last_issues(
        list(record.get("issues") or []), record,
        pointer.get("decisions") or (context.decisions_path if context is not None else None),
        context, held=held,
    )
    pointer["open_issues"] = open_issues
    pointer["resolved_issues"] = resolved
    pointer["open_questions"] = [docs[issue_id] for issue_id in open_issues
                                 if issue_id in held]
    if record.get("spack_env"):
        pointer["spack_env"] = record.get("spack_env")
    return pointer


def install_context_for(ppl, mode: str = "install", require_allocation=None):
    """Build the install context (log, issues, record) for ``ppl``.

    Inside a scheduler execution the files live under
    ``<execution>/install``; otherwise under ``<pipeline shared>/install``.
    ``decisions.yaml`` always lives in ``<pipeline shared>/install`` (unless
    ``JARVIS_SPACK_DECISIONS`` is set) so an answer given to an install job
    (e.g. the MPI) is reused by every later run job of the pipeline.
    ``JARVIS_INSTALL_ANSWERS`` names an ``answers.json`` to apply.
    Every install also points ``<pipeline shared>/install/last-install.json``
    at the record it wrote, which a later check reports as ``last_install``.
    ``require_allocation`` (default :func:`default_require_allocation`)
    refuses builds outside a batch job.
    """
    from jarvis_cd.core.spack_install import InstallContext, load_answers

    shared_dir = shared_install_dir(ppl)
    execution_root = getattr(ppl, '_execution_root', None)
    if execution_root is not None:
        install_dir = Path(execution_root) / "install"
    else:
        install_dir = shared_dir
    configured = os.environ.get("JARVIS_SPACK_DECISIONS", "").strip()
    decisions_path = (
        Path(configured) if configured else shared_dir / "decisions.yaml"
    )
    answers_path = os.environ.get("JARVIS_INSTALL_ANSWERS", "").strip()
    return InstallContext(
        install_dir=install_dir,
        mode=mode,
        answers=load_answers(Path(answers_path)) if answers_path else {},
        answers_path=Path(answers_path) if answers_path else None,
        decisions_path=decisions_path,
        progress=getattr(ppl, '_install_progress', None),
        require_allocation=(
            default_require_allocation(ppl)
            if require_allocation is None
            else bool(require_allocation)
        ),
    )


class ContainerInstaller(Installer):
    """Install packages by building (or pulling) one pipeline deploy
    container, then generating the compose / pipeline-yaml artifacts the
    runtime needs.

    Per-package deploy images live under the shared ``containers_dir`` so
    other pipelines pick them up from cache; the merged deploy image lives
    under the per-pipeline name.
    """

    install_method = "container"

    def _prepare(self, ppl, pkg_list, context):
        """``(engine, uri, result)``; ``engine`` is None when the engine or
        the image is a question first."""
        from jarvis_cd.core import method_install

        result: Dict[str, Any] = {"method": "container", "packages":
                                  [p.get('pkg_id') for p in pkg_list]}
        engine = method_install.resolve_engine(ppl, context)
        if engine is None:
            asked = bool(context.issues) and context.issues[-1].get("answerable")
            result["status"] = "needs_decision" if asked else "blocked"
            return None, "", result
        ok, uri = method_install.container_image(ppl, pkg_list, context)
        result.update(engine=engine, image=uri or ppl.name,
                      engine_source=getattr(ppl, 'container_engine_source', 'yaml'))
        if not ok:
            result["status"] = "blocked"
            return None, "", result
        return engine, uri, result

    def _image_ready(self, ppl, engine, uri, pkg_list=()) -> bool:
        """The image is in this host's store, or in a shared archive the run nodes
        load (whatever this host's store is: the install may have run elsewhere)."""
        from jarvis_cd.core import method_install
        from jarvis_cd.core.pkg import Pkg

        image = uri or ppl.name
        if uri:
            here = method_install.image_present(ppl, engine, uri)
        else:
            here = Pkg._image_exists(engine, ppl.name,
                                     sif_dir=str(ppl.jarvis.get_containers_dir()))
        return here or method_install.archive_of(ppl, pkg_list, engine, image) is not None

    def _finish(self, ppl, image, pkg_list=(), context=None) -> None:
        from jarvis_cd.core import method_install

        ppl.container_image = image
        archive = None
        if context is not None:
            archive = method_install.keep_archive(
                ppl, pkg_list, ppl.container_engine, image, context)
        method_install._engine_env(ppl, archive)
        # Save side-effects (container_image was just set) and emit the
        # runtime artifacts (compose file / container-side pipeline yaml).
        ppl.save()
        if ppl.is_containerized():
            print("ContainerInstaller: generating container configuration files")
            ppl._generate_pipeline_container_yaml()
            if ppl.container_engine != 'apptainer':
                ppl._generate_pipeline_compose_file()

    def check(self, ppl, pkg_list):
        """Find-first: is the deploy image (pulled or built) already here?"""
        return self._with_context(
            ppl, "check", lambda context: self._check(ppl, pkg_list, context))

    def _check(self, ppl, pkg_list, context):
        from jarvis_cd.core import method_install
        from jarvis_cd.core.method_install import not_installed_issue

        engine, uri, result = self._prepare(ppl, pkg_list, context)
        if engine is None:
            return result
        if uri and engine != 'apptainer':
            # the image that runs: the pulled one, or the one the install
            # built on it with what JARVIS needs (sh, bash, sshd)
            deploy = method_install.deploy_image(ppl, pkg_list, uri)
            if deploy and self._image_ready(ppl, engine, deploy, pkg_list):
                self._finish(ppl, deploy, pkg_list, context)
                result.update(status="satisfied", deploy_image=deploy)
                return result
            what = (f"pull {uri}" if not self._image_ready(ppl, engine, uri, pkg_list)
                    else f"make {uri} ready to run (sh, bash, sshd)")
            context.raise_issue(not_installed_issue(
                "container", str(pkg_list[0].get('pkg_id') or 'container'), uri, [what],
                Path(f"{engine} image store")))
            result["status"] = "missing"
            return result
        if self._image_ready(ppl, engine, uri, pkg_list):
            self._finish(ppl, uri or ppl.name, pkg_list, context)
            result["status"] = "satisfied"
            return result
        image = uri or ppl.name
        what = f"pull {uri}" if uri else f"build the deploy image {ppl.name}"
        context.raise_issue(not_installed_issue(
            "container", str(pkg_list[0].get('pkg_id') or 'container'), image, [what],
            Path(str(ppl.jarvis.get_containers_dir()))
            if engine == 'apptainer' else Path(f"{engine} image store")))
        result["status"] = "missing"
        return result

    def install(self, ppl, pkg_list):
        return self._with_context(
            ppl, "install", lambda context: self._install(ppl, pkg_list, context))

    def _install(self, ppl, pkg_list, context):
        from jarvis_cd.core import method_install
        from jarvis_cd.core.method_install import (
            engine_fault, failed, image_present, run_logged)

        engine, uri, result = self._prepare(ppl, pkg_list, context)
        if engine is None:
            return result
        package = str(pkg_list[0].get('pkg_id') or 'container')
        if uri:
            deploy = None
            if engine != 'apptainer':
                deploy = method_install.deploy_image(ppl, pkg_list, uri)
                if deploy and not self._image_ready(ppl, engine, deploy, pkg_list):
                    deploy = None
            if deploy is None and not self._image_ready(ppl, engine, uri, pkg_list):
                context.ensure_may_build(f"pull the container image {uri}",
                                         [p.get('pkg_id') for p in pkg_list])
                context.report_progress(phase="building", current_package=uri)
                if engine == 'apptainer':
                    containers_dir = ppl.jarvis.get_containers_dir()
                    containers_dir.mkdir(parents=True, exist_ok=True)
                    argv = ['apptainer', 'pull', str(containers_dir / f'{ppl.name}.sif'), uri]
                else:
                    argv = [engine, 'pull', uri]
                pulled = run_logged(argv, context)
                if pulled.returncode != 0 or not image_present(ppl, engine, uri):
                    engine_fault(context, engine, package, pulled.stdout)
                    raise failed(context, "container_pull_failed", "container",
                                 package, uri,
                                 f"{engine} could not pull {uri}.", pulled.stdout,
                                 "check the image name and the host's registry access "
                                 "(proxy, login), then install again")
            if engine != 'apptainer' and deploy is None:
                deploy = method_install.make_ready(ppl, pkg_list, engine, uri, context)
            deploy = deploy or uri
            if deploy != uri:
                result["deploy_image"] = deploy
            print(f"ContainerInstaller: using prebuilt deploy container: {deploy}")
            self._finish(ppl, deploy, pkg_list, context)
        else:
            if not self._image_ready(ppl, engine, uri, pkg_list):
                self._build_pipeline_container(ppl)
            self._finish(ppl, ppl.name, pkg_list, context)
        result["status"] = "installed"
        return result

    # ------------------------------------------------------------------
    # Image lookup / pull
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_container_uri_available(ppl) -> bool:
        """Make ``ppl.container_uri`` usable as the deploy image.

        Checks for the image locally; if absent, pulls/imports it.
        For apptainer we pull into ``<containers_dir>/<name>.sif`` so
        downstream apptainer exec finds it at the standard path.
        """
        from jarvis_cd.shell import Exec, LocalExecInfo
        from jarvis_cd.core.pkg import Pkg

        if ppl.container_engine == 'apptainer':
            containers_dir = ppl.jarvis.get_containers_dir()
            sif_path = containers_dir / f'{ppl.name}.sif'
            if sif_path.exists():
                return True
            containers_dir.mkdir(parents=True, exist_ok=True)
            print(f"ContainerInstaller: pulling apptainer image "
                  f"{ppl.container_uri} -> {sif_path}")
            pull_cmd = f"apptainer pull {sif_path} {ppl.container_uri}"
            result = Exec(pull_cmd, LocalExecInfo()).run()
            return result.exit_code.get('localhost', 1) == 0

        engine = ppl.container_engine
        if Pkg._image_exists(engine, ppl.container_uri):
            return True
        print(f"ContainerInstaller: pulling container image "
              f"{ppl.container_uri}")
        result = Exec(f"{engine} pull {ppl.container_uri}",
                      LocalExecInfo()).run()
        return result.exit_code.get('localhost', 1) == 0

    # ------------------------------------------------------------------
    # Per-engine build
    # ------------------------------------------------------------------

    def _build_pipeline_container(self, ppl):
        """Build the pipeline's deploy image.

        Flow:
        1. Skip when the deploy image is already cached.
        2. Apptainer: build directly from a ``.def`` (no docker intermediate).
        3. Otherwise: start a build container, run each pkg's build.sh in
           it, commit it, then build per-package deploy images and merge
           them into one pipeline image.
        """
        from jarvis_cd.shell import Exec, LocalExecInfo
        from jarvis_cd.core.pkg import Pkg

        deploy_image_name = ppl.name
        pipeline_shared_dir = ppl.jarvis.get_pipeline_shared_dir(ppl.name)
        pipeline_shared_dir.mkdir(parents=True, exist_ok=True)
        containers_dir = ppl.jarvis.get_containers_dir()
        containers_dir.mkdir(parents=True, exist_ok=True)

        all_cached = all(
            pkg_def.get('config', {}).get('container_cache', True)
            for pkg_def in ppl.packages
        )
        if all_cached and Pkg._image_exists(
                ppl.container_engine, deploy_image_name,
                sif_dir=str(containers_dir)):
            print(f"ContainerInstaller: deploy image '{deploy_image_name}' "
                  "already exists, skipping build")
            return

        self._ensure_may_build(
            ppl, f"build the deploy container '{deploy_image_name}'",
            [pkg_def.get('pkg_id') for pkg_def in ppl.packages])
        if ppl.container_engine == 'apptainer':
            self._build_apptainer_native(
                ppl, deploy_image_name, pipeline_shared_dir, containers_dir)
            return

        build_engine = ppl.container_engine
        build_container_name = f'jarvis-build-{ppl.name}'
        build_image_name = f'jarvis-build-{ppl.name}'
        base_image = ppl.container_base

        print(f"ContainerInstaller: starting build container from {base_image}")
        start_cmd = (
            f"{build_engine} run -d --name {build_container_name} "
            f"--network=host {base_image} sleep infinity"
        )
        result = Exec(start_cmd, LocalExecInfo()).run()
        if result.exit_code.get('localhost', 1) != 0:
            raise RuntimeError(
                f"Failed to start build container '{build_container_name}'"
            )

        try:
            has_build_content = self._run_phase1_builds(
                ppl, build_engine, build_container_name,
                pipeline_shared_dir,
            )
            if has_build_content:
                print(f"ContainerInstaller: committing build container as "
                      f"{build_image_name}")
                commit_cmd = (
                    f"{build_engine} commit {build_container_name} "
                    f"{build_image_name}"
                )
                result = Exec(commit_cmd, LocalExecInfo()).run()
                if result.exit_code.get('localhost', 1) != 0:
                    raise RuntimeError(
                        f"Failed to commit build container as "
                        f"'{build_image_name}'"
                    )
        finally:
            Exec(f"{build_engine} rm -f {build_container_name}",
                 LocalExecInfo(hide_output=True)).run()

        self._run_phase2_deploy(
            ppl, build_engine, build_image_name, deploy_image_name,
            pipeline_shared_dir, containers_dir,
        )

    # ------------------------------------------------------------------
    # Phase 1: per-package build.sh inside a single build container
    # ------------------------------------------------------------------

    def _run_phase1_builds(self, ppl, build_engine, build_container_name,
                           pipeline_shared_dir) -> bool:
        from jarvis_cd.shell import Exec, LocalExecInfo
        from jarvis_cd.core.pkg import Pkg

        has_build_content = False
        for pkg_def in ppl.packages:
            pkg_instance = ppl._load_package_instance(pkg_def, ppl.env)
            pkg_instance.config['deploy_mode'] = pkg_def.get(
                'config', {}).get('deploy_mode', 'default')

            build_result = pkg_instance._build_phase()
            if not build_result:
                continue
            script_content, build_suffix = build_result
            if not script_content:
                continue

            pkg_instance._build_suffix = build_suffix
            pkg_name_raw = pkg_def['pkg_type'].split('.')[-1].replace('_', '-')
            pkg_deploy_name = f'jarvis-deploy-{pkg_name_raw}'
            if build_suffix:
                pkg_deploy_name = f'{pkg_deploy_name}-{build_suffix}'
            use_cache = pkg_def.get('config', {}).get('container_cache', True)

            if use_cache and Pkg._image_exists(build_engine, pkg_deploy_name):
                print(f"ContainerInstaller: injecting cached '{pkg_deploy_name}'"
                      f" into build container")
                temp_name = f'jarvis-inject-{pkg_name_raw}'
                Exec(f"{build_engine} rm -f {temp_name}",
                     LocalExecInfo(hide_output=True)).run()
                result = Exec(
                    f"{build_engine} create --name {temp_name} {pkg_deploy_name}",
                    LocalExecInfo(hide_output=True)).run()
                if result.exit_code.get('localhost', 1) != 0:
                    raise RuntimeError(
                        f"Failed to create inject container from "
                        f"'{pkg_deploy_name}'"
                    )
                for src_path in ['/usr/local', '/opt']:
                    pipe_cmd = (
                        f"set -e; "
                        f"tarfile=$(mktemp /tmp/jarvis-inject-XXXXXX.tar); "
                        f"trap 'rm -f \"$tarfile\"' EXIT; "
                        f"{build_engine} cp {temp_name}:{src_path}/. - "
                        f"  > \"$tarfile\" 2>/dev/null; "
                        f"if [ \"$(tar tf \"$tarfile\" 2>/dev/null "
                        f"          | wc -l)\" -eq 0 ]; then "
                        f"  exit 0; "
                        f"fi; "
                        f"cat \"$tarfile\" | {build_engine} cp - "
                        f"{build_container_name}:{src_path}"
                    )
                    result = Exec(pipe_cmd,
                                  LocalExecInfo(hide_output=True)).run()
                    if result.exit_code.get('localhost', 1) != 0:
                        raise RuntimeError(
                            f"Failed to inject '{pkg_deploy_name}' "
                            f"({src_path}) into build container"
                        )
                Exec(f"{build_engine} rm {temp_name}",
                     LocalExecInfo(hide_output=True)).run()
                Exec(f"{build_engine} exec {build_container_name} ldconfig",
                     LocalExecInfo(hide_output=True)).run()
                has_build_content = True
                continue

            has_build_content = True
            pkg_name = pkg_def['pkg_name']

            script_path = pipeline_shared_dir / f'build-{pkg_name}.sh'
            with open(script_path, 'w') as f:
                f.write(script_content)

            pkg_ctx_dir = f'/tmp/pkg-ctx-{pkg_name}'
            Exec(
                f"{build_engine} exec {build_container_name} "
                f"mkdir -p {pkg_ctx_dir}",
                LocalExecInfo(hide_output=True),
            ).run()
            Exec(
                f"{build_engine} cp {script_path} "
                f"{build_container_name}:{pkg_ctx_dir}/build.sh",
                LocalExecInfo(),
            ).run()
            pkg_dir = (Path(pkg_instance.pkg_dir)
                       if pkg_instance.pkg_dir else None)
            if pkg_dir and pkg_dir.is_dir():
                skip = {
                    'pkg.py', '__pycache__', '__init__.py',
                    'build.sh', 'Dockerfile.deploy',
                    'README.md', 'README.MD',
                    'INSTALL.md', 'INSTALL.MD',
                    'USE.md', 'USE.MD',
                }
                for entry in sorted(pkg_dir.iterdir()):
                    if entry.name in skip:
                        continue
                    if entry.suffix in ('.pyc', '.pyo'):
                        continue
                    Exec(
                        f"{build_engine} cp {entry} "
                        f"{build_container_name}:{pkg_ctx_dir}/",
                        LocalExecInfo(hide_output=True),
                    ).run()

            print(f"ContainerInstaller: building {pkg_name} in container")
            exec_cmd = (
                f"{build_engine} exec -w {pkg_ctx_dir} "
                f"{build_container_name} "
                f"bash {pkg_ctx_dir}/build.sh"
            )
            result = Exec(exec_cmd, LocalExecInfo()).run()
            if result.exit_code.get('localhost', 1) != 0:
                raise RuntimeError(
                    f"Build script failed for '{pkg_name}'. "
                    f"Script: {script_path}"
                )
            print(f"ContainerInstaller: build complete: {pkg_name}")

        return has_build_content

    # ------------------------------------------------------------------
    # Phase 2: per-package deploy Dockerfiles + merged pipeline image
    # ------------------------------------------------------------------

    def _run_phase2_deploy(self, ppl, build_engine, build_image_name,
                           deploy_image_name, pipeline_shared_dir,
                           containers_dir):
        from jarvis_cd.shell import Exec, LocalExecInfo
        from jarvis_cd.core.pkg import Pkg, Library

        per_pkg_deploy_images: List[str] = []

        for pkg_def in ppl.packages:
            pkg_instance = ppl._load_package_instance(pkg_def, ppl.env)
            pkg_instance.config['deploy_mode'] = pkg_def.get(
                'config', {}).get('deploy_mode', 'default')

            build_result = pkg_instance._build_phase()
            build_suffix = (
                build_result[1]
                if build_result and len(build_result) > 1 else ''
            )
            pkg_instance._build_suffix = ''

            deploy_result = pkg_instance._build_deploy_phase()
            if not deploy_result:
                continue
            deploy_content, deploy_suffix = deploy_result
            if not deploy_content:
                continue

            effective_suffix = build_suffix or deploy_suffix

            pkg_name = pkg_def['pkg_type'].split('.')[-1].replace('_', '-')
            pkg_deploy_name = f'jarvis-deploy-{pkg_name}'
            if effective_suffix:
                pkg_deploy_name = f'{pkg_deploy_name}-{effective_suffix}'

            deploy_content = deploy_content.replace(
                pkg_instance.build_image_name(), build_image_name)

            use_cache = pkg_def.get('config', {}).get('container_cache', True)
            if use_cache and Pkg._image_exists(build_engine, pkg_deploy_name):
                print(f"ContainerInstaller: deploy image '{pkg_deploy_name}' "
                      "cached, skipping build")
            else:
                deploy_df_path = (
                    pipeline_shared_dir / f'deploy-{pkg_name}.Dockerfile'
                )
                with open(deploy_df_path, 'w') as f:
                    f.write(deploy_content)
                print(f"ContainerInstaller: building per-package deploy image: "
                      f"{pkg_deploy_name}")
                build_cmd = (
                    f"{build_engine} build --network=host -t {pkg_deploy_name} "
                    f"-f {deploy_df_path} {pipeline_shared_dir}"
                )
                result = Exec(build_cmd, LocalExecInfo()).run()
                if result.exit_code.get('localhost', 1) != 0:
                    raise RuntimeError(
                        f"Failed to build deploy image '{pkg_deploy_name}'"
                    )

            if not isinstance(pkg_instance, Library):
                per_pkg_deploy_images.append(pkg_deploy_name)

        if not per_pkg_deploy_images:
            print("ContainerInstaller: no deploy Dockerfile content from any package")
            return

        # Always build a final image that ends in a fresh `ldconfig`, even
        # for the single-package case. Merely tagging the per-package image
        # is not enough: a package's own Dockerfile.deploy may COPY shared
        # libraries (e.g. libhdf5*.so* for IOR) into /usr/local/lib whose
        # `RUN ldconfig` layer can be served stale from Docker's build cache,
        # leaving the libs present on disk but absent from /etc/ld.so.cache
        # — so the binary aborts at runtime with "cannot open shared object
        # file". Re-running ldconfig here (with --no-cache on this short
        # final stage) guarantees the cache reflects the libraries actually
        # present in the merged image.
        lines = [f"FROM {per_pkg_deploy_images[0]}"]
        for img in per_pkg_deploy_images[1:]:
            lines.append(f"COPY --from={img} /usr/local /usr/local")
            lines.append(
                f"COPY --from={img} /usr/lib/x86_64-linux-gnu "
                f"/usr/lib/x86_64-linux-gnu"
            )
            lines.append(f"COPY --from={img} /opt /opt")
        lines.append("RUN ldconfig")
        lines.append('CMD ["/bin/bash"]')
        deploy_dockerfile = "\n".join(lines)

        deploy_dockerfile_path = pipeline_shared_dir / 'deploy.Dockerfile'
        with open(deploy_dockerfile_path, 'w') as f:
            f.write(deploy_dockerfile)

        print(f"ContainerInstaller: building merged deploy image: "
              f"{deploy_image_name}")
        deploy_cmd = (
            f"{build_engine} build --no-cache --network=host "
            f"-t {deploy_image_name} "
            f"-f {deploy_dockerfile_path} {pipeline_shared_dir}"
        )
        result = Exec(deploy_cmd, LocalExecInfo()).run()
        if result.exit_code.get('localhost', 1) != 0:
            raise RuntimeError(
                f"Failed to build deploy image '{deploy_image_name}'"
            )

        if ppl.container_engine == 'apptainer':
            sif_path = containers_dir / f'{deploy_image_name}.sif'
            print(f"ContainerInstaller: converting to Apptainer SIF: {sif_path}")
            from jarvis_cd.shell.container_compose_exec import ApptainerBuildExec
            ApptainerBuildExec(
                deploy_image_name, str(sif_path),
                LocalExecInfo(), source='docker-daemon'
            ).run()
            print(f"ContainerInstaller: apptainer SIF ready: {sif_path}")
        else:
            print(f"ContainerInstaller: deploy image ready: {deploy_image_name}")

        Exec(f"{build_engine} rmi {build_image_name}",
             LocalExecInfo(hide_output=True)).run()

    # ------------------------------------------------------------------
    # Apptainer-native build (no docker intermediate)
    # ------------------------------------------------------------------

    @staticmethod
    def _dockerfile_deploy_to_post(dockerfile: str):
        """Translate a single-stage view of a Dockerfile.deploy into bash
        for an Apptainer ``%post``. See pipeline.py history for the long
        version of this comment.

        :return: (post_script, env_lines)
        """
        physical = dockerfile.splitlines()
        logical = []
        buf = ''
        for line in physical:
            if line.rstrip().endswith('\\'):
                buf += line.rstrip()[:-1]
                continue
            buf += line
            logical.append(buf)
            buf = ''
        if buf:
            logical.append(buf)

        post_lines = []
        env_lines = []
        DROP = {'FROM', 'COPY', 'CMD', 'ENTRYPOINT', 'EXPOSE', 'LABEL',
                'ARG', 'USER', 'HEALTHCHECK', 'SHELL', 'VOLUME',
                'ONBUILD', 'STOPSIGNAL'}
        for line in logical:
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            head, _, rest = stripped.partition(' ')
            head_upper = head.upper()
            if head_upper in DROP:
                continue
            if head_upper == 'RUN':
                post_lines.append(rest)
            elif head_upper == 'WORKDIR':
                post_lines.append(f'mkdir -p {rest} && cd {rest}')
            elif head_upper == 'ENV':
                if '=' in rest:
                    for tok in rest.split():
                        if '=' in tok:
                            k, _, v = tok.partition('=')
                            env_lines.append(f'export {k}={v}')
                else:
                    k, _, v = rest.partition(' ')
                    env_lines.append(f'export {k}={v}')
        return '\n'.join(post_lines), env_lines

    def _build_apptainer_native(self, ppl, deploy_image_name,
                                pipeline_shared_dir, containers_dir):
        from jarvis_cd.shell import Exec, LocalExecInfo

        base_image = ppl.container_base
        def_path = pipeline_shared_dir / f'{deploy_image_name}.def'
        sif_path = containers_dir / f'{deploy_image_name}.sif'

        AUX_SKIP = {
            'pkg.py', '__pycache__', '__init__.py',
            'build.sh', 'Dockerfile.deploy',
            'README.md', 'README.MD',
            'INSTALL.md', 'INSTALL.MD',
            'USE.md', 'USE.MD',
        }
        build_scripts = []
        deploy_runtime = []
        files_lines = []
        cleanup_dirs = []
        env_paths = []
        env_extra = []
        for pkg_def in ppl.packages:
            pkg_instance = ppl._load_package_instance(pkg_def, ppl.env)
            pkg_instance.config['deploy_mode'] = pkg_def.get(
                'config', {}).get('deploy_mode', 'default')
            pkg_name = pkg_def['pkg_name']

            build_result = pkg_instance._build_phase()
            if build_result:
                script_content, _ = build_result
                if script_content:
                    script_path = pipeline_shared_dir / f'build-{pkg_name}.sh'
                    with open(script_path, 'w') as f:
                        f.write(script_content)
                    pkg_ctx_dir = f'/opt/pkg-ctx-{pkg_name}'
                    files_lines.append(
                        f'{script_path} {pkg_ctx_dir}/build.sh')
                    pkg_dir = (Path(pkg_instance.pkg_dir)
                               if pkg_instance.pkg_dir else None)
                    if pkg_dir and pkg_dir.is_dir():
                        for entry in sorted(pkg_dir.iterdir()):
                            if entry.name in AUX_SKIP:
                                continue
                            if entry.suffix in ('.pyc', '.pyo'):
                                continue
                            files_lines.append(
                                f'{entry} {pkg_ctx_dir}/{entry.name}')
                    build_scripts.append(f'# --- Build: {pkg_name} ---')
                    build_scripts.append(f'cd {pkg_ctx_dir}')
                    build_scripts.append(f'bash {pkg_ctx_dir}/build.sh')
                    cleanup_dirs.append(pkg_ctx_dir)

            deploy_result = pkg_instance._build_deploy_phase()
            if deploy_result:
                df_content, _ = deploy_result
                if df_content:
                    runtime_sh, env_lines = self._dockerfile_deploy_to_post(
                        df_content)
                    if runtime_sh.strip():
                        deploy_runtime.append(
                            f'# --- Deploy runtime: {pkg_name} ---')
                        deploy_runtime.append(runtime_sh)
                    env_extra.extend(env_lines)

            pkg_short = pkg_def['pkg_type'].split('.')[-1]
            env_paths.append(f'/opt/{pkg_short}/install/bin')

        if not build_scripts and not deploy_runtime:
            print("ContainerInstaller: no build scripts from any package")
            return

        env_path_str = ':'.join(env_paths + ['$PATH'])
        env_ld_str = ':'.join(
            f'/opt/{p["pkg_type"].split(".")[-1]}/install/lib'
            for p in ppl.packages) + ':$LD_LIBRARY_PATH'

        def_content = f"Bootstrap: docker\nFrom: {base_image}\n\n"
        if files_lines:
            def_content += "%files\n"
            for line in files_lines:
                def_content += f"    {line}\n"
            def_content += "\n"
        def_content += "%post\n"
        def_content += "export DEBIAN_FRONTEND=noninteractive\n"
        for var in ('http_proxy', 'https_proxy', 'HTTP_PROXY',
                    'HTTPS_PROXY', 'no_proxy', 'NO_PROXY'):
            val = os.environ.get(var)
            if val:
                def_content += f"export {var}={val}\n"
        def_content += '\n'.join(build_scripts)
        if deploy_runtime:
            def_content += "\n\n# === Deploy runtime layer ===\n"
            def_content += '\n'.join(deploy_runtime)
        if cleanup_dirs:
            def_content += "\n\n# Drop per-package staging dirs from the SIF.\n"
            for d in cleanup_dirs:
                def_content += f"rm -rf {d}\n"
        def_content += "\n\n%environment\n"
        def_content += f"export PATH={env_path_str}\n"
        def_content += f"export LD_LIBRARY_PATH={env_ld_str}\n"
        for line in env_extra:
            def_content += f"{line}\n"

        with open(def_path, 'w') as f:
            f.write(def_content)

        print(f"ContainerInstaller: building Apptainer SIF from "
              f"definition: {def_path}")
        build_cmd = f"apptainer build --fakeroot {sif_path} {def_path}"
        result = Exec(build_cmd, LocalExecInfo()).run()
        if result.exit_code.get('localhost', 1) != 0:
            raise RuntimeError(
                f"Apptainer build failed. Definition: {def_path}"
            )
        print(f"ContainerInstaller: apptainer SIF ready: {sif_path}")
