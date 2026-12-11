import glob
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import boto3
import pytest
from moto.server import ThreadedMotoServer

from flexpart_ifs_utils import CONFIG
from flexpart_ifs_utils.manifest import INPUT_MANIFEST_URI_VAR

# Bucket on the moto server holding the model data and the input manifest, standing in for the
# leadtime-aggregator's input bucket. Manifest entries carry their own bucket, so it is not in CONFIG.
INPUT_BUCKET = "test-input"
INPUT_MANIFEST_KEY = "manifests/input-manifest.json"


@pytest.fixture(autouse=True)
def aws_server_session(aws_credentials):

    _S3_SERVER_HOST = "127.0.0.1"
    # port=0 lets the OS assign a free ephemeral port, avoiding collisions when tests from
    # multiple repos/runs share this machine.
    server = ThreadedMotoServer(ip_address=_S3_SERVER_HOST, port=0)
    server.start()
    host, port = server.get_host_and_port()

    with mock.patch.dict(os.environ, {"AWS_ENDPOINT_URL": f"http://{host}:{port}"}):
        session = boto3.Session()

        try:
            yield session
        finally:
            server.stop()


# The run id the state machine hands the container. A deterministic composite of run type,
# application, model and forecast reference (leadtime-aggregator: common/domain/run_id.py), and the
# root of every object key this run uploads - which is why the upload assertions below need no other
# prefix, and why FORECAST_DATETIME no longer appears in one.
RUN_ID = "scheduled-flexpart-IFS-Europe-20241210-0000"
RUN_TYPE = "scheduled"


@pytest.fixture
def mock_environment(monkeypatch):
    # End of the available model data. The eight EMISSION_* variables that used to accompany this are
    # no longer read: the release window comes from the site's own offsets.
    monkeypatch.setenv("SIMULATION_END_YYYY", "2024")
    monkeypatch.setenv("SIMULATION_END_MM", "12")
    monkeypatch.setenv("SIMULATION_END_DD", "10")
    monkeypatch.setenv("SIMULATION_END_ZZ", "05")
    # Below vars are used in entrypoint.sh. FORECAST_DATETIME is YYYYMMDDhhmm, as the run scheduler
    # builds it from forecast_date + forecast_time; it has to stay aligned with the reference time of
    # the GRIB in TEST_DATA, because the simulation window is resolved from it.
    monkeypatch.setenv("FORECAST_DATETIME", "202412100000")
    monkeypatch.setenv("RELEASE_SITE_NAME", "Testerhausen")
    monkeypatch.setenv("MODEL", "IFS-Europe")
    monkeypatch.setenv("RUN_ID", RUN_ID)
    monkeypatch.setenv("RUN_TYPE", RUN_TYPE)


# The Testerhausen site object Terraform would upload to `sites/Testerhausen.yaml` in the site-config
# bucket - see dispersionmodelling-deployment/config/flexpart/sites_ifs.yaml. Plain data: no Jinja and
# no dates, so there is nothing to render after download. The offsets resolve against
# FORECAST_DATETIME to the 00:00-05:00 window the GRIB in TEST_DATA covers; the byte-level check
# against the reference namelists lives in test_prepare.py.
TESTERHAUSEN_SITE_CONFIG = """
name: Testerhausen
latitude: 47.5519
longitude: 8.2284
height_m: 100
height_reference: agl
species: 16
mass_bq: 2.8800e+10
output_interval_s: 10800
direction: forward
comment: Testerhausen
simulation_start_offset_h: 0
release_start_offset_h: 0
release_end_offset_h: 5
"""


def _put_input_manifest(s3_client, model_data: Path) -> str:
    """Upload the model data and an input manifest listing it for member -1, as the leadtime-aggregator
    does, and return the manifest's URI. The container downloads its input only through this manifest."""
    s3_client.create_bucket(Bucket=INPUT_BUCKET)
    entries = []
    for path in sorted(p for p in model_data.iterdir() if p.is_file()):
        key = f"model-data/{path.name}"
        s3_client.upload_file(str(path), INPUT_BUCKET, key)
        entries.append({"bucket": INPUT_BUCKET, "key": key, "local_name": path.name})
    s3_client.put_object(Bucket=INPUT_BUCKET, Key=INPUT_MANIFEST_KEY, Body=json.dumps({"-1": entries}).encode())
    return f"s3://{INPUT_BUCKET}/{INPUT_MANIFEST_KEY}"


@pytest.mark.slow
def test_flexpart_run(aws_server_session, mock_environment, flexpart_install, jobs_dir, model_data, monkeypatch):

    s3_client = boto3.Session().client("s3")
    s3_client.create_bucket(Bucket=CONFIG.main.aws.s3.output.name)
    s3_client.create_bucket(Bucket=CONFIG.main.aws.s3.site_config.name)
    s3_client.put_object(
        Bucket=CONFIG.main.aws.s3.site_config.name,
        Key=f"{CONFIG.main.runtime_config.site_config_key_prefix}Testerhausen.yaml",
        Body=TESTERHAUSEN_SITE_CONFIG.encode("utf-8"),
    )
    monkeypatch.setenv(INPUT_MANIFEST_URI_VAR, _put_input_manifest(s3_client, model_data))

    # The entrypoint calls `python`: make that the interpreter running the tests, venv activated or not.
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    # stdout and stderr as one stream, in the order they were written - the Python steps log (and raise) on
    # stderr, Flexpart writes to stdout. Printed line by line: live with `pytest -s`, otherwise shown under
    # "Captured stdout call" when the test fails.
    lines = []
    with subprocess.Popen(
        ["bash", os.environ["PYTEST_ENTRYPOINT"]],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        text=True,
        errors="replace",
    ) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            lines.append(line)
    output, returncode = "".join(lines), process.returncode

    expected_msg = "CONGRATULATIONS: YOU HAVE SUCCESSFULLY COMPLETED A FLEXPART MODEL RUN!"

    assert returncode == 0, "entrypoint.sh failed, see its output under Captured stdout call"
    assert expected_msg in output, "Flexpart did not report a successful run, see its output under Captured stdout call"

    # assert that NETCDF output files were produced
    path_list = [
        Path(f)
        for f in glob.iglob(str(jobs_dir) + "/*/output/*", recursive=True)
        if os.path.isfile(f) and Path(f).suffix == ".nc"
    ]
    assert len(path_list) > 0

    # The concentration grid carries no simulation-start stamp, so nothing downstream has to
    # re-derive the release offset to address it.
    assert "grid_conc.nc" in [path.name for path in path_list]

    # assert that output files are uploaded to S3 (moto3)
    in_mem_client = boto3.client("s3")
    for path in path_list:
        key = f"{RUN_TYPE}/{RUN_ID}/{os.getenv('RELEASE_SITE_NAME')}/{path.name}"
        actual = in_mem_client.get_object(Bucket=CONFIG.main.aws.s3.output.name, Key=key)["Body"].read()
        with open(path, mode="rb") as f:
            assert actual == f.read()
