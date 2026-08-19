# RA, 2020-10-09
# RA, 2020-12-06
# RA, 2020-10-19
# RA, 2025-11-23


import contextlib
import gzip
import hashlib
import io
import os
import pathlib
import re



def relpath(path):
    return os.path.relpath(str(path), os.getcwd())


def resolve_path(path: str | pathlib.Path, *, base: pathlib.Path | None = None) -> pathlib.Path:
    """Resolve an exact path, interpreting relative specs under an explicit base."""
    path = pathlib.Path(str(path)).expanduser()

    if path.is_absolute():
        return path.resolve()

    if base is None:
        raise ValueError("Relative path requires an explicit base.")

    return (pathlib.Path(base).expanduser().resolve() / path).resolve()


def slugify(text: str) -> str:
    """Return a filesystem-safe single path component."""
    if text is None:
        raise TypeError("slugify text must not be None")

    if text == "":
        raise ValueError("slugify text must not be empty")

    slug = re.sub(r"[^A-Za-z0-9._=+-]+", "-", text)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")

    if not slug:
        raise ValueError(f"slugify text produced an empty path component: {text!r}")

    return slug


def assert_exists(file):
    if not pathlib.Path(file).exists():
        raise FileNotFoundError(F"Oh, file `{file}`, where art thou?!")
    else:
        return file


@contextlib.contextmanager
def seek_then_rewind(fd: io.IOBase, seek=None) -> io.IOBase:
    pos = fd.tell()
    if seek is not None:
        fd.seek(seek)
    try:
        yield fd
    finally:
        fd.seek(pos)


def ifile(path: pathlib.Path, desc=None):
    """
    Iterate over lines in a plain text or .gz file with tqdm progress bar.

    Args:
        path (Path): Path to the file (supports .gz and plain text).
        desc (str, optional): Custom label for tqdm.

    Yields:
        str: Lines from the file, stripped of trailing newlines.
    """

    from tqdm import tqdm

    (open_fn, mode) = (gzip.open, 'rt') if (path.suffix == ".gz") else (open, 'r')

    with open_fn(path, mode, encoding="utf-8") as fd:
        yield from tqdm((line.strip() for line in fd), desc=(desc or path.name))


def md5(fd: io.TextIOBase) -> str:
    with seek_then_rewind(fd):
        md5 = hashlib.md5()

        for chunk in iter(lambda: fd.read(128 * md5.block_size).encode(), b''):
            md5.update(chunk)

    return md5.hexdigest()


def mkdir(path: pathlib.Path, parents=True, exists_ok=True):
    assert not path.is_file(), F"Cannot create folder (it is a file: {path})."
    path.mkdir(parents=parents, exist_ok=exists_ok)
    return path
