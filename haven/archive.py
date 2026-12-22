"""Packing and unpacking app settings."""
import inspect
import os
import shutil
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

from .common import HavenError


def add_tree(tar, folder, prefix, exclude=()):
    """Add a folder to an open tar, leaving out the listed subfolders."""
    skip = {str(PurePosixPath(prefix) / item) for item in exclude}

    def keep(info):
        if info.islnk():
            # Store a hard-linked file as an ordinary copy of itself.
            real = Path(folder) / PurePosixPath(info.name).relative_to(prefix)
            info.type, info.linkname = tarfile.REGTYPE, ""
            info.size = os.lstat(real).st_size
        if info.name in skip or not (info.isfile() or info.isdir() or info.issym()):
            return None
        return info

    tar.add(str(folder), arcname=prefix, filter=keep)


def pack(folder, target, exclude=()):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as raw, \
                tarfile.open(fileobj=raw, mode="w:gz", compresslevel=3) as tar:
            add_tree(tar, folder, "config", exclude)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


_EXTRACT_ARGS = ({"filter": "fully_trusted"}
                 if "filter" in inspect.signature(tarfile.TarFile.extract).parameters
                 else {})


def _climbs(path):
    path = PurePosixPath(path)
    depth = 0
    if path.is_absolute():
        return True
    for part in path.parts:
        depth += -1 if part == ".." else 1
        if depth < 0:
            return True
    return False


def unpack(tar, prefix, folder):
    """Extract `prefix/` into `folder`. Entries that point outside are skipped.

    Files are written into a folder that only root can enter, so nothing can
    swap a path while this runs.
    """
    prefix_parts = PurePosixPath(prefix).parts
    links = []
    for member in tar:
        parts = PurePosixPath(member.name).parts
        if parts[:len(prefix_parts)] != prefix_parts or ".." in parts:
            continue
        rest = parts[len(prefix_parts):]
        if not rest:
            continue
        name = str(PurePosixPath(*rest))
        if member.issym():
            if not _climbs(PurePosixPath(name).parent / member.linkname) \
                    and not PurePosixPath(member.linkname).is_absolute():
                links.append((name, member.linkname))
            continue
        if not (member.isfile() or member.isdir()):
            continue  # devices, pipes and hard links have no place in app settings
        member = member.replace(name=name, deep=False) if hasattr(member, "replace") \
            else _renamed(member, name)
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        member.mode = (member.mode or 0o600) & 0o777 | (0o700 if member.isdir() else 0o600)
        tar.extract(member, str(folder), **_EXTRACT_ARGS)
    # Links go last, so no file can be written through one.
    for name, target in links:
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() and not path.is_symlink():
            os.symlink(target, path)


def _renamed(member, name):
    member.name = name
    return member


def chown_tree(folder, uid, gid):
    subprocess.run(["chown", "-Rh", f"{uid}:{gid}", str(folder)], check=True)


def replace_folder(folder, fill, uid, gid, keep=()):
    """Swap a settings folder for a new one built by `fill(new_folder)`.

    The current folder stays in place until the new one is complete. Subfolders
    in `keep` (caches that were left out of the copy) are carried over.
    """
    folder = Path(folder)
    holding = folder.with_name(folder.name + ".incoming")
    old = folder.with_name(folder.name + ".old")
    for leftover in (holding, old):
        if leftover.exists():
            shutil.rmtree(leftover)
    holding.mkdir(mode=0o700, parents=True)
    content = holding / "content"
    content.mkdir()
    try:
        fill(content)
        if not any(content.iterdir()):
            raise HavenError("The saved copy has no settings in it.")
        if folder.exists():
            os.replace(folder, old)
        for item in keep:
            source, target = old / item, content / item
            if source.is_dir() and not source.is_symlink() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
        chown_tree(content, uid, gid)
        os.replace(content, folder)
    except BaseException:
        if old.exists() and not folder.exists():
            os.replace(old, folder)
        raise
    finally:
        shutil.rmtree(holding, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
