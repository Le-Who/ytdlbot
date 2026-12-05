import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/telegram-media-mounts.py"
SPEC = importlib.util.spec_from_file_location("telegram_media_mounts", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def test_override_maps_only_two_read_only_subpaths():
    override = driver.mount_overlay("bot_tg-api-data", "101")
    assert set(override["services"]) == {"bot"}
    assert override["volumes"] == {"tg-api-data": {"name": "bot_tg-api-data"}}
    assert override["services"]["bot"]["group_add"] == ["101"]
    mounts = override["services"]["bot"]["volumes"]
    assert len(mounts) == 2
    for mount, (kind, target) in zip(mounts, driver.TARGETS.items(), strict=True):
        assert mount == {
            "type": "volume",
            "source": "tg-api-data",
            "target": target,
            "read_only": True,
            "volume": {
                "subpath": f"${{BOT_TOKEN:?Bot token required}}/{kind}",
                "nocopy": True,
            },
        }


@pytest.mark.parametrize("invalid", ["whole-volume", "wrong-bot", "writable"])
def test_live_mount_gate_rejects_overbroad_access(monkeypatch, invalid):
    volume, token = "bot_tg-api-data", "123:fixture"
    mounts = [
        {
            "Type": "volume",
            "Source": volume,
            "Target": target,
            "ReadOnly": True,
            "VolumeOptions": {"Subpath": f"{token}/{kind}"},
        }
        for kind, target in driver.TARGETS.items()
    ]
    if invalid == "whole-volume":
        mounts.append(
            {"Type": "volume", "Source": volume, "Target": "/outside", "ReadOnly": True}
        )
    elif invalid == "wrong-bot":
        mounts[0]["VolumeOptions"]["Subpath"] = "456:fixture/animations"
    else:
        mounts[0]["ReadOnly"] = False
    monkeypatch.setattr(driver, "inspect", lambda *_: json.dumps(mounts))

    with pytest.raises(driver.MaintenanceError, match="mount scope"):
        driver.check_mounts("container", volume, token, enabled=True)


@pytest.mark.parametrize("fail_reapply", [False, True])
def test_enable_rehearses_real_bot_only_rollback(monkeypatch, tmp_path, fail_reapply):
    state = tmp_path / ".deploy"
    state.mkdir()
    image = "sha256:" + "a" * 64
    release = "b" * 40
    activation_modes = []
    latest_enabled = False

    def compose(project, _base, *args, env=None, overlays=()):
        nonlocal latest_enabled
        assert project == "bot"
        assert env["APP_RELEASE"] == release
        if args[0] == "ps":
            return args[-1]
        if args[0] == "config":
            assert args == ("config", "--quiet")
            return ""
        assert args == (
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--no-start",
            "--pull",
            "never",
            "--force-recreate",
            "bot",
        )
        assert env["BOT_IMAGE"] == image
        latest_enabled = bool(overlays)
        activation_modes.append(latest_enabled)
        if fail_reapply and len(activation_modes) == 3:
            raise driver.MaintenanceError("fixture reapply failure")
        return ""

    def inspect(container, template):
        if template == "{{.Image}}":
            return image
        if template == "{{json .Mounts}}":
            return json.dumps(
                [{"Name": "bot_tg-api-data", "Destination": driver.SESSION, "RW": True}]
            )
        return f"bot|{container}|{tmp_path}"

    with monkeypatch.context() as patch:
        patch.setattr(driver, "compose", compose)
        patch.setattr(driver, "inspect", inspect)

        def command(_docker, action, *args, **_kwargs):
            if action == "start":
                assert args == ("bot",)
                return ""
            return {"image": image, "version": "1.47", "exec": "123:fixture"}[action]

        patch.setattr(driver, "command", command)
        patch.setattr(driver, "ready", lambda _: None)
        patch.setattr(driver, "verify_reader", lambda _: None)
        patch.setattr(driver, "verify_source_dirs", lambda *_: "101")
        patch.setattr(
            driver,
            "check_mounts",
            lambda _, _volume, _token, enabled: (
                latest_enabled == enabled or pytest.fail("Wrong mount state")
            ),
        )
        args = SimpleNamespace(mode="enable", project="bot", release=release)
        if fail_reapply:
            with pytest.raises(
                driver.MaintenanceError, match="fixture reapply failure"
            ):
                driver.apply(args, tmp_path, state, "image-reference")
        else:
            driver.apply(args, tmp_path, state, "image-reference")

    expected = [True, False, True, False] if fail_reapply else [True, False, True]
    assert activation_modes == expected
    assert (state / driver.MEDIA_OVERRIDE).exists() is not fail_reapply
