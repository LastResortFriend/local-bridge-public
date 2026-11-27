"""No arbitrary host can be selected for the private API health check."""

import pytest

from scripts import lbfast_opencode as oc
from scripts.lbfast_base import AgentError


def fixture(address="172.28.0.2"):
    name = oc.PROJECT + "_default"
    return {"networks": {name: {"IPAddress": address}}}, {
        "Name": name,
        "Internal": True,
        "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]},
    }


def test_container_address_must_match_private_internal_ipam():
    item, network = fixture()
    assert oc.internal_address(item, network) == "172.28.0.2"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "169.254.1.1",
        "8.8.8.8",
        "192.168.1.1",
        "0.0.0.0",
        "224.0.0.1",
        "example.com",
        "172.28.0.2:80",
    ],
)
def test_other_addresses_refuse(address):
    item, network = fixture(address)
    with pytest.raises((AgentError, ValueError)):
        oc.internal_address(item, network)


@pytest.mark.parametrize("field,value", [("Internal", False), ("Name", "another-network")])
def test_wrong_network_identity_refuses(field, value):
    item, network = fixture()
    network[field] = value
    with pytest.raises(AgentError):
        oc.internal_address(item, network)
