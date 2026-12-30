"""Explicitly selected files in a linked Mac directory. Never traverse the tree."""
import ctypes
import hashlib
import os
import stat
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

LIMIT = 64000
CONFLICT = "文件冲突，原文或路径已变动。请重新选取文件并核对差异。"


def identity(info):
    return info.st_dev, info.st_ino


def ancestors(root):
    return {identity(path.stat()) for path in root.parents}


def directory(path):
    root = Path(path)
    if not root.is_absolute() or root == Path("/") or root.is_symlink():
        raise ValueError("请选择普通项目目录")
    root = root.resolve(strict=True)
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or root.samefile(Path.home()):
        raise ValueError("请选择具体项目目录")
    return dict(path=str(root), device=info.st_dev, inode=info.st_ino)


def relative(folder, path):
    try:
        name = Path(path).relative_to(folder["path"])
    except ValueError:
        raise ValueError("请选择当前项目内的文件") from None
    if not name.parts or any(p.startswith(".") or not p.isprintable() for p in name.parts):
        raise ValueError("请选择可见的项目文件")
    return str(name)


@contextmanager
def parent(folder, name):
    root = Path(folder["path"])
    if root.resolve(strict=True) != root or relative(folder, root / name) != name:
        raise ValueError(CONFLICT)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (folder["device"], folder["inode"]):
            raise ValueError(CONFLICT)
        for part in Path(name).parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            child_info = os.fstat(fd)
            if identity(child_info) in folder["excluded"]:
                raise ValueError("不能访问其他项目目录")
            if child_info.st_dev != folder["device"]:
                raise ValueError("不能跨卷编辑")
        yield fd, Path(name).name
    finally:
        os.close(fd)


def version(info, raw):
    return ":".join(map(str, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_mode,
                              hashlib.sha256(raw).hexdigest())))


@contextmanager
def source(fd, name):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("仅支持普通文本文件")
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or not info.st_mode & stat.S_IWUSR or info.st_mode & (stat.S_ISUID | stat.S_ISGID)):
            raise ValueError("请选择本人可写、无硬链接的普通文件")
        raw = stream.read(LIMIT * 4 + 1)
        if len(raw) > LIMIT * 4 or b"\0" in raw:
            raise ValueError("仅支持 64,000 字以内的 UTF-8 文本")
        try:
            content = raw.decode()
        except UnicodeError:
            raise ValueError("请选择 UTF-8 文本文件") from None
        if len(content) > LIMIT or version(info, raw) != version(os.fstat(handle), raw):
            raise ValueError("文件已变化或超过 64,000 字")
        yield handle, content, version(info, raw)


def snapshot(folder, name):
    with parent(folder, name) as (fd, leaf), source(fd, leaf) as (_, content, stamp):
        return dict(filename=name, original=content, version=stamp)


def exchange(fd, first, second):
    # Darwin RENAME_SWAP keeps the displaced inode available for validation.
    if ctypes.CDLL(None, use_errno=True).renameatx_np(fd, os.fsencode(first), fd, os.fsencode(second), 2):
        raise OSError(ctypes.get_errno(), "无法交换文件")


def discard(fd, stage, expected):
    # A concurrent writer may have changed or replaced the staged name.
    try:
        with source(fd, stage) as (_, _, stamp):
            if stamp == expected:
                os.unlink(stage, dir_fd=fd)
                return
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        pass
    raise ValueError("文件冲突，请核对原目录中保留的 " + stage)


def apply(folder, edit, output, record):
    if sys.platform != "darwin":
        raise ValueError("请在 Mac 桌面上批准已有文件编辑")
    name = edit["filename"]
    stage = ".newma-" + uuid.uuid4().hex
    with parent(folder, name) as (fd, leaf), source(fd, leaf) as (old, _, stamp):
        if stamp != edit["version"]:
            raise ValueError(CONFLICT)
        raw = output.encode()
        new = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        cleanup = None
        try:
            with os.fdopen(new, "wb") as stream:
                # COPYFILE_METADATA copies permissions, ACLs and extended attributes.
                if ctypes.CDLL(None, use_errno=True).fcopyfile(old, new, None, 7):
                    raise OSError("无法保留原文件属性")
                stream.write(raw)
                stream.flush()
                os.fsync(new)
                target = version(os.fstat(new), raw)
            cleanup = target
            record(target)
            if snapshot(folder, name)["version"] != stamp:
                raise ValueError(CONFLICT)
            with source(fd, stage) as (_, _, staged):
                if staged != target:
                    raise ValueError(CONFLICT)
            exchange(fd, stage, leaf)
            cleanup = None
            try:
                with source(fd, stage) as (_, _, displaced):
                    if displaced != stamp:
                        raise ValueError(CONFLICT)
                if snapshot(folder, name)["version"] != target:
                    raise ValueError(CONFLICT)
                cleanup = stamp
            except (OSError, ValueError):
                # Restore only while our own proposed bytes still occupy the path.
                try:
                    with source(fd, leaf) as (_, _, current):
                        if current == target:
                            exchange(fd, stage, leaf)
                            cleanup = target
                except (OSError, ValueError):
                    pass
                if not cleanup:
                    raise ValueError("文件冲突，请核对原目录中保留的 " + stage) from None
                raise ValueError(CONFLICT) from None
        finally:
            if cleanup:
                discard(fd, stage, cleanup)
