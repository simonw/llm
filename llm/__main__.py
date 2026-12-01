import os
import sys

import click

from .cli import cli, embed_multi


class _Argument(str):
    """Keep repeated argument values distinguishable during option parsing."""


def main():
    if sys.platform != "win32" or not any(
        arg.partition("=")[0] == "--files" for arg in sys.argv[1:]
    ):
        return cli()

    args = list(map(_Argument, sys.argv[1:]))
    root_parser = cli.make_parser(click.Context(cli, resilient_parsing=True))
    _, remaining, _ = root_parser.parse_args(args.copy())
    if not remaining or cli.commands.get(remaining[0]) is not embed_multi:
        return cli()
    parser = embed_multi.make_parser(click.Context(embed_multi, resilient_parsing=True))
    options, _, _ = parser.parse_args(remaining[1:])
    patterns = {id(pattern) for _, pattern in options.get("files", ())}
    if not patterns:
        return cli()

    from click.utils import _expand_args

    expanded = []
    for arg in args:
        value = str(arg)
        if id(arg) in patterns:
            # embed-multi resolves this glob relative to the --files directory.
            expanded.append(os.path.expandvars(os.path.expanduser(value)))
        else:
            expanded.extend(_expand_args([value]))
    return cli(args=expanded)


if __name__ == "__main__":
    main()
