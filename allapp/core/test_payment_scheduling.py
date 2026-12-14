"""Exercise the installed flock options without starting Docker or calling a payment provider."""

import fcntl
import shlex
import subprocess
import sys
from configparser import ConfigParser
from contextlib import ExitStack
from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
JOBS = ("expire", "reconcile")


def unit(job, kind):
    config = ConfigParser(interpolation=None)
    config.read(UNITS / f"wms-sale-mini-{job}.{kind}")
    return config[kind.capitalize()]


def lock_command(job, lock_path):
    args = shlex.split(unit(job, "service")["ExecStart"])
    assert args[0] == "/usr/bin/flock"
    assert args[-1] == "sale-mini-" + job
    lock = args.index("/usr/bin/docker") - 1
    assert args[lock] == "/run/lock/wms-sale-mini-payments.lock"
    return [*args[:lock], str(lock_path)]


def test_overlapping_payment_jobs_queue_and_complete_once_each(tmp_path):
    path = tmp_path / "payments.lock"
    # Persisted timers can both fire at boot even with staggered schedules.
    work = """
import sys, time
print('start', sys.argv[1], flush=True)
time.sleep(0.15)
print('end', sys.argv[1], flush=True)
"""
    log = tmp_path / "work"
    with ExitStack() as stack, log.open("w") as stream, path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        children = []
        for job in JOBS:
            command = [*lock_command(job, path), sys.executable, "-c", work, job]
            proc = stack.enter_context(
                subprocess.Popen(command, stdout=stream, stderr=subprocess.PIPE, text=True)
            )
            stack.callback(proc.kill)
            children.append(proc)
        for proc in children:
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.2)
        assert not log.read_text()
        fcntl.flock(held, fcntl.LOCK_UN)
        for proc in children:
            _, error = proc.communicate(timeout=10)
            assert proc.returncode == 0, error
    work_log = [
        line for line in log.read_text().splitlines() if line.startswith(("start ", "end "))
    ]
    assert work_log in (
        ["start expire", "end expire", "start reconcile", "end reconcile"],
        ["start reconcile", "end reconcile", "start expire", "end expire"],
    )


@pytest.mark.parametrize("job", JOBS)
def test_payment_lock_timeout_is_visible_and_next_invocation_can_retry(tmp_path, job):
    path = tmp_path / "payments.lock"
    command = lock_command(job, path)
    index = command.index("--timeout") + 1
    assert 60 <= int(command[index]) < 300
    command[index] = "0.1"
    with path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert subprocess.run([*command, "/bin/true"], timeout=3).returncode == 75
    assert subprocess.run([*command, "/bin/true"], timeout=3).returncode == 0
    assert subprocess.run([*command, "/bin/false"], timeout=3).returncode == 1
    service = unit(job, "service")
    assert "SuccessExitStatus" not in service
    assert service["Type"] == "oneshot"
    assert service["ExecStartPost"].endswith(f"/{job}.last-success")


def test_persistent_timers_are_staggered():
    assert unit("expire", "timer")["OnCalendar"] == "*-*-* *:*:00"
    assert unit("reconcile", "timer")["OnCalendar"] == "*-*-* *:0/5:30"
    for job in JOBS:
        timer = unit(job, "timer")
        assert timer.getboolean("Persistent")
        assert timer["Unit"] == f"wms-sale-mini-{job}.service"
