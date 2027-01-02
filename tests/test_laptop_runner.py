"""Global Visa can run on a self-hosted laptop runner, but only when asked to."""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def read(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as fh:
        return fh.read()


def test_global_visa_defaults_to_github_and_opts_in_to_the_laptop():
    wf = read("global_visa.yml")
    assert re.search(r"run_on:.*?default: github\n", wf, re.S)
    assert ("runs-on: ${{ inputs.run_on == 'laptop' && fromJSON('[\"self-hosted\",\"home\"]') "
            "|| 'ubuntu-24.04' }}") in wf


def test_only_manually_dispatched_workflows_can_reach_the_laptop():
    """The repo is public: a workflow that pull requests trigger must never use it."""
    for name in os.listdir(WORKFLOWS):
        wf = read(name)
        if "self-hosted" in wf:
            assert name == "global_visa.yml"
            assert "pull_request" not in wf and "push:" not in wf
