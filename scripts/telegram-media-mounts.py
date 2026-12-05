#!/usr/bin/env python3
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.request import urlopen

TARGETS = {
    "animations": "/srv/ytdlbot/telegram-animation",
    "videos": "/srv/ytdlbot/telegram-video",
}
SESSION = "/var/lib/telegram-bot-api"
MEDIA_OVERRIDE = "telegram-media.override.yml"


class MaintenanceError(Exception):
    pass


def command(*args, env=None, input=None, failure="Scoped Docker operation failed."):
    result = subprocess.run(
        args,
        env=env,
        input=input,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise MaintenanceError(failure)
    return result.stdout.strip()


def insist(condition, message):
    if not condition:
        raise MaintenanceError(message)


def inspect(container, template):
    return command("docker", "inspect", "--format", template, container)


def compose(project, base, *args, env=None, overlays=()):
    files = [part for file in (base, *overlays) for part in ("-f", str(file))]
    failure = {
        "config": "Docker Compose rejected the read-only volume subpath configuration.",
        "up": "Bot-only activation failed. Verify Docker Engine volume subpath support.",
        "ps": "Could not identify the active Compose service.",
    }.get(args[0], "Scoped Docker Compose operation failed.")
    return command(
        "docker", "compose", "-p", project, *files, *args, env=env, failure=failure
    )


def ready(release):
    for _ in range(30):
        try:
            with urlopen("http://127.0.0.1:8000/health/ready", timeout=5) as response:
                data = json.load(response)
            local = data.get("local_bot_api") or {}
            if (
                data.get("ready") is True
                and data.get("release") == release
                and local.get("functional_probe") is True
            ):
                return
        except (OSError, ValueError):
            pass
        time.sleep(2)
    raise MaintenanceError("Bot readiness did not confirm the active release.")


def expected_mounts(volume, token):
    return {(volume, f"{token}/{kind}", target) for kind, target in TARGETS.items()}


def check_mounts(container, volume, token, enabled):
    mounts = json.loads(inspect(container, "{{json .HostConfig.Mounts}}")) or []
    scoped = {
        (
            mount.get("Source"),
            (mount.get("VolumeOptions") or {}).get("Subpath"),
            mount.get("Target"),
        )
        for mount in mounts
        if mount.get("Type") == "volume" and mount.get("ReadOnly") is True
    }
    relevant = [
        mount
        for mount in mounts
        if mount.get("Source") == volume or mount.get("Target") in TARGETS.values()
    ]
    expected = expected_mounts(volume, token) if enabled else set()
    insist(
        expected <= scoped and len(relevant) == len(expected),
        "Bot media mount scope did not match the requested topology.",
    )
    live = json.loads(inspect(container, "{{json .Mounts}}")) or []
    relevant_live = [
        mount
        for mount in live
        if mount.get("Name") == volume or mount.get("Destination") in TARGETS.values()
    ]
    expected_live = set(TARGETS.values()) if enabled else set()
    insist(
        len(relevant_live) == len(expected_live)
        and {mount.get("Destination") for mount in relevant_live} == expected_live
        and all(
            mount.get("Name") == volume
            and mount.get("Type") == "volume"
            and mount.get("RW") is False
            for mount in relevant_live
        )
        and not any(item.get("Destination") == SESSION for item in live),
        "Running container did not have the approved read-only media mounts.",
    )


def mount_overlay(volume, group):
    return {
        "services": {
            "bot": {
                "group_add": [group],
                "volumes": [
                    {
                        "type": "volume",
                        "source": "tg-api-data",
                        "target": target,
                        "read_only": True,
                        "volume": {
                            "subpath": f"${{BOT_TOKEN:?Bot token required}}/{kind}",
                            "nocopy": True,
                        },
                    }
                    for kind, target in TARGETS.items()
                ],
            }
        },
        "volumes": {"tg-api-data": {"name": volume}},
    }


def verify_source_dirs(container, token):
    script = """
IFS= read -r token || exit 1
for kind in animations videos; do
  path="/var/lib/telegram-bot-api/$token/$kind"
  test -d "$path" && test "$(readlink -f "$path")" = "$path" || exit 1
  stat -c '%u %g %a' "$path" || exit 1
done
"""
    metadata = command(
        "docker",
        "exec",
        "-i",
        container,
        "sh",
        "-c",
        script,
        input=token + "\n",
        failure="Local Bot API is missing a verified animations or videos directory.",
    )
    records = [line.split() for line in metadata.splitlines()]
    insist(
        len(records) == 2
        and all(len(record) == 3 for record in records)
        and records[0][:2] == records[1][:2]
        and all(part.isdecimal() for record in records for part in record)
        and int(records[0][1]) > 0
        and all(int(record[2], 8) & 0o050 == 0o050 for record in records),
        "Telegram media directories lack a consistent non-root reader group.",
    )
    return records[0][1]


def verify_reader(container):
    script = """
import os
import sys
from pathlib import Path
assert os.geteuid() == 10001 and os.getegid() == 10001
for name in sys.argv[1:]:
    path = Path(name)
    assert path.is_dir() and os.access(path, os.R_OK | os.X_OK)
    assert os.statvfs(path).f_flag & os.ST_RDONLY
assert not Path('/var/lib/telegram-bot-api').exists()
"""
    command("docker", "exec", container, "python", "-c", script, *TARGETS.values())


def apply(args, root, state, image_reference):
    base = root / "docker-compose.yml"
    overlay = state / MEDIA_OVERRIDE
    original = overlay.exists()
    insist(not overlay.is_symlink(), "Unsafe Telegram media override path.")
    insist(not original or overlay.is_file(), "Invalid Telegram media override.")
    env = os.environ | {"APP_RELEASE": args.release, "BOT_IMAGE": image_reference}
    bot = compose(args.project, base, "ps", "-q", "bot", env=env)
    telegram = compose(args.project, base, "ps", "-q", "tg-api", env=env)
    for container, service in ((bot, "bot"), (telegram, "tg-api")):
        identity = inspect(
            container,
            '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
        )
        insist(
            identity == f"{args.project}|{service}|{root}",
            "Active Compose project identity did not match.",
        )
    image = inspect(bot, "{{.Image}}")
    insist(
        re.fullmatch(r"sha256:[a-f0-9]{64}", image),
        "Active bot image could not be pinned.",
    )
    installed_image = command(
        "docker", "image", "inspect", "--format", "{{.Id}}", image_reference
    )
    insist(
        image == installed_image,
        "Active bot image did not match the recorded immutable image.",
    )
    token = command("docker", "exec", bot, "printenv", "BOT_TOKEN")
    insist(
        re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token),
        "Active bot token format was not supported.",
    )
    volume = f"{args.project}_tg-api-data"
    mounts = json.loads(inspect(telegram, "{{json .Mounts}}"))
    insist(
        any(
            mount.get("Name") == volume
            and mount.get("Destination") == SESSION
            and mount.get("RW") is True
            for mount in mounts
        ),
        "Local Bot API session volume did not match the Compose project.",
    )
    existing = overlay.read_bytes() if original else None
    env.update(BOT_IMAGE=image, BOT_TOKEN=token)
    ready(args.release)
    check_mounts(bot, volume, token, original)
    if original:
        group = verify_source_dirs(telegram, token)
        insist(
            json.loads(existing) == mount_overlay(volume, group),
            "The Telegram media override did not match the approved mounts.",
        )

    def activate(enabled):
        overlays = (overlay,) if enabled else ()
        compose(
            args.project,
            base,
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--no-start",
            "--pull",
            "never",
            "--force-recreate",
            "bot",
            env=env,
            overlays=overlays,
        )
        active = compose(
            args.project, base, "ps", "-a", "-q", "bot", env=env, overlays=overlays
        )
        insist(
            inspect(active, "{{.Image}}") == image,
            "Activation did not preserve the bot image.",
        )
        insist(
            compose(args.project, base, "ps", "-q", "tg-api", env=env) == telegram,
            "Local Bot API container changed.",
        )
        check_mounts(active, volume, token, enabled)
        command(
            "docker",
            "start",
            active,
            failure="The verified bot container failed to start.",
        )
        if enabled:
            verify_reader(active)
        ready(args.release)

    if args.mode in {"verify", "check"} or (args.mode == "enable") == original:
        if original:
            verify_reader(bot)
        print(
            f"Telegram media mount state verified: {'enabled' if original else 'disabled'}."
        )
        return

    activation_started = False
    try:
        if args.mode == "enable":
            api_version = command(
                "docker", "version", "--format", "{{.Server.APIVersion}}"
            )
            insist(
                re.fullmatch(r"[0-9]+\.[0-9]+", api_version)
                and tuple(map(int, api_version.split("."))) >= (1, 45),
                "Docker Engine does not support volume subpaths.",
            )
            group = verify_source_dirs(telegram, token)
            candidate = overlay.with_suffix(".candidate.yml")
            with candidate.open("x", encoding="utf-8") as document:
                json.dump(mount_overlay(volume, group), document, indent=2)
            try:
                compose(
                    args.project,
                    base,
                    "config",
                    "--quiet",
                    env=env,
                    overlays=(candidate,),
                )
                candidate.replace(overlay)
            finally:
                candidate.unlink(missing_ok=True)
            activation_started = True
            activate(True)
            statement = overlay.read_bytes()
            overlay.unlink()
            activate(False)
            print(
                "Rollback rehearsal restored the healthy bot with no Telegram media mounts."
            )
            overlay.write_bytes(statement)
            activate(True)
        else:
            overlay.unlink()
            activation_started = True
            activate(False)
    except (Exception, KeyboardInterrupt):
        if existing is None:
            overlay.unlink(missing_ok=True)
        else:
            overlay.write_bytes(existing)
        if activation_started:
            activate(original)
            print(
                "Previous bot media mount state restored and verified.", file=sys.stderr
            )
        raise
    print(
        f"Telegram media mount state verified: {'enabled' if args.mode == 'enable' else 'disabled'}."
    )


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("enable", "disable", "verify", "check"))
    parser.add_argument("project_root")
    parser.add_argument("project")
    parser.add_argument("release")
    args = parser.parse_args()
    os.umask(0o077)
    for field in (
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_PROFILES",
        "COMPOSE_ENV_FILES",
        "COMPOSE_DISABLE_ENV_FILE",
    ):
        os.environ.pop(field, None)
    try:
        root = Path(args.project_root)
        insist(
            root != Path("/")
            and root.is_absolute()
            and root.resolve(strict=True) == root,
            "Invalid production root.",
        )
        insist(
            re.fullmatch(r"[a-zA-Z0-9_.-]+", args.project), "Invalid Compose project."
        )
        insist(
            re.fullmatch(r"[a-f0-9]{40}", args.release), "Invalid production release."
        )
        state = root / ".deploy"
        insist(
            state.is_dir() and not state.is_symlink(),
            "Production state directory is unavailable.",
        )
        os.chdir(root)
        insist(not (state / "deploy.lock").is_symlink(), "Unsafe production lock path.")
        insist(
            not (state / "current.manifest").is_symlink(),
            "Unsafe active manifest path.",
        )
        lock_context = (
            nullcontext() if args.mode == "check" else (state / "deploy.lock").open("a")
        )
        with lock_context as lock:
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            manifest = (state / "current.manifest").read_text().splitlines()
            active = [
                line.partition("=")[2]
                for line in manifest
                if line.startswith("RELEASE_SHA=")
            ]
            insist(
                len(active) == 1 and re.fullmatch(r"[a-f0-9]{40}", active[0]),
                "Invalid active release manifest.",
            )
            if args.mode == "check":
                args.release = active[0]
            insist(
                active == [args.release],
                "The requested production release is not active.",
            )
            insist(
                manifest.count(f"COMPOSE_PROJECT={args.project}") == 1,
                "The deployment manifest does not match the requested project.",
            )
            images = [
                line.partition("=")[2]
                for line in manifest
                if line.startswith("BOT_IMAGE=")
            ]
            insist(
                len(images) == 1
                and re.fullmatch(r"[A-Za-z0-9._/-]+@sha256:[a-f0-9]{64}", images[0]),
                "Invalid active bot image manifest.",
            )
            for number in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, signal.default_int_handler)
            apply(args, root, state, images[0])
    except MaintenanceError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        print("Telegram media maintenance did not complete.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
