import json
import sys
import os
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Any, Dict
from jarvis_cd.util.argparse import ArgParse
from jarvis_cd.core.config import BuiltinResourceGraphUnavailable, Jarvis
from jarvis_cd.core.execution import ExecutionHandle
from jarvis_cd.core.pipeline import Pipeline
from jarvis_cd.core.pipeline_test import load_yaml_auto
from jarvis_cd.core.pipeline_index import PipelineIndexManager
from jarvis_cd.core.repository import RepositoryManager
from jarvis_cd.core.pkg import Pkg
from jarvis_cd.core.environment import EnvironmentManager
from jarvis_cd.core.resource_graph import ResourceGraphManager


BUILTIN_RESOURCE_GRAPH_RESULT_SCHEMA = "jarvis.resource-graph-builtin.v1"
MAX_BUILTIN_RESOURCE_GRAPH_RESULT_BYTES = 64 * 1024


class JarvisCLI(ArgParse):
    """
    Main Jarvis CLI using the custom ArgParse class.
    Provides commands for initialization, pipeline management, repository management, etc.
    """

    def __init__(self):
        super().__init__()
        self.jarvis = None
        self.jarvis_config = None
        self.current_pipeline = None
        self._current_test = None  # Pipeline test instance
        self.pipeline_index_manager = None
        self.repo_manager = None
        self.env_manager = None
        self.rg_manager = None
        self.module_manager = None

    def define_options(self):
        """Define the complete Jarvis CLI command structure"""

        # Main menu (empty command for global options)
        self.add_menu("")
        self.add_cmd("", keep_remainder=True)
        self.add_args(
            [
                {
                    "name": "help",
                    "msg": "Show help information",
                    "type": bool,
                    "default": False,
                    "aliases": ["h"],
                }
            ]
        )

        # Init command
        self.add_menu("init", msg="Initialize Jarvis configuration")
        self.add_cmd(
            "init",
            msg="Initialize Jarvis configuration directories",
            keep_remainder=False,
        )
        self.add_args(
            [
                {
                    "name": "config_dir",
                    "msg": "Configuration directory",
                    "type": str,
                    "pos": True,
                    "default": "~/.ppi-jarvis/config",
                    "class": "dirs",
                    "rank": 0,
                },
                {
                    "name": "private_dir",
                    "msg": "Private data directory",
                    "type": str,
                    "pos": True,
                    "default": "~/.ppi-jarvis/private",
                    "class": "dirs",
                    "rank": 1,
                },
                {
                    "name": "shared_dir",
                    "msg": "Shared data directory",
                    "type": str,
                    "pos": True,
                    "default": "~/.ppi-jarvis/shared",
                    "class": "dirs",
                    "rank": 2,
                },
                {
                    "name": "force",
                    "msg": "Force override of existing repos and resource_graph",
                    "type": bool,
                    "default": False,
                },
                {
                    "name": "no_builtin",
                    "msg": (
                        "Leave the builtin package repository out of this root "
                        "(records no_builtin in jarvis_config.yaml; unset keeps "
                        "JARVIS_NO_BUILTIN, else the root's current setting)"
                    ),
                    "type": bool,
                },
            ]
        )

        # Pipeline commands
        self.add_menu("ppl", msg="Pipeline management commands")

        self.add_cmd("ppl create", msg="Create a new pipeline", aliases=["ppl c"])
        self.add_args(
            [
                {
                    "name": "pipeline_name",
                    "msg": "Name of the pipeline to create",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "ppl append",
            msg="Add a package to current pipeline",
            aliases=["ppl a"],
            keep_remainder=True,
        )
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package specification (repo.pkg or just pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                    "class": "pkg",
                    "rank": 0,
                },
                {
                    "name": "package_alias",
                    "msg": "Alias for the package in pipeline",
                    "type": str,
                    "pos": True,
                    "class": "pkg",
                    "rank": 1,
                },
            ]
        )

        self.add_cmd("ppl run", msg="Run a pipeline", aliases=["ppl r"])
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to load (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline YAML file to run (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
                {
                    "name": "execution_id",
                    "aliases": ["execution-id"],
                    "msg": "Optional caller-selected JARVIS execution identity",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the execution handle as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "no_wait",
                    "msg": "Return a live handle after launching an owned local process",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("ppl start", msg="Start current pipeline")
        self.add_args([])

        self.add_cmd(
            "ppl stop",
            msg="Stop current pipeline (or a pipeline YAML, e.g. an execution snapshot)",
        )
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to stop (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline YAML to stop (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
            ]
        )

        self.add_cmd("ppl kill", msg="Force kill current pipeline")
        self.add_args([])

        self.add_cmd("ppl clean", msg="Clean current pipeline data")
        self.add_args([])

        self.add_cmd("ppl rerun", msg="Destroy pipeline output and re-run")
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to load (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline YAML file to run (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
            ]
        )

        self.add_cmd("ppl retest", msg="Destroy test output and re-run all tests")
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to load (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline test YAML file to run (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
            ]
        )

        self.add_cmd("ppl status", msg="Show current pipeline status")
        self.add_args([])

        self.add_cmd("ppl load", msg="Load a pipeline from file")
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to load (yaml)",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline file to load",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
            ]
        )

        self.add_cmd(
            "ppl submit",
            msg="Generate (and optionally submit) a scheduler "
            "job script for the current pipeline or a YAML "
            "test file",
        )
        self.add_args(
            [
                {
                    "name": "pipeline_file",
                    "msg": "Optional pipeline / test YAML to submit (defaults "
                    "to the current pipeline)",
                    "type": str,
                    "pos": True,
                    "required": False,
                },
                {
                    "name": "no_submit",
                    "msg": "Only write the PSI/J job description, do not submit",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "wait",
                    "msg": "Wait for the scheduler workload to finish",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "execution_id",
                    "aliases": ["execution-id"],
                    "msg": "Optional caller-selected JARVIS execution identity",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the execution handle as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "plan",
                    "msg": "Resolve the submission (scheduler, components, couplings, "
                    "script and its sha256, issues) without submitting or running Spack",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "plan_sha256",
                    "aliases": ["plan-sha256"],
                    "msg": "Submit only if the rendered plan still has this plan_sha256 "
                    "(from +plan); otherwise refuse with exit 5",
                    "type": str,
                    "required": False,
                },
            ]
        )

        self.add_cmd(
            "ppl install",
            msg="Check or install the pipeline's packages (find-first for "
            "Spack); exits 3 when a decision is needed",
        )
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to install (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline YAML (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
                {
                    "name": "check",
                    "msg": "Report installed vs missing without building",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "answers",
                    "msg": "answers.json mapping issue ids to chosen constraints",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "forget",
                    "msg": "Forget recorded decisions: an issue_id (or 8+ digit "
                    "prefix), a site subject (mpi, compiler, spack), a package, "
                    "a recorded constraint/candidate, or all. Alone it only "
                    "forgets; with +check or +submit it then continues",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "submit",
                    "msg": "Run the install as a 1-node scheduler job instead",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "plan",
                    "msg": "With +submit: resolve the install job (scheduler, script and "
                    "its sha256) without submitting or running Spack",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "plan_sha256",
                    "aliases": ["plan-sha256"],
                    "msg": "With +submit: submit only if the rendered plan still has this "
                    "plan_sha256 (from +plan); otherwise refuse with exit 5",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "allow_local",
                    "aliases": ["allow-local"],
                    "msg": "Allow building on this host outside a scheduler "
                    "allocation (never on a site login node)",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "execution_id",
                    "aliases": ["execution-id"],
                    "msg": "Execution identity for the +submit job",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the install report (or +submit handle) as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "ppl check",
            msg="Validate coupling (services, host_slice, start_mode, ports) "
            "and configuration_rules without running; exits 5 on errors",
        )
        self.add_args(
            [
                {
                    "name": "load_type",
                    "msg": "Type of pipeline to check (yaml) or current",
                    "type": str,
                    "pos": True,
                    "default": "current",
                },
                {
                    "name": "pipeline_file",
                    "msg": "Pipeline YAML (required if load_type is yaml)",
                    "type": str,
                    "pos": True,
                },
                {
                    "name": "json",
                    "msg": "Print the jarvis.pipeline-check.v1 document",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_menu("execution", msg="Durable pipeline execution records")
        self.add_cmd(
            "execution get",
            msg="Get one exact execution record",
            aliases=["execution query", "execution status"],
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the complete record as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution cancel",
            msg="Cancel a scheduler execution (PSI/J cancel) and record it canceled",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the resulting record as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution stop",
            msg="Gracefully stop a scheduler execution: write its stop request; "
            "the job entry runs ppl stop and finalizes the record",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "wait",
                    "msg": "Wait until the execution reaches a terminal state",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "timeout",
                    "msg": "Seconds to wait with +wait",
                    "type": int,
                    "default": 120,
                },
                {
                    "name": "json",
                    "msg": "Print the resulting record as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution move",
            msg="Move a pending scheduler execution to another queue "
            "(Slurm partition only, via jarvis_cd.core.queues)",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "queue",
                    "aliases": ["partition"],
                    "msg": "Target queue (Slurm partition)",
                    "type": str,
                    "required": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the resulting record (or refusal) as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("execution list", msg="List pipeline execution records")
        self.add_args(
            [
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the complete record list as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution progress",
            msg="Get validated package progress for one execution",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the complete progress snapshot as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution artifacts",
            msg="List generated artifacts for one execution",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the complete artifact snapshot as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution service-runtimes",
            msg="List current network services for one execution",
            aliases=["execution services"],
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Pipeline identity (defaults to current pipeline)",
                    "type": str,
                    "required": False,
                },
                {
                    "name": "json",
                    "msg": "Print the complete service-runtime snapshot as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "execution resolve-service-runtime-authority",
            msg="Resolve one private service capability for a trusted connector",
        )
        self.add_args(
            [
                {
                    "name": "execution_id",
                    "msg": "JARVIS execution identity",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "pipeline_id",
                    "aliases": ["pipeline-id"],
                    "msg": "Exact pipeline identity",
                    "type": str,
                    "required": True,
                },
                {
                    "name": "package_id",
                    "aliases": ["package-id"],
                    "msg": "Exact package identity",
                    "type": str,
                    "required": True,
                },
                {
                    "name": "service_instance_id",
                    "aliases": ["service-instance-id"],
                    "msg": "Exact service instance identity",
                    "type": str,
                    "required": True,
                },
                {
                    "name": "revision",
                    "msg": "Exact current service revision",
                    "type": int,
                    "required": True,
                },
                {
                    "name": "token_sha256",
                    "aliases": ["token-sha256"],
                    "msg": "Expected public bearer-token digest",
                    "type": str,
                    "required": True,
                },
                {
                    "name": "json",
                    "msg": "Emit the private authority document",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("ppl update", msg="Update current pipeline")
        self.add_args(
            [
                {
                    "name": "update_type",
                    "msg": "Type of update (yaml)",
                    "type": str,
                    "pos": True,
                    "default": "yaml",
                },
                {
                    "name": "container",
                    "msg": "Rebuild container image",
                    "type": bool,
                    "default": False,
                },
                {
                    "name": "no_cache",
                    "msg": "Disable cache during container rebuild",
                    "type": bool,
                    "default": False,
                },
            ]
        )

        self.add_cmd("ppl conf", msg="Configure pipeline parameters")
        self.add_args(
            [
                {
                    "name": "hostfile",
                    "msg": "Path to pipeline-specific hostfile",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "container_image",
                    "msg": "Pre-built container image to use",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "container_engine",
                    "msg": "Container engine (docker/podman)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "container_base",
                    "msg": "Base container image",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "container_ssh_port",
                    "msg": "SSH port for containers",
                    "type": int,
                    "default": None,
                },
            ]
        )

        self.add_cmd("ppl list", msg="List all pipelines", aliases=["ppl ls"])
        self.add_args([])

        self.add_cmd("ppl print", msg="Print current pipeline configuration")
        self.add_args([])

        self.add_cmd("ppl path", msg="Print pipeline directory paths")
        self.add_args(
            [
                {
                    "name": "shared",
                    "msg": "Print only shared directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "private",
                    "msg": "Print only private directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "config",
                    "msg": "Print only config directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd(
            "ppl rm",
            msg="Remove a package from current pipeline",
            aliases=["ppl remove"],
        )
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to remove (pkg_id or pipeline.pkg_id)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("ppl destroy", msg="Destroy a pipeline")
        self.add_args(
            [
                {
                    "name": "pipeline_name",
                    "msg": "Name of pipeline to destroy (optional, defaults to current)",
                    "type": str,
                    "pos": True,
                }
            ]
        )

        # Pipeline environment commands - need to add menu first
        self.add_menu("ppl env", msg="Pipeline environment management")

        self.add_cmd(
            "ppl env build",
            msg="Build environment for current pipeline",
            keep_remainder=True,
        )
        self.add_args([])

        self.add_cmd("ppl env copy", msg="Copy named environment to current pipeline")
        self.add_args(
            [
                {
                    "name": "env_name",
                    "msg": "Name of environment to copy",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("ppl env show", msg="Show current pipeline environment")
        self.add_args([])

        # Pipeline index commands
        self.add_menu("ppl index", msg="Pipeline index management")

        self.add_cmd("ppl index load", msg="Load a pipeline script from an index")
        self.add_args(
            [
                {
                    "name": "index_query",
                    "msg": "Index query (e.g., repo.subdir.script)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("ppl index copy", msg="Copy a pipeline script from an index")
        self.add_args(
            [
                {
                    "name": "index_query",
                    "msg": "Index query (e.g., repo.subdir.script)",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "output",
                    "msg": "Output directory or file (optional)",
                    "type": str,
                    "required": False,
                    "pos": True,
                },
            ]
        )

        self.add_cmd(
            "ppl index list",
            msg="List available pipeline scripts in indexes",
            aliases=["ppl index ls"],
        )
        self.add_args(
            [
                {
                    "name": "repo_name",
                    "msg": "Repository name to list (optional)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        # Change directory (switch current pipeline)
        self.add_cmd("cd", msg="Change current pipeline")
        self.add_args(
            [
                {
                    "name": "pipeline_name",
                    "msg": "Name of pipeline to switch to",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        # Repository commands
        self.add_menu("repo", msg="Repository management commands")

        self.add_cmd("repo add", msg="Add a repository (directory or git URL) to Jarvis")
        self.add_args(
            [
                {
                    "name": "repo_path",
                    "msg": (
                        "Path to repository directory, or a git URL (https://, "
                        "ssh://, file://, git@host:org/repo.git) to clone into "
                        "<JARVIS_ROOT>/repos/<name> (URL basename, '-' and '.' "
                        "as '_')"
                    ),
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "force",
                    "msg": "Force overwrite if repository already exists (re-clone a git URL)",
                    "type": bool,
                    "default": False,
                    "aliases": ["f"],
                },
                {
                    "name": "ref",
                    "msg": "Branch, tag or commit to check out (git URL only)",
                    "type": str,
                    "default": None,
                },
            ]
        )

        self.add_cmd(
            "repo update",
            msg="Fetch a git-cloned repository: a branch moves to origin, a pinned clone stays",
        )
        self.add_args(
            [
                {
                    "name": "repo_name",
                    "msg": "Name of a repository added from a git URL",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "ref",
                    "msg": "Branch, tag or commit to move to (a tag or commit pins the clone)",
                    "type": str,
                    "default": None,
                },
            ]
        )

        self.add_cmd(
            "repo remove", msg="Remove a repository from Jarvis", aliases=["repo rm"]
        )
        self.add_args(
            [
                {
                    "name": "repo_name",
                    "msg": (
                        "Name of repository to remove (not full path); 'builtin' "
                        "also leaves the builtin repository out of this root"
                    ),
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "repo list", msg="List all registered repositories", aliases=["repo ls"]
        )
        self.add_args(
            [
                {
                    "name": "json",
                    "msg": "Print the jarvis.repos.v1 document: repositories, "
                    "their packages, menus and contracts",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("repo create", msg="Create a new package in repository")
        self.add_args(
            [
                {
                    "name": "package_name",
                    "msg": "Name of package to create",
                    "type": str,
                    "required": True,
                    "pos": True,
                    "class": "pkg",
                    "rank": 0,
                },
                {
                    "name": "package_type",
                    "msg": "Type of package (service, app, interceptor)",
                    "type": str,
                    "required": True,
                    "pos": True,
                    "choices": ["service", "app", "interceptor"],
                    "class": "pkg",
                    "rank": 1,
                },
            ]
        )

        # Container commands
        self.add_menu("container", msg="Container image management commands")

        self.add_cmd(
            "container list", msg="List all container images", aliases=["container ls"]
        )
        self.add_args([])

        self.add_cmd(
            "container remove", msg="Remove a container image", aliases=["container rm"]
        )
        self.add_args(
            [
                {
                    "name": "container_name",
                    "msg": "Name of container to remove",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("container update", msg="Force rebuild a container image")
        self.add_args(
            [
                {
                    "name": "container_name",
                    "msg": "Name of container to rebuild",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "no_cache",
                    "msg": "Disable cache during rebuild",
                    "type": bool,
                    "default": False,
                },
                {
                    "name": "engine",
                    "msg": "Container engine to use (docker or podman)",
                    "type": str,
                    "default": None,
                    "choices": ["docker", "podman"],
                },
            ]
        )

        # Package commands
        self.add_menu("pkg", msg="Package management commands")

        self.add_cmd(
            "pkg configure",
            msg="Configure a package",
            aliases=["pkg conf"],
            keep_remainder=True,
        )
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to configure (pkg or pipeline.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("pkg readme", msg="Show package README")
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to show README for (pkg or repo.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("pkg path", msg="Show package directory paths")
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to show paths for (pkg or repo.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "shared",
                    "msg": "Print only shared directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "private",
                    "msg": "Print only private directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "config",
                    "msg": "Print only config directory",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("pkg help", msg="Show package configuration help")
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to show help for (pkg or repo.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        # Package container inspection commands
        self.add_menu(
            "pkg container", msg="Inspect a package's container build artifacts"
        )

        self.add_cmd(
            "pkg container build",
            msg="Print the build.sh jarvis would run inside the build container",
        )
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to inspect (pkg, pipeline.pkg, or repo.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "pkg container deploy",
            msg="Print the Dockerfile.deploy jarvis would use to build the deploy image",
        )
        self.add_args(
            [
                {
                    "name": "package_spec",
                    "msg": "Package to inspect (pkg, pipeline.pkg, or repo.pkg)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        # Environment commands
        self.add_menu("env", msg="Named environment management")

        self.add_cmd("env build", msg="Build a named environment", keep_remainder=True)
        self.add_args(
            [
                {
                    "name": "env_name",
                    "msg": "Name of environment to create",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("env list", msg="List all named environments", aliases=["env ls"])
        self.add_args([])

        self.add_cmd("env show", msg="Show a named environment")
        self.add_args(
            [
                {
                    "name": "env_name",
                    "msg": "Name of environment to show",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        # Set hostfile command
        self.add_menu("hostfile", msg="Hostfile management")
        self.add_cmd("hostfile set", msg="Set the hostfile for deployments")
        self.add_args(
            [
                {
                    "name": "hostfile_path",
                    "msg": "Path to hostfile",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "hostfile unset", msg="Unset the hostfile (revert to default: localhost)"
        )

        # Resource graph commands
        self.add_menu("rg", msg="Resource graph management")

        self.add_cmd("rg build", msg="Build resource graph from hostfile")
        self.add_args(
            [
                {
                    "name": "no_benchmark",
                    "msg": "Skip performance benchmarking",
                    "type": bool,
                    "default": False,
                },
                {
                    "name": "duration",
                    "msg": "Benchmark duration in seconds",
                    "type": int,
                    "default": 25,
                },
                {
                    "name": "net_only",
                    "msg": "Collect only the net section (interfaces); keep storage",
                    "type": bool,
                    "default": False,
                },
            ]
        )

        self.add_menu("rg net", msg="Resource graph network selection (MPI launch network)")

        self.add_cmd("rg net show", msg="Show the data/control network selection")
        self.add_args(
            [
                {
                    "name": "json",
                    "msg": "Emit the net report as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("rg net set", msg="Override the data and/or control network")
        self.add_args(
            [
                {
                    "name": "data",
                    "msg": "Data network: CIDR, interface name, address, or none",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "control",
                    "msg": "Control network: CIDR, interface name, address, or none",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "reason",
                    "msg": "Why the override is needed (kept as provenance)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "set_by",
                    "msg": "Who set it (default: $USER)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the net report as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg net clear", msg="Drop the override; use the graph selection")
        self.add_args(
            [
                {
                    "name": "json",
                    "msg": "Emit the net report as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("rg show", msg="Show resource graph summary")
        self.add_args([])

        self.add_menu("rg facts", msg="Uncertain site facts: questions, answers, provenance")

        self.add_cmd("rg facts show", msg="Evaluate site facts; list questions and answers")
        self.add_args(
            [
                {
                    "name": "nodes",
                    "msg": "Launch size to evaluate (default: the nodes the net was collected on)",
                    "type": int,
                    "default": None,
                },
                {
                    "name": "flavour",
                    "msg": "MPI flavour: openmpi, mpich, intel or cray (default: unknown)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "mpi_prefix",
                    "msg": "MPI installation prefix to probe for transport support (default: $JARVIS_MPI_PREFIX)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the site-facts report as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg facts answer", msg="Record a person's answer to a site-fact question")
        self.add_args(
            [
                {
                    "name": "issue_id",
                    "msg": "issue_id of the site_fact_uncertain question",
                    "type": str,
                    "pos": True,
                    "default": None,
                },
                {
                    "name": "value",
                    "msg": "accept, or JSON {\"data\": ..., \"control\": ...}",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "reason",
                    "msg": "Why (kept as provenance; required)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "set_by",
                    "msg": "The person confirming (default: $USER)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "proposed_by",
                    "msg": "Who proposed the value (e.g. an agent)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "answers",
                    "msg": "JSON file mapping issue_id to {value, reason}",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the recorded answer as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg facts forget", msg="Forget a recorded site-fact answer")
        self.add_args(
            [
                {
                    "name": "fact",
                    "msg": "Fact to forget, e.g. net.launch",
                    "type": str,
                    "pos": True,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the result as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_menu("rg nodefacts",
                      msg="Per-node facts the person confirmed (clock, health, ...), "
                          "with provenance")

        self.add_cmd("rg nodefacts show", msg="Show the recorded per-node facts")
        self.add_args(
            [
                {
                    "name": "node",
                    "msg": "Only this node (default: every node)",
                    "type": str,
                    "pos": True,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the node-facts report as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg nodefacts set",
                     msg="Record a person-confirmed fact about one node")
        self.add_args(
            [
                {"name": "node", "msg": "The node's host name", "type": str,
                 "pos": True, "default": None},
                {"name": "key", "msg": "Fact name, e.g. cpu.clock_ghz or health",
                 "type": str, "pos": True, "default": None},
                {"name": "value",
                 "msg": "The value as JSON (null is an explicit unknown); else text",
                 "type": str, "pos": True, "default": None},
                {"name": "evidence", "msg": "What shows it, verbatim (required)",
                 "type": str, "default": None},
                {"name": "method", "msg": "How it was measured (required)",
                 "type": str, "default": None},
                {"name": "measured_by", "msg": "Who measured it, e.g. an agent (required)",
                 "type": str, "default": None},
                {"name": "measured_at", "msg": "When it was measured (default: now)",
                 "type": str, "default": None},
                {"name": "recorded_by", "msg": "The person confirming (default: $USER)",
                 "type": str, "default": None},
                {"name": "reason", "msg": "Why it is recorded", "type": str,
                 "default": None},
                {"name": "json", "msg": "Emit the record as JSON", "type": bool,
                 "default": False, "prefix": "+"},
            ]
        )

        self.add_cmd("rg nodefacts clear", msg="Drop one recorded per-node fact")
        self.add_args(
            [
                {"name": "node", "msg": "The node's host name", "type": str,
                 "pos": True, "default": None},
                {"name": "key", "msg": "Fact name", "type": str, "pos": True,
                 "default": None},
                {"name": "recorded_by", "msg": "The person clearing it (default: $USER)",
                 "type": str, "default": None},
                {"name": "reason", "msg": "Why it is dropped", "type": str,
                 "default": None},
                {"name": "json", "msg": "Emit the result as JSON", "type": bool,
                 "default": False, "prefix": "+"},
            ]
        )

        self.add_cmd("rg nodes", msg="List nodes in resource graph")
        self.add_args([])

        self.add_cmd("rg node", msg="Show detailed node information")
        self.add_args(
            [
                {
                    "name": "hostname",
                    "msg": "Hostname to show details for",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("rg filter", msg="Filter storage by device type")
        self.add_args(
            [
                {
                    "name": "dev_type",
                    "msg": "Device type to filter by (ssd, hdd, etc.)",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("rg load", msg="Load resource graph from file")
        self.add_args(
            [
                {
                    "name": "file_path",
                    "msg": "Path to resource graph file",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("rg builtins", msg="List builtin resource graph profiles")
        self.add_args([])

        self.add_cmd("rg load-builtin", msg="Load a builtin resource graph profile")
        self.add_args(
            [
                {
                    "name": "profile",
                    "msg": "Exact builtin resource graph profile name",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "json",
                    "msg": "Emit one bounded machine-readable activation result",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("rg path", msg="Show path to current resource graph file")
        self.add_args([])

        self.add_cmd("rg proposals", msg="List proposed graph sections not yet confirmed")
        self.add_args(
            [
                {
                    "name": "json",
                    "msg": "Emit the proposals as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("rg confirm", msg="Write one proposed section into the resource graph")
        self.add_args(
            [
                {
                    "name": "section",
                    "msg": "Top-level graph section to confirm, e.g. cpu or net",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "source",
                    "msg": "Which proposal to confirm when they disagree "
                           "(collector, sysfs, scheduler_config, rg_build, rg_load, net_set)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the confirm result as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_menu("rg skill", msg="Site skills stored next to the resource graph")

        self.add_cmd("rg skill list", msg="List the site skills")
        self.add_args(
            [
                {
                    "name": "json",
                    "msg": "Emit the skill index as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                }
            ]
        )

        self.add_cmd("rg skill show", msg="Show one site skill")
        self.add_args(
            [
                {
                    "name": "name",
                    "msg": "Skill name ([a-z0-9][a-z0-9_.-]*)",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "json",
                    "msg": "Emit the skill and its metadata as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg skill set", msg="Create or replace a site skill")
        self.add_args(
            [
                {
                    "name": "name",
                    "msg": "Skill name ([a-z0-9][a-z0-9_.-]*)",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "file",
                    "msg": "Markdown file to store (or - for stdin)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "text",
                    "msg": "Markdown text to store",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "description",
                    "msg": "One-line description kept in the index",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "set_by",
                    "msg": "Who set it (default: $USER)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "json",
                    "msg": "Emit the result as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_cmd("rg skill rm", msg="Remove a site skill")
        self.add_args(
            [
                {
                    "name": "name",
                    "msg": "Skill name",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "json",
                    "msg": "Emit the result as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_menu("sched", msg="Site scheduler facts")

        self.add_cmd("sched info", msg="Partitions, limits, MPI and network facts (light reads)")
        self.add_args(
            [
                {
                    "name": "provider",
                    "msg": "Scheduler provider (default: the client on PATH)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "no_mpi",
                    "msg": "Skip the spack find MPI discovery",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "scheduler_only",
                    "msg": "Return only reach, scheduler, account and partition/queue facts (no Spack, modules or graph reads)",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "json",
                    "msg": "Emit jarvis.sched-info.v1 as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        self.add_menu("spack", msg="Spack site preparation")

        self.add_cmd("spack prepare", msg="Prepare the jarvis Spack: upstreams, compilers, externals")
        self.add_args(
            [
                {
                    "name": "root",
                    "msg": "The jarvis Spack root (default: $JARVIS_SPACK_ROOT)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "site_spack",
                    "msg": "Site Spack checkout to chain as an upstream",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "spack_version",
                    "msg": "Spack release to clone (default: the site Spack's version)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "install_tree",
                    "msg": "Site install tree (default: asked from the site Spack)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "module_paths",
                    "msg": "Colon-separated module dirs to search for MPI modules",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "build_tools",
                    "msg": "Comma-separated tools to register as externals, or none",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "compiler",
                    "msg": "Preferred compiler (answers ambiguous_compiler)",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "build_jobs",
                    "msg": "config:build_jobs (default: all CPUs of the build node)",
                    "type": int,
                    "default": None,
                },
                {
                    "name": "answers",
                    "msg": "answers.json keyed by issue_id",
                    "type": str,
                    "default": None,
                },
                {
                    "name": "no_clone",
                    "msg": "Refuse instead of cloning a missing root",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
                {
                    "name": "json",
                    "msg": "Emit jarvis.spack-site-prep.v1 as JSON",
                    "type": bool,
                    "default": False,
                    "prefix": "+",
                },
            ]
        )

        # Build commands
        self.add_menu("build", msg="Build environment profiles and configurations")

        self.add_cmd("build profile", msg="Build environment profile")
        self.add_args(
            [
                {
                    "name": "m",
                    "msg": "Output method (dotenv, cmake, clion, vscode)",
                    "type": str,
                    "default": "dotenv",
                },
                {
                    "name": "path",
                    "msg": "Output file path (prints to console if not specified)",
                    "type": str,
                    "required": False,
                },
            ]
        )

        # Module management commands
        self.add_menu("mod", msg="Module management commands")

        self.add_cmd("mod create", msg="Create a new module")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod cd", msg="Set current module")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "mod prepend",
            msg="Prepend environment variables to module",
            keep_remainder=True,
        )
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd(
            "mod setenv", msg="Set environment variables in module", keep_remainder=True
        )
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod destroy", msg="Destroy a module")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod clear", msg="Clear module directory except src/")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod src", msg="Show module source directory")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod root", msg="Show module root directory")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod tcl", msg="Show module TCL file path")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod yaml", msg="Show module YAML file path")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod dir", msg="Show modules directory")
        self.add_args([])

        self.add_cmd("mod list", msg="List all modules")
        self.add_args([])

        self.add_cmd(
            "mod profile", msg="Build environment profile", keep_remainder=True
        )
        self.add_args([])

        self.add_cmd(
            "mod import", msg="Import module from command", keep_remainder=True
        )
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name",
                    "type": str,
                    "required": True,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod update", msg="Update module using stored command")
        self.add_args(
            [
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                }
            ]
        )

        self.add_cmd("mod build profile", msg="Build environment profile")
        self.add_args(
            [
                {
                    "name": "m",
                    "msg": "Output method (dotenv, cmake, clion, vscode)",
                    "type": str,
                    "default": "dotenv",
                    "aliases": ["method"],
                },
                {
                    "name": "path",
                    "msg": "Output file path (optional)",
                    "type": str,
                    "required": False,
                },
            ]
        )

        # Module dependency commands
        self.add_menu("mod dep", msg="Module dependency management")

        self.add_cmd("mod dep add", msg="Add a module dependency")
        self.add_args(
            [
                {
                    "name": "dep_name",
                    "msg": "Dependency module name",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                },
            ]
        )

        self.add_cmd("mod dep remove", msg="Remove a module dependency")
        self.add_args(
            [
                {
                    "name": "dep_name",
                    "msg": "Dependency module name",
                    "type": str,
                    "required": True,
                    "pos": True,
                },
                {
                    "name": "mod_name",
                    "msg": "Module name (optional, uses current)",
                    "type": str,
                    "required": False,
                    "pos": True,
                },
            ]
        )

    def _ensure_config_loaded(self):
        """Ensure Jarvis is loaded (doesn't require full initialization)"""
        if self.jarvis_config is None:
            self.jarvis_config = Jarvis.get_instance()

        # Initialize managers that don't require full Jarvis initialization
        if self.repo_manager is None:
            self.repo_manager = RepositoryManager(self.jarvis_config)

    def _ensure_jarvis_root(self) -> Jarvis:
        """Verify Jarvis is initialized without constructing managers or loading current_pipeline."""
        if self.jarvis_config is None:
            self.jarvis_config = Jarvis.get_instance()

        jarvis_config = self.jarvis_config
        if not jarvis_config.is_initialized():
            if self.kwargs.get("json") or "+json" in sys.argv[1:]:
                from jarvis_cd.core.issues import JarvisIssueError

                raise JarvisIssueError([self._not_initialized_issue()])
            print("Error: Jarvis not initialized. Run 'jarvis init' first.")
            sys.exit(1)

        if self.jarvis is None:
            self.jarvis = jarvis_config
        return jarvis_config

    def _ensure_initialized(self):
        """Ensure Jarvis is initialized before running commands"""
        jarvis_config = self._ensure_jarvis_root()

        # Initialize managers
        if self.repo_manager is None:
            self.repo_manager = RepositoryManager(jarvis_config)
        if self.env_manager is None:
            self.env_manager = EnvironmentManager(jarvis_config)
        if self.rg_manager is None:
            self.rg_manager = ResourceGraphManager()
        if self.pipeline_index_manager is None:
            self.pipeline_index_manager = PipelineIndexManager(jarvis_config)
        if self.module_manager is None:
            from jarvis_cd.core.module_manager import ModuleManager

            self.module_manager = ModuleManager(jarvis_config)

        # Load current pipeline if one exists
        current_pipeline_name = jarvis_config.get_current_pipeline()
        if current_pipeline_name:
            try:
                self.current_pipeline = Pipeline(current_pipeline_name)
            except Exception:
                # Pipeline may not exist or be corrupted, continue without it
                self.current_pipeline = None

    def _not_initialized_issue(self) -> Dict[str, Any]:
        """The typed ``jarvis_not_initialized`` issue for this JARVIS_ROOT."""
        from jarvis_cd.core.issues import make_jarvis_issue

        root = getattr(self.jarvis_config, "jarvis_root", None)
        return make_jarvis_issue(
            kind="jarvis_not_initialized",
            subject="jarvis root",
            message=f"JARVIS_ROOT {root} is not initialized",
            identity={"jarvis_root": str(root) if root is not None else None},
            details={"jarvis_root": str(root) if root is not None else None,
                     "config_file": str(getattr(self.jarvis_config, "config_file", ""))},
            field="JARVIS_ROOT",
            remedy="run `jarvis init` once on this root",
        )

    def _ensure_site_context(self, *, needs_graph: bool) -> None:
        """Prepare site-level commands that do not need an initialized root.

        ``sched info``, ``rg skill``, ``rg net`` and ``spack prepare`` read or
        write site records (the site graph named by JARVIS_RESOURCE_GRAPH, the
        jarvis Spack), so they run on a fresh root. A command that needs the
        graph and has no site graph refuses with ``jarvis_not_initialized``.
        """
        if self.jarvis_config is None:
            self.jarvis_config = Jarvis.get_instance()
        if self.jarvis_config.is_initialized():
            self._ensure_initialized()
            return
        if needs_graph and not getattr(self.jarvis_config, "resource_graph_is_site", False):
            from jarvis_cd.core.issues import JarvisIssueError

            raise JarvisIssueError([self._not_initialized_issue()])
        self.jarvis = self.jarvis_config
        if self.rg_manager is None:
            self.rg_manager = ResourceGraphManager()

    def main_menu(self):
        """Handle main menu / help"""
        if self.kwargs.get("help", False) or not self.remainder:
            self._show_help()
        else:
            print(f"Unknown arguments: {' '.join(self.remainder)}")
            self._show_help()

    def _show_help(self):
        """Show help information"""
        print("Jarvis-CD: Unified platform for deploying applications and benchmarks")
        print()
        self.print_general_help()

    # Command handlers
    def init(self):
        """Initialize Jarvis configuration"""
        config_dir = os.path.expanduser(self.kwargs["config_dir"])
        private_dir = os.path.expanduser(self.kwargs["private_dir"])
        shared_dir = os.path.expanduser(self.kwargs["shared_dir"])
        force = self.kwargs.get("force", False)
        no_builtin = self.kwargs.get("no_builtin")

        jarvis = Jarvis.get_instance()
        jarvis.initialize(
            config_dir, private_dir, shared_dir, force=force, no_builtin=no_builtin
        )

        # Save jarvis instance to self so subsequent commands use the same instance
        self.jarvis_config = jarvis
        self.jarvis = jarvis

        print("Jarvis initialized successfully!")
        print(f"Config dir: {config_dir}")
        print(f"Private dir: {private_dir}")
        print(f"Shared dir: {shared_dir}")

    def ppl_create(self):
        """Create a new pipeline"""
        self._ensure_initialized()
        pipeline_name = self.kwargs["pipeline_name"]

        # Create new pipeline
        pipeline = Pipeline()
        pipeline.create(pipeline_name)
        self.current_pipeline = pipeline

    def ppl_append(self):
        """Append package to current pipeline"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]
        package_alias = self.kwargs.get("package_alias")

        if not self.current_pipeline:
            # Try to load current pipeline
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError(
                    "No current pipeline. Create one with 'jarvis ppl create <name>'"
                )

        # Pass remainder as config_args if any were provided
        config_args = self.remainder if self.remainder else None
        self.current_pipeline.append(package_spec, package_alias, config_args)

    @staticmethod
    def _emit_execution_handle(
        handle: ExecutionHandle,
        *,
        json_output: bool,
    ) -> None:
        """Print one execution handle for an operator or machine client."""
        if json_output:
            print(json.dumps(handle.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        scheduler_identity = ""
        if handle.scheduler_provider is not None:
            scheduler_identity = f"; scheduler={handle.scheduler_provider}"
            if handle.scheduler_native_id is not None:
                scheduler_identity += f":{handle.scheduler_native_id}"
        print(
            f"JARVIS execution {handle.execution_id} "
            f"({handle.mode}{scheduler_identity})"
        )

    def _require_current_pipeline(self) -> Pipeline:
        """Load and return the current pipeline or raise a clear error."""
        if self.current_pipeline is not None:
            return self.current_pipeline
        current_name = self.jarvis_config.get_current_pipeline()
        if not current_name:
            raise ValueError("No current pipeline")
        self.current_pipeline = Pipeline(current_name)
        return self.current_pipeline

    def ppl_run(self) -> None:
        """Run pipeline (auto-detects regular pipeline vs pipeline test)"""
        self._ensure_initialized()
        load_type = self.kwargs.get("load_type", "current")
        pipeline_file = self.kwargs.get("pipeline_file")
        execution_id = self.kwargs.get("execution_id")
        json_output = bool(self.kwargs.get("json", False))
        wait = not bool(self.kwargs.get("no_wait", False))

        if load_type == "yaml":
            if not pipeline_file:
                raise ValueError("Pipeline file is required when load_type is 'yaml'")
            is_test, obj = load_yaml_auto(pipeline_file)
            if is_test:
                obj.run()
                return
            handle = obj.run(execution_id=execution_id, wait=wait)
            self._emit_execution_handle(handle, json_output=json_output)
        else:
            # Check if we have a loaded pipeline test
            if hasattr(self, "_current_test") and self._current_test is not None:
                # Run the loaded pipeline test
                self._current_test.run()
                self._current_test = None
                return

            pipeline = self._require_current_pipeline()
            handle = pipeline.run(execution_id=execution_id, wait=wait)
            self._emit_execution_handle(handle, json_output=json_output)

    def ppl_submit(self) -> None:
        """Generate (and optionally submit) a scheduler job script.

        Resolves a target Pipeline / PipelineTest in this order:

        1. ``pipeline_file`` arg, auto-detected as a test or pipeline
        2. the currently-loaded test (set by a prior ``ppl load``)
        3. the current pipeline
        """
        self._ensure_initialized()
        pipeline_file = self.kwargs.get("pipeline_file")
        submit = not self.kwargs.get("no_submit", False)
        wait = bool(self.kwargs.get("wait", False))
        execution_id = self.kwargs.get("execution_id")
        json_output = bool(self.kwargs.get("json", False))
        plan_sha256 = self.kwargs.get("plan_sha256") or None
        if self.kwargs.get("plan", False):
            self._ppl_submit_plan(pipeline_file, execution_id, json_output)
            return

        if pipeline_file:
            from jarvis_cd.core.spack_install import (
                REPORT_SCHEMA,
                BuildOutsideAllocation,
                InstallDecisionNeeded,
            )

            try:
                # +json keeps stdout for the one document; load logs go to stderr
                with redirect_stdout(sys.stderr) if json_output else nullcontext():
                    is_test, obj = load_yaml_auto(pipeline_file)
            except InstallDecisionNeeded as needed:
                # The load's install phase stopped before submitting: emit the
                # same jarvis.install report `ppl install +check +json` gives.
                if json_output:
                    report = dict(needed.report or {})
                    report.setdefault("issues_path", str(needed.issues_path))
                    report.setdefault("issues", needed.issues)
                    report["exit_code"] = needed.exit_code
                    report["submitted"] = False
                    self._emit_install_report(report, json_output=True)
                raise
            except BuildOutsideAllocation as refused:
                if json_output:
                    self._emit_install_report({
                        "schema_version": REPORT_SCHEMA, "mode": "install",
                        "satisfied": False, "submitted": False,
                        "refused": refused.to_dict(), "exit_code": refused.exit_code,
                    }, json_output=True)
                raise
            if is_test:
                if plan_sha256:
                    raise ValueError("--plan_sha256 applies to a pipeline, not a test")
                obj.submit(submit=submit)
                return
            with redirect_stdout(sys.stderr) if json_output else nullcontext():
                handle = obj.submit(
                    submit=submit,
                    wait=wait,
                    execution_id=execution_id,
                    expect_plan_sha256=plan_sha256,
                )
            self._emit_execution_handle(handle, json_output=json_output)
            return

        if getattr(self, "_current_test", None) is not None:
            if plan_sha256:
                raise ValueError("--plan_sha256 applies to a pipeline, not a test")
            self._current_test.submit(submit=submit)
            return

        try:
            pipeline = self._require_current_pipeline()
        except ValueError as exc:
            raise ValueError(
                "No pipeline to submit. Pass a YAML path or load a pipeline first."
            ) from exc
        with redirect_stdout(sys.stderr) if json_output else nullcontext():
            handle = pipeline.submit(
                submit=submit,
                wait=wait,
                execution_id=execution_id,
                expect_plan_sha256=plan_sha256,
            )
        self._emit_execution_handle(handle, json_output=json_output)

    def _ppl_submit_plan(self, pipeline_file, execution_id, json_output: bool) -> None:
        """``ppl submit +plan``: one jarvis.submit-plan.v1 document, no submit.

        The load runs under :func:`installer.plan_only` (no Spack, even where a
        login_limited check would run at submit). An install decision the load
        raises is folded into the plan (``issues``, ``exit_code``); the command
        then exits with the code the submit would (0, 3, 4 or 5).
        """
        from jarvis_cd.core.installer import plan_only
        from jarvis_cd.core.spack_install import (
            BuildOutsideAllocation,
            InstallDecisionNeeded,
        )

        outcome = None
        pipeline = None
        with redirect_stdout(sys.stderr), plan_only():
            if pipeline_file:
                try:
                    is_test, pipeline = load_yaml_auto(pipeline_file)
                except InstallDecisionNeeded as needed:
                    outcome = {"exit_code": needed.exit_code, "issues": needed.issues,
                               "report": dict(needed.report or {})}
                except BuildOutsideAllocation as refused:
                    outcome = {"exit_code": refused.exit_code, "issues": [],
                               "refused": refused.to_dict()}
                else:
                    if is_test:
                        raise ValueError("+plan applies to a pipeline, not a pipeline test")
                if pipeline is None:
                    # The load saved the pipeline and made it current before
                    # raising; reopen it (no install phase on a named open).
                    pipeline = Pipeline(self.jarvis_config.get_current_pipeline())
            else:
                pipeline = self._require_current_pipeline()
            document = pipeline.plan_submission(
                execution_id, install_outcome=outcome, pipeline_file=pipeline_file)
        self._print_submit_plan(document, json_output)

    def _print_submit_plan(self, document: dict, json_output: bool) -> None:
        """Print a jarvis.submit-plan.v1 document and exit with its exit_code."""
        if json_output:
            print(json.dumps(document, separators=(",", ":"), sort_keys=True, default=str))
        else:
            print(f"Plan {document['plan_sha256']} for {document['pipeline_id']} "
                  f"(execution {document['execution_id']}): {document['scheduler']} "
                  f"{document['nodes']} node(s), "
                  f"partition {document['partition'] or 'the site default'}, "
                  f"time {document['time'] or 'the site default'}")
            if document.get("exclude_nodes"):
                print("  leaves out: " + ", ".join(document["exclude_nodes"])
                     + " (the run asked)")
            for component in document["components"]:
                print(f"  {component['id']} ({component['package']}): "
                      f"{component['nodes']} node(s), ranks {component['ranks']}, "
                      f"{component.get('role')}/{component.get('starts')}")
            for edge in document["couplings"]:
                print(f"  {edge['from']} -> {edge['to']} [{edge['kind']}] {edge['label']}")
            print(f"  script {document['script']['path']} sha256 "
                  f"{document['script']['sha256']}")
            estimate = (document.get("install_job") or {}).get("time_estimate") or {}
            if estimate.get("formula") or estimate.get("why"):
                print(f"  install time: {estimate.get('formula') or estimate.get('why')}")
            if estimate.get("note"):
                print(f"  {estimate['note']}")
            if estimate.get("already_built"):
                print(f"  already built by earlier attempts: "
                      f"{len(estimate['already_built'])} Spack node(s)")
            for issue in document["issues"]:
                print(f"  issue {issue.get('kind')}: {issue.get('message')}")
            print("  submit with: " + " ".join(document["submit_with"]))
        if document["exit_code"]:
            sys.exit(int(document["exit_code"]))

    def execution_get(self) -> None:
        """Print one durable record for a named or current pipeline."""
        self._ensure_initialized()
        pipeline_id = self.kwargs.get("pipeline_id")
        pipeline = (
            Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()
        )
        record = pipeline.get_execution(self.kwargs["execution_id"])
        if self.kwargs.get("json", False):
            print(json.dumps(record.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        scheduler_identity = ""
        if record.scheduler_provider is not None:
            scheduler_identity = f" {record.scheduler_provider}"
            if record.scheduler_native_id is not None:
                scheduler_identity += f":{record.scheduler_native_id}"
        print(
            f"{record.execution_id}: {record.state} ({record.mode}{scheduler_identity})"
        )

    def _emit_execution_record(self, record, *, json_output: bool) -> None:
        if json_output:
            print(json.dumps(record.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        scheduler_identity = ""
        if record.scheduler_provider is not None:
            scheduler_identity = f" {record.scheduler_provider}"
            if record.scheduler_native_id is not None:
                scheduler_identity += f":{record.scheduler_native_id}"
        print(
            f"{record.execution_id}: {record.state} ({record.mode}{scheduler_identity})"
        )

    def _execution_pipeline(self) -> Pipeline:
        pipeline_id = self.kwargs.get("pipeline_id")
        return Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()

    def execution_cancel(self) -> None:
        """Cancel one scheduler execution; idempotent once terminal."""
        self._ensure_initialized()
        record = self._execution_pipeline().cancel_execution(self.kwargs["execution_id"])
        self._emit_execution_record(record, json_output=bool(self.kwargs.get("json")))

    def execution_stop(self) -> None:
        """Ask a scheduler execution's batch shell to stop the pipeline."""
        self._ensure_initialized()
        wait_seconds = (
            int(self.kwargs.get("timeout") or 120) if self.kwargs.get("wait") else None
        )
        record = self._execution_pipeline().stop_execution(
            self.kwargs["execution_id"], wait_seconds=wait_seconds
        )
        self._emit_execution_record(record, json_output=bool(self.kwargs.get("json")))

    def execution_move(self) -> None:
        """Move a pending scheduler execution to another queue."""
        from jarvis_cd.core.issues import JarvisIssueError

        self._ensure_initialized()
        json_output = bool(self.kwargs.get("json"))
        try:
            record = self._execution_pipeline().move_execution(
                self.kwargs["execution_id"], self.kwargs["queue"]
            )
        except JarvisIssueError as refused:
            if json_output:
                print(json.dumps(refused.to_dict(), separators=(",", ":"), sort_keys=True))
                refused.already_reported = True
            raise
        self._emit_execution_record(record, json_output=json_output)

    def _load_pipeline_yaml(self, pipeline_file: str, install_on_load: str) -> Pipeline:
        """Load a pipeline YAML with an explicit install-phase policy."""
        if not pipeline_file:
            raise ValueError("Pipeline file is required when load_type is 'yaml'")
        pipeline = Pipeline()
        pipeline._install_on_load = install_on_load
        pipeline.load("yaml", pipeline_file)
        return pipeline

    def ppl_check(self) -> None:
        """Validate the pipeline's coupling and configuration rules."""
        from jarvis_cd.core.issues import JarvisIssueError
        from jarvis_cd.core.pipeline_check import check_pipeline

        json_output = bool(self.kwargs.get("json"))
        with redirect_stdout(sys.stderr if json_output else sys.stdout):
            self._ensure_initialized()
            if self.kwargs.get("load_type", "current") == "yaml":
                pipeline = self._load_pipeline_yaml(
                    self.kwargs.get("pipeline_file"), install_on_load="skip"
                )
            else:
                pipeline = self._require_current_pipeline()
            document = check_pipeline(pipeline)
        if json_output:
            print(json.dumps(document, separators=(",", ":"), sort_keys=True, default=str))
        else:
            print(f"Pipeline {document['pipeline_id']}: "
                  f"{'ok' if document['ok'] else 'refused'} "
                  f"(allocation {document['allocation']['nodes']} nodes, "
                  f"{document['allocation']['source']})")
            for step in document["steps"]:
                nodes = step.get("nodes")
                where = f"nodes {nodes['first']}:{nodes['end']}" if nodes else "nodes ?"
                ports = ",".join(str(p["port"]) for p in step.get("ports") or [])
                print(f"  [{step['index']}] {step['pkg_id']} {step.get('role')} "
                      f"{step.get('starts')} {where}" + (f" ports {ports}" if ports else ""))
            for level, issues in (("ERROR", document["errors"]),
                                  ("ASK", document.get("questions") or []),
                                  ("WARN", document["warnings"])):
                for issue in issues:
                    print(f"  {level} {issue['kind']} {issue.get('field', '')}: "
                          f"{issue['message']}")
        if document["errors"]:
            error = JarvisIssueError(document["errors"])
            error.already_reported = True
            raise error
        if document.get("questions"):
            from jarvis_cd.core.site_facts import EXIT_SITE_FACT

            error = JarvisIssueError(document["questions"], exit_code=EXIT_SITE_FACT)
            error.already_reported = True
            raise error

    def ppl_install(self) -> None:
        """Check or install packages; ``+submit`` runs it as a 1-node job."""
        from jarvis_cd.core.installer import install_context_for
        from jarvis_cd.core.spack_install import (
            REPORT_SCHEMA,
            BuildOutsideAllocation,
            InstallDecisionNeeded,
            InstallFailed,
        )

        json_output = bool(self.kwargs.get("json"))
        # +json keeps stdout for the one document; logs and Spack go to stderr
        with redirect_stdout(sys.stderr) if json_output else nullcontext():
            self._ensure_initialized()
            if self.kwargs.get("load_type", "current") == "yaml":
                pipeline = self._load_pipeline_yaml(
                    self.kwargs.get("pipeline_file"), install_on_load="skip"
                )
            else:
                pipeline = self._require_current_pipeline()
        check = bool(self.kwargs.get("check"))
        answers = self.kwargs.get("answers")
        forgotten = None
        forget = self.kwargs.get("forget")
        if forget:
            from jarvis_cd.core.spack_install import forget_decisions

            decisions_path = install_context_for(pipeline, "check").decisions_path
            forgotten = forget_decisions(decisions_path, [forget])
            from jarvis_cd.core.site_copies import forget_choices

            reset = forget_choices(pipeline, forgotten["forgotten"])
            if reset:
                # a saved site-copy choice would keep loading the old copy
                forgotten["site_copy_reset"] = reset
                pipeline.save()
            if not (check or self.kwargs.get("submit")):
                forgotten["pipeline_id"] = pipeline.name
                forgotten["exit_code"] = 0
                if json_output:
                    print(json.dumps(forgotten, separators=(",", ":"), sort_keys=True,
                                     default=str))
                else:
                    for entry in forgotten["forgotten"]:
                        print(f"Forgot {entry.get('scope')} "
                              f"{entry.get('subject') or entry.get('package')}: "
                              f"{entry.get('constraint')} ({entry.get('issue_id')})")
                    print(f"  decisions: {forgotten['decisions_path']}")
                    for entry in forgotten.get("graph_forgotten") or []:
                        print(f"  also dropped {entry.get('phase')} from the resource "
                              f"graph {entry.get('graph')}")
                return
            print(f"Forgot {len(forgotten['forgotten'])} decision(s) in "
                  f"{forgotten['decisions_path']}", file=sys.stderr)

        def emit(report: dict) -> None:
            if forgotten is not None:
                report["forgotten"] = forgotten["forgotten"]
            self._emit_install_report(report, json_output=json_output)

        if self.kwargs.get("submit"):
            if self.kwargs.get("plan"):
                from jarvis_cd.core.installer import plan_only

                with redirect_stdout(sys.stderr), plan_only():
                    document = pipeline.plan_submission(
                        self.kwargs.get("execution_id"), action="install",
                        install_check=check, install_answers=answers)
                self._print_submit_plan(document, json_output)
                return
            # +json keeps stdout for the one handle document
            with redirect_stdout(sys.stderr) if json_output else nullcontext():
                handle = pipeline.submit(
                    submit=True,
                    execution_id=self.kwargs.get("execution_id"),
                    action="install",
                    install_check=check,
                    install_answers=answers,
                    expect_plan_sha256=self.kwargs.get("plan_sha256") or None,
                )
            self._emit_execution_handle(handle, json_output=json_output)
            return
        try:
            with redirect_stdout(sys.stderr) if json_output else nullcontext():
                report = pipeline.install(
                    check=check,
                    answers_path=answers,
                    allow_local=bool(self.kwargs.get("allow_local")),
                )
            exit_code = 0
        except BuildOutsideAllocation as refused:
            context = install_context_for(pipeline, "install")
            report = {
                "schema_version": REPORT_SCHEMA,
                "pipeline_id": pipeline.name,
                "mode": "install",
                "satisfied": False,
                "refused": refused.to_dict(),
                "log": str(context.log_path),
                "record_path": str(context.record_path),
                "exit_code": refused.exit_code,
            }
            emit(report)
            raise
        except InstallDecisionNeeded as needed:
            report = dict(needed.report or {})
            report.setdefault("issues_path", str(needed.issues_path))
            report.setdefault("issues", needed.issues)
            exit_code = needed.exit_code
            report["exit_code"] = exit_code
            emit(report)
            raise
        except InstallFailed as failed:
            report = failed.to_dict()
            report.setdefault("record_path", str(install_context_for(
                pipeline, "install").record_path))
            emit(report)
            failed.already_reported = True
            raise
        report["exit_code"] = exit_code
        emit(report)

    @staticmethod
    def _emit_install_report(report: dict, *, json_output: bool) -> None:
        if json_output:
            print(json.dumps(report, separators=(",", ":"), sort_keys=True, default=str))
            return
        state = "satisfied" if report.get("satisfied") else "not satisfied"
        print(f"Install ({report.get('mode')}): {state}")
        for method, result in (report.get("installers") or {}).items():
            print(f"  {method}: {result.get('status')}")
            for name, entry in (result.get("packages") or {}).items():
                if isinstance(entry, dict):
                    print(f"    {name}: {entry.get('status')}")
        for issue in report.get("issues") or []:
            print(f"  ISSUE {issue.get('kind')} {issue.get('issue_id')}: "
                  f"{issue.get('question')}")
        if report.get("refused"):
            print(f"  REFUSED: {report['refused'].get('message')}")
        if report.get("log"):
            print(f"  log: {report['log']}")

    def execution_list(self) -> None:
        """Print all durable records for a named or current pipeline."""
        self._ensure_initialized()
        pipeline_id = self.kwargs.get("pipeline_id")
        pipeline = (
            Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()
        )
        records = pipeline.list_executions()
        if self.kwargs.get("json", False):
            print(
                json.dumps(
                    {
                        "schema_version": "jarvis.execution.list.v1",
                        "pipeline_id": pipeline.name,
                        "executions": [record.to_dict() for record in records],
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                )
            )
            return
        if not records:
            print("No executions recorded")
            return
        for record in records:
            print(f"{record.execution_id}: {record.state} ({record.mode})")

    def execution_progress(self) -> None:
        """Print validated package progress for a named or current pipeline."""
        self._ensure_initialized()
        pipeline_id = self.kwargs.get("pipeline_id")
        pipeline = (
            Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()
        )
        snapshot = pipeline.get_execution_progress(self.kwargs["execution_id"])
        if self.kwargs.get("json", False):
            print(json.dumps(snapshot.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        print(
            f"{snapshot.execution_id}: {snapshot.execution_state} "
            f"({len(snapshot.packages)} packages)"
        )
        for package in snapshot.packages:
            if package.latest is None:
                print(f"  {package.package_id}: no progress events")
                continue
            latest = package.latest
            amount = latest.state.value
            if latest.current is not None:
                amount = str(latest.current)
                if latest.total is not None:
                    amount += f"/{latest.total}"
                if latest.unit:
                    amount += f" {latest.unit}"
            print(f"  {package.package_id}: {amount}")

    def execution_artifacts(self) -> None:
        """Print generated artifacts for a named or current pipeline."""
        self._ensure_initialized()
        pipeline_id = self.kwargs.get("pipeline_id")
        pipeline = (
            Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()
        )
        snapshot = pipeline.get_execution_artifacts(self.kwargs["execution_id"])
        if self.kwargs.get("json", False):
            print(json.dumps(snapshot.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        print(
            f"{snapshot.execution_id}: {snapshot.execution_state} "
            f"({len(snapshot.artifacts)} artifacts)"
        )
        for artifact in snapshot.artifacts:
            print(
                f"  {artifact.package_id}/{artifact.logical_name}: "
                f"{artifact.state.value} {artifact.kind} ({artifact.artifact_id})"
            )

    def execution_service_runtimes(self) -> None:
        """Print current services for a named or current pipeline execution."""
        self._ensure_initialized()
        pipeline_id = self.kwargs.get("pipeline_id")
        pipeline = (
            Pipeline(pipeline_id) if pipeline_id else self._require_current_pipeline()
        )
        snapshot = pipeline.get_execution_service_runtimes(self.kwargs["execution_id"])
        if self.kwargs.get("json", False):
            print(json.dumps(snapshot.to_dict(), separators=(",", ":"), sort_keys=True))
            return
        print(
            f"{snapshot.execution_id}: {snapshot.execution_state} "
            f"({len(snapshot.service_runtimes)} services)"
        )
        for runtime in snapshot.service_runtimes:
            print(
                f"  {runtime.package_id}/{runtime.service_instance_id}: "
                f"{runtime.lifecycle.value} {runtime.base_url}"
            )
        for endpoint in snapshot.service_endpoints:
            if endpoint.get("source") != "progress_ready":
                continue
            print(
                f"  {endpoint['package_id']}/{endpoint['name']}: ready "
                f"{endpoint['protocol']} {endpoint['host']}:{endpoint['port']} "
                f"(bind {endpoint['bind_host'] or '*'}, at {endpoint['ready_at']})"
            )

    def execution_resolve_service_runtime_authority(self) -> None:
        """Emit one exact private authority for an internal trusted connector."""
        self._ensure_initialized()
        if self.kwargs.get("json") is not True:
            raise ValueError(
                "service runtime authority resolution requires explicit +json"
            )
        pipeline = Pipeline(self.kwargs["pipeline_id"])
        resolved = pipeline.resolve_execution_service_runtime_authority(
            self.kwargs["execution_id"],
            package_id=self.kwargs["package_id"],
            service_instance_id=self.kwargs["service_instance_id"],
            revision=self.kwargs["revision"],
            token_sha256=self.kwargs["token_sha256"],
        )
        print(json.dumps(resolved.to_dict(), separators=(",", ":"), sort_keys=True))

    def ppl_start(self):
        """Start current pipeline"""
        self._ensure_initialized()
        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline to start")

        self.current_pipeline.start()

    def ppl_stop(self):
        """Stop current pipeline, or a pipeline YAML without reinstalling or saving"""
        jarvis_config = self._ensure_jarvis_root()
        if self.kwargs.get("load_type", "current") == "yaml":
            pipeline_file = self.kwargs.get("pipeline_file")
            if not pipeline_file:
                raise ValueError("Pipeline file is required when load_type is 'yaml'")
            Pipeline().load_for_stop("yaml", pipeline_file).stop()
            return
        if not self.current_pipeline:
            current_name = jarvis_config.get_current_pipeline()
            if current_name:
                pipeline = Pipeline()
                pipeline.name = current_name
                pipeline.load_for_stop()
                self.current_pipeline = pipeline
            else:
                raise ValueError("No current pipeline to stop")

        self.current_pipeline.stop()

    def ppl_kill(self):
        """Kill current pipeline"""
        self._ensure_initialized()
        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline to kill")

        self.current_pipeline.kill()

    def ppl_clean(self):
        """Clean current pipeline"""
        self._ensure_initialized()
        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline to clean")

        self.current_pipeline.clean()

    def ppl_rerun(self):
        """Destroy pipeline output directory and re-run the pipeline"""
        import shutil

        self._ensure_initialized()
        load_type = self.kwargs.get("load_type", "current")
        pipeline_file = self.kwargs.get("pipeline_file")

        if load_type == "yaml":
            if not pipeline_file:
                raise ValueError("Pipeline file is required when load_type is 'yaml'")
            # Load the YAML to get the pipeline, clean it, then run
            is_test, obj = load_yaml_auto(pipeline_file)
            if is_test:
                # For a test, delete its output directory
                if obj.output and os.path.exists(obj.output):
                    print(f"Destroying test output directory: {obj.output}")
                    shutil.rmtree(obj.output)
                obj.run()
            else:
                # For a regular pipeline, clean then run
                obj.clean()
                obj.build_container_if_needed()
                obj.configure_all_packages()
                obj.run()
        else:
            # Clean current pipeline, then run
            if not self.current_pipeline:
                current_name = self.jarvis_config.get_current_pipeline()
                if current_name:
                    self.current_pipeline = Pipeline(current_name)
                else:
                    raise ValueError("No current pipeline to rerun")

            self.current_pipeline.clean()
            self.current_pipeline.run()

    def ppl_retest(self):
        """Destroy test output directory and re-run all pipeline tests"""
        import shutil

        self._ensure_initialized()
        load_type = self.kwargs.get("load_type", "current")
        pipeline_file = self.kwargs.get("pipeline_file")

        if load_type == "yaml":
            if not pipeline_file:
                raise ValueError("Pipeline file is required when load_type is 'yaml'")
            # Load the YAML - expect a pipeline test
            is_test, obj = load_yaml_auto(pipeline_file)
            if not is_test:
                raise ValueError(
                    f"'{pipeline_file}' is a regular pipeline, not a pipeline test. "
                    "Use 'ppl rerun' instead."
                )
            # Delete the output directory if it exists
            if obj.output and os.path.exists(obj.output):
                print(f"Destroying test output directory: {obj.output}")
                shutil.rmtree(obj.output)
            obj.run()
        else:
            # Use the currently loaded pipeline test
            if hasattr(self, "_current_test") and self._current_test is not None:
                if self._current_test.output and os.path.exists(
                    self._current_test.output
                ):
                    print(
                        f"Destroying test output directory: {self._current_test.output}"
                    )
                    shutil.rmtree(self._current_test.output)
                self._current_test.run()
                self._current_test = None
            else:
                raise ValueError(
                    "No pipeline test loaded. Load a test with 'ppl load yaml <file>' "
                    "or specify a file with 'ppl retest yaml <file>'"
                )

    def ppl_status(self):
        """Show pipeline status"""
        self._ensure_initialized()
        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                print("No current pipeline")
                return

        status = self.current_pipeline.status()
        print(status)

    def ppl_load(self):
        """Load pipeline from file (auto-detects regular pipeline vs pipeline test)"""
        self._ensure_initialized()
        load_type = self.kwargs["load_type"]
        pipeline_file = self.kwargs["pipeline_file"]

        if load_type == "yaml":
            # Auto-detect pipeline type
            is_test, obj = load_yaml_auto(pipeline_file)

            if is_test:
                # Pipeline test (or suite of tests) - store for later run
                self._current_test = obj
                self.current_pipeline = None
                if hasattr(obj, "experiments"):
                    print(f"Loaded pipeline test suite: {obj.name}")
                    print(f"  Experiments: {len(obj.experiments)}")
                    print(f"  Total runs: {obj.total_runs}")
                else:
                    print(f"Loaded pipeline test: {obj.name}")
                    print(f"  Total combinations: {len(obj.combinations)}")
                    print(f"  Repeat count: {obj.repeat}")
                    print(f"  Total runs: {len(obj.combinations) * obj.repeat}")
                print("Run with 'jarvis ppl run' to execute the test")
            else:
                # Regular pipeline
                obj.configure_all_packages()
                self.current_pipeline = obj
                self._current_test = None
        else:
            # Non-YAML load type - use traditional method
            pipeline = Pipeline()
            pipeline.load(load_type, pipeline_file)
            pipeline.configure_all_packages()
            self.current_pipeline = pipeline
            self._current_test = None

    def ppl_update(self):
        """Update pipeline from last loaded file"""
        self._ensure_initialized()

        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline to update")

        self.current_pipeline.update()

    def ppl_conf(self):
        """Configure pipeline parameters"""
        self._ensure_initialized()

        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline to configure")

        # Check if any parameters were provided
        params_provided = False
        needs_rebuild = False

        # Update hostfile
        if self.kwargs.get("hostfile") is not None:
            from jarvis_cd.util.hostfile import Hostfile

            hostfile_path = self.kwargs["hostfile"]
            self.current_pipeline.hostfile = Hostfile(path=hostfile_path)
            print(f"Set pipeline hostfile: {hostfile_path}")
            params_provided = True
            needs_rebuild = True

        # Update container_image
        if self.kwargs.get("container_image") is not None:
            self.current_pipeline.container_image = self.kwargs["container_image"]
            print(f"Set container_image: {self.kwargs['container_image']}")
            params_provided = True
            needs_rebuild = False  # Using pre-built image, no rebuild needed

        # Update container_engine
        if self.kwargs.get("container_engine") is not None:
            self.current_pipeline.container_engine = self.kwargs["container_engine"]
            print(f"Set container_engine: {self.kwargs['container_engine']}")
            params_provided = True

        # Update container_base
        if self.kwargs.get("container_base") is not None:
            self.current_pipeline.container_base = self.kwargs["container_base"]
            print(f"Set container_base: {self.kwargs['container_base']}")
            params_provided = True
            needs_rebuild = True

        # Update container_ssh_port
        if self.kwargs.get("container_ssh_port") is not None:
            self.current_pipeline.container_ssh_port = self.kwargs["container_ssh_port"]
            print(f"Set container_ssh_port: {self.kwargs['container_ssh_port']}")
            params_provided = True

        if not params_provided:
            print("No parameters provided. Use -h to see available options.")
            return

        # Save pipeline
        self.current_pipeline.save()

        if needs_rebuild:
            print("\nReconfiguring pipeline with updated configuration...")
            self.current_pipeline.update()

    def ppl_list(self):
        """List all pipelines"""
        self._ensure_initialized()

        pipelines_dir = self.jarvis_config.get_pipelines_dir()

        if not pipelines_dir.exists():
            print(
                "No pipelines directory found. Create a pipeline first with 'jarvis ppl create'."
            )
            return

        pipeline_dirs = [d for d in pipelines_dir.iterdir() if d.is_dir()]

        if not pipeline_dirs:
            print(
                "No pipelines found. Create a pipeline first with 'jarvis ppl create'."
            )
            return

        current_pipeline_name = self.jarvis_config.get_current_pipeline()

        print("Available pipelines:")
        for pipeline_dir in sorted(pipeline_dirs):
            pipeline_name = pipeline_dir.name
            config_file = pipeline_dir / "pipeline.yaml"

            if config_file.exists():
                try:
                    import yaml

                    with open(config_file, "r") as f:
                        pipeline_config = yaml.safe_load(f) or {}

                    num_packages = len(pipeline_config.get("packages", []))
                    marker = "* " if pipeline_name == current_pipeline_name else "  "
                    print(f"{marker}{pipeline_name} ({num_packages} packages)")

                except Exception as e:
                    marker = "* " if pipeline_name == current_pipeline_name else "  "
                    print(f"{marker}{pipeline_name} (error reading config: {e})")
            else:
                marker = "* " if pipeline_name == current_pipeline_name else "  "
                print(f"{marker}{pipeline_name} (no config file)")

        if current_pipeline_name:
            print(f"\nCurrent pipeline: {current_pipeline_name}")
        else:
            print("\nNo current pipeline set. Use 'jarvis cd <pipeline>' to switch.")

    def ppl_print(self):
        """Print current pipeline configuration"""
        self._ensure_initialized()

        current_pipeline_name = self.jarvis_config.get_current_pipeline()

        if not current_pipeline_name:
            print("No current pipeline set. Use 'jarvis cd <pipeline>' to switch.")
            return

        if not self.current_pipeline:
            try:
                self.current_pipeline = Pipeline(current_pipeline_name)
            except Exception as e:
                print(f"Error loading current pipeline: {e}")
                return

        print(f"Pipeline: {self.current_pipeline.name}")
        print(
            f"Directory: {self.jarvis_config.get_pipeline_dir(current_pipeline_name)}"
        )

        # Show hostfile configuration
        if (
            hasattr(self.current_pipeline, "hostfile")
            and self.current_pipeline.hostfile
        ):
            print(f"Hostfile: {self.current_pipeline.hostfile.path or '(in-memory)'}")
            print(f"  Hosts: {', '.join(self.current_pipeline.hostfile.hosts)}")
        else:
            # Show that it falls back to jarvis global hostfile
            jarvis_hostfile = self.jarvis.hostfile
            print("Hostfile: (using global jarvis hostfile)")
            print(f"  Hosts: {', '.join(jarvis_hostfile.hosts)}")

        # Show container configuration if set
        if (
            hasattr(self.current_pipeline, "is_containerized")
            and self.current_pipeline.is_containerized()
        ):
            print("Container Configuration:")
            if self.current_pipeline.container_image:
                print(f"  Image: {self.current_pipeline.container_image}")
                print(f"  Base: {self.current_pipeline.container_base}")
            print(f"  Engine: {self.current_pipeline.container_engine}")
            print(f"  SSH Port: {self.current_pipeline.container_ssh_port}")

        if self.current_pipeline.packages:
            print("Packages:")
            for pkg_def in self.current_pipeline.packages:
                pkg_id = pkg_def.get("pkg_id", "unknown")
                pkg_type = pkg_def.get("pkg_type", "unknown")
                global_id = pkg_def.get("global_id", pkg_id)
                config = pkg_def.get("config", {})

                print(f"  {pkg_id}:")
                print(f"    Type: {pkg_type}")
                print(f"    Global ID: {global_id}")

                if config:
                    print("    Configuration:")
                    for key, value in config.items():
                        print(f"      {key}: {value}")
                else:
                    print("    Configuration: None")
        else:
            print("No packages in pipeline")

        # Print interceptors if they exist
        if (
            hasattr(self.current_pipeline, "interceptors")
            and self.current_pipeline.interceptors
        ):
            print("Interceptors:")
            for (
                interceptor_name,
                interceptor_def,
            ) in self.current_pipeline.interceptors.items():
                interceptor_type = interceptor_def.get("pkg_type", "unknown")
                global_id = interceptor_def.get("global_id", interceptor_name)
                config = interceptor_def.get("config", {})

                print(f"  {interceptor_name}:")
                print(f"    Type: {interceptor_type}")
                print(f"    Global ID: {global_id}")

                if config:
                    print("    Configuration:")
                    for key, value in config.items():
                        print(f"      {key}: {value}")
                else:
                    print("    Configuration: None")
        else:
            print("No interceptors in pipeline")

        if (
            hasattr(self.current_pipeline, "last_loaded_file")
            and self.current_pipeline.last_loaded_file
        ):
            print(f"Last loaded from: {self.current_pipeline.last_loaded_file}")

    def ppl_path(self):
        """Print pipeline directory paths"""
        self._ensure_initialized()

        current_pipeline_name = self.jarvis_config.get_current_pipeline()

        if not current_pipeline_name:
            print(
                "No current pipeline set. Use 'jarvis cd <pipeline>' to switch.",
                file=sys.stderr,
            )
            sys.exit(1)

        # Get directories
        config_dir = self.jarvis_config.get_pipeline_dir(current_pipeline_name)
        shared_dir = self.jarvis_config.get_pipeline_shared_dir(current_pipeline_name)
        private_dir = self.jarvis_config.get_pipeline_private_dir(current_pipeline_name)

        # Check which flags are set
        show_shared = self.kwargs.get("shared", False)
        show_private = self.kwargs.get("private", False)
        show_config = self.kwargs.get("config", False)

        # If no flags set, show all directories
        if not (show_shared or show_private or show_config):
            print(f"config:  {config_dir}")
            print(f"shared:  {shared_dir}")
            print(f"private: {private_dir}")
        else:
            # Show only requested directory (single line, no label)
            if show_config:
                print(config_dir)
            elif show_shared:
                print(shared_dir)
            elif show_private:
                print(private_dir)

    def ppl_rm(self):
        """Remove package from current pipeline"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]

        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)
            else:
                raise ValueError("No current pipeline")

        self.current_pipeline.rm(package_spec)

    def ppl_destroy(self):
        """Destroy a pipeline"""
        self._ensure_initialized()
        pipeline_name = self.kwargs.get("pipeline_name")

        if pipeline_name:
            # Destroy specific pipeline
            pipeline = Pipeline()
            pipeline.destroy(pipeline_name)
        else:
            # Destroy current pipeline
            if not self.current_pipeline:
                current_name = self.jarvis_config.get_current_pipeline()
                if current_name:
                    self.current_pipeline = Pipeline(current_name)
                else:
                    print("No current pipeline to destroy. Specify a pipeline name.")
                    return

            self.current_pipeline.destroy()
            self.current_pipeline = None

    def cd(self):
        """Change current pipeline"""
        self._ensure_initialized()
        pipeline_name = self.kwargs["pipeline_name"]

        pipeline_dir = self.jarvis_config.get_pipeline_dir(pipeline_name)

        if not pipeline_dir.exists():
            print(f"Pipeline '{pipeline_name}' not found.")
            self.ppl_list()
            return

        config_file = pipeline_dir / "pipeline.yaml"
        if not config_file.exists():
            print(f"Pipeline '{pipeline_name}' exists but has no configuration file.")
            print("You may need to recreate this pipeline.")
            return

        # Set current pipeline in configuration
        self.jarvis_config.set_current_pipeline(pipeline_name)

        # Load the new current pipeline
        self.current_pipeline = Pipeline(pipeline_name)

        print(f"Switched to pipeline: {pipeline_name}")

        # Show basic info about the pipeline
        try:
            num_packages = len(self.current_pipeline.packages)
            print(f"Pipeline has {num_packages} packages")
        except Exception as e:
            print(f"Warning: Could not read pipeline configuration: {e}")

    def repo_add(self):
        """Add repository"""
        self._ensure_config_loaded()
        repo_path = self.kwargs["repo_path"]
        force = self.kwargs.get("force", False)
        ref = self.kwargs.get("ref")
        self.repo_manager.add_repository(repo_path, force=force, ref=ref)

    def repo_update(self):
        """Update a repository cloned from a git URL"""
        self._ensure_config_loaded()
        assert self.repo_manager is not None
        self.repo_manager.update_repository(
            self.kwargs["repo_name"], ref=self.kwargs.get("ref")
        )

    def repo_remove(self):
        """Remove repository by name"""
        self._ensure_config_loaded()
        repo_name = self.kwargs["repo_name"]
        self.repo_manager.remove_repository_by_name(repo_name)

    def repo_list(self):
        """List repositories"""
        if self.kwargs.get("json"):
            self._json_call(
                lambda: self.repo_manager.describe_repositories(),
                lambda _document: None,
                ensure=self._ensure_config_loaded,
            )
            return
        self._ensure_config_loaded()
        self.repo_manager.list_repositories()

    def repo_create(self):
        """Create new package in repository"""
        self._ensure_config_loaded()
        package_name = self.kwargs["package_name"]
        package_type = self.kwargs["package_type"]
        self.repo_manager.create_package(package_name, package_type)

    def container_list(self):
        """List all container images"""
        self._ensure_initialized()
        from jarvis_cd.core.container import ContainerManager

        container_manager = ContainerManager()
        container_manager.list_containers()

    def container_remove(self):
        """Remove a container image"""
        self._ensure_initialized()
        container_name = self.kwargs["container_name"]
        from jarvis_cd.core.container import ContainerManager

        container_manager = ContainerManager()
        container_manager.remove_container(container_name)

    def container_update(self):
        """Force rebuild a container image"""
        self._ensure_initialized()
        container_name = self.kwargs["container_name"]
        no_cache = self.kwargs.get("no_cache", False)
        engine = self.kwargs.get("engine")
        from pathlib import Path

        containers_dir = Path.home() / ".ppi-jarvis" / "containers"
        dockerfile_path = containers_dir / f"{container_name}.Dockerfile"

        if not dockerfile_path.exists():
            print(f"Error: Container '{container_name}' not found")
            print(f"Expected Dockerfile at: {dockerfile_path}")
            sys.exit(1)

        # Determine container engine
        from jarvis_cd.shell import Exec, LocalExecInfo
        import shutil

        if engine:
            # Use specified engine
            use_engine = engine
        elif shutil.which("podman"):
            use_engine = "podman"
        else:
            use_engine = "docker"

        # Build command with optional --no-cache flag
        no_cache_flag = " --no-cache" if no_cache else ""
        build_cmd = f"{use_engine} build{no_cache_flag} -t {container_name} -f {dockerfile_path} {containers_dir}"

        cache_msg = " (no cache)" if no_cache else " (with cache)"
        print(
            f"Rebuilding container image: {container_name}{cache_msg} using {use_engine}"
        )
        Exec(build_cmd, LocalExecInfo()).run()
        print(f"Container image rebuilt: {container_name}")

    def pkg_configure(self):
        """Configure package"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]

        # Parse package specification
        if "." in package_spec:
            # pipeline.pkg format
            pipeline_name, pkg_id = package_spec.split(".", 1)
            pipeline = Pipeline(pipeline_name)
            pipeline.configure_package(pkg_id, self.remainder)
        else:
            # Just package name - assume current pipeline
            if not self.current_pipeline:
                current_name = self.jarvis_config.get_current_pipeline()
                if current_name:
                    self.current_pipeline = Pipeline(current_name)
                else:
                    raise ValueError(
                        "No current pipeline. Specify as pipeline.pkg or create a pipeline first."
                    )

            self.current_pipeline.configure_package(package_spec, self.remainder)

    def pkg_readme(self):
        """Show package README"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]

        # Parse package specification
        if "." in package_spec:
            # Check if it's a pipeline.pkg or repo.pkg format
            parts = package_spec.split(".")
            if len(parts) == 2:
                # Could be either pipeline.pkg or repo.pkg
                # Try to determine based on whether it's an existing pipeline
                potential_pipeline = parts[0]
                pipeline_dir = self.jarvis_config.get_pipeline_dir(potential_pipeline)

                if pipeline_dir.exists():
                    # It's a pipeline.pkg format
                    pipeline_name, pkg_id = parts
                    pipeline = Pipeline(pipeline_name)
                    pipeline.show_package_readme(pkg_id)
                else:
                    # It's a repo.pkg format - load standalone
                    from jarvis_cd.core.pkg import Pkg

                    pkg_instance = Pkg.load_standalone(package_spec)
                    pkg_instance.show_readme()
            else:
                # It's a repo.pkg format - load standalone
                from jarvis_cd.core.pkg import Pkg

                pkg_instance = Pkg.load_standalone(package_spec)
                pkg_instance.show_readme()
        else:
            # Just package name - could be in current pipeline or standalone
            if self.current_pipeline or self.jarvis_config.get_current_pipeline():
                # Try pipeline first
                if not self.current_pipeline:
                    current_name = self.jarvis_config.get_current_pipeline()
                    self.current_pipeline = Pipeline(current_name)

                try:
                    self.current_pipeline.show_package_readme(package_spec)
                except ValueError:
                    # Package not in pipeline, try standalone
                    from jarvis_cd.core.pkg import Pkg

                    pkg_instance = Pkg.load_standalone(package_spec)
                    pkg_instance.show_readme()
            else:
                # No pipeline, load standalone
                from jarvis_cd.core.pkg import Pkg

                pkg_instance = Pkg.load_standalone(package_spec)
                pkg_instance.show_readme()

    def pkg_path(self):
        """Show package directory paths"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]

        # Get the requested paths
        path_flags = {
            "shared": self.kwargs.get("shared", False),
            "private": self.kwargs.get("private", False),
            "config": self.kwargs.get("config", False),
        }

        # Parse package specification
        if "." in package_spec:
            # Check if it's a pipeline.pkg or repo.pkg format
            parts = package_spec.split(".")
            if len(parts) == 2:
                # Could be either pipeline.pkg or repo.pkg
                # Try to determine based on whether it's an existing pipeline
                potential_pipeline = parts[0]
                pipeline_dir = self.jarvis_config.get_pipeline_dir(potential_pipeline)

                if pipeline_dir.exists():
                    # It's a pipeline.pkg format
                    pipeline_name, pkg_id = parts
                    pipeline = Pipeline(pipeline_name)
                    pipeline.show_package_paths(pkg_id, path_flags)
                else:
                    # It's a repo.pkg format - load standalone
                    from jarvis_cd.core.pkg import Pkg

                    pkg_instance = Pkg.load_standalone(package_spec)
                    pkg_instance.show_paths(path_flags)
            else:
                # It's a repo.pkg format - load standalone
                from jarvis_cd.core.pkg import Pkg

                pkg_instance = Pkg.load_standalone(package_spec)
                pkg_instance.show_paths(path_flags)
        else:
            # Just package name - could be in current pipeline or standalone
            if self.current_pipeline or self.jarvis_config.get_current_pipeline():
                # Try pipeline first
                if not self.current_pipeline:
                    current_name = self.jarvis_config.get_current_pipeline()
                    self.current_pipeline = Pipeline(current_name)

                try:
                    self.current_pipeline.show_package_paths(package_spec, path_flags)
                except ValueError:
                    # Package not in pipeline, try standalone
                    from jarvis_cd.core.pkg import Pkg

                    pkg_instance = Pkg.load_standalone(package_spec)
                    pkg_instance.show_paths(path_flags)
            else:
                # No pipeline, load standalone
                from jarvis_cd.core.pkg import Pkg

                pkg_instance = Pkg.load_standalone(package_spec)
                pkg_instance.show_paths(path_flags)

    def pkg_help(self):
        """Show package configuration help"""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]

        # Load the package standalone (repo.pkg format like builtin.ior)

        pkg_instance = Pkg.load_standalone(package_spec)

        # Get the argparse instance and print help
        argparse = pkg_instance.get_argparse()
        argparse.print_help()

    def _resolve_package_for_inspect(
        self, package_spec, pipeline_action, standalone_action
    ):
        """
        Mirror the resolution logic of pkg_readme/pkg_path: try
        pipeline.pkg, then repo.pkg, then bare pkg in current pipeline,
        then standalone.

        :param pipeline_action: callable(pipeline, pkg_id) for pipeline-resolved
        :param standalone_action: callable(pkg_instance) for standalone
        """

        if "." in package_spec:
            parts = package_spec.split(".")
            if len(parts) == 2:
                potential_pipeline = parts[0]
                pipeline_dir = self.jarvis_config.get_pipeline_dir(potential_pipeline)
                if pipeline_dir.exists():
                    pipeline_name, pkg_id = parts
                    pipeline = Pipeline(pipeline_name)
                    pipeline_action(pipeline, pkg_id)
                    return
            standalone_action(Pkg.load_standalone(package_spec))
            return

        if self.current_pipeline or self.jarvis_config.get_current_pipeline():
            if not self.current_pipeline:
                current_name = self.jarvis_config.get_current_pipeline()
                self.current_pipeline = Pipeline(current_name)
            try:
                pipeline_action(self.current_pipeline, package_spec)
                return
            except ValueError:
                pass

        standalone_action(Pkg.load_standalone(package_spec))

    def pkg_container_build(self):
        """Print the build.sh jarvis would run for a package."""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]
        self._resolve_package_for_inspect(
            package_spec,
            lambda ppl, pid: ppl.show_package_build_script(pid),
            lambda inst: inst.show_build_script(),
        )

    def pkg_container_deploy(self):
        """Print the Dockerfile.deploy jarvis would use for a package."""
        self._ensure_initialized()
        package_spec = self.kwargs["package_spec"]
        self._resolve_package_for_inspect(
            package_spec,
            lambda ppl, pid: ppl.show_package_deploy_dockerfile(pid),
            lambda inst: inst.show_deploy_dockerfile(),
        )

    def ppl_env_build(self):
        """Build environment for current pipeline and reconfigure packages"""
        self._ensure_initialized()
        self.env_manager.build_pipeline_environment(self.remainder)

        # Reconfigure packages with new environment
        if not self.current_pipeline:
            current_name = self.jarvis_config.get_current_pipeline()
            if current_name:
                self.current_pipeline = Pipeline(current_name)

        if self.current_pipeline:
            # Reload environment from env.yaml (don't reload full pipeline to avoid inline dict error)
            import yaml

            pipeline_dir = self.jarvis_config.get_pipeline_dir(
                self.current_pipeline.name
            )
            env_file = pipeline_dir / "env.yaml"
            if env_file.exists():
                with open(env_file, "r") as f:
                    self.current_pipeline.env = yaml.safe_load(f)

            # Reconfigure all packages with the new environment
            self.current_pipeline.configure_all_packages()
            print("Pipeline reconfigured with new environment")

    def ppl_env_copy(self):
        """Copy named environment to current pipeline"""
        self._ensure_initialized()
        env_name = self.kwargs["env_name"]
        self.env_manager.copy_named_environment(env_name)

    def ppl_env_show(self):
        """Show current pipeline environment"""
        self._ensure_initialized()
        self.env_manager.show_pipeline_environment()

    def env_build(self):
        """Build a named environment"""
        self._ensure_initialized()
        env_name = self.kwargs["env_name"]
        self.env_manager.build_named_environment(env_name, self.remainder)

    def env_list(self):
        """List all named environments"""
        self._ensure_initialized()
        envs = self.env_manager.list_named_environments()
        if envs:
            print("Available named environments:")
            for env_name in sorted(envs):
                print(f"  {env_name}")
        else:
            print(
                "No named environments found. Create one with 'jarvis env build <name>'"
            )

    def env_show(self):
        """Show a named environment"""
        self._ensure_initialized()
        env_name = self.kwargs["env_name"]
        self.env_manager.show_named_environment(env_name)

    def hostfile_set(self):
        """Set hostfile"""
        self._ensure_initialized()
        hostfile_path = self.kwargs["hostfile_path"]
        self.jarvis_config.set_hostfile(hostfile_path)

    def hostfile_unset(self):
        """Unset hostfile (clear to empty hostfile)"""
        self._ensure_initialized()
        self.jarvis_config.unset_hostfile()

    def rg_build(self):
        """Build resource graph"""
        self._ensure_initialized()
        benchmark = not self.kwargs.get("no_benchmark", False)
        duration = self.kwargs.get("duration", 25)
        self.rg_manager.build(
            benchmark=benchmark,
            duration=duration,
            net_only=bool(self.kwargs.get("net_only", False)),
        )

    def _emit_net_report(self, report: Dict[str, Any]) -> None:
        if self.kwargs.get("json"):
            print(json.dumps(report, indent=2, sort_keys=True, default=str))
            return
        print(f"graph: {report['graph']} (site graph: {report['site_graph']})")
        if not report.get("present"):
            print("no net section: " + report["issues"][0]["message"])
            return
        if report.get("form") == "legacy_list":
            print("net (legacy list form, no per-node facts or selection):")
            for fabric in (report.get("legacy") or {}).get("fabrics") or []:
                print(f"  {str(fabric.get('fabric')):<20} domains={fabric.get('domains')} "
                      f"providers={fabric.get('providers')}")
            print(report["issues"][0]["message"])
            return
        if report.get("form") == "unreadable":
            print("net unreadable: " + report["issues"][0]["message"])
            return
        print(f"collected: {report.get('collected_at')} on {report.get('collected_on')}")
        for role in ("data", "control"):
            choice = (report.get("effective") or {}).get(role) or {}
            source = ((report.get("effective") or {}).get("sources") or {}).get(role)
            print(
                f"{role}: {choice.get('cidr')} iface={choice.get('interface')} "
                f"speed={choice.get('speed_mbps')}Mb/s source={source}"
            )
        for network in report.get("networks") or []:
            status = "usable" if network.get("usable") else network.get("excluded_reason")
            print(
                f"  {network['cidr']:<20} {str(network.get('interface')):<14} "
                f"{network.get('kind'):<9} {network.get('speed_mbps')}Mb/s "
                f"nodes={network.get('nodes')} reaches_all={network.get('reaches_all')} "
                f"{status}"
            )
        for warning in report.get("warnings") or []:
            print(f"warning: {warning}")
        facts = report.get("site_facts") or {}
        for issue in facts.get("issues") or []:
            print(f"site fact {issue.get('severity')}: {issue['issue_id']} {issue['message']}")
        for item in facts.get("confirmed") or []:
            print(f"site fact confirmed: {item.get('fact')} = {item.get('value')} "
                  f"by {item.get('set_by')} ({item.get('reason')})")

    def _net_call(self, action):
        """Run an rg net action; with +json keep stdout for the document."""
        ensure = lambda: self._ensure_site_context(needs_graph=True)  # noqa: E731
        if self.kwargs.get("json"):
            with redirect_stdout(sys.stderr):
                ensure()
                report = action()
        else:
            ensure()
            report = action()
        self._emit_net_report(report)

    def rg_net_show(self):
        """Show the resource graph's network selection."""
        def action():
            from jarvis_cd.core.site_facts import show_site_facts

            report = self.rg_manager.net_report()
            if report.get("form") == "v1":
                report["site_facts"] = show_site_facts(self.rg_manager)
            return report

        self._net_call(action)

    def rg_net_set(self):
        """Record a person's override of the data/control network."""
        self._net_call(
            lambda: self.rg_manager.net_set(
                data=self.kwargs.get("data"),
                control=self.kwargs.get("control"),
                reason=self.kwargs.get("reason"),
                set_by=self.kwargs.get("set_by"),
            )
        )

    def rg_net_clear(self):
        """Drop the network override."""
        self._net_call(lambda: self.rg_manager.net_clear())

    def _site_facts_text(self, document: Dict[str, Any]) -> None:
        if "forgotten" in document:
            print(f"forgot {document['forgotten'].get('fact')} "
                  f"({document['forgotten'].get('issue_id')}); {document['note']}")
            return
        if "recorded" in document:
            recorded = document["recorded"]
            for entry in recorded if isinstance(recorded, list) else [recorded]:
                print(f"recorded {entry['fact']} = {entry['value']} by {entry['set_by']} "
                      f"(source {entry['source']}): {entry['reason']}")
            print(f"answers: {document['answers_path']}")
            return
        if document.get("net_present") is False:
            print("no net section: " + document["net_issue"]["message"])
            return
        if not document["issues"] and not document["confirmed"]:
            print("site facts: confident; nothing to ask")
        for issue in document["issues"]:
            details = issue["details"]
            print(f"{issue['severity'].upper()} {issue['issue_id']}")
            print(f"  {issue['message']}")
            for reason in details["reasons"]:
                print(f"  - {reason['code']} ({reason['severity']}): {reason['message']}")
            print(f"  pick: {details['pick']}")
            print(f"  answer: {details['answer']['command']}")
        for item in document["confirmed"]:
            print(f"confirmed {item['fact']} = {item['value']} by {item.get('set_by')} "
                  f"at {item.get('set_at')}: {item.get('reason')}")
        for item in document.get("resolved_by_override") or []:
            print(f"resolved by override: {', '.join(item['reasons'])}")

    def _site_facts_call(self, action) -> None:
        self._json_call(action, self._site_facts_text,
                        ensure=lambda: self._ensure_site_context(needs_graph=True))

    def rg_facts_show(self):
        """Evaluate the active graph's site facts."""
        from jarvis_cd.core.site_facts import show_site_facts

        self._site_facts_call(lambda: show_site_facts(
            self.rg_manager, nodes=self.kwargs.get("nodes"),
            flavour=self.kwargs.get("flavour"),
            mpi_prefix=self.kwargs.get("mpi_prefix")))

    def rg_facts_answer(self):
        """Validate and record a person's answer to a site-fact question."""
        from jarvis_cd.core.site_facts import answer_site_fact, answer_site_facts_file

        def action():
            if self.kwargs.get("answers"):
                return answer_site_facts_file(
                    self.rg_manager, Path(self.kwargs["answers"]),
                    set_by=self.kwargs.get("set_by"),
                    proposed_by=self.kwargs.get("proposed_by"))
            if not self.kwargs.get("issue_id"):
                raise ValueError("rg facts answer needs an issue_id or --answers")
            return answer_site_fact(
                self.rg_manager, self.kwargs["issue_id"], self.kwargs.get("value"),
                reason=self.kwargs.get("reason"), set_by=self.kwargs.get("set_by"),
                proposed_by=self.kwargs.get("proposed_by"))

        self._site_facts_call(action)

    def rg_facts_forget(self):
        """Drop a recorded site-fact answer."""
        from jarvis_cd.core.site_facts import forget_site_fact

        if not self.kwargs.get("fact"):
            raise ValueError("rg facts forget needs a fact, e.g. net.launch")
        self._site_facts_call(lambda: forget_site_fact(self.rg_manager, self.kwargs["fact"]))

    def _node_facts_call(self, action, text) -> None:
        self._json_call(action, text, ensure=self._site_graph_context)

    @staticmethod
    def _node_fact_text(document) -> None:
        verb = "recorded" if document["action"] == "set" else "cleared"
        print(f"{verb} {document['key']} for {document['node']} in {document['graph']} "
              f"({document['written']})")

    def rg_nodefacts_show(self):
        """Show the per-node facts recorded in the graph."""
        from jarvis_cd.core import node_facts

        def text(document):
            print(f"node facts in {document['graph']} ({document['origin']})")
            for node, facts in sorted(document["nodes"].items()):
                for key, fact in sorted((facts or {}).items()):
                    fact = fact if isinstance(fact, dict) else {}
                    measured = fact.get("measured") or {}
                    print(f"  {node} {key} = {json.dumps(fact.get('value'), default=str)} "
                          f"(measured by {measured.get('by')} at {measured.get('at')})")
            print(document["unknown"])

        self._node_facts_call(lambda: node_facts.report(self.kwargs.get("node")), text)

    def rg_nodefacts_set(self):
        """Record one person-confirmed fact about a node."""
        from jarvis_cd.core import node_facts

        self._node_facts_call(lambda: node_facts.record(
            self.kwargs.get("node"), self.kwargs.get("key"),
            node_facts.parse_value(self.kwargs.get("value")),
            evidence=self.kwargs.get("evidence"), method=self.kwargs.get("method"),
            measured_by=self.kwargs.get("measured_by"),
            measured_at=self.kwargs.get("measured_at"),
            recorded_by=self.kwargs.get("recorded_by"),
            reason=self.kwargs.get("reason")), self._node_fact_text)

    def rg_nodefacts_clear(self):
        """Drop one recorded per-node fact."""
        from jarvis_cd.core import node_facts

        self._node_facts_call(lambda: node_facts.clear(
            self.kwargs.get("node"), self.kwargs.get("key"),
            recorded_by=self.kwargs.get("recorded_by"),
            reason=self.kwargs.get("reason")), self._node_fact_text)

    def _json_call(self, action, text, ensure=None):
        """Run ``action``; print its document as JSON (+json) or via ``text``."""
        ensure = ensure or self._ensure_initialized
        if self.kwargs.get("json"):
            with redirect_stdout(sys.stderr):
                ensure()
                document = action()
            print(json.dumps(document, separators=(",", ":"), sort_keys=True, default=str))
        else:
            ensure()
            document = action()
            text(document)
        return document

    def _site_graph_context(self):
        self._ensure_site_context(needs_graph=True)

    def _site_skills(self):
        from jarvis_cd.core.site_skills import SiteSkills

        return SiteSkills(
            getattr(self.jarvis, "home_graph_file", None) or self.jarvis.resource_graph_file,
            site=bool(getattr(self.jarvis, "resource_graph_is_site", False)),
        )

    def rg_skill_list(self):
        """List the site skills: JARVIS's own, and any the site publishes."""
        def text(document):
            print(f"skills: {document['directory']}")
            if document.get("published_directory"):
                print(f"published by the site (read-only): {document['published_directory']}")
            for entry in document["skills"]:
                print(f"  {entry['name']:<24} {entry.get('source') or '-':<7} "
                      f"{entry.get('updated_at') or '-':<28} "
                      f"{entry.get('description') or ''}")

        self._json_call(lambda: self._site_skills().listing(), text,
                        ensure=self._site_graph_context)

    def rg_skill_show(self):
        """Print one site skill."""
        self._json_call(lambda: self._site_skills().show(self.kwargs["name"]),
                        lambda document: print(document["content"], end=""),
                        ensure=self._site_graph_context)

    def rg_skill_set(self):
        """Create or replace one site skill."""
        source = self.kwargs.get("file")
        content = self.kwargs.get("text")
        if (source is None) == (content is None):
            from jarvis_cd.core.issues import JarvisIssueError, make_jarvis_issue

            raise JarvisIssueError([make_jarvis_issue(
                kind="skill_content_missing", subject="site skill",
                message="give exactly one of --file or --text", field="--file")])
        if source is not None:
            content = sys.stdin.read() if source == "-" else Path(source).read_text(
                encoding="utf-8")
        self._json_call(
            lambda: self._site_skills().set(
                self.kwargs["name"], content,
                description=self.kwargs.get("description"),
                set_by=self.kwargs.get("set_by"),
            ),
            lambda document: print(f"set {document['name']}: {document['path']} "
                                   f"({document['sha256']})"),
            ensure=self._site_graph_context,
        )

    def rg_skill_rm(self):
        """Remove one site skill."""
        self._json_call(lambda: self._site_skills().remove(self.kwargs["name"]),
                        lambda document: print(f"{document['action']}: {document['name']}"),
                        ensure=self._site_graph_context)

    def sched_info(self):
        """Report scheduler partitions, limits, MPI and network facts."""
        from jarvis_cd.core.sched_info import sched_info

        def text(document):
            print(f"provider: {document['provider']} host: {document['host']} "
                  f"in_allocation: {document['in_allocation']}")
            for part in document["partitions"]:
                limits = part.get("limits") or {}
                unknown = set(part.get("limits_unknown") or [])

                def limit(key, limits=limits, unknown=unknown):
                    return "unknown" if key in unknown else limits.get(key)

                nodes_unknown = set(part.get("nodes_unknown") or [])

                def node(key, part=part, nodes_unknown=nodes_unknown):
                    return "unknown" if key in nodes_unknown else part.get(key)

                scope = " (scheduler-wide)" if part.get("nodes_scope") == "scheduler" else ""
                print(f"  {str(part['partition']):<14} default={part.get('default')} "
                      f"idle={node('idle_nodes')}/{node('total_nodes')}{scope} "
                      f"cpus/node={node('cpus_per_node')} "
                      f"gpus/node={node('gpus_per_node')} "
                      f"max_time={part.get('max_time')} "
                      f"nodes={limit('min_nodes')}-{limit('max_nodes')}")
            if "cpu_topology" in document:
                topology = document.get("cpu_topology") or {}
                if topology.get("source"):
                    print(f"  cpu: {topology.get('physical_cores_per_node')} cores/node, "
                          f"{topology.get('threads_per_core')} threads/core "
                          f"(resource graph {topology.get('graph')})")
                else:
                    print(f"  cpu: unknown: {topology.get('unknown')}")
                    for seen in (topology.get("scheduler_reports") or {}).get("partitions") or []:
                        print(f"    scheduler reports (unconfirmed) {seen['partition']}: "
                              f"{seen.get('physical_cores_per_node')} cores/node, "
                              f"{seen.get('threads_per_core')} threads/core")
                    if topology.get("proposal"):
                        print(f"    proposed as the graph's cpu ({topology['proposal']}): "
                              "check it with jarvis rg proposals, then jarvis rg confirm cpu")
            mpi = document.get("mpi") or {}
            for candidate in mpi.get("spack_candidates") or []:
                print(f"  mpi: {candidate['id']} {candidate['constraint']} {candidate['prefix']}")
            if "installed" in document:
                installed = document.get("installed") or {}
                for spack in installed.get("spack") or []:
                    print(f"  installed: {spack['spec_count']} spec(s) in Spack {spack['root']}"
                          + (" (JARVIS builds with it)" if spack["builds_with"] else ""))
                modules = installed.get("modules") or {}
                print(f"  installed: {modules.get('module_count') or 0} module(s) "
                      f"({modules.get('system') or 'no module system'})")
                if installed.get("file"):
                    print(f"  installed: listed in {installed['file']}")
            if "net" in document:
                data = ((document.get("net") or {}).get("effective") or {}).get("data") or {}
                print(f"  net data: {data.get('cidr')} iface={data.get('interface')}")
            for skill in document.get("site_skills") or []:
                print(f"  skill: {skill['name']} {skill.get('description') or ''}")
            for issue in document["issues"]:
                print(f"  issue: {issue['kind']}: {issue.get('message')}")

        self._json_call(
            lambda: sched_info(self.jarvis, self.kwargs.get("provider"),
                               include_mpi=not self.kwargs.get("no_mpi"),
                               scheduler_only=bool(self.kwargs.get("scheduler_only")),
                               extra_issues=self._root_issues()),
            text,
            ensure=lambda: self._ensure_site_context(needs_graph=False),
        )

    def _root_issues(self):
        """``jarvis_not_initialized`` when the root is fresh (informational)."""
        if self.jarvis_config is not None and not self.jarvis_config.is_initialized():
            return [self._not_initialized_issue()]
        return []

    def spack_prepare(self):
        """Prepare the jarvis Spack (upstreams, compilers, externals)."""
        from jarvis_cd.core.spack_install import load_answers
        from jarvis_cd.core.spack_site import prepare_site

        def split(value, separator):
            if value is None:
                return None
            if value.strip().lower() == "none":
                return []
            return [item.strip() for item in value.split(separator) if item.strip()]

        def text(document):
            print(f"{document['status']}: {document['root']} (spack {document.get('version')})")
            for change in document.get("changes") or []:
                print(f"  changed: {change}")
            for warning in document.get("warnings") or []:
                print(f"  warning: {warning}")
            for issue in document.get("open_issues") or []:
                print(f"  question: {issue['kind']} {issue['issue_id']}: {issue.get('message')}")

        answers = self.kwargs.get("answers")
        document = self._json_call(
            lambda: prepare_site(
                root=self.kwargs.get("root"),
                site_spack=self.kwargs.get("site_spack"),
                spack_version=self.kwargs.get("spack_version"),
                install_tree=self.kwargs.get("install_tree"),
                module_paths=split(self.kwargs.get("module_paths"), ":"),
                build_tools=split(self.kwargs.get("build_tools"), ","),
                compiler=self.kwargs.get("compiler"),
                build_jobs=self.kwargs.get("build_jobs"),
                clone=not self.kwargs.get("no_clone"),
                answers=load_answers(Path(answers)) if answers else None,
                progress=sys.stderr.write,
            ),
            text,
            ensure=lambda: self._ensure_site_context(needs_graph=False),
        )
        if document.get("exit_code"):
            sys.exit(int(document["exit_code"]))

    def build_profile(self):
        """Build environment profile"""
        self._ensure_initialized()
        method = self.kwargs.get("m", "dotenv")
        path = self.kwargs.get("path")
        self.module_manager.build_profile(path, method)

    def rg_show(self):
        """Show resource graph summary"""
        self._ensure_initialized()
        self.rg_manager.show()

    def rg_proposals(self):
        """List the proposed graph sections a person has not confirmed yet."""
        from jarvis_cd.core import graph_proposals

        def text(document):
            status = document["graph_status"]
            print(f"graph: {status['graph']} ({status['origin']})")
            copy_state = status.get("copy") or {}
            if copy_state.get("source_changed"):
                print(f"  the site graph {copy_state.get('copy_of')} changed since it "
                      f"was copied at {copy_state.get('copied_at')}")
            for leftover in status.get("unused") or []:
                print(f"  not read: {leftover['path']} ({leftover['why']})")
            print(f"proposals: {status['proposals']}")
            sections = document.get("sections") or {}
            if not sections:
                print("no proposals: the graph has every collected section")
                return
            for name, entry in sections.items():
                agree = "agree" if entry.get("agree") else "disagree"
                print(f"{name}: {entry.get('why')} ({agree})")
                for reason in entry.get("reasons") or []:
                    print(f"  reason: {reason}")
                for source, item in (entry.get("alternatives") or {}).items():
                    print(f"  {source:<17} proposed {item.get('proposed_at')}: "
                          f"{self._proposal_summary(name, item.get('value'))}")
                print(f"  confirm: jarvis rg confirm {name}"
                      + ("" if entry.get("agree") else " --source <source>"))

        self._json_call(graph_proposals.report, text, ensure=self._site_graph_context)

    @staticmethod
    def _proposal_summary(section: str, value: Any) -> str:
        if section == "cpu" and isinstance(value, dict):
            smallest = value.get("smallest") if isinstance(value.get("smallest"), dict) else {}
            return (f"{smallest.get('physical_cores')} cores/node, "
                    f"{smallest.get('threads_per_core')} threads/core, "
                    f"heterogeneous={bool(value.get('heterogeneous'))}")
        if section == "net" and isinstance(value, dict):
            return (f"collected on {value.get('collected_on')} "
                    f"at {value.get('collected_at')}")
        text = json.dumps(value, sort_keys=True, default=str)
        return text if len(text) <= 120 else text[:117] + "..."

    def rg_confirm(self):
        """Write one proposed section into the resource graph."""
        from jarvis_cd.core import graph_proposals

        def text(document):
            print(f"confirmed {document['section']} from {document['source']} into "
                  f"{document['graph']} ({document['written']}, mode {document['mode']})")

        self._json_call(
            lambda: graph_proposals.confirm(self.kwargs["section"], self.kwargs.get("source")),
            text, ensure=self._site_graph_context)

    def rg_nodes(self):
        """List nodes in resource graph"""
        self._ensure_initialized()
        self.rg_manager.list_nodes()

    def rg_node(self):
        """Show detailed node information"""
        self._ensure_initialized()
        hostname = self.kwargs["hostname"]
        self.rg_manager.show_node_details(hostname)

    def rg_filter(self):
        """Filter storage by device type"""
        self._ensure_initialized()
        dev_type = self.kwargs["dev_type"]
        self.rg_manager.filter_by_type(dev_type)

    def rg_load(self):
        """Load resource graph from file"""
        self._ensure_initialized()
        file_path = Path(self.kwargs["file_path"])
        self.rg_manager.load(file_path)

    def rg_builtins(self):
        """List exact builtin resource graph profiles."""
        self._ensure_initialized()
        for profile in self.rg_manager.list_builtins():
            print(profile)

    def rg_load_builtin(self):
        """Activate one exact builtin resource graph profile."""
        self._ensure_initialized()
        profile = self.kwargs["profile"]
        json_output = bool(self.kwargs.get("json", False))
        catalog = self.rg_manager.list_builtins()
        try:
            if json_output:
                with redirect_stdout(sys.stderr):
                    source, source_sha256 = self.rg_manager.load_builtin(profile)
            else:
                source, source_sha256 = self.rg_manager.load_builtin(profile)
        except BuiltinResourceGraphUnavailable:
            if not json_output:
                raise
            self._emit_builtin_resource_graph_result(
                profile=profile,
                action="unavailable",
                available=False,
                source=None,
                source_sha256=None,
                catalog=catalog,
            )
            return
        if json_output:
            self._emit_builtin_resource_graph_result(
                profile=profile,
                action="loaded",
                available=True,
                source=source,
                source_sha256=source_sha256,
                catalog=catalog,
            )
            return
        print(f"Activated builtin resource graph profile {profile} from {source}")

    @staticmethod
    def _emit_builtin_resource_graph_result(
        *,
        profile: str,
        action: str,
        available: bool,
        source: Path | None,
        source_sha256: str | None,
        catalog: list[str],
    ) -> None:
        """Emit one bounded result consumed by bootstrap clients."""
        result = json.dumps(
            {
                "schema_version": BUILTIN_RESOURCE_GRAPH_RESULT_SCHEMA,
                "profile": profile,
                "action": action,
                "available": available,
                "source": str(source) if source is not None else None,
                "source_sha256": source_sha256,
                "catalog": catalog,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(result.encode("utf-8")) > MAX_BUILTIN_RESOURCE_GRAPH_RESULT_BYTES:
            raise ValueError("builtin resource graph result exceeds its byte limit")
        print(result)

    def rg_path(self):
        """Show path to current resource graph file"""
        self._ensure_initialized()
        self.rg_manager.show_path()

    # Module management commands
    def mod_create(self):
        """Create a new module"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        if not mod_name:
            # Generate a unique module name or prompt user
            import time

            mod_name = f"module_{int(time.time())}"
            print(f"No module name provided, using: {mod_name}")
        self.module_manager.create_module(mod_name)

    def mod_cd(self):
        """Set current module"""
        self._ensure_initialized()
        mod_name = self.kwargs["mod_name"]
        self.module_manager.set_current_module(mod_name)

    def mod_prepend(self):
        """Prepend environment variables to module"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.prepend_env_vars(mod_name, self.remainder)

    def mod_setenv(self):
        """Set environment variables in module"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.set_env_vars(mod_name, self.remainder)

    def mod_destroy(self):
        """Destroy a module"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.destroy_module(mod_name)

    def mod_clear(self):
        """Clear module directory except src/"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.clear_module(mod_name)

    def mod_src(self):
        """Show module source directory"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        print(self.module_manager.get_module_src_dir(mod_name))

    def mod_root(self):
        """Show module root directory"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        print(self.module_manager.get_module_root_dir(mod_name))

    def mod_tcl(self):
        """Show module TCL file path"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        print(self.module_manager.get_module_tcl_path(mod_name))

    def mod_yaml(self):
        """Show module YAML file path"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        print(self.module_manager.get_module_yaml_path(mod_name))

    def mod_dir(self):
        """Show modules directory"""
        self._ensure_initialized()
        print(self.module_manager.modules_dir)

    def mod_list(self):
        """List all modules"""
        self._ensure_initialized()
        self.module_manager.list_modules()

    def mod_profile(self):
        """Build environment profile"""
        self._ensure_initialized()
        # Parse remainder arguments for m= and path= format
        method = "dotenv"  # default
        path = None

        if hasattr(self, "remainder") and self.remainder:
            for arg in self.remainder:
                if arg.startswith("m="):
                    method = arg[2:]
                elif arg.startswith("path="):
                    path = arg[5:]

        self.module_manager.build_profile_new(path, method)

    def mod_import(self):
        """Import module from command"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")

        if not hasattr(self, "remainder") or not self.remainder:
            raise ValueError(
                "No command provided. Usage: jarvis mod import <mod_name> <command>"
            )

        # Join remainder as the command to execute
        command = " ".join(self.remainder)
        self.module_manager.import_module(mod_name, command)

    def mod_update(self):
        """Update module using stored command"""
        self._ensure_initialized()
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.update_module(mod_name)

    def mod_build_profile(self):
        """Build environment profile"""
        self._ensure_initialized()
        method = self.kwargs.get("m", "dotenv")
        path = self.kwargs.get("path")
        self.module_manager.build_profile(path, method)

    def mod_dep_add(self):
        """Add a module dependency"""
        self._ensure_initialized()
        dep_name = self.kwargs["dep_name"]
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.add_dependency(mod_name, dep_name)

    def mod_dep_remove(self):
        """Remove a module dependency"""
        self._ensure_initialized()
        dep_name = self.kwargs["dep_name"]
        mod_name = self.kwargs.get("mod_name")
        self.module_manager.remove_dependency(mod_name, dep_name)

    def ppl_index_load(self):
        """Load a pipeline script from an index"""
        self._ensure_initialized()
        index_query = self.kwargs["index_query"]
        self.pipeline_index_manager.load_pipeline_from_index(index_query)

    def ppl_index_copy(self):
        """Copy a pipeline script from an index"""
        self._ensure_initialized()
        index_query = self.kwargs["index_query"]
        output = self.kwargs.get("output")
        self.pipeline_index_manager.copy_pipeline_from_index(index_query, output)

    def ppl_index_list(self):
        """List available pipeline scripts in indexes"""
        from jarvis_cd.util.logger import logger, Color

        self._ensure_initialized()
        repo_name = self.kwargs.get("repo_name")
        available_scripts = self.pipeline_index_manager.list_available_scripts(
            repo_name
        )

        if not available_scripts:
            print("No pipeline indexes found in any repositories.")
            return

        if repo_name:
            print(f"Available pipeline scripts in {repo_name}:")
        else:
            print("Available pipeline scripts:")

        for repo, entries in available_scripts.items():
            if repo_name and repo != repo_name:
                continue
            if not repo_name:
                print(f"  {repo}:")
            for entry in entries:
                indent = "  " if repo_name else "    "
                if entry["type"] == "file":
                    # Print files in default color
                    print(f"{indent}{entry['name']}")
                elif entry["type"] == "directory":
                    # Print directories in cyan color with (directory) label
                    logger.print(Color.CYAN, f"{indent}{entry['name']} (directory)")


def main():
    """Main entry point for jarvis CLI"""
    try:
        cli = JarvisCLI()
        cli.define_options()
        cli.parse(sys.argv[1:])
    except KeyboardInterrupt:
        print("\nOperation cancelled by user")
        sys.exit(1)
    except Exception as e:
        from jarvis_cd.core.issues import JarvisIssueError
        from jarvis_cd.core.spack_install import (
            BuildOutsideAllocation,
            InstallDecisionNeeded,
            InstallFailed,
        )

        if isinstance(e, InstallDecisionNeeded):
            print(f"Decision needed: {e}", file=sys.stderr)
            sys.exit(e.exit_code)
        if isinstance(e, BuildOutsideAllocation):
            print(f"Build refused: {e}", file=sys.stderr)
            sys.exit(e.exit_code)
        if isinstance(e, InstallFailed):
            if "+json" in sys.argv[1:] and not getattr(e, "already_reported", False):
                print(json.dumps(e.to_dict(), separators=(",", ":"), sort_keys=True,
                                 default=str))
            print(f"Install failed: {e}", file=sys.stderr)
            sys.exit(e.exit_code)
        if isinstance(e, JarvisIssueError):
            if "+json" in sys.argv[1:] and not getattr(e, "already_reported", False):
                print(json.dumps(e.to_dict(), separators=(",", ":"), sort_keys=True,
                                 default=str))
            print(f"Refused: {e}", file=sys.stderr)
            sys.exit(e.exit_code)
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
