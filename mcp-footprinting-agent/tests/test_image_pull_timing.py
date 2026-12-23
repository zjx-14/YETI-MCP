"""Caller selection and image-probe timing stay separate."""

from mcp_footprint.runtime_knowledge import session_bootstrap
from mcp_footprint.step_eta import (
    _IMAGE_PROBE_SAMPLE_S,
    _IMAGE_PROBE_START_WAIT_S,
    _IMAGE_PROBE_TIMEOUT_S,
    _fill_short_image_samples,
    apptainer_pull_probe_command,
    parse_apptainer_pull_probe,
    plan_image_keys,
)


def test_image_step_loads_its_guide():
    state = session_bootstrap("estimate the image download time before the pull")
    assert state["ready"] is True
    assert "image-pull-timing" in state["loaded"]
    assert "footprint://guide/image-pull-timing" in state["context"]
    assert "A sample under 1 MiB still has a time" in state["context"]
    assert "run_setup_environment" in state["context"]
    chinese = session_bootstrap("确认方法后估计镜像的下载时间")
    assert "image-pull-timing" in chinese["loaded"]


def test_empty_caller_does_not_select_every_image():
    assert plan_image_keys(None) == []
    assert plan_image_keys("") == []
    assert plan_image_keys("   ") == []


def test_image_probe_waits_for_a_slow_start():
    command = apptainer_pull_probe_command("docker://docker.1ms.run/yetifootprint/tobias")
    assert _IMAGE_PROBE_START_WAIT_S == 30
    assert _IMAGE_PROBE_SAMPLE_S == 15
    assert _IMAGE_PROBE_TIMEOUT_S == 50
    assert _IMAGE_PROBE_START_WAIT_S + _IMAGE_PROBE_SAMPLE_S < _IMAGE_PROBE_TIMEOUT_S
    assert f"seq 1 {_IMAGE_PROBE_START_WAIT_S}" in command
    assert f"seq 1 {_IMAGE_PROBE_SAMPLE_S}" in command
    assert "seq 1 8" not in command


def test_short_sample_keeps_a_speed():
    text = "bytes=71290 time=8.060 speed=8845\nprobe_ok=1\n"
    parsed = parse_apptainer_pull_probe(text)
    assert parsed["ok"] is True
    assert parsed["below_min_sample"] is True
    assert parsed["mb_per_s"] == 8845 / 1_000_000


def test_started_pull_with_no_bytes_has_no_speed():
    parsed = parse_apptainer_pull_probe("bytes=0 time=0.000 speed=0\nprobe_ok=1\n")
    assert parsed["ok"] is True
    assert parsed["mb_per_s"] is None
    assert "planned transfer rate" in parsed["note"]


def test_short_sample_uses_same_route_speed_when_one_image_reached_1mib():
    found = _fill_short_image_samples({
        "biotools": {
            "ok": True,
            "mirror_host": "docker.1ms.run",
            "bytes": 10_600_000,
            "mb_per_s": 1.75,
            "note": "measured",
        },
        "tobias": {
            "ok": True,
            "below_min_sample": True,
            "mirror_host": "docker.1ms.run",
            "bytes": 71_290,
            "mb_per_s": 0.0088,
            "note": "the pull started; the sample stayed under 1 MiB",
        },
        "mltools": {
            "ok": True,
            "below_min_sample": True,
            "mirror_host": "docker.1ms.run",
            "bytes": 230_529,
            "mb_per_s": 0.028,
            "note": "the pull started; the sample stayed under 1 MiB",
        },
    })
    assert found["biotools"]["mb_per_s"] == 1.75
    assert found["tobias"]["mb_per_s"] == 1.75
    assert found["tobias"]["speed_from"] == "biotools"
    assert found["mltools"]["mb_per_s"] == 1.75
    assert "biotools" in found["mltools"]["note"]


def test_short_samples_keep_their_own_speed_when_none_reached_1mib():
    found = _fill_short_image_samples({
        "tobias": {
            "ok": True,
            "below_min_sample": True,
            "mirror_host": "docker.1ms.run",
            "bytes": 71_290,
            "mb_per_s": 0.0088,
            "note": "the pull started; the sample stayed under 1 MiB",
        },
    })
    assert found["tobias"]["mb_per_s"] == 0.0088
    assert "own short sample" in found["tobias"]["note"]
