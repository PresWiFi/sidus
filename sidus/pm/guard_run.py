"""Runs the guard tests of the live branch (see policy.py) on a merge result: guard_run.py <merge result> <guards>

Run with `python -I`, never imported. Nothing in the merge result but its sidus package takes part: no conftest.py, no
pytest settings or plugins, and no module that shadows a library. The package's own code does run in this process, so
this catches a removed check, not code written to fool it."""
import os
import sys
from pathlib import Path


def main(tree: str, guards: str) -> int:
    passed = Path.home() / "guards-passed"   # now: the guards set another HOME
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    sys.dont_write_bytecode = True
    import pytest   # before the merge result is on the path
    sys.path.append(tree)
    import sidus
    if Path(sidus.__file__).resolve() != Path(tree).resolve() / "sidus" / "__init__.py":
        print(f"Python found another sidus: {sidus.__file__}")
        return 1
    code = pytest.main(["-q", "--tb=line", "-c", os.devnull, "--rootdir", guards, "--noconftest", "-p", "no:cacheprovider",
                        "-p", "no:warnings", guards])
    if code == 0:   # policy.py looks for this: code that ends the process early must not count as a pass
        passed.touch()
    return int(code)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
