"""One bounded event-loop owner for recorder process boundaries.

Also :func:`run_in_own_thread`, for a blocking call that a Stop may abandon,
:func:`exit_code_of`, which keeps such a call from delaying the exit of the process,
and :func:`run_command_coroutine`, for a command that ends on Ctrl+C.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, TypeVar

T = TypeVar("T")

# How long the process waits, at its exit, for calls a Stop left running.
OWN_CALL_GRACE_SECONDS = 1.0
_HARD_EXIT = os._exit
_own_threads: set[threading.Thread] = set()

# Each loop-owned finalizer (``shutdown_asyncgens``, then
# ``shutdown_default_executor``) gets this budget of its own. It is separate
# from the pending-task cancellation deadline: zero grace stays immediate for
# abandoned recorder work, while a clean loop can still close async generators
# and an unused executor without being converted into a failed process exit.
FINALIZER_TIMEOUT_SECONDS = 1.0


def run_bounded_event_loop(
    awaitable: Awaitable[T],
    *,
    cancel_timeout: float,
    hard_exit: Callable[[int], object],
    on_cleanup_failure: Callable[[], None],
) -> T | int:
    """Run *awaitable*, then tear the loop down within fixed deadlines.

    Teardown is a sequence of stages. The first stage that fails ends teardown:
    no later stage runs and no task gets another loop turn, because both
    callers' ``hard_exit`` is ``os._exit`` (nothing left unfinalized can outlive
    the process).

    1. **Pending tasks.** Every task still scheduled is cancelled and awaited
       for at most ``cancel_timeout`` seconds in total; tasks created by a
       cancellation handler inside that window are cancelled in turn within the
       same deadline. The stage fails when a task is still pending at the
       deadline, when the wait itself raises, or when tasks are pending and
       ``cancel_timeout <= 0`` (zero grace: no task gets another turn).
    2. **``shutdown_asyncgens``**, with its own ``FINALIZER_TIMEOUT_SECONDS``.
    3. **``shutdown_default_executor``**, with its own
       ``FINALIZER_TIMEOUT_SECONDS``. A slow but successful async-generator
       shutdown cannot consume this budget.

    4. **Settled.** After both finalizers succeed no task may remain pending: a
       finalizer can create work (an async generator's ``finally`` spawning a
       task), and that work must not be silently discarded by ``loop.close()``.
       A pending task fails this stage; it is not given another turn.
       Callbacks scheduled with ``call_later``/``call_at`` are not tasks and are
       discarded by ``loop.close()``.

    A finalizer fails when it raises, when running it raises, or when it is
    still pending at its deadline (it is then cancelled, never given another
    turn).

    =================================  ==================  ==================
    Stage 1 / 2 / 3 outcome            turns after fail     result
    =================================  ==================  ==================
    no pending, ok, ok                 n/a                  awaitable result
    all settle in grace, ok, ok        n/a                  awaitable result
    survivor / wait raises / zero      none; 2-3 skipped    fail
      grace with pending, *, *
    clean, fails or times out, *       none; 3 skipped      fail
    clean, ok, fails or times out      none                 fail
    clean, ok, ok, task left pending   none                 fail
    =================================  ==================  ==================

    "fail" means ``on_cleanup_failure()``, then ``hard_exit(1)``, then return
    1; the awaitable's own result or exception is superseded. On success the
    awaitable's exception is re-raised or its result returned, so a clean run
    is never converted into rc=1. Worst-case teardown time before
    ``hard_exit``: ``cancel_timeout + 2 * FINALIZER_TIMEOUT_SECONDS`` (plus the
    duration of any single blocking, non-awaiting step already running).

    A call left behind by :func:`run_in_own_thread` is no stage: it neither delays
    nor fails this teardown. :func:`exit_code_of` handles it at the end of the
    process:

    ===========================  ===============================================
    call when the entrypoint     how the process ends
    returns (or raises)
    ===========================  ===============================================
    none, or it returns within   as without the call: the entrypoint's exit code
      the grace                  or exception
    still running                hard exit with that same code (an exception: its
                                 traceback, then 1), ``OWN_CALL_GRACE_SECONDS``
                                 later
    ===========================  ===============================================
    """
    loop = asyncio.new_event_loop()
    # asyncio looks names up in the default executor. A lookup can take as long as the
    # network does, and a Stop in that time would fail stage 3.
    loop.getaddrinfo = _getaddrinfo
    asyncio.set_event_loop(loop)
    result: T | None = None
    failure: tuple[BaseException, object] | None = None
    cleanup_failed = False
    try:
        result = loop.run_until_complete(awaitable)
    except BaseException as exc:
        failure = (exc, exc.__traceback__)
    finally:
        try:
            cleanup_failed = not (
                _cancel_pending_tasks(loop, max(0.0, cancel_timeout))
                and _run_finalizer(loop, loop.shutdown_asyncgens())
                and _run_finalizer(loop, loop.shutdown_default_executor())
                and _no_pending_tasks(loop)
            )
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    if cleanup_failed:
        on_cleanup_failure()
        hard_exit(1)
        return 1
    if failure is not None:
        exc, traceback = failure
        raise exc.with_traceback(traceback)  # type: ignore[arg-type]
    return result  # type: ignore[return-value]


def _cancel_pending_tasks(loop: asyncio.AbstractEventLoop, grace: float) -> bool:
    """Cancel every task within *grace* seconds; False when any is abandoned."""
    pending = asyncio.all_tasks(loop)
    if not pending:
        return True
    for task in pending:
        task.cancel()
    if grace <= 0:
        return False
    deadline = loop.time() + grace
    while pending:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        try:
            _done, survivors = loop.run_until_complete(
                asyncio.wait(pending, timeout=remaining)
            )
        except BaseException:
            return False
        if survivors:
            return False
        # A cancellation handler may have scheduled new work; it shares the
        # same deadline rather than receiving turns during finalization.
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
    return True


def _no_pending_tasks(loop: asyncio.AbstractEventLoop) -> bool:
    """True when finalization left no task scheduled (stage 4)."""
    return not asyncio.all_tasks(loop)


def _run_finalizer(
    loop: asyncio.AbstractEventLoop, finalizer: Awaitable[object]
) -> bool:
    """Run one loop finalizer within its own budget; False on any failure."""
    budget = FINALIZER_TIMEOUT_SECONDS
    if budget <= 0:
        if inspect.iscoroutine(finalizer):
            finalizer.close()
        return False
    task = loop.create_task(finalizer)
    try:
        done, _pending = loop.run_until_complete(asyncio.wait({task}, timeout=budget))
    except BaseException:
        return False
    if task not in done:
        task.cancel()
        return False
    try:
        task.result()
    except BaseException:
        return False
    return True


async def run_in_own_thread(function: Callable[..., T], *args, **kwargs) -> T:
    """Call ``function`` in a thread of its own, not the loop's default executor.

    As with ``asyncio.to_thread``, a cancelled wait leaves the call running. The
    difference is at exit: a call still running in the default executor fails stage 3
    of :func:`run_bounded_event_loop` (rc 1), so a Stop during a slow model load
    would read as a failure. The process must end through :func:`exit_code_of`.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def settle(ok: bool, value) -> None:
        if future.done():  # the wait was cancelled
            return
        if ok:
            future.set_result(value)
        else:
            future.set_exception(value)

    def run() -> None:
        try:
            outcome = (True, function(*args, **kwargs))
        except BaseException as exc:
            outcome = (False, exc)
        _own_threads.discard(threading.current_thread())
        # The loop may have closed meanwhile: nobody waits for the outcome then.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, *outcome)

    # A daemon, so that a process that does not end through exit_code_of still ends:
    # the interpreter waits for any other thread.
    thread = threading.Thread(
        target=run, name=f"onoats-{getattr(function, '__name__', 'call')}", daemon=True
    )
    _own_threads.add(thread)
    thread.start()
    return await future


def run_command_coroutine(make: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """``asyncio.run(make())`` for a command that Ctrl+C ends with one line.

    ``asyncio.run`` takes care of an interrupt only once its task is set up. Before
    that (about 0.1 ms, measured) the interrupt is raised inside asyncio's own code, or
    cancels the task without being counted. Python then adds to the command's one line
    a "was never awaited" warning, a traceback from the half-built loop or "Task was
    destroyed", or the command ends with a ``CancelledError``. The same can happen while
    asyncio closes its loop at the end. So SIGINT is handled here, from before the loop
    is built until after it is closed:

    ===========================  ================================================
    interrupt                    what it does
    ===========================  ================================================
    the first one, before the    noted; ``make`` is not called
      coroutine starts
    the first one, while the     noted; cancels the coroutine, which can take its
      coroutine runs             first step before the cancel arrives
    the first one, after the     noted; asyncio closes its loop first
      coroutine has ended
    a later one, at any time     KeyboardInterrupt at once, so that a setup or a
                                 cleanup that hangs can be ended
    ===========================  ================================================

    After a noted interrupt this function always raises KeyboardInterrupt, whatever the
    coroutine or asyncio returned or raised. Python's own handler is back whenever
    control leaves this function. Outside the main thread, or if SIGINT has another
    handler, nothing is handled here.

    A third interrupt can leave ``asyncio.run`` while the coroutine still waits. The
    close then runs its cleanup, which fails at its first use of the loop. That error
    is dropped: it would take the place of the interrupt and read as a failed command.
    """
    task: asyncio.Task | None = None
    interrupts = 0

    def on_sigint(_signum, _frame) -> None:
        nonlocal interrupts
        interrupts += 1
        if interrupts > 1:
            # First: the exception can come up in the cleanup below and skip its restore.
            signal.signal(signal.SIGINT, signal.default_int_handler)
            raise KeyboardInterrupt
        if task is not None and not task.done():
            task.cancel()
            # The loop can be waiting in select().
            task.get_loop().call_soon_threadsafe(lambda: None)

    async def started() -> T:
        nonlocal task
        task = asyncio.current_task()
        if interrupts:
            raise asyncio.CancelledError
        return await make()

    owns_sigint = (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    )
    coroutine = None
    try:
        try:
            if owns_sigint:
                signal.signal(signal.SIGINT, on_sigint)
            coroutine = started()
            result = asyncio.run(coroutine)
        finally:
            try:
                if coroutine is not None:
                    with contextlib.suppress(Exception):
                        coroutine.close()
            finally:
                # Python drops an interrupt that is raised while an object is freed, and
                # freeing the task and its loop runs asyncio's code. So before the
                # restore.
                task = None
                if owns_sigint:
                    signal.signal(signal.SIGINT, signal.default_int_handler)
    except BaseException:
        if not interrupts:
            raise
    # Not in the except block: the dropped error would stay attached, and a half-built
    # loop in its traceback prints one of its own when it is freed.
    if interrupts:
        raise KeyboardInterrupt
    return result


def own_calls() -> frozenset[threading.Thread]:
    """The threads of the calls from :func:`run_in_own_thread` that still run."""
    return frozenset(_own_threads)


async def _getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
    return await run_in_own_thread(
        socket.getaddrinfo, host, port, family, type, proto, flags
    )


def exit_code_of(entrypoint: Callable[[], int]) -> int:
    """``entrypoint()``, for the last call of a process that may record.

    A daemon thread in native code can abort the interpreter's own shutdown: a Stop
    during an MLX call ended with SIGABRT (rc 134) in 1 of 45 runs. So when a call
    from :func:`run_in_own_thread` is still running, the process ends here instead,
    with the exit code it would have had. See the table in
    :func:`run_bounded_event_loop`. A stop signal in the grace changes nothing: the
    process is on its way out, and its exit code is known.
    """
    failure = None
    try:
        code = entrypoint()
    except Exception as exc:
        failure, code = exc, 1
    if _own_threads:
        with _stop_signals_ignored():
            if _own_calls_still_run():
                if failure is not None:
                    sys.excepthook(type(failure), failure, failure.__traceback__)
                _flush_output()
                _HARD_EXIT(code)
    if failure is not None:
        raise failure
    return code


@contextlib.contextmanager
def _stop_signals_ignored():
    if threading.current_thread() is not threading.main_thread():
        yield  # only the main thread may set a handler
        return
    previous = {
        sig: signal.signal(sig, signal.SIG_IGN)
        for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            # None: a handler that was not set from Python.
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def _own_calls_still_run() -> bool:
    deadline = time.monotonic() + OWN_CALL_GRACE_SECONDS
    for thread in list(_own_threads):
        thread.join(max(0.0, deadline - time.monotonic()))
    return bool(_own_threads)


def _flush_output() -> None:
    from loguru import logger

    logger.complete()
    for stream in (sys.stdout, sys.stderr):
        # None without a console; closed, or a pipe whose reader is gone.
        with contextlib.suppress(AttributeError, OSError, ValueError):
            stream.flush()
