"""mini-swe-mcp: a hardened, 2-tool Docker MCP coding harness inspired by mini-swe-agent."""

from ._version import __version__
from .config import Settings
from .docker_runner import DockerRunner
from .jobs import Job, JobManager, JobResult, RunnerProtocol
from .server import create_mcp_server, create_server_app, run_http_server, run_stdio_server
from .trajectories import TrajectoryRecorder, export_mini_swe_trajectory

__all__ = [
    "__version__",
    "DockerRunner",
    "Job",
    "JobManager",
    "JobResult",
    "RunnerProtocol",
    "Settings",
    "TrajectoryRecorder",
    "create_mcp_server",
    "create_server_app",
    "export_mini_swe_trajectory",
    "run_http_server",
    "run_stdio_server",
]
