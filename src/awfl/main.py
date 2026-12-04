import os
import sys
import asyncio
import signal
import contextlib
from prompt_toolkit import PromptSession, print_formatted_text
from prompt_toolkit.patch_stdout import patch_stdout
import shlex

import awfl.utils as wf_utils
from awfl.auth import ensure_active_account
from awfl.response_handler import set_session, get_latest_status, get_session
from awfl.consumer.live_responses import LiveResponses
from awfl.utils import log_lines, log_unique, trigger_workflow
from awfl.commands import handle_command
from awfl.consumer import consume_events_sse
from awfl.state import set_workflow_env_suffix, get_active_workflow, normalize_workflow, DEFAULT_WORKFLOW


def _compute_session_workflow_name() -> str:
    override = os.environ.get("ASSISTANT_WORKFLOW")
    if override:
        return normalize_workflow(override)
    active_wf = normalize_workflow(get_active_workflow() or DEFAULT_WORKFLOW)
    return active_wf


def _dev_cleanup():
    """Attempt to shut down dev resources (watcher, docker compose, ngrok)."""
    try:
        from awfl.cmds.dev.subcommands.stop import stop_dev
        stop_dev([])
    except Exception:
        # Best-effort cleanup
        pass


def _rprompt():
    # Dynamic right-side status: updates when the app is invalidated
    status, _err = get_latest_status()
    return f"({status})" if status else ""


async def _refresh_prompt_task(session: PromptSession):
    # Periodically invalidate the UI so rprompt reflects current status during idle
    while True:
        await asyncio.sleep(0.5)
        try:
            session.app.invalidate()
        except Exception:
            pass


def _argv_positionals() -> list[str]:
    return [a for a in sys.argv[1:] if a and not a.startswith("-")]


def _argv_all() -> list[str]:
    return sys.argv[1:]


def _process_run_alias_from_argv() -> None:
    """Recognize 'run'|'headless'|'remote' as a pre-parsed long-running alias.
    Sets AWFL_NO_REPL=1 and optionally stores a bootstrap command (remaining args)
    then clears argv so normal startup-cmd routing is skipped.
    """
    pos = _argv_positionals()
    if not pos:
        return
    first = pos[0].lower()
    if first in ("run", "headless", "remote"):
        os.environ["AWFL_NO_REPL"] = "1"
        # If there are tokens after the alias, treat them as a bootstrap command
        try:
            # Find index of the first positional in the real argv to preserve flags ordering if ever needed
            first_index = next(i for i, a in enumerate(sys.argv[1:], start=1) if a and not a.startswith('-'))
        except StopIteration:
            first_index = 1
        remainder = sys.argv[first_index + 1 :]
        if remainder:
            try:
                os.environ["AWFL_BOOTSTRAP_CMD"] = shlex.join(remainder)
            except Exception:
                os.environ["AWFL_BOOTSTRAP_CMD"] = " ".join(remainder)
        # Clear argv so downstream parsing doesn't re-handle these tokens
        sys.argv = [sys.argv[0]]


def _init_env_mode_from_argv():
    # Detect "awfl dev" (or python cli/main.py dev). Default is prod (no suffix)
    args = _argv_positionals()
    is_dev = len(args) > 0 and args[0].lower() == "dev"
    if is_dev:
        # Child processes and utils will read WORKFLOW_ENV
        os.environ["WORKFLOW_ENV"] = "Dev"
        set_workflow_env_suffix("Dev")
        wf_utils.log_unique("🏁 Starting awfl in Dev mode (WORKFLOW_ENV suffix 'Dev').")
        try:
            wf_utils.set_terminal_title("awfl [Dev]")
        except Exception:
            pass
    else:
        os.environ["WORKFLOW_ENV"] = ""
        wf_utils.log_unique("🏁 Starting awfl in Prod mode (no WORKFLOW_ENV suffix).")
        try:
            wf_utils.set_terminal_title("awfl")
        except Exception:
            pass

    # After mode set, log the effective API origin and execution mode for transparency
    origin = wf_utils.get_api_origin()
    exec_mode = os.getenv("WORKFLOW_EXEC_MODE", "api").lower()
    override = os.getenv("API_ORIGIN")
    if override:
        wf_utils.log_unique(f"🌐 API origin: {origin} (overridden by API_ORIGIN)")
    else:
        wf_utils.log_unique(f"🌐 API origin: {origin}")
    # wf_utils.log_unique(f"🧭 Execution mode: {exec_mode}")


def _startup_command_from_argv() -> str | None:
    """Return a startup command line to execute, if provided.
    Rules:
    - No args -> None (enter interactive)
    - ['dev'] -> None (enter interactive in Dev mode)
    - Anything else -> join all args and run via handle_command
    Note: run/headless/remote aliases are pre-processed and removed from argv before this runs.
    """
    all_args = _argv_all()
    if not all_args:
        return None
    if len(all_args) == 1 and all_args[0].lower() == "dev":
        return None
    # Reconstruct a shell-style command string so router can split consistently
    try:
        return shlex.join(all_args)
    except Exception:
        return " ".join(all_args)


def _is_long_running_startup(cmd: str) -> bool:
    try:
        parts = shlex.split(cmd)
    except Exception:
        parts = cmd.split()
    if not parts:
        return False
    # Identify commands that start long-lived dev processes/watchers
    if parts[0] == "dev" and len(parts) > 1 and parts[1] in ("start", "watch"):
        return True
    return False


def _attach_crash_on_consumer_exit(task: asyncio.Task, name: str, evt: asyncio.Event, *, fatal: bool, cloud_headless: bool = False):
    def _cb(t: asyncio.Task):
        # Classify completion of a consumer task and decide whether the CLI should exit
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            # A lease refresher can cancel the project task outside the SSE
            # loop's cancellation handler (during reconnect/initialization).
            # A headless cloud pod must exit in that case, not keep a session
            # stream and credential refresh process alive forever.
            if name == "project" and cloud_headless:
                evt.set()
            return
        except Exception as e:
            # If we cannot access exception(), treat as unknown
            exc = e

        if exc is not None:
            # Any unhandled exception in a consumer is fatal for its classification
            if fatal or name == "project":
                wf_utils.log_unique(f"❌ {name} SSE consumer ended with error: {exc}")
                evt.set()
            else:
                wf_utils.log_unique(f"⚠️ {name} SSE consumer ended with error (non-fatal): {exc}")
            return

        # No exception -> check the returned status to distinguish benign vs fatal exits
        try:
            status = t.result()
        except asyncio.CancelledError:
            # Treat cancel as benign (we likely initiated shutdown)
            return
        except Exception as e:
            # Unexpected failure retrieving result: treat as fatal for safety
            wf_utils.log_unique(f"❌ {name} SSE consumer ended unexpectedly (could not read result: {e}).")
            evt.set()
            return

        # Deliberate GKE idle timeout exits the job cleanly.
        if name == "project" and status == "idle-timeout":
            evt.set()
            return

        # A headless cloud pod exists solely to own the project stream. If it
        # loses the acquisition race, there is no useful session-only mode;
        # the project watchdog has already stopped and workspace_ready may
        # never be set. Terminate instead of leaking a billable pod.
        if name == "project" and cloud_headless and status in ("skipped-lock", "cancelled"):
            evt.set()
            return

        # Project consumer: only benign when lock was skipped or task was cancelled; otherwise fatal
        if name == "project":
            if status in ("skipped-lock", "cancelled"):
                if status == "skipped-lock":
                    wf_utils.log_unique(
                        "ℹ️ project SSE consumer ended (non-fatal): another instance holds the project leader lock; continuing without project-wide execution in this terminal."
                    )
                else:
                    wf_utils.log_unique("ℹ️ project SSE consumer cancelled during shutdown (non-fatal).")
                return
            # Any other terminal state is unexpected -> crash CLI so user can restart and regain execution
            wf_utils.log_unique(f"❌ project SSE consumer ended unexpectedly (status={status!r}). Exiting.")
            evt.set()
            return

        # Session consumer: any normal completion is fatal; we rely on it for logs
        if fatal:
            wf_utils.log_unique(f"❌ {name} SSE consumer ended (status={status!r}).")
            evt.set()
        else:
            wf_utils.log_unique(f"ℹ️ {name} SSE consumer ended (non-fatal, status={status!r}).")

    task.add_done_callback(_cb)


def _should_prompt_login() -> bool:
    """Return True if we should trigger interactive Google login on startup.
    Respect env-based auth overrides to avoid prompting when FIREBASE_CUSTOM_TOKEN or
    FIREBASE_ID_TOKEN (or SKIP_AUTH) are set.
    """
    if os.getenv("SKIP_AUTH") == "1":
        return False
    if os.getenv("FIREBASE_ID_TOKEN"):
        return False
    if os.getenv("FIREBASE_CUSTOM_TOKEN"):
        return False
    return True


def _is_headless() -> bool:
    if os.getenv("AWFL_NO_REPL") == "1":
        return True
    term = os.getenv("TERM", "").strip()
    try:
        is_tty = bool(sys.stdout.isatty())
    except Exception:
        is_tty = False
    return (not term) or (not is_tty)


async def main():
    # Initialize session to the full selected workflow name (with env suffix)
    initial_session = _compute_session_workflow_name()
    set_session(initial_session)

    loop = asyncio.get_event_loop()

    # Cloud Jobs receive SIGTERM during normal stop/eviction. Cancel the
    # consumer cooperatively so its final GCS sync can finish before exit.
    main_task = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            if os.getenv("AWFL_NO_REPL") == "1" and os.getenv("AWFL_CONSUMER_TYPE") == "CLOUD":
                loop.add_signal_handler(sig, main_task.cancel)
            else:
                loop.add_signal_handler(sig, _dev_cleanup)
        except NotImplementedError:
            # add_signal_handler not supported (e.g., on Windows); rely on finally
            pass

    # Only prompt for Google Device Flow if no env-based auth is configured
    if _should_prompt_login():
        ensure_active_account(prompt_login=True)

    # Resolve the project once before starting either SSE consumer. Existing
    # Git-remote projects retain their automatic discovery/create behavior.
    # An interactive terminal without a project receives first-run onboarding;
    # headless workers and explicit startup commands must never block on input.
    if not _is_headless() and not os.environ.get('AWFL_BOOTSTRAP_CMD'):
        import aiohttp
        from awfl.events.workspace import resolve_project_id
        async with aiohttp.ClientSession() as project_session:
            project_id = await resolve_project_id(project_session, create_if_missing=True)
        if not project_id:
            from awfl.onboarding_project import prompt_for_project
            from awfl.local_project import read_local_config
            try:
                existing_config = read_local_config()
            except (OSError, ValueError) as exc:
                log_unique(f'Invalid .awfl/config.json: {exc}; fix it before starting AWFL.')
                return
            if existing_config is not None:
                log_unique('Configured AWFL project could not be verified. Fix the project binding or credentials.')
                return
            try:
                project_id = await asyncio.to_thread(prompt_for_project)
            except Exception as exc:
                log_unique(f'Unable to initialize AWFL project: {exc}')
                return
            if not project_id:
                log_unique('No project selected. Run `awfl project init <name>` to set up later.')
                return
            from awfl.auth import set_project_id
            set_project_id(project_id)

    # A cloud consumer must restore its GCS workspace before opening *either*
    # SSE stream or running bootstrap commands. The project stream owns the
    # lock-bound restore; the session stream only observes logs, but starting
    # it early advertises misleading readiness while the files are incomplete.
    cloud_restore_required = (os.getenv("AWFL_CONSUMER_TYPE") == "CLOUD"
                              and bool(os.getenv("AWFL_WORKSPACE_GCS_BUCKET")))
    workspace_ready = asyncio.Event()
    if not cloud_restore_required:
        workspace_ready.set()

    # Start one project-wide SSE consumer (guarded by a local leader lock).
    consumer_shutdown_evt = asyncio.Event()
    project_consumer = asyncio.create_task(
        consume_events_sse(scope="project", workspace_ready=workspace_ready), name="sse-project")

    live_state = None if _is_headless() or os.getenv("AWFL_LIVE_RESPONSES") == "0" else LiveResponses()

    async def _run_session_after_restore():
        await workspace_ready.wait()
        if live_state is None:
            return await consume_events_sse(scope="session")
        return await consume_events_sse(scope="session", live_state=live_state)

    session_consumer = asyncio.create_task(_run_session_after_restore(), name="sse-session")
    # Treat both consumers as fatal sources; project consumer will still classify skipped-lock/cancel as benign internally
    cloud_headless = _is_headless() and os.getenv("AWFL_CONSUMER_TYPE") == "CLOUD"
    _attach_crash_on_consumer_exit(project_consumer, "project", consumer_shutdown_evt,
                                  fatal=True, cloud_headless=cloud_headless)
    _attach_crash_on_consumer_exit(session_consumer, "session", consumer_shutdown_evt, fatal=True)

    # If a long-running startup command was provided, execute it without hopping threads,
    # so any dev watcher can create asyncio tasks on this event loop safely.
    bootstrap_cmd = os.environ.pop("AWFL_BOOTSTRAP_CMD", None)
    if bootstrap_cmd:
        async def _run_bootstrap():
            try:
                await workspace_ready.wait()
                handle_command(bootstrap_cmd)
                # Keep session aligned after potential workflow changes
                set_session(_compute_session_workflow_name())
            except Exception as e:
                log_unique(f"⚠️ Error executing startup command '{bootstrap_cmd}': {e}")
        asyncio.create_task(_run_bootstrap(), name="bootstrap-cmd")

    # Headless mode: no interactive REPL; just run the SSE consumers and wait
    if _is_headless():
        log_unique("🧪 Running in headless mode (no REPL): SSE consumers active.")
        try:
            await consumer_shutdown_evt.wait()
            try:
                clean_project_exit = (project_consumer.done() and not project_consumer.cancelled()
                                      and (project_consumer.result() == "idle-timeout"
                                           or (cloud_headless and project_consumer.result() == "skipped-lock")))
            except Exception:
                clean_project_exit = False
            if clean_project_exit:
                log_unique("🛑 Project consumer finished; exiting GKE consumer normally.")
                return
            log_unique("❌ Event stream consumer stopped. Exiting CLI so your supervisor can restart it.")
            # Best-effort cancel the other consumer (if still running)
            for t in (project_consumer, session_consumer):
                if not t.done():
                    t.cancel()
            await asyncio.sleep(0.05)
            sys.exit(2)
        except KeyboardInterrupt:
            pass
        finally:
            for t in (project_consumer, session_consumer):
                if t and not t.done():
                    t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    if t:
                        await t
        return

    # Interactive REPL path
    session = PromptSession()
    if live_state is not None:
        live_state.invalidate = session.app.invalidate
    # Kick off periodic UI refresh so rprompt reflects current status during idle
    refresh_task = asyncio.create_task(_refresh_prompt_task(session), name="refresh-rprompt")

    # Background waiter that resolves when any fatal consumer has ended
    consumer_waiter = asyncio.create_task(consumer_shutdown_evt.wait(), name="consumer-waiter")

    try:
        with patch_stdout():
            while True:
                # Keep the response handler session aligned with current selection
                set_session(_compute_session_workflow_name())

                os.system('clear')
                for line in log_lines:
                    print_formatted_text(line)
                # Show selected workflow; status is rendered live on the right via rprompt
                active_wf = get_active_workflow() or DEFAULT_WORKFLOW
                prompt_wf = normalize_workflow(active_wf)

                def prompt_message():
                    if live_state is not None and live_state.scope and live_state.scope[1] == get_session():
                        return live_state.prompt(live_state.scope, prompt_wf)
                    return f"🧐 {prompt_wf} > "

                prompt_task = asyncio.create_task(
                    session.prompt_async(prompt_message, rprompt=_rprompt),
                    name="prompt"
                )

                done, pending = await asyncio.wait(
                    {prompt_task, consumer_waiter}, return_when=asyncio.FIRST_COMPLETED
                )

                # If a fatal consumer ended, crash the CLI (bad UX to stay open without streams)
                if consumer_waiter in done:
                    # Cancel the prompt if still waiting
                    if not prompt_task.done():
                        prompt_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await prompt_task
                    log_unique("❌ Event stream consumer stopped. Exiting CLI so you can restart.")
                    # Best-effort cancel the other consumer (if still running)
                    for t in (project_consumer, session_consumer):
                        if not t.done():
                            t.cancel()
                    await asyncio.sleep(0.05)
                    # Exit with a non-zero code so wrappers can auto-restart if desired
                    sys.exit(2)

                # Otherwise, handle the prompt result
                try:
                    text = prompt_task.result()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    log_unique(f"⚠️ Prompt error: {e}")
                    continue

                if text.lower() == "exit":
                    break
                if handle_command(text):
                    # After commands (like switching workflows), update session to match
                    set_session(_compute_session_workflow_name())
                    continue
                workflow = get_active_workflow() or DEFAULT_WORKFLOW
                workflow = normalize_workflow(workflow)
                session_id = _compute_session_workflow_name()
                # Log base workflow name; utils.trigger_workflow will handle env suffixing per mode
                log_unique(f"🚀 {session_id} > {text}")
                # Pass base workflow name; env suffixing handled centrally in utils.trigger_workflow
                trigger_workflow(workflow, {
                    "sessionId": session_id,
                    "query": text
                })
    except KeyboardInterrupt:
        pass
    finally:
        # Cleanup: cancel background tasks and suppress CancelledError to avoid noisy tracebacks
        for t in (project_consumer, session_consumer, consumer_waiter, refresh_task):
            if t and not t.done():
                t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                if t:
                    await t


if __name__ == "__main__":
    # Recognize 'run'/'headless'/'remote' aliases before any other parsing
    _process_run_alias_from_argv()

    _init_env_mode_from_argv()
    # If a startup command was provided (e.g., "awfl dev start" or "awfl help"),
    # run it non-interactively and either keep the CLI open (for long-running dev commands)
    # or exit after execution (for short-lived commands).
    _startup_cmd = _startup_command_from_argv()
    if _startup_cmd:
        if _is_long_running_startup(_startup_cmd):
            # Defer execution into the async runtime and keep CLI open
            os.environ["AWFL_BOOTSTRAP_CMD"] = _startup_cmd
            asyncio.run(main())
            sys.exit(0)
        else:
            try:
                handled = handle_command(_startup_cmd)
                # Flush any buffered log lines to stdout
                for line in log_lines:
                    try:
                        print(line)
                    except Exception:
                        pass
            finally:
                # Exit for short-lived commands
                sys.exit(0)

    asyncio.run(main())
