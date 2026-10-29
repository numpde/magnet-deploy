"""Project scientific policy examples through an admitted synthetic binding."""

from provider_core.deployment_binding import parse_deployment_bindings
from provider_core.deployment_route import NamedRouteVolume, render_api_route

from magnet_provider.deployment_inputs import runtime_policy_bytes
from provider_core.credential import ProviderCredential
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


CREDENTIAL = ProviderCredential(
    profile="run", provider_ref="provider:fixture", credential_ref="credential:fixture-ed25519",
    private_key=Ed25519PrivateKey.from_private_bytes(bytes(32)),
)
_BINDING = parse_deployment_bindings(b'''
project = "fixture-delivery"
uid = 65532
gid = 65531
request_seconds = 1
retry_initial_seconds = 0.01
retry_max_seconds = 0.1
[limits]
provider_items = 1
provider_bytes = 4096
total_items = 1
total_bytes = 4096
[[bindings]]
name = "fixture"
socket_path = "/run/delivery/api.sock"
[bindings.api]
origin = "https://api.example.test"
profile = "run"
topology = "dev-local"
provider_ref = "provider:fixture"
credential_file = "/private/fixture-credential.json"
exchange_seconds = 17
retirement_seconds = 3
[bindings.route]
mode = "mapped"
interface = "lo"
log_level = "INFO"
addresses = ["api.example.test=127.0.0.1"]
''').selected("fixture")


def runtime_policy_for_example(raw):
    route = render_api_route(
        _BINDING, image='sha256:' + 'a' * 64, interpreter='/usr/local/bin/python',
        namespace='fixture', uid=65532, gid=65532, storage=NamedRouteVolume(), input_sources={},
    )
    return runtime_policy_bytes(raw, _BINDING, CREDENTIAL, route.client_socket)
