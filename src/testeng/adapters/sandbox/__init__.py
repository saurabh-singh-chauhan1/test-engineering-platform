"""Sandbox adapters (implement `testeng.ports.Sandbox`)."""

from __future__ import annotations

from ...config import Settings
from .docker import DockerError, DockerSandbox
from .local import LocalSandbox

__all__ = ["DockerError", "DockerSandbox", "LocalSandbox", "make_sandbox"]


def make_sandbox(cfg: Settings):
    if cfg.sandbox == "docker":
        sb = DockerSandbox(cfg.docker_image, cfg.docker_cpus, cfg.docker_memory, volume=cfg.docker_volume,
                           volume_root=cfg.data_dir)
        sb.check()
        return sb
    if cfg.sandbox == "local":
        return LocalSandbox(cfg.python)
    raise ValueError(f"unknown TESTENG_SANDBOX '{cfg.sandbox}' (use local or docker)")
