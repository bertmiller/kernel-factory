from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool


def extract_code_from_response(text: str, language: str = "python") -> str | None:
    if not text:
        return None

    def _extract_fenced_code(source: str) -> str | None:
        pattern_lang = re.compile(
            rf"```{language}\s*(.*?)```", re.DOTALL | re.IGNORECASE
        )
        matches = [m.strip() for m in pattern_lang.findall(source) if m.strip()]
        if matches:
            return max(matches, key=len)
        pattern_any = re.compile(r"```\s*(.*?)```", re.DOTALL)
        any_matches = [m.strip() for m in pattern_any.findall(source) if m.strip()]
        if any_matches:
            return max(any_matches, key=len)
        return None

    # Preferred optimize output contract.
    pattern_code_tag = re.compile(r"<code>\s*(.*?)\s*</code>", re.DOTALL | re.IGNORECASE)
    code_tag_matches = [m.strip() for m in pattern_code_tag.findall(text) if m.strip()]
    if code_tag_matches:
        candidate = max(code_tag_matches, key=len)
        inner_fenced = _extract_fenced_code(candidate)
        return inner_fenced or candidate

    fenced = _extract_fenced_code(text)
    if fenced:
        return fenced
    return None


def run_cli(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    early_exit_markers: list[str] | None = None,
    early_exit_grace_seconds: float = 0.0,
) -> CliResult:
    env_vars = os.environ.copy()
    if env:
        env_vars.update(env)

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    timed_out = False
    proc: subprocess.Popen[str] | None = None
    stdout_file = None
    stderr_file = None
    stdin_thread: threading.Thread | None = None

    def _drain(stream, sink: list[str], tee_file) -> None:
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                sink.append(line)
                if tee_file is not None:
                    try:
                        tee_file.write(line)
                        tee_file.flush()
                    except Exception:
                        pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _terminate_process_tree(p: subprocess.Popen[str], *, force: bool = False) -> None:
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            if hasattr(os, "killpg"):
                os.killpg(p.pid, sig)
            else:
                p.kill() if force else p.terminate()
        except Exception:
            pass

    try:
        if stdout_path is not None:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            stdout_file = stdout_path.open("w", encoding="utf-8")
        if stderr_path is not None:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_file = stderr_path.open("w", encoding="utf-8")

        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env_vars,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        t_out = threading.Thread(
            target=_drain,
            args=(proc.stdout, stdout_chunks, stdout_file),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain,
            args=(proc.stderr, stderr_chunks, stderr_file),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        if input_text is not None and proc.stdin is not None:
            # Write stdin on a background thread so timeout control below
            # stays responsive even if the child never drains stdin.
            def _feed_stdin() -> None:
                try:
                    proc.stdin.write(input_text)
                except BrokenPipeError:
                    pass
                except Exception:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            stdin_thread = threading.Thread(target=_feed_stdin, daemon=True)
            stdin_thread.start()

        start = time.monotonic()
        saw_marker_at: float | None = None
        scanned_stdout_chunks = 0
        markers = [m for m in (early_exit_markers or []) if m]
        grace = max(0.0, float(early_exit_grace_seconds))

        while True:
            rc = proc.poll()
            if rc is not None:
                break

            now = time.monotonic()
            if now - start >= timeout_seconds:
                timed_out = True
                _terminate_process_tree(proc, force=True)
                break

            if markers:
                if scanned_stdout_chunks < len(stdout_chunks):
                    new_text = "".join(stdout_chunks[scanned_stdout_chunks:])
                    scanned_stdout_chunks = len(stdout_chunks)
                    if new_text and any(marker in new_text for marker in markers):
                        if saw_marker_at is None:
                            saw_marker_at = now
                if saw_marker_at is not None and grace > 0.0 and (now - saw_marker_at) >= grace:
                    _terminate_process_tree(proc, force=False)
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        _terminate_process_tree(proc, force=True)
                    break

            time.sleep(0.2)

        if proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except Exception:
                _terminate_process_tree(proc, force=True)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass

        t_out.join(timeout=2)
        t_err.join(timeout=2)
        if stdin_thread is not None:
            stdin_thread.join(timeout=2)
    except subprocess.TimeoutExpired:
        timed_out = True
        if proc is not None:
            _terminate_process_tree(proc, force=True)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    except FileNotFoundError:
        stderr_chunks.append(f"CLI not found: {cmd[0]}")
    except Exception as exc:
        stderr_chunks.append(f"CLI error: {exc}")
    finally:
        if stdout_file is not None:
            try:
                stdout_file.flush()
                stdout_file.close()
            except Exception:
                pass
        if stderr_file is not None:
            try:
                stderr_file.flush()
                stderr_file.close()
            except Exception:
                pass

    rc = proc.returncode if proc is not None and proc.returncode is not None else -1
    return CliResult(
        returncode=rc,
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
        timed_out=timed_out,
    )


def session_tag(prefix: str) -> str:
    return f"{prefix}-{int(time.time() * 1000)}"
