"""Confined, key-pinned SSH transport for Pi-side save inspection."""

from contextlib import contextmanager
from itertools import islice
from stat import S_ISDIR, S_ISREG
from threading import Timer

import paramiko

TIMEOUT_SECONDS = 10
DIRECTORY_ENTRY_LIMIT = 20_000


def _components(path):
    parts = path.split("/")
    if any(
        not part or part.endswith((".", " "))
        or any(c in "\\:" or ord(c) < 32 or ord(c) == 127 for c in part)
        for part in parts
    ):
        raise ValueError("Invalid SFTP path component")
    return tuple(parts)


@contextmanager
def _channel_deadline(client):
    # Paramiko channel requests and exit-status waits have no socket read timeout.
    # Closing this session's transport also releases those waits.
    timer = Timer(TIMEOUT_SECONDS, client.close)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


class Remote:
    def __init__(self, device):
        self.device = device
        root = device.get("root", "/")
        if not isinstance(root, str) or not root.startswith("/"):
            raise ValueError("SFTP root must be an absolute POSIX path")
        self.root = () if root == "/" else _components(root[1:])

    def _connect(self, role):
        client = paramiko.SSHClient()
        client.load_host_keys(self.device["known_hosts"])
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            client.connect(
                self.device["host"], port=self.device.get("port", 22),
                username=self.device[f"{role}_user"], key_filename=self.device[f"{role}_key"],
                look_for_keys=False, allow_agent=False, timeout=TIMEOUT_SECONDS,
                banner_timeout=TIMEOUT_SECONDS, auth_timeout=TIMEOUT_SECONDS,
                channel_timeout=TIMEOUT_SECONDS,
            )
        except BaseException:
            client.close()
            raise
        return client

    def __enter__(self):
        self.client = self._connect("sftp")
        try:
            with _channel_deadline(self.client):
                self.sftp = self.client.open_sftp()
            self.sftp.get_channel().settimeout(TIMEOUT_SECONDS)
        except BaseException:
            self.client.close()
            raise
        return self

    def __exit__(self, *_error):
        self.client.close()

    @staticmethod
    def _require_kind(attributes, predicate):
        if type(attributes.st_mode) is not int or not predicate(attributes.st_mode):
            raise OSError("Unexpected SFTP file type")

    def _path(self, relative, *, allow_root=False):
        if relative in ("", ".") and allow_root:
            parts = self.root
        else:
            parts = self.root + _components(relative)
        for index in range(len(parts)):
            ancestor = "/" + "/".join(parts[:index])
            self._require_kind(self.sftp.lstat(ancestor), S_ISDIR)
        return "/" + "/".join(parts)

    def lstat(self, path):
        return self.sftp.lstat(self._path(path, allow_root=True))

    def listdir(self, path=""):
        full_path = self._path(path, allow_root=True)
        self._require_kind(self.sftp.lstat(full_path), S_ISDIR)
        entries = list(islice(self.sftp.listdir_iter(full_path, read_aheads=1), DIRECTORY_ENTRY_LIMIT + 1))
        if len(entries) > DIRECTORY_ENTRY_LIMIT:
            raise OSError("SFTP directory exceeds entry limit")
        return [entry.filename for entry in entries]

    def read(self, path, limit):
        full_path = self._path(path)
        initial = self.sftp.lstat(full_path)
        self._require_kind(initial, S_ISREG)
        if type(initial.st_size) is not int or not 0 <= initial.st_size <= limit:
            raise OSError("SFTP file exceeds size limit")
        with self.sftp.open(full_path, "rb") as stream:
            opened = stream.stat()
            self._require_kind(opened, S_ISREG)
            if (opened.st_size, opened.st_mtime) != (initial.st_size, initial.st_mtime):
                raise OSError("SFTP file changed while opening")
            payload = stream.read(limit + 1)
        current = self.sftp.lstat(full_path)
        self._require_kind(current, S_ISREG)
        if len(payload) != initial.st_size or current.st_size != initial.st_size or current.st_mtime != initial.st_mtime:
            raise OSError("SFTP file changed while reading")
        return payload

    def rename(self, source, target):
        source_path = self._path(source)
        self._require_kind(self.sftp.lstat(source_path), S_ISDIR)
        target_path = self._path(target)
        try:
            self.sftp.lstat(target_path)
        except FileNotFoundError:
            # The poller must own the target directory. OpenSSH may check then
            # rename when handling an SFTP directory move on POSIX.
            self.sftp.rename(source_path, target_path)
        else:
            raise FileExistsError("SFTP rename target already exists")

    def mkdir(self, path):
        self.sftp.mkdir(self._path(path), mode=0o700)

    def remove(self, path):
        full_path = self._path(path)
        self._require_kind(self.sftp.lstat(full_path), S_ISREG)
        self.sftp.remove(full_path)

    def rmdir(self, path):
        full_path = self._path(path)
        self._require_kind(self.sftp.lstat(full_path), S_ISDIR)
        self.sftp.rmdir(full_path)

    def closed(self):
        """Accept only the exact success status from the separately forced probe."""
        try:
            with self._connect("probe") as client, _channel_deadline(client):
                stdin, stdout, stderr = client.exec_command("dfo-save-status", timeout=TIMEOUT_SECONDS)
                stdin.close()
                answer = stdout.read(9)
                if answer not in (b"closed", b"closed\n", b"closed\r\n") or stderr.read(1):
                    return False
                return stdout.channel.recv_exit_status() == 0
        except (KeyError, OSError, EOFError, paramiko.SSHException):
            return False
