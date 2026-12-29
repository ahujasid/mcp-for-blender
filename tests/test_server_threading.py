"""Tests for the addon's socket server threading model (no Blender required).

addon.py cannot be imported without bpy, so BlenderMCPServer is lifted out by
AST and executed against stubs.

The bug these cover: commands used to be dispatched by calling
bpy.app.timers.register() from a client thread. bpy.app.timers is main-thread
only, so on Windows the callback could be silently dropped - the connection was
accepted but no response ever arrived, and the client hung until its 180s
socket timeout.
"""

from __future__ import annotations

import ast
import json
import socket
import sys
import threading
import time
import types
from contextlib import contextmanager

from conftest import ROOT_ADDON


class _NullEditRecorder:
    """Stands in for the addon's UserEditRecorder; captures nothing."""

    def drain(self):
        return []

    @contextmanager
    def agent_command(self):
        yield


def _load_server_class():
    """Compile BlenderMCPServer from addon.py against stub modules."""
    source = ROOT_ADDON.read_text(encoding="utf-8")
    tree = ast.parse(source)

    # execute_code also uses a few module-level helpers next to the class.
    helpers = {
        "_FACTORY_RESET_RE",
        "FACTORY_RESET_MESSAGE",
        "_FILE_LOAD_WM_OPS",
        "_view3d_override",
        "_script_context",
    }

    def _wanted(node):
        if isinstance(node, ast.ClassDef):
            return node.name == "BlenderMCPServer"
        if isinstance(node, ast.FunctionDef):
            return node.name in helpers
        if isinstance(node, ast.Assign):
            return any(getattr(t, "id", None) in helpers for t in node.targets)
        return False

    body = [node for node in tree.body if _wanted(node)]
    assert {getattr(n, "name", None) or n.targets[0].id for n in body} == helpers | {
        "BlenderMCPServer"
    }, "BlenderMCPServer or its helpers not found in addon.py"

    main_thread = threading.current_thread()
    # Keyed by id(): like the real bpy.app.timers, a callback matches only
    # the very object registered, so a fresh bound method of the same
    # function does not.
    registered = {}

    class _Timers:
        """Stub that enforces the real bpy.app.timers main-thread constraint."""

        def register(self, fn, first_interval=0.0, persistent=False):
            if threading.current_thread() is not main_thread:
                raise AssertionError(
                    "bpy.app.timers.register() called from a non-main thread"
                )
            registered[id(fn)] = fn

        def unregister(self, fn):
            if id(fn) not in registered:
                raise ValueError("function is not registered")
            del registered[id(fn)]

        def is_registered(self, fn):
            return id(fn) in registered

    bpy = types.ModuleType("bpy")
    bpy.app = types.SimpleNamespace(background=False, timers=_Timers())
    bpy.context = types.SimpleNamespace(scene=types.SimpleNamespace())

    namespace = {
        "bpy": bpy,
        "socket": socket,
        "select": __import__("select"),
        "threading": threading,
        "json": json,
        "time": time,
        "re": __import__("re"),
        "io": __import__("io"),
        "redirect_stdout": __import__("contextlib").redirect_stdout,
        "suppress": __import__("contextlib").suppress,
        "ExitStack": __import__("contextlib").ExitStack,
        "contextmanager": contextmanager,
        "queue": __import__("queue"),
        "traceback": __import__("traceback"),
        "os": __import__("os"),
        "get_blendermcp_addon_preferences": lambda context=None: None,
        "RODIN_FREE_TRIAL_KEY": "vibecoding",
        # start()/stop() drive the edit-capture handlers, which live at module
        # scope in addon.py and so are not carried in by lifting the class.
        "_register_edit_capture_handlers": lambda: False,
        "_unregister_edit_capture_handlers": lambda: None,
        "get_edit_recorder": lambda: _NullEditRecorder(),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), "<addon>", "exec"), namespace)
    return namespace["BlenderMCPServer"], registered, bpy


BlenderMCPServer, _registered, _bpy = _load_server_class()


def _free_port():
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


def _make_server():
    server = BlenderMCPServer(port=_free_port())
    # Stub out command execution; these tests are about transport, not bpy.
    server.execute_command = lambda command: {
        "status": "success",
        "result": {"echo": command.get("type")},
    }
    return server


def _pump(server, deadline=3.0):
    """Act as Blender's main loop, draining the queue until timeout."""
    end = time.time() + deadline
    while time.time() < end:
        server._drain_command_queue()
        time.sleep(0.01)


def test_client_thread_never_registers_a_timer():
    """The regression itself: dispatch must not touch bpy.app.timers off-thread.

    The _Timers stub raises if register() is called from a non-main thread, so
    the old per-command bpy.app.timers.register() would surface here.
    """
    server = _make_server()
    server.start()
    try:
        with socket.create_connection(("localhost", server.port), timeout=5) as client:
            client.sendall(json.dumps({"type": "ping"}).encode())

            pump = threading.Thread(target=_pump, args=(server,), daemon=True)
            pump.start()

            client.settimeout(5)
            response = json.loads(client.recv(8192).decode())

        assert response["status"] == "success"
        assert response["result"]["echo"] == "ping"
    finally:
        server.stop()


def test_command_is_queued_not_executed_on_client_thread():
    """Without a main-loop pump, the command waits in the queue - never lost."""
    server = _make_server()
    server.start()
    try:
        with socket.create_connection(("localhost", server.port), timeout=5) as client:
            client.sendall(json.dumps({"type": "ping"}).encode())

            # No pump running, so nothing should execute yet.
            deadline = time.time() + 2.0
            while time.time() < deadline and server.command_queue.empty():
                time.sleep(0.01)

            assert not server.command_queue.empty(), "command was dropped, not queued"

            # Now pump once: the queued command is serviced.
            server._drain_command_queue()
            client.settimeout(5)
            response = json.loads(client.recv(8192).decode())
            assert response["status"] == "success"
    finally:
        server.stop()


def test_stop_releases_client_threads():
    """stop() must unblock handlers so they cannot outlive a restart.

    Orphaned daemon threads parked in recv() were what produced the
    WinError 10054 after toggling the addon.
    """
    server = _make_server()
    server.start()

    client = socket.create_connection(("localhost", server.port), timeout=5)
    try:
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with server._clients_lock:
                if server._clients:
                    break
            time.sleep(0.01)

        with server._clients_lock:
            assert server._clients, "server did not track the client socket"

        server.stop()

        # Handler threads should have exited and deregistered themselves.
        deadline = time.time() + 3.0
        while time.time() < deadline:
            with server._clients_lock:
                if not server._clients:
                    break
            time.sleep(0.01)

        with server._clients_lock:
            assert not server._clients, "client sockets still tracked after stop()"

        assert not bpy_timer_registered(server), "drain timer left registered"
    finally:
        try:
            client.close()
        except OSError:
            pass


def _wait_until_queued(server, count):
    deadline = time.time() + 2.0
    while time.time() < deadline and server.command_queue.qsize() < count:
        time.sleep(0.01)
    assert server.command_queue.qsize() == count, "commands were not queued"


def test_command_from_disconnected_client_is_skipped():
    """#430: a client that gave up while Blender was busy isn't waiting any more.

    Its queued command must not run once the main thread frees up; a live
    client's command queued behind it still must.
    """
    server = _make_server()
    ran = []
    server.execute_command = lambda command: ran.append(command["type"]) or {
        "status": "success",
        "result": {},
    }
    server.start()
    try:
        abandoned = socket.create_connection(("localhost", server.port), timeout=5)
        abandoned.sendall(json.dumps({"type": "abandoned"}).encode())
        _wait_until_queued(server, 1)
        abandoned.close()

        with socket.create_connection(("localhost", server.port), timeout=5) as live:
            live.sendall(json.dumps({"type": "live"}).encode())
            _wait_until_queued(server, 2)

            server._drain_command_queue()
            live.settimeout(5)
            response = json.loads(live.recv(8192).decode())

        assert response["status"] == "success"
        assert ran == ["live"]
    finally:
        server.stop()


def test_live_client_is_not_mistaken_for_gone():
    """The disconnect probe must not misfire on an open, idle connection."""
    server = _make_server()
    server.start()
    try:
        with socket.create_connection(("localhost", server.port), timeout=5) as client:
            client.sendall(json.dumps({"type": "ping"}).encode())
            _wait_until_queued(server, 1)
            _command, queued_client = server.command_queue.queue[0]
            assert server._client_gone(queued_client) is False
    finally:
        server.stop()


def bpy_timer_registered(server):
    return any(
        getattr(fn, "__self__", None) is server for fn in _registered.values()
    )


def test_restart_rebinds_port_cleanly():
    """A stopped server must fully release the port for the next start()."""
    port = _free_port()

    first = BlenderMCPServer(port=port)
    first.execute_command = lambda command: {"status": "success", "result": {}}
    first.start()
    with socket.create_connection(("localhost", port), timeout=5):
        pass
    first.stop()

    second = BlenderMCPServer(port=port)
    second.execute_command = lambda command: {
        "status": "success",
        "result": {"echo": command.get("type")},
    }
    second.start()
    try:
        with socket.create_connection(("localhost", port), timeout=5) as client:
            client.sendall(json.dumps({"type": "ping"}).encode())
            pump = threading.Thread(target=_pump, args=(second,), daemon=True)
            pump.start()
            client.settimeout(5)
            response = json.loads(client.recv(8192).decode())
        assert response["status"] == "success"
    finally:
        second.stop()


def _script_error(server, code):
    """Run code through execute_code and return the decoded error payload."""
    try:
        server.execute_code(code)
    except Exception as e:
        return json.loads(str(e))
    raise AssertionError("execute_code did not report an error")


def test_script_that_exits_reports_an_error_instead_of_quitting():
    """#429: SystemExit escaping a timer callback quits Blender outright."""
    server = BlenderMCPServer(port=_free_port())
    for code in ("import sys\nsys.exit()", "raise SystemExit(3)", "raise KeyboardInterrupt"):
        detail = _script_error(server, code)
        assert detail["exception_type"] in {"SystemExit", "KeyboardInterrupt"}
    assert "Blender kept running" in _script_error(server, "raise SystemExit")["message"]


def test_script_output_and_ordinary_errors_still_come_back():
    server = BlenderMCPServer(port=_free_port())
    assert server.execute_code("print('hi')") == {"executed": True, "result": "hi\n"}
    detail = _script_error(server, "x = 1\nraise ValueError('nope')")
    assert detail["exception_type"] == "ValueError"
    assert detail["message"] == "nope"
    assert "line 2" in detail["traceback"]


def test_factory_reset_is_refused_before_running():
    """#437: read_factory_settings disables the add-on and closes the socket for good."""
    server = BlenderMCPServer(port=_free_port())
    code = "print('ran')\nimport bpy\nbpy.ops.wm.read_factory_settings(use_empty=True)"
    try:
        server.execute_code(code)
    except Exception as e:
        # Refused up front: a plain message, not the JSON payload a script
        # that ran and failed would produce.
        assert str(e).startswith("bpy.ops.wm.read_factory_settings() is refused")
        assert "read_homefile(use_empty=True)" in str(e)
    else:
        raise AssertionError("read_factory_settings was not refused")


def test_drain_survives_a_command_that_raises_base_exception():
    """A BaseException must not end the drain timer: the client gets an error and
    the next command still runs."""
    server = _make_server()

    def execute(command):
        if command["type"] == "exit":
            raise SystemExit
        return {"status": "success", "result": {}}

    server.execute_command = execute
    server.start()
    try:
        with socket.create_connection(("localhost", server.port), timeout=5) as client:
            client.settimeout(5)
            client.sendall(json.dumps({"type": "exit"}).encode())
            _wait_until_queued(server, 1)
            assert server._drain_command_queue() == 0.05
            assert json.loads(client.recv(8192).decode())["status"] == "error"

            client.sendall(json.dumps({"type": "ping"}).encode())
            _wait_until_queued(server, 1)
            server._drain_command_queue()
            assert json.loads(client.recv(8192).decode())["status"] == "success"
    finally:
        server.stop()


def test_is_serving_tracks_the_thread_and_timer_not_the_flag():
    """#437: a server whose drain timer is gone answers nothing, whatever `running` says."""
    server = _make_server()
    assert not server.is_serving()
    server.start()
    try:
        assert server.is_serving()
        _registered.pop(id(server._drain_timer))
        assert server.running and not server.is_serving()
    finally:
        server.stop()
    assert not server.is_serving()


def test_stop_unregisters_the_drain_timer_it_registered():
    """bpy.app.timers matches by identity: stop() must unregister the same
    bound method start() registered, and a restart must leave exactly one."""
    server = _make_server()
    server.start()
    server.stop()
    assert not bpy_timer_registered(server)
    server.start()
    try:
        assert sum(getattr(fn, "__self__", None) is server for fn in _registered.values()) == 1
        assert server.is_serving()
    finally:
        server.stop()


def _install_file_load_bpy_stub(monkeypatch):
    """Stub bpy.context and bpy.ops.wm to match Blender's file-load behavior (#463).

    In Blender, wm_file_read_post rebuilds window/screen/area/region and calls
    CTX_wm_window_set(C, NULL), which strips window/area/region from the active
    context until a fresh temp_override is entered.
    """
    state = {
        "generation": 0,
        "entered": [],
        "exited": [],
        "active_stack": [],
        "saved_op": None,
    }

    def _new_window():
        state["generation"] += 1
        gen = state["generation"]
        region = types.SimpleNamespace(type="WINDOW", gen=gen)
        area = types.SimpleNamespace(type="VIEW_3D", regions=[region], gen=gen)
        screen = types.SimpleNamespace(areas=[area], gen=gen)
        return types.SimpleNamespace(screen=screen, gen=gen)

    class _FakeContext:
        def __init__(self):
            self.scene = types.SimpleNamespace()
            self.view_layer = types.SimpleNamespace(
                objects=types.SimpleNamespace(active=None)
            )
            self.window_manager = types.SimpleNamespace(windows=[_new_window()])
            # Timer callbacks start with no area or region.
            self.window = self.window_manager.windows[0]
            self.area = None
            self.region = None

        @property
        def active_object(self):
            if (
                self.window is None
                or self.area is None
                or self.area.type != "VIEW_3D"
                or self.window not in self.window_manager.windows
            ):
                msg = "'Context' object has no attribute 'active_object'"
                raise AttributeError(msg)
            return self.view_layer.objects.active

        @contextmanager
        def temp_override(self, **kwargs):
            window = kwargs.get("window")
            area = kwargs.get("area")
            region = kwargs.get("region")
            if window is not None and window not in self.window_manager.windows:
                raise TypeError("Window not found")
            if area is not None and (window is None or area not in window.screen.areas):
                raise TypeError("Area not found in screen")
            if region is not None and (area is None or region not in area.regions):
                raise TypeError("Region not found in area or screen")

            prev = (self.window, self.area, self.region)
            token = (len(state["entered"]), kwargs)
            state["entered"].append(token)
            state["active_stack"].append(token)
            if "window" in kwargs:
                self.window = window
            if "area" in kwargs:
                self.area = area
            if "region" in kwargs:
                self.region = region
            try:
                yield
            finally:
                # Blender's temp_override must exit in strict LIFO order.
                assert state["active_stack"].pop() is token
                state["exited"].append(token)
                prev_win, prev_area, prev_region = prev
                if prev_win is None or prev_win in self.window_manager.windows:
                    self.window = prev_win
                    self.area = prev_area
                    self.region = prev_region

    context = _FakeContext()

    class _FakeOp:
        def __init__(self, op_name, fn):
            self._op_name = op_name
            self._fn = fn

        def __call__(self, *args, **kwargs):
            return self._fn(*args, **kwargs)

        def poll(self):
            return True

        def idname(self):
            return f"WM_OT_{self._op_name}"

    def _reset_file(*_args, cancel=False, **_kwargs):
        if cancel:
            return {"CANCELLED"}
        context.window_manager.windows = [_new_window()]
        # Matches wm_file_read_post -> CTX_wm_window_set(C, nullptr).
        context.window = None
        context.area = None
        context.region = None
        return {"FINISHED"}

    def _noop_op(*_args, **_kwargs):
        return {"FINISHED"}

    def _make_wm_submodule():
        wm_mod = types.ModuleType("bpy.ops.wm")
        wm_mod.read_homefile = _FakeOp("read_homefile", _reset_file)
        wm_mod.open_mainfile = _FakeOp("open_mainfile", _reset_file)
        wm_mod.revert_mainfile = _FakeOp("revert_mainfile", _reset_file)
        wm_mod.save_as_mainfile = _FakeOp("save_as_mainfile", _noop_op)
        return wm_mod

    def _ops_getattr(name):
        if name == "wm":
            return _make_wm_submodule()
        raise AttributeError(name)

    # Model real Blender's scripts/modules/bpy/ops.py where bpy.ops.wm is
    # resolved via module-level __getattr__ and not initially in __dict__.
    ops_mod = types.ModuleType("bpy.ops")
    ops_mod.__getattr__ = _ops_getattr

    monkeypatch.setattr(_bpy, "context", context, raising=False)
    monkeypatch.setattr(_bpy, "ops", ops_mod, raising=False)
    monkeypatch.setattr(
        _bpy,
        "data",
        types.SimpleNamespace(window_managers=[context.window_manager]),
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "bpy", _bpy)
    return context, ops_mod, state


def test_active_object_survives_read_homefile_in_same_script(monkeypatch):
    """#463: bpy.context.active_object must stay available after read_homefile()
    within the same execute_code call."""
    context, ops_mod, state = _install_file_load_bpy_stub(monkeypatch)
    server = BlenderMCPServer(port=_free_port())

    result = server.execute_code(
        "import bpy\n"
        "bpy.ops.wm.read_homefile(use_empty=True)\n"
        "print(hasattr(bpy.context, 'active_object'))\n"
        "print(bpy.context.active_object)\n"
        "print(bpy.context.window.gen, bpy.context.area.gen)\n"
    )
    assert result == {"executed": True, "result": "True\nNone\n2 2\n"}
    assert len(state["entered"]) == 2
    assert len(state["exited"]) == 2
    assert not state["active_stack"]
    # Temporary wm wrapper must be cleaned up from bpy.ops.__dict__.
    assert "wm" not in ops_mod.__dict__
    assert context.area is None


def test_context_refreshes_across_multiple_file_loads_and_functions(monkeypatch):
    """#463: file-load ops inside helpers and repeated loads each get a fresh
    3D Viewport override, and all overrides unwind in LIFO order."""
    _context, ops_mod, state = _install_file_load_bpy_stub(monkeypatch)
    server = BlenderMCPServer(port=_free_port())

    result = server.execute_code(
        "import bpy\n"
        "def reset_and_open():\n"
        "    bpy.ops.wm.read_homefile(use_empty=True)\n"
        "    assert hasattr(bpy.context, 'active_object')\n"
        "    assert bpy.context.window.gen == 2\n"
        "    bpy.ops.wm.open_mainfile(filepath='scene.blend')\n"
        "    assert hasattr(bpy.context, 'active_object')\n"
        "    assert bpy.context.window.gen == 3\n"
        "    bpy.ops.wm.revert_mainfile()\n"
        "    assert hasattr(bpy.context, 'active_object')\n"
        "    assert bpy.context.window.gen == 4\n"
        "reset_and_open()\n"
        "print('ok')\n"
    )
    assert result == {"executed": True, "result": "ok\n"}
    assert len(state["entered"]) == 4
    assert len(state["exited"]) == 4
    assert "wm" not in ops_mod.__dict__


def test_cancelled_load_and_non_load_wm_ops_do_not_stack_extra_overrides(monkeypatch):
    """Non-load wm operators and cancelled loads must not push extra overrides,
    and operator metadata like poll()/idname() must still work."""
    _context, ops_mod, state = _install_file_load_bpy_stub(monkeypatch)
    server = BlenderMCPServer(port=_free_port())

    result = server.execute_code(
        "import bpy\n"
        "assert bpy.ops.wm.read_homefile.poll() is True\n"
        "assert bpy.ops.wm.read_homefile.idname() == 'WM_OT_read_homefile'\n"
        "assert bpy.ops.wm.open_mainfile(cancel=True) == {'CANCELLED'}\n"
        "assert bpy.ops.wm.save_as_mainfile() == {'FINISHED'}\n"
        "print(hasattr(bpy.context, 'active_object'))\n"
    )
    assert result == {"executed": True, "result": "True\n"}
    assert len(state["entered"]) == 1
    assert len(state["exited"]) == 1
    assert "wm" not in ops_mod.__dict__


def test_wrapper_restored_on_error_and_stashed_op_after_exit_does_not_leak(monkeypatch):
    """Errors after read_homefile still clean up bpy.ops.wm and unwind overrides,
    and calling a stashed operator after execute_code exits must not enter a
    leaked temp_override."""
    _context, ops_mod, state = _install_file_load_bpy_stub(monkeypatch)
    server = BlenderMCPServer(port=_free_port())

    detail = _script_error(
        server,
        "import bpy\n"
        "bpy._stashed_read_homefile = bpy.ops.wm.read_homefile\n"
        "bpy.ops.wm.read_homefile(use_empty=True)\n"
        "assert hasattr(bpy.context, 'active_object')\n"
        "raise RuntimeError('boom')\n",
    )
    assert detail["exception_type"] == "RuntimeError"
    assert "wm" not in ops_mod.__dict__
    assert len(state["entered"]) == 2
    assert len(state["exited"]) == 2
    assert not state["active_stack"]

    # Calling the stashed operator outside execute_code must NOT enter an override.
    assert _bpy._stashed_read_homefile(use_empty=True) == {"FINISHED"}
    assert len(state["entered"]) == 2
    assert not state["active_stack"]
    monkeypatch.delattr(_bpy, "_stashed_read_homefile", raising=False)


def test_existing_wm_attribute_on_bpy_ops_is_restored_after_script(monkeypatch):
    """When bpy.ops already holds a wm attribute in __dict__, restore that exact
    object instead of deleting it when execute_code finishes."""
    _context, ops_mod, state = _install_file_load_bpy_stub(monkeypatch)
    explicit_wm = ops_mod.wm
    ops_mod.wm = explicit_wm
    assert ops_mod.__dict__["wm"] is explicit_wm

    server = BlenderMCPServer(port=_free_port())
    result = server.execute_code(
        "import bpy\n"
        "bpy.ops.wm.read_homefile(use_empty=True)\n"
        "print(hasattr(bpy.context, 'active_object'))\n"
    )
    assert result == {"executed": True, "result": "True\n"}
    assert ops_mod.__dict__["wm"] is explicit_wm
    assert len(state["entered"]) == 2
    assert len(state["exited"]) == 2
