"""Load a `dstack apply` YAML into a ServiceConfiguration (no custom run assembly)."""

from __future__ import annotations

from typing import Any, Optional

import yaml

from dstack._internal.core.errors import ConfigurationError
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
    parse_apply_configuration,
)
from dstack._internal.server.services.direct_endpoints.errors import DirectOriginError


def parse_apply_yaml(apply_yaml: str) -> dict[str, Any]:
    if not apply_yaml or not apply_yaml.strip():
        raise DirectOriginError("apply_yaml is required (same document as `dstack apply -f`)")
    try:
        data = yaml.safe_load(apply_yaml)
    except yaml.YAMLError as e:
        raise DirectOriginError(f"invalid apply_yaml: {e}") from e
    if not isinstance(data, dict):
        raise DirectOriginError("apply_yaml must be a YAML mapping")
    return data


def load_service_configuration_from_apply_yaml(
    apply_yaml: str,
    *,
    run_name: Optional[str] = None,
    fleet_name: Optional[str] = None,
) -> ServiceConfiguration:
    """
    Parse the same YAML `dstack apply -f` would, then apply Direct-Origin deploy
    guarantees (gateway off, direct_endpoints on) and optional fleet/run_name.
    """
    data = parse_apply_yaml(apply_yaml)
    try:
        conf = parse_apply_configuration(data)
    except ConfigurationError as e:
        raise DirectOriginError(f"apply_yaml parse error: {e}") from e
    if not isinstance(conf, ServiceConfiguration):
        raise DirectOriginError(
            f"apply_yaml must be type: service (got type={getattr(conf, 'type', type(conf))})"
        )

    dump = conf.model_dump(mode="python")
    dump["gateway"] = False
    de = dump.get("direct_endpoints")
    if not isinstance(de, dict):
        de = {}
    de = {
        **de,
        "enabled": True,
        "mode": de.get("mode") or "per-replica",
    }
    dump["direct_endpoints"] = de
    if run_name:
        dump["name"] = run_name
    if fleet_name and not dump.get("fleets"):
        dump["fleets"] = [fleet_name]

    try:
        return ServiceConfiguration.model_validate(dump)
    except Exception as e:
        raise DirectOriginError(f"apply_yaml invalid after Direct-Origin defaults: {e}") from e


def extract_image_and_port(apply_yaml: str) -> tuple[str, int]:
    conf = load_service_configuration_from_apply_yaml(apply_yaml)
    image = (conf.image or "").strip()
    if not image:
        raise DirectOriginError("apply_yaml service must set image")
    port = int(conf.port.container_port)
    return image, port
