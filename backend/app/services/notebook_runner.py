#!/usr/bin/env python3
"""
Standalone headless Google Colab notebook runner for Colab Console.

Executed inside a Colab runtime (or local sandbox) by runner_daemon.py to launch
one-click recipes from repositories such as Isi-dev/Google-Colab_Notebooks.
Uses Python stdlib only so it runs before any third-party packages are installed.
"""

from __future__ import annotations

import builtins
import html
import http.server
import json
import keyword
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import time
import types
from typing import Any, Callable

_PARAM_LINE_RE = re.compile(r"^([ \t]*)([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)([ \t]*#\s*@param.*)$")
_SHELL_ASSIGN_RE = re.compile(r"^([ \t]*)([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*!(.+)$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SHELL_EXPAND_RE = re.compile(r"(?<!\$)\{([^{}]+)\}|(?<!\$)\$([A-Za-z_][A-Za-z0-9_]*)\b")
_SENSITIVE_KEY_PARTS = ("token", "secret", "password", "passwd", "api_key", "apikey", "auth")
_MAX_UPLOAD_SHIM_BYTES = 256 * 1024 * 1024  # 256 MiB per file in files.upload() shim


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    return any(part in low for part in _SENSITIVE_KEY_PARTS)


def _is_safe_identifier(name: str) -> bool:
    return (
        isinstance(name, str)
        and bool(_IDENT_RE.match(name))
        and not name.startswith("__")
        and not keyword.iskeyword(name)
    )


def collect_secret_values(
    overrides: dict[str, Any],
    environ: dict[str, str] | None = None,
) -> list[str]:
    """Collects non-empty secret strings to scrub before echoing expanded shell commands."""
    env_map = environ if environ is not None else dict(os.environ)
    raw_secrets: set[str] = set()
    for env_key in ("HF_TOKEN", "CIVITAI_TOKEN"):
        val = (env_map.get(env_key) or "").strip()
        if val:
            raw_secrets.add(val)
    for k, v in env_map.items():
        if _is_sensitive_key(k):
            val = (v or "").strip()
            if len(val) >= 6:
                raw_secrets.add(val)
    for k, v in overrides.items():
        if _is_sensitive_key(k) and isinstance(v, str):
            val = v.strip()
            if val:
                raw_secrets.add(val)
    return sorted(raw_secrets, key=len, reverse=True)


def redact_secrets(text: str, secret_values: list[str]) -> str:
    """Replaces known secret tokens in log lines with ***."""
    if not text or not secret_values:
        return text
    redacted = text
    for secret in secret_values:
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "***")
    return redacted


def resolve_safe_repo_file(workdir: Path, rel_path: str) -> Path:
    """Resolves a repo-relative POSIX path strictly inside workdir."""
    raw = (rel_path or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"Unsafe notebook/workflow path: {rel_path!r}")
    parts = PurePosixPath(raw).parts
    if not parts or any(seg in ("..", "/", "") for seg in parts):
        raise ValueError(f"Path traversal forbidden: {rel_path!r}")
    base = workdir.resolve()
    target = (base / PurePosixPath(*parts)).resolve()
    if target != base and base not in target.parents:
        raise ValueError(f"Resolved path escapes project workspace: {rel_path!r}")
    return target


def resolve_safe_input_media_paths(
    media_spec: str,
    allowed_roots: tuple[Path, ...] | None = None,
) -> list[Path]:
    """Parses comma-separated COLAB_INPUT_MEDIA paths and restricts them to allowed roots."""
    if not media_spec or not media_spec.strip():
        return []
    cwd = Path.cwd().resolve()
    roots = tuple(r.resolve() for r in (allowed_roots if allowed_roots is not None else (Path("/content"), cwd)))
    resolved_files: list[Path] = []
    seen: set[Path] = set()
    for item in media_spec.split(","):
        raw = item.strip()
        if not raw:
            continue
        if "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            print(f"[COLAB-CONSOLE] Skipping unsafe input media path: {raw!r}", flush=True)
            continue
        parts = PurePosixPath(raw).parts
        if not parts or any(seg == ".." for seg in parts):
            print(f"[COLAB-CONSOLE] Skipping input media path with traversal: {raw!r}", flush=True)
            continue
        candidate = (Path(raw) if raw.startswith("/") else (cwd / raw)).resolve()
        if not any(candidate == r or r in candidate.parents for r in roots):
            print(f"[COLAB-CONSOLE] Skipping input media outside allowed directories: {raw!r}", flush=True)
            continue
        if not candidate.is_file():
            continue
        if candidate not in seen:
            seen.add(candidate)
            resolved_files.append(candidate)
    return resolved_files


def sanitize_overrides(raw_overrides: Any) -> dict[str, Any]:
    """Filters parameter overrides to safe finite scalar Python literals."""
    if not isinstance(raw_overrides, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in raw_overrides.items():
        if not _is_safe_identifier(str(k)):
            continue
        if isinstance(v, float) and not math.isfinite(v):
            continue
        if isinstance(v, (bool, int, float, str)):
            clean[str(k)] = v
    return clean


def _has_balanced_delimiters(expr: str) -> bool:
    stack = 0
    in_quote: str | None = None
    escaped = False
    for ch in expr:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote:
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch in "([{":
            stack += 1
        elif ch in ")]}":
            stack -= 1
    return stack == 0 and in_quote is None


def _advance_triple_quote_state(line: str, in_triple: str | None) -> str | None:
    """Tracks whether a Python source line opens or closes a triple-quoted multiline string."""
    i = 0
    n = len(line)
    in_single: str | None = None
    while i < n:
        ch = line[i]
        if in_triple is not None:
            if ch == "\\":
                i += 2
                continue
            if line.startswith(in_triple, i):
                in_triple = None
                i += 3
                continue
            i += 1
            continue
        if in_single is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_single:
                in_single = None
            i += 1
            continue
        if ch == "#":
            break
        if line.startswith('"""', i):
            in_triple = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            in_triple = "'''"
            i += 3
            continue
        if ch in ("'", '"'):
            in_single = ch
            i += 1
            continue
        i += 1
    return in_triple


def _transpile_cell_magic(lines: list[str], overrides: dict[str, Any]) -> str | None:
    """Handles IPython cell magics (%%bash, %%writefile, %%capture, %%time) at cell top."""
    first_idx = 0
    while first_idx < len(lines) and not lines[first_idx].strip():
        first_idx += 1
    if first_idx >= len(lines):
        return None
    header = lines[first_idx].strip()
    if not header.startswith("%%"):
        return None

    parts = header[2:].split(None, 1)
    magic_name = (parts[0] if parts else "").lower()
    magic_arg = (parts[1] if len(parts) > 1 else "").strip()
    body_lines = lines[first_idx + 1 :]
    body_text = "\n".join(body_lines)

    if magic_name in ("capture", "time", "timeit"):
        # Execute cell body normally as Python (strip magic directive)
        inner = transpile_cell(body_text, overrides) if body_lines else "pass\n"
        return f"# [colab-console] stripped cell magic: {header}\n{inner}"

    if magic_name in ("bash", "sh"):
        script = body_text + ("\n" if body_text and not body_text.endswith("\n") else "")
        return f"__colab_console_sh({script!r}, globals(), locals(), False)\n"

    if magic_name == "writefile":
        append = False
        target = ""
        try:
            tokens = shlex.split(magic_arg)
        except ValueError:
            tokens = magic_arg.split()
        for tok in tokens:
            if tok == "-a":
                append = True
            elif not target:
                target = tok
        if target:
            content = body_text + ("\n" if body_lines else "")
            return f"__colab_console_writefile({target!r}, {content!r}, append={append!r})\n"
        return f"pass  # [colab-console] skipped malformed writefile magic: {header}\n"

    return f"pass  # [colab-console] skipped cell magic: {header}\n"


def transpile_cell(source: str, overrides: dict[str, Any]) -> str:
    """Transpiles a Colab notebook code cell (!cmd, %cd, %pip, %env, %%magics, # @param) to pure Python."""
    lines = source.splitlines()
    cell_magic_out = _transpile_cell_magic(lines, overrides)
    if cell_magic_out is not None:
        return cell_magic_out

    out_lines: list[str] = []
    in_triple: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if in_triple is not None:
            out_lines.append(line)
            in_triple = _advance_triple_quote_state(line, in_triple)
            i += 1
            continue

        stripped = line.lstrip()
        indent = line[: len(line) - len(stripped)]

        if stripped.startswith("!"):
            cmd_parts = [stripped[1:]]
            while cmd_parts[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                cmd_parts[-1] = cmd_parts[-1].rstrip()[:-1]
                i += 1
                cmd_parts.append(lines[i].strip())
            full_cmd = " ".join(p.strip() for p in cmd_parts).strip()
            out_lines.append(f"{indent}__colab_console_sh({full_cmd!r}, globals(), locals())")
            i += 1
            continue

        shell_assign = _SHELL_ASSIGN_RE.match(line)
        if shell_assign:
            cmd_parts = [shell_assign.group(3)]
            while cmd_parts[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                cmd_parts[-1] = cmd_parts[-1].rstrip()[:-1]
                i += 1
                cmd_parts.append(lines[i].strip())
            full_cmd = " ".join(p.strip() for p in cmd_parts).strip()
            out_lines.append(
                f"{shell_assign.group(1)}{shell_assign.group(2)} = "
                f"__colab_console_sh_output({full_cmd!r}, globals(), locals())"
            )
            i += 1
            continue

        if stripped.startswith("%cd"):
            arg = stripped[3:].strip()
            out_lines.append(f"{indent}__colab_console_cd({arg!r})")
            i += 1
            continue

        if stripped.startswith("%pip ") or stripped == "%pip":
            arg = stripped[4:].strip()
            out_lines.append(f"{indent}__colab_console_pip({arg!r}, globals(), locals())")
            i += 1
            continue

        if stripped.startswith("%env ") or stripped == "%env":
            arg = stripped[4:].strip()
            out_lines.append(f"{indent}__colab_console_env({arg!r})")
            i += 1
            continue

        if stripped.startswith("%"):
            out_lines.append(f"{indent}pass  # [colab-console] skipped line magic: {stripped}")
            i += 1
            continue

        match = _PARAM_LINE_RE.match(line)
        if match and match.group(2) in overrides and _has_balanced_delimiters(match.group(3).strip()):
            var_name = match.group(2)
            out_lines.append(f"{match.group(1)}{var_name} = {overrides[var_name]!r}  # overridden by colab-console")
            i += 1
            continue

        out_lines.append(line)
        in_triple = _advance_triple_quote_state(line, in_triple)
        i += 1
    return "\n".join(out_lines) + "\n"


def expand_shell_command(cmd: str, globs: dict[str, Any], locs: dict[str, Any]) -> str:
    """Replicates single-pass IPython !cmd variable expansion for {expr} and $var."""
    eval_globals: dict[str, Any] = {"__builtins__": builtins}
    eval_globals.update(globs)
    ns: dict[str, Any] = {}
    ns.update(globs)
    ns.update(locs)

    def _replace_match(m: re.Match[str]) -> str:
        expr = m.group(1)
        if expr is not None:
            clean_expr = expr.strip()
            if not clean_expr:
                return m.group(0)
            try:
                val = eval(clean_expr, eval_globals, ns)  # noqa: S307
                if isinstance(val, (str, int, float, bool)):
                    return str(val)
            except Exception:
                pass
            return m.group(0)

        name = m.group(2)
        if name is not None and name in ns:
            val = ns[name]
            if isinstance(val, (str, int, float, bool)):
                return str(val)
        return m.group(0)

    return _SHELL_EXPAND_RE.sub(_replace_match, cmd)


def sync_workflow_files(
    workdir: Path,
    notebook_path: Path,
    workflow_rel_paths: list[str],
    comfy_root: Path | None = None,
) -> list[str]:
    """Copies official workflow JSON files from the cloned recipe repo into ComfyUI workflows dir."""
    target_root = comfy_root or Path("/content/ComfyUI")
    if not target_root.exists():
        return []
    dst_dir = target_root / "user" / "default" / "workflows"
    dst_dir.mkdir(parents=True, exist_ok=True)

    candidates: list[Path] = []
    seen: set[Path] = set()
    for rel in workflow_rel_paths:
        try:
            p = resolve_safe_repo_file(workdir, rel)
        except ValueError:
            continue
        if p.is_file() and p.suffix.lower() == ".json" and p not in seen:
            seen.add(p)
            candidates.append(p)

    # Also pick up sibling workflow JSONs in ComfyUI/<model>/ folders if any were added upstream
    try:
        rel_parent = notebook_path.parent.resolve().relative_to(workdir.resolve()).as_posix()
        if rel_parent.startswith("ComfyUI/") and notebook_path.parent.is_dir():
            for sibling in sorted(notebook_path.parent.glob("*.json")):
                resolved = sibling.resolve()
                if resolved.is_file() and resolved not in seen and workdir.resolve() in resolved.parents:
                    seen.add(resolved)
                    candidates.append(resolved)
    except ValueError:
        pass

    copied: list[str] = []
    for src in candidates:
        dst = dst_dir / src.name
        shutil.copy2(src, dst)
        copied.append(str(dst))
        print(f"[WORKFLOW] Preloaded {src.name} -> {dst}", flush=True)
    return copied


def _install_colab_and_ipython_shims(
    shell_fn: Callable[[str, dict[str, Any], dict[str, Any]], int],
    on_before_serve: Callable[[], None] | None = None,
) -> None:
    """Installs non-blocking shims for google.colab, IPython.display, and get_ipython()."""
    if "IPython" not in sys.modules:
        ip_mod = types.ModuleType("IPython")
        sys.modules["IPython"] = ip_mod
    else:
        ip_mod = sys.modules["IPython"]

    disp_mod = types.ModuleType("IPython.display")

    def _clear_output(wait: bool = False) -> None:
        return None

    def _display(*objs: Any, **_kwargs: Any) -> None:
        for obj in objs:
            text = getattr(obj, "data", None)
            if isinstance(text, str) and text.strip():
                preview = text.strip().splitlines()[0][:160]
                print(f"[DISPLAY] {preview}", flush=True)

    class _DisplayObj:
        def __init__(self, data: Any = None, filename: str | None = None, **_kwargs: Any) -> None:
            self.data = data if data is not None else (filename or "")
            self.filename = filename

    disp_mod.clear_output = _clear_output  # type: ignore[attr-defined]
    disp_mod.display = _display  # type: ignore[attr-defined]
    for cls_name in ("HTML", "Image", "Audio", "Video", "Markdown", "Javascript", "JSON"):
        setattr(disp_mod, cls_name, _DisplayObj)
    sys.modules["IPython.display"] = disp_mod
    ip_mod.display = disp_mod  # type: ignore[attr-defined]

    google_mod = sys.modules.get("google") or types.ModuleType("google")
    sys.modules["google"] = google_mod

    colab_mod = types.ModuleType("google.colab")
    files_mod = types.ModuleType("google.colab.files")
    output_mod = types.ModuleType("google.colab.output")

    def _upload() -> dict[str, bytes]:
        cwd = Path.cwd().resolve()
        media_spec = (os.environ.get("COLAB_INPUT_MEDIA") or "").strip()
        uploaded: dict[str, bytes] = {}
        for src in resolve_safe_input_media_paths(media_spec):
            dst = (cwd / src.name).resolve()
            if src != dst:
                shutil.copy2(src, dst)
            try:
                file_size = src.stat().st_size
                if file_size <= _MAX_UPLOAD_SHIM_BYTES:
                    uploaded[src.name] = src.read_bytes()
                else:
                    print(
                        f"[COLAB-CONSOLE] Pre-uploaded media {src.name} ({file_size} bytes) exceeds in-memory shim cap; "
                        f"file is staged on disk at {dst}.",
                        flush=True,
                    )
                    uploaded[src.name] = b""
            except OSError:
                continue
        if uploaded:
            print(f"[COLAB-CONSOLE] Provided pre-uploaded media files: {', '.join(uploaded.keys())}", flush=True)
        else:
            print(
                f"[COLAB-CONSOLE] Headless upload shim active in {cwd} "
                "(pre-upload inputs via Remote Files to /content/ComfyUI/input or set COLAB_INPUT_MEDIA).",
                flush=True,
            )
        return uploaded

    def _download(filename: str) -> None:
        resolved = Path(filename).resolve()
        print(f"[COLAB-CONSOLE] Output ready for download via Remote Files: {resolved}", flush=True)

    def _serve_port(port: int, *args: Any, **kwargs: Any) -> None:
        if on_before_serve is not None:
            on_before_serve()
        print(f"[COLAB-CONSOLE] Local web service ready on http://127.0.0.1:{port}", flush=True)

    def _register_callback(*_args: Any, **_kwargs: Any) -> None:
        return None

    files_mod.upload = _upload  # type: ignore[attr-defined]
    files_mod.download = _download  # type: ignore[attr-defined]
    output_mod.serve_kernel_port_as_window = _serve_port  # type: ignore[attr-defined]
    output_mod.serve_kernel_port_as_iframe = _serve_port  # type: ignore[attr-defined]
    output_mod.register_callback = _register_callback  # type: ignore[attr-defined]

    colab_mod.files = files_mod  # type: ignore[attr-defined]
    colab_mod.output = output_mod  # type: ignore[attr-defined]
    google_mod.colab = colab_mod  # type: ignore[attr-defined]
    sys.modules["google.colab"] = colab_mod
    sys.modules["google.colab.files"] = files_mod
    sys.modules["google.colab.output"] = output_mod

    class _MiniIPython:
        def system(self, command: str) -> int:
            return shell_fn(command, {}, {})

        def getoutput(self, command: str) -> list[str]:
            proc = subprocess.run(command, shell=True, capture_output=True, text=True)
            return proc.stdout.splitlines()

        def run_line_magic(self, magic_name: str, line: str) -> None:
            if magic_name == "cd":
                _change_dir(line)
            elif magic_name == "env":
                _set_env_magic(line)
            elif magic_name == "pip":
                shell_fn(f"{shlex.quote(sys.executable)} -m pip {line}", {}, {})

    mini_ip = _MiniIPython()
    ip_mod.get_ipython = lambda: mini_ip  # type: ignore[attr-defined]
    builtins.get_ipython = lambda: mini_ip  # type: ignore[attr-defined]


_PREV_CWD: str | None = None


def _change_dir(raw_arg: str) -> None:
    global _PREV_CWD
    arg = (raw_arg or "").strip()
    if arg.startswith("-q "):
        arg = arg[3:].strip()
    elif arg == "-q":
        arg = ""
    if arg == "-":
        target = _PREV_CWD or os.getcwd()
    elif not arg or arg == "~":
        target = os.path.expanduser("~")
    else:
        target = os.path.expanduser(os.path.expandvars(arg.strip("\"'")))
    prev = os.getcwd()
    os.makedirs(target, exist_ok=True)
    os.chdir(target)
    _PREV_CWD = prev
    print(f"[CD] {os.getcwd()}", flush=True)


def _set_env_magic(raw_arg: str) -> None:
    arg = (raw_arg or "").strip()
    if not arg:
        return
    if "=" in arg:
        key, val = arg.split("=", 1)
    else:
        parts = arg.split(None, 1)
        if len(parts) < 2:
            return
        key, val = parts[0], parts[1]
    key = key.strip()
    if not key or not _IDENT_RE.match(key):
        return
    os.environ[key] = os.path.expandvars(val.strip())


def _write_cell_file(target_path: str, content: str, *, append: bool = False) -> None:
    expanded = os.path.expanduser(os.path.expandvars(target_path.strip()))
    dst = Path(expanded)
    if dst.parent and str(dst.parent) not in ("", "."):
        dst.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with dst.open(mode, encoding="utf-8") as fp:
        fp.write(content)
    print(f"[WRITEFILE] {'Appended' if append else 'Wrote'} {dst}", flush=True)


def _run_sandbox_simulation(
    recipe_id: str,
    recipe_name: str,
    nb_path: str,
    launch_mode: str,
    workflow_files: list[str],
    overrides: dict[str, Any],
) -> int:
    """Runs a realistic offline sandbox simulation when COLAB_MOCK_ROOT is set."""
    print(f"[RECIPE] Sandbox simulation for {recipe_name or recipe_id}", flush=True)
    print(f"[RECIPE] Upstream notebook: Isi-dev/Google-Colab_Notebooks/{nb_path}", flush=True)
    print(f"[RECIPE] Launch mode: {launch_mode}", flush=True)
    if overrides:
        safe_view = {k: ("***" if _is_sensitive_key(k) else v) for k, v in overrides.items()}
        print(f"[RECIPE] Applied parameter overrides: {json.dumps(safe_view, ensure_ascii=False)}", flush=True)

    mock_root = Path(os.environ.get("COLAB_MOCK_ROOT", "/tmp"))
    comfy_dir = mock_root / "content" / "ComfyUI"
    (comfy_dir / "input").mkdir(parents=True, exist_ok=True)
    (comfy_dir / "output").mkdir(parents=True, exist_ok=True)
    if workflow_files:
        wf_dir = comfy_dir / "user" / "default" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        for wf in workflow_files:
            fname = PurePosixPath(wf).name
            (wf_dir / fname).write_text(
                json.dumps({"workflow": fname, "source": wf, "sandbox": True}, indent=2),
                encoding="utf-8",
            )
            print(f"[WORKFLOW] Sandbox staged {fname} -> {wf_dir / fname}", flush=True)

    if launch_mode in ("comfyui", "gradio"):
        port = int(os.environ.get("PORT") or (8188 if launch_mode == "comfyui" else 7860))
        service_title = recipe_name or recipe_id or launch_mode.upper()
        safe_title = html.escape(service_title, quote=True)
        safe_recipe_id = html.escape(recipe_id, quote=True)
        safe_launch_mode = html.escape(launch_mode, quote=True)
        safe_nb_path = html.escape(nb_path, quote=True)

        class _ReusableServer(http.server.HTTPServer):
            allow_reuse_address = True

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.startswith("/system_stats") or self.path.startswith("/health"):
                    body = json.dumps(
                        {
                            "status": "ok",
                            "sandbox": True,
                            "recipe_id": recipe_id,
                            "launch_mode": launch_mode,
                            "notebook": nb_path,
                            "workflows": [PurePosixPath(w).name for w in workflow_files],
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                page = (
                    f"<!doctype html><html><head><meta charset='utf-8'><title>{safe_title}</title></head>"
                    f"<body style='font-family:sans-serif;padding:2rem;background:#0b1020;color:#e5e7eb'>"
                    f"<h1>{safe_title} (Sandbox Preview)</h1>"
                    f"<p>Recipe: <code>{safe_recipe_id}</code> · Mode: <code>{safe_launch_mode}</code></p>"
                    f"<p>Notebook: <code>{safe_nb_path}</code></p>"
                    f"<p>Switch to Live mode with a Google Colab account to run the full GPU notebook.</p>"
                    f"</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, fmt: str, *args: Any) -> None:
                print("[HTTP]", fmt % args, flush=True)

        print(f"[SERVICE] Starting sandbox {launch_mode} endpoint on 127.0.0.1:{port} ...", flush=True)
        try:
            server = _ReusableServer(("127.0.0.1", port), _Handler)
        except OSError as exc:
            print(f"[WARN] Could not bind sandbox port {port} ({exc}); keeping simulated worker alive.", flush=True)
            while True:
                time.sleep(2.0)
        print(f"[SERVICE] Sandbox {launch_mode} ready at http://127.0.0.1:{port}", flush=True)
        server.serve_forever()
        return 0

    # Headless notebook JOB simulation
    for step, label in enumerate(
        (
            "Preparing environment & dependencies (sandbox)",
            "Verifying model checkpoints & input media bank (sandbox)",
            "Running headless notebook inference cells (sandbox)",
        ),
        start=1,
    ):
        print(f"[STEP {step}/3] {label}...", flush=True)
        time.sleep(0.35)
    out_file = comfy_dir / "output" / f"{recipe_id or 'recipe'}_sandbox_result.json"
    out_file.write_text(
        json.dumps(
            {
                "recipe_id": recipe_id,
                "notebook": nb_path,
                "status": "completed_sandbox",
                "ts": time.time(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[RECIPE] Sandbox job completed! Artifact written -> {out_file}", flush=True)
    return 0


def main() -> int:
    workdir = Path.cwd().resolve()
    recipe_id = (os.environ.get("COLAB_RECIPE_ID") or "").strip()
    recipe_name = (os.environ.get("COLAB_RECIPE_NAME") or recipe_id).strip()
    nb_rel_path = (os.environ.get("COLAB_NOTEBOOK_PATH") or "").strip()
    launch_mode = (os.environ.get("COLAB_RECIPE_LAUNCH_MODE") or "notebook").strip().lower()

    if not nb_rel_path:
        print("[ERROR] COLAB_NOTEBOOK_PATH environment variable is required.", file=sys.stderr, flush=True)
        return 2

    workflow_files: list[str] = []
    raw_wfs = (os.environ.get("COLAB_WORKFLOW_FILES") or "").strip()
    if raw_wfs:
        try:
            parsed_wfs = json.loads(raw_wfs)
            if isinstance(parsed_wfs, list):
                workflow_files = [str(item) for item in parsed_wfs if isinstance(item, str)]
        except json.JSONDecodeError:
            pass

    overrides: dict[str, Any] = {}
    raw_ov = (os.environ.get("COLAB_NB_OVERRIDES") or "").strip()
    if raw_ov:
        try:
            overrides = sanitize_overrides(json.loads(raw_ov))
        except json.JSONDecodeError:
            overrides = {}

    # Enforce headless-safe tunnel defaults for ComfyUI/Gradio WebUI recipes
    if launch_mode == "comfyui":
        overrides.setdefault("use_cloudflare", False)
        overrides.setdefault("use_interface_in_cell", False)
        overrides.setdefault("use_ngrok", False)
    elif launch_mode == "gradio":
        overrides.setdefault("ui_mode", "Gradio Web UI")

    # Inject encrypted tokens strictly from env (never printed to logs)
    hf_token = (os.environ.get("HF_TOKEN") or "").strip()
    if hf_token:
        overrides["hf_token"] = hf_token
    civitai_token = (os.environ.get("CIVITAI_TOKEN") or "").strip()
    if civitai_token:
        overrides["civitai_token"] = civitai_token
        overrides["token_if_civitai_url"] = civitai_token

    secret_values = collect_secret_values(overrides)

    if os.environ.get("COLAB_MOCK_ROOT"):
        return _run_sandbox_simulation(
            recipe_id=recipe_id,
            recipe_name=recipe_name,
            nb_path=nb_rel_path,
            launch_mode=launch_mode,
            workflow_files=workflow_files,
            overrides=overrides,
        )

    nb_file = resolve_safe_repo_file(workdir, nb_rel_path)
    if not nb_file.is_file():
        print(f"[ERROR] Notebook file not found in workspace: {nb_file}", file=sys.stderr, flush=True)
        return 1

    print(f"[RECIPE] Launching {recipe_name} ({nb_rel_path}) [mode={launch_mode}]", flush=True)
    if overrides:
        safe_view = {k: ("***" if _is_sensitive_key(k) else v) for k, v in overrides.items()}
        print(f"[RECIPE] Parameter overrides: {json.dumps(safe_view, ensure_ascii=False)}", flush=True)

    workflows_synced = False

    def _try_sync_workflows() -> None:
        nonlocal workflows_synced
        if launch_mode == "comfyui" and not workflows_synced and Path("/content/ComfyUI").exists():
            sync_workflow_files(workdir, nb_file, workflow_files)
            workflows_synced = True

    def _run_shell(cmd: str, globs: dict[str, Any], locs: dict[str, Any], expand: bool = True) -> int:
        expanded = expand_shell_command(cmd, globs, locs) if expand else cmd
        is_comfy_launch = launch_mode == "comfyui" and "main.py" in expanded and "python" in expanded
        if is_comfy_launch:
            _try_sync_workflows()
        if "\n" in expanded.strip():
            first_line = expanded.strip().splitlines()[0][:120]
            print(
                f"[SH] $ {redact_secrets(first_line, secret_values)} ... ({len(expanded.splitlines())} lines)",
                flush=True,
            )
        else:
            print(f"[SH] $ {redact_secrets(expanded, secret_values)}", flush=True)
        sys.stdout.flush()
        sys.stderr.flush()
        proc = subprocess.run(expanded, shell=True)
        if proc.returncode != 0:
            print(f"[SH] Command exited with code {proc.returncode}", flush=True)
            if is_comfy_launch:
                raise SystemExit(proc.returncode)
        return proc.returncode

    def _run_shell_output(cmd: str, globs: dict[str, Any], locs: dict[str, Any]) -> list[str]:
        expanded = expand_shell_command(cmd, globs, locs)
        print(f"[SH] $ {redact_secrets(expanded, secret_values)}", flush=True)
        proc = subprocess.run(expanded, shell=True, capture_output=True, text=True)
        return proc.stdout.splitlines()

    def _run_pip_magic(arg: str, globs: dict[str, Any], locs: dict[str, Any]) -> int:
        return _run_shell(f"{shlex.quote(sys.executable)} -m pip {arg}", globs, locs)

    _install_colab_and_ipython_shims(_run_shell, on_before_serve=_try_sync_workflows)

    nb_data = json.loads(nb_file.read_text(encoding="utf-8"))
    code_cells = [c for c in nb_data.get("cells", []) if c.get("cell_type") == "code"]
    print(f"[RECIPE] Loaded {len(code_cells)} code cell(s) from {nb_file.name}", flush=True)

    exec_globals: dict[str, Any] = {
        "__name__": "__main__",
        "__file__": str(nb_file),
        "__colab_console_sh": _run_shell,
        "__colab_console_sh_output": _run_shell_output,
        "__colab_console_cd": _change_dir,
        "__colab_console_pip": _run_pip_magic,
        "__colab_console_env": _set_env_magic,
        "__colab_console_writefile": _write_cell_file,
        "get_ipython": builtins.get_ipython,  # type: ignore[attr-defined]
    }

    for idx, cell in enumerate(code_cells, start=1):
        src = "".join(cell.get("source", []))
        if not src.strip():
            continue
        _try_sync_workflows()
        print(f"[CELL {idx}/{len(code_cells)}] Executing...", flush=True)
        py_src = transpile_cell(src, overrides)
        code_obj = compile(py_src, f"{nb_file.name}#cell{idx}", "exec")
        exec(code_obj, exec_globals, exec_globals)  # noqa: S102
        print(f"[CELL {idx}/{len(code_cells)}] Completed.", flush=True)

    _try_sync_workflows()
    print(f"[RECIPE] Finished executing {nb_file.name}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
