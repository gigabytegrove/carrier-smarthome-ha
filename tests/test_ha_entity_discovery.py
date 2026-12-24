"""Stubbed Home Assistant platform lifecycle tests (not full HA runtime tests)."""
from __future__ import annotations

import asyncio
from enum import Enum, IntFlag
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch, AsyncMock

ROOT = Path(__file__).resolve().parents[1] / 'custom_components/carrier_smarthome'
PKG = 'ha_alpha3_simulator'


def module(name):
    m = types.ModuleType(name)
    return m


def load(name):
    fullname = f'{PKG}.{name}'
    spec = importlib.util.spec_from_file_location(fullname, ROOT / f'{name}.py')
    m = importlib.util.module_from_spec(spec)
    sys.modules[fullname] = m
    spec.loader.exec_module(m)
    return m


class HVACMode(str, Enum):
    OFF = 'off'
    HEAT = 'heat'
    COOL = 'cool'
    HEAT_COOL = 'heat_cool'
    FAN_ONLY = 'fan_only'


class ClimateEntityFeature(IntFlag):
    TARGET_TEMPERATURE = 1
    TARGET_TEMPERATURE_RANGE = 2
    TURN_ON = 4
    TURN_OFF = 8
    FAN_MODE = 16


class DummyCoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator


class DummyCoordinator:
    """Coordinator double that uses the real pending-command tracker."""
    last_update_success = True
    def __init__(self):
        self.optimistic = sys.modules[f'{PKG}.optimistic'].OptimisticControlTracker(self.update)
        self.confirmation = None
        self.data = {'serial-test': {'serial': 'serial-test', 'temp_unit_format': 'F', 'connection': {'isConnected': True}, 'zones': [{'index': 0}]}}
        self.callbacks = []
        self.client = None
        self.write_lock = asyncio.Lock()
        self.previous = {}
    def begin_control(self, serial, index, desired, requested=None):
        models = sys.modules[f'{PKG}.models']
        values = models.zone_values(models.get_zone(self.data[serial], index))
        return self.optimistic.begin(serial, index, desired, values, 1, requested=requested)
    def cancel_confirmation(self, serial, index):
        if self.confirmation is not None and not self.confirmation.done():
            self.confirmation.cancel()
    def track_confirmation(self, serial, index, task):
        self.confirmation = task
    async def confirmed(self):
        """Wait for the background readback and return its recorded outcome."""
        if self.confirmation is not None:
            await asyncio.wait_for(self.confirmation, timeout=2)
        return next(event['stage'] for event in reversed(self.optimistic.events)
                    if event['stage'] in ('verified', 'unconfirmed', 'reverted'))
    def last_non_off_mode(self, serial, index):
        return self.previous.get((serial, index))
    def async_add_listener(self, callback):
        self.callbacks.append(callback)
        return lambda: self.callbacks.remove(callback)
    def update(self):
        for callback in self.callbacks.copy():
            callback()


class DummyEntry:
    entry_id = 'test-entry'
    options = {}
    def __init__(self):
        self.unloads = []
    def async_on_unload(self, callback):
        self.unloads.append(callback)


class EntityDiscoveryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stubs = {}
        for name in ['homeassistant', 'homeassistant.components', 'homeassistant.components.climate',
                     'homeassistant.components.sensor', 'homeassistant.components.binary_sensor',
                     'homeassistant.const', 'homeassistant.exceptions', 'homeassistant.helpers',
                     'homeassistant.helpers.update_coordinator', 'homeassistant.helpers.entity', PKG]:
            stubs[name] = module(name)
        stubs[PKG].__path__ = [str(ROOT)]
        climate = stubs['homeassistant.components.climate']
        climate.ClimateEntity = type('ClimateEntity', (), {})
        climate.ClimateEntityFeature = ClimateEntityFeature
        climate.HVACMode = HVACMode
        sensor = stubs['homeassistant.components.sensor']
        sensor.SensorEntity = type('SensorEntity', (), {})
        sensor.SensorStateClass = types.SimpleNamespace(MEASUREMENT='measurement')
        sensor.SensorDeviceClass = types.SimpleNamespace(HUMIDITY='humidity', TEMPERATURE='temperature')
        binary = stubs['homeassistant.components.binary_sensor']
        binary.BinarySensorEntity = type('BinarySensorEntity', (), {})
        binary.BinarySensorDeviceClass = types.SimpleNamespace(CONNECTIVITY='connectivity')
        stubs['homeassistant.const'].PERCENTAGE = '%'
        stubs['homeassistant.exceptions'].HomeAssistantError = type('HomeAssistantError', (Exception,), {})
        stubs['homeassistant.helpers.update_coordinator'].CoordinatorEntity = DummyCoordinatorEntity
        stubs['homeassistant.helpers.entity'].EntityCategory = types.SimpleNamespace(DIAGNOSTIC='diagnostic')
        self.patch = patch.dict(sys.modules, stubs)
        self.patch.start()
        for m in ('const', 'models', 'api', 'optimistic', 'entity'):
            load(m)
        self.coordinator = DummyCoordinator()
        self.entry = DummyEntry()
        self.hass = types.SimpleNamespace(data={'carrier_smarthome': {self.entry.entry_id: self.coordinator}})

    async def asyncTearDown(self):
        self.patch.stop()
        for suffix in ('const', 'models', 'api', 'optimistic', 'entity', 'climate', 'sensor', 'binary_sensor', 'control'):
            sys.modules.pop(f'{PKG}.{suffix}', None)

    async def test_entities_added_for_new_device_only_once(self):
        for name, count_per_zone in [('climate', 1), ('sensor', 12), ('binary_sensor', 2)]:
            with self.subTest(platform=name):
                platform = load(name)
                self.coordinator = DummyCoordinator()
                self.entry = DummyEntry()
                self.hass.data['carrier_smarthome'][self.entry.entry_id] = self.coordinator
                created = []
                await platform.async_setup_entry(self.hass, self.entry, lambda es: created.extend(es))
                self.assertEqual(len(created), count_per_zone)
                self.coordinator.data['new-device'] = {'serial': 'new-device', 'zones': [{'index': 0}],
                                                        'connection': {'isConnected': False}}
                self.coordinator.update()
                self.assertEqual(len(created), 2*count_per_zone)
                self.coordinator.update()
                self.assertEqual(len(created), 2*count_per_zone)
                for unload in self.entry.unloads:
                    unload()
                self.assertEqual(len(self.coordinator.callbacks), 0)

    async def test_api_health_reports_failed_poll_instead_of_unavailable(self):
        binary = load('binary_sensor')
        items = []
        await binary.async_setup_entry(self.hass, self.entry, lambda entities: items.extend(entities))
        api = next(e for e in items if isinstance(e, binary.CarrierApiReadable))
        self.assertTrue(api.available)
        self.assertTrue(api.is_on)
        self.coordinator.last_update_success = False
        self.assertTrue(api.available)
        self.assertFalse(api.is_on)
        self.assertTrue(items[0].available is False)  # device status is unknown during failed poll

    async def test_last_cloud_reported_survives_poll_failure_but_live_does_not(self):
        sensors = load('sensor')
        self.hass.config = types.SimpleNamespace(units=types.SimpleNamespace(temperature_unit='°F'))
        self.coordinator.data['serial-test']['zones'][0].update({'rt':74,'rh':46})
        items = []
        await sensors.async_setup_entry(self.hass, self.entry, lambda entities: items.extend(entities))
        cached = next(e for e in items if isinstance(e, sensors.CarrierLastReportedSensor) and e.key == 'temperature')
        live = next(e for e in items if isinstance(e, sensors.CarrierSensor) and e.key == 'humidity')
        self.coordinator.last_update_success = False
        self.assertTrue(cached.available)
        self.assertFalse(live.available)
        self.assertFalse(cached.extra_state_attributes['cloud_poll_succeeded'])

    async def test_offline_last_reported_diagnostics_do_not_get_temperature_units(self):
        sensor = load('sensor')
        self.hass.config = types.SimpleNamespace(units=types.SimpleNamespace(temperature_unit='°F'))
        self.coordinator.data['serial-test']['temp_unit_format'] = 'F'
        self.coordinator.data['serial-test']['connection']['isConnected'] = False
        zone = self.coordinator.data['serial-test']['zones'][0]
        zone.update({'mode': 'off', 'stage_status': 'idle', 'fan_mode': 'auto',
                     'schedule_enabled': False, 'rt': 73, 'rh': 47,
                     'htsp': {'current': 70, 'max': 90}, 'clsp': {'current': 76, 'min': 62}})
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, lambda es: entities.extend(es))
        by_key = {obj.key: obj for obj in entities if isinstance(obj, sensor.CarrierLastReportedSensor)}
        self.assertEqual(by_key['mode'].native_value, 'off')
        self.assertEqual(by_key['mode'].native_unit_of_measurement, None)
        self.assertEqual(by_key['fan_mode'].native_unit_of_measurement, None)
        self.assertEqual(by_key['schedule_enabled'].native_value, 'disabled')
        self.assertIsNone(by_key['schedule_enabled'].native_unit_of_measurement)
        self.assertEqual(by_key['temperature'].native_value, 73)
        self.assertEqual(by_key['heat_max']._attr_name, 'Max Heating Setpoint')
        self.assertEqual(by_key['cool_min']._attr_name, 'Min Cooling Setpoint')
        self.assertEqual(by_key['heat_setpoint']._attr_name, 'Heating Setpoint')
        self.assertEqual(by_key['cool_setpoint']._attr_name, 'Cooling Setpoint')
        self.assertEqual(by_key['fan_mode']._attr_name, 'Fan Mode')
        self.assertEqual(by_key['heat_max'].native_value, 90)
        self.assertEqual(by_key['cool_min'].native_value, 62)
        self.assertEqual(by_key['heat_max']._attr_unique_id,
                         'serial-test_zone_0_last_cloud_reported_heat_max')
        self.assertNotIn('stage_status', by_key)
        self.assertNotIn('current_scene', by_key)
        self.assertEqual(by_key['heat_max'].extra_state_attributes['value_source'],
                         'last_carrier_cloud_report')
        self.assertEqual(by_key['heat_max'].extra_state_attributes['value_freshness'],
                         'unverified_may_be_stale')
        self.assertEqual(by_key['temperature'].native_unit_of_measurement, '°F')
        self.assertTrue(by_key['temperature'].available)
        self.assertFalse(entities[0].available)  # live humidity remains unavailable

    async def test_offline_climate_unavailable(self):
        cl = load('climate')
        entities = []
        await cl.async_setup_entry(self.hass, self.entry, lambda es: entities.extend(es))
        self.assertTrue(entities[0].available)
        self.coordinator.data['serial-test']['connection']['isConnected'] = False
        self.assertFalse(entities[0].available)
        # A successful cloud poll alone does not re-enable the live climate.
        self.coordinator.data['serial-test']['connection']['isConnected'] = True
        self.assertTrue(entities[0].available)
        self.coordinator.last_update_success = False
        self.assertFalse(entities[0].available)

    async def test_all_modes_visible_even_when_legacy_options_disabled(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.assertEqual(len(units), 1)
        self.entry.options = {'enable_control': False, 'enable_fan_control': False,
                              'enable_setpoint_control': False, 'power_on_mode': 'unset'}
        unit = units[0]
        self.assertEqual(unit.hvac_modes, [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL,
                                          HVACMode.HEAT_COOL, HVACMode.FAN_ONLY])
        self.assertEqual(unit.fan_modes, ['auto', 'on'])
        self.assertTrue(unit.supported_features & ClimateEntityFeature.FAN_MODE)
        self.assertTrue(unit.supported_features & ClimateEntityFeature.TURN_OFF)
        self.assertFalse(unit.supported_features & ClimateEntityFeature.TURN_ON)
        self.assertEqual(unit._attr_unique_id, 'serial-test_zone_0_climate')

    async def test_select_cool_off_without_options_one_mutation_each(self):
        climate = load('climate')
        controls = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: controls.extend(es))
        unit = controls[0]
        state = self.coordinator.data['serial-test']['zones'][0]
        state.update({'mode': 'off', 'htsp': {'current': 70}, 'clsp': {'current': 76}})
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        async def refresh():
            if self.coordinator.client.async_update_zone.await_count:
                state['mode'] = self.coordinator.client.async_update_zone.await_args.kwargs['mode']
        self.coordinator.async_refresh = refresh
        await unit.async_set_hvac_mode(HVACMode.COOL)
        self.assertEqual(unit.hvac_mode, HVACMode.COOL)
        self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='cool')
        await unit.async_set_hvac_mode(HVACMode.COOL)
        self.assertEqual(self.coordinator.client.async_update_zone.await_count, 1)
        await unit.async_turn_off()
        self.assertEqual(unit.hvac_mode, HVACMode.OFF)
        self.assertEqual(self.coordinator.client.async_update_zone.await_count, 2)

    async def test_on_restores_only_observed_mode_not_guessed(self):
        climate = load('climate')
        controls = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: controls.extend(es))
        unit = controls[0]
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'off'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        with self.assertRaisesRegex(Exception, 'Choose Heat'):
            await unit.async_turn_on()
        self.coordinator.client.async_update_zone.assert_not_awaited()
        self.coordinator.previous[('serial-test', 0)] = 'heat'
        self.assertTrue(unit.supported_features & ClimateEntityFeature.TURN_ON)
        async def refresh():
            if self.coordinator.client.async_update_zone.await_count:
                state['mode'] = 'heat'
        self.coordinator.async_refresh = refresh
        await unit.async_turn_on()
        self.assertEqual(unit.hvac_mode, HVACMode.HEAT)
        self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='heat')

    async def test_offline_and_failed_poll_block_all_commands(self):
        climate = load('climate')
        controls = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: controls.extend(es))
        unit = controls[0]
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        self.coordinator.data['serial-test']['connection']['isConnected'] = False
        self.assertFalse(unit.available)
        with self.assertRaisesRegex(Exception, 'disconnected'):
            await unit.async_set_hvac_mode(HVACMode.COOL)
        with self.assertRaisesRegex(Exception, 'disconnected'):
            await unit.async_set_fan_mode('on')
        self.coordinator.data['serial-test']['connection']['isConnected'] = True
        self.coordinator.last_update_success = False
        self.assertFalse(unit.available)
        with self.assertRaisesRegex(Exception, 'unavailable'):
            await unit.async_set_hvac_mode(HVACMode.HEAT)
        self.coordinator.client.async_update_zone.assert_not_awaited()

    async def test_fresh_poll_offline_preflight_fails_closed(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        async def refresh():
            self.coordinator.data['serial-test']['connection']['isConnected'] = False
        self.coordinator.async_refresh = refresh
        with self.assertRaisesRegex(Exception, 'disconnected'):
            await units[0].async_set_hvac_mode(HVACMode.COOL)
        self.coordinator.client.async_update_zone.assert_not_awaited()

    async def test_mutation_not_repeated_when_cloud_does_not_confirm(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.coordinator.data['serial-test']['zones'][0]['mode'] = 'off'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        self.coordinator.async_refresh = AsyncMock()
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.COOL)
            self.assertEqual(await self.coordinator.confirmed(), 'unconfirmed')
        self.assertEqual(units[0].hvac_mode, HVACMode.OFF)
        self.coordinator.client.async_update_zone.assert_awaited_once()
        self.assertEqual(self.coordinator.async_refresh.await_count, 10)

    async def test_fan_auto_on_in_climate_no_extra_select(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state.update({'mode': 'cool', 'fan_mode': 'auto'})
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        async def refresh():
            if self.coordinator.client.async_update_zone.await_count:
                state['fan_mode'] = self.coordinator.client.async_update_zone.await_args.kwargs['fan']
        self.coordinator.async_refresh = refresh
        await units[0].async_set_fan_mode('on')
        self.assertEqual(units[0].fan_mode, 'on')
        self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, fan='on')
        with self.assertRaisesRegex(Exception, 'Circulate'):
            await units[0].async_set_fan_mode('circulate')

    async def test_cool_target_without_options_and_fresh_limit(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state.update({'mode': 'cool', 'htsp': {'current': 70, 'max': 85},
                      'clsp': {'current': 76, 'min': 60}})
        self.assertTrue(units[0].supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        async def refresh():
            if self.coordinator.client.async_update_zone.await_count:
                state['clsp']['current'] = self.coordinator.client.async_update_zone.await_args.kwargs['cool']
        self.coordinator.async_refresh = refresh
        await units[0].async_set_temperature(temperature=75)
        self.coordinator.client.async_update_zone.assert_awaited_once_with(
            'serial-test', 0, heat=70, cool=75)
        self.assertEqual(await self.coordinator.confirmed(), 'verified')
        state['clsp']['min'] = 74
        with self.assertRaisesRegex(Exception, 'current Carrier limit'):
            await units[0].async_set_temperature(temperature=73)
        self.assertEqual(self.coordinator.client.async_update_zone.await_count, 1)

    async def test_nan_setpoint_blocked_at_preflight(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.coordinator.data['serial-test']['zones'][0].update({
            'mode': 'heat', 'htsp': {'current': 70}, 'clsp': {'current': 76}})
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        self.coordinator.async_refresh = AsyncMock()
        with self.assertRaisesRegex(Exception, 'Invalid'):
            await units[0].async_set_temperature(temperature=float('nan'))
        self.coordinator.client.async_update_zone.assert_not_awaited()

    async def test_overlapping_mode_writes_are_serialized_and_latest_wins(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'off'
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        writes = []
        async def mutate(serial, index, *, mode):
            writes.append(mode)
            if len(writes) == 1:
                first_started.set()
                await release_first.wait()
            state['mode'] = mode
        self.coordinator.client = types.SimpleNamespace(async_update_zone=mutate)
        self.coordinator.async_refresh = AsyncMock()
        one = asyncio.create_task(units[0].async_set_hvac_mode(HVACMode.COOL))
        await asyncio.wait_for(first_started.wait(), timeout=2)
        two = asyncio.create_task(units[0].async_set_hvac_mode(HVACMode.HEAT))
        await asyncio.sleep(0)
        self.assertEqual(writes, ['cool'])
        release_first.set()
        await one
        await two
        self.assertEqual(writes, ['cool', 'heat'])
        self.assertEqual(state['mode'], 'heat')
        self.coordinator.confirmation.cancel()

    async def test_delayed_carrier_propagation_confirms_after_multiple_real_polls(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'off'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        seen = []
        async def forced_refresh():
            seen.append(len(seen) + 1)
            # The initial forced read is preflight. The successful mutation
            # arrives only after several subsequent readbacks (cloud latency).
            if len(seen) == 6:
                state['mode'] = 'cool'
        self.coordinator.async_refresh = forced_refresh
        # A stubbed debounced refresh would NOT update state; using it would
        # recreate the previous false-negative HA error.
        self.coordinator.async_request_refresh = AsyncMock(side_effect=AssertionError(
            'Debounced refresh must not be used in command confirmation'))
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            await units[0].async_set_hvac_mode(HVACMode.COOL)
            self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.assertEqual(state['mode'], 'cool')
        self.assertEqual(len(seen), 6)
        self.assertEqual(sleep.await_count, 4)
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='cool')
        self.coordinator.async_request_refresh.assert_not_awaited()

    async def test_transient_failed_confirmation_recovers_without_second_write(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'off'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        attempts = 0
        async def forced_refresh():
            nonlocal attempts
            attempts += 1
            if attempts == 3:
                raise TimeoutError('transient cloud read timeout')
            if attempts == 5:
                state['mode'] = 'heat'
        self.coordinator.async_refresh = forced_refresh
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.HEAT)
            self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.assertEqual(attempts, 5)
        self.coordinator.client.async_update_zone.assert_awaited_once()

    async def test_confirmation_rate_limit_stops_polling_without_repeating_write(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.coordinator.data['serial-test']['zones'][0]['mode'] = 'off'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        attempts = 0
        async def forced_refresh():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                self.coordinator.last_exception = TimeoutError("Simulated 429")
                self.coordinator.last_exception.retry_after = 120
                raise TimeoutError('simulated rate limit')
        self.coordinator.async_refresh = forced_refresh
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.COOL)
            self.assertEqual(await self.coordinator.confirmed(), 'unconfirmed')
        self.assertIn('verification_rate_limited',
                      [event['stage'] for event in self.coordinator.optimistic.events])
        self.coordinator.client.async_update_zone.assert_awaited_once()
        self.assertEqual(attempts, 2)


    async def test_cool_to_off_eventually_updates_without_repeating_mutation(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'cool'
        self.coordinator.client = types.SimpleNamespace(async_update_zone=AsyncMock())
        poll_count = 0
        async def refresh():
            nonlocal poll_count
            poll_count += 1
            if poll_count == 7:
                state['mode'] = 'off'
        self.coordinator.async_refresh = refresh
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.OFF)
            self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='off')
        self.assertEqual(state['mode'], 'off')
        self.assertEqual(poll_count, 7)

    async def test_detail_only_confirmation_publishes_observed_mode_to_ha(self):
        climate = load('climate')
        control = load('control')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'cool'  # Listing has not converged yet.
        self.coordinator.client = types.SimpleNamespace(
            async_update_zone=AsyncMock(),
            async_get_system_detail=AsyncMock(return_value={
                'serial': 'serial-test', 'connection': {'isConnected': True},
                'zones': [{'index': 0, 'mode': 'off'}],
            }),
        )
        self.coordinator.async_refresh = AsyncMock()  # Forced reads still stale.
        # Real CarrierCoordinator is tested separately for its publish logic.
        self.coordinator.publish_verified_detail = lambda serial, index, detail, desired: (
            state.update({'mode': desired['mode']}) or True
        )
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.OFF)
            self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.assertEqual(state['mode'], 'off')
        self.assertEqual(self.coordinator.async_refresh.await_count, 1)  # detail-first success saves one list read
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='off')
        self.coordinator.client.async_get_system_detail.assert_awaited_once_with('serial-test')

    async def test_detail_mismatch_prevents_stale_noop_for_explicit_off_request(self):
        climate = load('climate')
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        state = self.coordinator.data['serial-test']['zones'][0]
        state['mode'] = 'off'  # cloud summary stale but accepted off action requested
        async def detail(serial):
            return {'serial': serial, 'connection': {'isConnected': True},
                    'zones': [{'index': 0, 'mode': 'cool'}]}
        self.coordinator.client = types.SimpleNamespace(
            async_update_zone=AsyncMock(), async_get_system_detail=detail)
        self.coordinator.async_refresh = AsyncMock()
        # The requested action is sent once; delayed summary will not claim it
        # verified, since the test detail always reports Cool.
        control = load('control')
        with patch.object(control.asyncio, 'sleep', new_callable=AsyncMock):
            await units[0].async_set_hvac_mode(HVACMode.OFF)
            self.assertEqual(await self.coordinator.confirmed(), 'unconfirmed')
        self.coordinator.client.async_update_zone.assert_awaited_once_with('serial-test', 0, mode='off')

    async def _thermostat(self, mode, heat, cool):
        climate = load('climate')
        load('control').READBACK_DELAYS = (0,)
        units = []
        await climate.async_setup_entry(self.hass, self.entry, lambda es: units.extend(es))
        self.hass.config = types.SimpleNamespace(units=types.SimpleNamespace(temperature_unit='°F'))
        units[0].hass = self.hass
        system = self.coordinator.data['serial-test']
        system['temp_unit_format'] = 'F'
        state = system['zones'][0]
        state.update({'mode': mode, 'fan_mode': 'auto',
                      'htsp': {'current': heat, 'max': 90}, 'clsp': {'current': cool, 'min': 50}})
        writes = []
        async def mutate(serial, index, **change):
            writes.append(change)
            state['mode'] = change.get('mode', state['mode'])
            if 'heat' in change:
                state['htsp']['current'], state['clsp']['current'] = change['heat'], change['cool']
        self.coordinator.client = types.SimpleNamespace(async_update_zone=mutate)
        self.coordinator.async_refresh = AsyncMock()
        return units[0], state, writes

    async def test_temperature_with_mode_changes_that_modes_target(self):
        unit, state, writes = await self._thermostat('cool', 66, 76)
        await unit.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=68)
        # The new target is set before the equipment changes mode, and the
        # cooling target the caller did not mention is left alone.
        self.assertEqual(writes, [{'heat': 68, 'cool': 76}, {'mode': 'heat'}])
        self.assertEqual(await self.coordinator.confirmed(), 'verified')
        self.assertEqual(unit.hvac_mode, HVACMode.HEAT)
        self.assertEqual(unit.target_temperature, 68)

    async def test_temperature_with_the_current_mode_sends_no_mode_change(self):
        unit, state, writes = await self._thermostat('cool', 66, 76)
        await unit.async_set_temperature(hvac_mode=HVACMode.COOL, temperature=74)
        self.assertEqual(writes, [{'heat': 66, 'cool': 74}])
        await self.coordinator.confirmed()

    async def test_temperature_with_off_is_refused_before_any_write(self):
        unit, state, writes = await self._thermostat('cool', 66, 76)
        with self.assertRaisesRegex(Exception, 'Select Heat'):
            await unit.async_set_temperature(hvac_mode=HVACMode.OFF, temperature=74)
        self.assertEqual(writes, [])

    async def test_heat_target_moves_the_cool_target_out_of_the_way(self):
        unit, state, writes = await self._thermostat('heat', 68, 72)
        await unit.async_set_temperature(temperature=73)
        self.assertEqual(writes, [{'heat': 73, 'cool': 75}])
        await self.coordinator.confirmed()

    async def test_cool_target_moves_the_heat_target_out_of_the_way(self):
        unit, state, writes = await self._thermostat('cool', 70, 76)
        await unit.async_set_temperature(temperature=68)
        self.assertEqual(writes, [{'heat': 66, 'cool': 68}])
        await self.coordinator.confirmed()

    async def test_crossed_range_is_still_refused(self):
        unit, state, writes = await self._thermostat('auto', 66, 76)
        with self.assertRaisesRegex(Exception, 'Invalid heating/cooling'):
            await unit.async_set_temperature(target_temp_low=75, target_temp_high=70)
        self.assertEqual(writes, [])


if __name__ == '__main__':
    unittest.main()
