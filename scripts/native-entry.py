"""Entrypoint for the Linux executable, including its detached worker process."""

import fcntl
import os
import re
import stat
import sys

from fast_transfer import cli, local_control


def worker(args):
    if len(args) != 4:
        return 2
    directory, job_id, action, writer = args
    if (not os.path.isabs(directory) or not re.fullmatch("[a-f0-9]{64}", job_id)
            or action not in ("run", "resume", "retry")
            or not re.fullmatch("[1-9][0-9]{0,9}", writer)):
        return 2
    fd = int(writer)
    try:
        # Only the write side of an inherited anonymous pipe may receive the
        # start acknowledgement. Reject regular files, named FIFOs and stdio.
        if (fd < 3 or not stat.S_ISFIFO(os.fstat(fd).st_mode)
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY
                or not os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:[")):
            return 2
    except (OSError, OverflowError):
        return 2
    local_control.worker(directory, job_id, action, fd)
    return 0


def main():
    if getattr(sys, "frozen", False):
        # External tools such as OpenSSH must use the caller's shared libraries.
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            os.environ.pop("LD_LIBRARY_PATH", None)
        else:
            os.environ["LD_LIBRARY_PATH"] = original
        if sys.argv[1:2] == ["__ft_worker"]:
            return worker(sys.argv[2:])
    return cli.main()


if __name__ == "__main__":
    sys.exit(main())
