"""Administrator policy for isolated topic workspaces."""

from __future__ import annotations

import re
from ipaddress import IPv4Address

from pydantic import Field, model_validator

from ..config_base import ConfigSection


def _domain(value: str) -> bool:
    return len(value) < 220 and value == value.lower() and len(value.split(".")) >= 2 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in value.split(".")
    ) and value.rsplit(".", 1)[-1].isalpha()


class WorkspaceSettings(ConfigSection):
    enabled: bool = Field(default=False, title="启用隔离工作区")
    image: str = Field(default="", title="本地 Docker 镜像")
    runtime: str = Field(default="", title="Docker 隔离运行时")
    docker_socket: str = Field(default="", title="Docker Unix 套接字")
    allowed_groups: list[str] = Field(default_factory=list, title="允许工作区的群 ID")
    job_timeout_seconds: int = Field(default=90, ge=5, le=900, title="作业截止时间（秒）")
    max_service_seconds: int = Field(default=900, ge=5, le=3600, title="动态服务最长运行时间（秒）")
    memory_mb: int = Field(default=256, ge=64, le=2048, title="作业内存上限（MiB）")
    cpus: float = Field(default=1.0, gt=0, le=4, title="作业 CPU 上限")
    max_parallel_jobs: int = Field(default=2, ge=1, le=8, title="并行作业数")
    max_pending_jobs: int = Field(default=12, ge=1, le=64, title="全局未结项作业上限")
    data_mb: int = Field(default=2, ge=1, le=8, title="每工作区持久化空间（MiB）")
    retention_days: int = Field(default=7, ge=1, le=30, title="工作区与记录保留期（天）")
    relay_model: str = Field(default="", title="委托与中继模型（留空关闭）")
    relay_calls: int = Field(default=3, ge=1, le=8, title="每作业中继调用数上限")
    relay_seconds: int = Field(default=60, ge=5, le=180, title="作业中继授权最长时间（秒）")
    publish_domain: str = Field(default="", title="独立发布域名（使用通配子域名）")
    admin_domain: str = Field(default="", title="Bot 管理站域名（用于隔离校验）")
    publish_ports: list[int] = Field(default_factory=list, max_length=8, title="允许发布的工作区端口")
    publish_bind: str = Field(default="127.0.0.1", title="发布网关环回监听地址")
    publish_port: int = Field(default=8098, ge=1024, le=65535, title="发布网关监听端口")

    @model_validator(mode="after")
    def check_workspace_policy(self) -> WorkspaceSettings:
        if self.image and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,254}", self.image):
            raise ValueError("workspace Docker image must be a local image reference")
        if self.runtime and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", self.runtime):
            raise ValueError("workspace Docker runtime must be a configured runtime name")
        if self.docker_socket and (not re.fullmatch(r"/(?!/)[A-Za-z0-9_./-]+", self.docker_socket)
                                   or ".." in self.docker_socket.split("/")):
            raise ValueError("workspace Docker socket must be an absolute local Unix path")
        if len(set(self.publish_ports)) != len(self.publish_ports) or any(
            not 1024 <= port <= 65535 for port in self.publish_ports
        ):
            raise ValueError("workspace publication ports must be unique and between 1024 and 65535")
        if self.publish_domain or self.publish_ports:
            if not self.publish_ports or not _domain(self.publish_domain) or not _domain(self.admin_domain):
                raise ValueError("workspace publication requires allowlisted ports and separate DNS domains")
            # Conservative for multi-label public suffixes; never allow a sibling of the admin site.
            if self.publish_domain.split(".")[-2:] == self.admin_domain.split(".")[-2:]:
                raise ValueError("workspace publication and the Bot admin site must use different sites")
        if not IPv4Address(self.publish_bind).is_loopback:
            raise ValueError("workspace publication gateway must listen on IPv4 loopback behind HTTPS")
        return self
