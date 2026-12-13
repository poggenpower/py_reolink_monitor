from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from xml.etree import ElementTree as XML

import pytest

from reolink_monitor import monitor as monitor_module
from reolink_monitor.config import AppConfig, CameraConfig, MqttConfig
from reolink_monitor.monitor import (
    _FILE_INFO_PAGE_SIZE,
    BatteryMonitor,
    RecentRecording,
)


class FakePublisher:
    def __init__(self):
        self.messages: list[tuple[str, str, bool]] = []

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        self.messages.append((topic, payload, retain))


class FakeHost:
    def __init__(
        self,
        *,
        percentage: int | None = 76,
        status: int = 1,
        fail: bool = False,
        pages: list[str] | None = None,
        error: Exception | None = None,
        model: str = "RLC-810A",
    ):
        self.percentage = percentage
        self.status = status
        self.fail = fail
        self.model = model
        self.logged_out = False
        self.baichuan = FakeBaichuan(pages=pages, error=error)

    async def get_host_data(self):
        if self.fail:
            raise ConnectionError("camera unreachable")

    async def get_states(self):
        return None

    def battery_percentage(self, channel):
        assert channel == 0
        return self.percentage

    def battery_status(self, channel):
        assert channel == 0
        return self.status

    def timezone(self):
        return UTC

    def camera_uid(self, channel):
        assert channel == 0
        return "CAMERA_UID_0"

    def camera_model(self, channel):
        assert channel == 0
        return self.model

    def camera_hardware_version(self, channel):
        assert channel == 0
        return "IPC_5MP"

    def camera_sw_version(self, channel):
        assert channel == 0
        return "v3.1.0.1234_2026110501"

    async def logout(self):
        self.logged_out = True


class FakeBaichuan:
    def __init__(self, pages=None, error=None, clock_response=None):
        self.pages = list(pages or [])
        self.error = error
        self.clock_response = clock_response
        self.commands: list[tuple[int, str]] = []
        self._connection = None

    async def send(self, cmd_id, body=""):
        self.commands.append((cmd_id, body))
        if self.error:
            raise self.error
        if cmd_id == 104:
            return self.clock_response or camera_clock_response(
                datetime.now(UTC).replace(tzinfo=None)
            )
        if cmd_id == 14:
            return "<body><FileInfoList><FileInfo><handle>search-1</handle></FileInfo></FileInfoList></body>"
        if cmd_id == 15:
            if self.pages:
                return self.pages.pop(0)
            return "<body><FileInfoList /></body>"
        return "<body />"


class FakeUdpConnection:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


def file_info_page(recordings):
    root = XML.Element("body")
    file_info_list = XML.SubElement(root, "FileInfoList", version="1.1")
    for recording in recordings:
        file_info = XML.SubElement(file_info_list, "FileInfo")
        XML.SubElement(file_info, "Id").text = recording.file_name
        XML.SubElement(file_info, "recordType").text = recording.trigger
        for tag, value in (("startTime", recording.start_time), ("endTime", recording.end_time)):
            time_element = XML.SubElement(file_info, tag)
            for field, field_value in (
                ("year", value.year),
                ("month", value.month),
                ("day", value.day),
                ("hour", value.hour),
                ("minute", value.minute),
                ("second", value.second),
            ):
                XML.SubElement(time_element, field).text = str(field_value)
    return XML.tostring(root, encoding="unicode")


def camera_clock_response(device_time, timezone_setting="0"):
    root = XML.Element("body")
    system_general = XML.SubElement(root, "SystemGeneral")
    XML.SubElement(system_general, "timeZone").text = timezone_setting
    for field in ("year", "month", "day", "hour", "minute", "second"):
        XML.SubElement(system_general, field).text = str(getattr(device_time, field))
    return XML.tostring(root, encoding="unicode")


def configured_monitor(host: FakeHost) -> tuple[BatteryMonitor, FakePublisher]:
    config = AppConfig(
        mqtt=MqttConfig(host="localhost"),
        cameras=(
            CameraConfig(
                name="Garden",
                host="192.0.2.10",
                username="admin",
                password="x",
                retry_attempts=1,
            ),
        ),
    )
    publisher = FakePublisher()
    fake_host = host

    def host_factory(
        host: str,
        username: str,
        password: str,
        *,
        port: int,
    ) -> FakeHost:
        assert (host, username, password, port) == (
            "192.0.2.10",
            "admin",
            "x",
            9000,
        )
        return fake_host

    monitor = BatteryMonitor(
        config,
        publisher,
        host_factory=host_factory,
    )
    return monitor, publisher


@pytest.mark.asyncio
async def test_installed_package_supports_udp_port_and_wake():
    from reolink_aio.api import Host
    from reolink_aio.enums import ConnectionEnum

    host = Host(
        "192.0.2.10", "admin", "x", uid="CAMERA_UID", bc_only=True,
        bc_connection=ConnectionEnum.udp, bc_udp_local_port=44230,
    )
    try:
        assert host.baichuan.udp_local_port == 44230
        assert callable(host.wake_udp_camera)
    finally:
        await host.logout()


@pytest.mark.asyncio
async def test_udp_host_receives_fixed_port_and_wakes_before_login():
    from reolink_aio.enums import ConnectionEnum

    events = []
    hosts = []

    class WakeHost(FakeHost):
        async def wake_udp_camera(self):
            events.append("wake")
            return object()

        async def get_host_data(self):
            events.append("login")

    def factory(host, username, password, *, port, **kwargs):
        hosts.append(kwargs)
        return WakeHost()

    monitor, _ = configured_monitor(FakeHost())
    monitor._host_factory = factory
    for local_port in (44230, 44231):
        camera = CameraConfig(
            name="Garden", host="192.0.2.10", username="admin", password="x",
            uid="CAMERA_UID", use_udp=True, udp_local_port=local_port, retry_attempts=1,
        )
        await monitor._connect_camera(camera)

    assert [host["bc_udp_local_port"] for host in hosts] == [44230, 44231]
    assert all(host["bc_connection"] == ConnectionEnum.udp for host in hosts)
    assert all(host["bc_only"] and host["uid"] == "CAMERA_UID" for host in hosts)
    assert events == ["wake", "login", "wake", "login"]


@pytest.mark.asyncio
@pytest.mark.parametrize("uid,wake_reply", [(None, None), ("CAMERA_UID", None)])
async def test_udp_connects_when_wake_is_skipped_or_unanswered(uid, wake_reply):
    events = []

    class WakeHost(FakeHost):
        async def wake_udp_camera(self):
            events.append("wake")
            return wake_reply

        async def get_host_data(self):
            events.append("login")

    monitor, _ = configured_monitor(FakeHost())
    monitor._host_factory = lambda *args, **kwargs: WakeHost()
    camera = CameraConfig(
        name="Garden", host="192.0.2.10", username="admin", password="x",
        uid=uid, use_udp=True, retry_attempts=1,
    )
    await monitor._connect_camera(camera)
    assert events == (["wake", "login"] if uid else ["login"])


@pytest.mark.asyncio
async def test_udp_rejects_factory_without_fixed_port_support():
    monitor, _ = configured_monitor(FakeHost())
    camera = CameraConfig(
        name="Garden", host="192.0.2.10", username="admin", password="x",
        use_udp=True, retry_attempts=1,
    )
    with pytest.raises(RuntimeError, match="does not support bc_udp_local_port"):
        await monitor._connect_camera(camera)


@pytest.mark.asyncio
async def test_wake_is_retried_after_error():
    events = []

    class WakeHost(FakeHost):
        async def wake_udp_camera(self):
            events.append("wake")
            if events == ["wake"]:
                raise OSError("port unavailable")
            return object()

        async def get_host_data(self):
            events.append("login")

    monitor, _ = configured_monitor(FakeHost())
    host = WakeHost()
    monitor._host_factory = lambda *args, **kwargs: host
    camera = CameraConfig(
        name="Garden", host="192.0.2.10", username="admin", password="x",
        uid="CAMERA_UID", use_udp=True, retry_attempts=2, retry_wait_seconds=0,
    )
    assert await monitor._connect_camera(camera) is host
    assert events == ["wake", "wake", "login"]


@pytest.mark.asyncio
async def test_failed_connection_closes_udp_socket_before_retry():
    host = FakeHost()
    connection = FakeUdpConnection()
    host.baichuan._connection = connection
    calls = 0

    async def get_host_data():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError()
        assert connection.closed

    host.get_host_data = get_host_data
    monitor, _ = configured_monitor(host)
    camera = monitor._config.cameras[0]
    camera = CameraConfig(
        name=camera.name,
        host=camera.host,
        username=camera.username,
        password=camera.password,
        port=camera.port,
        channel=camera.channel,
        retry_attempts=2,
        retry_wait_seconds=0,
    )

    connected_host = await monitor._connect_camera(camera)

    assert connected_host is host
    assert calls == 2
    assert connection.closed


@pytest.mark.asyncio
async def test_poll_publishes_camera_model_and_adds_it_to_ha_device():
    monitor, publisher = configured_monitor(FakeHost(model="RLC-810A"))
    monitor.publish_discovery()
    publisher.messages.clear()

    await monitor.poll_camera(monitor._config.cameras[0])

    assert ("reolink_monitor/camera/garden_ch0/state/model", "RLC-810A", False) in (
        publisher.messages
    )
    assert ("reolink_monitor/camera/garden_ch0/info/uid", "CAMERA_UID_0", False) in (
        publisher.messages
    )
    assert ("reolink_monitor/camera/garden_ch0/info/hardware_no", "IPC_5MP", False) in (
        publisher.messages
    )
    assert (
        "reolink_monitor/camera/garden_ch0/info/firmware_version",
        "v3.1.0.1234_2026110501",
        False,
    ) in publisher.messages
    garden_devices = [
        json.loads(payload)["device"]
        for topic, payload, retained in publisher.messages
        if topic.startswith("homeassistant/") and retained
    ]
    assert garden_devices
    assert all(device["model"] == "RLC-810A" for device in garden_devices)


@pytest.mark.asyncio
async def test_unknown_camera_model_publishes_unknown_without_republishing_discovery():
    monitor, publisher = configured_monitor(FakeHost(model="Unknown"))
    monitor.publish_discovery()
    publisher.messages.clear()

    await monitor.poll_camera(monitor._config.cameras[0])

    assert ("reolink_monitor/camera/garden_ch0/state/model", "unknown", False) in (
        publisher.messages
    )
    assert not any(topic.startswith("homeassistant/") for topic, _, _ in publisher.messages)


@pytest.mark.asyncio
async def test_camera_model_discovery_is_not_republished_when_unchanged():
    monitor, publisher = configured_monitor(FakeHost(model="RLC-810A"))
    monitor.publish_discovery()
    await monitor.poll_camera(monitor._config.cameras[0])
    publisher.messages.clear()

    await monitor.poll_camera(monitor._config.cameras[0])

    assert ("reolink_monitor/camera/garden_ch0/state/model", "RLC-810A", False) in (
        publisher.messages
    )
    assert not any(topic.startswith("homeassistant/") for topic, _, _ in publisher.messages)


@pytest.mark.asyncio
async def test_poll_publishes_battery_and_charging_status_and_logs_out():
    host = FakeHost()
    monitor, publisher = configured_monitor(host)

    await monitor.poll_camera(monitor._config.cameras[0])

    messages = {topic.rsplit("/", 1)[-1]: payload for topic, payload, _ in publisher.messages}
    assert messages["battery"] == "76"
    assert messages["battery_status"] == "charging"
    assert messages["recent_recordings"] == "0"
    assert messages["attributes"] == '{"recordings": []}'
    scraped_at = datetime.fromisoformat(messages["scraped_at_iso"])
    assert scraped_at.tzinfo is not None
    assert scraped_at.utcoffset() == datetime.now().astimezone().utcoffset()
    assert int(scraped_at.timestamp()) == int(messages["scraped_at_unix"])
    assert any(
        topic == "reolink_monitor/camera/garden_ch0/state/clock_offset"
        and not retained
        for topic, _, retained in publisher.messages
    )
    commands = host.baichuan.commands
    assert [cmd_id for cmd_id, _ in commands[:4]] == [104, 14, 15, 16]
    assert [cmd_id for cmd_id, _ in commands[-3:]] == [14, 15, 16]
    assert commands.count((104, "")) == 1
    open_query = XML.fromstring(host.baichuan.commands[1][1]).find(".//FileInfo")
    assert open_query is not None
    assert open_query.findtext("uid") == "CAMERA"
    assert open_query.findtext("channelId") == "0"
    assert open_query.findtext("streamType") == "mainStream"
    assert len(open_query.findall("./fileRecordType/i")) > 10
    assert XML.fromstring(host.baichuan.commands[2][1]).findtext(".//handle") == "search-1"
    assert XML.fromstring(host.baichuan.commands[3][1]).findtext(".//handle") == "search-1"
    assert host.logged_out


@pytest.mark.asyncio
async def test_cached_camera_clock_offsets_recording_window_and_is_published(monkeypatch):
    device_time = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    host = FakeHost()
    host.baichuan.clock_response = camera_clock_response(device_time, "3600")
    monitor, publisher = configured_monitor(host)
    windows = []

    async def search(_host, _camera, start, end):
        windows.append((start, end))
        return []

    monkeypatch.setattr(monitor_module, "_search_file_info_recordings", search)
    camera = monitor._config.cameras[0]
    await monitor.poll_camera(camera)
    await monitor.poll_camera(camera)

    assert len(windows) == 2
    assert windows[0][1].utcoffset() == timedelta(hours=1)
    assert windows[1][1].utcoffset() == timedelta(hours=1)
    assert abs(
        (
            windows[0][1].replace(tzinfo=None)
            - timedelta(minutes=5)
            - device_time
        ).total_seconds()
    ) < 60
    assert host.baichuan.commands.count((104, "")) == 1

    clock_message = next(
        payload
        for topic, payload, retained in publisher.messages
        if topic == "reolink_monitor/camera/garden_ch0/state/clock_offset/attributes"
        and not retained
    )
    clock = json.loads(clock_message)
    assert clock["status"] == "available"
    assert clock["timezone_setting"] == "3600"
    assert datetime.fromisoformat(clock["camera_time"]).utcoffset() == timedelta(hours=1)
    assert datetime.fromisoformat(clock["server_time_utc"]).utcoffset() == timedelta(0)
    assert any(
        topic == "reolink_monitor/camera/garden_ch0/state/clock_offset"
        and payload == "3600"
        and not retained
        for topic, payload, retained in publisher.messages
    )


@pytest.mark.asyncio
async def test_one_time_lookback_is_used_for_recording_search(monkeypatch):
    monitor, _publisher = configured_monitor(FakeHost())
    camera = monitor._config.cameras[0]
    search_windows = []

    async def search(_host, _camera, start, end):
        search_windows.append(end - start)
        return []

    monkeypatch.setattr(monitor_module, "_search_file_info_recordings", search)
    monitor._one_time_lookback = 37
    await monitor._publish_recent_recordings(
        FakeHost(),
        camera,
        "reolink_monitor/garden_ch0",
        monitor._one_time_lookback,
    )

    assert search_windows == [timedelta(minutes=37)]


@pytest.mark.asyncio
async def test_recording_type_filter_limits_count_and_details(monkeypatch):
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=monitor._config.mqtt,
        cameras=monitor._config.cameras,
        recent_recordings_types=("vehicle", "animal", "person"),
    )
    now = datetime.now(UTC)
    recordings = [
        RecentRecording(
            file_name=f"{trigger}.mp4",
            start_time=now,
            end_time=now + timedelta(seconds=20),
            trigger=trigger,
        )
        for trigger in ("people", "vehicle", "dog_cat", "other", "people,other")
    ]

    async def search(*_args):
        return recordings

    monkeypatch.setattr(monitor_module, "_search_file_info_recordings", search)
    await monitor._publish_recent_recordings(
        FakeHost(),
        monitor._config.cameras[0],
        "reolink_monitor/camera/garden_ch0/state",
    )

    states = {topic.rsplit("/", 1)[-1]: payload for topic, payload, _ in publisher.messages}
    assert states["recent_recordings"] == "4"
    filtered = json.loads(states["attributes"])["recordings"]
    assert {recording["file_name"] for recording in filtered} == {
        "people.mp4",
        "vehicle.mp4",
        "dog_cat.mp4",
        "people,other.mp4",
    }


def test_one_time_lookback_requires_positive_integer():
    monitor, publisher = configured_monitor(FakeHost())
    monitor._one_time_lookback = 1440

    assert monitor._set_one_time_lookback("60") == 60
    assert monitor._one_time_lookback == 60
    assert publisher.messages[0] == (
        "reolink_monitor/bridge/onetime_lookback_minutes/state",
        "60",
        True,
    )
    assert monitor._set_one_time_lookback("1.5") is None
    assert monitor._one_time_lookback == 60
    assert monitor._set_one_time_lookback("0") is None
    assert monitor._set_one_time_lookback("525601") is None


def test_one_time_recording_types_publish_confirmed_state():
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=monitor._config.mqtt,
        cameras=monitor._config.cameras,
        recent_recordings_types=("person",),
    )
    monitor._one_time_recording_types = ("person",)

    assert monitor._set_one_time_recording_types("vehicle, animal,vehicle") == (
        "vehicle",
        "animal",
    )
    assert publisher.messages[-1] == (
        "reolink_monitor/bridge/onetime_recording_types/state",
        "vehicle,animal",
        True,
    )
    assert monitor._set_one_time_recording_types("unknown") is None
    assert monitor._one_time_recording_types == ("vehicle", "animal")
    assert publisher.messages[-1] == (
        "reolink_monitor/bridge/onetime_recording_types/state",
        "vehicle,animal",
        True,
    )
    assert monitor._set_one_time_recording_types("all") == ()
    assert publisher.messages[-1][1] == "all"


@pytest.mark.asyncio
async def test_set_commands_update_state_and_override_next_button_scrape():
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=monitor._config.mqtt,
        cameras=monitor._config.cameras,
        poll_interval_seconds=3600,
        recent_recordings_lookback_minutes=90,
        recent_recordings_types=("person",),
    )
    command_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    state_updates: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    scrape_arguments: asyncio.Queue[tuple[int | None, tuple[str, ...] | None]] = (
        asyncio.Queue()
    )
    original_publish = publisher.publish

    def publish(topic, payload, retain=True):
        original_publish(topic, payload, retain)
        if topic.endswith(
            ("/onetime_lookback_minutes/state", "/onetime_recording_types/state")
        ):
            state_updates.put_nowait((topic, payload))

    async def poll_all(lookback_minutes, recording_types):
        scrape_arguments.put_nowait((lookback_minutes, recording_types))
        return ()

    publisher.publish = publish
    monitor.poll_all = poll_all
    run_task = asyncio.create_task(monitor.run(command_queue))

    async def wait_for_state(topic, payload):
        while await asyncio.wait_for(state_updates.get(), timeout=1) != (topic, payload):
            continue

    try:
        assert await asyncio.wait_for(scrape_arguments.get(), timeout=1) == (
            90,
            ("person",),
        )
        command_queue.put_nowait(
            ("reolink_monitor/bridge/onetime_lookback_minutes/set", "60")
        )
        await wait_for_state(
            "reolink_monitor/bridge/onetime_lookback_minutes/state",
            "60",
        )
        command_queue.put_nowait(
            ("reolink_monitor/bridge/onetime_recording_types/set", "vehicle,animal")
        )
        await wait_for_state(
            "reolink_monitor/bridge/onetime_recording_types/state",
            "vehicle,animal",
        )
        command_queue.put_nowait(("reolink_monitor/bridge/scrape/trigger", "PRESS"))
        assert await asyncio.wait_for(scrape_arguments.get(), timeout=1) == (
            60,
            ("vehicle", "animal"),
        )
        await wait_for_state(
            "reolink_monitor/bridge/onetime_lookback_minutes/state",
            "90",
        )
        await wait_for_state(
            "reolink_monitor/bridge/onetime_recording_types/state",
            "person",
        )
    finally:
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task


@pytest.mark.asyncio
async def test_scrape_publishes_final_status_and_event(monkeypatch):
    monitor, publisher = configured_monitor(FakeHost())
    run = monitor_module.ScrapeRun(
        run_id="run-1",
        trigger="both",
        lookback_minutes=60,
        started_at=datetime.now().astimezone(),
    )

    async def poll_all(lookback_minutes, _recording_types):
        assert lookback_minutes == 60
        return ("Garden",)

    monkeypatch.setattr(monitor, "poll_all", poll_all)
    await monitor._run_scrape(run)

    messages = {topic: (payload, retained) for topic, payload, retained in publisher.messages}
    assert messages["reolink_monitor/bridge/scrape/state"] == ("failed", True)
    event, retained = messages["reolink_monitor/bridge/scrape/finished"]
    assert not retained
    result = json.loads(event)
    assert result["event_type"] == "failed"
    assert result["status"] == "failed"
    assert result["trigger"] == "both"
    assert result["run_id"] == "run-1"
    assert result["lookback_minutes"] == 60
    assert result["failed_cameras"] == ["Garden"]


@pytest.mark.asyncio
async def test_button_during_interval_marks_current_scrape_both_without_overlap(monkeypatch):
    monitor, publisher = configured_monitor(FakeHost())
    command_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    scrape_started = asyncio.Event()
    trigger_updated = asyncio.Event()
    scrape_finished = asyncio.Event()
    release_scrape = asyncio.Event()
    poll_count = 0
    original_publish = monitor._publish_scrape_status
    original_publisher_publish = publisher.publish

    def publish_status(status, attributes):
        original_publish(status, attributes)
        if status == "running" and attributes.get("trigger") == "both":
            trigger_updated.set()

    def publish(topic, payload, retain=True):
        original_publisher_publish(topic, payload, retain)
        if topic == "reolink_monitor/bridge/scrape/finished":
            scrape_finished.set()

    async def poll_all(_lookback_minutes, _recording_types):
        nonlocal poll_count
        poll_count += 1
        scrape_started.set()
        await release_scrape.wait()
        return ()

    monkeypatch.setattr(monitor, "_publish_scrape_status", publish_status)
    monkeypatch.setattr(publisher, "publish", publish)
    monkeypatch.setattr(monitor, "poll_all", poll_all)
    run_task = asyncio.create_task(monitor.run(command_queue))
    try:
        await asyncio.wait_for(scrape_started.wait(), timeout=1)
        command_queue.put_nowait(("reolink_monitor/bridge/scrape/trigger", "PRESS"))
        await asyncio.wait_for(trigger_updated.wait(), timeout=1)
        release_scrape.set()
        await asyncio.wait_for(scrape_finished.wait(), timeout=1)
    finally:
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

    event = next(
        json.loads(payload)
        for topic, payload, _retained in publisher.messages
        if topic == "reolink_monitor/bridge/scrape/finished"
    )
    assert poll_count == 1
    assert event["trigger"] == "both"


@pytest.mark.asyncio
async def test_missing_battery_reading_publishes_unknown():
    host = FakeHost(percentage=None)
    monitor, publisher = configured_monitor(host)

    await monitor.poll_camera(monitor._config.cameras[0])

    states = {
        topic.rsplit("/", 1)[-1]: payload
        for topic, payload, _ in publisher.messages
        if not topic.endswith("/attributes")
    }
    assert states["battery"] == "unknown"
    assert states["battery_status"] == "unknown"


@pytest.mark.asyncio
async def test_failed_camera_poll_marks_camera_offline():
    monitor, publisher = configured_monitor(FakeHost(fail=True))

    await monitor.poll_all()

    assert publisher.messages == []


def test_discovery_announces_battery_entity_with_ha_device_metadata(caplog):
    monitor, publisher = configured_monitor(FakeHost())

    with caplog.at_level(logging.INFO, logger="reolink_monitor.monitor"):
        monitor.publish_discovery()

    assert (
        "Home Assistant MQTT discovery for Reolink Bridge and 1 camera devices (18 entities total)"
        in caplog.text
    )
    bridge_topic, bridge_payload, retained = publisher.messages[0]
    bridge = json.loads(bridge_payload)
    assert bridge_topic == ("homeassistant/binary_sensor/reolink_monitor/bridge_status/config")
    assert retained
    assert bridge["name"] == "Status"
    assert bridge["unique_id"] == "reolink_monitor_bridge_status"
    assert bridge["state_topic"] == "reolink_monitor/bridge/availability"
    assert bridge["payload_on"] == "online"
    assert bridge["payload_off"] == "offline"
    assert bridge["device_class"] == "connectivity"
    assert bridge["entity_category"] == "diagnostic"
    assert bridge["device"] == {
        "identifiers": ["reolink_monitor_bridge"],
        "manufacturer": "Reolink",
        "model": "Reolink Monitor",
        "name": "Reolink Bridge",
    }

    battery_topic, battery_payload, retained = publisher.messages[1]
    discovery = json.loads(battery_payload)
    assert battery_topic == ("homeassistant/sensor/reolink_monitor/garden_ch0_battery/config")
    assert retained
    assert discovery["device_class"] == "battery"
    assert discovery["unit_of_measurement"] == "%"
    assert discovery["unique_id"] == "reolink_monitor_garden_ch0_battery"
    assert discovery["state_topic"] == ("reolink_monitor/camera/garden_ch0/state/battery")
    assert discovery["device"]["manufacturer"] == "Reolink"
    assert discovery["device"]["via_device"] == "reolink_monitor_bridge"
    assert discovery["availability_topic"] == "reolink_monitor/bridge/availability"
    assert publisher.messages[2][0].endswith("garden_ch0_battery_status/config")
    battery_status_discovery = json.loads(publisher.messages[2][1])
    assert battery_status_discovery["device"]["via_device"] == "reolink_monitor_bridge"
    recordings_discovery = json.loads(publisher.messages[3][1])
    assert recordings_discovery["name"] == "Garden Recent Recordings"
    assert recordings_discovery["device"]["via_device"] == "reolink_monitor_bridge"
    camera_state_root = "reolink_monitor/camera/garden_ch0/state"
    assert recordings_discovery["state_topic"] == (f"{camera_state_root}/recent_recordings")
    assert recordings_discovery["json_attributes_topic"] == (
        f"{camera_state_root}/recent_recordings/attributes"
    )
    discovery = {topic: json.loads(payload) for topic, payload, _ in publisher.messages}
    scraped_at = discovery["homeassistant/sensor/reolink_monitor/garden_ch0_scraped_at_iso/config"]
    assert scraped_at["state_topic"] == f"{camera_state_root}/scraped_at_iso"
    assert scraped_at["device_class"] == "timestamp"
    scraped_at_unix = discovery[
        "homeassistant/sensor/reolink_monitor/garden_ch0_scraped_at_unix/config"
    ]
    assert scraped_at_unix["state_topic"] == f"{camera_state_root}/scraped_at_unix"
    assert scraped_at_unix["unit_of_measurement"] == "s"
    clock_offset = discovery[
        "homeassistant/sensor/reolink_monitor/garden_ch0_camera_clock_offset/config"
    ]
    assert clock_offset["state_topic"] == f"{camera_state_root}/clock_offset"
    assert clock_offset["unit_of_measurement"] == "s"
    assert clock_offset["json_attributes_topic"] == (
        f"{camera_state_root}/clock_offset/attributes"
    )
    assert clock_offset["device"]["via_device"] == "reolink_monitor_bridge"

    metadata = discovery["homeassistant/sensor/reolink_monitor/poll_interval_seconds/config"]
    assert metadata["state_topic"] == ("reolink_monitor/bridge/metadata/poll_interval_seconds")
    assert (
        "homeassistant/sensor/reolink_monitor/recent_recordings_lookback_minutes/config"
    ) in discovery

    lookback = discovery["homeassistant/number/reolink_monitor/onetime_lookback/config"]
    assert lookback["state_topic"] == ("reolink_monitor/bridge/onetime_lookback_minutes/state")
    assert lookback["command_topic"] == ("reolink_monitor/bridge/onetime_lookback_minutes/set")
    assert lookback["retain"] is False
    assert lookback["min"] == 1
    assert lookback["max"] == 525600
    recording_types = discovery[
        "homeassistant/text/reolink_monitor/onetime_recording_types/config"
    ]
    assert recording_types["state_topic"] == (
        "reolink_monitor/bridge/onetime_recording_types/state"
    )
    assert recording_types["command_topic"] == (
        "reolink_monitor/bridge/onetime_recording_types/set"
    )
    assert recording_types["mode"] == "text"
    button = discovery["homeassistant/button/reolink_monitor/scrape_now/config"]
    assert button["command_topic"] == "reolink_monitor/bridge/scrape/trigger"
    assert button["retain"] is False
    assert button["payload_press"] == "PRESS"
    status = discovery["homeassistant/sensor/reolink_monitor/scrape_status/config"]
    assert status["state_topic"] == "reolink_monitor/bridge/scrape/state"
    assert status["json_attributes_topic"] == ("reolink_monitor/bridge/scrape/attributes")
    scrape_event = discovery["homeassistant/event/reolink_monitor/scrape_finished/config"]
    assert scrape_event["state_topic"] == ("reolink_monitor/bridge/scrape/finished")
    assert scrape_event["event_types"] == [
        "completed",
        "partial",
        "failed",
        "cancelled",
    ]
    assert publisher.messages[0][2]
    assert all(retained for _topic, _payload, retained in publisher.messages)


def test_discovery_publishes_each_camera_under_its_own_ha_device():
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=monitor._config.mqtt,
        cameras=(
            *monitor._config.cameras,
            CameraConfig(
                name="Back Yard",
                host="192.0.2.11",
                username="admin",
                password="x",
                channel=1,
            ),
        ),
    )

    monitor.publish_discovery()

    discovery = {topic: json.loads(payload) for topic, payload, _ in publisher.messages}
    for key in (
        "battery",
        "battery_status",
        "recent_recordings",
        "scraped_at_iso",
        "scraped_at_unix",
        "camera_model",
        "uid",
        "hardware_no",
        "firmware_version",
    ):
        topic = f"homeassistant/sensor/reolink_monitor/back_yard_ch1_{key}/config"
        assert topic in discovery
        assert discovery[topic]["state_topic"].startswith(
            (
                "reolink_monitor/camera/back_yard_ch1/state/",
                "reolink_monitor/camera/back_yard_ch1/info/",
            )
        )
        assert discovery[topic]["device"]["via_device"] == "reolink_monitor_bridge"


@pytest.mark.asyncio
async def test_poll_publishes_total_recording_count_and_latest_ten_details(caplog):
    now = datetime.now(UTC)
    recordings = [
        SimpleNamespace(
            file_name=f"clip_{index}.mp4",
            start_time=now - timedelta(minutes=52 - index),
            end_time=now - timedelta(minutes=52 - index) + timedelta(seconds=12 + index),
            trigger="people" if index % 2 else "other",
        )
        for index in range(_FILE_INFO_PAGE_SIZE + 12)
    ]
    # The camera repeats the current page handle and serves a maximum of 40 files per call.
    host = FakeHost(
        pages=[
            file_info_page(recordings[:_FILE_INFO_PAGE_SIZE]),
            file_info_page([*recordings[_FILE_INFO_PAGE_SIZE:], recordings[-1]]),
        ]
    )
    monitor, publisher = configured_monitor(host)

    with caplog.at_level(logging.DEBUG, logger="reolink_monitor.monitor"):
        await monitor.poll_camera(monitor._config.cameras[0])

    state = {topic.rsplit("/", 1)[-1]: payload for topic, payload, _ in publisher.messages}
    assert state["recent_recordings"] == str(len(recordings))
    assert "52 unique clips within the last 1440 minutes; publishing details for 10" in caplog.text
    assert "clip_51.mp4" in caplog.text
    assert "clip_41.mp4" not in caplog.text
    attributes = json.loads(state["attributes"])
    assert len(attributes["recordings"]) == 10
    assert attributes["recordings"][0]["file_name"] == "clip_51.mp4"
    assert attributes["recordings"][-1]["file_name"] == "clip_42.mp4"
    assert attributes["recordings"][0]["trigger"] == "people"
    assert all(
        not retained
        for topic, _, retained in publisher.messages
        if not topic.endswith("/clock") and not topic.startswith("homeassistant/")
    )
    command_ids = [cmd_id for cmd_id, _ in host.baichuan.commands]
    assert command_ids[:5] == [104, 14, 15, 15, 16]
    assert command_ids[-3:] == [14, 15, 16]


@pytest.mark.asyncio
async def test_recording_search_uses_configured_lookback_window(monkeypatch):
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=MqttConfig(host="localhost"),
        cameras=monitor._config.cameras,
        recent_recordings_lookback_minutes=37,
    )
    searched = {}

    async def search(_host, _camera, start, end):
        searched["start"] = start
        searched["end"] = end
        return []

    monkeypatch.setattr("reolink_monitor.monitor._search_file_info_recordings", search)
    await monitor._publish_recent_recordings(
        FakeHost(), monitor._config.cameras[0], "reolink_monitor/garden_ch0"
    )

    assert searched["end"] - searched["start"] == timedelta(minutes=37)
    assert publisher.messages[-2][1] == "0"
    assert all(
        not retained
        for topic, _, retained in publisher.messages
        if not topic.endswith("/clock") and not topic.startswith("homeassistant/")
    )


@pytest.mark.asyncio
async def test_recording_search_failure_does_not_hide_battery_readings():
    host = FakeHost(error=TimeoutError("recording search timed out"))
    monitor, publisher = configured_monitor(host)

    await monitor.poll_camera(monitor._config.cameras[0])

    states = {topic.rsplit("/", 1)[-1]: payload for topic, payload, _ in publisher.messages}
    assert states["battery"] == "76"
    assert states["recent_recordings"] == "unknown"
    assert json.loads(states["attributes"]) == {
        "recordings": [],
        "error": "recording search timed out",
    }
    clock_state = next(
        payload
        for topic, payload, _retained in publisher.messages
        if topic == "reolink_monitor/camera/garden_ch0/state/clock_offset"
    )
    assert clock_state == "unknown"
    clock_attributes = next(
        json.loads(payload)
        for topic, payload, _retained in publisher.messages
        if topic == "reolink_monitor/camera/garden_ch0/state/clock_offset/attributes"
    )
    assert clock_attributes == {"status": "unavailable"}
    assert all(
        not retained
        for topic, _, retained in publisher.messages
        if "/state/" in topic
    )


def test_publish_metadata_retains_configured_intervals():
    monitor, publisher = configured_monitor(FakeHost())
    monitor._config = AppConfig(
        mqtt=MqttConfig(host="localhost"),
        cameras=monitor._config.cameras,
        poll_interval_seconds=45,
        recent_recordings_lookback_minutes=180,
    )

    monitor.publish_metadata()

    assert publisher.messages == [
        (
            "reolink_monitor/bridge/metadata/recent_recordings_lookback_minutes",
            "180",
            True,
        ),
        ("reolink_monitor/bridge/metadata/poll_interval_seconds", "45", True),
    ]
