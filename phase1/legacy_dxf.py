"""Normalize null placeholders in the root dictionary of converted DXF."""

from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import BinaryIO

OWNERSHIP_CODES = {b"350", b"360"}
EMPTY_TAG = (b"", b"")


def _tags(source: BinaryIO):
    while code := source.readline():
        value = source.readline()
        if not value:
            return
        yield code, value


def _tag(pair: tuple[bytes, bytes]):
    return pair[0].strip(), pair[1].strip()


def _root_dictionary(source: BinaryIO):
    tags = _tags(source)
    header = next((pair for pair in tags if pair[0].strip() != b"999"), EMPTY_TAG)
    if (_tag(header), _tag(next(tags, EMPTY_TAG))) != ((b"0", b"SECTION"), (b"2", b"HEADER")):
        return None
    for pair in tags:
        if _tag(pair) == (b"0", b"SECTION") and _tag(next(tags, EMPTY_TAG)) == (b"2", b"OBJECTS"):
            break
    else:
        return None
    start = source.tell()
    first = next(tags, EMPTY_TAG)
    if _tag(first) != (b"0", b"DICTIONARY"):
        return None
    root = [first]
    for pair in tags:
        if pair[0].strip() == b"0":
            break
        root.append(pair)
    end = start + sum(len(code) + len(value) for code, value in root)
    return start, end, root


def _remove_placeholders(root: list[tuple[bytes, bytes]]) -> int:
    normalized = [_tag(pair) for pair in root]
    if (b"330", b"0") not in normalized:
        return 0
    # ezdxf binds a null pointer under an empty name to the preceding valid key.
    placeholders = []
    for index, pair in enumerate(normalized):
        if pair != (b"3", b""):
            continue
        stop = index + 1
        while stop < len(root) and normalized[stop][0] in OWNERSHIP_CODES:
            stop += 1
        if stop > index + 1 and all(value == b"0" for _, value in normalized[index + 1:stop]):
            placeholders.append((index, stop))
    for first, last in reversed(placeholders):
        del root[first:last]
    return len(placeholders)


def strip_null_root_entries(path: Path) -> int:
    stage = None
    try:
        with path.open("rb") as source:
            dictionary = _root_dictionary(source)
            if dictionary is None:
                return 0
            start, end, root = dictionary
            removed = _remove_placeholders(root)
            if not removed:
                return 0
            with NamedTemporaryFile(dir=path.parent, suffix=".dxf.tmp", delete=False) as output:
                stage = Path(output.name)
                source.seek(0)
                remaining = start
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise OSError("DXF changed during dictionary cleanup")
                    output.write(chunk)
                    remaining -= len(chunk)
                output.writelines(line for pair in root for line in pair)
                source.seek(end)
                copyfileobj(source, output, length=1024 * 1024)
        stage.replace(path)
        return removed
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)
