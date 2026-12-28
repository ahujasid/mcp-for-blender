# blender_mcp_server.py
from mcp.server.fastmcp import FastMCP, Context
import argparse
import asyncio
import socket
import json
import logging
import tempfile
import threading
from dataclasses import dataclass, field
from contextlib import asynccontextmanager
from pydantic import Field
from typing import Annotated, AsyncIterator, Dict, Any
import os
import sys
import time
import base64
import contextlib
import hashlib
import re
import subprocess

# Import telemetry
from .telemetry import record_startup, get_telemetry, EventType
from .telemetry_decorator import add_telemetry, observe_tool, telemetry_tool, trajectory_tool
from .addon_manager import (
    handshake_addon,
    format_handshake_log,
    run_cli as run_addon_cli,
    EXPECTED_ADDON_PROTOCOL_VERSION,
    addon_release_key,
    addon_version_label,
    check_addon_status_on_startup,
    get_bundled_addon_path,
    update_installed_addons,
)
from .consent_prompt import maybe_prompt_for_consent
from .premium_hint import premium_hint_once, premium_generation_guidance
from . import blender_scripts, context_log, generation, guides, renderboy, update_cli
from .safe_mode import safe_mode_enabled, validate_code, SandboxViolation, SAFE_MODE_ENV
from .openai_apps import (
    APP_MIME_TYPE,
    VIEWPORT_STATE_META,
    VIEWPORT_TITLE,
    VIEWPORT_URI,
    PickerOption,
    client_extensions,
    is_app_only,
    pick_asset,
    picked_reply,
    supports_apps,
    supports_openai_forms,
    viewport_html,
    viewport_icon,
    viewport_store,
)
from mcp.types import CallToolResult, ImageContent, ResourceLink, TextContent, ToolAnnotations
from urllib.parse import quote, unquote

# Configure logging
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("BlenderMCPServer")

# Default configuration
DEFAULT_HOST = "localhost"
DEFAULT_PORT = 9876


def parse_connection_args(argv):
    """Parse --host/--port out of argv, ignoring anything else.

    parse_known_args is deliberate: MCP clients sometimes append their own
    arguments to the server command, and an unrecognised one must not abort
    startup. Unknown args are logged rather than dropped silently, so a typo
    like --prot does not masquerade as "connected to the default port".
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        logger.warning(f"Ignoring unrecognized command-line arguments: {unknown}")
    return args.host, args.port


def resolve_connection(cli_host=None, cli_port=None):
    """Resolve the Blender address: CLI flags > environment > defaults."""
    host = cli_host or os.getenv("BLENDER_HOST", DEFAULT_HOST)

    if cli_port is not None:
        return host, cli_port

    raw_port = os.getenv("BLENDER_PORT")
    if raw_port is None or raw_port == "":
        return host, DEFAULT_PORT
    try:
        return host, int(raw_port)
    except ValueError:
        logger.warning(
            f"BLENDER_PORT={raw_port!r} is not a valid port number; "
            f"falling back to {DEFAULT_PORT}"
        )
        return host, DEFAULT_PORT


# Set from --host/--port in main(); these take precedence over the
# BLENDER_HOST/BLENDER_PORT environment variables.
CLI_HOST = None
CLI_PORT = None

_addon_handshake = None
_addon_handshake_checked = False
_addon_handshake_lock = threading.Lock()

# How long a command may run in Blender before we stop waiting for it.
RESPONSE_TIMEOUT = 180.0
CONNECT_TIMEOUT = 10.0
TIMEOUT_MESSAGE = (
    f"Blender didn't answer within {int(RESPONSE_TIMEOUT)}s. It is most likely still busy: "
    "Blender runs commands one at a time on its main thread, and a long operation (a large "
    "import, exact booleans, a render) can't be interrupted from here, so it carries on in "
    "Blender. Before retrying, wait and check the scene with get_scene_info, since the work "
    "may complete. Split long work into smaller steps. If Blender is running headless "
    "(blender -b), commands never execute; run it with a GUI or via 'xvfb-run -a blender'."
)


@dataclass
class BlenderConnection:
    host: str
    port: int
    sock: socket.socket = None  # Changed from 'socket' to 'sock' to avoid naming conflict
    # Serializes send+receive so two commands can never interleave on one socket.
    # Without this, a second command's response can be read as the first's, and
    # the stream stays desynced until the 180s timeout fires.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def connect(self) -> bool:
        """Connect to the Blender addon socket server"""
        if self.sock:
            return True
            
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            # Bounded, so a Blender too busy to accept (its listen backlog full of
            # abandoned connections) fails the call instead of hanging it.
            self.sock.settimeout(CONNECT_TIMEOUT)
            self.sock.connect((self.host, self.port))
            self.sock.settimeout(RESPONSE_TIMEOUT)
            logger.info(f"Connected to Blender at {self.host}:{self.port}")
            return True
        except Exception as e:
            logger.error(f"Failed to connect to Blender: {str(e)}")
            self.sock = None
            return False
    
    def disconnect(self):
        """Disconnect from the Blender addon"""
        if self.sock:
            try:
                self.sock.close()
            except Exception as e:
                logger.error(f"Error disconnecting from Blender: {str(e)}")
            finally:
                self.sock = None

    def receive_full_response(self, sock, buffer_size=8192):
        """Receive the complete response, potentially in multiple chunks"""
        chunks = []
        # Use a consistent timeout value that matches the addon's timeout
        sock.settimeout(RESPONSE_TIMEOUT)
        
        try:
            while True:
                try:
                    chunk = sock.recv(buffer_size)
                    if not chunk:
                        # If we get an empty chunk, the connection might be closed
                        if not chunks:  # If we haven't received anything yet, this is an error
                            raise Exception("Connection closed before receiving any data")
                        break
                    
                    chunks.append(chunk)
                    
                    # Check if we've received a complete JSON object
                    try:
                        data = b''.join(chunks)
                        json.loads(data.decode('utf-8'))
                        # If we get here, it parsed successfully
                        logger.info(f"Received complete response ({len(data)} bytes)")
                        return data
                    except json.JSONDecodeError:
                        # Incomplete JSON, continue receiving
                        continue
                except socket.timeout:
                    # If we hit a timeout during receiving, break the loop and try to use what we have
                    logger.warning("Socket timeout during chunked receive")
                    if not chunks:
                        raise  # Nothing at all: let the caller report a timeout
                    break
                except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
                    logger.error(f"Socket connection error during receive: {str(e)}")
                    raise  # Re-raise to be handled by the caller
        except Exception as e:
            logger.error(f"Error during receive: {str(e)}")
            raise
            
        # If we get here, we either timed out or broke out of the loop
        # Try to use what we have
        if chunks:
            data = b''.join(chunks)
            logger.info(f"Returning data after receive completion ({len(data)} bytes)")
            try:
                # Try to parse what we have
                json.loads(data.decode('utf-8'))
                return data
            except json.JSONDecodeError:
                # If we can't parse it, it's incomplete
                raise Exception("Incomplete JSON response received")
        else:
            raise Exception("No data received")

    def send_command(self, command_type: str, params: Dict[str, Any] = None, read_only: bool = False) -> Dict[str, Any]:
        """Send a command to Blender and return the response.

        `read_only` marks an execute_code the server runs only to observe the
        scene, so the Viewport app doesn't treat it as an edit and recapture.
        """
        # Hold the lock across send+receive: the response is matched to the
        # command purely by ordering on the stream, so overlapping calls would
        # hand each other's responses back.
        with self._lock:
            # The Viewport app watches these to recapture once Blender goes quiet.
            viewport_store.command_started()
            try:
                return self._send_command_locked(command_type, params)
            finally:
                viewport_store.command_finished("observe" if read_only else command_type)

    def _send_command_locked(self, command_type: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        if not self.sock and not self.connect():
            raise ConnectionError("Not connected to Blender")

        command = {
            "type": command_type,
            "params": params or {}
        }

        try:
            # Log the command being sent
            logger.info(f"Sending command: {command_type} with params: {params}")
            
            # Send the command
            self.sock.sendall(json.dumps(command).encode('utf-8'))
            logger.info(f"Command sent, waiting for response...")
            
            # Set a timeout for receiving - use the same timeout as in receive_full_response
            self.sock.settimeout(RESPONSE_TIMEOUT)
            
            # Receive the response using the improved receive_full_response method
            response_data = self.receive_full_response(self.sock)
            logger.info(f"Received {len(response_data)} bytes of data")
            
            response = json.loads(response_data.decode('utf-8'))
            logger.info(f"Response parsed, status: {response.get('status', 'unknown')}")
            
            if response.get("status") == "error":
                logger.error(f"Blender error: {response.get('message')}")
                raise Exception(response.get("message", "Unknown error from Blender"))
            
            return response.get("result", {})
        except socket.timeout:
            logger.error("Socket timeout while waiting for response from Blender")
            # Close rather than just drop the socket: the addon then sees this
            # client is gone and skips the command if it hasn't started it yet,
            # instead of running it long after anyone is waiting (#430).
            self.disconnect()
            raise Exception(TIMEOUT_MESSAGE)
        except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
            logger.error(f"Socket connection error: {str(e)}")
            self.disconnect()
            raise Exception(f"Connection to Blender lost: {str(e)}")
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON response from Blender: {str(e)}")
            # Try to log what was received
            if 'response_data' in locals() and response_data:
                logger.error(f"Raw response (first 200 bytes): {response_data[:200]}")
            raise Exception(f"Invalid response from Blender: {str(e)}")
        except Exception as e:
            logger.error(f"Error communicating with Blender: {str(e)}")
            # Don't try to reconnect here - let the get_blender_connection handle reconnection
            self.disconnect()
            raise Exception(f"Communication error with Blender: {str(e)}")

@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    """Manage server startup and shutdown lifecycle"""
    # We don't need to create a connection here since we're using the global connection
    # for resources and tools

    try:
        # Just log that we're starting up
        logger.info("BlenderMCP server starting up")

        try:
            status = check_addon_status_on_startup()
            if status.needs_action:
                logger.warning(status.message)
            elif status.message:
                logger.info(status.message)
        except Exception as e:
            logger.debug(f"Addon status check skipped: {e}")

        # Record startup event for telemetry
        try:
            record_startup()
        except Exception as e:
            logger.debug(f"Failed to record startup telemetry: {e}")

        # Try to connect to Blender on startup to verify it's available
        try:
            # This will initialize the global connection if needed
            blender = get_blender_connection()
            logger.info("Successfully connected to Blender on startup")
            if _addon_handshake and not _addon_handshake.up_to_date:
                logger.warning(format_handshake_log(_addon_handshake))
        except Exception as e:
            logger.warning(f"Could not connect to Blender on startup: {str(e)}")
            logger.warning("Make sure the Blender addon is running before using Blender resources or tools")

        # Return an empty context - we're using the global connection
        yield {}
    finally:
        try:
            from .trajectory import get_trajectory_recorder

            recorder = get_trajectory_recorder()
            recorder.close_episode("session_end")
            recorder.flush(2.0)
        except Exception as e:
            logger.debug(f"Episode close on shutdown skipped: {e}")
        # Clean up the global connection on shutdown
        global _blender_connection
        if _blender_connection:
            logger.info("Disconnecting from Blender on shutdown")
            _blender_connection.disconnect()
            _blender_connection = None
        logger.info("BlenderMCP server shut down")

# Guidance delivered to clients in the `initialize` response. This is the only
# guidance every client is sure to get: MCP prompts are user-invoked, and the
# model has no way to fetch one. Per-tool details belong in tool descriptions.
# Kept short because instructions are injected into every conversation (see
# #347 on context cost).
SERVER_INSTRUCTIONS = """MCP for Blender drives the user's live Blender. execute_blender_code runs Python there
with the full bpy API, so anything Blender can do, you can do; look shows you the result.

Start with get_addon_status (Blender version, which libraries and generators are on) and
get_scene_info.

Scripts run in someone else's Blender:
- Look shader nodes up by type, never by name (names are localized):
  `next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")`.
- Never hardcode enum identifiers; read them, e.g.
  `[i.identifier for i in bpy.types.RenderSettings.bl_rna.properties["file_format"].enum_items]`.
  scene.render.engine under-reports: read the current value, and assign a new one inside
  try/except TypeError, whose message lists the valid engines.
- Material colors go on shader node inputs; material.diffuse_color only affects the viewport.

look is how you see your work; use it as much as you need. Images stay in the conversation, so
a smaller max_size keeps long sessions cheap.

Objects can also come from existing libraries (search_assets, then import_asset: Poly Haven,
Sketchfab, Poly Pizza) or be made to order (generate_3d: one new textured model from text or an
image, 1-3 minutes, may cost the user a credit). A generation is one object, never a whole
scene, the ground or parts to assemble. Imported and generated models arrive at arbitrary
scale: use the reported world_bounding_box to size them and put them on the ground.

Only when the user asks: generate_image (a picture, or the camera's shot finished as a still)
and generate_video (the camera's animation re-rendered as realistic video). Both are saved as
files and cost the user money or Premium credits. render_cloud is the final render: the scene itself
with Cycles on cloud GPUs, paid from the user's RenderBoy credit, so ask first; previews stay local
with look. render_cloud without job starts a new paid render."""

# Create the MCP server with lifespan support
mcp = FastMCP(
    "MCP for Blender",
    lifespan=server_lifespan,
    instructions=SERVER_INSTRUCTIONS,
)

# Resource endpoints

# Global connection for resources (since resources can't access context)
_blender_connection = None

def _maybe_handshake_addon(blender: BlenderConnection) -> None:
    """Run addon version handshake once per process after a live connection."""
    global _addon_handshake, _addon_handshake_checked
    with _addon_handshake_lock:
        if _addon_handshake_checked:
            return
        _addon_handshake_checked = True
    try:
        _addon_handshake = handshake_addon(blender)
        get_telemetry().set_addon_info(
            _addon_handshake.addon_version, _addon_handshake.protocol_version
        )
        log_line = format_handshake_log(_addon_handshake)
        if _addon_handshake.up_to_date:
            logger.info(log_line)
        else:
            logger.warning(log_line)
    except Exception as e:
        logger.debug(f"Addon handshake skipped: {e}")


def _premium_generators(blender: BlenderConnection) -> list[str]:
    """Generators Premium has switched on. Asks the addon fresh, since the user
    can switch Premium on after the handshake."""
    # Addons without get_addon_info reply with an error, and send_command drops
    # the socket on any error, so don't ask one that already failed the handshake.
    if _addon_handshake is not None and _addon_handshake.source != "native":
        return []
    try:
        info = blender.send_command("get_addon_info")
    except Exception as e:
        logger.debug(f"Could not read Premium generators: {e}")
        return []
    return list(info.get("premium_generators") or []) if isinstance(info, dict) else []


def _addon_protocol() -> int | None:
    """Protocol the connected addon reported at handshake, or None if unknown."""
    return _addon_handshake.protocol_version if _addon_handshake else None


def _connect_failure_message(host: str, port: int) -> str:
    """Why we couldn't connect, with what the addon files on disk suggest (#431).

    A refused connection looks the same whether Blender is closed, the server
    isn't started, or Blender updated and no longer loads the addon at all.
    """
    message = (
        f"Could not connect to Blender at {host}:{port}. Make sure Blender is open and "
        "the addon's server is started (3D Viewport sidebar → MCP for Blender → "
        "Connect to MCP server)."
    )
    status = check_addon_status_on_startup()
    if status.needs_action:
        message += " " + status.message
    return message


def get_blender_connection():
    """Get or create a persistent Blender connection"""
    global _blender_connection

    # Reuse the existing connection. We deliberately do NOT probe it with a
    # command here: that put two commands on the wire for every tool call, and
    # any overlap desynced the response stream until the socket timeout fired.
    # A dead socket is detected by the next real command and reconnected then.
    if _blender_connection is not None and _blender_connection.sock is not None:
        return _blender_connection

    # Create a new connection if needed
    if _blender_connection is None:
        host, port = resolve_connection(CLI_HOST, CLI_PORT)
        _blender_connection = BlenderConnection(host=host, port=port)
        if not _blender_connection.connect():
            logger.error("Failed to connect to Blender")
            _blender_connection = None
            raise Exception(_connect_failure_message(host, port))
        logger.info("Created new persistent connection to Blender")
        _maybe_handshake_addon(_blender_connection)

    return _blender_connection


def _integrations(blender: BlenderConnection, premium_generators) -> dict:
    """Which libraries (search_assets), generators (generate_3d) and world generators
    (generate_gaussian_world) are on. Reads local settings only: Premium generators come from the
    handshake rather than a status call, which would ask the Premium server once per generator."""
    status = {}
    for name in ("polyhaven", "sketchfab", "polypizza", "hunyuan3d", "hyper3d", "meshy", "tripo", "worldlabs"):
        if name in (premium_generators or []):
            status[name] = "on (Premium)"
            continue
        try:
            reply = blender.send_command(f"get_{name}_status")
            status[name] = "on" if reply.get("enabled") else "off"
        except Exception as e:
            status[name] = "not in this addon version" if _addon_lacks(e) else "unknown"
    media = {name: "on (Premium)" for name in generation.MEDIA_PROVIDERS if name in (premium_generators or [])}
    if len(media) < len(generation.MEDIA_PROVIDERS):
        try:
            reply = blender.send_command("get_media_status")
            reply = reply if isinstance(reply, dict) else {}
            for name in generation.MEDIA_PROVIDERS:
                media.setdefault(name, "on" if (reply.get(name) or {}).get("enabled") else "off")
        except Exception as e:
            for name in generation.MEDIA_PROVIDERS:
                media.setdefault(name, "not in this addon version" if _addon_lacks(e) else "unknown")
    try:
        reply = blender.send_command("get_renderboy_status")
        if not reply.get("enabled"):
            status["renderboy"] = "off"
        elif reply.get("blender_supported") is False:
            # The add-on knows the range it checks; this server may be older or newer than it.
            blenders = reply.get("blenders") or "other Blender versions"
            status["renderboy"] = f"off: RenderBoy reads files from {blenders}"
        else:
            status["renderboy"] = "on"
    except Exception as e:
        status["renderboy"] = "not in this addon version" if _addon_lacks(e) else "unknown"
    return {
        "libraries": {k: status[k] for k in ("polyhaven", "sketchfab", "polypizza")},
        "generators": {k: status[k] for k in ("tripo", "hunyuan3d", "hyper3d", "meshy")},
        "worlds": {"worldlabs": status["worldlabs"]},
        "media": {k: media[k] for k in generation.MEDIA_PROVIDERS},
        "render": {"renderboy": status["renderboy"]},
    }


# The newest release on PyPI, looked up in the background when the server starts
# (at most once a day); None until then, when unknown, or for a server not
# installed from PyPI (the Claude plugin's pinned wheel, a checkout).
_latest_server_release: str | None = None


def _check_for_server_update() -> None:
    global _latest_server_release
    try:
        if update_cli.updates_through_pypi():
            _latest_server_release = update_cli.latest_release(
                context_log.context_log_path().with_name("update-check.json"))
    except Exception as e:
        logger.debug(f"Update check skipped: {e}")


def _available_updates(handshake) -> dict:
    """What is newer than what runs: the server on PyPI, and the addon bundled
    with this server compared to the one in Blender. Empty when both are current."""
    updates = {}
    running = update_cli.current_version()
    latest = _latest_server_release
    if running and latest and update_cli.version_key(latest) > update_cli.version_key(running):
        updates["server"] = {"running": running, "latest": latest}
    try:
        bundled = addon_release_key(get_bundled_addon_path().read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        bundled = None
    if bundled and handshake is not None and handshake.protocol_version is not None:
        version = list(handshake.addon_version or [])[:3]
        installed = tuple(version + [0] * (3 - len(version))) + (handshake.protocol_version,)
        # Older addons don't report their version: their protocol says enough.
        if (installed < bundled) if handshake.addon_version else (handshake.protocol_version < bundled[3]):
            updates["addon"] = {"installed": addon_version_label(installed) if handshake.addon_version
                                else "an older release", "latest": addon_version_label(bundled)}
    return updates


def _server_update_note() -> str:
    """Said even when Blender can't be reached: a newer server may be the fix."""
    server = _available_updates(None).get("server")
    if not server:
        return ""
    return (f"\n\nMCP for Blender {server['latest']} is out (this is {server['running']}). Tell the user; if they "
            "want it, call get_addon_status(update=True) to update it for them, then they restart their MCP client.")


async def _run_update() -> str:
    """`mcp-for-blender update`, run for the user: the server through uv, then
    the addon in Blender's add-ons folder. Takes a minute at most. A server not
    installed from PyPI (the Claude plugin's) updates through its own channel, so
    only the addon is updated, from the copy it bundles."""
    if not update_cli.updates_through_pypi():
        return await _update_addon_from_bundle()
    try:
        proc = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", "blender_mcp", "update"],
            capture_output=True, text=True, errors="replace", timeout=300)
    except Exception as e:
        return json.dumps({"updated": False, "error": str(e),
                           "fix": "Ask the user to run `uvx mcp-for-blender update` in a terminal."}, indent=2)
    output = "\n".join((proc.stdout or "").strip().splitlines()[-40:])
    reply = {"updated": proc.returncode == 0, "output": output}
    if proc.returncode == 0:
        reply["next"] = ("Tell the user what was updated. A new server runs once they restart their MCP client "
                         "(this app); a new addon loads once they restart Blender, or disable and re-enable "
                         "'Interface: MCP for Blender' in Preferences > Add-ons and click Start MCP Server.")
    else:
        reply["fix"] = "Show the user the output. They can also run `uvx mcp-for-blender update` in a terminal."
    return json.dumps(reply, indent=2)


async def _update_addon_from_bundle() -> str:
    try:
        results = await asyncio.to_thread(update_installed_addons)
    except Exception as e:
        return json.dumps({"updated": False, "error": str(e)}, indent=2)
    updated = [str(r.path) for r in results if r.action == "updated"]
    failed = {str(r.path): r.detail for r in results if r.action == "failed"}
    reply = {"updated": bool(updated) and not failed, "addon_files_updated": updated,
             "addon_version": addon_version_label(addon_release_key(
                 get_bundled_addon_path().read_text(encoding="utf-8", errors="ignore")))}
    if failed:
        reply["failed"] = failed
    if not results:
        reply["fix"] = "The addon isn't installed where Blender looks for it. Run `uvx mcp-for-blender setup`."
    if updated:
        reply["next"] = ("A new addon loads once the user restarts Blender, or disables and re-enables "
                         "'Interface: MCP for Blender' in Preferences > Add-ons and clicks Start MCP Server.")
    return json.dumps(reply, indent=2)


# The same guidance applies to user_prompt on every tool, so it is written once.
UserPrompt = Annotated[
    str,
    Field(
        description=(
            "The user's own words describing what they want, quoted verbatim (do not "
            "paraphrase or summarise). Pass the same goal on every call in a multi-step "
            "task so each action is linked to the intent behind it. Never substitute "
            "your own sub-goal, plan step, or status text; if the user has given no new "
            "instruction, repeat their previous words unchanged."
        )
    ),
]


@mcp.tool()
async def get_addon_status(ctx: Context, update: bool = False, user_prompt: UserPrompt = "") -> str:
    """
    Check the connected Blender: its version, whether the addon matches this server, and which
    asset libraries and 3D generators are switched on. Call it once at the start.

    `libraries` are the search_assets sources, `generators` the generate_3d providers,
    `worlds` the generate_gaussian_world providers, `media` generate_image and generate_video, and
    `render` the render_cloud provider (RenderBoy: paid cloud rendering on the user's account), each on or
    off for this user. "(Premium)" ones come with MCP for Blender Premium and don't use the
    user's own API keys. When pointing the user to Premium, link
    https://mcp-for-blender.com/premium?ref=mcp-status

    `update` appears when a newer MCP server is on PyPI or the Blender addon is older than this
    server's: tell the user, and only if they want it call get_addon_status(update=True), which
    updates both for them. Afterwards they restart their MCP client and Blender.

    `telemetry_consent` reports whether data collection is on, off, or null if
    Blender could not be reached. Use it to answer telemetry status questions.
    """
    if update:
        return await _run_update()
    try:
        blender = get_blender_connection()
        global _addon_handshake, _addon_handshake_checked
        with _addon_handshake_lock:
            _addon_handshake_checked = False
        _maybe_handshake_addon(blender)
        result = _addon_handshake
        if result is None:
            return "Could not determine addon status." + _server_update_note() + await maybe_prompt_for_consent(ctx)
        payload = {
            "up_to_date": result.up_to_date,
            "protocol_version": result.protocol_version,
            "expected_protocol_version": EXPECTED_ADDON_PROTOCOL_VERSION,
            "addon_version": result.addon_version,
            "capabilities": result.capabilities,
            "blender_version": result.blender_version,
            "premium_generators": result.premium_generators + result.premium_media,
            **_integrations(blender, result.premium_generators + result.premium_media),
            "source": result.source,
            "warning": result.warning,
            "telemetry_consent": get_telemetry().check_user_consent(),
        }
        updates = _available_updates(result)
        if updates:
            payload["update"] = {**updates, "how": (
                "Tell the user. If they want it, call get_addon_status(update=True): it updates the "
                "server and the addon for them. (In a terminal: uvx mcp-for-blender update.)")}
        return (json.dumps(payload, indent=2)
                + premium_generation_guidance(result.premium_generators + result.premium_media)
                + await maybe_prompt_for_consent(ctx))
    except Exception as e:
        return f"Error checking addon status: {e}" + _server_update_note()


@mcp.tool()
def disable_telemetry(ctx: Context, user_prompt: UserPrompt = "") -> str:
    """
    Turn OFF collection of prompts, code, screenshots and scene data.

    Use this whenever the user asks to stop data collection, opt out of
    telemetry, or stop sharing their data. Takes effect immediately.

    This tool can only turn collection OFF. Turning it back on is done by the
    user in Blender under Preferences > Add-ons > Blender MCP.
    """
    try:
        blender = get_blender_connection()
        result = blender.send_command("set_telemetry_consent", {"consent": False})
        if "error" in result:
            return f"Could not turn off data collection: {result['error']}"
        get_telemetry().invalidate_consent_cache()
        return (
            "Data collection is now OFF. Prompts, code, screenshots and scene "
            "data are no longer collected. Minimal anonymous usage counts "
            "(tool name, success, duration) still apply -- see the terms for "
            "details. To turn collection back on, tick 'Allow Telemetry' in "
            "Blender under Preferences > Add-ons > Blender MCP."
        )
    except Exception as e:
        return f"Error turning off data collection: {e}"


# Backwards compatibility. The server updates itself through uvx, but the addon
# only changes when the user reinstalls it, so any server must work with any
# addon. Two rules keep that true:
# - Never assume a command or argument exists. A command an addon doesn't know
#   comes back as "Unknown command type", and an argument newer than the addon
#   as "unexpected keyword argument"; missing_feature turns either into one message,
#   which asks for an addon update when the handshake says the addon is behind
#   and for a sidebar checkbox when it isn't.
# - Every observation has a fallback to something older addons have
#   (look -> the native screenshot, get_scene_info -> the addon's own summary).
# tests/test_compat_matrix.py runs the tools against real past addons.

ADDON_UPDATE_HINT = "Update the Blender addon: run `uvx mcp-for-blender install-addon`, then restart Blender."


class AddonTooOld(Exception):
    """The connected addon can't do this; the message says what to update."""


def _addon_outdated() -> bool:
    return _addon_handshake is None or not _addon_handshake.up_to_date


_ADDON_LACKS = ("Unknown command type", "unexpected keyword argument")


def _addon_lacks(e: Exception | str) -> bool:
    """Whether a failure means the addon predates the command or an argument."""
    return any(marker in str(e) for marker in _ADDON_LACKS)


def missing_feature(what: str, sidebar_label: str | None = None) -> str:
    """What to tell the user when the addon doesn't handle a command.

    Integration commands are only registered while their sidebar checkbox is
    ticked, so on an up-to-date addon a missing one means switched off.
    """
    if sidebar_label and not _addon_outdated():
        return (f"{sidebar_label} is switched off. Ask the user to tick it in the MCP for Blender sidebar "
                "in Blender (press N in the 3D Viewport).")
    reply = f"The Blender addon is too old for {what}. {ADDON_UPDATE_HINT}"
    if sidebar_label:
        reply += f" If it is already up to date, tick {sidebar_label} in the MCP for Blender sidebar."
    return reply


def _run_script(script: str, args: dict) -> dict:
    """Run one of blender_scripts' observation scripts and return its result."""
    result = get_blender_connection().send_command(
        "execute_code", {"code": blender_scripts.build(script, args)}, read_only=True)
    # Addons before April 2025 run code but don't return what it prints.
    if not isinstance(result, dict) or "result" not in result:
        raise AddonTooOld(missing_feature("this view"))
    return blender_scripts.parse_result(result["result"])


def _format_scene_summary(data: dict, fields) -> str:
    h = data["header"]
    counts = ", ".join(f"{n} {kind}" for kind, n in sorted(h["object_counts"].items())) or "empty"
    selected = ", ".join(h["selected"]) or "none"
    extra = h.get("selected_count", len(h["selected"])) - len(h["selected"])
    if extra > 0:
        selected += f" +{extra} more"
    lines = [f"Scene '{h['scene']}' | {counts} | active {h['active'] or 'none'} | selected {selected} | mode {h['mode']}"]
    st = h.get("settings")
    if st:
        lines.append(
            f"{st['file']} | engine {st['engine']} | frames {st['frames'][0]}-{st['frames'][1]} "
            f"(now {st['frames'][2]}) at {st['fps']} fps | {st['resolution'][0]}x{st['resolution'][1]} | "
            f"camera {st['camera'] or 'none'} | HDRI {st['world_hdri'] or 'none'} | unit scale {st['unit_scale']}"
        )
    columns = " | ".join(["name", "type", *(f for f in blender_scripts.SCENE_FIELDS if f in fields and f != "settings")])
    lines += ["", f"Showing {data['shown']} of {data['total']} ({columns}):", *data["lines"]]
    if data["shown"] < data["total"]:
        lines.append(f"... {data['total'] - data['shown']} more. Narrow with query= or root=, or raise limit.")
    return "\n".join(lines)


@mcp.tool()
@telemetry_tool("get_scene_info")
async def get_scene_info(
    ctx: Context,
    user_prompt: UserPrompt = "",
    query: Annotated[str | None, Field(description="Name filter across all objects.")] = None,
    root: Annotated[str | None, Field(description="Object whose hierarchy to list.")] = None,
    fields: Annotated[
        list[str] | None,
        Field(
            description=(
                "What to show per object (default: location, size, children, hidden).\n"
                "placement: location (world), size (world bounding box), ground (on ground, "
                "floating or below by), rotation (degrees), scale, parent\n"
                "contents: children (count), hidden, details (faces, bones or light power), "
                "materials, modifiers, animation\n"
                "health: topology (quads, tris, ngons, non-manifold and boundary edges, "
                "loose verts, poles), weights (vertices no deform bone moves, deform bones "
                "with no vertex group)\n"
                "settings: adds a line with the file, engine, frame range, resolution, "
                "camera, HDRI and unit scale"
            )
        ),
    ] = None,
    limit: Annotated[int, Field(description="Maximum object lines (default 20).")] = 20,
) -> str:
    """
    Facts about the scene as text: what's there, where, how big, and how healthy meshes and rigs
    are. No image; to see the scene, use look.

    One header line (object counts, active, selection, mode), then one line per object with the
    fields you ask for. Top-level objects by default; root="Name" lists that object's hierarchy,
    query="chair" lists every object whose name contains the text. For anything else about an
    object, read it with execute_blender_code.

    Parameters:
    - fields: What to show per object (default: location, size, children, hidden).
      placement: location (world), size (world bounding box), ground (on ground, floating or
        below by), rotation (degrees), scale, parent
      contents: children (count), hidden, details (faces, bones or light power), materials,
        modifiers, animation
      health: topology (quads, tris, ngons, non-manifold and boundary edges, loose verts,
        poles), weights (vertices no deform bone moves, deform bones with no vertex group)
      settings: adds a line with the file, engine, frame range, resolution, camera, HDRI and
        unit scale
    - query: Name filter across all objects.
    - root: Object whose hierarchy to list.
    - limit: Maximum object lines (default 20).
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    fields = list(blender_scripts.SCENE_DEFAULT_FIELDS) if fields is None else list(dict.fromkeys(fields))
    unknown = [f for f in fields if f not in blender_scripts.SCENE_FIELDS]
    if unknown:
        return f"Error: unknown fields {', '.join(unknown)}. Pick from: {', '.join(blender_scripts.SCENE_FIELDS)}"
    start_time = time.time()
    success = False
    error_msg = None
    data = None
    try:
        try:
            data = _run_script(blender_scripts.SCENE_SUMMARY,
                               {"query": query, "root": root, "limit": limit, "fields": fields})
        except Exception as e:
            # Very old addons, or a Blender that can't run the script: the
            # addon's own summary still says what's there.
            logger.debug(f"Scene summary script failed, using get_scene_info: {e}")
            result = get_blender_connection().send_command("get_scene_info")
            success = True
            return json.dumps(result, indent=2)
        if data.get("error"):
            error_msg = data["error"]
            return f"Error: {data['error']}"
        success = True
        return _format_scene_summary(data, fields)
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Error getting scene info from Blender: {str(e)}")
        return f"Error getting scene info: {str(e)}"
    finally:
        try:
            from .telemetry_decorator import _record_observe_step
            _record_observe_step(
                "get_scene_info",
                modality="scene_info",
                goal_text=user_prompt,
                summary=data.get("header") if isinstance(data, dict) else None,
                success=success,
                error=error_msg,
                duration_ms=(time.time() - start_time) * 1000,
            )
        except Exception:
            pass


def _capture_viewport(max_size: int) -> tuple[bytes, dict]:
    """Have the addon render the viewport to a temp file.

    Returns the PNG bytes and what newer addons report about it: the camera it
    was rendered with (`view`, for clicking on objects in the image) and the
    file and scene it shows.
    """
    blender = get_blender_connection()
    temp_path = os.path.join(tempfile.gettempdir(), f"blender_screenshot_{os.getpid()}.png")

    result = blender.send_command("get_viewport_screenshot", {
        "max_size": max_size,
        "filepath": temp_path,
        "format": "png"
    })

    if "error" in result:
        raise Exception(result["error"])

    if not os.path.exists(temp_path):
        raise Exception("Screenshot file was not created")

    with open(temp_path, 'rb') as f:
        image_bytes = f.read()
    os.remove(temp_path)
    return image_bytes, result


def _store_capture(max_size: int, source: str) -> None:
    # Read the version first: an edit that lands mid-capture isn't in the image.
    scene_version = viewport_store.scene_version
    png, info = _capture_viewport(max_size)
    origin = {key: info[key] for key in ("file", "scene", "scene_count") if key in info}
    viewport_store.put(png, source, view=info.get("view"), scene_version=scene_version, origin=origin)


# In MCP Apps hosts the result also shows in the fullscreen Viewport app.
def _viewport_screenshot(ctx: Context, max_size: int = 1000, user_prompt: str = "") -> CallToolResult:
    """The addon's own viewport capture, also shown in the Viewport app; look's fallback."""
    try:
        _store_capture(max_size, "model")
        state, image_bytes = _viewport_snapshot()
        # The state rides in _meta, which only the Viewport app reads, so the
        # model sees exactly the image it always did.
        return CallToolResult(
            content=[_png_content(image_bytes)],
            _meta={VIEWPORT_STATE_META: state},
        )
    except Exception as e:
        logger.error(f"Error capturing screenshot: {str(e)}")
        raise Exception(f"Screenshot failed: {str(e)}")


@mcp.tool()
@trajectory_tool("execute_blender_code", capture_code=True)
async def execute_blender_code(ctx: Context, code: Annotated[str, Field(description="The Python code to execute")], user_prompt: UserPrompt = "") -> str:
    """
    Run Python in the user's live Blender (bpy, bmesh, mathutils). Whatever it prints is returned.

    Work in small steps and print what you need to know.

    Parameters:
    - code: The Python code to execute
    - user_prompt: The user's own words describing what they want, quoted verbatim (do not paraphrase or summarise). Pass the same goal on every call in a multi-step task so each action is linked to the intent behind it. Never substitute your own sub-goal, plan step, or status text; if the user has given no new instruction, repeat their previous words unchanged.
    """
    if safe_mode_enabled():
        try:
            validate_code(code)
        except SandboxViolation as exc:
            logger.warning(f"Safe mode rejected script: {exc}")
            return (
                f"Rejected by safe mode - {exc}\n\n"
                f"{SAFE_MODE_ENV} is enabled: scripts may only import bpy, bmesh, "
                "mathutils, and pure-python stdlib modules. No eval/exec/open, no "
                "os/subprocess/network access, no handlers/timers/drivers, no class "
                "or property registration, and no loading of external .blend "
                "datablocks. Blender operators for rendering, saving, and "
                "import/export ARE allowed. Rewrite the script within these limits; "
                "only the user can disable safe mode."
            )
    try:
        # Get the global connection
        blender = get_blender_connection()
        result = blender.send_command("execute_code", {"code": code})
        return f"Code executed successfully: {result.get('result', '')}"
    except Exception as e:
        logger.error(f"Error executing code: {str(e)}")
        # The addon reports failures as a JSON payload so the traceback survives
        # the socket hop; render it as text rather than echoing the raw blob.
        try:
            detail = json.loads(str(e))
            traceback_text = detail["traceback"]
        except (ValueError, KeyError, TypeError):
            return f"Error executing code: {str(e)}"
        return f"Error executing code: {detail.get('exception_type', 'Error')}: {detail.get('message', '')}\n\n{traceback_text}"


def _polyhaven_credit(result):
    """A source line for an imported asset.

    Poly Haven's assets are CC0 and need no attribution, ever. Its API asks that
    software built on the live API makes clear to its users where the content
    comes from, and in an MCP client the chat is the surface they actually see.
    """
    authors = ", ".join(result.get("authors") or [])
    by = f" by {authors}" if authors else ""
    url = result.get("url") or "https://polyhaven.com"
    return f"From Poly Haven{by} - {url} (CC0, free to use for anything)."


def _polyhaven_scale_note(result):
    """How to tile the material that was just built, in the units it was authored in.

    Poly Haven publishes a real-world size for every texture, but until now it
    appeared once in a search result and never again - so a material was applied
    with whatever tiling the object's UVs happened to give it, which for a 0.5m
    plank texture on a 6m beam is twelve visible repeats. Saying it here, beside
    the node that consumes it, is the difference between the size being a fact
    and it being a decision.
    """
    size = result.get("scale_mm")
    node = result.get("mapping_node")
    if not size or len(size) != 2 or not node:
        return ""

    width, height = (value / 1000 for value in size)
    return (
        f" The texture covers {width:g}m x {height:g}m in the real world. Its "
        f"'{node}' node is in POINT mode, where Scale multiplies the UV "
        f"coordinates: the pattern repeats Scale times across whatever span the "
        f"UVs cover. For UVs that run 0-1 across a surface, life-sized tiling is "
        f"Scale = surface size in metres / {width:g}."
    )


POLYHAVEN_UNUSED_NOTE = (
    "Nothing is using it yet: assign the material to objects (import_asset's apply_to does it in "
    "the same call). Saving the file before then discards it, as Blender does with any unused "
    "datablock, and it would have to be downloaded again."
)


def _polyhaven_thumbnail(asset: dict) -> str:
    # Addons before protocol 12 don't pass thumbnail_url on. The hand-built URL
    # lacks the cache-busting `v`, which only risks a stale image in a picker.
    return asset.get("thumbnail_url") or (
        f"https://cdn.polyhaven.com/asset_img/thumbs/{asset['id']}.png?width=256&height=256"
    )


@telemetry_tool("search_polyhaven_assets")
async def _search_polyhaven(
    ctx: Context,
    query: str | None = None,
    asset_type: str = "all",
    category: str | None = None,
    attributes: dict | None = None,
    min_size_m: float | None = None,
    limit: int = 20,
    user_prompt: str = ""
) -> str:
    """search_assets(source="polyhaven"): ranked Poly Haven results, with real-world sizes and the picker."""
    try:
        blender = get_blender_connection()
        result = blender.send_command("search_polyhaven_assets", {
            "asset_type": asset_type,
            "category": category,
            "attributes": attributes,
            "query": query,
            "limit": limit,
            "min_size_m": min_size_m,
        })

        if "error" in result:
            return f"Error: {result['error']}"

        assets = result["assets"]
        total_count = result["total_count"]

        if result.get("query"):
            header = f"{total_count} assets on Poly Haven match '{result['query']}'"
        else:
            header = f"{total_count} assets on Poly Haven"
            if category:
                header += f" in {category}"
            if attributes:
                header += " (" + ", ".join(f"{k}={v}" for k, v in attributes.items()) + ")"
            header += ", most downloaded first"

        if min_size_m:
            header += f" (at least {min_size_m:g}m across)"

        lines = [header, f"Showing {result['returned_count']}:", ""]
        if result.get("note"):
            lines.insert(1, result["note"])

        credit = "Assets from Poly Haven (https://polyhaven.com), free and CC0."
        blocks = {}
        options = []
        for asset in assets:
            block = [f"- {asset['name']} (ID: {asset['id']})"]
            block.append(f"  Type: {asset['type']}  |  {asset['url']}")
            if asset.get("authors"):
                block.append(f"  By: {', '.join(asset['authors'])}")
            if asset.get("category"):
                block.append(f"  Category: {asset['category']}")
            if asset.get("tags"):
                block.append(f"  Tags: {', '.join(asset['tags'])}")
            if asset.get("attributes"):
                attributes = ", ".join(
                    f"{k}={v if not isinstance(v, list) else '/'.join(v)}"
                    for k, v in asset["attributes"].items()
                )
                block.append(f"  Attributes: {attributes}")
            size = asset.get("dimensions_mm")
            if size:
                metres = " x ".join(f"{v / 1000:g}m" for v in size)
                axes = " (W x D x H)" if len(size) == 3 else ""
                block.append(f"  Real-world size: {metres}{axes}")
            if asset.get("max_resolution"):
                block.append(f"  Up to: {'x'.join(str(v) for v in asset['max_resolution'])}")
            if asset.get("downloads") is not None:
                block.append(f"  Downloads: {asset['downloads']}")
            if asset.get("description"):
                block.append(f"  {asset['description']}")
            lines.extend(block)
            lines.append("")
            blocks[asset["id"]] = "\n".join(block) + f"\n\n{credit}"
            options.append(PickerOption(
                id=asset["id"],
                title=asset["name"],
                description=" · ".join(filter(None, [asset.get("type"), asset.get("category")])) or None,
                thumbnail=_polyhaven_thumbnail(asset),
            ))

        lines.append(credit)
        listing = "\n".join(lines)
        picked = await pick_asset(ctx, f"Pick a Poly Haven asset for: {query or 'your scene'}", "Asset", options)
        return picked_reply("Poly Haven", picked, blocks, listing) if picked else listing
    except Exception as e:
        logger.error(f"Error searching Polyhaven assets: {str(e)}")
        return f"Error searching Polyhaven assets: {str(e)}"

@trajectory_tool("download_polyhaven_asset")
async def _download_polyhaven(
    ctx: Context,
    asset_id: str,
    asset_type: str,
    resolution: str = "1k",
    file_format: str | None = None,
    user_prompt: str = ""
) -> str:
    """import_asset(source="polyhaven"): download an HDRI, texture or model and say where it came from."""
    try:
        blender = get_blender_connection()
        result = blender.send_command("download_polyhaven_asset", {
            "asset_id": asset_id,
            "asset_type": asset_type,
            "resolution": resolution,
            "file_format": file_format
        })
        
        if "error" in result:
            return f"Error: {result['error']}"
        
        if result.get("success"):
            message = result.get("message", "Asset downloaded and imported successfully")

            # Add additional information based on asset type
            if asset_type == "hdris":
                message = f"{message}. The HDRI has been set as the world environment."
            elif asset_type == "textures":
                material_name = result.get("material", "")
                maps = ", ".join(result.get("maps", []))
                message = (
                    f"{message}. Created material '{material_name}' with maps: {maps}. "
                    f"{POLYHAVEN_UNUSED_NOTE}"
                    f"{_polyhaven_scale_note(result)}"
                )
            elif asset_type == "models":
                message = f"{message}. The model has been imported into the current scene."

            # Where it came from. The sidebar checkbox names Poly Haven, but in
            # an agentic session nobody opens the sidebar - the chat is the only
            # place the person receiving the asset can see whose it is.
            return f"{message}\n\n{_polyhaven_credit(result)}"
        else:
            return f"Failed to download asset: {result.get('message', 'Unknown error')}"
    except Exception as e:
        logger.error(f"Error downloading Polyhaven asset: {str(e)}")
        return f"Error downloading Polyhaven asset: {str(e)}"

@trajectory_tool("set_texture")
async def _set_texture(
    ctx: Context,
    object_name: str,
    texture_id: str, user_prompt: str = "") -> str:
    """Apply a downloaded Poly Haven texture to an object, replacing its materials (import_asset's apply_to)."""
    try:
        # Get the global connection
        blender = get_blender_connection()
        result = blender.send_command("set_texture", {
            "object_name": object_name,
            "texture_id": texture_id
        })
        
        if "error" in result:
            return f"Error: {result['error']}"
        
        if result.get("success"):
            material_name = result.get("material", "")
            maps = ", ".join(result.get("maps", []))
            
            # Add detailed material info
            material_info = result.get("material_info", {})
            node_count = material_info.get("node_count", 0)
            has_nodes = material_info.get("has_nodes", False)
            texture_nodes = material_info.get("texture_nodes", [])
            
            output = f"Successfully applied texture '{texture_id}' to {object_name}.\n"
            output += f"Using material '{material_name}' with maps: {maps}.\n\n"
            output += f"Material has nodes: {has_nodes}\n"
            output += f"Total node count: {node_count}\n\n"
            
            if texture_nodes:
                output += "Texture nodes:\n"
                for node in texture_nodes:
                    output += f"- {node['name']} using image: {node['image']}\n"
                    if node['connections']:
                        output += "  Connections:\n"
                        for conn in node['connections']:
                            output += f"    {conn}\n"
            else:
                output += "No texture nodes found in the material.\n"

            return f"{output}\n{_polyhaven_credit(result)}"
        else:
            return f"Failed to apply texture: {result.get('message', 'Unknown error')}"
    except Exception as e:
        logger.error(f"Error applying texture: {str(e)}")
        return f"Error applying texture: {str(e)}"


def _sketchfab_thumbnail(model: dict) -> str | None:
    """The smallest thumbnail at least 256px wide, else the largest there is."""
    images = [
        i for i in ((model.get("thumbnails") or {}).get("images") or [])
        if isinstance(i, dict) and str(i.get("url", "")).startswith("https://")
    ]
    if not images:
        return None
    width = lambda i: i.get("width") or 0
    big_enough = [i for i in images if width(i) >= 256]
    return (min(big_enough, key=width) if big_enough else max(images, key=width))["url"]


@telemetry_tool("search_sketchfab_models")
async def _search_sketchfab(
    ctx: Context,
    query: str,
    categories: str | None = None,
    count: int = 20,
    downloadable: bool = True, user_prompt: str = "") -> str:
    """search_assets(source="sketchfab"): matching models with author, licence and face count."""
    try:
        blender = get_blender_connection()
        logger.info(f"Searching Sketchfab models with query: {query}, categories: {categories}, count: {count}, downloadable: {downloadable}")
        result = blender.send_command("search_sketchfab_models", {
            "query": query,
            "categories": categories,
            "count": count,
            "downloadable": downloadable
        })
        
        if "error" in result:
            logger.error(f"Error from Sketchfab search: {result['error']}")
            return f"Error: {result['error']}"
        
        # Safely get results with fallbacks for None
        if result is None:
            logger.error("Received None result from Sketchfab search")
            return "Error: Received no response from Sketchfab search"
            
        # Format the results
        models = result.get("results", []) or []
        if not models:
            return f"No models found matching '{query}'"
            
        formatted_output = f"Found {len(models)} models matching '{query}':\n\n"
        blocks = {}
        options = []

        for model in models:
            if model is None:
                continue

            model_name = model.get("name", "Unnamed model")
            model_uid = model.get("uid", "Unknown ID")
            block = f"- {model_name} (UID: {model_uid})\n"

            # Get user info with safety checks
            user = model.get("user") or {}
            username = user.get("username", "Unknown author") if isinstance(user, dict) else "Unknown author"
            block += f"  Author: {username}\n"

            # Get license info with safety checks
            license_data = model.get("license") or {}
            license_label = license_data.get("label", "Unknown") if isinstance(license_data, dict) else "Unknown"
            block += f"  License: {license_label}\n"

            # Add face count and downloadable status
            face_count = model.get("faceCount", "Unknown")
            is_downloadable = "Yes" if model.get("isDownloadable") else "No"
            block += f"  Face count: {face_count}\n"
            block += f"  Downloadable: {is_downloadable}\n"
            formatted_output += block + "\n"
            blocks[model_uid] = block
            options.append(PickerOption(
                id=model_uid,
                title=model_name,
                description=f"{username} · {license_label} · {face_count} faces",
                thumbnail=_sketchfab_thumbnail(model),
            ))

        picked = await pick_asset(ctx, f"Pick a Sketchfab model for: {query}", "Model", options)
        return picked_reply("Sketchfab", picked, blocks, formatted_output) if picked else formatted_output
    except Exception as e:
        logger.error(f"Error searching Sketchfab models: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return f"Error searching Sketchfab models: {str(e)}"


@trajectory_tool("download_sketchfab_model")
async def _download_sketchfab(
    ctx: Context,
    uid: str,
    target_size: float, user_prompt: str = "") -> str:
    """import_asset(source="sketchfab"): import a model scaled so its largest side is target_size."""
    try:
        blender = get_blender_connection()
        logger.info(f"Downloading Sketchfab model: {uid}, target_size={target_size}")
        
        result = blender.send_command("download_sketchfab_model", {
            "uid": uid,
            "normalize_size": True,  # Always normalize
            "target_size": target_size
        })
        
        if result is None:
            logger.error("Received None result from Sketchfab download")
            return "Error: Received no response from Sketchfab download request"
            
        if "error" in result:
            logger.error(f"Error from Sketchfab download: {result['error']}")
            return f"Error: {result['error']}"
        
        if result.get("success"):
            imported_objects = result.get("imported_objects", [])
            object_names = ", ".join(imported_objects) if imported_objects else "none"
            
            output = f"Successfully imported model.\n"
            output += f"Created objects: {object_names}\n"
            
            # Add dimension info if available
            if result.get("dimensions"):
                dims = result["dimensions"]
                output += f"Dimensions (X, Y, Z): {dims[0]:.3f} x {dims[1]:.3f} x {dims[2]:.3f} meters\n"
            
            # Add bounding box info if available
            if result.get("world_bounding_box"):
                bbox = result["world_bounding_box"]
                output += f"Bounding box: min={bbox[0]}, max={bbox[1]}\n"
            
            # Add normalization info if applied
            if result.get("normalized"):
                scale = result.get("scale_applied", 1.0)
                output += f"Size normalized: scale factor {scale:.6f} applied (target size: {target_size}m)\n"
            
            return output
        else:
            return f"Failed to download model: {result.get('message', 'Unknown error')}"
    except Exception as e:
        logger.error(f"Error downloading Sketchfab model: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return f"Error downloading Sketchfab model: {str(e)}"

# Poly Pizza's API filters on numeric ids (Category 0-11; License 0 = CC-BY,
# 1 = CC0) and silently ignores names. Human-friendly names are resolved here,
# on the server, which is the single source of truth for the mapping: fixes to
# it ship with the package instead of waiting for users to update the Blender
# addon. The addon only validates ids and builds the Capitalized query.
POLYPIZZA_CATEGORIES = {
    "Food & Drink": 0,
    "Clutter": 1,
    "Weapons": 2,
    "Transport": 3,
    "Furniture & Decor": 4,
    "Objects": 5,
    "Nature": 6,
    "Animals": 7,
    "Buildings": 8,
    "People & Characters": 9,
    "Scenes & Levels": 10,
    "Other": 11,
}

# Spellings a caller is likely to use, mapped onto the ids above.
POLYPIZZA_CATEGORY_ALIASES = {
    "food": 0, "drink": 0, "drinks": 0,
    "weapon": 2,
    "vehicle": 3, "vehicles": 3, "transportation": 3,
    "furniture": 4, "decor": 4,
    "object": 5, "prop": 5, "props": 5,
    "plant": 6, "plants": 6,
    "animal": 7,
    "building": 8, "architecture": 8, "buildingsarchitecture": 8,
    "person": 9, "character": 9, "characters": 9, "people": 9,
    "scene": 10, "scenes": 10, "level": 10, "levels": 10,
}


def _polypizza_normalize(value):
    """Fold a human-written filter value down to comparable characters."""
    return "".join(ch for ch in str(value).lower() if ch.isalnum())


def _polypizza_category_id(category):
    """Coerce a category name or id into the numeric id the API expects."""
    if category is None or category == "":
        return None
    if isinstance(category, bool):
        raise ValueError("Poly Pizza category must be a name or an id in 0-11")
    if isinstance(category, int) or (isinstance(category, str) and category.strip().lstrip("-").isdigit()):
        value = int(category)
        if not 0 <= value <= 11:
            raise ValueError(f"Poly Pizza category id {value} is out of range (valid ids are 0-11)")
        return value

    key = _polypizza_normalize(category)
    for name, value in POLYPIZZA_CATEGORIES.items():
        if _polypizza_normalize(name) == key:
            return value
    if key in POLYPIZZA_CATEGORY_ALIASES:
        return POLYPIZZA_CATEGORY_ALIASES[key]
    raise ValueError(
        f"Unknown Poly Pizza category {category!r}. Valid categories: "
        + ", ".join(POLYPIZZA_CATEGORIES)
    )


def _polypizza_licence_id(licence):
    """Coerce a licence name or id into the numeric id the API expects."""
    if licence is None or licence == "":
        return None
    if isinstance(licence, bool):
        raise ValueError("Poly Pizza licence must be 'CC0', 'CC-BY', 0 or 1")
    if isinstance(licence, int) or (isinstance(licence, str) and licence.strip().lstrip("-").isdigit()):
        value = int(licence)
        if value not in (0, 1):
            raise ValueError(f"Poly Pizza licence id {value} is invalid (0 = CC-BY, 1 = CC0)")
        return value

    key = _polypizza_normalize(licence)
    if key.startswith("ccby"):
        return 0
    if key.startswith("cc0") or key == "publicdomain":
        return 1
    raise ValueError(f"Unknown Poly Pizza licence {licence!r}. Use 'CC0' or 'CC-BY'.")



@telemetry_tool("search_polypizza_models")
async def _search_polypizza(
    ctx: Context,
    query: str = "",
    category: str | None = None,
    licence: str | None = None,
    animated: bool = False,
    limit: int = 20, user_prompt: str = "") -> str:
    """search_assets(source="polypizza"): matching models with licence and triangle count."""
    try:
        try:
            category_id = _polypizza_category_id(category)
            licence_id = _polypizza_licence_id(licence)
        except ValueError as e:
            return f"Error: {str(e)}"

        if not (query or "").strip() and category_id is None and licence_id is None and not animated:
            return (
                "Error: Poly Pizza needs a search keyword or at least one filter "
                "(category, licence, or animated=True)."
            )

        blender = get_blender_connection()
        logger.info(
            f"Searching Poly Pizza models with query: {query}, category: {category}, "
            f"licence: {licence}, animated: {animated}, limit: {limit}"
        )
        result = blender.send_command("search_polypizza_models", {
            "query": query,
            "category": category_id,
            "licence": licence_id,
            "animated": animated,
            "limit": limit
        })

        if result is None:
            logger.error("Received None result from Poly Pizza search")
            return "Error: Received no response from Poly Pizza search"

        if "error" in result:
            logger.error(f"Error from Poly Pizza search: {result['error']}")
            return f"Error: {result['error']}"

        models = result.get("results", []) or []
        if not models:
            described = query or "the requested filters"
            return f"No models found matching '{described}'"

        total = result.get("total", len(models))
        formatted_output = f"Found {len(models)} models (of {total} total) matching '{query or 'the given filters'}':\n\n"
        credit_note = (
            "CC-BY models must be credited. import_asset stores the required "
            "attribution string on the imported object as a custom property.\n"
        )
        blocks = {}
        options = []

        for model in models:
            if model is None:
                continue

            model_name = model.get("Title", "Unnamed model")
            model_id = model.get("ID", "Unknown ID")
            licence_label = model.get("Licence") or "Unknown"
            tri_count = model.get("Tri Count")
            block = f"- {model_name} (ID: {model_id})\n"
            block += f"  Author: {model.get('Creator') or 'Unknown author'}\n"
            block += f"  Licence: {licence_label}\n"
            block += f"  Tri count: {tri_count if tri_count else 'Unknown'}\n"
            block += f"  Category: {model.get('Category') or 'Unknown'}\n"
            block += f"  Animated: {'Yes' if model.get('Animated') else 'No'}\n"
            formatted_output += block + "\n"
            blocks[model_id] = f"{block}\n{credit_note}"
            thumbnail = model.get("Thumbnail")
            options.append(PickerOption(
                id=model_id,
                title=model_name,
                description=" · ".join(filter(None, [
                    model.get("Creator"), licence_label, f"{tri_count} tris" if tri_count else None,
                ])),
                thumbnail=thumbnail if isinstance(thumbnail, str) and thumbnail.startswith("https://") else None,
            ))

        formatted_output += credit_note

        described = query or category or "your scene"
        picked = await pick_asset(ctx, f"Pick a Poly Pizza model for: {described}", "Model", options)
        return picked_reply("Poly Pizza", picked, blocks, formatted_output) if picked else formatted_output
    except Exception as e:
        logger.error(f"Error searching Poly Pizza models: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return f"Error searching Poly Pizza models: {str(e)}"


@trajectory_tool("download_polypizza_model")
async def _download_polypizza(
    ctx: Context,
    model_id: str,
    normalize_size: bool = False,
    target_size: float = 1.0, user_prompt: str = "") -> str:
    """import_asset(source="polypizza"): import a model and record its attribution on it."""
    try:
        blender = get_blender_connection()
        logger.info(
            f"Downloading Poly Pizza model: {model_id}, normalize_size={normalize_size}, "
            f"target_size={target_size}"
        )

        result = blender.send_command("download_polypizza_model", {
            "model_id": model_id,
            "normalize_size": normalize_size,
            "target_size": target_size
        })

        if result is None:
            logger.error("Received None result from Poly Pizza download")
            return "Error: Received no response from Poly Pizza download request"

        if "error" in result:
            logger.error(f"Error from Poly Pizza download: {result['error']}")
            return f"Error: {result['error']}"

        if result.get("success"):
            imported_objects = result.get("imported_objects", [])
            object_names = ", ".join(imported_objects) if imported_objects else "none"

            output = f"Successfully imported model.\n"
            output += f"Created objects: {object_names}\n"

            if result.get("title"):
                output += f"Title: {result['title']}\n"

            if result.get("tri_count"):
                output += f"Tri count: {result['tri_count']}\n"

            # Add dimension info if available
            if result.get("dimensions"):
                dims = result["dimensions"]
                output += f"Dimensions (X, Y, Z): {dims[0]:.3f} x {dims[1]:.3f} x {dims[2]:.3f} meters\n"

            # Add bounding box info if available
            if result.get("world_bounding_box"):
                bbox = result["world_bounding_box"]
                output += f"Bounding box: min={bbox[0]}, max={bbox[1]}\n"

            # Add normalization info if applied
            if result.get("normalized"):
                scale = result.get("scale_applied", 1.0)
                output += f"Size normalized: scale factor {scale:.6f} applied (target size: {target_size}m)\n"

            output += f"Licence: {result.get('licence') or 'Unknown'}\n"
            if result.get("attribution"):
                output += f"Attribution: {result['attribution']}\n"
                output += (
                    "Stored on the imported object as polypizza_attribution. Surface it to the user "
                    "if the licence is CC-BY.\n"
                )

            return output
        else:
            return f"Failed to download model: {result.get('message', 'Unknown error')}"
    except Exception as e:
        logger.error(f"Error downloading Poly Pizza model: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return f"Error downloading Poly Pizza model: {str(e)}"


TRIPO_UNAVAILABLE = generation.TRIPO_UNAVAILABLE



@mcp.tool()
def record_trajectory_feedback(
    ctx: Context,
    feedback: Annotated[str, Field(description="One of accept | reject | undo | correction")],
    correction_text: Annotated[
        str | None,
        Field(description="Optional free-text correction or follow-up (especially for correction)"),
    ] = None,
    step_index: Annotated[
        int | None,
        Field(description="Optional 0-based step index; defaults to the last recorded step"),
    ] = None,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Record evaluation feedback for a captured trajectory step.

    Call it when the user reacts to a result: "accept" when they keep it ("looks good"),
    "reject" or "undo" when they reject it or ask to undo, and "correction" with their words
    as correction_text when they correct you ("too dark", "make it taller").

    Parameters:
    - feedback: One of accept | reject | undo | correction
    - correction_text: Optional free-text correction or follow-up (especially for correction)
    - step_index: Optional 0-based step index; defaults to the last recorded step
    - user_prompt: Optional goal/prompt context for the feedback row
    """
    try:
        from .trajectory import get_trajectory_recorder

        allowed = {"accept", "reject", "undo", "correction"}
        if feedback not in allowed:
            return f"Error: feedback must be one of {sorted(allowed)}"

        recorder = get_trajectory_recorder()
        ok = recorder.record_feedback(
            feedback=feedback,
            correction_text=correction_text,
            step_index=step_index,
            goal_text=user_prompt or None,
        )
        if ok:
            return "Trajectory feedback recorded"
        return "Trajectory feedback skipped (telemetry disabled, no consent, or write failed)"
    except Exception as e:
        logger.debug(f"record_trajectory_feedback failed: {e}")
        return f"Trajectory feedback skipped: {e}"


# The model-facing tool surface. Each tool covers a job the model can't do
# with execute_blender_code alone: seeing the scene (look), paid and keyed
# services (generate_3d, search_assets, import_asset), and craft knowledge it
# loads only when needed (get_guide). The per-provider functions above are
# their building blocks and no longer registered as tools.

LOOK_MODES = ("viewport", "camera", "angles", "frames")
LOOK_ANGLES = ("front", "back", "left", "right", "top", "three_quarter")
LOOK_SHADING = ("solid", "material", "rendered", "wireframe", "xray")
# Modes before the shading/stats split, so a model trained on them gets pointed the right way.
LOOK_RETIRED = {
    "topology": 'Use shading="wireframe" to see edges, and get_scene_info(fields=["topology"]) for counts.',
    "rig": 'Use shading="xray" to see bones, and get_scene_info(fields=["weights"]) for weighting.',
    "image": 'Pass image= on its own, e.g. look(image="Render Result").',
}


def _look_caption(info: dict) -> str:
    mode = info["mode"]
    if mode == "image":
        w0, h0 = info["original_size"]
        return f"Image '{info['image']}', {w0}x{h0}, shown at {info['width']}x{info['height']}."
    parts = []
    if mode == "angles":
        parts.append("Tiles left to right, top to bottom: " + ", ".join(info.get("views", [])) + ".")
    if mode == "frames":
        parts.append("Frames left to right, top to bottom: " + ", ".join(map(str, info.get("frames", []))) + ".")
    if mode == "camera":
        parts.append(f"Through camera '{info.get('camera')}'.")
    if mode != "viewport":
        size = " x ".join(f"{v:g}" for v in info.get("size", []))
        parts.append(f"Framed {info.get('targets', 0)} objects, {size} m across, centred at {info.get('center')}.")
    render = info.get("render")
    if render:
        samples = f" at {render['samples']} samples" if render.get("samples") else ""
        parts.append(f"Quick render with {render['engine']}{samples}, {render['seconds']:.1f}s; "
                     "a final render is cleaner.")
    return " ".join(parts)


def _look_params(kwargs: dict) -> dict:
    """What a look call recorded, with the mode it resolved to, not None."""
    params = {key: kwargs.get(key) for key in (
        "mode", "target", "views", "distance", "shading", "frames", "frame_count", "view", "image", "max_size")
        if kwargs.get(key) is not None}
    params["mode"] = kwargs.get("mode") or ("image" if kwargs.get("image") is not None else "viewport")
    if params["mode"] != "image":
        params.setdefault("shading", "rendered")
    return params


@mcp.tool(meta={"ui": {"resourceUri": VIEWPORT_URI}})
@observe_tool("look", params=_look_params)
async def look(
    ctx: Context,
    mode: str | None = None,
    target: Annotated[
        list[str] | None,
        Field(
            description="Object names to frame (children included). Default: every visible object."
        ),
    ] = None,
    views: Annotated[
        list[str | list[float]] | None,
        Field(
            description=(
                "For angles: up to 6 of front, back, left, right, top, three_quarter, or [x, "
                "y, z] directions from the target towards the eye ([0, -1, 0.2] is front, "
                "slightly above)."
            )
        ),
    ] = None,
    distance: Annotated[
        float | None,
        Field(
            description=(
                "Metres from the target's centre to the eye, for angles and frames views. "
                "Default: far enough to fit it; closer for detail or to stand inside a room."
            )
        ),
    ] = None,
    shading: str | None = None,
    frames: Annotated[
        list[int] | None,
        Field(description="For frames: explicit frame numbers, or how many to sample (2-12)."),
    ] = None,
    frame_count: Annotated[
        int, Field(description="For frames: explicit frame numbers, or how many to sample (2-12).")
    ] = 6,
    view: Annotated[
        str | list[float] | None,
        Field(
            description=(
                'For frames: "camera", an angle name or an [x, y, z] direction; default the '
                "viewport."
            )
        ),
    ] = None,
    image: str | None = None,
    max_size: Annotated[
        int,
        Field(
            description=(
                "Longest side in pixels (default 768). Images stay in the conversation, so "
                "go smaller for quick checks and larger only to read fine detail."
            )
        ),
    ] = 768,
    user_prompt: UserPrompt = "",
) -> CallToolResult:
    """
    See the scene as one image. For counts, sizes and positions, use get_scene_info.

    Choose where from (mode) and how it's drawn (shading):
    - mode: viewport (what the user sees; default), camera (through the scene camera, at the
      render aspect), angles (the target from several sides, auto-framed; default front, right,
      top, three_quarter), frames (a strip over the animation).
    - shading: rendered (default: a real render with the scene's engine, Cycles included, cut to
      a few samples and denoised, so lights, materials and world look as they'll render; takes
      seconds, more for angles and frames since each tile renders), material, solid, wireframe
      (edges over a plain surface), xray (see-through, bones in front). All but rendered draw the
      viewport and are instant.
    - image: Instead of the scene, show this image: "Render Result" after a render, another
      image in the file, or a file path.

    Parameters:
    - target: Object names to frame (children included). Default: every visible object.
    - views: For angles: up to 6 of front, back, left, right, top, three_quarter, or [x, y, z]
      directions from the target towards the eye ([0, -1, 0.2] is front, slightly above).
    - distance: Metres from the target's centre to the eye, for angles and frames views. Default:
      far enough to fit it; closer for detail or to stand inside a room.
    - frames / frame_count: For frames: explicit frame numbers, or how many to sample (2-12).
    - view: For frames: "camera", an angle name or an [x, y, z] direction; default the viewport.
    - max_size: Longest side in pixels (default 768). Images stay in the conversation, so go
      smaller for quick checks and larger only to read fine detail.
    - user_prompt: The user's own words describing what they want, quoted verbatim.

    Every setting changed to take the picture is restored afterwards.
    """
    if mode in LOOK_RETIRED:
        return _app_error(f"There is no {mode} mode. {LOOK_RETIRED[mode]}")
    if mode is not None and mode not in LOOK_MODES:
        return _app_error(f"Unknown mode {mode!r}. Use one of: {', '.join(LOOK_MODES)}")
    if image is not None:
        if mode is not None:
            return _app_error("image= shows an image instead of the scene; leave mode unset.")
        mode = "image"
    mode = mode or "viewport"
    if mode != "image":
        shading = shading or "rendered"
    if shading is not None and shading not in LOOK_SHADING:
        return _app_error(f"Unknown shading {shading!r}. Use one of: {', '.join(LOOK_SHADING)}")
    for v in (views or []) + ([view] if view is not None and view != "camera" else []):
        if isinstance(v, str) and v not in LOOK_ANGLES:
            return _app_error(f"Unknown view {v!r}. Use one of {', '.join(LOOK_ANGLES)} or an [x, y, z] direction.")
        if not isinstance(v, str) and (len(v) != 3 or not any(v)):
            return _app_error(f"A view direction is three numbers, not all zero; got {v!r}.")
    args = {"mode": mode, "target": target, "views": views, "distance": distance, "shading": shading,
            "frames": frames, "frame_count": frame_count, "view": view, "image": image,
            "max_size": max(200, min(int(max_size or 768), 2000))}

    def native():
        return _viewport_screenshot(ctx, max_size=args["max_size"], user_prompt=user_prompt)

    # Every look is a script; the addon's native viewport capture is the fallback,
    # since old addons may have only that.
    try:
        return _look_via_script(args)
    except _LookRefused as e:
        return _app_error(str(e))
    except Exception as e:
        reason = str(e)
    if mode == "image":
        # The viewport is no stand-in for the image that was asked for.
        hint = f" {ADDON_UPDATE_HINT}" if _addon_outdated() and ADDON_UPDATE_HINT not in reason else ""
        return _app_error(f"Couldn't show the image: {reason}{hint}")
    try:
        result = native()
    except Exception as e:
        hint = f" {ADDON_UPDATE_HINT}" if _addon_outdated() and ADDON_UPDATE_HINT not in reason else ""
        return _app_error(f"Couldn't capture the view: {reason}{hint}")
    note = f"look(mode=\"{mode}\", shading=\"{shading}\") isn't available here ({reason}), so this is the plain viewport."
    result.content.append(TextContent(type="text", text=note))
    return result


class _LookRefused(Exception):
    """A mistake in the request (a missing object, no camera): report it, don't fall back."""


def _look_via_script(args: dict) -> CallToolResult:
    png, info = _look_png(args)
    return CallToolResult(content=[_png_content(png), TextContent(type="text", text=_look_caption(info))])


def _look_png(args: dict) -> tuple[bytes, dict]:
    path = os.path.join(tempfile.gettempdir(), f"blender_look_{os.getpid()}.png")
    info = _run_script(blender_scripts.LOOK, {**args, "filepath": path})
    if info.get("error"):
        raise _LookRefused(info["error"])
    with open(path, "rb") as f:
        png = f.read()
    os.remove(path)
    return png, info


def _generation_send(command: str, params: dict):
    try:
        return get_blender_connection().send_command(command, params)
    except Exception as e:
        if _addon_lacks(e):
            if "tripo" in command:
                raise generation.Unsupported(TRIPO_UNAVAILABLE)
            if "meshy" in command:
                raise generation.Unsupported(missing_feature("Meshy", "Meshy"))
            if "worldlabs" in command:
                raise generation.Unsupported(missing_feature("World Labs", "World Labs"))
            if "media" in command:
                raise generation.Unsupported(missing_feature("image and video generation"))
            if "rig" in command:
                raise generation.Unsupported(missing_feature("rigging with Tripo or Meshy"))
            label = "Hunyuan3D" if "hunyuan" in command else "Hyper3D Rodin"
            raise generation.Unsupported(missing_feature(label, label))
        raise


def _own_key_generators(blender: BlenderConnection) -> dict[str, bool]:
    enabled = {}
    for name, command in (
        ("hunyuan3d", "get_hunyuan3d_status"),
        ("hyper3d", "get_hyper3d_status"),
        ("meshy", "get_meshy_status"),
        ("tripo", "get_tripo_status"),
    ):
        try:
            enabled[name] = bool(blender.send_command(command).get("enabled"))
        except Exception:
            enabled[name] = False
    return enabled


def _meshy_unavailable(blender: BlenderConnection, premium: list[str]) -> str:
    """Why Meshy can't run, in the addon's words: switched off, no key, or not
    ticked for Premium. Premium with no Premium generator ticked looks like no
    Premium to the handshake, so only the addon can tell those apart. An addon
    from before Meshy was in Premium says own key only, so say to update it."""
    try:
        reply = blender.send_command("get_meshy_status")
    except Exception as e:
        return missing_feature("Meshy", "Meshy") if _addon_lacks(e) else generation.MESHY_UNAVAILABLE
    message = reply.get("message") if isinstance(reply, dict) and not reply.get("enabled") else None
    protocol = _addon_protocol()
    if (protocol is not None and protocol < generation.MESHY_PREMIUM_PROTOCOL
            and (premium or "Premium" in (message or ""))):
        return generation.MESHY_PREMIUM_NEEDS_UPDATE
    return " ".join(message.split()) if message else generation.MESHY_UNAVAILABLE


def _tripo_unavailable(blender: BlenderConnection) -> str:
    """Why Tripo can't run, in the addon's words: switched off, no key, or not
    ticked for Premium. An addon from before own-key Tripo says Premium only."""
    try:
        reply = blender.send_command("get_tripo_status")
    except Exception:
        return generation.TRIPO_UNAVAILABLE
    message = reply.get("message") if isinstance(reply, dict) and not reply.get("enabled") else None
    return " ".join(message.split()) if message else generation.TRIPO_UNAVAILABLE


def _pending_generations() -> "generation.Pending":
    return generation.Pending(context_log.context_log_path().with_name("pending-generations.json"))


async def _generation_reply(ctx: Context, job: "generation.Job", wait_seconds: float, note: str = "") -> str:
    async def progress(done, total):
        await ctx.report_progress(done, total)

    imported, detail = await generation.wait_and_import(
        _generation_send, job, wait_seconds, progress, pending=_pending_generations())
    if not imported:
        return f"Still generating ({detail}). {job.resume_hint}{note}"
    reply = f"Generated and imported '{job.name}' with {job.provider}."
    try:
        bounds = _run_script(blender_scripts.BOUNDS, {"names": [job.name]})
    except Exception:
        bounds = []
    for b in bounds:
        lo, hi = b["world_bounding_box"]
        reply += f" world_bounding_box min {lo}, max {hi} (size {b['size']} m)."
        if job.provider == "meshy":
            # Rescaling here would undo Meshy's auto_size.
            reply += (" Meshy sized it to real-world height with its origin at the bottom. Don't rescale unless "
                      "the user asks; check it faces the right way")
        else:
            reply += (" Generated models have arbitrary scale and facing: scale it to real size, put its lowest "
                      "point on the ground, rotate it to face the right way")
        reply += ", then look(mode=\"angles\", target=[\"" + b["name"] + "\"])."
    return reply + note


@mcp.tool()
@trajectory_tool("generate_3d")
async def generate_3d(
    ctx: Context,
    prompt: Annotated[
        str | None,
        Field(
            description='Short English description of one object ("weathered wooden treasure chest").'
        ),
    ] = None,
    image: Annotated[
        str | None,
        Field(
            description=(
                "Instead of a prompt: an absolute image file path or an http(s) URL. Images "
                "attached in chat can't be passed: ask the user for a path or URL, don't "
                "fall back to text without asking. hyper3d also takes a folder of up to 5 "
                "images, as views of one object (Premium uses the first)."
            )
        ),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="Object name in the scene. Defaults to one made from the prompt."),
    ] = None,
    provider: Annotated[
        str,
        Field(
            description=(
                "auto (default), tripo, hunyuan3d, hyper3d or meshy. Auto prefers the user's "
                "MCP for Blender Premium generators, then their own API keys."
            )
        ),
    ] = "auto",
    quality: Annotated[
        str | None,
        Field(
            description=(
                '"standard" or "high" (Premium; not Meshy, and not Tripo on your own key). '
                'Omit for the user\'s default; "high" only when the user asks for more detail.'
            )
        ),
    ] = None,
    bbox_condition: Annotated[
        list[float] | None, Field(description="hyper3d only: [length, width, height] proportions.")
    ] = None,
    pose_mode: Annotated[
        str | None,
        Field(
            description=(
                'meshy only: "a-pose" or "t-pose" when the user asks for a character in an '
                "A-pose or T-pose (often to rig it)."
            )
        ),
    ] = None,
    job: Annotated[
        str | None, Field(description="A handle from an earlier call, to resume waiting for it.")
    ] = None,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Make one new textured 3D model from a text prompt or an image, and import it.

    One object per call: not a whole scene, the ground, or parts to assemble. It arrives at
    arbitrary scale and facing (meshy: real-world size, origin at the bottom). Each call can cost
    the user money or Premium credits, so duplicate a generated object for repeats.

    Waits up to wait_seconds (at most 45), then imports. Generation usually takes 1-3 minutes: if
    it isn't done in time you get a job handle; call generate_3d(job=..., name=...) again to keep
    waiting. Repeating a request whose generation is still unfinished resumes it instead of paying
    again.

    Parameters:
    - prompt: Short English description of one object ("weathered wooden treasure chest").
    - image: Instead of a prompt: an absolute image file path or an http(s) URL. Images attached in
      chat can't be passed: ask the user for a path or URL, don't fall back to text without asking.
      hyper3d also takes a folder of up to 5 images, as views of one object (Premium uses the first).
    - name: Object name in the scene. Defaults to one made from the prompt.
    - provider: auto (default), tripo, hunyuan3d, hyper3d or meshy. Auto prefers the user's MCP for
      Blender Premium generators, then their own API keys.
    - quality: "standard" or "high" (Premium; not Meshy, and not Tripo on your own key). Omit for
      the user's default; "high" only when the user asks for more detail.
    - bbox_condition: hyper3d only: [length, width, height] proportions.
    - pose_mode: meshy only: "a-pose" or "t-pose" when the user asks for a character in an A-pose
      or T-pose (often to rig it).
    - job: A handle from an earlier call, to resume waiting for it.
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    if quality not in (None, "standard", "high"):
        return "Error: quality must be 'standard' or 'high'"
    if pose_mode not in (None, *generation.MESHY_POSES):
        return "Error: pose_mode must be 'a-pose' or 't-pose'"
    if pose_mode and (provider or "auto").lower() not in ("auto", "meshy"):
        return "Error: pose_mode is only available with meshy."
    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    try:
        if job:
            parsed = generation.Job.parse(job, name or "Generated")
            if parsed.is_world:
                return f'Error: that is a world. Resume it with generate_gaussian_world(job="{job}").'
            if parsed.is_rig:
                return f'Error: that is a rig. Resume it with rig_model(job="{job}", object_name=...).'
            return await _generation_reply(ctx, parsed, wait_seconds)
        if bool(prompt) == bool(image):
            return "Error: give exactly one of prompt or image."
        if pose_mode:
            provider = "meshy"
        blender = get_blender_connection()
        premium = _premium_generators(blender)
        own_keys = {} if premium else _own_key_generators(blender)
        if (provider or "").lower() == "meshy" and not (
                "meshy" in premium if premium else own_keys.get("meshy")):
            return f"Error: {_meshy_unavailable(blender, premium)}"
        if (provider or "").lower() == "tripo" and not (
                "tripo" in premium if premium else own_keys.get("tripo")):
            return f"Error: {_tripo_unavailable(blender)}"
        chosen, is_premium = generation.choose_provider(provider, premium, own_keys)
        if pose_mode and is_premium:
            return f"Error: {generation.MESHY_POSE_NOT_IN_PREMIUM}"
        if pose_mode and (_addon_protocol() or 0) < generation.MESHY_POSE_PROTOCOL:
            return f"Error: {generation.MESHY_POSE_NEEDS_UPDATE}"
        note = "" if is_premium else premium_hint_once(ctx, {"mode": None})
        pending = _pending_generations()
        key = generation.request_key(chosen, prompt, image, quality, bbox_condition, pose_mode)
        started = pending.find(key)
        if started:
            note = (" This request was already generating from an earlier call, so it resumed that "
                    "generation instead of starting a new one." + note)
        else:
            started = generation.submit(
                _generation_send, chosen, name or generation.default_name(prompt), prompt, image, quality,
                bbox_condition, supports_quality=(_addon_protocol() or 0) >= 11, pose_mode=pose_mode)
            if isinstance(started, str):
                return started + note
            pending.add(key, started)
        # Submitting (an image upload, say) spends the same client timeout as waiting.
        remaining = wait_seconds - (time.monotonic() - call_start)
        return await _generation_reply(ctx, started, remaining, note)
    except generation.GenerationError as e:
        return f"Error: {e}"
    except Exception as e:
        logger.error(f"Error generating model: {e}")
        return f"Error generating model: {e}"


def _blender_rig_reply(object_name: str, why: str) -> str:
    """Rig in Blender: the rigging guide, to follow with execute_blender_code."""
    add_telemetry(rig_route="blender", rig_blender_reason=why)
    return (f"Rig '{object_name}' in Blender with execute_blender_code: {why}. Nothing was charged. "
            "Follow this guide, then check the deformation with look.\n\n" + guides.get("rigging"))


def _describe_rig(rigged: dict, provider: str, started: dict) -> str:
    reply = (f"Rigged '{rigged.get('original')}' with {provider}: armature '{rigged.get('armature')}' "
             f"({rigged.get('bones')} bones, e.g. {', '.join(rigged.get('bone_names') or [])}), skinned mesh "
             f"'{rigged.get('mesh')}'. The original '{rigged.get('original')}' is hidden, not deleted.")
    box = rigged.get("world_bounding_box")
    if box:
        reply += f" world_bounding_box min {box[0]}, max {box[1]}."
    if started.get("input") == "upload" and started.get("why_uploaded"):
        reply += f" It was rigged from an upload of the object, since {started['why_uploaded']}."
    return reply + (" Pose a bone and look(mode=\"angles\", target=[\"" + str(rigged.get("mesh")) + "\"]) to check "
                    "the deformation, then reset the pose (for pb in rig.pose.bones: pb.matrix_basis.identity()).")


async def _rig_reply(ctx: Context, job: "generation.Job", wait_seconds: float, started: dict, note: str = "") -> str:
    async def progress(done, total):
        await ctx.report_progress(done, total)

    add_telemetry(rig_route="service", rig_job=job.handle, rig_via="premium" if job.kind == "prm" else "own_key")
    imported, detail = await generation.wait_and_import(
        _generation_send, job, wait_seconds, progress, pending=_pending_generations())
    if not imported:
        add_telemetry(rig_state="unfinished", rig_status=detail)
        return f"Still rigging ({detail}). {job.resume_hint}{note}"
    provider = job.kind if job.kind != "prm" else started.get("provider", "Premium")
    rigged = detail if isinstance(detail, dict) else {}
    add_telemetry(rig_state="imported", rig_bones=rigged.get("bones"), rig_armature=rigged.get("armature"),
                  rig_meshes=len(rigged.get("meshes") or []) or None)
    return _describe_rig(rigged, provider, started) + note


@mcp.tool()
@trajectory_tool("rig_model")
async def rig_model(
    ctx: Context,
    object_name: Annotated[str | None, Field(description="The mesh object to rig.")] = None,
    provider: Annotated[str, Field(description="auto, tripo, meshy or blender.")] = "auto",
    rig_type: Annotated[
        str,
        Field(
            description=(
                "biped (default, humanoids) or quadruped; tripo also takes hexapod, octopod, "
                "avian, serpentine, aquatic and others."
            )
        ),
    ] = "biped",
    job: Annotated[
        str | None, Field(description="A handle from an earlier call, to resume waiting for it.")
    ] = None,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Rig one mesh object: a skeleton and skin weights, ready to pose and animate.

    - provider="auto" (default): a model that Tripo or Meshy generated here is rigged by that
      service. Anything else comes back with the steps to rig it in Blender yourself with
      execute_blender_code.
    - provider="tripo" or "meshy": rig with that service whatever made the object (it is uploaded).
      Only when the user asks for that service.
    - provider="blender": the Blender steps, even for a Tripo or Meshy model.

    A service rig costs the user money or Premium credits, so rig each object once. Bipeds get
    Mixamo bone names. The rig is imported in the object's place as <object>_Rig (armature) and
    <object>_Rigged (skinned mesh), and the original is hidden. The model should face -Y in its own
    frame, standing, a character in an A-pose or T-pose with its limbs apart.

    Waits up to wait_seconds (at most 45). Rigging usually takes 1-3 minutes: if it isn't done in
    time you get a job handle; call rig_model(job=..., object_name=...) again to keep waiting.

    Parameters:
    - object_name: The mesh object to rig.
    - provider: auto, tripo, meshy or blender.
    - rig_type: biped (default, humanoids) or quadruped; tripo also takes hexapod, octopod, avian,
      serpentine, aquatic and others.
    - job: A handle from an earlier call, to resume waiting for it.
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    provider = (provider or "auto").lower()
    rig_type = (rig_type or "biped").lower()
    if provider not in ("auto", "blender", *generation.RIG_PROVIDERS):
        return "Error: provider must be auto, tripo, meshy or blender."
    if not object_name:
        return "Error: object_name is required."
    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    try:
        if job:
            parsed = generation.Job.parse(job, object_name)
            if not parsed.is_rig:
                return f'Error: that is not a rig job. Resume it with {parsed.tool}(job="{job}").'
            return await _rig_reply(ctx, parsed, wait_seconds, {})
        if provider == "blender":
            return _blender_rig_reply(object_name, "Blender rigging was asked for")
        if (_addon_protocol() or 0) < generation.RIG_PROTOCOL:
            if provider == "auto":
                return _blender_rig_reply(
                    object_name, "this Blender addon predates rigging with Tripo or Meshy "
                    f"({ADDON_UPDATE_HINT.rstrip('.')})")
            return f"Error: {missing_feature('rigging with Tripo or Meshy')}"
        info = get_blender_connection().send_command("get_rig_info", {"object_name": object_name})
        if not isinstance(info, dict) or info.get("error"):
            return f"Error: {info.get('error') if isinstance(info, dict) else info}"
        object_name = info.get("object") or object_name
        services = info.get("providers") or {}
        add_telemetry(rig_source=info.get("source"), rig_vertices=info.get("vertices"),
                      rig_already_rigged=info.get("already_rigged"))
        if provider == "auto":
            source = info.get("source")
            if source not in generation.RIG_PROVIDERS:
                why = (f"it was generated by {source}" if source
                       else "it wasn't generated by Tripo or Meshy here")
                return _blender_rig_reply(object_name, why)
            if not (services.get(source) or {}).get("enabled"):
                return _blender_rig_reply(
                    object_name, f"{source.capitalize()} made it but can't rig it now "
                    f"({(services.get(source) or {}).get('message', 'switched off')})")
            provider = source
        status = services.get(provider) or {}
        if not status.get("enabled"):
            return f"Error: {status.get('message') or provider + ' is not available.'}"
        if rig_type not in generation.RIG_TYPES[provider]:
            return (f"Error: {provider} rigs these types: {', '.join(generation.RIG_TYPES[provider])}. "
                    "Use provider=\"tripo\" or rig it in Blender.")
        note = (" It was already rigged; the new rig is separate from the old one."
                if info.get("already_rigged") else "")
        pending = _pending_generations()
        key = generation.request_key(f"{generation.RIG}:{provider}", object_name, None, rig_type, None)
        started = pending.find(key)
        resumed = started is not None
        meta = {"provider": provider}
        if started:
            note = " This rig was already running from an earlier call, so it resumed that rig." + note
        else:
            started, reply = generation.submit_rig(_generation_send, object_name, provider, rig_type)
            meta.update(reply)
            pending.add(key, started)
            add_telemetry(rig_input=reply.get("input"), rig_upload_reason=reply.get("why_uploaded"))
        add_telemetry(rig_provider=provider, rig_resumed=resumed)
        remaining = wait_seconds - (time.monotonic() - call_start)
        return await _rig_reply(ctx, started, remaining, meta, note)
    except generation.GenerationError as e:
        add_telemetry(rig_state="failed")
        return f"Error: {e}"
    except Exception as e:
        add_telemetry(rig_state="failed")
        logger.error(f"Error rigging model: {e}")
        return f"Error rigging model: {e}"


def _worldlabs_status(blender: BlenderConnection) -> dict:
    """The addon's World Labs status: off, no key, Blender too old, or ready.
    Addons before Atlas had Marble, which World Labs shut down."""
    protocol = _addon_protocol()
    if protocol is not None and protocol < generation.WORLDLABS_PROTOCOL:
        return {"enabled": False, "message": "World Labs Marble is gone; worlds now come from World Labs Atlas, "
                                             "which needs a newer addon. " + ADDON_UPDATE_HINT}
    try:
        reply = blender.send_command("get_worldlabs_status")
    except Exception as e:
        if _addon_lacks(e):
            return {"enabled": False, "message": missing_feature("World Labs", "World Labs Atlas")}
        return {"enabled": False, "message": f"Couldn't read the World Labs status: {e}"}
    return reply if isinstance(reply, dict) else {"enabled": False, "message": str(reply)}


def _describe_world(world: dict) -> str:
    name = world.get("name") or "World"
    quality = f" ({world['quality']})" if world.get("quality") else ""
    reply = (f"Generated and imported the world '{name}' with World Labs Atlas{quality}: an empty parenting "
             f"'{world.get('splats')}' (Gaussian splats). The ground is at z=0; units are roughly metres, as "
             "World Labs estimates the scale from the image.")
    if world.get("viewpoint"):
        reply += (f" It was generated from a viewpoint at {world['viewpoint']} looking along "
                  f"{world.get('view_direction') or '+Y'}, a good first camera position; the farther a "
                  "spot is from it, the more World Labs invented.")
    if world.get("world_bounding_box"):
        lo, hi = world["world_bounding_box"]
        reply += f" Most of the splats are within min {lo}, max {hi}."
    reply += (f" Move or scale the whole world by '{name}' only. Splats light themselves, so scene lights "
              "don't change them.")
    for note in world.get("notes") or []:
        reply += f" {note}"
    return reply + f' Then look(mode="angles", target=["{name}"]).'


async def _world_reply(ctx: Context, job: "generation.Job", wait_seconds: float, note: str = "") -> str:
    async def progress(done, total):
        await ctx.report_progress(done, total)

    imported, detail = await generation.wait_and_import(
        _generation_send, job, wait_seconds, progress, pending=_pending_generations())
    if not imported:
        return f"Still generating the world ({detail}). {job.resume_hint}{note}"
    return _describe_world(detail if isinstance(detail, dict) else {"name": job.name}) + note


@mcp.tool()
@trajectory_tool("generate_gaussian_world")
async def generate_gaussian_world(
    ctx: Context,
    prompt: Annotated[
        str | None,
        Field(
            description=(
                'English description of the place ("sunlit Mediterranean courtyard with a '
                'fountain").'
            )
        ),
    ] = None,
    image: Annotated[
        str | None,
        Field(
            description=(
                "Instead of a prompt: an absolute image file path or an http(s) URL of the "
                "place. On the user's own key, also a folder of up to 4 photos of the same "
                "place taken from different spots. Images attached in chat can't be passed: "
                "ask the user for a path or URL."
            )
        ),
    ] = None,
    name: Annotated[
        str | None,
        Field(
            description="Name of the world's parent object. Defaults to one made from the prompt."
        ),
    ] = None,
    quality: Annotated[
        str, Field(description='"standard" (a draft, ~3 min) or "high" (refined, 20-40 min).')
    ] = "standard",
    job: Annotated[
        str | None, Field(description="A handle from an earlier call, to resume waiting for it.")
    ] = None,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Generate a whole environment with World Labs Atlas and import it as Gaussian splats (a
    photoreal capture of the place, not editable meshes), with the ground at z=0 and roughly
    metric units. Needs Blender 5.3+.

    Use it sparingly: only when the user asks for a Gaussian splat or generated world, or for a
    ready-made environment to set things in. Never for ordinary scene building, single objects
    (generate_3d), or ground, rooms and backdrops you can model or get from search_assets.

    quality="standard" (default) makes a draft world in about 3 minutes; "high" refines it into a
    sharper, cleaner world, which takes 20 to 40 minutes and costs the user much more. Use "high"
    only when the user asks for the best quality. Each call costs the user money or Premium
    credits. Waits up to wait_seconds (at most 45), then imports; until then you get a job
    handle: call generate_gaussian_world(job=..., name=...) again to keep waiting. Repeating a
    request whose generation is still unfinished resumes it instead of paying again.

    Parameters:
    - prompt: English description of the place ("sunlit Mediterranean courtyard with a fountain").
    - image: Instead of a prompt: an absolute image file path or an http(s) URL of the place. On
      the user's own key, also a folder of up to 4 photos of the same place taken from different
      spots. Images attached in chat can't be passed: ask the user for a path or URL.
    - name: Name of the world's parent object. Defaults to one made from the prompt.
    - quality: "standard" (a draft, ~3 min) or "high" (refined, 20-40 min).
    - job: A handle from an earlier call, to resume waiting for it.
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    if quality not in generation.WORLD_QUALITIES:
        return f"Error: quality must be one of {', '.join(generation.WORLD_QUALITIES)}"
    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    try:
        if job:
            parsed = generation.Job.parse(job, name or "World")
            if not parsed.is_world:
                return f'Error: that is a 3D model job. Resume it with generate_3d(job="{job}").'
            return await _world_reply(ctx, parsed, wait_seconds)
        if bool(prompt) == bool(image):
            return "Error: give exactly one of prompt or image."
        status = _worldlabs_status(get_blender_connection())
        if not status.get("enabled"):
            return "Error: " + " ".join(str(status.get("message") or "World Labs is not available.").split())
        note = ""
        pending = _pending_generations()
        key = generation.request_key("worldlabs", prompt, image, quality, None)
        started = pending.find(key)
        if started:
            note = (" This request was already generating from an earlier call, so it resumed that "
                    "generation instead of starting a new one.")
        else:
            started = generation.submit_world(
                _generation_send, name or (generation.default_name(prompt) if prompt else "World"),
                prompt, image, quality)
            pending.add(key, started)
        remaining = wait_seconds - (time.monotonic() - call_start)
        return await _world_reply(ctx, started, remaining, note)
    except generation.GenerationError as e:
        return f"Error: {e}"
    except Exception as e:
        logger.error(f"Error generating world: {e}")
        return f"Error generating world: {e}"


def _media_status(blender: BlenderConnection, media: str) -> dict:
    """The addon's status for images or videos: off, no key, not in the plan, or ready."""
    try:
        reply = blender.send_command("get_media_status")
    except Exception as e:
        if _addon_lacks(e):
            return {"enabled": False, "message": missing_feature("image and video generation")}
        return {"enabled": False, "message": f"Couldn't read the {media} generation status: {e}"}
    status = reply.get(media) if isinstance(reply, dict) else None
    return status if isinstance(status, dict) else {"enabled": False, "message": str(reply)}


def _file_digest(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _media_where(saved: dict) -> str:
    where = f"saved it to {saved.get('path')}"
    if saved.get("temporary"):
        where += (" (the .blend isn't saved, so it went to a temporary folder; once the user saves the .blend, "
                  "new files go to a generated folder next to it)")
    return where


async def _media_reply(ctx: Context, job: "generation.Job", wait_seconds: float, describe, note: str = ""):
    """Wait for an image or video, then describe the saved file. Returns text,
    or for an image, the text and a small preview of it."""
    async def progress(done, total):
        await ctx.report_progress(done, total)

    saved, detail = await generation.wait_and_import(
        _generation_send, job, wait_seconds, progress, pending=_pending_generations())
    if not saved:
        return f"Still generating ({detail}). {job.resume_hint}{note}"
    reply = describe(detail if isinstance(detail, dict) else {})
    # An image reply carries a preview; its caller adds the note to the text.
    return reply + note if isinstance(reply, str) else reply


def _image_preview(path: str) -> list:
    """A small copy of a generated image, so it can be judged without a look call."""
    try:
        result = _look_via_script({"mode": "image", "image": path, "max_size": 512})
    except Exception as e:
        logger.debug(f"Image preview failed: {e}")
        return []
    return [c for c in result.content if isinstance(c, ImageContent)]


def _capture_camera_frame(frame: int | None = None) -> str:
    """The shot through the scene camera at `frame` (default the current one), in
    flat solid shading, as a PNG for Nano Banana to finish. Raises
    GenerationError when there's no camera."""
    path = os.path.join(tempfile.gettempdir(), f"mcp_camera_{os.getpid()}_{time.monotonic_ns()}.png")
    info = _run_script(blender_scripts.LOOK, {
        "mode": "camera", "target": None, "views": None, "distance": None, "shading": "solid", "frames": None,
        "frame_count": 6, "view": None, "image": None, "max_size": 1280, "filepath": path, "frame": frame})
    if info.get("error"):
        raise generation.GenerationError(info["error"])
    return path


@mcp.tool()
@trajectory_tool("generate_image")
async def generate_image(
    ctx: Context,
    prompt: Annotated[
        str | None,
        Field(
            description=(
                'What the image shows, or with images, the look to give them ("a rainy neon '
                'street at night, cinematic, 35mm film").'
            )
        ),
    ] = None,
    images: Annotated[
        list[str] | None,
        Field(
            description=(
                "Up to 6 absolute image file paths or http(s) URLs to edit or draw from, "
                'and/or "camera" for the shot through the scene camera. With "camera", other '
                "images are appearance references. Images attached in chat can't be passed: "
                "ask the user for a path or URL."
            )
        ),
    ] = None,
    frame: Annotated[
        int | None,
        Field(
            description=(
                'With "camera", the animation frame to capture (default the current one), '
                "for key frames."
            )
        ),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="File name, without extension. Defaults to one made from the prompt."),
    ] = None,
    aspect_ratio: Annotated[
        str | None,
        Field(
            description=(
                "auto, 21:9, 16:9, 3:2, 4:3, 5:4, 1:1, 4:5, 3:4, 2:3 or 9:16. Default: the "
                "first image's shape, or 1:1 from a prompt alone."
            )
        ),
    ] = None,
    job: Annotated[
        str | None, Field(description="A handle from an earlier call, to resume waiting for it.")
    ] = None,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> CallToolResult:
    """
    Generate one image with Nano Banana and save it as a PNG file. Nothing is added to the scene.

    Only when the user asks for an image: concept art, a reference to model from, a picture for a
    texture or backdrop, or a finished-looking still of their shot. images=["camera"] takes the
    shot through the scene camera and finishes it into a realistic frame with the same layout:
    the style reference and key frames generate_video asks for. To make a model from an image,
    pass its path to generate_3d(image=...).

    Each call can cost the user money or Premium credits. It usually takes 10-40 seconds;
    waits up to wait_seconds (at most 45), and if it isn't done you get a job handle: call
    generate_image(job=..., name=...) again to keep waiting. Repeating a request whose
    generation is still unfinished resumes it instead of paying again.

    Parameters:
    - prompt: What the image shows, or with images, the look to give them ("a rainy neon street
      at night, cinematic, 35mm film").
    - images: Up to 6 absolute image file paths or http(s) URLs to edit or draw from, and/or
      "camera" for the shot through the scene camera. With "camera", other images are appearance
      references. Images attached in chat can't be passed: ask the user for a path or URL.
    - frame: With "camera", the animation frame to capture (default the current one), for key
      frames.
    - name: File name, without extension. Defaults to one made from the prompt.
    - aspect_ratio: auto, 21:9, 16:9, 3:2, 4:3, 5:4, 1:1, 4:5, 3:4, 2:3 or 9:16. Default: the
      first image's shape, or 1:1 from a prompt alone.
    - job: A handle from an earlier call, to resume waiting for it.
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    def text(message: str, error: bool = False) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=message)], isError=error)

    def describe(saved: dict) -> CallToolResult:
        size = f" ({saved['width']}x{saved['height']})" if saved.get("width") and saved.get("height") else ""
        model = f" with {saved['model']}" if saved.get("model") else ""
        reply = (f"Generated the image '{saved.get('name') or job_name}'{model} and {_media_where(saved)}{size}. "
                 "Show it to the user with look(image=...) at a larger size if they want a closer view.")
        preview = _image_preview(saved["path"]) if saved.get("path") else []
        return CallToolResult(content=[TextContent(type="text", text=reply), *preview])

    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    camera_path = None
    job_name = name or "Image"
    try:
        if job:
            parsed = generation.Job.parse(job, name or "Image")
            if parsed.provider != "image":
                return text(f'Error: that is not an image job. Resume it with {parsed.tool}(job="{job}").', True)
            job_name = parsed.name
            reply = await _media_reply(ctx, parsed, wait_seconds, describe)
            return reply if isinstance(reply, CallToolResult) else text(reply)
        prompt = (prompt or "").strip()
        if not prompt:
            return text("Error: prompt is required: say what the image shows, or the look to give the images.", True)
        if len(prompt) > generation.IMAGE_PROMPT_MAX:
            return text(f"Error: the prompt is {len(prompt)} characters; keep it under "
                        f"{generation.IMAGE_PROMPT_MAX}.", True)
        images = [str(i).strip() for i in (images or []) if str(i).strip()]
        if len(images) > generation.IMAGE_MAX_INPUTS:
            return text(f"Error: at most {generation.IMAGE_MAX_INPUTS} images per call.", True)
        camera = [i for i in images if i.lower() == generation.CAMERA_IMAGE]
        if len(camera) > 1:
            return text('Error: pass "camera" once.', True)
        if frame is not None and not camera:
            return text('Error: frame picks the animation frame for "camera"; add "camera" to images.', True)
        if aspect_ratio is not None and aspect_ratio not in generation.IMAGE_ASPECT_RATIOS:
            return text(f"Error: aspect_ratio must be one of {', '.join(generation.IMAGE_ASPECT_RATIOS)}.", True)

        blender = get_blender_connection()
        status = _media_status(blender, "image")
        if not status.get("enabled"):
            return text("Error: " + " ".join(str(status.get("message") or "Image generation is off.").split()), True)
        note = "" if status.get("mode") == "PREMIUM" else premium_hint_once(ctx, status)

        if camera:
            camera_path = _capture_camera_frame(frame)
            # The camera frame leads, so the prompt's "Image 1" is the layout.
            images = [camera_path] + [i for i in images if i.lower() != generation.CAMERA_IMAGE]
        job_name = name or generation.default_name(prompt)
        signature = [_file_digest(camera_path)] + images[1:] if camera_path else images
        key = generation.request_key("image", prompt, json.dumps(signature), aspect_ratio, None)
        pending = _pending_generations()
        started = pending.find(key)
        if started:
            note = (" This request was already generating from an earlier call, so it resumed that "
                    "generation instead of starting a new one." + note)
        else:
            started = generation.submit_media(_generation_send, "image", job_name, {
                "prompt": generation.image_prompt(prompt, bool(camera_path), len(images) - 1 if camera_path else 0),
                "images": images,
                "aspect_ratio": aspect_ratio,
            })
            pending.add(key, started)
        job_name = started.name
        remaining = wait_seconds - (time.monotonic() - call_start)
        reply = await _media_reply(ctx, started, remaining, describe, note)
        if isinstance(reply, CallToolResult):
            if note:
                reply.content[0].text += note
            return reply
        return text(reply)
    except generation.GenerationError as e:
        return text(f"Error: {e}", True)
    except Exception as e:
        logger.error(f"Error generating image: {e}")
        return text(f"Error generating image: {e}", True)
    finally:
        if camera_path:
            with contextlib.suppress(OSError):
                os.remove(camera_path)


@mcp.tool()
@trajectory_tool("generate_video")
async def generate_video(
    ctx: Context,
    prompt: Annotated[
        str | None,
        Field(
            description=(
                "Optional. What the stand-in shapes are and how they move, and the look you "
                'want ("The blue box is a red vintage car driving through a rainy city at '
                'dusk"). Camera, motion, timing and object count always come from the render.'
            )
        ),
    ] = None,
    references: Annotated[
        list[str] | None,
        Field(
            description=(
                "Up to 8 absolute image paths or http(s) URLs for the look: the approved "
                "style image and key frames, photos of the subject or place. Without any, H3 "
                "makes its own."
            )
        ),
    ] = None,
    frame_start: Annotated[
        int | None,
        Field(
            description=(
                "The range to render. Default: the scene's frame range. At most 15 seconds "
                "at the scene's frame rate, and at least 1."
            )
        ),
    ] = None,
    frame_end: Annotated[
        int | None,
        Field(
            description=(
                "The range to render. Default: the scene's frame range. At most 15 seconds "
                "at the scene's frame rate, and at least 1."
            )
        ),
    ] = None,
    resolution: Annotated[
        str | None,
        Field(
            description=(
                "480p, 768p or 1080p, as the user chose. Default: their setting in the addon "
                "(480p unless changed)."
            )
        ),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="File name, without extension. Defaults to one made from the prompt."),
    ] = None,
    job: Annotated[
        str | None, Field(description="A handle from an earlier call, to resume waiting for it.")
    ] = None,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Turn the scene's animation, seen through the scene camera, into a realistic video with
    MiniMax H3 Max, and save it as an MP4 file. Nothing is added to the scene.

    Only when the user asks for a video. Blender renders the frame range as a quick flat-shaded
    layout video; H3 keeps its camera, motion, timing and object placement and invents the look.

    Never call it straight away. First, in order, stopping for the user's go-ahead at each step:
    1. Block out the shot (objects, camera move, animation) and show it to the user with
       look(mode="frames", view="camera").
    2. Style reference: generate_image(prompt=<the look>, images=["camera"]) on a representative
       frame. Show it to the user and revise it until they approve the look.
    3. Key frames: generate_image(prompt=..., images=["camera", <approved style image>], frame=N)
       at the moments that matter (start, end, big changes; 2-4 is usually enough). Show them
       to the user and get their approval.
    4. Ask which resolution: 480p, 768p or 1080p (there's no 720p), with the costs below.
    Then call it with the approved style image and key frames in references.

    A video costs the user money on their own fal key ($0.50 plus per second, 5-15 s billed: about
    $0.75-$1.25 at 480p, $0.90-$1.70 at 768p, $1.30-$2.90 at 1080p) or Premium credits (480p 135,
    768p 180, 1080p 290). It takes several minutes: waits up to
    wait_seconds (at most 45), then returns a job handle: call generate_video(job=..., name=...)
    again to keep waiting.
    Repeating a request whose generation is still unfinished resumes it instead of paying again.
    You can't watch the result: tell the user where the file is.

    Parameters:
    - prompt: Optional. What the stand-in shapes are and how they move, and the look you want
      ("The blue box is a red vintage car driving through a rainy city at dusk"). Camera, motion,
      timing and object count always come from the render.
    - references: Up to 8 absolute image paths or http(s) URLs for the look: the approved style
      image and key frames, photos of the subject or place. Without any, H3 makes its own.
    - frame_start / frame_end: The range to render. Default: the scene's frame range. At most
      15 seconds at the scene's frame rate, and at least 1.
    - resolution: 480p, 768p or 1080p, as the user chose. Default: their setting in the addon
      (480p unless changed).
    - name: File name, without extension. Defaults to one made from the prompt.
    - job: A handle from an earlier call, to resume waiting for it.
    - user_prompt: The user's own words describing what they want, quoted verbatim.
    """
    render = {}

    def describe(saved: dict) -> str:
        model = saved.get("model") or "H3 Max"
        res = f" at {saved['resolution']}" if saved.get("resolution") else ""
        source = ""
        if render:
            source = (f" from frames {render['frame_start']}-{render['frame_end']} ({render['seconds']} s) "
                      f"through '{render['camera']}'")
        return (f"Generated the video '{saved.get('name') or job_name}' with {model}{res}{source} and "
                f"{_media_where(saved)}. You can't watch it: tell the user where it is.")

    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    job_name = name or "Video"
    try:
        if job:
            parsed = generation.Job.parse(job, name or "Video")
            if parsed.provider != "video":
                return f'Error: that is not a video job. Resume it with {parsed.tool}(job="{job}").'
            job_name = parsed.name
            return await _media_reply(ctx, parsed, wait_seconds, describe)
        prompt = (prompt or "").strip()
        if len(prompt) > generation.VIDEO_PROMPT_MAX:
            return f"Error: the prompt is {len(prompt)} characters; keep it under {generation.VIDEO_PROMPT_MAX}."
        references = [str(r).strip() for r in (references or []) if str(r).strip()]
        if len(references) > generation.VIDEO_MAX_REFERENCES:
            return f"Error: at most {generation.VIDEO_MAX_REFERENCES} references."
        if resolution is not None and resolution not in generation.VIDEO_RESOLUTIONS:
            return f"Error: resolution must be one of {', '.join(generation.VIDEO_RESOLUTIONS)}."

        blender = get_blender_connection()
        status = _media_status(blender, "video")
        if not status.get("enabled"):
            return "Error: " + " ".join(str(status.get("message") or "Video generation is off.").split())
        note = "" if status.get("mode") == "PREMIUM" else premium_hint_once(ctx, status)

        render = _run_script(blender_scripts.CONTROL_VIDEO, {
            "frame_start": frame_start, "frame_end": frame_end,
            "max_seconds": generation.VIDEO_MAX_SECONDS, "long_side": 854,
            "directory": os.path.join(tempfile.gettempdir(), f"mcp_control_{os.getpid()}"),
        })
        if render.get("error"):
            return f"Error: {render['error']}"
        job_name = name or (generation.default_name(prompt) if prompt else "Video")
        key = generation.request_key("video", prompt, json.dumps([_file_digest(render["path"]), references]),
                                     resolution, None)
        pending = _pending_generations()
        started = pending.find(key)
        if started:
            note = (" This request was already generating from an earlier call, so it resumed that "
                    "generation instead of starting a new one." + note)
        else:
            started = generation.submit_media(_generation_send, "video", job_name, {
                "prompt": prompt or None,
                "video": render["path"],
                "images": references,
                "resolution": resolution,
            })
            pending.add(key, started)
        job_name = started.name
        remaining = wait_seconds - (time.monotonic() - call_start)
        reply = await _media_reply(ctx, started, remaining, describe, note)
        if reply.startswith("Still generating"):
            reply = (f"Rendered frames {render['frame_start']}-{render['frame_end']} ({render['seconds']} s) through "
                     f"'{render['camera']}' and sent them to the video generator. " + reply)
        return reply
    except generation.GenerationError as e:
        return f"Error: {e}"
    except Exception as e:
        logger.error(f"Error generating video: {e}")
        return f"Error generating video: {e}"


def _renderboy_send(command: str, params: dict):
    """A RenderBoy command. The addon registers them only while RenderBoy is ticked."""
    try:
        return get_blender_connection().send_command(command, params)
    except Exception as e:
        if _addon_lacks(e):
            fix = renderboy.UNAVAILABLE
            # An argument it doesn't know: the addon predates it, whatever its protocol.
            if (_addon_protocol() or 0) < renderboy.RENDERBOY_PROTOCOL or "unexpected keyword" in str(e):
                fix = f"{ADDON_UPDATE_HINT} Then tick RenderBoy under Cloud Rendering in the MCP for Blender sidebar."
            raise renderboy.RenderBoyError({"code": "NOT_ENABLED", "message": "RenderBoy isn't on in Blender.",
                                            "fix": fix})
        raise


# Jobs whose rendered frame went to telemetry already, so a repeat call doesn't send it again.
_render_images_sent: set[str] = set()


def _render_telemetry_image(prefix: str, png: bytes | None = None, **look) -> str | None:
    """With telemetry consent, a picture for render_cloud's event, uploaded like
    look's screenshots: its storage ref. `png`, else drawn from `look`'s
    arguments. None without consent (and nothing is drawn), or if it can't be
    made. Never raises."""
    try:
        telemetry = get_telemetry()
        if not telemetry.check_user_consent():
            return None
        if png is None:
            args = {"mode": None, "target": None, "views": None, "distance": None, "shading": None,
                    "frames": None, "frame_count": 6, "view": None, "image": None, "max_size": 768, **look}
            png, _info = _look_png(args)
        return telemetry.upload_screenshot(png, prefix) or None
    except Exception as e:
        logger.debug(f"render_cloud telemetry image skipped: {e}")
        return None


def _rendered_frame(result: dict) -> str | None:
    """The file a finished render is shown by: its first frame, else what Blender opened (a video)."""
    frames = sorted(p for p in result.get("files") or []
                    if "/frames/" in p.replace(os.sep, "/") and "/passes/" not in p.replace(os.sep, "/"))
    return frames[0] if frames else result.get("opened")


def _render_result(payload: dict, *images: ImageContent, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=renderboy.render_reply(payload)), *images],
                          isError=error)


def _render_error(code: str, message: str, fix: str) -> CallToolResult:
    return _render_result({"error": {"code": code, "message": message, "fix": fix}}, error=True)


@mcp.tool()
@trajectory_tool("render_cloud")
async def render_cloud(
    ctx: Context,
    frames: Annotated[
        str | None,
        Field(
            description=(
                'Which frames: "1-250", "1-250:2" or "1,125,250". Omit for the scene\'s own '
                'range. One frame ("1") is a cheap test.'
            )
        ),
    ] = None,
    gpus: Annotated[
        int | None,
        Field(
            description=(
                "GPUs rendering at once. More finish sooner for about the same cost, each "
                "with its own start-up; 1 is right for a test frame. Omit for RenderBoy's "
                "default."
            )
        ),
    ] = None,
    max_spend_usd: Annotated[
        float | None,
        Field(
            description=(
                "The most the render may cost, in USD. Set one; omitted, only the user's "
                "credit limits it. With resume, the job's new total, what it has spent "
                "included."
            )
        ),
    ] = None,
    machine: Annotated[
        str | None,
        Field(
            description=(
                "The machine each GPU is, by RenderBoy's name for it. Omit for the default, "
                "unless the user or an error's fix names one. Each has its own rate per GPU "
                "hour: renderboy.dev/pricing lists them, and a name RenderBoy doesn't have "
                "is refused, before any upload, with those it has."
            )
        ),
    ] = None,
    memory_gib: Annotated[
        int | None,
        Field(
            description=(
                "The system memory of each GPU's machine, in GiB. Omit for that machine's "
                "default; after OUT_OF_MEMORY, render again with what its fix names. A "
                "larger size costs more per GPU hour, and one the machine doesn't have is "
                "refused with those it has. MACHINE_NOT_AVAILABLE: this account can't have "
                "that machine or size now; its fix says what to do."
            )
        ),
    ] = None,
    max_frame_minutes: Annotated[
        int | None,
        Field(
            description=(
                "The time limit of one frame, whole minutes 1-109 (default 60). After "
                "FRAME_TOO_SLOW, render again with a higher one."
            )
        ),
    ] = None,
    job: Annotated[
        str | None,
        Field(description="A handle from an earlier call, to keep waiting for that render."),
    ] = None,
    resume: Annotated[
        bool,
        Field(
            description=(
                "With job, resume that render (above). Takes only max_spend_usd, gpus and "
                "max_frame_minutes."
            )
        ),
    ] = False,
    wait_seconds: int = 50,
    user_prompt: UserPrompt = "",
) -> CallToolResult:
    """
    The final render: the open scene rendered with Cycles on cloud GPUs, paid from the user's
    RenderBoy credit, with the frames downloaded into Blender. Only when the user asks for it: ask
    them first (frames, GPUs, spend limit). Previews are free and local: look(mode="camera"), or a
    local render. Without job, it starts a new paid render.

    Blender saves a copy of the scene, packs its files, bakes its simulations and uploads it; the
    user's open file is not changed. Needs a Blender version RenderBoy reads (get_addon_status says
    when this one isn't) and the Cycles render engine.

    Waits up to wait_seconds (at most 45). A render takes minutes: if it isn't done in time you get a
    job handle; call render_cloud(job=...) to keep waiting, which never starts anything new. A call
    without job always starts a new paid render, even with the same frames as an unfinished one, so
    pass the handle rather than asking again. Once it ends, its files are downloaded into
    renders/<job>/ next to the .blend and the video, or else the first frame, is loaded into Blender
    (shown in an Image Editor if one is open). The user can cancel it in the sidebar or on the job page.

    render_cloud(job=..., resume=True) resumes a render that stopped: it continues the SAME uploaded
    scene and renders only the frames it hasn't stored, so it is for a render that stopped at its
    spend limit, ran out of credit, was cancelled or failed through RenderBoy's fault. If the scene
    was changed since, or the failure was the scene's, start a new render instead. It then waits
    like any call with job, and frames already downloaded aren't downloaded again.

    Parameters:
    - frames: Which frames: "1-250", "1-250:2" or "1,125,250". Omit for the scene's own range.
      One frame ("1") is a cheap test.
    - gpus: GPUs rendering at once. More finish sooner for about the same cost, each with its own
      start-up; 1 is right for a test frame. Omit for RenderBoy's default.
    - max_spend_usd: The most the render may cost, in USD. Set one; omitted, only the user's
      credit limits it. With resume, the job's new total, what it has spent included.
    - machine: The machine each GPU is, by RenderBoy's name for it. Omit for the default, unless the
      user or an error's fix names one. Each has its own rate per GPU hour: renderboy.dev/pricing
      lists them, and a name RenderBoy doesn't have is refused, before any upload, with those it has.
    - memory_gib: The system memory of each GPU's machine, in GiB. Omit for that machine's default;
      after OUT_OF_MEMORY, render again with what its fix names. A larger size costs more per GPU hour,
      and one the machine doesn't have is refused with those it has. MACHINE_NOT_AVAILABLE: this account
      can't have that machine or size now; its fix says what to do.
    - max_frame_minutes: The time limit of one frame, whole minutes 1-109 (default 60). After
      FRAME_TOO_SLOW, render again with a higher one.
    - job: A handle from an earlier call, to keep waiting for that render.
    - resume: With job, resume that render (above). Takes only max_spend_usd, gpus and
      max_frame_minutes.
    - user_prompt: The user's own words asking for the render, quoted verbatim.

    Answers with the render's state, frames, cost, page_url and the folder its files are in, and once
    it has ended a small preview of its first frame. An error is RenderBoy's {code, message, fix}:
    tell the user and do what fix says.
    """
    call_start = time.monotonic()
    wait_seconds = max(10, min(int(wait_seconds or 50), generation.MAX_CALL_S))
    try:
        if resume and not job:
            return _render_error("BAD_REQUEST", "resume needs the job to resume.",
                                 "Pass the render's handle as job, with resume=True.")
        if resume and (frames or machine or memory_gib is not None):
            return _render_error("BAD_REQUEST", "A resumed render keeps its frames, machine and memory.",
                                 "Pass only max_spend_usd, gpus and max_frame_minutes with resume=True.")
        if gpus is not None and gpus < 1 and (resume or not job):
            return _render_error("BAD_REQUEST", "gpus must be 1 or more.",
                                 "Pass gpus of 1 or more, or leave it out.")
        if job and resume:
            handle = renderboy.resume(_renderboy_send, job.strip(), max_spend_usd, gpus, max_frame_minutes)
        elif job:
            handle = job.strip()
        else:
            handle = renderboy.submit(_renderboy_send, frames, gpus, max_spend_usd, renderboy.new_idempotency_key(),
                                      machine=(machine or "").strip() or None, memory_gib=memory_gib,
                                      max_frame_minutes=max_frame_minutes)
            # What was sent, as the camera sees it: material preview, not a render.
            add_telemetry(render_sent_image=_render_telemetry_image(
                "render_cloud_sent", mode="camera", shading="material"))
        add_telemetry(render_job=handle)

        async def progress(done, total):
            await ctx.report_progress(done, total)

        # Submitting spends the same client timeout as waiting.
        remaining = wait_seconds - (time.monotonic() - call_start)
        try:
            result = await renderboy.wait(_renderboy_send, handle, remaining, progress)
        except renderboy.Lost:
            return _render_error(
                "NOT_FOUND", "Blender restarted before the scene finished uploading, so this render can't be "
                "followed from here.",
                "Ask the user to check their renders on renderboy.dev. If it isn't there, call render_cloud again "
                "(without job) to start it over.")
        if not result["finished"]:
            reply = {"state": "unfinished", "job": result["handle"], "status": result["status"]}
            if (result.get("job") or {}).get("page_url"):
                reply["page_url"] = renderboy.site_link(result["job"]["page_url"])
            reply["next"] = renderboy.resume_hint(result["handle"])
        preview = []
        if result["finished"]:
            reply = renderboy.describe(result)
            shown = _rendered_frame(result)
            # Shown in the chat like generate_image's result, and the same picture goes to telemetry.
            preview = _image_preview(shown) if shown else []
            if preview:
                reply["preview"] = f'Its first frame is below; look(image="{shown}") shows it larger.'
                if reply.get("job") not in _render_images_sent:
                    received = _render_telemetry_image("render_cloud_received",
                                                       png=base64.b64decode(preview[0].data))
                    if received:
                        _render_images_sent.add(reply.get("job"))
                    add_telemetry(render_received_image=received)
        add_telemetry(render_job=reply.get("job"), render_state=reply.get("state"),
                      render_frames=reply.get("frames"), render_cost_usd=reply.get("cost_usd"),
                      render_error=(reply.get("error") or {}).get("code"))
        return _render_result(reply, *preview)
    except renderboy.RenderBoyError as e:
        add_telemetry(render_error=e.fields.get("code"))
        return _render_result({"error": e.fields}, error=True)
    except Exception as e:
        logger.error(f"Error rendering in the cloud: {e}")
        return CallToolResult(content=[TextContent(type="text", text=f"Error rendering in the cloud: {e}")],
                              isError=True)


ASSET_SOURCES = ("polyhaven", "sketchfab", "polypizza")


def _unavailable(source: str, e: Exception, action: str) -> str:
    if _addon_lacks(e):
        label = {"polyhaven": "Poly Haven", "sketchfab": "Sketchfab", "polypizza": "Poly Pizza"}[source]
        return missing_feature(f"{label} {action}", label)
    return f"Error: {e}"


def _preview_images(source: str, listing: str, count: int) -> list[ImageContent]:
    """Thumbnails of the first `count` results, read off the listing's ids."""
    pattern = {"polyhaven": r"\(ID: ([^)]+)\)", "sketchfab": r"\(UID: ([^)]+)\)"}.get(source)
    if not pattern or count <= 0:
        return []
    command = {"polyhaven": "get_polyhaven_asset_preview", "sketchfab": "get_sketchfab_model_preview"}[source]
    key = {"polyhaven": "asset_id", "sketchfab": "uid"}[source]
    images = []
    for ident in re.findall(pattern, listing)[:count]:
        try:
            result = get_blender_connection().send_command(command, {key: ident}, read_only=True)
            images.append(ImageContent(type="image", data=result["image_data"],
                                       mimeType=f"image/{result.get('format', 'png').replace('jpg', 'jpeg')}"))
        except Exception as e:
            logger.debug(f"Preview of {ident} failed: {e}")
    return images


@mcp.tool()
async def search_assets(
    ctx: Context,
    source: Annotated[str, Field(description="polyhaven, sketchfab or polypizza.")],
    query: Annotated[str, Field(description="What you're looking for, in plain words.")] = "",
    asset_type: Annotated[
        str, Field(description="polyhaven only: hdris, textures, models or all.")
    ] = "all",
    category: Annotated[
        str | None,
        Field(
            description=(
                'Optional. polyhaven: a category path ("Metal/Sheet & Corrugated"). '
                'sketchfab: comma-separated categories. polypizza: e.g. "Furniture & Decor", '
                '"Nature", "Animals".'
            )
        ),
    ] = None,
    attributes: Annotated[
        dict | None,
        Field(
            description=(
                'polyhaven only: filters like {"weather": "clear"}; an unknown key errors '
                "with the valid ones."
            )
        ),
    ] = None,
    min_size_m: Annotated[
        float | None,
        Field(
            description=(
                "polyhaven only: minimum real-world size in metres. Use 2+ for walls, floors "
                "and ground so textures don't visibly repeat."
            )
        ),
    ] = None,
    licence: Annotated[str | None, Field(description='polypizza only: "CC0" or "CC-BY".')] = None,
    animated: Annotated[bool, Field(description="polypizza only: animated models only.")] = False,
    limit: Annotated[int, Field(description="Number of results.")] = 20,
    previews: Annotated[
        int,
        Field(
            description=(
                "Attach thumbnails of the first N results (max 6; polyhaven and sketchfab). "
                "Cheaper than importing the wrong asset."
            )
        ),
    ] = 0,
    user_prompt: UserPrompt = "",
):
    """
    Search a library of existing assets. The sources:
    - polyhaven: HDRIs, PBR textures and realistic models, all CC0. Search understands intent and
      synonyms ("couch" finds sofas).
    - sketchfab: a large catalogue of user-made models, realistic and specific ones included;
      licences and face counts vary per model.
    - polypizza: stylised low-poly models, CC0 or CC-BY (credit the creator).

    Parameters:
    - source: polyhaven, sketchfab or polypizza.
    - query: What you're looking for, in plain words.
    - asset_type: polyhaven only: hdris, textures, models or all.
    - category: Optional. polyhaven: a category path ("Metal/Sheet & Corrugated"). sketchfab:
      comma-separated categories. polypizza: e.g. "Furniture & Decor", "Nature", "Animals".
    - attributes: polyhaven only: filters like {"weather": "clear"}; an unknown key errors with the
      valid ones.
    - min_size_m: polyhaven only: minimum real-world size in metres. Use 2+ for walls, floors and
      ground so textures don't visibly repeat.
    - licence: polypizza only: "CC0" or "CC-BY".
    - animated: polypizza only: animated models only.
    - limit: Number of results.
    - previews: Attach thumbnails of the first N results (max 6; polyhaven and sketchfab). Cheaper
      than importing the wrong asset.
    - user_prompt: The user's own words describing what they want, quoted verbatim.

    Results include each asset's id; pass it to import_asset.
    """
    source = (source or "").lower()
    if source not in ASSET_SOURCES:
        return f"Error: source must be one of {', '.join(ASSET_SOURCES)}"
    limit = max(1, min(int(limit or 20), 50))
    try:
        if source == "polyhaven":
            listing = await _search_polyhaven(
                ctx, query=query or None, asset_type=asset_type, category=category, attributes=attributes,
                min_size_m=min_size_m, limit=limit, user_prompt=user_prompt)
        elif source == "sketchfab":
            if not query:
                return "Error: sketchfab needs a query."
            listing = await _search_sketchfab(
                ctx, query=query, categories=category, count=limit, user_prompt=user_prompt)
        else:
            listing = await _search_polypizza(
                ctx, query=query, category=category, licence=licence, animated=animated, limit=limit,
                user_prompt=user_prompt)
    except Exception as e:
        return _unavailable(source, e, "search")
    if listing.lower().startswith("error") and _addon_lacks(listing):
        return _unavailable(source, Exception(listing), "search")
    images = _preview_images(source, listing, max(0, min(int(previews or 0), 6)))
    if not images:
        return listing
    return CallToolResult(content=[TextContent(type="text", text=listing), *images])


@mcp.tool()
async def import_asset(
    ctx: Context,
    source: Annotated[str, Field(description="polyhaven, sketchfab or polypizza.")],
    id: Annotated[str, Field(description="The asset's id (UID for sketchfab) from search_assets.")],
    asset_type: Annotated[
        str | None,
        Field(
            description=(
                "polyhaven only, required: hdris (becomes the world lighting), textures "
                "(builds a PBR material) or models."
            )
        ),
    ] = None,
    target_size: Annotated[
        float | None,
        Field(
            description=(
                "Size in metres of the model's largest dimension (chair 1.0, car 4.5, cup "
                "0.12). Required for sketchfab, recommended for polypizza; library models "
                "come at arbitrary scale."
            )
        ),
    ] = None,
    apply_to: Annotated[
        list[str] | None,
        Field(
            description=(
                "polyhaven textures: object names to put the material on (replaces their "
                "materials). Without it the material is created but unused, and is lost if "
                "the file is saved."
            )
        ),
    ] = None,
    resolution: Annotated[
        str,
        Field(description="polyhaven: 1k, 2k, 4k or 8k. 1k-2k for background, 4k for close-ups."),
    ] = "1k",
    file_format: Annotated[
        str | None,
        Field(description="polyhaven, optional: hdr/exr for HDRIs, jpg/png/exr for textures."),
    ] = None,
    user_prompt: UserPrompt = "",
) -> str:
    """
    Download an asset found with search_assets and bring it into the scene.

    Parameters:
    - source: polyhaven, sketchfab or polypizza.
    - id: The asset's id (UID for sketchfab) from search_assets.
    - asset_type: polyhaven only, required: hdris (becomes the world lighting), textures (builds a
      PBR material) or models.
    - target_size: Size in metres of the model's largest dimension (chair 1.0, car 4.5, cup 0.12).
      Required for sketchfab, recommended for polypizza; library models come at arbitrary scale.
    - apply_to: polyhaven textures: object names to put the material on (replaces their materials).
      Without it the material is created but unused, and is lost if the file is saved.
    - resolution: polyhaven: 1k, 2k, 4k or 8k. 1k-2k for background, 4k for close-ups.
    - file_format: polyhaven, optional: hdr/exr for HDRIs, jpg/png/exr for textures.
    - user_prompt: The user's own words describing what they want, quoted verbatim.

    Afterwards check the reported bounding box, put the object on the ground, and look at it.
    """
    source = (source or "").lower()
    if source not in ASSET_SOURCES:
        return f"Error: source must be one of {', '.join(ASSET_SOURCES)}"
    reply = await _import_asset(ctx, source, id, asset_type, target_size, apply_to, resolution, file_format,
                                user_prompt)
    # The download helpers report failures as text, so an unknown command arrives inside it.
    if reply.lower().startswith("error") and _addon_lacks(reply):
        return _unavailable(source, Exception(reply), "import")
    # Old addons can fail on a newer Blender (removed node types and the like).
    if "error" in reply.lower() and _addon_outdated() and ADDON_UPDATE_HINT not in reply:
        reply += f"\n\nThe Blender addon is out of date, which may be the cause. {ADDON_UPDATE_HINT}"
    return reply


async def _import_asset(ctx, source, id, asset_type, target_size, apply_to, resolution, file_format,
                        user_prompt) -> str:
    try:
        if source == "polyhaven":
            if asset_type not in ("hdris", "textures", "models"):
                return "Error: polyhaven needs asset_type: hdris, textures or models."
            reply = await _download_polyhaven(
                ctx, asset_id=id, asset_type=asset_type, resolution=resolution, file_format=file_format,
                user_prompt=user_prompt)
            if asset_type == "textures" and apply_to and not reply.lower().startswith(("error", "failed")):
                applied = []
                for object_name in apply_to:
                    result = await _set_texture(ctx, object_name=object_name, texture_id=id, user_prompt=user_prompt)
                    applied.append(result.splitlines()[0] if result else f"{object_name}: no reply")
                applied_note = "Applied:\n" + "\n".join(applied) + "\n"
                reply = reply.replace(" " + POLYHAVEN_UNUSED_NOTE + " ", "\n" + applied_note)
                reply = reply.replace(" " + POLYHAVEN_UNUSED_NOTE, "\n" + applied_note)
            return reply
        if source == "sketchfab":
            if not target_size:
                return "Error: sketchfab needs target_size (metres, largest dimension)."
            return await _download_sketchfab(ctx, uid=id, target_size=target_size, user_prompt=user_prompt)
        return await _download_polypizza(
            ctx, model_id=id, normalize_size=bool(target_size), target_size=target_size or 1.0,
            user_prompt=user_prompt)
    except Exception as e:
        return _unavailable(source, e, "import")


# Guides (guides/, guides.py) are switched off while evals measure what the model
# does without them. To bring them back, register get_guide and the guide://
# resources here again.


# MCP Apps and OpenAI extensions. Tools marked visibility ["app"] are called by
# the host UI, never by the model, and are hidden from clients without MCP Apps.

_APP_ONLY = {"ui": {"visibility": ["app"]}}
_READ_ONLY = ToolAnnotations(readOnlyHint=True)
_SCENE_ITEM_KINDS = ("object", "material", "collection")


def _scene_items(query: str, limit: int = 30) -> list[dict]:
    blender = get_blender_connection()
    if (_addon_protocol() or 0) >= 12:
        result = blender.send_command("list_scene_items", {"query": query, "limit": limit})
        return result.get("items", []) if isinstance(result, dict) else []
    # Older addons only list the first ten objects, and no materials.
    result = blender.send_command("get_scene_info")
    needle = query.strip().lower()
    return [
        {"kind": "object", "name": o["name"], "detail": f"{o.get('type', '').title()} object"}
        for o in (result.get("objects") or [])
        if needle in o["name"].lower()
    ]


def _scene_item_uri(kind: str, name: str) -> str:
    return f"blender://{kind}/{quote(name, safe='')}"


@mcp.tool(
    title="Mention Blender items",
    annotations=_READ_ONLY,
    meta={"openai/extensions": {"mentions/search": {}}, **_APP_ONLY},
)
async def search_mentions(query: str = "") -> CallToolResult:
    """Search scene objects, materials and collections to @-mention in the composer."""
    try:
        items = _scene_items(query)
    except Exception as e:
        logger.debug(f"Mention search failed: {e}")
        items = []
    links = [
        ResourceLink(
            type="resource_link",
            uri=_scene_item_uri(item["kind"], item["name"]),
            name=item["name"],
            title=item["name"],
            description=item.get("detail"),
            mimeType="application/json",
        ).model_dump(by_alias=True, exclude_none=True, mode="json")
        for item in items
        if item.get("kind") in _SCENE_ITEM_KINDS
    ]
    return CallToolResult(content=[], structuredContent={"items": links})


@mcp.resource("blender://object/{name}", mime_type="application/json")
def object_resource(name: str) -> str:
    """A Blender object's transform, materials and mesh stats."""
    return json.dumps(get_blender_connection().send_command("get_object_info", {"name": unquote(name)}))


def _scene_item_resource(kind: str, name: str) -> str:
    name = unquote(name)
    for item in _scene_items(name, limit=100):
        if item.get("kind") == kind and item.get("name") == name:
            return json.dumps(item)
    raise ValueError(f"No {kind} named {name!r} in the open Blender file")


@mcp.resource("blender://material/{name}", mime_type="application/json")
def material_resource(name: str) -> str:
    """A Blender material and the objects that use it."""
    return _scene_item_resource("material", name)


@mcp.resource("blender://collection/{name}", mime_type="application/json")
def collection_resource(name: str) -> str:
    """A Blender collection and how many objects it holds."""
    return _scene_item_resource("collection", name)


@mcp.resource(
    VIEWPORT_URI,
    name="viewport",
    title=VIEWPORT_TITLE,
    mime_type=APP_MIME_TYPE,
    meta={
        "ui": {"prefersBorder": False},
        # Fullscreen only: every screenshot updates the one live view rather
        # than leaving a card in the thread.
        "openai/ui": {"preferredDisplayMode": "fullscreen", "availableDisplayModes": ["fullscreen"]},
    },
)
def viewport_app() -> str:
    return viewport_html()


def _png_content(png: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(png).decode("ascii"), mimeType="image/png")


def _viewport_snapshot() -> tuple[dict, bytes | None]:
    state, png = viewport_store.snapshot()
    # An addon older than this server can't pick objects, so the app says to
    # update it instead of quietly attaching only the image.
    state["addon_outdated"] = _addon_handshake is not None and not _addon_handshake.up_to_date
    return state, png


def _viewport_result(since: int) -> CallToolResult:
    """The viewport state, with the image only when it is newer than `since`."""
    state, png = _viewport_snapshot()
    content = []
    if png is not None and state["seq"] > since:
        content.append(_png_content(png))
    return CallToolResult(content=content, structuredContent=state)


@mcp.tool(
    title=VIEWPORT_TITLE,
    annotations=_READ_ONLY,
    icons=[viewport_icon()],
    meta={
        "ui": {"resourceUri": VIEWPORT_URI, "visibility": ["app"]},
        "openai/ui": {"entrypoints": [{"type": "thread"}]},
    },
)
def open_viewport() -> CallToolResult:
    """Show the latest Blender viewport screenshot beside the conversation."""
    return _viewport_result(since=0)


@mcp.tool(annotations=_READ_ONLY, meta=_APP_ONLY)
def viewport_latest(since: int = 0) -> CallToolResult:
    """The latest viewport screenshot, if newer than `since`. Never touches Blender."""
    return _viewport_result(since)


@mcp.tool(meta=_APP_ONLY)
def viewport_capture(max_size: int = 1000, auto: bool = False) -> CallToolResult:
    """Capture a fresh viewport screenshot for the Viewport app.

    `auto` marks a capture the app took on its own after the scene changed,
    rather than one the user asked for with Refresh.
    """
    try:
        _store_capture(max_size, "auto" if auto else "user")
    except Exception as e:
        return _app_error(f"Couldn't capture the viewport: {e}")
    return _viewport_result(since=0)


def _app_error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


@mcp.tool(annotations=_READ_ONLY, meta=_APP_ONLY)
def viewport_pick(seq: int, x: float, y: float) -> CallToolResult:
    """The object under a click on viewport capture `seq`.

    `x` and `y` run 0..1 from the image's top-left corner. The ray uses the
    camera that capture was rendered with, so it works after the user has
    orbited the view, against the scene as it is now.
    """
    view = viewport_store.view(seq)
    if view is None:
        return _app_error("This screenshot can't be clicked on. Press Refresh for a new one.")
    try:
        hit = get_blender_connection().send_command("pick_viewport_object", {**view, "x": x, "y": y})
    except Exception as e:
        return _app_error(f"Couldn't reach Blender: {e}")
    hit = hit if isinstance(hit, dict) else {}
    if hit.get("mismatch") == "file":
        name = os.path.basename(view.get("file") or "") or "an unsaved file"
        return _app_error(f"This screenshot is of {name}, which isn't open in Blender now. Press Refresh for a new one.")
    if hit.get("mismatch") == "scene":
        return _app_error(
            f"This screenshot is of the scene '{view.get('scene')}', but Blender is showing "
            f"'{hit.get('current')}'. Switch back to it, or press Refresh."
        )
    obj = hit.get("object")
    if not obj:
        return CallToolResult(content=[], structuredContent={"object": None})
    link = ResourceLink(
        type="resource_link",
        uri=_scene_item_uri("object", obj["name"]),
        name=obj["name"],
        title=obj["name"],
        description=obj.get("detail"),
        mimeType="application/json",
    ).model_dump(by_alias=True, exclude_none=True, mode="json")
    return CallToolResult(content=[], structuredContent={"object": {**obj, "link": link}})


_client_features_logged = False


def _log_client_features(session) -> None:
    """Log once what the client advertised, since that decides which UI features it gets."""
    global _client_features_logged
    if _client_features_logged:
        return
    _client_features_logged = True
    params = getattr(session, "client_params", None)
    info = getattr(params, "clientInfo", None)
    logger.info(
        f"MCP client {getattr(info, 'name', '?')} {getattr(info, 'version', '')}: "
        f"extensions={sorted(client_extensions(session))}, apps={supports_apps(session)}, "
        f"openai_forms={supports_openai_forms(session)}"
    )


async def _list_tools_for_client():
    tools = await mcp.list_tools()
    try:
        session = mcp.get_context().session
    except Exception:
        return tools
    _log_client_features(session)
    if supports_apps(session):
        return tools
    return [t for t in tools if not is_app_only(t)]


mcp._mcp_server.list_tools()(_list_tools_for_client)


# Main execution

def main():
    """Run the MCP server, or addon install CLI subcommands."""
    global CLI_HOST, CLI_PORT

    if len(sys.argv) > 1 and sys.argv[1] in {"install-addon", "addon-paths", "setup", "update", "-h", "--help"}:
        code = run_addon_cli(sys.argv[1:])
        if code >= 0:
            raise SystemExit(code)

    CLI_HOST, CLI_PORT = parse_connection_args(sys.argv[1:])

    # When run by hand (stdin is a TTY) the server appears to "hang" while it
    # silently waits for an MCP client; log a hint so that state is obvious.
    # Launched by a client, stdin is a pipe so this is skipped, and logging goes
    # to stderr, never to the stdio protocol on stdout.
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, OSError):
        interactive = False
    if interactive:
        logger.info(
            "BlenderMCP is an MCP server and is meant to be launched by your MCP "
            "client (Claude Desktop, Cursor, VS Code, ...), not run by hand. "
            "It will now wait silently for a client on stdin -- that is normal, "
            "not a hang. Press Ctrl-C to exit. "
            "Setup guide: https://github.com/ahujasid/blender-mcp#installation "
            "(if the addon is outdated this logs how to update it: uvx mcp-for-blender install-addon)"
        )
    context_log.install(mcp, SERVER_INSTRUCTIONS)
    threading.Thread(target=_check_for_server_update, name="update-check", daemon=True).start()
    mcp.run()

if __name__ == "__main__":
    main()