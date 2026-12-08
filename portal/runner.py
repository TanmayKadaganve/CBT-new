import os
import subprocess
import sys
import tempfile

MAX_OUTPUT = 10000  # characters kept from stdout/stderr

# One entry per language. Add "c", "cpp", "java" here later.
LANGUAGES = {
    "python": {
        "filename": "main.py",
        "compile": None,
        "run": [sys.executable, "main.py"],
    },
}


def run_code(language, code, stdin_text="", time_limit=2):
    """Run student code and return {"status", "stdout", "stderr"}.

    status is one of: ok, runtime_error, timeout, error
    """
    cfg = LANGUAGES.get(language)
    if cfg is None:
        return {"status": "error", "stdout": "", "stderr": f"Unsupported language: {language}"}

    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, cfg["filename"]), "w", encoding="utf-8") as f:
            f.write(code)

        try:
            proc = subprocess.run(
                cfg["run"],
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=tmp,
                timeout=time_limit,
            )
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "stdout": "", "stderr": "Time limit exceeded"}

        return {
            "status": "ok" if proc.returncode == 0 else "runtime_error",
            "stdout": proc.stdout[:MAX_OUTPUT],
            "stderr": proc.stderr[:MAX_OUTPUT],
        }