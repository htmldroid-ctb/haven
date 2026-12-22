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


def add_data_files(tar, data_dir, patterns, prefix):
    """Databases that an app keeps next to the owner's files."""
    data_dir = Path(data_dir)
    for pattern in patterns:
        for path in sorted(data_dir.glob(pattern)):
            if path.is_file() and not path.is_symlink():
                tar.add(str(path), arcname=f"{prefix}/{path.relative_to(data_dir)}",
                        recursive=False)


def _open_folder(data_dir, parts, uid, gid):
    """Open a folder under data_dir step by step, refusing every symbolic link."""
    folder = os.open(str(data_dir), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o770, dir_fd=folder)
                os.chown(part, uid, gid, dir_fd=folder, follow_symlinks=False)
            except FileExistsError:
                pass
            deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = deeper
        return folder
    except BaseException:
        os.close(folder)
        raise


def restore_data_files(source, data_dir, patterns, owners, uid, gid, old_ids=None):
    """Put databases back exactly as they were.

    Newer leftovers, such as a write-ahead log, are removed first: combined with an
    older database they would damage it.
    """
    source, data_dir = Path(source), Path(data_dir)
    for pattern in patterns:
        for stale in sorted(data_dir.glob(pattern)):
            relative = stale.relative_to(data_dir)
            folder = _open_folder(data_dir, relative.parts[:-1], uid, gid)
            try:
                os.unlink(relative.name, dir_fd=folder)
            finally:
                os.close(folder)
    for path in sorted(p for p in source.rglob("*") if p.is_file() and not p.is_symlink()):
        relative = path.relative_to(source)
        folder = _open_folder(data_dir, relative.parts[:-1], uid, gid)
        try:
            out = os.open(relative.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660,
                          dir_fd=folder)
            with os.fdopen(out, "wb") as target, open(path, "rb") as origin:
                shutil.copyfileobj(origin, target)
                ids = tuple(owners.get(str(relative), (uid, gid)))
                if old_ids and ids == tuple(old_ids):
                    ids = (uid, gid)
                os.fchown(target.fileno(), *ids)
                os.fchmod(target.fileno(), path.stat().st_mode & 0o777)
        finally:
            os.close(folder)


def pack(folder, target, exclude=(), data_dir=None, data_files=()):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    try:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as raw, \
                tarfile.open(fileobj=raw, mode="w:gz", compresslevel=3) as tar:
            add_tree(tar, folder, "config", exclude)
            if data_files:
                add_data_files(tar, data_dir, data_files, "data")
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

    Returns {relative path: (uid, gid)} as recorded in the archive.

    Files are written into a folder that only root can enter, so nothing can
    swap a path while this runs.
    """
    prefix_parts = PurePosixPath(prefix).parts
    links, owners = [], {}
    for member in tar:
        parts = PurePosixPath(member.name).parts
        if parts[:len(prefix_parts)] != prefix_parts or ".." in parts:
            continue
        rest = parts[len(prefix_parts):]
        if not rest:
            owners["."] = (member.uid, member.gid)
            continue
        name = str(PurePosixPath(*rest))
        owners[name] = (member.uid, member.gid)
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
    return owners


def _renamed(member, name):
    member.name = name
    return member


def chown_tree(folder, uid, gid):
    subprocess.run(["chown", "-Rh", f"{uid}:{gid}", str(folder)], check=True)


def apply_owners(folder, owners, uid, gid, old_ids=None):
    """Give files back their owners. `old_ids` is the apps' user on the old server."""
    chown_tree(folder, uid, gid)
    for name, (file_uid, file_gid) in owners.items():
        if old_ids:
            file_uid = uid if file_uid == old_ids[0] else file_uid
            file_gid = gid if file_gid == old_ids[1] else file_gid
        path = Path(folder) / name
        if (file_uid, file_gid) != (uid, gid) and os.path.lexists(path):
            os.lchown(path, file_uid, file_gid)


def replace_folder(folder, fill, uid, gid, keep=(), old_ids=None):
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
        owners = fill(content) or {}
        if not owners:
            raise HavenError("The saved copy has no settings in it.")
        if folder.exists():
            os.replace(folder, old)
        for item in keep:
            source, target = old / item, content / item
            if source.is_dir() and not source.is_symlink() and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
        kept = {}
        for item in keep:  # caches that were moved over keep their owners as well
            for root, folders, files in os.walk(content / item):
                for entry in (".", *folders, *files):
                    path = Path(root) / entry
                    info = os.lstat(path)
                    kept[str(path.relative_to(content))] = (info.st_uid, info.st_gid)
        apply_owners(content, owners, uid, gid, old_ids)
        for name, ids in kept.items():
            os.lchown(content / name, *ids)
        os.chmod(content, 0o750)
        os.replace(content, folder)
    except BaseException:
        if old.exists() and not folder.exists():
            os.replace(old, folder)
        raise
    finally:
        shutil.rmtree(holding, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
