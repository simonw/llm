import os
import sys

from .cli import cli


def main():
    args = sys.argv[1:]
    if sys.platform == "win32" and args[:1] == ["embed-multi"]:
        from click.utils import _expand_args

        # --files DIRECTORY PATTERN resolves the pattern relative to DIRECTORY.
        # Keep Click's usual Windows argument expansion for the other arguments.
        expanded = []
        for index, arg in enumerate(args):
            if (index >= 2 and args[index - 2] == "--files") or (
                index >= 1 and args[index - 1].startswith("--files=")
            ):
                expanded.append(os.path.expandvars(os.path.expanduser(arg)))
            else:
                expanded.extend(_expand_args([arg]))
        return cli(args=expanded)
    return cli()


if __name__ == "__main__":
    main()
