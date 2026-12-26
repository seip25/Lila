"""``python -m lila``: the ``lila`` command, also when its folder is not in PATH."""

from lila.cli.main import app

if __name__ == "__main__":
    app(prog_name="lila")
