import pytest

from core.adapters import CounterAdapter, NetCounterAdapter, PowerAdapter
from core.channels import build_specs, make_adapter, normalize

UNITS = {
    "sensor.imp": "kWh", "sensor.exp": "kWh", "sensor.net": "kWh",
    "sensor.p": "W", "sensor.solar_w": "W", "sensor.ev": "kWh", "sensor.temp": "°C",
}


def unit_of(eid):
    return UNITS.get(eid)


def test_two_counters_with_solar_and_consumer():
    specs = build_specs({
        "grid_mode": "two_sensors", "grid_import": "sensor.imp", "grid_export": "sensor.exp",
        "solar": "sensor.solar_w", "consumers": [{"name": "Auto", "entity_id": "sensor.ev"}],
    }, unit_of)
    assert [(s.channel, s.kind) for s in specs] == [
        ("grid_import", "counter"), ("grid_export", "counter"),
        ("solar", "power"), ("consumer:auto", "counter"),
    ]


def test_signed_power_grid():
    specs = build_specs({"grid_mode": "signed_power", "grid_power": "sensor.p", "grid_invert": True}, unit_of)
    assert specs[0].channel == "grid" and specs[0].signed and specs[0].invert
    assert isinstance(make_adapter(specs[0], "W"), PowerAdapter)


def test_net_counter_grid():
    specs = build_specs({"grid_mode": "net_counter", "grid_net": "sensor.net"}, unit_of)
    assert isinstance(make_adapter(specs[0], "kWh"), NetCounterAdapter)


@pytest.mark.parametrize("config", [
    {"grid_mode": "two_sensors"},
    {"grid_mode": "two_sensors", "grid_import": "sensor.temp"},
    {"grid_mode": "net_counter", "grid_net": "sensor.p"},
    {"grid_mode": "signed_power", "grid_power": "sensor.imp"},
    {"grid_mode": "bogus"},
    {"grid_mode": "two_sensors", "grid_import": "sensor.imp",
     "consumers": [{"name": "A", "entity_id": "sensor.ev"}, {"name": "a", "entity_id": "sensor.ev"}]},
])
def test_invalid_configs(config):
    with pytest.raises(ValueError):
        build_specs(config, unit_of)


def test_make_counter():
    specs = build_specs({"grid_mode": "two_sensors", "grid_import": "sensor.imp"}, unit_of)
    assert isinstance(make_adapter(specs[0], "kWh"), CounterAdapter)


def test_normalize_mixed():
    flows = normalize({
        "grid_import": (3.0, 0.0), "grid_export": (1.0, 0.0),
        "grid": (0.5, 0.25), "solar": (2.0, 0.0), "consumer:auto": (1.5, 0.0),
    })
    assert flows == {"import": 3.5, "export": 1.25, "solar": 2.0, "consumers": {"auto": 1.5}}


def test_solar_power_needs_counter_and_power_unit():
    from core.channels import build_specs
    units = {"sensor.imp": "kWh", "sensor.pv": "kWh", "sensor.pv_w": "W", "sensor.temp": "°C"}
    base = {"grid_mode": "two_sensors", "grid_import": "sensor.imp", "solar": "sensor.pv"}
    specs = build_specs({**base, "solar_power": "sensor.pv_w"}, units.get)
    assert [s.channel for s in specs] == ["grid_import", "solar", "solar_power"]
    with pytest.raises(ValueError):
        build_specs({**base, "solar_power": "sensor.temp"}, units.get)
    with pytest.raises(ValueError):
        build_specs({**base, "solar": "sensor.pv_w", "solar_power": "sensor.pv_w"}, units.get)


def test_extra_solar_installations():
    from core.channels import build_specs, normalize
    units = {"sensor.imp": "kWh", "sensor.pv": "kWh", "sensor.pv2": "kWh", "sensor.pv2_w": "W"}
    cfg = {"grid_mode": "two_sensors", "grid_import": "sensor.imp", "solar": "sensor.pv",
           "extra_solar": [{"name": "Garage", "entity_id": "sensor.pv2", "power_entity_id": "sensor.pv2_w"}]}
    specs = build_specs(cfg, units.get)
    assert [s.channel for s in specs] == ["grid_import", "solar", "solar:garage", "solar_power:garage"]
    flows = normalize({"solar": (1.0, 0), "solar:garage": (0.5, 0), "solar_power:garage": (0.4, 0)})
    assert flows["solar"] == pytest.approx(1.5)
    cfg["extra_solar"].append({"name": "garage", "entity_id": "sensor.pv"})
    with pytest.raises(ValueError):
        build_specs(cfg, units.get)
