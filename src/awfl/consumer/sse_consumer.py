import asyncio
import json
import os
import random
import contextlib
import traceback
from typing import Optional, Tuple

import aiohttp

from awfl.auth import get_auth_headers
from awfl.environment_info import describe_environment
from awfl.response_handler import get_session
from awfl.utils import get_api_origin, log_unique
from awfl.events.workspace import resolve_project_id, get_or_create_workspace

from .cursors import get_resume_event_id, update_cursor
from .sse_parser import SSEParser
from .live_responses import supervise_live_responses
from .leader_lock import (
    get_consumer_id,
    acquire_lock,
    release_lock,
    get_consumer_type,
    get_external_lock_token,
)
from .routing import forward_event
from .debug import dbg, is_debug, is_debug_raw
from .mcp_tools import MCPRequestHandler
from .idle_shutdown import IdleShutdown
from .workspace_sync import WorkspaceSync

# MCP calls may run for hours; the SSE reader must remain free to receive
# cancellations and unrelated clients' commands. Tasks run in the SAME process.
_MCP_INFLIGHT = set()


async def restore_workspace_before_events(workspace_sync, workspace_ready):
    """Open command dispatch only after the initial cloud restore succeeds.

    A failed restore must not signal readiness: the project SSE task fails and
    its supervisor exits instead of handling tools against partial files.
    """
    if workspace_sync and not workspace_sync.task:
        await workspace_sync.start()
        log_unique("💾 Project workspace restored; periodic GCS sync active")
    if workspace_ready is not None:
        workspace_ready.set()


async def _forward_sse_event(obj, evt_type, *, scope, mcp_handler):
    """Route using the SSE *event* field, not a field inside its JSON data.

    The server emits `event: mcp_tool_call` with `data: {mcp, tool_call}`.
    The JSON payload deliberately does not repeat the envelope's type/source.
    Failing to use evt_type sends MCP commands through the ordinary tool
    executor, where they run without claiming or completing their MCP request.
    """
    mode = "execute" if scope == "project" else "log"
    if evt_type in ("mcp_tool_call", "mcp_tool_result"):
        if evt_type == "mcp_tool_call" and scope == "project" and mcp_handler:
            mcp_handler.dispatch({"type": evt_type, "source": "mcp", "data": obj})
        elif scope == "session":
            await forward_event(obj, mode="log")
        return
    if scope == "project" and evt_type == "message" and isinstance(obj, dict) and obj.get("mcp"):
        eid = str((obj.get("mcp") or {}).get("execution_id") or "unknown")
        task = asyncio.create_task(forward_event(obj, mode="execute"), name="mcp-" + eid)
        _MCP_INFLIGHT.add(task)
        task.add_done_callback(_MCP_INFLIGHT.discard)
        return
    await forward_event(obj, mode=mode)


async def _resolve_project_and_workspace(
    session_http: aiohttp.ClientSession,
    forced_session_id: Optional[str],
    *,
    create_project_if_missing: bool,
) -> Tuple[Optional[str], Optional[str]]:
    project_id = await resolve_project_id(session_http, create_if_missing=create_project_if_missing)
    if not project_id:
        return None, None
    ws_id = await get_or_create_workspace(session_http, project_id, session_id=forced_session_id)
    return project_id, ws_id


async def consume_events_sse(stream_url=None, scope="session", *, workspace_ready=None, live_state=None):
    """An intentional idle exit finishes a GKE Job successfully."""
    idle_state = {"fired": False}
    live_scope = {"value": None}
    live_task = None
    if scope == "session" and live_state is not None:
        def selected_scope():
            value = live_scope["value"]
            return value if value and value[1] == get_session() else None
        live_task = asyncio.create_task(supervise_live_responses(live_state, selected_scope,
            get_api_origin(), get_auth_headers), name="sse-live-responses")
    try:
        result = await _consume_events_sse_impl(
            stream_url, scope, idle_state=idle_state, workspace_ready=workspace_ready,
            live_state=live_state if scope == "session" else None, live_scope=live_scope)
        return "idle-timeout" if idle_state["fired"] else result
    except asyncio.CancelledError:
        if not idle_state["fired"]:
            raise
        # Cancellation during reconnect bypasses the stream's lock release.
        if scope == "project":
            project_id = os.getenv("AWFL_PROJECT_ID")
            if project_id:
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as http:
                        await release_lock(http, project_id=project_id)
                except Exception:
                    pass
        return "idle-timeout"
    finally:
        if live_task:
            live_task.cancel()
            await asyncio.gather(live_task, return_exceptions=True)


async def _consume_events_sse_impl(
    stream_url: Optional[str] = None,
    scope: str = "session",  # "session" | "project"
    *, idle_state=None, workspace_ready=None, live_state=None, live_scope=None,
):
    """Connect to the awfl-relay SSE stream (workspace-based) and forward events.

    New model (no background concept):
    - Project-scope consumer executes tool side effects for all sessions, silently (no logs).
    - Session-scope consumers only log events (no execution) so multiple terminals can display progress.

    Mechanics:
    - Resolves project by normalized git remote.
    - Resolves/registers a workspace per project and desired scope (session or project-wide).
    - Connects to /workflows/events/stream?workspaceId=... and resumes via Last-Event-ID per project/session.
    - For project scope, ensures single-leader per project using a server-side lease lock.
    - For session scope, will NOT create a project if missing; waits until the project exists to avoid duplicate creation.
    - Robust reconnection with backoff and jitter; reacts to session change for session scope.

    Returns a small string status on termination to help the caller classify the outcome:
    - "skipped-lock": Project consumer skipped because another instance holds the leader lock (benign).
    - "lost-lock": Project consumer lost the server lock while running (fatal at top level).
    - "cancelled": Task was cancelled (shutdown) (benign).
    - "ended": Stream ended and loop exited (unexpected).
    """
    # Resolve defaults
    if stream_url is None:
        origin = get_api_origin()
        stream_url = f"{origin}/workflows/events/stream"

    scope = (scope or "session").lower()

    # Creation policy: project stream is allowed to create; session stream must wait for it
    create_project_if_missing = (scope == "project")

    log_unique(
        f"🔌 Connecting to events stream (workspace mode, scope={scope}): {stream_url}"
    )
    if is_debug():
        log_unique("🔎 SSE debug enabled via AWFL_SSE_DEBUG=1")
    if is_debug_raw():
        log_unique("🧪 SSE raw payload logging enabled via AWFL_SSE_DEBUG_RAW=1 (use with caution)")

    # MCP uses the exact same project SSE connection and environment as CLI clients.
    mcp_handler = MCPRequestHandler() if scope == 'project' else None
    workspace_sync = WorkspaceSync.from_environment() if scope == 'project' else None
    try:
        idle_seconds = int(os.getenv("AWFL_IDLE_TIMEOUT_SECONDS", "0"))
    except (TypeError, ValueError):
        idle_seconds = 0
    # Never add idle termination to interactive/local AWFL consumers.
    if get_consumer_type() != "CLOUD" or scope != "project":
        idle_seconds = 0
    active_events = 0

    def _busy():
        if active_events or any(not task.done() for task in _MCP_INFLIGHT):
            return True
        if mcp_handler is None:
            return False
        if any(not task.done() for task in mcp_handler.tasks):
            return True
        return any(item.get("state") == "running"
                   for item in mcp_handler.runtime.executions.values())

    idle_controller = IdleShutdown(idle_seconds, is_busy=_busy) if idle_seconds > 0 else None
    if idle_controller:
        parent_task = asyncio.current_task()

        async def _idle_shutdown_watchdog():
            while True:
                await asyncio.sleep(min(5, max(0.1, idle_seconds / 4)))
                if idle_controller.is_due():
                    log_unique(f"🛑 Cloud consumer idle for {idle_seconds}s; exiting.")
                    if idle_state is not None:
                        idle_state["fired"] = True
                    parent_task.cancel()
                    return

        idle_monitor = asyncio.create_task(_idle_shutdown_watchdog(), name="awfl-idle-shutdown")
        parent_task.add_done_callback(lambda _: idle_monitor.cancel())


    last_ws_id: Optional[str] = None
    last_session_id: Optional[str] = None
    backoff = 1.0
    backoff_max = 30.0

    # Configure socket timeouts to recover from half-open connections after sleep
    try:
        sock_read_timeout = float(os.getenv("AWFL_SSE_SOCK_READ_TIMEOUT_SECS", "90"))
        if sock_read_timeout <= 0:
            client_timeout = aiohttp.ClientTimeout(total=None)
        else:
            client_timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=sock_read_timeout)
    except Exception:
        client_timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=90)

    # Application-level idle stall watchdog (covers cases where sock_read timeout fails on macOS sleep)
    try:
        idle_stall_secs = float(os.getenv("AWFL_SSE_IDLE_STALL_SECS", "75"))
    except Exception:
        idle_stall_secs = 75.0

    # Lock lease and refresh tuning
    def _clamp_lease(ms: int) -> int:
        # Server bounds: min 5s, default 45s, max 10m
        return max(5000, min(ms, 600000))

    try:
        lease_ms = int(os.getenv("AWFL_LOCK_LEASE_MS", "45000"))
    except Exception:
        lease_ms = 45000
    lease_ms = _clamp_lease(lease_ms)

    try:
        refresh_interval_secs = float(os.getenv("AWFL_LOCK_REFRESH_INTERVAL_SECS", "31"))
    except Exception:
        refresh_interval_secs = 31.0
    # Safety: never refresh at/after expiry; keep at least 5s headroom
    lease_secs = lease_ms / 1000.0
    refresh_interval_secs = min(refresh_interval_secs, max(1.0, lease_secs - 5.0))

    # External lock hints and behavior toggles
    external_lock_token = (get_external_lock_token() or "").strip()
    no_refresh = False
    try:
        no_refresh = (
            os.getenv("AWFL_PROJECT_LOCK_NO_REFRESH") == "1"
            or os.getenv("AWFL_LOCK_NO_REFRESH") == "1"
        )
    except Exception:
        no_refresh = False

    if scope == "project" and external_lock_token:
        log_unique("🔏 External project lock token detected (AWFL_PROJECT_LOCK_TOKEN). Will use it on acquire/refresh.")
        if no_refresh:
            log_unique("⛔ External lock marked non-renewable (AWFL_PROJECT_LOCK_NO_REFRESH=1); local refresher will be disabled.")

    async with aiohttp.ClientSession(timeout=client_timeout) as session_http:
        project_id_for_lock: Optional[str] = None
        leader_acquired = False
        lost_lock = False
        refresher_task: Optional[asyncio.Task] = None

        # Parent task handle for cooperative cancellation
        parent_task = asyncio.current_task()

        async def _start_or_confirm_lock(project_id: str) -> Optional[str]:
            nonlocal leader_acquired
            nonlocal refresher_task
            nonlocal lost_lock

            # Attempt to acquire/refresh lock; retry transiently if unknown status
            attempt = 0
            while True:
                attempt += 1
                acquired, refreshed, conflict, payload = await acquire_lock(
                    session_http,
                    project_id=project_id,
                    lease_ms=lease_ms,
                )
                if conflict:
                    # Another consumer holds the lock
                    # Prefer top-level msRemaining; fall back to holder.expiresInMs
                    expires_in_ms = None
                    try:
                        if isinstance(payload, dict):
                            if payload.get("msRemaining") is not None:
                                expires_in_ms = int(payload.get("msRemaining"))
                            else:
                                holder = payload.get("holder") or {}
                                v = holder.get("expiresInMs") or holder.get("expiresIn")
                                if v is not None:
                                    expires_in_ms = int(v)
                    except Exception:
                        expires_in_ms = None
                    if expires_in_ms is not None:
                        log_unique(
                            f"🦬 Project-wide SSE already active for project {project_id}; skipping in this terminal (lock expires in ~{int(expires_in_ms)/1000:.0f}s)."
                        )
                    else:
                        log_unique(
                            f"🦬 Project-wide SSE already active for project {project_id}; skipping in this terminal."
                        )
                    return "skipped-lock"
                if acquired or refreshed:
                    leader_acquired = True
                    cid = get_consumer_id()
                    used_ext = bool(external_lock_token)
                    if acquired:
                        log_unique(
                            f"🔐 Acquired project consumer lock for {project_id} as {cid} (lease={lease_ms}ms){' via external token' if used_ext else ''}"
                        )
                    else:
                        log_unique(
                            f"🔄 Refreshed project consumer lock for {project_id} as {cid} (lease={lease_ms}ms){' via external token' if used_ext else ''}"
                        )
                    # Start refresher if allowed and not already running
                    if not no_refresh:
                        if not refresher_task or refresher_task.done():
                            refresher_task = asyncio.create_task(
                                _lease_refresher(project_id), name="awfl-lock-refresher"
                            )
                    else:
                        dbg("External lock marked non-renewable; skipping local refresher task")
                    return None
                # Unknown/other response; backoff and retry a few times, then keep trying with capped backoff
                delay = min(5.0, 0.5 * attempt) + random.random()
                log_unique(
                    f"⚠️ Lock acquire/refresh returned indeterminate status (attempt {attempt}); retrying in ~{delay:.1f}s"
                )
                await asyncio.sleep(delay)

        # lease refresher impl
        async def _lease_refresher(project_id: str):
            nonlocal lost_lock

            loop = asyncio.get_event_loop()
            last_success = loop.time()
            # Start with the normal interval; on failures we switch to shorter retries
            next_delay = refresh_interval_secs
            # Short retry baseline: 1s..5s depending on lease length
            short_retry_floor = max(1.0, min(5.0, lease_secs / 10.0))

            while True:
                await asyncio.sleep(next_delay)
                acquired, refreshed, conflict, _payload = await acquire_lock(
                    session_http,
                    project_id=project_id,
                    lease_ms=lease_ms,
                )
                now = loop.time()
                if conflict:
                    log_unique(
                        "❌ Lost project consumer lock due to conflict with another active consumer; terminating."
                    )
                    lost_lock = True
                    if parent_task:
                        parent_task.cancel()
                    return
                if acquired or refreshed:
                    last_success = now
                    next_delay = refresh_interval_secs
                    # Optional: keep refresh logs light
                    dbg(
                        f"Refreshed project lock for {project_id} (acquired={acquired}, refreshed={refreshed})"
                    )
                    continue

                # Transient failure; retry sooner than the full interval to avoid lease expiry
                since_ok = now - last_success
                remaining = max(0.0, lease_secs - since_ok)
                if remaining <= 0:
                    log_unique(
                        "❌ Lost project consumer lock (lease expired without successful refresh); terminating."
                    )
                    lost_lock = True
                    if parent_task:
                        parent_task.cancel()
                    return
                # Retry quickly within the remaining grace window
                # Aim to try multiple times before expiry with a bit of jitter
                next_delay = max(short_retry_floor, min(5.0, remaining / 3.0)) + random.random()
                log_unique(
                    f"⚠️ Lock refresh failed; retrying in ~{next_delay:.1f}s (grace ~{int(remaining)}s remaining)"
                )

        while True:
            # Resolve project and workspace according to scope
            forced_session_id = None
            if scope == "session":
                try:
                    forced_session_id = get_session()
                except Exception:
                    forced_session_id = None
            else:
                forced_session_id = None

            project_id, ws_id = await _resolve_project_and_workspace(
                session_http,
                forced_session_id,
                create_project_if_missing=create_project_if_missing,
            )
            dbg(f"Resolved project_id={project_id}, ws_id={ws_id}, scope={scope}, create_if_missing={create_project_if_missing}")
            if not project_id or not ws_id:
                # Could not resolve project/workspace. For session scope, this likely means project is not created yet.
                if scope == "session":
                    log_unique("⏳ Waiting for project-wide consumer to create/resolve project...")
                await asyncio.sleep(min(backoff, 5.0))
                backoff = min(backoff * 2, backoff_max)
                continue

            if live_state is not None and live_scope is not None and forced_session_id:
                selected = (project_id, forced_session_id)
                live_scope["value"] = selected
                live_state.select(selected)

            # For project-wide scope, ensure only one live consumer per project using server lock
            if scope == "project":
                project_id_for_lock = project_id
                if not leader_acquired:
                    reason = await _start_or_confirm_lock(project_id_for_lock)
                    if reason == "skipped-lock":
                        # Another process owns project command execution. This
                        # process can still subscribe to session log events.
                        if workspace_ready is not None:
                            workspace_ready.set()
                        return "skipped-lock"  # benign skip
                # Only the lock owner may hydrate/sync this workspace. Do not
                # connect project SSE (including MCP commands) until hydrated.
                await restore_workspace_before_events(workspace_sync, workspace_ready)

            # Reset backoff when switching workspaces to be responsive
            if ws_id != last_ws_id:
                backoff = 1.0

            params = {"workspaceId": ws_id}

            headers = {"Accept": "text/event-stream"}
            try:
                headers.update(get_auth_headers())
            except Exception as e:
                log_unique(f"⚠️ Could not resolve auth headers for SSE: {e}")

            # Advertise consumer type so server can differentiate LOCAL vs CLOUD consumers
            try:
                headers["x-consumer-type"] = get_consumer_type()
            except Exception:
                # Best-effort; default behavior on server is LOCAL if header missing
                pass

            # Attach Last-Event-ID cursor if available for this workspace and scope
            try:
                if scope == "session":
                    resume_id = await get_resume_event_id(
                        session_http,
                        project_id=project_id,
                        session_id=forced_session_id,
                        workspace_id=ws_id,
                    )
                else:
                    resume_id = await get_resume_event_id(
                        session_http,
                        project_id=project_id,
                        workspace_id=ws_id,
                    )
            except Exception as e:
                log_unique(f"⚠️ Failed to get resume cursor: {e}")
                resume_id = None

            if resume_id:
                headers["Last-Event-ID"] = str(resume_id)

            try:
                last_session_id = get_session()
            except Exception:
                last_session_id = None

            dbg(
                f"GET {stream_url} params={params} Last-Event-ID={'set' if resume_id else 'none'}"
            )

            try:
                async with session_http.get(stream_url, headers=headers, params=params) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        log_unique(f"❌ SSE connect failed ({resp.status}): {text[:500]}")
                        # Backoff before retry
                        await asyncio.sleep(backoff + random.random())
                        backoff = min(backoff * 2, backoff_max)
                        continue

                    last_ws_id = ws_id
                    log_unique(
                        f"✅ SSE connected (workspace={ws_id}, scope={scope}). Resuming after id={resume_id or 'None'}"
                    )

                    async def _mcp_heartbeat_loop():
                        # Readiness is application-level: publish only AFTER the
                        # project SSE connection is established. The server
                        # fences stale generations against its project lock.
                        while True:
                            try:
                                active = [task.get_name()[4:] for task in _MCP_INFLIGHT
                                          if not task.done() and task.get_name().startswith("mcp-")]
                                hb_headers = {"Content-Type": "application/json"}
                                hb_headers.update(get_auth_headers())
                                async with session_http.post(
                                    get_api_origin().rstrip("/") +
                                    "/workflows/projects/{}/consumer-heartbeat".format(project_id),
                                    json={
                                        "consumerId": get_consumer_id(),
                                        "connected": True,
                                        "capacity": 4,
                                        "activeExecutions": active[:64],
                                        "capabilities": ["shell", "pty", "command_input",
                                                         "apply_patch", "search_files",
                                                         "list_directory", "file_metadata"],
                                        "environment": describe_environment(),
                                    },
                                    headers=hb_headers,
                                    timeout=aiohttp.ClientTimeout(total=8),
                                ) as hb:
                                    if hb.status == 409:
                                        log_unique("⚠️ Consumer heartbeat rejected (stale project lock)")
                            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                                pass
                            await asyncio.sleep(10)

                    heartbeat_task = (
                        asyncio.create_task(_mcp_heartbeat_loop(), name="awfl-consumer-heartbeat")
                        if scope == "project" else None
                    )

                    parser = SSEParser()
                    evt_count = 0

                    # Idle stall watchdog task; force-close response if no bytes are seen for idle_stall_secs
                    last_activity = asyncio.get_event_loop().time()

                    async def _idle_watchdog():
                        if idle_stall_secs and idle_stall_secs > 0:
                            # Check roughly every 5 seconds (or 1/3 of stall window if small)
                            interval = max(1.0, min(5.0, idle_stall_secs / 3.0))
                            while True:
                                await asyncio.sleep(interval)
                                now = asyncio.get_event_loop().time()
                                if now - last_activity > idle_stall_secs:
                                    log_unique(
                                        f"🧊 SSE idle for ~{int(now - last_activity)}s (threshold={int(idle_stall_secs)}s); forcing reconnect..."
                                    )
                                    try:
                                        resp.close()
                                    except Exception:
                                        pass
                                    break

                    idle_task = asyncio.create_task(_idle_watchdog(), name="sse-idle-watchdog")
                    try:
                        async for raw in resp.content:
                            # mark activity for watchdog
                            last_activity = asyncio.get_event_loop().time()

                            # If user switches CLI session, reconnect to new workspace (session scope only)
                            if scope == "session":
                                try:
                                    current_session_id = get_session()
                                except Exception:
                                    current_session_id = last_session_id
                                if current_session_id != last_session_id:
                                    log_unique("🔄 Session changed; reconnecting SSE for new workspace...")
                                    break

                            # If lost lock was signaled while streaming, break to unwind
                            if scope == "project" and lost_lock:
                                break

                            try:
                                line = raw.decode("utf-8", errors="ignore")
                            except Exception:
                                # If decoding fails, skip chunk
                                continue

                            for l in line.splitlines(True):  # keepends True to preserve newlines
                                evt = parser.feed_line(l)
                                if evt is None:
                                    continue

                                # Dispatch complete SSE event
                                evt_id = evt.get("id")
                                data_text = evt.get("data") or ""
                                evt_type = evt.get("event") or "message"
                                evt_retry = evt.get("retry")

                                if not data_text.strip():
                                    # Ignore empty data events (e.g., heartbeat edge cases)
                                    dbg("Empty data event; ignored")
                                    continue
                                evt_count += 1
                                preview = data_text if is_debug_raw() else data_text[:160]
                                # Precompute sanitized preview to avoid backslashes inside f-string expressions (Py<=3.11)
                                preview_one_line = preview.replace("\n", " ")
                                dbg(
                                    f"evt#{evt_count} (type={evt_type}) id={evt_id} retry={evt_retry} data_len={len(data_text)} preview={preview_one_line}"
                                )
                                try:
                                    obj = json.loads(data_text)
                                except Exception as e:
                                    p = data_text if is_debug_raw() else data_text[:200]
                                    log_unique(
                                        f"⚠️ SSE event JSON parse error (id={evt_id}, type={evt_type}, retry={evt_retry}): {e}. data[0:{len(p)}]=" + p
                                    )
                                    continue

                                # Heartbeats, stream traffic and lease refreshes are NOT activity.
                                if (idle_controller is not None and isinstance(obj, dict) and
                                        evt_type != "mcp_tool_result" and
                                        (evt_type == "mcp_tool_call" or obj.get("tool_call") or obj.get("mcp"))):
                                    idle_controller.touch()

                                # Forward to CLI response handler according to scope
                                try:
                                    if isinstance(obj, dict):
                                        if scope == "project":
                                            active_events += 1
                                        try:
                                            if live_state is not None and evt_type == "message" and get_session() == forced_session_id:
                                                live_state.durable((project_id, forced_session_id), obj)
                                            await _forward_sse_event(obj, evt_type, scope=scope, mcp_handler=mcp_handler)
                                        finally:
                                            if scope == "project":
                                                active_events -= 1
                                    else:
                                        # Non-dict payloads are unexpected; log and skip forwarding to avoid attribute errors downstream
                                        kind = type(obj).__name__
                                        rawfrag = data_text if is_debug_raw() else data_text[:400]
                                        log_unique(
                                            f"⚠️ SSE event payload is not an object (id={evt_id}, type={evt_type}, retry={evt_retry}, payload_type={kind}); skipping forward. raw[0:{len(rawfrag)}]="
                                            + rawfrag
                                        )
                                except Exception as e:
                                    rawfrag = data_text if is_debug_raw() else data_text[:400]
                                    tb = traceback.format_exc()
                                    log_unique(
                                        f"⚠️ Error handling SSE event (id={evt_id}, type={evt_type}, retry={evt_retry}, data_len={len(data_text)}): {e}\n{tb}\npreview[0:{len(rawfrag)}]="
                                        + rawfrag.replace("\n", " ")
                                    )

                                # Persist new cursor remotely per project/session
                                if evt_id:
                                    # Prefer server-provided create_time if present; else fall back to local time string
                                    ts = None
                                    if isinstance(obj, dict):
                                        ts = obj.get("create_time") or obj.get("time")
                                    if ts is None:
                                        try:
                                            # Avoid import at top to keep light; local import
                                            import time as _time

                                            ts = str(_time.time())
                                        except Exception:
                                            ts = ""
                                    try:
                                        if scope == "session":
                                            await update_cursor(
                                                session_http,
                                                event_id=str(evt_id),
                                                project_id=project_id,
                                                session_id=forced_session_id,
                                                workspace_id=ws_id,
                                                scope="session",
                                                timestamp=str(ts) if ts is not None else None,
                                            )
                                        else:
                                            await update_cursor(
                                                session_http,
                                                event_id=str(evt_id),
                                                project_id=project_id,
                                                workspace_id=ws_id,
                                                scope="project",
                                                timestamp=str(ts) if ts is not None else None,
                                            )
                                    except Exception as e:
                                        log_unique(f"⚠️ Failed to update cursor: {e}")
                    finally:
                        if heartbeat_task and not heartbeat_task.done():
                            heartbeat_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await heartbeat_task
                        if not idle_task.done():
                            idle_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await idle_task

                    # If we exit the async for, the connection closed or workspace changed. Fall through to reconnect.
                    log_unique("ℹ️ SSE connection ended; reconnecting...")

            except asyncio.CancelledError:
                # Task canceled: exit cleanly
                if workspace_sync and workspace_sync.task:
                    try:
                        if lost_lock:
                            await workspace_sync.close(final_sync=False)
                        else:
                            await asyncio.wait_for(workspace_sync.close(), timeout=30)
                    except Exception as error:
                        log_unique(f"⚠️ Workspace final sync failed: {type(error).__name__}")
                if scope == "project" and project_id_for_lock and leader_acquired:
                    try:
                        ok, released, conflict, _ = await release_lock(
                            session_http, project_id=project_id_for_lock
                        )
                        if ok and released:
                            log_unique("🔓 Released project consumer lock")
                        elif ok and not released:
                            log_unique("ℹ️ Lock release reported no active lock (already released or expired)")
                        elif conflict:
                            log_unique("⚠️ Lock release conflict; another holder present")
                        else:
                            log_unique("⚠️ Lock release failed")
                    except Exception:
                        log_unique("⚠️ Failed to release project consumer lock")
                if scope == "project" and lost_lock:
                    return "lost-lock"
                log_unique("🛑 SSE consumer canceled; closing.")
                return "idle-timeout" if idle_state and idle_state.get("fired") else "cancelled"
            except asyncio.TimeoutError:
                # Socket read timeout (likely sleep/half-open). Reconnect.
                log_unique("⌛ SSE read timed out; reconnecting to recover from possible sleep/half-open state...")
                await asyncio.sleep(min(backoff, 5.0) + random.random())
                backoff = min(backoff * 2, backoff_max)
            except Exception as e:
                # Network or parsing error -> backoff and retry
                log_unique(f"⚠️ SSE error: {e}; reconnecting in ~{backoff:.1f}s")
                await asyncio.sleep(backoff + random.random())
                backoff = min(backoff * 2, backoff_max)

            # Small delay before attempting a reconnect
            await asyncio.sleep(0.2)

        # Not reached, but ensure lock release
        if workspace_sync and workspace_sync.task:
            try:
                await workspace_sync.close()
            except Exception as error:
                log_unique(f"⚠️ Workspace final sync failed: {type(error).__name__}")
        if scope == "project" and project_id_for_lock and leader_acquired:
            try:
                ok, released, conflict, _ = await release_lock(session_http, project_id=project_id_for_lock)
                if ok and released:
                    log_unique("🔓 Released project consumer lock")
            except Exception:
                pass
        return "ended"
