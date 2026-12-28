import subprocess
import sys


def test_imports_without_the_anthropic_extra() -> None:
    code = "import sys; sys.modules['anthropic'] = None; import budgetrail"
    subprocess.run([sys.executable, "-c", code], check=True)
