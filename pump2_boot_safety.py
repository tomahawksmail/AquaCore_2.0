"""Pump 2 reboot interlock.

This is a SOFTWARE gate only. It cannot control GPIO during bootloader/kernel
startup, power loss, or when the relay worker is stopped. Pump power must have
an independent fail-off hardware interlock; GPIO PH7/pin 19 can be SPI MOSI.
"""
import os
import stat

ARM_FILE = "/run/aquacore/pump2-armed"


def disarm_for_new_worker(path=ARM_FILE, *, owner_uid=0):
    """Fail closed: invalidate any previous arming before enabling pump polling.

    The directory is root-only; /run is normally tmpfs and loses state on boot.
    Disarming at *every worker start* also covers service crash/restart.
    """
    directory = os.path.dirname(path)
    if os.path.islink(directory):
        raise RuntimeError("Unsafe Pump 2 arming directory (symlink)")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid:
        raise RuntimeError("Pump 2 arming directory must be owned by the relay-worker owner")
    os.chmod(directory, 0o700)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def is_armed(path=ARM_FILE, *, owner_uid=0):
    """Only a root-owned, private regular file in a root-only dir can arm Pump 2."""
    directory = os.path.dirname(path)
    try:
        parent = os.lstat(directory)
        marker = os.lstat(path)
    except (OSError, ValueError):
        return False
    if not (stat.S_ISDIR(parent.st_mode) and parent.st_uid == owner_uid
            and parent.st_mode & 0o077 == 0):
        return False
    return (stat.S_ISREG(marker.st_mode) and marker.st_uid == owner_uid
            and marker.st_mode & 0o077 == 0 and marker.st_nlink == 1)
