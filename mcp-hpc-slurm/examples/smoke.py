"""Run unchanged locally or under SLURM; verify GPU visibility under SLURM."""
import json
import os
import socket
import subprocess

result = {"host": socket.gethostname(), "sum_of_squares": sum(i * i for i in range(1000)),
          "job_id": os.environ.get("SLURM_JOB_ID"),
          "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES")}
assert result["sum_of_squares"] == 332833500
if result["job_id"]:
    result["gpu"] = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,uuid", "--format=csv,noheader"], text=True).strip()
    assert result["gpu"]
print(json.dumps(result, indent=2))
