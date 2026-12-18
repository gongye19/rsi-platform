"""Sandbox-only transport for unmodified upstream SDKs."""

import json
import base64
import sys
import tarfile
from contextlib import redirect_stdout
from pathlib import Path
from threading import Lock

_mutex = Lock()


def notify(operation, **payload):
    # GEPA imports this module with stdout redirected to the SDK log. The host reads the original pipe.
    print(json.dumps({"operation": operation, **payload}, allow_nan=False), file=sys.__stdout__, flush=True)


def request(operation, **payload):
    with _mutex:
        notify(operation, **payload)
        response = json.loads(sys.stdin.readline())
        value = response["value"]
        while response.get("more"):
            response = json.loads(sys.stdin.readline())
            value.extend(response["value"])
        return value


def evaluate(candidate, case_ids, *, capture_traces=True, transient=False):
    return request("evaluate", candidate=candidate, case_ids=case_ids, capture_traces=capture_traces, transient=transient)


def evidence_item(ref, index):
    return request("evidence_item", ref=ref, index=index)


def export_file(config, artifact_id, path):
    if artifact_id in config.get("artifact_exports", ()):
        with path.open("rb") as stream:
            payload = stream.read(1_048_577)
        if len(payload) > 1_048_576:
            raise ValueError("Optimizer export exceeds its size limit")
        request("artifact", id=artifact_id, content_b64=base64.b64encode(payload).decode("ascii"))


def run(main):
    with redirect_stdout(sys.stderr):
        config = json.loads(sys.stdin.readline())
        with tarfile.open("/author.tar.gz") as archive:
            archive.extractall("/tmp/source", filter="data")
        source, = Path("/tmp/source").iterdir()
        sys.path.insert(0, str(source))
        notify("selected", candidate=main(config, source))
