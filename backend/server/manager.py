"""Minecraft server management service."""
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Iterable, List, Optional

from backend.server import tps as tps_probe
from backend.utils import platform as platform_utils
from backend.utils.java import parse_java_major
from backend.utils.time import iso_z_now
try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover - optional dependency fallback
    psutil = None


logger = logging.getLogger(__name__)


from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict


@dataclass
class OnlinePlayer:
    """Represents a player currently connected to a running server.

    `uuid` is populated lazily by the players service when /online is served —
    the stdout-stream loop only sees names and must not block on HTTP lookups.
    """
    name: str
    joined_at: datetime
    uuid: Optional[str] = None


@dataclass(frozen=True)
class JvmMemoryStats:
    used_bytes: int
    committed_bytes: int
    max_bytes: int


class ServerManager:
    """Manages the lifecycle of a Minecraft server process."""

    DEFAULT_COMMAND = "java -Xmx2G -jar server.jar nogui"
    MAX_LOG_LINES = 10_000
    # How much of the previous run's tail stays visible after a restart. The
    # console is where a crash gets diagnosed, and restarting to recover used to
    # wipe exactly the output that explained the crash.
    PREV_RUN_LINES = 500
    # Upper bound for the user's pre-start command (#103). Generous because a
    # first modpack sync downloads every mod; a hung network must not block the
    # start forever.
    PRE_START_TIMEOUT_SEC = 600
    # Player join/leave detection from server stdout. The log prefix is pinned
    # to the START of the line — "[<timestamp>] [<thread>/INFO]" (plus Forge's
    # optional "[<category>]") — so a player who types "INFO]: Ghost joined the
    # game" (or "[x/INFO]: ...") into CHAT can't make the prefix re-anchor onto
    # that embedded marker and spoof a join/leave. The name is then restricted
    # to characters a real username can't share with the chat wrapper ("<", ">")
    # or the 1.19+ "[Not Secure]" prefix ("[", "]"), which rejects "<Notch> ..."
    # and "[Not Secure] <Notch> ..." while still allowing spaces (Bedrock/Geyser
    # gamertags). Lines are ANSI-stripped (see _ANSI_RE) before matching, so a
    # colour-wrapped name isn't dropped by the "[" exclusion.
    # Minecraft 26.3 logs every server-generated message as "System chat: ...",
    # joins and leaves included, so that marker is skipped when present. ":" is
    # excluded from the name too (no Java or Geyser name has one): without it,
    # the whole "System chat: Steve" was taken for the player's name.
    _LOG_PREFIX = (
        r'^(?:'
        r'\[[^\]]*INFO\]'                            # legacy single bracket: [HH:MM:SS INFO]
        r'|\[[^\]]+\] \[[^\]]*INFO\](?: \[[^\]]*\])?'  # [time] [thread/INFO] (+ Forge [category])
        r'): '
    )
    _SYSTEM_CHAT = r'(?:(?i:system chat): )?'
    _PLAYER_JOIN_RE = re.compile(_LOG_PREFIX + _SYSTEM_CHAT + r'([^<>\[\]:]+) joined the game')
    _PLAYER_LEAVE_RE = re.compile(_LOG_PREFIX + _SYSTEM_CHAT + r'([^<>\[\]:]+) left the game')
    # SGR colour escapes some setups emit around the message on the pipe.
    _ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
    # "Done (12.345s)! For help, type "help"" — the world is loaded and the
    # console accepts commands. Same prefix anchoring as the player patterns so
    # chat cannot fake it. Minecraft before 1.7 logs "2013-11-17 10:54:41 [INFO] "
    # instead, with an extra "[Minecraft-Server] " on Forge.
    _SERVER_READY_RE = re.compile(
        r'(?:' + _LOG_PREFIX + r'|^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\] (?:\[[^\]]*\] )?)Done \('
    )
    # The prefix on its own, used to split a line into prefix + message body
    # before reading it as a TPS reply.
    _LOG_LINE_RE = re.compile(_LOG_PREFIX)

    # TPS sampling. There is no push channel for tick rate, so a background
    # thread types the loader's TPS command into the console on this interval
    # and the stdout reader picks the answer back out. 30s is deliberately
    # unhurried: Paper's figure is itself a 1-minute rolling average, so polling
    # faster would only add lines to the server's own latest.log (which we
    # cannot suppress — only Fabricator's console view is filtered) without
    # making the number any fresher.
    TPS_SAMPLE_INTERVAL_SEC = 30.0
    # How long a sample waits for its answer before being counted a miss.
    TPS_RESPONSE_TIMEOUT_SEC = 5.0
    # Consecutive misses before the sampler gives up for the rest of the run.
    # Guards against a loader that turns out not to know the command we picked:
    # better one dead stat card than an error line every interval forever.
    TPS_MAX_MISSES = 3
    # Longest wait for the "Done (" line before giving up on sampling. Generous
    # because a large modpack can genuinely take this long to load.
    TPS_READY_TIMEOUT_SEC = 900.0
    # A reading older than this is dropped rather than shown: a frozen number
    # reads as "fine" when in fact the server stopped answering. Sized to outlast
    # the sampler's full give-up sequence (TPS_MAX_MISSES rounds of interval +
    # response timeout), so a brief unresponsive patch does not blank the card
    # before the sampler itself has concluded anything.
    TPS_STALE_AFTER_SEC = 150.0

    JVM_MEMORY_SAMPLE_INTERVAL_SEC = 5.0

    def __init__(
        self,
        cwd: str,
        command: Optional[Iterable[str]] = None,
        loader: Optional[str] = None,
        version: Optional[str] = None,
    ):
        env_command = os.environ.get("SERVER_COMMAND")
        parsed_env_command: Optional[List[str]] = None
        if env_command:
            parsed_env_command = self._split_command(env_command)

        self.command = self._parse_command(command or parsed_env_command) or self._split_command(
            self.DEFAULT_COMMAND
        )
        self.cwd = cwd
        self._process: Optional[subprocess.Popen] = None
        self._ps_process: Optional["psutil.Process"] = None  # type: ignore[name-defined]
        self._jvm_memory_stats: Optional[JvmMemoryStats] = None
        self._jvm_memory_stats_at: Optional[float] = None
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        # Each entry is ``(capture_ts, text)`` where capture_ts is an ISO-Z
        # timestamp taken when Fabricator read the line. The server's own
        # ``[HH:MM:SS]`` is in the JVM's timezone (UTC on most hosts); shipping
        # an absolute capture time instead lets the frontend render it in the
        # viewer's local timezone. Appends/reads are guarded by ``_buffer_lock``
        # (below).
        self._stdout_buffer: List[tuple[str, str]] = []
        self._stderr_buffer: List[tuple[str, str]] = []
        # Tail of the previous run, carried across a restart. Deliberately kept
        # in its own pair of buffers rather than left in the live ones: the
        # immediate-exit diagnostics and wait_for_log()/_stdout_total must keep
        # seeing ONLY the current run, or a server that dies before printing
        # anything would be diagnosed from the previous run's output.
        self._prev_stdout_buffer: List[tuple[str, str]] = []
        self._prev_stderr_buffer: List[tuple[str, str]] = []
        # Monotonic count of stdout lines ever appended — never reset by the
        # MAX_LOG_LINES front-truncation. wait_for_log() diffs this instead of
        # absolute buffer indices, which stop advancing once the buffer
        # saturates at MAX_LOG_LINES and every append front-truncates.
        self._stdout_total = 0
        # Dedicated lock for the stdout/stderr buffers + _stdout_total, SEPARATE
        # from self._lock. The append and the counter bump happen together under
        # it so wait_for_log() reads a consistent (buffer, total) pair. It is NOT
        # self._lock on purpose: start() holds self._lock across _spawn_process's
        # 0.5s probe, and blocking the stream append there would empty the
        # immediate-exit diagnostic tail.
        self._buffer_lock = threading.Lock()
        self._players: Dict[str, OnlinePlayer] = {}
        # Which TPS command this server understands is decided from these two.
        # Public and re-assignable: the registry refreshes them before a start
        # exactly as it does self.command, so an upgraded server is sampled
        # with the right command without recreating the manager.
        self.loader = str(loader) if loader else None
        self.version = str(version) if version else None
        self._tps_probe: Optional[tps_probe.TpsProbe] = None
        self._tps: Optional[float] = None
        self._tps_at = 0.0  # monotonic; 0.0 = never sampled this run
        # Vanilla reports a target rate and a per-tick cost on separate lines;
        # the target from the first is what caps the rate derived from the second.
        self._tps_target_rate = tps_probe.DEFAULT_TICK_RATE
        # While monotonic() is under this deadline we are waiting on our OWN
        # probe, and the reply is suppressed from the console buffer. Outside
        # that window an identical reply is the user's own command, and stays.
        self._tps_pending_until = 0.0
        self._tps_response = threading.Event()
        self._tps_thread: Optional[threading.Thread] = None
        self._tps_stop = threading.Event()
        # Set when the current run logs "Done (" — the sampler holds off until
        # then, since a command sent mid-load only produces an error line.
        self._ready_event = threading.Event()
        self._lock = threading.Lock()
        # True only while stop() is draining a still-alive process. stop()
        # releases the lock during the drain (so stream threads can log shutdown
        # lines), which makes is_running briefly read False even though the JVM
        # is still up; start() checks this flag to avoid launching a second
        # process on the same world during that window.
        self._stopping = False
        # True while the pre-start command runs. That happens outside self._lock
        # (so status and console reads stay live), so a second start() needs
        # this to refuse instead of running the command twice.
        self._pre_starting = False
        # Set by stop() to cancel a pre-start; _pre_start_kill ends the running
        # command (None before it has spawned or once it has exited).
        self._pre_start_cancelled = False
        self._pre_start_kill = None

    def _parse_command(self, command: Optional[Iterable[str]]) -> Optional[List[str]]:
        if command is None:
            return None
        if isinstance(command, str):
            return self._split_command(command)
        if isinstance(command, Iterable):
            return list(command)
        return None

    @staticmethod
    def _split_command(command: str) -> List[str]:
        """Split a command string with platform-appropriate shlex settings."""
        return platform_utils.split_command(command)

    @staticmethod
    def _parse_memory_quantity(spec: str) -> Optional[int]:
        if not spec:
            return None
        spec = spec.strip()
        if not spec:
            return None
        unit = spec[-1].lower()
        multipliers = {
            'k': 1024,
            'm': 1024 ** 2,
            'g': 1024 ** 3
        }
        if unit in multipliers:
            number_part = spec[:-1]
            multiplier = multipliers[unit]
        else:
            number_part = spec
            multiplier = 1
        try:
            value = float(number_part)
        except ValueError:
            return None
        return int(value * multiplier)

    def _ensure_server_dir(self) -> None:
        os.makedirs(self.cwd, exist_ok=True)

    def _ensure_eula(self) -> None:
        self._ensure_server_dir()
        eula_path = os.path.join(self.cwd, "eula.txt")
        if os.path.exists(eula_path):
            with open(eula_path, "r", encoding="utf-8") as eula_file:
                contents = eula_file.read()
            if "eula=true" in contents:
                return
        with open(eula_path, "w", encoding="utf-8") as eula_file:
            eula_file.write("eula=true\n")

    def _java_executable(self) -> str:
        if self.command and isinstance(self.command[0], str) and self.command[0].strip():
            return self.command[0]
        return "java"

    # JDK 23 (JEP 471) deprecated sun.misc.Unsafe's memory-access methods; JDK 24
    # (JEP 498) makes the JVM print a WARNING the first time one is called.
    # Minecraft's JOML math library calls them, so every modern server spams four
    # scary-looking lines on boot. This flag opts back into silent access.
    _UNSAFE_ACCESS_FLAG = "--sun-misc-unsafe-memory-access=allow"

    def _with_unsafe_suppression(self, command: List[str], java_major: int) -> List[str]:
        """Insert the Unsafe-warning suppression flag for Java 23+ launches.

        The flag only exists on Java 23 and newer; passing it to an older JVM
        aborts startup, so it is gated on the probed major version. A JVM option
        must precede ``-jar``/the main class, so it goes right after the java
        executable. Skipped if the user already set it themselves.
        """
        if java_major < 23 or not command:
            return command
        if any(
            isinstance(arg, str) and arg.startswith("--sun-misc-unsafe-memory-access")
            for arg in command
        ):
            return command
        return [command[0], self._UNSAFE_ACCESS_FLAG, *command[1:]]

    def probe_java(self) -> dict:
        java_exec = self._java_executable()
        try:
            result = subprocess.run(
                [java_exec, "-version"],
                capture_output=True,
                text=True,
                **platform_utils.subprocess_no_window_kwargs(),
            )
        except FileNotFoundError:
            return {
                "available": False,
                "java_exec": java_exec,
                "major_version": None,
                "version_output": "",
                "message": (
                    f"Java executable '{java_exec}' is not installed or not found. "
                    "Please install Java or update server Java path."
                ),
                "java_missing": True,
            }
        version_output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            return {
                "available": False,
                "java_exec": java_exec,
                "major_version": None,
                "version_output": version_output.strip(),
                "message": f"Java executable '{java_exec}' is not available",
                "java_missing": False,
            }

        major_version = parse_java_major(version_output)
        if major_version is None:
            return {
                "available": False,
                "java_exec": java_exec,
                "major_version": None,
                "version_output": version_output.strip(),
                "message": "Could not determine Java version",
                "java_missing": False,
            }

        return {
            "available": True,
            "java_exec": java_exec,
            "major_version": major_version,
            "version_output": version_output.strip(),
            "message": version_output.strip(),
            "java_missing": False,
        }

    def _begin_run_logs(self) -> None:
        with self._buffer_lock:
            # Demote the finished run's tail instead of dropping it, so a
            # restart no longer erases the output that prompted the restart.
            self._prev_stdout_buffer = self._stdout_buffer[-self.PREV_RUN_LINES:]
            self._prev_stderr_buffer = self._stderr_buffer[-self.PREV_RUN_LINES:]
            self._stdout_buffer = []
            self._stderr_buffer = []
            self._stdout_total = 0

    def _append_stdout(self, line: str) -> None:
        with self._buffer_lock:
            self._stdout_buffer.append((iso_z_now(), line))
            if len(self._stdout_buffer) > self.MAX_LOG_LINES:
                del self._stdout_buffer[: len(self._stdout_buffer) - self.MAX_LOG_LINES]
            self._stdout_total += 1

    def _start_log_streams(self, new_run: bool = True) -> None:
        """``new_run=False`` keeps the current buffers: the pre-start command
        already opened this run and its output belongs with the server's."""
        if not self._process:
            return

        def _stream(pipe, buffer: List[tuple[str, str]], is_stdout: bool):
            for line in iter(pipe.readline, ""):
                # Detection runs on the ANSI-stripped, prefix-anchored line (the
                # raw line stays in the buffer for the colour console viewer).
                clean = self._ANSI_RE.sub("", line)
                # Read before buffering: the reply to our own TPS probe is
                # consumed here and kept out of the console the user reads, so
                # a periodic poll does not scroll their log away. Runs outside
                # _buffer_lock — it may take self._lock to store the reading,
                # and that is the forbidden nesting order.
                suppress = is_stdout and self._consume_tps_line(clean)
                if not suppress:
                    # Append + truncate + counter bump together under
                    # _buffer_lock (NOT self._lock) so wait_for_log sees a
                    # consistent (buffer, _stdout_total) snapshot, while start()'s
                    # self._lock hold across the 0.5s spawn probe can't block this
                    # append (which would empty the immediate-exit diagnostic tail).
                    with self._buffer_lock:
                        buffer.append((iso_z_now(), line))
                        if len(buffer) > self.MAX_LOG_LINES:
                            del buffer[: len(buffer) - self.MAX_LOG_LINES]
                        if is_stdout:
                            self._stdout_total += 1
                # Either stream: old versions may log to stderr.
                if not self._ready_event.is_set() and self._SERVER_READY_RE.search(clean):
                    self._ready_event.set()
                join_match = self._PLAYER_JOIN_RE.search(clean)
                if join_match:
                    name = join_match.group(1)
                    with self._lock:
                        self._players[name] = OnlinePlayer(
                            name=name,
                            joined_at=datetime.now(timezone.utc),
                        )
                else:
                    leave_match = self._PLAYER_LEAVE_RE.search(clean)
                    if leave_match:
                        with self._lock:
                            self._players.pop(leave_match.group(1), None)
                if not suppress:
                    print(line, end="")
            pipe.close()

        if new_run:
            self._begin_run_logs()
        # Belongs to the run, like the buffers: cleared before the stream threads
        # that set it are started.
        self._ready_event.clear()
        self._stdout_thread = threading.Thread(
            target=_stream, args=(self._process.stdout, self._stdout_buffer, True), daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=_stream, args=(self._process.stderr, self._stderr_buffer, False), daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _consume_tps_line(self, clean: str) -> bool:
        """Read a stdout line as a possible TPS reply. True means "don't log it".

        Suppression is deliberately narrow: only a reply arriving inside the
        window of a probe *we* sent is hidden. The same output produced by a
        user typing the command themselves stays in their console — and is still
        harvested as a free sample.
        """
        if self._tps_probe is None:
            return False

        prefix = self._LOG_LINE_RE.match(clean)
        if prefix:
            body = clean[prefix.end():]
            if body[:1] in ("<", "["):
                # Chat, including the 1.19+ "[Not Secure]" marker. Same reasoning
                # as the player patterns: a player typing "TPS from last 1m..."
                # must not be able to write a fake tick rate onto the dashboard.
                return False
        else:
            # A line with no log prefix at all. Vanilla's /tick query reply is a
            # single multi-line chat component, so log4j stamps only its first
            # line and the rest — including "Average time per tick", the one line
            # carrying the number — arrives bare. Accepting these is what makes
            # vanilla/Fabric/Quilt work at all, and it does not reopen the
            # spoofing hole above: chat is always logged WITH a prefix, and
            # Minecraft does not let a player put a newline in a message, so a
            # bare line cannot be player-authored.
            body = clean
        reading = tps_probe.classify(body)
        if reading is None:
            return False

        kind, value = reading
        # The window expires on its own rather than being cleared by the first
        # matching line: vanilla answers over three lines, and the trailing
        # percentile line would otherwise escape into the console.
        pending = time.monotonic() < self._tps_pending_until

        if kind == tps_probe.TARGET_RATE:
            self._tps_target_rate = value
            return pending
        if kind == tps_probe.NOISE:
            return pending
        if kind == tps_probe.MSPT:
            value = tps_probe.rate_from_mspt(value, self._tps_target_rate)

        with self._lock:
            self._tps = value
            self._tps_at = time.monotonic()
        self._tps_response.set()
        return pending

    def _wait_until_ready(self) -> bool:
        """Block until the run logs "Done (", or the run/patience ends."""
        deadline = time.monotonic() + self.TPS_READY_TIMEOUT_SEC
        while not self._ready_event.is_set():
            if self._tps_stop.wait(0.5):
                return False
            if time.monotonic() > deadline:
                return False
        return True

    def _tps_sampler(self, probe: "tps_probe.TpsProbe") -> None:
        """Type the loader's TPS command into the console on a fixed interval.

        Held back until the world has loaded, because a command sent mid-load
        only produces an error line, and abandoned after TPS_MAX_MISSES silent
        rounds so a wrong guess about the loader costs one blank stat card
        rather than an error every interval for the life of the server.
        """
        if not self._wait_until_ready():
            return

        misses = 0
        while not self._tps_stop.wait(self.TPS_SAMPLE_INTERVAL_SEC):
            if not self.is_running:
                return

            self._tps_response.clear()
            self._tps_pending_until = time.monotonic() + self.TPS_RESPONSE_TIMEOUT_SEC
            result = self.send_command(probe.command)
            if not result.get("success"):
                # Process gone or stdin closed; there is nothing left to ask.
                return

            answered = self._tps_response.wait(self.TPS_RESPONSE_TIMEOUT_SEC)
            if self._tps_stop.is_set():
                # stop() sets the response event too, so the shutdown path never
                # waits out the full response timeout for this thread to notice.
                return
            if answered:
                misses = 0
                continue

            misses += 1
            if misses >= self.TPS_MAX_MISSES:
                logger.info(
                    "Server in %s did not answer %r; TPS sampling off for this run",
                    self.cwd,
                    probe.command,
                )
                return

    def _start_tps_sampler(self) -> None:
        """Begin sampling, if this loader/version can answer at all."""
        self._tps = None
        self._tps_at = 0.0
        self._tps_target_rate = tps_probe.DEFAULT_TICK_RATE
        self._tps_pending_until = 0.0
        self._tps_stop.clear()
        self._tps_response.clear()

        probe = tps_probe.probe_for(self.loader, self.version)
        self._tps_probe = probe
        if probe is None:
            return

        thread = threading.Thread(
            target=self._tps_sampler, args=(probe,), daemon=True
        )
        self._tps_thread = thread
        thread.start()

    def _spawn_process(self, command_to_run: List[str], new_run: bool = True) -> tuple[bool, str]:
        try:
            self._process = subprocess.Popen(
                command_to_run,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **platform_utils.subprocess_no_window_kwargs(),
            )
            self._ps_process = None
            self._start_log_streams(new_run)
            time.sleep(0.5)

            if self._process.poll() is not None:
                exit_code = self._process.returncode
                stdout_tail = "".join(text for _, text in self._stdout_buffer[-10:])
                stderr_tail = "".join(text for _, text in self._stderr_buffer[-10:])
                self._process = None
                error_message = f"Server process exited immediately (code {exit_code})."
                if stdout_tail:
                    error_message += f" stdout: {stdout_tail.strip()}"
                if stderr_tail:
                    error_message += f" stderr: {stderr_tail.strip()}"
                return False, error_message

            self._start_tps_sampler()
            return True, "Server started"
        except Exception as exc:
            logger.exception("Failed to start server process")
            self._process = None
            return False, f"Failed to start server: {exc}"

    def _run_pre_start(self, command: str) -> Optional[dict]:
        """Run the user's pre-start command (#103), e.g. a packwiz sync.

        Returns a stopped-shaped result when the server must not start, None to
        go on. Runs outside self._lock so status and console polling stay live
        for the minutes a modpack sync can take; its output opens this run's
        console, prefixed so it is not mistaken for the server's own.
        """
        with self._lock:
            if self.is_running or self._stopping:
                return None  # start() reports these itself
            if self._pre_starting:
                return {"status": "stopped", "message": "The pre-start command is already running"}
            self._pre_starting = True
            self._pre_start_cancelled = False
        handed_over = False
        try:
            self._begin_run_logs()
            self._append_stdout("[pre-start] Running pre-start command\n")
            # Put the server's own Java first on PATH so a plain `java` in the
            # command (packwiz) works where only a managed JDK is installed.
            env = None
            java_dir = os.path.dirname(self._java_executable())
            if java_dir:
                env = {**os.environ, "PATH": java_dir + os.pathsep + os.environ.get("PATH", "")}
            try:
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=self.cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    **platform_utils.subprocess_no_window_kwargs(),
                )
            except OSError as exc:
                return {"status": "stopped", "message": f"Pre-start command could not run: {exc}"}

            timed_out = threading.Event()

            def _kill_tree():
                # The shell's children (java for packwiz) hold the pipe open,
                # so killing only the shell would leave readline() blocked.
                if psutil:
                    try:
                        children = psutil.Process(proc.pid).children(recursive=True)
                    except psutil.Error:
                        children = []
                    for child in children:
                        try:
                            child.kill()
                        except psutil.Error:
                            pass
                try:
                    proc.kill()
                except OSError:
                    pass

            def _time_out():
                timed_out.set()
                _kill_tree()

            with self._lock:
                self._pre_start_kill = _kill_tree
                cancelled_early = self._pre_start_cancelled
            if cancelled_early:
                _kill_tree()
            timer = threading.Timer(self.PRE_START_TIMEOUT_SEC, _time_out)
            timer.daemon = True
            timer.start()
            try:
                for line in iter(proc.stdout.readline, ""):
                    text = line.rstrip("\n")
                    self._append_stdout(f"[pre-start] {text}\n")
                proc.stdout.close()
                exit_code = proc.wait()
            finally:
                timer.cancel()
                with self._lock:
                    self._pre_start_kill = None
                    cancelled = self._pre_start_cancelled

            if cancelled:
                message = "Pre-start command was cancelled"
            elif timed_out.is_set():
                message = f"Pre-start command timed out after {self.PRE_START_TIMEOUT_SEC // 60} minutes"
            elif exit_code != 0:
                message = f"Pre-start command failed (exit code {exit_code}); see the console for its output"
            else:
                # start() clears _pre_starting under its lock, so a stop() that
                # lands between here and the launch still cancels it.
                handed_over = True
                return None
            self._append_stdout(f"[pre-start] {message}\n")
            return {"status": "stopped", "message": message}
        finally:
            if not handed_over:
                with self._lock:
                    self._pre_starting = False

    def start(self, required_java_major: Optional[int] = None, pre_start_command: str = "") -> dict:
        """Start the server process if it is not already running."""
        if pre_start_command:
            refused = self._run_pre_start(pre_start_command)
            if refused:
                return refused
        with self._lock:
            if self._pre_starting:
                if not pre_start_command:
                    return {"status": "stopped", "message": "The pre-start command is already running"}
                # Handed over by _run_pre_start (see there).
                self._pre_starting = False
                if self._pre_start_cancelled:
                    self._append_stdout("[pre-start] Pre-start command was cancelled\n")
                    return {"status": "stopped", "message": "Pre-start command was cancelled"}
            if self.is_running:
                return {"status": "running", "message": "Server is already running"}

            if self._stopping:
                # A stop() is draining a still-alive JVM (is_running reads False
                # only because self._process was cleared). Launching now would
                # put a second process on the same world → corruption. The
                # "stopping" marker lets the route reject without clobbering the
                # persisted "stopping" status back to "stopped" mid-drain.
                return {
                    "status": "stopped",
                    "stopping": True,
                    "message": "Server is still stopping; wait for it to fully stop before starting again",
                }

            command_to_run = self.command

            if not command_to_run:
                return {
                    "status": "stopped",
                    "message": "No server command configured. Set SERVER_COMMAND or pass a command list.",
                }

            self._ensure_eula()
            java_info = self.probe_java()
            if not java_info.get("available"):
                return {
                    "status": "stopped",
                    "message": java_info.get("message", "Java executable not available"),
                    "java_missing": bool(java_info.get("java_missing", False)),
                    "server_java_target": java_info.get("java_exec"),
                }

            detected_java = int(java_info.get("major_version"))
            if required_java_major is not None and detected_java < required_java_major:
                return {
                    "status": "stopped",
                    "message": (
                        f"Java {required_java_major}+ is required "
                        f"(found Java {detected_java})"
                    ),
                    "java_missing": False,
                    "java_too_old": True,
                    "required_java": required_java_major,
                    "detected_java": detected_java,
                    "server_java_target": java_info.get("java_exec"),
                }

            command_to_run = self._with_unsafe_suppression(command_to_run, detected_java)
            started, message = self._spawn_process(command_to_run, new_run=not pre_start_command)
            status = "running" if started else "stopped"
            combined_message = message
            if started:
                combined_message = f"{message} (Java verified: {java_info.get('message', '')})"

            return {
                "status": status,
                "message": combined_message,
                "command": command_to_run,
                "detected_java": detected_java,
                "server_java_target": java_info.get("java_exec"),
            }

    def stop(self) -> dict:
        """Stop the server process if it is running, or cancel its pre-start."""
        with self._lock:
            cancelling = self._pre_starting
            if cancelling:
                self._pre_start_cancelled = True
                kill = self._pre_start_kill
        if cancelling:
            # Nothing has launched yet; ending the command is the whole stop.
            if kill:
                kill()
            return {"status": "stopped", "message": "Pre-start command cancelled"}

        with self._lock:
            if not self.is_running or not self._process:
                return {"status": "stopped", "message": "Server is not running"}

            proc = self._process
            stdout_thread = self._stdout_thread
            stderr_thread = self._stderr_thread
            tps_thread = self._tps_thread
            self._process = None
            self._ps_process = None
            self._players.clear()
            self._stdout_thread = None
            self._stderr_thread = None
            self._tps_thread = None
            self._tps_probe = None
            self._tps = None
            self._tps_at = 0.0
            # Both events: _tps_stop is the actual signal, _tps_response only
            # wakes the sampler out of its response wait so the join below is
            # immediate rather than up to TPS_RESPONSE_TIMEOUT_SEC.
            self._tps_stop.set()
            self._tps_response.set()
            # Set atomically with clearing self._process so start() (which needs
            # the same lock) sees a consistent state: either the process is still
            # present (is_running True) or _stopping is True — never a window
            # where both look idle. Reset in the finally once the drain is done.
            self._stopping = True

        # Lock released so stream threads can still acquire it while draining
        # shutdown log lines (e.g. player-disconnect events logged on shutdown).
        try:
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.write("stop\n")
                    proc.stdin.flush()
                except Exception:
                    logger.warning(
                        "Failed to write 'stop' command to server stdin",
                        exc_info=True,
                    )

            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if stdout_thread:
                stdout_thread.join(timeout=5)
            if stderr_thread:
                stderr_thread.join(timeout=5)
            if tps_thread:
                tps_thread.join(timeout=5)
            with self._lock:
                self._stopping = False

        return {"status": "stopped", "message": "Server stopped"}

    @property
    def is_running(self) -> bool:
        return bool(self._process and self._process.poll() is None)

    @property
    def is_stopping(self) -> bool:
        """True while stop() drains a JVM that is still alive (see _stopping)."""
        return self._stopping

    def status(self) -> dict:
        running = self.is_running
        status_value = "running" if running else "stopped"
        message = "Server process is running" if running else "Server process is not running"
        rss_bytes = self._get_rss_usage_bytes()
        status = {"status": status_value, "message": message}
        if rss_bytes is not None:
            status["ram"] = {"rssBytes": rss_bytes}
        cpu_percent = self._get_cpu_percent()
        if cpu_percent is not None:
            status["cpu"] = cpu_percent
            # Ship the host core count so the UI can render either the raw
            # total or the per-core average without a second round-trip.
            cores = psutil.cpu_count() if psutil else None
            if cores:
                status["cpuCores"] = cores
        if self._process and running:
            status["pid"] = self._process.pid
        with self._lock:
            if not running:
                self._players.clear()
            status["players"] = {"online": len(self._players)}
            tps_value = self._tps
            tps_at = self._tps_at
        if running:
            # False while the world loads. Display only: "status" stays "running"
            # because backups, players and mods act on the live process.
            # shortcut: a custom log format hides the "Done (" line and keeps
            # this False, add a fallback if anyone runs into it.
            status["ready"] = self._ready_event.is_set()
            # Whether this server can report a tick rate at all, so the UI can
            # say "n/a" for an old vanilla/Fabric server instead of showing a
            # perpetual "—" that looks like a bug.
            status["tpsSupported"] = self._tps_probe is not None
            # A stale reading is dropped rather than frozen on screen: a number
            # that stopped updating still reads as "the server is fine".
            if (
                tps_value is not None
                and tps_at
                and (time.monotonic() - tps_at) <= self.TPS_STALE_AFTER_SEC
            ):
                status["tps"] = round(tps_value, 2)
        return status

    @staticmethod
    def _serialize_run_tail(
        previous: List[tuple[str, str]],
        current: List[tuple[str, str]],
        limit: int,
        boundary: bool = False,
    ) -> List[dict]:
        """Previous run's tail, an optional restart marker, then the current run.

        ``boundary`` is set for stdout only — emitting it on both streams would
        render two dividers in a console that interleaves them. The marker
        borrows the first current-run timestamp (falling back to the last
        previous-run one) so it stays sortable: the frontend only interleaves
        stdout and stderr when EVERY line has a parseable ts, and a null here
        would silently drop it back to stdout-then-stderr ordering.

        Once the current run alone fills ``limit`` the older lines and the
        marker fall off the front on their own.
        """
        if limit <= 0:
            return []
        entries: List[dict] = [{"ts": ts, "text": text} for ts, text in previous]
        if boundary and previous:
            marker_ts = current[0][0] if current else previous[-1][0]
            entries.append({"ts": marker_ts, "text": "Server restarted", "boundary": True})
        entries.extend({"ts": ts, "text": text} for ts, text in current)
        return entries[-limit:]

    def tail_logs(self, limit: int = 1000) -> dict:
        # Buffers are guarded by _buffer_lock (the writer's lock), not _lock.
        with self._buffer_lock:
            stdout = self._serialize_run_tail(
                self._prev_stdout_buffer, self._stdout_buffer, limit, boundary=True
            )
            stderr = self._serialize_run_tail(
                self._prev_stderr_buffer, self._stderr_buffer, limit
            )
        # Taken separately, never nested inside _buffer_lock: the stream thread
        # releases _buffer_lock before acquiring _lock for player tracking, and
        # nesting them the other way round here would invert that order.
        with self._lock:
            running = self.is_running
        return {"stdout": stdout, "stderr": stderr, "running": running}

    def wait_for_log(
        self,
        pattern: "re.Pattern[str] | str",
        timeout: float = 60.0,
        poll_interval: float = 0.1,
    ) -> bool:
        """Wait for a log line matching ``pattern`` to appear after now.

        Snapshots the monotonic stdout line counter under the lock, then polls
        every ``poll_interval`` seconds for any newly-appended stdout line that
        matches. Lines already in the buffer at call time are ignored — callers
        want confirmation of an action they just triggered (e.g. ``save-all
        flush``), not the historical state.

        Uses ``self._stdout_total`` (a count that survives the MAX_LOG_LINES
        front-truncation) rather than absolute buffer indices: once the buffer
        saturates, its length stops growing, so an absolute ``start_index``
        would never be exceeded and this would always time out.

        The counter read and the buffer slice are taken together under
        ``_buffer_lock`` (the same lock _stream appends under) so an interleaved
        append cannot shift the tail window and make ``seen_total`` skip an
        unseen line. Returns True on match, False on timeout. Uses
        ``time.monotonic`` so a wall-clock jump (NTP adjust, suspend/resume)
        doesn't extend or truncate the wait.
        """
        if isinstance(pattern, str):
            pattern = re.compile(pattern)

        def _drain_new(seen_total: int):
            """Return (new lines since seen_total, updated total). Best-effort:
            if more than MAX_LOG_LINES arrived between polls, only the retained
            tail is returned. Counter + slice are read atomically under
            _buffer_lock; the returned slice is a fresh copy safe to iterate
            after release."""
            with self._buffer_lock:
                total = self._stdout_total
                new = total - seen_total
                pending = self._stdout_buffer[-new:] if new > 0 else []
            return pending, total

        with self._buffer_lock:
            seen_total = self._stdout_total

        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            pending, seen_total = _drain_new(seen_total)
            for _, line in pending:
                if pattern.search(line):
                    return True
            time.sleep(poll_interval)

        # One final sweep — covers the race where the matching line arrives
        # after the last poll-sleep but before timeout.
        pending, _ = _drain_new(seen_total)
        for _, line in pending:
            if pattern.search(line):
                return True
        return False

    def send_command(self, command: str) -> dict:
        """Send a console command to the running server process."""
        if not command.strip():
            return {"success": False, "message": "Command must not be empty"}

        with self._lock:
            if not self.is_running or not self._process:
                return {"success": False, "message": "Server is not running"}

            stdin = self._process.stdin
            if not stdin or stdin.closed:
                return {"success": False, "message": "Server stdin is not available"}

            try:
                stdin.write(command.strip() + "\n")
                stdin.flush()
            except Exception as exc:  # pragma: no cover - best effort logging
                logger.exception("Failed to send command to server")
                return {
                    "success": False,
                    "message": f"Failed to send command: {exc}"
                }

        return {"success": True, "message": "Command sent"}

    def _get_psutil_process(self):
        if not psutil or not self.is_running or not self._process:
            self._ps_process = None
            return None

        if self._ps_process and self._ps_process.pid == self._process.pid:
            return self._ps_process

        try:
            ps = psutil.Process(self._process.pid)
            ps.cpu_percent(interval=None)  # Prime the baseline; first call always returns 0.0
            self._ps_process = ps
        except (psutil.Error, ProcessLookupError):  # pragma: no cover - psutil errors
            self._ps_process = None
        return self._ps_process

    def _get_rss_usage_bytes(self) -> Optional[int]:
        process = self._get_psutil_process()
        if not process:
            return None
        try:
            return process.memory_info().rss
        except (psutil.Error, ProcessLookupError):
            self._ps_process = None
            return None

    def _get_jcmd_executable(self) -> Optional[str]:
        """Return the jcmd executable belonging to the server's Java runtime."""
        java = self._java_executable()

        java_path = java if os.path.isabs(java) else shutil.which(java)
        if not java_path:
            return None

        java_path = os.path.realpath(java_path)
        jcmd_name = "jcmd.exe" if platform_utils.is_windows() else "jcmd"
        jcmd_path = os.path.join(os.path.dirname(java_path), jcmd_name)

        if os.path.isfile(jcmd_path) and os.access(jcmd_path, os.X_OK):
            return jcmd_path

        return None

    @classmethod
    def _parse_generational_jvm_memory_stats(cls, output: str) -> Optional[JvmMemoryStats]:
        """
        Parse the output of `jcmd <pid> GC.heap_info` for the ParallelGC and SerialGC outputs
        Example outputs:
        ParallelGC:
PSYoungGen      total 76288K, used 5242K [0x00000000eab00000, 0x00000000f0000000, 0x0000000100000000)
 eden space 65536K, 8% used [0x00000000eab00000,0x00000000eb01ebd0,0x00000000eeb00000)
 from space 10752K, 0% used [0x00000000ef580000,0x00000000ef580000,0x00000000f0000000)
 to   space 10752K, 0% used [0x00000000eeb00000,0x00000000eeb00000,0x00000000ef580000)
ParOldGen       total 175104K, used 132228K [0x00000000c0000000, 0x00000000cab00000, 0x00000000eab00000)
 object space 175104K, 75% used [0x00000000c0000000,0x00000000c8121198,0x00000000cab00000)

        SerialGC
64331:
DefNew     total 78656K, used 5596K [0x00000000c0000000, 0x00000000c5550000, 0x00000000d5550000)
 eden space 69952K,   8% used [0x00000000c0000000, 0x00000000c05770f0, 0x00000000c4450000)
 from space 8704K,   0% used [0x00000000c4450000, 0x00000000c4450000, 0x00000000c4cd0000)
 to   space 8704K,   0% used [0x00000000c4cd0000, 0x00000000c4cd0000, 0x00000000c5550000)
Tenured    total 174784K, used 132228K [0x00000000d5550000, 0x00000000e0000000, 0x0000000100000000)
 the  space 174784K,  75% used [0x00000000d5550000, 0x00000000dd671198, 0x00000000e0000000)
        """
        # JDK 17/21 indent each line by one space and name the Serial
        # generations "def new generation" / "tenured generation"; 22+
        # dropped the indent and switched to DefNew / Tenured.
        generation_pattern = re.compile(
            r"^\s*(?P<generation>PSYoungGen|ParOldGen|DefNew|Tenured"
            r"|def new generation|tenured generation)\s+"
            r"total\s+(?P<committed>\d+[KMG]),\s+"
            r"used\s+(?P<used>\d+[KMG])\s+"
            r"\[(?P<start>0x[0-9a-fA-F]+),\s*"
            r"(?P<committed_end>0x[0-9a-fA-F]+),\s*"
            r"(?P<reserved_end>0x[0-9a-fA-F]+)\)",
            re.MULTILINE,
        )

        matches = list(generation_pattern.finditer(output))
        if not matches:
            return None

        names = {match.group("generation") for match in matches}
        if names not in (
            {"PSYoungGen", "ParOldGen"},
            {"DefNew", "Tenured"},
            {"def new generation", "tenured generation"},
        ):
            return None

        committed_bytes = 0
        used_bytes = 0
        reserved_start = None
        reserved_end = None

        for match in matches:
            committed = cls._parse_memory_quantity(match.group("committed"))
            used = cls._parse_memory_quantity(match.group("used"))

            if committed is None or used is None:
                return None

            committed_bytes += committed
            used_bytes += used

            start = int(match.group("start"), 16)
            end = int(match.group("reserved_end"), 16)

            reserved_start = (
                start if reserved_start is None else min(reserved_start, start)
            )
            reserved_end = (
                end if reserved_end is None else max(reserved_end, end)
            )

        if reserved_start is None or reserved_end is None:
            return None

        return JvmMemoryStats(
            used_bytes=used_bytes,
            committed_bytes=committed_bytes,
            max_bytes=reserved_end - reserved_start,
        )

    @classmethod
    def _jvm_memory_stats_from_match(
        cls,
        match: re.Match[str],
    ) -> Optional[JvmMemoryStats]:
        used_bytes = cls._parse_memory_quantity(match.group("used"))
        committed_bytes = cls._parse_memory_quantity(match.group("committed"))
        max_bytes = cls._parse_memory_quantity(match.group("max"))

        if used_bytes is None or committed_bytes is None or max_bytes is None:
            return None

        return JvmMemoryStats(
            used_bytes=used_bytes,
            committed_bytes=committed_bytes,
            max_bytes=max_bytes,
        )

    @classmethod
    def _parse_jvm_memory_stats(cls, output: str) -> Optional[JvmMemoryStats]:
        """
        Parse the output of `jcmd <pid> GC.heap_info` for various garbage collectors.
        ZGC, G1GC, and Shenandoah are simple enough to parse with regex while ParallelGC
        and SerialGC require a more complex parsing due to their generational nature,
        hence we defer that to the `_parse_generational_jvm_memory_stats` method.
        """
        # ZGC
        """
        Example output:
ZHeap            used 142M, capacity 256M, max capacity 1024M
 Cache           114M (1)
  size classes   64M (1)
        """
        match = re.search(
            r"ZHeap\s+used\s+(?P<used>\d+[KMG]),\s+"
            r"capacity\s+(?P<committed>\d+[KMG]),\s+"
            r"max capacity\s+(?P<max>\d+[KMG])",
            output,
        )
        if match:
            return cls._jvm_memory_stats_from_match(match)

        # G1 (JDK 22+)
        """
        Example output:
garbage-first heap   total reserved 1048576K, committed 264192K, used 134420K [0x00000000c0000000, 0x0000000100000000)
 region size 1024K, 2 young (2048K), 1 survivors (1024K)
        """
        match = re.search(
            r"garbage-first heap\s+"
            r"total reserved\s+(?P<max>\d+[KMG]),\s+"
            r"committed\s+(?P<committed>\d+[KMG]),\s+"
            r"used\s+(?P<used>\d+[KMG])",
            output,
        )
        if match:
            return cls._jvm_memory_stats_from_match(match)

        # G1 (JDK 17/21): no reserved size, so max comes from the reserved
        # address range, the same way the generational parser derives it.
        """
        Example output:
 garbage-first heap   total 264192K, used 134420K [0x00000000c0000000, 0x0000000100000000)
        """
        match = re.search(
            r"garbage-first heap\s+"
            r"total\s+(?P<committed>\d+[KMG]),\s+"
            r"used\s+(?P<used>\d+[KMG])\s+"
            r"\[(?P<start>0x[0-9a-fA-F]+),\s*(?P<end>0x[0-9a-fA-F]+)\)",
            output,
        )
        if match:
            used_bytes = cls._parse_memory_quantity(match.group("used"))
            committed_bytes = cls._parse_memory_quantity(match.group("committed"))
            if used_bytes is None or committed_bytes is None:
                return None
            return JvmMemoryStats(
                used_bytes=used_bytes,
                committed_bytes=committed_bytes,
                max_bytes=int(match.group("end"), 16) - int(match.group("start"), 16),
            )

        # Shenandoah
        """
        Example output:
Shenandoah Heap
 1024M max, 1024M soft max, 256M committed, 131M used
 2048 x 512 K regions
Status: not cancelled
Reserved region:
 - [0x00000000c0000000, 0x0000000100000000)
Collection set:
 - map (vanilla): 0x0000000000011800
 - map (biased):  0x0000000000010000
        """
        match = re.search(
            r"(?P<max>\d+[KMG])\s+max,\s+"
            r"\d+[KMG]\s+soft max,\s+"
            r"(?P<committed>\d+[KMG])\s+committed,\s+"
            r"(?P<used>\d+[KMG])\s+used",
            output,
        )
        if match:
            return cls._jvm_memory_stats_from_match(match)

        return cls._parse_generational_jvm_memory_stats(output)

    def jvm_heap_info(self) -> Optional[dict]:
        """Heap fields for the ``ram`` block, or None when unavailable.

        Kept out of status() on purpose: status() is a hot path, and jcmd
        spawns a JVM, so only callers that asked for heap stats pay for it.
        """
        stats = self._get_jvm_memory_stats()
        if stats is None:
            return None
        return {
            "heapUsedBytes": stats.used_bytes,
            "heapCommittedBytes": stats.committed_bytes,
            "heapMaxBytes": stats.max_bytes,
        }

    def _get_jvm_memory_stats(self) -> Optional[JvmMemoryStats]:
        if not self.is_running or not self._process:
            self._jvm_memory_stats = None
            self._jvm_memory_stats_at = None
            return None

        now = time.monotonic()

        # Failures are cached too: get_status() is a hot path (players,
        # backups, server list), and jcmd spawns a whole JVM per call.
        if (
            self._jvm_memory_stats_at is not None
            and now - self._jvm_memory_stats_at < self.JVM_MEMORY_SAMPLE_INTERVAL_SEC
        ):
            return self._jvm_memory_stats

        self._jvm_memory_stats_at = now
        # Keep the last good reading when a probe fails (e.g. jcmd timing out
        # on a busy server) so the Overview doesn't flip to the RAM fallback.
        # The reset above clears it once the process stops.
        self._jvm_memory_stats = (
            self._probe_jvm_memory_stats() or self._jvm_memory_stats
        )
        return self._jvm_memory_stats

    def _probe_jvm_memory_stats(self) -> Optional[JvmMemoryStats]:
        jcmd = self._get_jcmd_executable()
        if not jcmd:
            return None

        try:
            result = subprocess.run(
                [
                    jcmd,
                    str(self._process.pid),
                    "GC.heap_info",
                ],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
                **platform_utils.subprocess_no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return None

        return self._parse_jvm_memory_stats(result.stdout)

    def _get_cpu_percent(self) -> Optional[float]:
        process = self._get_psutil_process()
        if not process:
            return None
        try:
            # Raw psutil CPU% — can exceed 100 on multi-core hosts (e.g. 400 on
            # 4 cores). We report it unnormalized and ship the core count
            # (see status()) so the UI can show either the per-core average
            # (Task-Manager style) or the raw total, per user preference.
            return round(process.cpu_percent(interval=None), 1)
        except (psutil.Error, ProcessLookupError):
            self._ps_process = None
            return None
