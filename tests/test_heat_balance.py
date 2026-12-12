"""Tests for the heat balance: hourly energy buckets and the sensors built on them."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.room_energy_optimizer.const import DOMAIN
from custom_components.room_energy_optimizer.heat_balance import (
    HeatBalance,
    power_in_watts,
)

from .test_init import set_climate, set_weather, setup_entry

HOUR = 3600
T0 = 1_000_000 * HOUR  # an exact hour boundary


def run(balance, start, minutes, **watts):
    """Feed one sample a minute, from `start`, with constant power per part."""
    for minute in range(minutes + 1):
        balance.add_sample(start + minute * 60, dict(watts))


def kwh(balance, part, now):
    return balance._sum(part, now)[0]


def state(value, unit="W"):
    return SimpleNamespace(state=value, attributes={"unit_of_measurement": unit})


def test_unit_conversion_and_bad_states():
    assert power_in_watts(state("1500")) == 1500
    assert power_in_watts(state("1.5", "kW")) == 1500
    assert power_in_watts(state("1.5", "MW")) is None
    assert power_in_watts(state("1.5", None)) is None
    for bad in ("unknown", "unavailable", "abc", "nan", "inf"):
        assert power_in_watts(state(bad)) is None
    assert power_in_watts(None) is None


def test_integrates_power_into_hours():
    balance = HeatBalance()
    run(balance, T0, 120, total=2000.0, radiators=500.0)
    now = T0 + 2 * HOUR
    assert kwh(balance, "total", now) == pytest.approx(4.0)
    assert kwh(balance, "radiators", now) == pytest.approx(1.0)
    # one row per hour and part
    assert sorted(balance.buckets) == [T0, T0 + HOUR]
    assert balance.buckets[T0]["total"] == pytest.approx([2000.0, 3600.0])


def test_changing_power_uses_the_average_of_the_two_samples():
    balance = HeatBalance()
    balance.add_sample(T0, {"total": 1000.0, "radiators": 0.0})
    balance.add_sample(T0 + 60, {"total": 3000.0, "radiators": 0.0})
    assert balance.buckets[T0]["total"][0] == pytest.approx(2000.0 / 60)


def test_missing_total_skips_the_interval_for_every_part():
    balance = HeatBalance(hot_water=True)
    balance.add_sample(T0, {"total": 1000.0, "radiators": 400.0, "hot_water": 100.0})
    balance.add_sample(T0 + 60, {"total": None, "radiators": 400.0, "hot_water": 100.0})
    balance.add_sample(T0 + 120, {"total": 1000.0, "radiators": 400.0, "hot_water": 100.0})
    assert balance.buckets == {}
    balance.add_sample(T0 + 180, {"total": 1000.0, "radiators": 400.0, "hot_water": 100.0})
    assert balance.buckets[T0]["radiators"][1] == 60
    assert balance.buckets[T0]["hot_water"][1] == 60


def test_missing_part_counts_the_total_and_reduces_coverage():
    balance = HeatBalance(hot_water=True)
    for minute in range(121):
        water = 200.0 if minute < 60 else None
        balance.add_sample(
            T0 + minute * 60, {"total": 1000.0, "radiators": 300.0, "hot_water": water}
        )
    summary = balance.summary(T0 + 2 * HOUR)
    assert summary["total"] == pytest.approx(2.0)
    assert summary["coverage_hours"] == pytest.approx(2.0)
    assert summary["part_coverage_hours"]["hot_water"] == pytest.approx(1.0 - 1 / 60, abs=0.02)
    assert "hot_water" in summary["reduced_coverage"]
    assert "radiators" not in summary["reduced_coverage"]


def test_gap_longer_than_five_minutes_is_not_integrated():
    balance = HeatBalance()
    balance.add_sample(T0, {"total": 1000.0, "radiators": 0.0})
    balance.add_sample(T0 + 301, {"total": 1000.0, "radiators": 0.0})
    assert balance.buckets == {}
    balance.add_sample(T0 + 301 + 300, {"total": 1000.0, "radiators": 0.0})
    assert balance.buckets[T0]["total"][1] == 300
    # time going backwards is ignored as well
    balance.add_sample(T0, {"total": 1000.0, "radiators": 0.0})
    assert balance.buckets[T0]["total"][1] == 300


def test_an_interval_over_the_hour_boundary_is_split():
    balance = HeatBalance()
    balance.add_sample(T0 + HOUR - 120, {"total": 3600.0, "radiators": 0.0})
    balance.add_sample(T0 + HOUR + 60, {"total": 3600.0, "radiators": 0.0})
    assert balance.buckets[T0]["total"][1] == 120
    assert balance.buckets[T0 + HOUR]["total"][1] == 60
    assert balance.buckets[T0]["total"][0] == pytest.approx(120.0)


def test_unknown_until_one_hour_of_data():
    balance = HeatBalance()
    run(balance, T0, 59, total=1000.0, radiators=100.0)
    assert not balance.summary(T0 + 59 * 60)["ready"]
    run(balance, T0 + 59 * 60, 2, total=1000.0, radiators=100.0)
    assert balance.summary(T0 + 61 * 60)["ready"]


def test_unaccounted_is_total_minus_the_parts():
    balance = HeatBalance(["sensor.coil"], hot_water=True)
    run(
        balance,
        T0,
        120,
        total=4000.0,
        radiators=1000.0,
        hot_water=500.0,
        **{"other:sensor.coil": 250.0},
    )
    summary = balance.summary(T0 + 2 * HOUR, {"sensor.coil": "Afterheat coil"})
    assert summary["total"] == 8.0
    assert summary["radiators"] == 2.0
    assert summary["hot_water"] == 1.0
    assert summary["other"] == 0.5
    assert summary["other_entities"] == {"Afterheat coil": 0.5}
    assert summary["unaccounted"] == 4.5
    assert summary["share_percent"] == pytest.approx(56.25, abs=0.06)
    assert summary["average_w"] == 2250
    assert not summary["estimate_exceeds_meter"]
    shares = {part["key"]: part["share_percent"] for part in summary["breakdown"]}
    assert shares["unaccounted"] == pytest.approx(56.25, abs=0.06)


def test_estimate_above_the_meter_gives_zero_and_a_flag():
    balance = HeatBalance(hot_water=True)
    run(balance, T0, 120, total=1000.0, radiators=1200.0, hot_water=300.0)
    summary = balance.summary(T0 + 2 * HOUR)
    assert summary["unaccounted"] == 0.0
    assert summary["estimate_exceeds_meter"] is True
    assert summary["estimate_excess_kwh"] == pytest.approx(1.0)
    assert summary["average_w"] == 0


def test_a_momentary_excess_does_not_matter_when_the_energies_fit():
    balance = HeatBalance()
    run(balance, T0, 60, total=1000.0, radiators=1500.0)
    run(balance, T0 + HOUR, 60, total=1000.0, radiators=100.0)
    summary = balance.summary(T0 + 2 * HOUR)
    assert summary["radiators"] == pytest.approx(1.6)
    assert summary["unaccounted"] == pytest.approx(0.4)
    assert not summary["estimate_exceeds_meter"]


def test_rolling_24_hours_drops_old_energy_gradually():
    balance = HeatBalance()
    run(balance, T0, 60, total=1000.0, radiators=0.0)  # 1 kWh in the first hour
    run(balance, T0 + 24 * HOUR - 1800, 30, total=2000.0, radiators=0.0)
    now = T0 + 24 * HOUR
    # the first hour is exactly 24 h old: all of it is still inside
    assert balance._sum("total", now)[0] == pytest.approx(1.0 + 1.0, abs=0.01)
    # 30 minutes later half of the first hour has rolled out
    now = T0 + 24 * HOUR + 1800
    assert balance._sum("total", now)[0] == pytest.approx(0.5 + 1.0, abs=0.01)
    # an hour and a half later it is all gone
    now = T0 + 25 * HOUR
    assert balance._sum("total", now)[0] == pytest.approx(1.0, abs=0.01)
    balance.prune(now)
    assert T0 not in balance.buckets


def test_prune_keeps_the_last_day_and_the_running_hour():
    balance = HeatBalance()
    for hour in range(30):
        balance.add_sample(T0 + hour * HOUR, {"total": 1000.0, "radiators": 0.0})
        balance.add_sample(T0 + hour * HOUR + 60, {"total": 1000.0, "radiators": 0.0})
    now = T0 + 29 * HOUR + 120
    balance.prune(now)
    assert min(balance.buckets) == T0 + 5 * HOUR
    assert max(balance.buckets) == T0 + 29 * HOUR
    assert len(balance.buckets) == 25


def test_saved_buckets_survive_a_round_trip():
    balance = HeatBalance(["sensor.coil"], hot_water=True)
    run(
        balance,
        T0,
        90,
        total=3000.0,
        radiators=900.0,
        hot_water=200.0,
        **{"other:sensor.coil": 50.0},
    )
    saved = balance.to_dict("sig")
    saved = json.loads(json.dumps(saved))
    other = HeatBalance(["sensor.coil"], hot_water=True)
    other.restore(saved, "sig", T0 + 90 * 60)
    assert other.summary(T0 + 90 * 60) == balance.summary(T0 + 90 * 60)
    # a restored balance carries on without integrating across the restart gap
    other.add_sample(T0 + 90 * 60 + 600, {"total": 3000.0, "radiators": 0.0})
    assert other.summary(T0 + 100 * 60)["total"] == balance.summary(T0 + 90 * 60)["total"]


def test_saved_buckets_for_other_entities_are_discarded():
    balance = HeatBalance()
    run(balance, T0, 90, total=3000.0, radiators=900.0)
    saved = balance.to_dict("one")
    other = HeatBalance()
    other.restore(saved, "two", T0 + 90 * 60)
    assert other.buckets == {}
    other.restore({"signature": "one", "buckets": {"x": {"total": [1]}, "5": "no"}}, "one", T0)
    assert other.buckets == {}


async def test_sensors_follow_the_configured_entities(hass: HomeAssistant, freezer) -> None:
    set_weather(hass)
    set_climate(hass, 100)
    hass.states.async_set("sensor.heat_meter_power", "3", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.hot_water_power", "400", {"unit_of_measurement": "W"})
    hass.states.async_set(
        "sensor.afterheat_power",
        "200",
        {"unit_of_measurement": "W", "friendly_name": "Afterheat coil"},
    )
    entry = await setup_entry(
        hass,
        heat_total_power_entity="sensor.heat_meter_power",
        heat_hot_water_power_entity="sensor.hot_water_power",
        heat_other_power_entities=["sensor.afterheat_power"],
    )
    registry = er.async_get(hass)

    def sensor(part):
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_heat_balance_{part}"
        )
        assert entity_id, part
        return hass.states.get(entity_id)

    assert sensor("unaccounted").state == "unknown"
    for _ in range(70):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    hours = sensor("total").attributes["coverage_hours"]
    assert 1.0 < hours < 1.3
    assert float(sensor("total").state) == pytest.approx(3.0 * hours, abs=0.02)
    assert float(sensor("hot_water").state) == pytest.approx(0.4 * hours, abs=0.02)
    assert float(sensor("other").state) == pytest.approx(0.2 * hours, abs=0.02)
    entities = sensor("other").attributes["entities"]
    assert list(entities) == ["Afterheat coil"]
    assert entities["Afterheat coil"] == pytest.approx(0.2 * hours, abs=0.02)
    radiators = float(sensor("radiators").state)
    assert radiators > 0
    unaccounted = sensor("unaccounted")
    assert float(unaccounted.state) == pytest.approx(
        max(0.0, 3.0 * hours - radiators - 0.6 * hours), abs=0.05
    )
    assert unaccounted.attributes["unit_of_measurement"] == "kWh"
    assert unaccounted.attributes["state_class"] == "measurement"
    assert unaccounted.attributes["coverage_hours"] >= 1.0
    assert [part["key"] for part in unaccounted.attributes["breakdown"]][-1] == "unaccounted"

    # the running buckets are written to the store, also when Home Assistant stops
    runtime = hass.data[DOMAIN][entry.entry_id]
    saved = runtime._data_to_save()["heat_balance"]
    assert saved["buckets"]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(sensor("total").state) == pytest.approx(3.0 * hours, abs=0.05)


async def test_nothing_is_added_without_a_total(hass: HomeAssistant) -> None:
    set_weather(hass)
    set_climate(hass, 100)
    entry = await setup_entry(hass)
    registry = er.async_get(hass)
    unique_ids = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert not any("heat_balance" in unique_id for unique_id in unique_ids)
    assert "heat_balance" not in hass.data[DOMAIN][entry.entry_id]._data_to_save()
