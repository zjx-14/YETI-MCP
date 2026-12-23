"""Local and Slurm execution settings stay distinct and reject contradictions."""

from mcp_footprint.config import ConfigLoadError, ExecutionConfig, _validate_execution


def test_contradictory_and_partial_execution_settings_are_rejected():
    try:
        _validate_execution(ExecutionConfig(mode="local", ssh_host="cluster"))
    except ConfigLoadError as exc:
        assert "update the site configuration" in str(exc)
    else:
        raise AssertionError("local + ssh_host was accepted")
    try:
        _validate_execution(ExecutionConfig(scheduler="slurm", slurm=__import__(
            "mcp_footprint.config", fromlist=["SlurmConfig"]
        ).SlurmConfig(partition="")))
    except ConfigLoadError as exc:
        assert "partition" in str(exc)
        assert "update the site configuration" in str(exc)
    else:
        raise AssertionError("empty Slurm partition was accepted")
