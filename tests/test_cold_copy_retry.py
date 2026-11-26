"""The sequence writes a failed Cold Copy day once more, and only once its array is over (#73).

On 2026-11-04 run_year_rebuild.sh took April's array for gone from the queue while
its 30 tasks were running (`squeue -h -j` came back empty, once), and every day of
the month looked failed: their last ledger token was the CC_INCOMPLETE the relay
outage of 2026-11-03 had left. A second array wrote the same days beside the first,
each pair spoiling the other's .partial files ("Permission denied", "No such file"),
and the whole month ended CC_RETRY_EXHAUSTED.

Two functions decide it now, extracted from between their markers and run here as the
sequence runs them: cc_array_done (sacct, every task in a final state; a failed query
is not an answer, it is "unknown") and cc_failed_days (only what was written since the
array was submitted counts, and a day with no outcome since -- its task killed before
writing any -- counts as failed).
"""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
SEQUENCE = ROOT / "hpc" / "run_year_rebuild.sh"
BEGIN = "# --- cold copy retry (extracted by tests/test_cold_copy_retry.py; keep the markers) ---"
END = "# --- end cold copy retry ---"


def retry_functions():
    text = SEQUENCE.read_text()
    assert BEGIN in text and END in text, "the cold-copy-retry markers are gone from run_year_rebuild.sh"
    return text[text.index(BEGIN):text.index(END)]


def run(tmp_path, call, env=None):
    """`call` in bash under the sequence's options, with the retry functions defined."""
    script = f"set -uo pipefail\nPATH={tmp_path / 'bin'}:$PATH\n{retry_functions()}\n{call}"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                         env={"PATH": "/usr/bin:/bin", **(env or {})})
    return out


def fake_sacct(tmp_path, states, status=0):
    """A sacct that prints one task state per line (as `-n -X -P -o State` does), or fails."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    body = "".join(f"echo '{s}'\n" for s in states)
    (bin_dir / "sacct").write_text(f"#!/bin/bash\n{body}exit {status}\n")
    (bin_dir / "sacct").chmod(0o755)


def done(tmp_path, states, status=0):
    fake_sacct(tmp_path, states, status)
    out = run(tmp_path, "cc_array_done 63524714; echo $?").stdout.strip()
    return {"0": "done", "1": "running", "2": "unknown"}[out]


def test_an_array_with_a_task_still_running_is_not_done(tmp_path):
    assert done(tmp_path, ["COMPLETED", "RUNNING", "PENDING"]) == "running"


def test_an_array_whose_tasks_all_ended_is_done(tmp_path):
    assert done(tmp_path, ["COMPLETED", "FAILED", "CANCELLED by 0", "OUT_OF_MEMORY",
                           "TIMEOUT", "NODE_FAIL", "REVOKED", "SPECIAL_EXIT"]) == "done"


def test_a_failed_or_empty_answer_is_unknown_not_done(tmp_path):
    # What happened to April: the query answered nothing, and nothing is not "gone". Unknown
    # is its own answer, so the sequence can give up on an array no query ever sees again.
    assert done(tmp_path, [], status=1) == "unknown"
    assert done(tmp_path, []) == "unknown"


def ledger_and_checksums(tmp_path, lines, delivered=()):
    """The Cold Copy ledger with `lines` (ts, day, token), and checksum files for `delivered`."""
    log = tmp_path / "cold_copy_status.log"
    log.write_text("".join(f"{ts} | {day} | {tok} | detail\n" for ts, day, tok in lines))
    sums = tmp_path / "cold_copy" / "_checksums"
    sums.mkdir(parents=True)
    for day in delivered:
        (sums / f"{day}.sha256").write_text("x\n")
    return {"CC_STATUS_LOG": str(log), "COLD_COPY_DIR": str(tmp_path / "cold_copy")}


def failed(tmp_path, env, since="2026-11-04T17:10:58Z"):
    out = run(tmp_path, f"cc_failed_days 2018-04-01 2018-04-05 {since}", env)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_a_token_from_before_the_array_does_not_decide_its_day(tmp_path):
    # The relay outage's CC_INCOMPLETE of 2026-11-03, left in the ledger, says nothing of
    # the array of 2026-11-04: 2018-04-02 was lost whole in this one, by decision, and is
    # not written again; 2018-04-03 was written.
    env = ledger_and_checksums(tmp_path, [
        ("2026-11-03T09:58:25Z", "2018-04-02", "CC_INCOMPLETE"),
        ("2026-11-04T19:00:00Z", "2018-04-02", "CC_WHOLLY_LOST"),
        ("2026-11-03T09:58:25Z", "2018-04-03", "CC_INCOMPLETE"),
        ("2026-11-04T19:00:00Z", "2018-04-03", "CC_CHECKED"),
    ], delivered=["2018-04-01", "2018-04-04", "2018-04-05"])
    assert failed(tmp_path, env) == ""


def test_a_day_whose_task_left_nothing_since_the_array_is_written_again(tmp_path):
    # A task SLURM killed before it wrote a token (TIMEOUT, NODE_FAIL, scancel): only the
    # stale token of 2026-11-03 is there, and the day must not be dropped in silence.
    env = ledger_and_checksums(tmp_path, [
        ("2026-11-03T09:58:25Z", "2018-04-02", "CC_INCOMPLETE"),
    ], delivered=["2018-04-01", "2018-04-03", "2018-04-04", "2018-04-05"])
    assert failed(tmp_path, env) == "1"


def test_a_day_that_failed_in_this_array_is_written_again(tmp_path):
    # Indices are days from the first: 2018-04-02 is task 1, 2018-04-05 task 4.
    env = ledger_and_checksums(tmp_path, [
        ("2026-11-03T09:58:25Z", "2018-04-02", "CC_INCOMPLETE"),
        ("2026-11-04T19:14:01Z", "2018-04-02", "CC_ERROR"),
        ("2026-11-04T21:00:00Z", "2018-04-05", "CC_INCOMPLETE"),
        ("2026-11-04T21:30:00Z", "2018-04-03", "CC_WRITTEN"),
    ], delivered=["2018-04-01", "2018-04-03", "2018-04-04"])
    assert failed(tmp_path, env) == "1,4"


def test_a_delivered_day_is_never_written_again(tmp_path):
    # 2018-04-02 failed once in this array and was delivered by a later task: its
    # checksum file is the truth, whatever the ledger said before.
    env = ledger_and_checksums(tmp_path, [("2026-11-04T19:14:01Z", "2018-04-02", "CC_ERROR")],
                               delivered=["2018-04-01", "2018-04-02", "2018-04-03",
                                          "2018-04-04", "2018-04-05"])
    assert failed(tmp_path, env) == ""


# An array of the phase already in the queue is adopted, never doubled (2026-11-17). A
# sequence relaunched while the previous one's array still runs reaches that phase and
# used to submit a second array over the same days -- April 2018 again, written twice at
# once. cc_live_array answers "<job> <submitted, UTC>" of a live `cc_<label>` array.
def fake_squeue(tmp_path, lines, status=0):
    """A squeue that prints `lines` whatever it is asked, and reports TZ, or fails."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    body = "".join(f"echo '{l}'\n" for l in lines)
    (bin_dir / "squeue").write_text(f'#!/bin/bash\necho "$TZ $*" >> {tmp_path}/squeue.args\n'
                                    f"{body}exit {status}\n")
    (bin_dir / "squeue").chmod(0o755)


def live(tmp_path, lines, status=0):
    fake_squeue(tmp_path, lines, status)
    out = run(tmp_path, 'cc_live_array r20_11; echo "rc=$?"', env={"USER": "me"}).stdout.split("\n")
    return [l for l in out if l]


def test_a_running_array_of_the_phase_is_found_with_its_submission_time(tmp_path):
    # one line per task, as squeue prints an array that has started
    out = live(tmp_path, ["64652763 2026-11-17T07:10:31"] * 3)
    assert out == ["64652763 2026-11-17T07:10:31Z", "rc=0"]
    args = (tmp_path / "squeue.args").read_text()
    assert args.startswith("UTC ") and "cc_r20_11" in args and "-u me" in args


def test_no_array_of_the_phase_means_submit(tmp_path):
    assert live(tmp_path, []) == ["rc=1"]


def test_a_failed_query_is_unknown_not_none(tmp_path):
    assert live(tmp_path, [], status=1) == ["rc=2"]


# A day missing a wrfout is fetched again before it is written once more (#75). Three
# times in the 2019-2025 campaign one file of a phase arrived 0 B while the rest came
# whole; the day ended CC_INCOMPLETE, its retry was submitted with nothing fetched, failed
# again within seconds and waited for a person (CC_RETRY_EXHAUSTED) -- while the same file
# arrived whole when fetched by hand hours later.
def defined(*names):
    """Functions of the sequence outside the retry markers, by name, as written there."""
    lines = SEQUENCE.read_text().splitlines()
    out = []
    for name in names:
        start = lines.index(f"{name}() {{")
        end = start + lines[start:].index("}")
        out += lines[start:end + 1]
    return "\n".join(out)


def sequence_poll(tmp_path, env, calls, chain_log=None):
    """cc_retry_failed then cc_refetch_poll, as one cc_sweep runs them, over the array of
    2018-04-01..05 submitted at 17:10:58Z. The chain launcher and sbatch are recorded,
    not run; `calls` is the bash run before the poll."""
    fake_sacct(tmp_path, ["COMPLETED"] * 5)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    fakes = f"""
log() {{ echo "LOG $*" >> {tmp_path}/calls; }}
launch_chain() {{ echo "LAUNCH $*" >> {tmp_path}/calls; touch "$3"; echo 1; }}
cc_submit_array() {{ echo "SUBMIT $*" >> {tmp_path}/calls; }}
chain_log_says() {{ tail -c "+$2" "$1" | grep -F -- "$3" > /dev/null; }}
{defined("dl_args")}
STAGING_DIR=/s COLD_COPY=true COLD_COPY_DIR={env["COLD_COPY_DIR"]} CC_FIRST_DAY=2018-01-01
CC_LAST_DAY=2018-12-31 COLD_COPY_DAY=/ccd FETCH_PARALLEL=6 MAX_QUEUED=48 LOG_DIR={log_dir}
DEAD_MINUTES=60
CC_ARRAYS=("r18_04 2018-04-01 2018-04-05 63524714 0 2026-11-04T17:10:58Z")
"""
    out = run(tmp_path, fakes + calls, env)
    assert out.returncode == 0, out.stderr
    path = tmp_path / "calls"
    return path.read_text().splitlines() if path.exists() else []


def test_a_day_missing_a_wrfout_is_fetched_again_not_written_again_yet(tmp_path):
    env = ledger_and_checksums(tmp_path, [
        ("2026-11-04T21:00:00Z", "2018-04-02", "CC_INCOMPLETE"),
        ("2026-11-04T21:00:00Z", "2018-04-04", "CC_INCOMPLETE"),
    ], delivered=["2018-04-01", "2018-04-03", "2018-04-05"])
    calls = sequence_poll(tmp_path, env, "cc_retry_failed; cc_refetch_poll")
    launches = [c for c in calls if c.startswith("LAUNCH")]
    assert len(launches) == 1, calls
    launch = launches[0].split()
    # its own chain, over the failed days only, at 2 streams beside the next phase's 6
    assert launch[1:3] == ["download", "r18_04_rf"]
    assert "window.start_date=2018-04-02" in launch and "window.start_hour=0" in launch
    assert "window.end_date=2018-04-04" in launch and "window.end_hour=23" in launch
    assert "batch.fetch_parallel=2" in launch
    assert any(a.endswith("rebuild_r18_04_rf_dl_driver.log") for a in launch)
    assert any(a.startswith("paths.stop_flag=") and a.endswith("rebuild_r18_04_rf_dl.stop") for a in launch)
    assert not [c for c in calls if c.startswith("SUBMIT")], calls


def missing_two(tmp_path):
    return ledger_and_checksums(tmp_path, [
        ("2026-11-04T21:00:00Z", "2018-04-02", "CC_INCOMPLETE"),
        ("2026-11-04T21:00:00Z", "2018-04-04", "CC_INCOMPLETE"),
    ], delivered=["2018-04-01", "2018-04-03", "2018-04-05"])


def test_the_days_are_written_once_more_when_their_chain_has_ended_and_only_then(tmp_path):
    env = missing_two(tmp_path)
    dlog = tmp_path / "logs" / "rebuild_r18_04_rf_dl_driver.log"
    polls = """
cc_retry_failed; cc_refetch_poll
echo POLL1 >> {t}/calls
echo '  [2018-04-04T10] fetched (download-only: no convert, wrfout kept).' >> {d}
cc_retry_failed; cc_refetch_poll
echo POLL2 >> {t}/calls
echo 'Window complete (reached backward edge).' >> {d}
cc_retry_failed; cc_refetch_poll
echo POLL3 >> {t}/calls
cc_retry_failed; cc_refetch_poll
""".format(t=tmp_path, d=dlog)
    calls = sequence_poll(tmp_path, env, polls)
    submits = [(c, calls.index(c)) for c in calls if c.startswith("SUBMIT")]
    # one retry, of tasks 1 and 3 (2018-04-02, 04-04), after the chain said it was done
    assert [c for c, _ in submits] == ["SUBMIT r18_04 2018-04-01 2018-04-05 1,3"], calls
    assert calls.index("POLL2") < submits[0][1] < calls.index("POLL3")
    assert len([c for c in calls if c.startswith("LAUNCH")]) == 1


def test_a_chain_gone_silent_does_not_hold_the_retry_for_ever(tmp_path):
    env = missing_two(tmp_path)
    dlog = tmp_path / "logs" / "rebuild_r18_04_rf_dl_driver.log"
    calls = sequence_poll(tmp_path, env, f"""
cc_retry_failed; cc_refetch_poll
touch -d '2 hours ago' {dlog}
cc_refetch_poll
""")
    assert [c for c in calls if c.startswith("SUBMIT")] == ["SUBMIT r18_04 2018-04-01 2018-04-05 1,3"]


def test_a_day_whose_task_failed_with_nothing_missing_is_written_again_at_once(tmp_path):
    env = ledger_and_checksums(tmp_path, [("2026-11-04T19:14:01Z", "2018-04-02", "CC_ERROR")],
                               delivered=["2018-04-01", "2018-04-03", "2018-04-04", "2018-04-05"])
    calls = sequence_poll(tmp_path, env, "cc_retry_failed; cc_refetch_poll")
    assert not [c for c in calls if c.startswith("LAUNCH")], calls
    assert [c for c in calls if c.startswith("SUBMIT")] == ["SUBMIT r18_04 2018-04-01 2018-04-05 1"]


def test_a_retry_missing_its_wrfout_again_waits_for_a_person_with_no_new_fetch(tmp_path):
    env = missing_two(tmp_path)
    calls = sequence_poll(tmp_path, env, """
CC_ARRAYS=("r18_04 2018-04-01 2018-04-05 63524799 1 2026-11-04T17:10:58Z")
cc_retry_failed; cc_refetch_poll
""")
    assert not [c for c in calls if c.startswith(("LAUNCH", "SUBMIT"))], calls
    assert any("CC_RETRY_EXHAUSTED | r18_04: tasks 1,3" in c for c in calls), calls
