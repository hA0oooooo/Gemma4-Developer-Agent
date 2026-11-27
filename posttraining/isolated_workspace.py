"""Run the official SWE-gemma workspace tools in disposable offline namespaces."""

from pathlib import Path
import shlex
import subprocess
import tempfile
import time
from uuid import uuid4

from swegemma.sandbox.base import ExecResult, ManagedSandbox


class IsolatedWorkspace:
    def __init__(self, launcher, rootfs, scratch, command_timeout, dependencies=None):
        self.launcher = launcher
        self.rootfs = rootfs
        self.scratch = scratch
        self.command_timeout = command_timeout
        self.dependencies = dependencies
        self.sessions = {}

    def start(self):
        identity = uuid4().hex
        folder = tempfile.TemporaryDirectory(prefix="task-", dir=self.scratch)
        self.sessions[identity] = folder
        for name in ("workspace", "tmp", "deps", "home"):
            (Path(folder.name) / name).mkdir()
        initialized = self.exec(identity, "git init --quiet /workspace", timeout=10)
        if initialized.exit_code:
            self.stop(identity)
            raise RuntimeError(f"Workspace Git initialization failed: {initialized.stderr.strip()}")
        return identity

    def _run(self, identity, command, timeout=None, data=None):
        base = Path(self.sessions[identity].name)
        command_line = [
            str(self.launcher / "ld-linux-x86-64.so.2"), "--library-path", str(self.launcher),
            str(self.launcher / "bwrap"), "--unshare-all", "--unshare-user", "--cap-drop", "ALL", "--die-with-parent",
            "--new-session", "--clearenv", "--ro-bind", str(self.rootfs), "/",
            "--dev", "/dev", "--tmpfs", "/run",
            "--bind", str(base / "workspace"), "/workspace",
            "--bind", str(base / "tmp"), "/tmp", "--bind", str(base / "tmp"), "/var/tmp",
            "--bind", str(base / "deps"), "/deps", "--bind", str(base / "home"), "/root",
            *(["--ro-bind", str(self.dependencies), "/case-deps"] if self.dependencies else []),
            "--setenv", "HOME", "/root",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "PYTHONPATH", "/workspace/src:/workspace:/case-deps:/deps",
            "--setenv", "PIP_TARGET", "/deps",
            "--setenv", "GIT_AUTHOR_NAME", "Agent",
            "--setenv", "GIT_AUTHOR_EMAIL", "agent@localhost",
            "--setenv", "GIT_COMMITTER_NAME", "Agent",
            "--setenv", "GIT_COMMITTER_EMAIL", "agent@localhost",
            "--chdir", "/workspace", "/bin/bash", "-c", command,
        ]
        return subprocess.run(command_line, input=data, capture_output=True,
                              timeout=self.command_timeout if timeout is None else timeout, env={})

    def exec(self, sandbox_id, command, *, timeout=None):
        start = time.monotonic()
        try:
            result = self._run(sandbox_id, command, timeout)
        except subprocess.TimeoutExpired as error:
            return ExecResult(exit_code=124, stdout=(error.stdout or b"").decode(errors="replace"),
                              stderr=(error.stderr or b"").decode(errors="replace"), timed_out=True,
                              duration_seconds=time.monotonic() - start)
        return ExecResult(exit_code=result.returncode, stdout=result.stdout.decode(errors="replace"),
                          stderr=result.stderr.decode(errors="replace"), duration_seconds=time.monotonic() - start)

    def copy_to(self, sandbox_id, src, dest):
        source = Path(src)
        target = shlex.quote(str(dest))
        basename = shlex.quote(source.name)
        if source.is_dir():
            raise ValueError("stage dependency wheels in the read-only rootfs")
        result = self._run(sandbox_id, f"target={target}; if [ -d \"$target\" ]; then "
                           f"target=\"$target\"/{basename}; fi; cat > \"$target\"",
                           timeout=120, data=source.read_bytes())
        result.check_returncode()

    def copy_from(self, sandbox_id, src, dest):
        result = self._run(sandbox_id, f"test -f {shlex.quote(str(src))} && cat -- {shlex.quote(str(src))}")
        result.check_returncode()
        Path(dest).write_bytes(result.stdout)

    def get_sandbox(self, sandbox_id, work_dir="/workspace"):
        return ManagedSandbox(self, sandbox_id, work_dir)

    def stop(self, sandbox_id):
        self.sessions.pop(sandbox_id).cleanup()

    def cleanup_all(self):
        for identity in list(self.sessions):
            self.stop(identity)
