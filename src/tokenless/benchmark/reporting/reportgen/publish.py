# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Publish the two staged Markdown files without losing an earlier report."""

import os
import shutil
import stat
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .model import ReportError


def _cleanup_warning():
    if sys.stderr is not None:
        with suppress(OSError, ValueError):
            print("警告：未能清理报告发布目录，请检查输出目录。", file=sys.stderr)


@contextmanager
def _writer(directory):
    # All writers must contend in the output directory, even with different TMPDIRs.
    lock = directory / ".reportgen.lock"
    deadline = time.monotonic() + 1
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            try:
                is_directory = stat.S_ISDIR(lock.lstat().st_mode)
            except FileNotFoundError:
                is_directory = True  # A writer just released the directory.
            if not is_directory:
                raise ReportError("报告发布所需的 .reportgen.lock 名称已被占用") from None
            if time.monotonic() >= deadline:
                raise ReportError("报告输出目录正忙，请稍后重试或检查 .reportgen.lock") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        try:
            lock.rmdir()
        except OSError:
            _cleanup_warning()


def _has_report(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    # Replace an existing file link itself. Never copy through it to its target.
    if stat.S_ISLNK(mode):
        mode = path.stat().st_mode
    if not stat.S_ISREG(mode):
        raise ReportError("固定报告目标必须是普通文件")
    return True


def _save(destination, saved):
    # Preserve the original inode when possible. A private copy also works on
    # filesystems without hard links. Keep relative symlinks as links.
    if not destination.is_symlink():
        try:
            os.link(destination, saved)
            return
        except OSError:
            pass
    shutil.copy2(destination, saved, follow_symlinks=False)


def _restore(destination, saved):
    try:
        if saved is None:
            destination.unlink(missing_ok=True)
        else:
            os.replace(saved, destination)
    except OSError as error:
        if saved is None:
            raise ReportError("报告回滚失败，请检查本次新建的第一份报告") from error
        raise ReportError(f"报告回滚失败，原报告保留在输出目录的 {saved.parent.name} 中") from error


def publish(first, second):
    """Only the first replacement can need undoing if the last one fails."""
    staged, destination = first
    with _writer(destination.parent):
        existing = _has_report(destination)
        _has_report(second[1])
        saved = None
        keep = False
        try:
            if existing:
                folder = tempfile.mkdtemp(prefix=".report-recovery-", dir=destination.parent)
                saved = Path(folder) / destination.name
                _save(destination, saved)
            os.replace(staged, destination)
            try:
                os.replace(*second)
            except BaseException:
                # A failed restore must leave this attempt's copy available on retry.
                keep = True
                _restore(destination, saved)
                keep = False
                raise
        finally:
            if saved is not None and not keep:
                try:
                    saved.unlink(missing_ok=True)
                    saved.parent.rmdir()
                except OSError:
                    _cleanup_warning()
