"""Mutual TLS for a Windows QEMU's monitors."""

from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .priv import sudo_run

FILES = ("ca-cert.pem", "server-cert.pem", "server-key.pem")


@dataclass(frozen=True)
class Address:
    port: int
    credentials: Path | None

    def connect(self, timeout: float) -> socket.socket:
        addr = ("127.0.0.1", self.port)
        if self.credentials is None:
            return socket.create_connection(addr, timeout=timeout)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(str(self.credentials / "ca-cert.pem"))
        tls.load_cert_chain(
            str(self.credentials / "server-cert.pem"),
            str(self.credentials / "server-key.pem"),
        )
        sock = socket.create_connection(addr, timeout=timeout)
        try:
            return tls.wrap_socket(sock, server_hostname="localhost")
        except BaseException:
            sock.close()
            raise


def credentials_path(socket_path: Path, name: str) -> Path | None:
    if not name:
        return None
    if Path(name).name != name or not name.startswith(
        f".{socket_path.stem}.qmp-"
    ):
        raise ValueError(
            f"invalid QMP credentials directory for {socket_path.stem}"
        )
    return socket_path.parent / name


def create_credentials(socket_path: Path) -> Path:
    """Give one launch a private CA and a certificate for both peers."""
    wsl_unc_path(socket_path.parent.resolve())
    root = Path(
        tempfile.mkdtemp(
            prefix=f".{socket_path.stem}.qmp-", dir=socket_path.parent
        )
    )
    try:
        (root / "qmp.cnf").write_text(
            "[req]\n"
            "distinguished_name=dn\n"
            "default_md=sha256\n"
            "[dn]\n"
            "[ca]\n"
            "basicConstraints=critical,CA:TRUE,pathlen:0\n"
            "keyUsage=critical,keyCertSign,cRLSign\n"
            "subjectKeyIdentifier=hash\n"
            "[leaf]\n"
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth,clientAuth\n"
            "subjectAltName=DNS:localhost\n"
            "authorityKeyIdentifier=keyid:always\n"
        )
        for args in (
            [
                "req",
                "-x509",
                "-config",
                "qmp.cnf",
                "-extensions",
                "ca",
                "-subj",
                "/CN=ltvm QMP CA",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-pkeyopt",
                "ec_param_enc:named_curve",
                "-nodes",
                "-days",
                "3650",
                "-keyout",
                "ca-key.pem",
                "-out",
                "ca-cert.pem",
            ],
            [
                "req",
                "-new",
                "-config",
                "qmp.cnf",
                "-subj",
                "/CN=localhost",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-pkeyopt",
                "ec_param_enc:named_curve",
                "-nodes",
                "-keyout",
                "server-key.pem",
                "-out",
                "request.pem",
            ],
            [
                "x509",
                "-req",
                "-in",
                "request.pem",
                "-CA",
                "ca-cert.pem",
                "-CAkey",
                "ca-key.pem",
                # This CA signs just one certificate.
                "-set_serial",
                "1",
                "-sha256",
                "-days",
                "3650",
                "-extfile",
                "qmp.cnf",
                "-extensions",
                "leaf",
                "-out",
                "server-cert.pem",
            ],
        ):
            subprocess.run(
                ["openssl", *args],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
        for file in ("ca-key.pem", "request.pem", "qmp.cnf"):
            (root / file).unlink()
        for file in FILES:
            (root / file).chmod(0o640)
        # SOCKETS is setgid to ltvm, including for QEMU started by sudo.
        root.chmod(0o750)
        return root
    except BaseException:
        shutil.rmtree(root)
        raise


def wsl_unc_path(path: Path) -> str:
    result = subprocess.run(
        ["wslpath", "-w", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    windows_path = result.stdout.strip()
    if not windows_path.lower().startswith(
        ("\\\\wsl.localhost\\", "\\\\wsl$\\")
    ):
        raise ValueError(f"{path} must be in the WSL filesystem")
    return windows_path


def object_arg(directory: Path) -> str:
    if os.stat(directory).st_mode & 0o007:
        raise ValueError(
            "QMP credentials directory is accessible to other users"
        )
    windows_path = wsl_unc_path(directory).replace(",", ",,")
    return (
        "tls-creds-x509,id=ltvm-qmp,endpoint=server,verify-peer=on,"
        f"dir={windows_path}"
    )


def missing_credentials(socket_path: Path, name: str) -> list[str]:
    path = credentials_path(socket_path, name)
    if path is None:
        return list(FILES)
    return [
        file
        for file in FILES
        if not (path / file).is_file() or not os.access(path / file, os.R_OK)
    ]


def remove_credentials(socket_path: Path, name: str) -> None:
    path = credentials_path(socket_path, name)
    if path is None:
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except PermissionError:
        sudo_run(["rm", "-rf", "--", str(path)], quiet=True)
