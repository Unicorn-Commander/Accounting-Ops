"""AO-CHAT-MODEL-LABEL-1 (F2): endpoint-level proof for the chat label path.

The smoke tests in test_chat_model_label.py drive the RUNNER
(agents/chat/runner.py), so they go RED when the runner's label logic is
broken — but not when the API layer (app/api/chat.py) stops forwarding the
runner's stop-frame model to the SSE stream and to the saved chat_message
row. These endpoint-level tests close that gap: they POST a real user turn
through POST /api/workspaces/{wid}/chat/sessions/{sid}/messages with a stub
runner (the gateway call is faked at the runner seam) and a REAL Postgres
(schema from the repo's own migrations — public then tenant — on a scratch
server reached over loopback TCP, torn down at session end), then assert:

  (a) the SSE ``session`` frame carries NO alias — model is null (the answerer
      is only known after the gateway call; the stop frame carries it),
  (b) the saved chat_message.model equals stop_payload["model"] — the model
      group the gateway reported for the answer,
  (c) when nothing is reported the saved value is NULL,
  (d) the assistant placeholder row is INSERTed with model NULL, so a turn
      that dies before the finalising UPDATE cannot keep the requested alias.

Reverting app/api/chat.py's session-frame "model" to selected_model makes
(a) RED; reverting the placeholder INSERT's model to the alias makes (d) RED —
see the PR body for the exact commands + counts. No network: the LLM call is a
scripted fake. Fictional people and hosts (example.com).

The scratch Postgres tree MUST live under a short base path (the postmaster
FATALs without at least one unix socket, and Postgres caps the socket path at
107 bytes; $TMPDIR here is a long run dir that busts the cap) — see
_short_scratch_root(). Clients reach it over a random 127.0.0.1 loopback port;
the socket only exists to satisfy the postmaster. When the test itself runs
as root (CI's unit job), initdb/pg_ctl/postmaster run as ``nobody`` and the
scratch tree is chowned to it — see _unprivileged_run_user (F12); non-root
runs are unchanged.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import uuid
from typing import Any

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

import agents.chat.inference_config as inference_config
import agents.chat.runner as runner_mod  # noqa: F401  (documented seam)
import app.api.chat as chat_api
from app.auth import AuthContext
from app.tenancy import WorkspaceContext

# Fictional identity (example.com) for the seed rows.
WID = uuid.UUID("2f0c1f3a-9b2e-4a55-9f21-3c4d5e6f7a8b")
EID = uuid.UUID("2f0c1f3a-9b2e-4a55-9f21-3c4d5e6f0e01")
SID = uuid.UUID("2f0c1f3a-9b2e-4a55-9f21-3c4d5e6f0e02")
UID = "test-jane"

REQUESTED_ALIAS = "accounting-ops-opus"
REPORTED_GROUP = "uc/chat-local-p40-131k"


# ---------------------------------------------------------------------------
# Scratch Postgres (unix socket only, $TMPDIR, torn down at session end)
# ---------------------------------------------------------------------------


def _venv_pg_bin() -> pathlib.Path:
    """Locate the bundled initdb/pg_ctl (F9).

    The Postgres binaries ship INSIDE the pixeltable-pgserver wheel (pgtest
    extra), so the primary lookup goes through the INSTALLED package via
    ``importlib.util.find_spec`` — that works in a plain
    ``pip install -e ".[dev,pgtest]"`` environment (what CI's unit job
    builds) with no .venv in the checkout and no helper env var.
    ``$_CHAT_TEST_VENV``
    remains as an explicit override (a venv ROOT, searched under
    lib/python*/site-packages) for local workflows that install the bundle
    into a separate virtualenv.
    """
    import importlib.util

    def _pick(root: pathlib.Path) -> pathlib.Path | None:
        for name in ("pginstall18", "pginstall16", "pginstall"):
            cand = root / name / "bin"
            if (cand / "initdb").is_file() and (cand / "pg_ctl").is_file():
                return cand
        return None

    def _from_venv_root(base: pathlib.Path) -> pathlib.Path | None:
        for pkg in ("pixeltable_pgserver", "pgserver"):
            for site_pkg in sorted(base.glob(f"lib/python*/site-packages/{pkg}")):
                found = _pick(site_pkg)
                if found is not None:
                    return found
        return None

    # Explicit override wins (venv root), then the installed package.
    venv = os.environ.get("_CHAT_TEST_VENV")
    if venv:
        found = _from_venv_root(pathlib.Path(venv))
        if found is not None:
            return found
    for pkg in ("pixeltable_pgserver", "pgserver"):
        spec = importlib.util.find_spec(pkg)
        if spec is None or not spec.submodule_search_locations:
            continue
        for loc in spec.submodule_search_locations:
            found = _pick(pathlib.Path(loc))
            if found is not None:
                return found
    raise AssertionError(
        "no bundled pgserver bin found: install the pgtest extra "
        '(pip install -e ".[dev,pgtest]", pixeltable-pgserver bundles '
        "PostgreSQL 18) or point _CHAT_TEST_VENV at a venv root that has it"
    )


def _chown_tree(root: pathlib.Path, uid: int, gid: int) -> None:
    """chown ``root`` and everything under it (F13).

    ``shutil.chown`` has NO ``recursive`` argument (neither does ``os.chown``),
    so the F12 call ``shutil.chown(scratch, uid, gid, recursive=True)`` raised
    ``TypeError: chown() got an unexpected keyword argument 'recursive'`` and
    every endpoint test ERRORed at setup in CI (run on 4888037b, task 62927).
    Walk the tree explicitly: chown the root, then every directory and file
    below it. Symlinks are never followed (``follow_symlinks=False``), so a
    link anywhere in the tree cannot redirect the chown outside the scratch
    dir; the tree itself is this run's private scratch dir under a short temp
    base.
    """
    os.chown(root, uid, gid)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            os.chown(
                os.path.join(dirpath, name), uid, gid, follow_symlinks=False
            )


def _unprivileged_run_user() -> tuple[int, int] | None:
    """(uid, gid) the bundled Postgres binaries must run as, or None (F12).

    ``initdb`` REFUSES to run as root ("initdb: error: cannot be run as
    root"), and CI's unit job runs as root, so when ``os.geteuid() == 0`` the
    whole scratch server (initdb, ``pg_ctl start``, ``pg_ctl stop`` and the
    postmaster they spawn) runs as ``nobody``, with the scratch tree chowned
    to it.

    This mirrors the mechanism the installed pixeltable-pgserver package
    itself uses for root — ``postgres_server.py:77-82`` switches to its own
    ``pgserver`` system user, ``postgres_server.py:164`` chowns the pgdata
    dir, and initdb/pg_ctl receive ``user=`` through
    ``pgexec.py:41-43`` (subprocess.run) — but the package's own API cannot
    stand in for this fixture: ``PostgresServer.ensure_postgres_running``
    hard-codes ``-h ""`` (postgres_server.py:254), a unix-socket-ONLY server,
    while the app engine (asyncpg) and the tenant migrations (psycopg2) must
    reach the scratch server over loopback TCP (see the fixture docstring).
    So the test reproduces the same mechanism here, using ``nobody`` (present
    in every CI image; no ``useradd`` needed).

    Non-root runs (laptops, dev hosts) get None and behave exactly as before:
    every binary runs as the invoking user, the scratch tree stays theirs.
    """
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        import pwd

        pw = pwd.getpwnam("nobody")
        return (pw.pw_uid, pw.pw_gid)
    return None


def _free_loopback_port() -> int:
    """A TCP port free on 127.0.0.1 (bind 0 → the kernel picks one).

    The scratch server listens on loopback only (no host port is published),
    and a random port avoids clashing with any postgres already running in the
    environment.
    """
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _short_scratch_root() -> pathlib.Path:
    """A SHORT base dir for the scratch Postgres tree.

    The postmaster must create a unix socket at
    <root>/chat-ep-label-pg/run/.s.PGSQL.<port>, and that full path must stay
    under Postgres's 107-byte socket-path cap. $TMPDIR in this environment is
    a long run-specific dir that busts the cap, so prefer /tmp, then /var/tmp,
    then the OS temp dir — picking the first whose socket path fits.
    """
    worst_port = "99999"  # 5 digits, the max
    suffix = f"/chat-ep-label-pg/run/.s.PGSQL.{worst_port}"
    for base in ("/tmp", "/var/tmp", tempfile.gettempdir()):
        if len(base) + len(suffix) < 107:
            return pathlib.Path(base)
    raise AssertionError(
        "no candidate scratch root keeps the Postgres socket path under the "
        "107-byte cap"
    )


_ENV_KEYS = ("DATABASE_URL", "ADMIN_DATABASE_URL", "AO_EDITION", "AO_SMART_GATE_ENABLED")

# Globals as they were BEFORE this file ever touched them, captured once by
# chat_endpoint_env before any provisioning. _restore_original_globals() puts
# them back.
_ORIG_ENV: dict[str, str | None] = {}
_ORIG_ENGINE: Any = None
_ORIG_SESSIONLOCAL: Any = None


def _apply_scratch_globals(app_dsn: str) -> None:
    """Point the app's env + engine at the scratch DSN (community edition,
    smart gate off — this test never asks the gateway)."""
    import os

    import app.config as cfg
    import app.db as db
    from sqlalchemy.pool import NullPool

    import app.api.chat as chat_api

    for k, v in (
        ("DATABASE_URL", app_dsn),
        ("ADMIN_DATABASE_URL", app_dsn),
        ("AO_EDITION", "community"),  # skip the enterprise smart-inference gate
        ("AO_SMART_GATE_ENABLED", "off"),
    ):
        os.environ[k] = v
    cfg.get_settings.cache_clear()

    # NullPool: the setup seeds and every test connect/dispose on a
    # DIFFERENT event loop than TestClient's anyio portal runs the endpoint
    # on (pytest-asyncio pins a session loop; the StreamingResponse runs on
    # anyio's portal). A pooled asyncpg connection is bound to the loop it
    # was created on, so reusing a pooled conn across loops raises
    # "attached to a different loop". NullPool opens a fresh connection per
    # checkout, which is always bound to the currently-active loop.
    db.engine = db.create_async_engine(app_dsn, poolclass=NullPool)
    db.SessionLocal = db.async_sessionmaker(
        db.engine, class_=db.AsyncSession, expire_on_commit=False
    )
    chat_api.SessionLocal = db.SessionLocal


def _restore_original_globals() -> None:
    """Undo _apply_scratch_globals: put env, the settings cache and the app
    engine back exactly as they were before this file ran.

    This MUST run after every test in this file (see _scratch_globals_per_test):
    the session-scoped scratch server outlives each test, but AO_EDITION=
    community short-circuits app.tenancy.aggregate_scope to pass-through and a
    leaked scratch DATABASE_URL points the app at a test-private server, so any
    other module's tests running AFTER this file in the same session would see
    wrong globals (that leak broke every Brigade/federation-scoped smoke test
    once the file was added).
    """
    import asyncio
    import os

    import app.config as cfg
    import app.db as db

    import app.api.chat as chat_api

    for k, v in _ORIG_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    cfg.get_settings.cache_clear()
    if db.engine is not None and db.engine is not _ORIG_ENGINE:
        # Only ever dispose the scratch engine this file created.
        try:
            asyncio.run(db.engine.dispose())
        except Exception:
            pass
    db.engine = _ORIG_ENGINE
    db.SessionLocal = _ORIG_SESSIONLOCAL
    chat_api.SessionLocal = _ORIG_SESSIONLOCAL


@pytest.fixture(scope="session")
def chat_endpoint_env():
    """Stand up a scratch Postgres, apply the repo's tenant migrations, point
    the app's engine at it, seed the rows the endpoint authorizes against, and
    tear everything down afterwards.

    The scratch server listens on a random 127.0.0.1 (loopback) port — NO unix
    socket, NO published host port. A unix socket would live at a path that
    busts Postgres's 107-byte socket-path cap in this environment ($TMPDIR is
    a long run-specific dir), and this build's libpq/psycopg2 does not honor
    ``host=<sockdir>`` in a DSN anyway (it falls back to /var/run/postgresql)
    — which breaks the alembic migrations.

    The postmaster REQUIRES at least one unix socket (it FATALs without one),
    so its socket dir must be SHORT — and the scratch tree (data + socket)
    therefore lives under a short base path (``/tmp`` or ``/var/tmp``), never
    under the long $TMPDIR. Clients connect over a random 127.0.0.1 loopback
    port (the socket is only there to satisfy the postmaster; no host port is
    published).

    The server process is started and stopped here, so every database in the
    scratch tree was created in this run (process teardown removes them). Runs
    on a dedicated event loop (``asyncio.run``) so it never shares a loop with
    pytest-asyncio's session loop or TestClient's anyio portal.

    When this process runs as root (CI's unit job, catthehacker/ubuntu:act),
    initdb/pg_ctl — and therefore the postmaster they spawn — run as
    ``nobody`` with the scratch tree chowned to it (F12); the postmaster
    listens only on 127.0.0.1 (TCP) and a socket dir owned by ``nobody``.
    Non-root runs behave exactly as before.
    """
    import app.db as db

    repo = pathlib.Path(__file__).resolve().parents[2]
    pg_bin = _venv_pg_bin()
    dbname = "chat_ep_label_scratch"
    host = "127.0.0.1"
    port = _free_loopback_port()
    pw = "acctops-test-pw"

    # SHORT base path: the postmaster needs a unix socket at
    # <scratch>/run/.s.PGSQL.<port>, and that path must stay under 107 bytes.
    # $TMPDIR here is too long, so use /tmp (fall back to /var/tmp).
    scratch = _short_scratch_root() / "chat-ep-label-pg"
    data = scratch / "data"
    sockdir = scratch / "run"

    if scratch.exists():
        shutil.rmtree(scratch)
    data.mkdir(parents=True)
    sockdir.mkdir(parents=True)

    # F12: initdb refuses to run as root (CI's unit job runs as root), so the
    # binaries run as an unprivileged user; give that user the scratch tree
    # (data + socket dir + everything under it) so initdb, the postmaster and
    # pg_ctl can write what they need. TCP stays on 127.0.0.1 (below) and the
    # socket dir is owned by the run user, so nothing else can write either.
    run_as = _unprivileged_run_user()
    run_kwargs: dict[str, Any] = {}
    if run_as is not None:
        _chown_tree(scratch, run_as[0], run_as[1])
        run_kwargs = {"user": run_as[0], "group": run_as[1]}

    # F15: True from the moment initdb has produced a data dir until the
    # postmaster is stopped, so ANY setup failure can still ask pg_ctl to stop
    # a server that was (or may have been) started.
    pg_touched = [False]

    def _tail(path: pathlib.Path, count: int) -> str:
        """Last ``count`` lines of a log file, for failure messages (F16)."""
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError as exc:
            return f"<unreadable: {exc}>"
        return "\n".join(lines[-count:]) if lines else "<empty log>"

    def _stop_scratch_postgres() -> None:
        """``pg_ctl stop -m immediate`` with the same run_as identity as start."""
        stop_log = scratch / "pg_ctl.stop.log"
        stop_log.touch()
        if run_as is not None:
            shutil.chown(stop_log, run_as[0], run_as[1])
        with open(stop_log, "w") as _log:
            subprocess.run(
                [str(pg_bin / "pg_ctl"), "stop", "-D", str(data), "-m", "immediate"],
                cwd=(repo if run_as is None else scratch),
                stdout=_log, stderr=subprocess.STDOUT, check=False, **run_kwargs,
            )

    def _provision() -> None:
        """Synchronous bootstrap: initdb + start + create role/db + migrations + seed.

        Runs entirely on its own event loop (via asyncio.run in _wait and the
        async blocks below), so it never touches pytest-asyncio's session loop.
        """
        # F16: capture initdb's output and fail LOUDLY (log tail in the
        # message) instead of a bare CalledProcessError.
        initdb_log = scratch / "initdb.log"
        initdb_log.touch()
        if run_as is not None:
            shutil.chown(initdb_log, run_as[0], run_as[1])
        with open(initdb_log, "w") as _il:
            rc = subprocess.run(
                [str(pg_bin / "initdb"), "-D", str(data), "-U", "test",
                 "--auth=trust"],
                check=False, cwd=(repo if run_as is None else scratch),
                stdout=_il, stderr=subprocess.STDOUT, **run_kwargs,
            ).returncode
        if rc != 0:
            raise AssertionError(
                f"initdb failed (exit {rc}); last 60 lines of initdb.log:\n"
                f"{_tail(initdb_log, 60)}"
            )
        pg_touched[0] = True
        # pg_ctl start WITHOUT -w: it daemonizes the postmaster and returns.
        # (With -w, the wait loop hangs in this environment even though the
        # server comes up — so we do our own readiness poll below.)
        #
        # Redirect its output to a file, NOT DEVNULL: pg_ctl prints
        # "server started" to stdout, and in some environments a write to a
        # devnull-backed pipe blocks, which stalls the daemonize and leaves
        # the postmaster half-started. A real file never blocks.
        #
        # listen_addresses=127.0.0.1 + a random loopback port: loopback TCP
        # (no unix socket — see the fixture docstring for why).
        start_log = scratch / "pg_ctl.start.log"
        start_log.touch()
        if run_as is not None:
            shutil.chown(start_log, run_as[0], run_as[1])
        with open(start_log, "w") as _log:
            rc = subprocess.run(
                [
                    str(pg_bin / "pg_ctl"), "start", "-D", str(data),
                    # The postmaster requires at least one unix socket (it
                    # FATALs without one). sockdir is short (under the 107-byte
                    # cap) and pre-created; clients still connect over loopback
                    # TCP, so the socket is only there to satisfy the server.
                    "-o", f"-p {port} -c listen_addresses='127.0.0.1' "
                          f"-c unix_socket_directories={sockdir}",
                ],
                cwd=(repo if run_as is None else scratch),
                stdout=_log, stderr=subprocess.STDOUT, check=False, **run_kwargs,
            ).returncode
        if rc != 0:
            raise AssertionError(
                f"pg_ctl start failed (exit {rc}); last 60 lines of "
                f"pg_ctl.start.log:\n{_tail(start_log, 60)}"
            )

        async def _wait_up() -> None:
            import asyncio

            up = False
            for _i in range(240):
                try:
                    conn = await asyncio.wait_for(
                        asyncpg.connect(user="test", host=host, port=port, database="postgres"),
                        timeout=10,
                    )
                    await conn.close()
                    up = True
                    break
                except Exception:
                    await asyncio.sleep(0.5)
            if not up:
                pm = data / "postmaster.pid"
                detail = ""
                if pm.exists():
                    detail = f"; postmaster.pid = {pm.read_text().splitlines()[0]}"
                raise AssertionError(
                    f"scratch postgres never became reachable on "
                    f"{host}:{port}{detail}; last 60 lines of "
                    f"pg_ctl.start.log:\n{_tail(start_log, 60)}"
                )

        asyncio.run(_wait_up())

        async def _admin() -> None:
            admin = await asyncpg.connect(user="test", host=host, port=port, database="postgres")
            try:
                # SUPERUSER: the public migration issues CREATE EXTENSION
                # vector (superuser-only) and the tenant migration (0005)
                # issues CREATE ROLE for the least-privilege runtime role. This
                # is a scratch test server (superuser `test`) that is torn down
                # with the process, so a superuser table-owner is harmless here
                # and avoids a long chain of granular privilege setup.
                await admin.execute(
                    f"CREATE ROLE acctops LOGIN PASSWORD '{pw}' SUPERUSER"
                )
                await admin.execute(f'CREATE DATABASE "{dbname}" OWNER acctops')
            finally:
                await admin.close()

            # The tenant migrations create tables in the fixed `books` schema
            # but do NOT create the schema itself (env.py only sets
            # search_path). Mirror scripts/integration_env.py:383 — create it
            # owner-owned before the upgrade.
            books = await asyncpg.connect(
                user="test", host=host, port=port, database=dbname
            )
            try:
                await books.execute("CREATE SCHEMA IF NOT EXISTS books AUTHORIZATION acctops")
            finally:
                await books.close()

        asyncio.run(_admin())

        # Loopback TCP asyncpg DSN — the app's engine and alembic's env.py both
        # connect over it (the tenant env.py converts +asyncpg → +psycopg2
        # itself, so the same DSN serves both drivers).
        # Loopback TCP asyncpg DSN — the app's engine and alembic's env.py both
        # connect over it (the tenant env.py converts +asyncpg → +psycopg2
        # itself, so the same DSN serves both drivers). ADMIN_DATABASE_URL is
        # the ASYNC DSN: the public env.py builds an asyncpg engine from it,
        # and the tenant env.py converts +asyncpg → +psycopg2 itself
        # (env.py:30-31).
        app_dsn_local = (
            f"postgresql+asyncpg://acctops:{pw}@{host}:{port}/{dbname}"
        )
        app_dsn_holder[0] = app_dsn_local
        _apply_scratch_globals(app_dsn_local)

        # Apply BOTH migration chains, in the deploy order
        # (scripts/integration_env.py):
        #   1. public schema  — creates public.workspace (the tenant FK target)
        #   2. tenant `books` — the chat_message / entity / agent_session tables
        # Several tenant revisions (0005+) REQUIRE -x tenant=<schema>, parsed
        # by alembic's CLI (not exposed by command.upgrade); run the console
        # script as a subprocess so the x-argument reaches env.py. It inherits
        # DATABASE_URL / ADMIN_DATABASE_URL (set above) so env.py's
        # get_admin_database_url() resolves to the scratch loopback server.
        for ini_name, extra in (
            ("alembic-public.ini", []),
            ("alembic-tenant.ini", ["-x", "tenant=books"]),
        ):
            # F16: check=False + an AssertionError carrying the log tails, so
            # a failed migration names its own cause on CI instead of dying
            # as a bare CalledProcessError with the output buried in a file.
            mig_log = scratch / f"alembic.{ini_name}.upgrade.log"
            with open(mig_log, "w") as _ml:
                rc = subprocess.run(
                    [
                        sys.executable, "-m", "alembic",
                        "-c", str(repo / ini_name),
                        *extra,
                        "upgrade", "head",
                    ],
                    cwd=repo,
                    check=False,
                    stdout=_ml,
                    stderr=subprocess.STDOUT,
                ).returncode
            if rc != 0:
                raise AssertionError(
                    f"alembic upgrade head with {ini_name} failed (exit {rc}); "
                    f"last 60 lines of {mig_log.name}:\n{_tail(mig_log, 60)}\n"
                    f"last 20 lines of pg_ctl.start.log:\n{_tail(start_log, 20)}"
                )

        # Seed: entity + chat session (the endpoint authorizes against both).
        async def _seed() -> None:
            async with db.SessionLocal() as session:
                await session.begin()
                await session.execute(text("SET LOCAL search_path = books, public"))
                await session.execute(
                    text(
                        """
                        INSERT INTO entity (id, workspace_id, slug, display_name, kind, status)
                        VALUES (:eid, :wid, 'scratch-co', 'Scratch Co', 'c_corp', 'active')
                        """
                    ),
                    {"eid": str(EID), "wid": str(WID)},
                )
                await session.execute(
                    text(
                        """
                        INSERT INTO agent_session (
                            id, workspace_id, entity_id, agent_id, user_uc_uid, scope,
                            title, agent_persona, tax_year, last_activity_at
                        )
                        VALUES (
                            :sid, :wid, :eid, 'cfo-agent', :uid, '{}'::jsonb,
                            'Scratch chat', 'cfo-agent', 2025, now()
                        )
                        """
                    ),
                    {"sid": str(SID), "wid": str(WID), "eid": str(EID), "uid": UID},
                )
                await session.commit()

        asyncio.run(_seed())

    global _ORIG_ENGINE, _ORIG_SESSIONLOCAL
    # Capture the globals BEFORE any provisioning touches them.
    _ORIG_ENV.update({k: os.environ.get(k) for k in _ENV_KEYS})
    _ORIG_ENGINE = db.engine
    _ORIG_SESSIONLOCAL = db.SessionLocal

    app_dsn_holder: list = [None]
    try:
        _provision()
    except BaseException:
        # F15: _provision() calls _apply_scratch_globals() BEFORE the alembic
        # subprocesses, so ANY failure after that point (a failing migration,
        # a lost readiness poll) would otherwise leave the scratch env +
        # community edition + scratch engine set for the whole pytest session
        # and a postmaster still running (that leak failed 10 later-file tests
        # on e7706c98 after alembic died). _ORIG_* is captured above before
        # _provision() ever ran, so restoring here is always safe. Clean up
        # best-effort, then re-raise so this file's tests still ERROR loudly.
        if pg_touched[0]:
            try:
                _stop_scratch_postgres()
            except Exception:
                pass
        try:
            _restore_original_globals()
        except Exception:
            pass
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    # Provisioning is done: hand the process-wide globals straight back. The
    # scratch server stays up, but env + engine are only re-pointed at it for
    # the duration of each test in this file (_scratch_globals_per_test), so
    # no other module's tests inherit community mode or the scratch DSN.
    _restore_original_globals()
    app_dsn = app_dsn_holder[0]

    try:
        yield app_dsn
    finally:
        _stop_scratch_postgres()
        _restore_original_globals()  # safety net; the per-test fixture already did
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture(autouse=True)
def _scratch_globals_per_test(chat_endpoint_env):
    """Point env + engine at the scratch server for ONE test, then restore.

    The scratch Postgres is session-scoped (provisioning it costs seconds);
    the global re-pointing is per-test. Everything in this module's test
    functions — and only those — runs against the scratch globals.
    """
    _apply_scratch_globals(chat_endpoint_env)
    yield
    _restore_original_globals()


# ---------------------------------------------------------------------------
# Stub runner (the gateway call, faked at the runner seam)
# ---------------------------------------------------------------------------


def _delta(content: str | None = None, finish: str | None = None) -> Any:
    d = types.SimpleNamespace(content=content, tool_calls=None)
    return types.SimpleNamespace(index=0, delta=d, finish_reason=finish, logprobs=None)


def _chunk(model: str | None, *deltas: Any) -> Any:
    return types.SimpleNamespace(
        id="chatcmpl-test", object="chat.completion.chunk", created=0,
        model=model, choices=list(deltas), system_fingerprint=None, usage=None,
    )


class _StubRunner:
    """Replaces app.api.chat.stream_assistant_turn.

    Yields exactly the event shape the real runner yields (text deltas then ONE
    stop event) and stamps the stop frame's model the way the real runner does
    AFTER the gateway call: the reported group, or None.
    """

    def __init__(self, *, reported: str | None, die_immediately: bool = False) -> None:
        self.reported = reported
        self.die_immediately = die_immediately

    async def __call__(self, **kw: Any):
        if self.die_immediately:
            yield {"type": "error", "message": "gateway exploded (test)"}
            return
        chunks = [_chunk(self.reported, _delta("Our runway is 14 months."))]
        del chunks  # the stub streams directly; the chunk shape documents the seam
        yield {"type": "text_delta", "text": "Our runway is 14 months."}
        yield {
            "type": "stop",
            "stop_reason": "end_turn",
            "model": self.reported,
            "backend": "openrouter",
            "input_tokens": 1,
            "output_tokens": 2,
            "tool_call_count": 0,
            "duration_ms": 1,
        }


async def _stub_resolve(*, workspace_id, persona=None, requested_model=None, **kw: Any) -> Any:
    # Resolve the way the production resolver does: the persona's gateway alias
    # is the requested model (the alias the app asks the gateway for). The API
    # AWAITs this (app/api/chat.py:723), so the stub must be a coroutine.
    return types.SimpleNamespace(
        base_url="https://litellm.example.com/v1",
        api_key="test-key-not-a-real-key",
        model=REQUESTED_ALIAS,
        untrusted_base_url=False,
        source="openrouter_default",
    )


# ---------------------------------------------------------------------------
# App client
# ---------------------------------------------------------------------------


def _workspace() -> WorkspaceContext:
    return WorkspaceContext(
        workspace_id=WID,
        workspace_slug="scratch",
        role="owner",
        user_uc_uid=UID,
        agent_id=None,
        entity_scope=None,
        hipaa_protected=False,
    )


def _auth() -> AuthContext:
    return AuthContext(uc_uid=UID, agent_id=None, scopes=(), claims={})


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(chat_api.router)
    app.dependency_overrides[chat_api.resolve_workspace] = _workspace
    app.dependency_overrides[chat_api.validate_bearer_token] = _auth
    return app


def _install_stub(monkeypatch: pytest.MonkeyPatch, *, reported: str | None, die: bool = False) -> None:
    monkeypatch.setattr(chat_api, "stream_assistant_turn", _StubRunner(reported=reported, die_immediately=die))
    monkeypatch.setattr(inference_config, "resolve_chat_inference", _stub_resolve)


def _post(client: TestClient) -> str:
    with client.stream(
        "POST",
        f"/api/workspaces/{WID}/chat/sessions/{SID}/messages",
        json={"text": "What is our runway?", "model": REQUESTED_ALIAS},
        headers={"Authorization": "Bearer test"},
    ) as resp:
        assert resp.status_code == 200, resp.read()
        return "".join(resp.iter_text())


def _parse_sse(raw: str) -> list[dict[str, Any]]:
    """Parse an SSE body into {type, data} pairs (the client's own framing)."""
    events: list[dict[str, Any]] = []
    for frame in raw.split("\n\n"):
        frame = frame.strip("\n")
        if not frame:
            continue
        name = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].lstrip())
        if not data_lines:
            continue
        events.append({"type": name, "data": json.loads("\n".join(data_lines))})
    return events


def _latest_assistant_model() -> Any:
    """Read the newest assistant row's model from the scratch DB."""
    import app.db as db

    async def _read() -> Any:
        async with db.SessionLocal() as session:
            await session.begin()
            await session.execute(text("SET LOCAL search_path = books, public"))
            row = (
                await session.execute(
                    text(
                        """
                        SELECT model
                        FROM chat_message
                        WHERE session_id = :sid AND role = 'assistant'
                        ORDER BY created_at DESC, id DESC LIMIT 1
                        """
                    ),
                    {"sid": str(SID)},
                )
            ).mappings().first()
            if row is None:
                raise AssertionError(
                    "no assistant chat_message row — the endpoint must have "
                    "inserted the placeholder"
                )
            return row["model"]

    return asyncio_run(_read())


def asyncio_run(coro: Any) -> Any:
    """Run a coroutine on a fresh event loop.

    pytest-asyncio pins the event loop (session scope); TestClient runs the
    endpoint on ANYIO's portal loop, so an engine bound to one loop cannot be
    reused from another. A fresh loop per read avoids the cross-loop failure
    entirely (the engine's pool re-connects transparently).
    """
    import asyncio

    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# (a) The session frame carries no alias (model null)
# ---------------------------------------------------------------------------


def test_session_frame_carries_no_alias(chat_endpoint_env, monkeypatch):
    _install_stub(monkeypatch, reported=REPORTED_GROUP)
    client = TestClient(_make_app())

    body = _post(client)
    events = _parse_sse(body)
    session_frames = [e for e in events if e["type"] == "session"]
    assert session_frames, "the API must send a session frame"
    assert session_frames[0]["data"]["model"] is None, (
        "the session frame must carry model null — the requested alias "
        f"({REQUESTED_ALIAS}) is not the answering model"
    )
    assert REQUESTED_ALIAS not in json.dumps(session_frames[0]["data"]), (
        "the session frame must not mention the requested alias anywhere"
    )


# ---------------------------------------------------------------------------
# (b) The saved chat_message.model equals the gateway-reported group
# ---------------------------------------------------------------------------


def test_saved_row_carries_reported_model(chat_endpoint_env, monkeypatch):
    _install_stub(monkeypatch, reported=REPORTED_GROUP)
    client = TestClient(_make_app())

    body = _post(client)
    events = _parse_sse(body)
    stops = [e for e in events if e["type"] == "stop"]
    assert stops and stops[-1]["data"]["model"] == REPORTED_GROUP, (
        "the stop frame the client receives must carry the reported group"
    )

    model = _latest_assistant_model()
    assert model == REPORTED_GROUP, (
        f"saved chat_message.model must be the reported group, got {model!r}"
    )
    assert model != REQUESTED_ALIAS


# ---------------------------------------------------------------------------
# (c) No reported model -> saved value is NULL
# ---------------------------------------------------------------------------


def test_saved_row_null_when_nothing_reported(chat_endpoint_env, monkeypatch):
    _install_stub(monkeypatch, reported=None)
    client = TestClient(_make_app())

    body = _post(client)
    events = _parse_sse(body)
    stops = [e for e in events if e["type"] == "stop"]
    assert stops and stops[-1]["data"]["model"] is None

    model = _latest_assistant_model()
    assert model is None, (
        "no reported model -> saved chat_message.model must be NULL, "
        f"got {model!r}"
    )


# ---------------------------------------------------------------------------
# (d) Placeholder INSERT carries NULL (F5)
# ---------------------------------------------------------------------------


def test_placeholder_row_model_is_null_before_update(chat_endpoint_env, monkeypatch):
    """The assistant placeholder row is INSERTed before the stream starts. A
    turn that dies before the finalising UPDATE (the persist block in
    _generator's finally) would then keep whatever model the INSERT carried.
    The INSERT must carry NULL — the alias is never the answering model.

    The stub runner dies immediately (one error event, no stop), so the
    persist block runs with an empty stop_payload and the UPDATE writes the
    same value the INSERT did: we assert that end value is NULL. This is the
    smallest faithful form of "the placeholder row's model is NULL right
    after insert" — the INSERT and the no-stop UPDATE agree on NULL.
    """
    _install_stub(monkeypatch, reported=None, die=True)
    client = TestClient(_make_app())

    body = _post(client)
    events = _parse_sse(body)
    assert any(e["type"] == "error" for e in events)
    assert not any(e["type"] == "stop" for e in events)

    model = _latest_assistant_model()
    assert model is None, (
        f"the assistant row must keep model NULL when the turn dies before "
        f"the finalising UPDATE, got {model!r}"
    )
    assert model != REQUESTED_ALIAS
