"""How the scheduler itself says a job ended (``jarvis.scheduler.end.v1``)."""
from jarvis_cd.core.scheduler import SCHEDULER_END_SCHEMA, scheduler_end

SQUEUE = (
    "ARRAY_JOB_ID        ST    REASON              \n"
    "30381               TO    TimeLimit           \n"
    "30383               CA    None                \n"
    "30384               R     None                \n"
)


def test_slurm_time_limit_keeps_the_schedulers_own_codes():
    end = scheduler_end("slurm", "30381", SQUEUE, "FAILED", "The job exhausted its time limit.")
    assert end == {
        "schema_version": SCHEDULER_END_SCHEMA,
        "provider": "slurm",
        "native_id": "30381",
        "native_state": "TO",
        "native_reason": "TimeLimit",
        "cause": "time_limit",
        "said": "The job exhausted its time limit.",
        "basis": "queue",
    }


def test_slurm_cancel_has_no_reason_and_a_running_job_has_no_end():
    assert scheduler_end("slurm", "30383", SQUEUE, "CANCELED", None)["cause"] == "cancelled"
    assert scheduler_end("slurm", "30383", SQUEUE, "CANCELED", None)["native_reason"] is None
    assert scheduler_end("slurm", "30384", SQUEUE, "ACTIVE", None) is None


def test_other_schedulers_give_psij_state():
    end = scheduler_end("pbs", "7", "", "CANCELED", "canceled by user")
    assert (end["native_state"], end["cause"]) == ("CANCELED", "cancelled")
    assert scheduler_end("pbs", "7", "", "ACTIVE", None) is None
