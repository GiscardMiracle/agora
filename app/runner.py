"""Build execution.

Each worker polls SQLite for the oldest queued build, clones the repository on
the host, then runs the job command inside a throwaway Docker container:
no network, capped RAM/CPU/PIDs, repo mounted at /work, job files read-only at
/tests. Output goes through a pseudo-TTY (so students' printf behave like in a
real terminal) and is appended to data/logs/<build_id>.log, which the UI polls.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from . import config, db, enki, keys, similarity, style

_HTTPS_GH = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def _ssh_url(url: str) -> str:
    """Per-user keys only work over SSH: rewrite legacy https URLs."""
    m = _HTTPS_GH.match(url)
    return f"git@github.com:{m[1]}/{m[2]}.git" if m else url

log = logging.getLogger("agora.runner")

CLONE_ATTEMPTS = 3
KEEP_BUILDS_PER_REPO = int(os.environ.get("AGORA_KEEP_BUILDS", 20))
SCORE_RE = re.compile(rb"AGORA_SCORE:\s*([^\r\n]{1,40})")
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
# Test sets print "━━ section" headers and "✘ label" lines for failed tests (see examples/).
SECTION_RE = re.compile(r"^\s*━━\s*(.+?)\s*$")
FAILED_RE = re.compile(r"^\s*[✘✗]\s+(.+?)\s*$")
MAX_FAILED_TESTS = 300

C_INFO = "\x1b[36m"
C_CMD = "\x1b[1;35m"
C_OK = "\x1b[1;32m"
C_KO = "\x1b[1;31m"
C_WARN = "\x1b[1;33m"
C_DIM = "\x1b[2m"
C_RESET = "\x1b[0m"


def container_name(build_id: int) -> str:
    return f"agora-build-{build_id}"


def log_path(build_id: int) -> Path:
    return config.LOGS_DIR / f"{build_id}.log"


def remove_logs(build_ids) -> None:
    for bid in build_ids:
        log_path(bid).unlink(missing_ok=True)


# What a privileged job's container keeps (everything else is dropped): switch uid/gid, read and write any file,
# own files, signal the processes it started under another uid.
PRIV_CAPS = ("SETUID", "SETGID", "DAC_OVERRIDE", "CHOWN", "FOWNER", "KILL")


def _rmtree(path: Path) -> None:
    if not path.exists():
        return
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():  # student code may have chmod'ed things away
        subprocess.run(["chmod", "-R", "u+rwx", str(path)], check=False)
        shutil.rmtree(path, ignore_errors=True)


def _exit_label(code: int) -> str:
    if code > 128:
        try:
            return f"{code} ({signal.Signals(code - 128).name})"
        except ValueError:
            pass
    return str(code)


class LogWriter:
    def __init__(self, path: Path, redact: list[str]):
        self.f = open(path, "wb")
        self.size = 0
        self.truncated = False
        self.redact = [r.encode() for r in redact if r]
        self._line = b""
        self.score: str | None = None
        self.failures: list[list[str]] = []
        self.style = style.Collector()
        self._section = ""
        self._tail = b""

    def saw(self, needle: bytes) -> bool:
        return needle in self._tail

    def write(self, data: bytes) -> None:
        for secret in self.redact:
            data = data.replace(secret, b"********")
        self._scan_score(data)
        self._tail = (self._tail + data)[-4096:]
        if self.truncated:
            return
        room = config.MAX_LOG_BYTES - self.size
        if len(data) > room:
            data = data[:room]
            self.truncated = True
        self.f.write(data)
        self.size += len(data)
        if self.truncated:
            self.meta(f"{C_WARN}output truncated at {config.MAX_LOG_BYTES} bytes{C_RESET}", force=True)
        self.f.flush()

    def _scan_score(self, data: bytes) -> None:
        self._line = (self._line + data)[-8192:]
        *lines, self._line = self._line.split(b"\n")
        for raw in lines:
            line = ANSI_RE.sub(b"", raw)
            if m := SCORE_RE.search(line):
                self.score = m[1].strip().decode(errors="replace")
            text = line.decode(errors="replace").rstrip("\r")
            self.style.feed(text)
            if m := SECTION_RE.match(text):
                self._section = m[1][:80]
            elif (m := FAILED_RE.match(text)) and len(self.failures) < MAX_FAILED_TESTS:
                self.failures.append([self._section, m[1][:200]])

    def meta(self, text: str, force: bool = False) -> None:
        if self.truncated and not force:
            return
        b = f"{C_INFO}[agora]{C_RESET} {text}\r\n".encode()
        self.f.write(b)
        self.size += len(b)
        self.f.flush()

    def cmd(self, text: str) -> None:
        self.meta(f"{C_CMD}$ {text}{C_RESET}")

    def close(self) -> None:
        self._scan_score(b"\n")
        self.f.close()


class Runner:
    def __init__(self) -> None:
        self._tasks: list[asyncio.Task] = []
        self._cancelled: set[int] = set()

    # ---------- lifecycle ----------

    async def start(self) -> None:
        self._recover()
        for i in range(max(1, config.WORKERS)):
            self._tasks.append(asyncio.create_task(self._loop(i)))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _recover(self) -> None:
        """A restart kills running builds: mark them, and remove leftover containers."""
        with db.tx() as c:
            c.execute(
                "UPDATE builds SET status='error', error='interrupted by server restart', finished_at=? "
                "WHERE status='running'",
                db.now(),
            )
        out = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "name=agora-build-"],
            capture_output=True, text=True, check=False,
        )
        ids = out.stdout.split()
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, check=False)
        for d in config.WORK_DIR.iterdir():
            _rmtree(d)

    # ---------- public API (called from request threads) ----------

    def cancel(self, build_id: int) -> bool:
        with db.tx() as c:
            b = db.row(c, "SELECT status FROM builds WHERE id=?", build_id)
            if not b:
                return False
            if b["status"] == "queued":
                c.execute(
                    "UPDATE builds SET status='cancelled', finished_at=? WHERE id=?",
                    db.now(), build_id,
                )
                return True
            if b["status"] != "running":
                return False
        self._cancelled.add(build_id)
        for name in (container_name(build_id), container_name(build_id) + "-style"):
            subprocess.run(["docker", "kill", name], capture_output=True, check=False)
        return True

    @staticmethod
    def _sandbox_args(name: str, b: dict, repo_dir: Path, tests_dir: Path, command: str, tty: bool,
                      privileged: bool = False) -> list[str]:
        mem = f"{b['memory_mb']}m"
        if privileged:
            # Root inside the throw-away container, but only with the capabilities a "sudo" needs.
            identity = ["--user", "0:0", *[a for cap in PRIV_CAPS for a in ("--cap-add", cap)]]
        else:
            identity = ["--user", f"{os.getuid()}:{os.getgid()}"]
        return [
            "docker", "run", "--rm", "--name", name, *(["-t"] if tty else []),
            "--network", "none",
            "--memory", mem, "--memory-swap", mem,
            "--cpus", "1", "--pids-limit", "256",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            *identity,
            "--tmpfs", "/tmp:rw,exec,nosuid,size=256m",
            "-e", "HOME=/tmp", "-e", "TERM=xterm-256color",
            "-e", "AGORA_REPO=/work", "-e", "AGORA_TESTS=/tests",
            "-v", f"{repo_dir}:/work", "-v", f"{tests_dir}:/tests:ro",
            "-w", "/work",
            b["image"], "sh", "-c", f"exec </dev/null; {command}",
        ]

    async def _reclaim(self, b: dict, work: Path) -> None:
        """A root sandbox leaves root-owned files in the clone: give them back so the host can delete them."""
        args = ["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL",
                "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
                "-v", f"{work}:/w", b["image"], "chown", "-R", f"{os.getuid()}:{os.getgid()}", "/w"]
        await asyncio.to_thread(subprocess.run, args, capture_output=True, check=False, timeout=120)

    async def _style_step(self, b: dict, out: "LogWriter", repo_dir: Path, tests_dir: Path) -> None:
        """Run the coding-style checker on the clone, whatever the repository's Makefile does, so that every
        repository gets the same three numbers. Runs before the tests, on untouched sources."""
        cmd = (b["style_command"] or "").strip() or config.STYLE_COMMAND
        if not cmd:
            return
        name = container_name(b["id"]) + "-style"
        sink = style.LineSink(out.style)
        t0 = time.monotonic()

        async def kill():
            await asyncio.to_thread(subprocess.run, ["docker", "kill", name], capture_output=True, check=False)

        args = self._sandbox_args(name, b, repo_dir, tests_dir, cmd, tty=False)
        rc, timed_out = await self._stream(args, sink, config.STYLE_TIMEOUT, on_timeout=kill)
        sink.close()
        if timed_out:
            out.style.error = f"the style check timed out after {config.STYLE_TIMEOUT}s"
        elif style.missing_checker(rc, sink.tail):
            out.style.error = "the style checker is not installed in the image"
        elif rc == 125:
            out.style.error = "docker could not start the style check"
        else:
            out.style.checked = True
        c = out.style.counts
        took = f"{time.monotonic() - t0:.1f}s"
        if out.style.error:
            out.meta(f"{C_WARN}coding style not checked: {out.style.error}{C_RESET}")
        else:
            out.meta(f"coding style: {c['major']} major · {c['minor']} minor · {c['info']} info {C_DIM}({took}){C_RESET}")

    def _fingerprint(self, b: dict, repo_dir: Path, sha: str | None) -> None:
        """Keep a compact fingerprint of the sources, to compare students (see similarity.py). Never fails a build."""
        try:
            fp = similarity.fingerprint(repo_dir)
            with db.tx() as c:
                if fp:
                    c.execute("INSERT INTO fingerprints (repo_id, commit_sha, data) VALUES (?, ?, ?) "
                              "ON CONFLICT(repo_id) DO UPDATE SET commit_sha=excluded.commit_sha, data=excluded.data",
                              b["repo_id"], sha, similarity.pack(fp))
                else:
                    c.execute("DELETE FROM fingerprints WHERE repo_id=?", b["repo_id"])
        except Exception:
            log.exception("fingerprint failed for build %s", b["id"])

    async def _done(self, build: dict, status: str, **fields) -> None:
        await asyncio.to_thread(self._finish, build, status, **fields)

    # ---------- worker ----------

    async def _loop(self, worker: int) -> None:
        while True:
            try:
                build = await asyncio.to_thread(self._claim)
            except Exception:
                log.exception("claim failed")
                build = None
            if not build:
                await asyncio.sleep(1)
                continue
            try:
                await self._run(build)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("build %s crashed", build["id"])
                await asyncio.to_thread(self._finish, build, "error", error=f"internal error: {e}")
            finally:
                self._cancelled.discard(build["id"])

    def _claim(self) -> dict | None:
        with db.read() as c:
            if not c.execute("SELECT 1 FROM builds WHERE status='queued' LIMIT 1").fetchone():
                return None
        with db.tx() as c:
            b = db.row(
                c,
                "SELECT b.id, b.job_id, b.repo_id, b.user_id, b.publish, r.url, r.name AS repo_name, j.name AS job_name, "
                "j.image, j.command, j.timeout, j.memory_mb, j.style_check, j.style_command, j.privileged "
                "FROM builds b JOIN repos r ON r.id=b.repo_id JOIN jobs j ON j.id=b.job_id "
                "WHERE b.status='queued' ORDER BY b.id LIMIT 1",
            )
            if not b:
                return None
            c.execute("UPDATE builds SET status='running', started_at=? WHERE id=?", db.now(), b["id"])
            b["files"] = db.rows(c, "SELECT name, content FROM job_files WHERE job_id=?", b["job_id"])
            return b

    def _finish(self, build: dict, status: str, **fields) -> None:
        out = build.get("_out")
        failed = json.dumps(out.failures, ensure_ascii=False) if out and out.failures else None
        checked = bool(out and out.style.checked)
        if checked:
            style_counts = json.dumps(out.style.counts)
        elif out and out.style.error:
            style_counts = json.dumps({"error": out.style.error})
        else:
            style_counts = None
        style_items = json.dumps(out.style.items, ensure_ascii=False) if checked and out.style.items else None
        with db.tx() as c:
            cur = c.execute(
                "UPDATE builds SET status=?, exit_code=?, score=?, commit_sha=?, error=?, finished_at=?, failed_tests=?, style=?, style_items=? "
                "WHERE id=?",
                status, fields.get("exit_code"), fields.get("score"), fields.get("commit_sha"),
                fields.get("error"), db.now(), failed, style_counts, style_items, build["id"],
            )
            if cur.rowcount == 0:  # repo or job deleted while the build was running
                remove_logs([build["id"]])
                return
            old = [
                r["id"] for r in db.rows(
                    c,
                    "SELECT id FROM builds WHERE repo_id=? AND status IN ('success','failed','timeout','cancelled','error') "
                    "ORDER BY id DESC LIMIT -1 OFFSET ?",
                    build["repo_id"], KEEP_BUILDS_PER_REPO,
                )
            ]
            if old:
                c.execute(f"DELETE FROM builds WHERE id IN ({','.join('?' * len(old))})", *old)
        remove_logs(old)
        if build.get("publish"):
            enki.publish_later(build["id"])

    async def _stream(self, args: list[str], out: LogWriter, timeout: int, env=None, cwd=None,
                      on_timeout=None) -> tuple[int | None, bool]:
        """Run a process, stream its merged output to the log. Returns (exit_code, timed_out)."""
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env, cwd=cwd,
        )

        async def pump():
            while chunk := await proc.stdout.read(65536):
                out.write(chunk)
            return await proc.wait()

        try:
            return await asyncio.wait_for(pump(), timeout), False
        except asyncio.TimeoutError:
            if on_timeout:
                await on_timeout()
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            return proc.returncode, True

    async def _run(self, b: dict) -> None:
        bid = b["id"]
        work = config.WORK_DIR / str(bid)
        repo_dir, tests_dir = work / "repo", work / "tests"
        await asyncio.to_thread(_rmtree, work)
        tests_dir.mkdir(parents=True)
        out = LogWriter(log_path(bid), redact=[config.GITHUB_TOKEN])
        b["_out"] = out
        sha = None
        try:
            out.meta(f"build #{bid} · {b['job_name']} · {b['repo_name']}")

            # 1. clone on the host (network needed, student code not executed yet)
            url = _ssh_url(b["url"])
            if not b["user_id"] or not keys.has_key(b["user_id"]):
                msg = "no SSH key for the user who launched this build (deleted account or key removed)"
                out.meta(f"{C_KO}{msg}{C_RESET}")
                await self._done(b, "error", error=msg)
                return
            git = ["git"]
            env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_SSH_COMMAND": keys.ssh_command(b["user_id"]),
            }
            out.cmd(f"git clone --depth 1 {url}")
            rc, timed_out = None, False
            t0 = time.monotonic()
            for attempt in range(1, CLONE_ATTEMPTS + 1):
                if attempt > 1:
                    out.meta(f"{C_WARN}retrying the clone ({attempt}/{CLONE_ATTEMPTS}){C_RESET}")
                    await asyncio.to_thread(_rmtree, repo_dir)
                    await asyncio.sleep(2 * (attempt - 1))
                rc, timed_out = await self._stream(
                    [*git, "clone", "--depth", "1", "--no-tags", "--single-branch", url, repo_dir.name],
                    out, config.CLONE_TIMEOUT, env=env, cwd=work,
                )
                # A refused key will not get better by retrying; a network hiccup or a slow GitHub will.
                if not timed_out and rc == 0 or (rc == 128 and out.saw(b"Permission denied")):
                    break
            if timed_out or rc != 0:
                msg = "clone timed out" if timed_out else "clone failed (bad URL, or your SSH key is not registered on GitHub / has no access)"
                out.meta(f"{C_KO}{msg}{C_RESET}")
                await self._done(b, "error", error=msg)
                return
            out.meta(f"cloned in {time.monotonic() - t0:.1f}s")
            r = await asyncio.to_thread(subprocess.run, ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                                        capture_output=True, text=True, check=False)
            sha = r.stdout.strip() or None
            out.meta(f"commit {C_DIM}{sha or '(empty repository)'}{C_RESET}")
            await asyncio.to_thread(self._fingerprint, b, repo_dir, sha)

            # 2. materialize the test files
            for f in b["files"]:
                p = tests_dir / f["name"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(f["content"])
                p.chmod(0o755)

            if b["style_check"]:
                await self._style_step(b, out, repo_dir, tests_dir)

            if bid in self._cancelled:
                out.meta(f"{C_WARN}cancelled{C_RESET}")
                await self._done(b, "cancelled", commit_sha=sha)
                return

            # 3. run in the sandbox
            name = container_name(bid)
            mem = f"{b['memory_mb']}m"
            args = self._sandbox_args(name, b, repo_dir, tests_dir, b["command"], tty=True,
                                      privileged=bool(b["privileged"]))
            if b["privileged"]:
                out.meta(f"{C_WARN}privileged sandbox: root with {', '.join(PRIV_CAPS)} only, still no network{C_RESET}")

            async def kill():
                await asyncio.to_thread(
                    subprocess.run, ["docker", "kill", name], capture_output=True, check=False
                )

            out.cmd(b["command"])
            t1 = time.monotonic()
            rc, timed_out = await self._stream(args, out, b["timeout"], on_timeout=kill)
            out.write(b"\r\n")
            out.meta(f"tests ran in {time.monotonic() - t1:.1f}s")

            if bid in self._cancelled:
                out.meta(f"{C_WARN}cancelled{C_RESET}")
                await self._done(b, "cancelled", commit_sha=sha, score=out.score)
            elif timed_out:
                out.meta(f"{C_KO}TIMEOUT after {b['timeout']}s{C_RESET}")
                await self._done(b, "timeout", commit_sha=sha, score=out.score)
            elif rc == 125:
                out.meta(f"{C_KO}docker could not start the container (image '{b['image']}' missing?){C_RESET}")
                await self._done(b, "error", exit_code=rc, commit_sha=sha, error="docker run failed")
            else:
                if rc == 137:
                    out.meta(f"{C_WARN}killed by SIGKILL — probably exceeded the {mem} memory limit{C_RESET}")
                color = C_OK if rc == 0 else C_KO
                out.meta(f"{color}exit code {_exit_label(rc)}{C_RESET}"
                         + (f" · score {out.score}" if out.score else ""))
                await self._done(b, "success" if rc == 0 else "failed",
                             exit_code=rc, commit_sha=sha, score=out.score)
        finally:
            out.close()
            if b.get("privileged"):
                await self._reclaim(b, work)
            await asyncio.to_thread(_rmtree, work)
