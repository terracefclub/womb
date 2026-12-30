"""Turn the synced flow and its HTTP trigger into the JSON that Windmill's API takes."""
import json
from pathlib import Path
import sys

import yaml

source, output = map(Path, sys.argv[1:])
FLOW = source / "documenso_document_completed.flow"


def inline(value):
    if isinstance(value, dict):
        return {key: inline(item) for key, item in value.items()}
    if isinstance(value, list):
        return [inline(item) for item in value]
    if isinstance(value, str) and value.startswith("!inline "):
        return (FLOW / value.removeprefix("!inline ")).read_text()
    return value


flow = inline(yaml.safe_load((FLOW / "flow.yaml").read_text()))
flow["path"] = "f/Membership/documenso_document_completed"
trigger = yaml.safe_load((source / "documenso.http_trigger.yaml").read_text())
trigger["path"] = "f/Membership/documenso"
del trigger["route_path_key"], trigger["email"]
resource = yaml.safe_load((source / "documenso_api_key_auth.resource.yaml").read_text())
resource["path"] = trigger["authentication_resource_path"]
script = yaml.safe_load((source / "record_completed_membership.script.yaml").read_text())
script |= {"path": "f/Membership/record_completed_membership", "language": "python3",
           "content": (source / "record_completed_membership.py").read_text(),
           "lock": (source / script["lock"].removeprefix("!inline f/Membership/")).read_text()}
for name, value in (("flow", flow), ("trigger", trigger), ("resource", resource), ("script", script)):
    (output / f"{name}.json").write_text(json.dumps(value))
