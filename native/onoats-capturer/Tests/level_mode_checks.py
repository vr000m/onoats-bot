"""Exits, cadence and sockets of the capturer's level-only mode, against stub sides."""

import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HARNESS = sys.argv[1]


def start(mic, system, before=20, after=20):
    return subprocess.Popen(
        [HARNESS, mic, system, str(before), str(after)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def lines_and_limit():
    child = start("0.5", "failed", after=2)
    out, _ = child.communicate(timeout=10)
    lines = out.splitlines()
    check(child.returncode == 0, f"the 30 s limit exits {child.returncode}")
    check(15 <= len(lines) <= 21, f"{len(lines)} lines in 2 s")
    check(
        all(re.fullmatch(r"LEVEL 0\.5000 failed", line) for line in lines), str(lines)
    )


def a_late_microphone_is_heard():
    child = start("late", "0.5", after=2)
    out, _ = child.communicate(timeout=10)
    words = [line.split()[1] for line in out.splitlines()]
    late = words.index("0.5000")
    check(late > 0 and set(words[:late]) == {"failed"}, str(words))
    check("failed" not in words[late:], str(words))


def signals_end_it():
    for number in (signal.SIGTERM, signal.SIGINT):
        child = start("0.5", "refused")
        check(child.stdout.readline().startswith("LEVEL "), "no first line")
        child.send_signal(number)
        check(child.wait(timeout=3) == 0, f"signal {number} exits {child.returncode}")


def signals_end_a_blocked_start():
    for sides in (("blocks", "0.5"), ("0.5", "blocks")):
        child = start(*sides)
        time.sleep(1)
        child.send_signal(signal.SIGTERM)
        out, _ = child.communicate(timeout=3)
        check(child.returncode == 0, f"{sides}: SIGTERM exits {child.returncode}")
        check(out == "", f"{sides}: a line before both sides answered: {out!r}")


def limit_before_the_first_line():
    child = start("0.5", "blocks", before=1)
    out, _ = child.communicate(timeout=5)
    check(child.returncode == 13 and out == "", f"{child.returncode} {out!r}")


def the_app_is_killed_while_a_prompt_is_open():
    app = subprocess.Popen(
        ["/bin/sh", "-c", '"$0" 0.5 blocks 20 20 & echo $!; wait', HARNESS],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    pid = int(app.stdout.readline())
    time.sleep(1)
    os.kill(pid, 0)
    app.kill()
    app.wait()
    # The pipe closes when the last process that holds it is gone.
    started = time.monotonic()
    app.stdout.read()
    took = time.monotonic() - started
    check(took < 3, f"it went on for {took:.1f} s without its app")


def closed_output():
    child = start("0.5", "0.5")
    child.stdout.readline()
    child.stdout.close()
    check(child.wait(timeout=3) == 12, f"a closed output exits {child.returncode}")


def no_socket():
    child = start("0.5", "0.5")
    try:
        child.stdout.readline()
        found = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(child.pid), "-F", "t"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        kinds = {line[1:] for line in found if line.startswith("t")}
        check("PIPE" in kinds, f"lsof saw nothing useful: {kinds}")
        check(not kinds & {"unix", "IPv4", "IPv6", "sock"}, f"a socket: {kinds}")
    finally:
        child.terminate()
        child.wait(timeout=3)


CASES = [
    lines_and_limit,
    a_late_microphone_is_heard,
    signals_end_it,
    signals_end_a_blocked_start,
    limit_before_the_first_line,
    the_app_is_killed_while_a_prompt_is_open,
    closed_output,
    no_socket,
]
with ThreadPoolExecutor() as pool:
    for case, result in [(case, pool.submit(case)) for case in CASES]:
        result.result()
        print(f"PASS: level-only mode, {case.__name__.replace('_', ' ')}")
