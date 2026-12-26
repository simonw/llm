from collections.abc import Iterator
from pathlib import Path

import llm


@llm.hookimpl(trylast=True)
def register_fragment_loaders(register):
    # Let an installed plugin that already uses dir: keep its prefix.
    register("dir", directory_fragments)


def directory_fragments(argument: str) -> list[llm.Fragment]:
    """Load text files from a directory, optionally filtered by extension (dir:path,py+md)"""
    extensions = set()
    if "," in argument and not Path(argument).expanduser().is_dir():
        argument, suffix = argument.rsplit(",", 1)
        extensions = {ext.lstrip(".") for ext in suffix.split("+")}
        if "" in extensions:
            raise ValueError("Specify an extension or a + separated list of extensions")
    if not argument:
        raise ValueError("Specify a directory after dir:")
    root = Path(argument).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Not a directory: {argument}")

    fragments = []
    for path in _directory_files(root):
        if extensions and path.suffix[1:] not in extensions:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if "\x00" in content:
            continue
        name = path.relative_to(root).as_posix()
        fragments.append(llm.Fragment(f"{name}\n---\n{content}\n---", str(path)))
    if not fragments:
        raise ValueError("No matching text files")
    return fragments


def _directory_files(root: Path) -> Iterator[Path]:
    from pathspec import GitIgnoreSpec

    def is_ignored(path, specs, is_dir):
        # The closest .gitignore with a matching rule wins, including ! rules.
        for base, spec in specs:
            relative = path.relative_to(base).as_posix()
            result = spec.check_file(relative + ("/" if is_dir else ""))
            if result.include is not None:
                return result.include
        return False

    def walk(directory, specs, parts):
        ignore = directory / ".gitignore"
        if not ignore.is_symlink() and ignore.is_file():
            with ignore.open(encoding="utf-8") as lines:
                specs = [(directory, GitIgnoreSpec.from_lines(lines)), *specs]

        if parts:
            # Follow only the requested path until we reach the starting directory.
            child = directory / parts[0]
            if not is_ignored(child, specs, is_dir=True):
                yield from walk(child, specs, parts[1:])
            return

        for path in sorted(directory.iterdir(), key=lambda p: p.name):
            if path.name.startswith(".") or path.is_symlink():
                continue
            is_dir = path.is_dir()
            if is_ignored(path, specs, is_dir):
                continue
            if is_dir:
                yield from walk(path, specs, ())
            elif path.is_file():
                yield path

    # Start at the repository root so that parent ignore rules apply to subdirectories.
    repo = next((p for p in (root, *root.parents) if (p / ".git").exists()), root)
    yield from walk(repo, [], root.relative_to(repo).parts)
