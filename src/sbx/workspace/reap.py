import sys
from pathlib import Path


if __name__ == "__main__":
    # The isolated interpreter ignores the checkout and the Homebrew launcher's sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from sbx.runtime.ownership import serve
    from sbx.workspace.persistent import reconcile

    serve(reconcile)
