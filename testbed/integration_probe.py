"""Disposable-container probe for Failovarr.

Copy this file to a lab container and execute it through ``manage.py shell``.
It uses synthetic profiles and a synthetic HMAC key only.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import pwd
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, "/data/plugins")

from apps.plugins.loader import PluginManager
from apps.plugins.models import PluginConfig
from apps.channels.models import (
    Channel,
    ChannelGroup,
    ChannelGroupM3UAccount,
    ChannelOverride,
    ChannelProfile,
    ChannelProfileMembership,
    ChannelStream,
    Logo,
    Stream,
)
from apps.epg.models import EPGData, EPGSource
from apps.m3u.models import M3UAccount, M3UAccountProfile, M3UFilter, ServerGroup
from apps.accounts.models import User
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from core.models import CoreSettings, OutputProfile
from failovarr.engine import ReplicationEngine
from failovarr.bundle import payload_hash, sign_payload
from failovarr.config import FULL_DOMAINS
from failovarr.node_config import CONFIG_PATH, save_node_config
from failovarr.transport import fetch_status
from failovarr.user_accounts import decrypt_user_snapshot, encrypt_user_snapshot


ACTION = os.environ.get("FAILOVARR_TEST_ACTION", "inspect")
PLUGIN_KEY = "failovarr"
SHARED_SECRET = "integration-test-secret-32-characters"
SHARED_PATH = "/data/redundancy"
STATE_PATH = "/data/failovarr-state"
MAIN_URL = os.environ.get("LAB_MAIN_URL", "http://main:9192")
SLAVE_URL = os.environ.get("LAB_SLAVE_URL", "http://slave:9192")
GRAPH_IDS = range(7301, 7316)
LIFECYCLE_MAIN_AT = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
LIFECYCLE_STALE_AT = datetime(2026, 7, 1, 0, tzinfo=timezone.utc)
GRAPH_DOMAINS = ",".join((
    "user_agents",
    "stream_profiles",
    "server_groups",
    "m3u_accounts",
    "m3u_account_profiles",
    "m3u_filters",
    "epg_sources",
    "epg_data",
    "channel_groups",
    "logos",
    "streams",
    "channels",
    "channel_overrides",
    "channel_profiles",
    "channel_profile_memberships",
    "channel_streams",
    "channel_group_m3u_accounts",
))


def emit(value, condition=True, failure="Integration probe assertion failed"):
    print("FAILOVARR_PROBE=" + json.dumps(value, sort_keys=True))
    if not condition:
        raise RuntimeError(failure)


def write_background_service_diagnostic(settings):
    """Persist redacted, synthetic-only service state for CI failure analysis."""
    try:
        import failovarr as redundancy_plugin

        service = getattr(redundancy_plugin, "_service", None)
        report = {
            "service": service.status() if service is not None else {"running": False, "missing": True},
            "peer": ReplicationEngine(settings).peer_status(),
        }
    except Exception as exc:
        report = {"diagnostic_error": str(exc)}
    path = Path(STATE_PATH) / "ci-background-service.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, sort_keys=True), encoding="utf-8")


def plugin_settings(role: str):
    settings = {
        "node_id": "lab-main" if role == "leader" else "lab-slave",
        "cluster_id": "dispatcharr-lab",
        "role": role,
        "mode": "shared_storage",
        "redundancy_mode": "external_proxy",
        "shared_path": SHARED_PATH,
        "state_path": STATE_PATH,
        "peer_url": "",
        "shared_secret": SHARED_SECRET,
        "domains": "output_profiles",
        "core_setting_keys": "",
        "local_overrides": "{}",
        "protected_output_profile_ids": "303" if role == "follower" else "",
        "new_output_profile_policy": "disabled",
        "confirm": True,
        "allow_deletes": False,
        "automatic_apply": False,
        "auto_start": False,
        "interval_seconds": 60,
        "bind_host": "0.0.0.0",
        "bind_port": 9192,
    }
    return settings


def direct_settings(role: str):
    settings = plugin_settings(role)
    settings["mode"] = "direct"
    settings["peer_url"] = SLAVE_URL if role == "leader" else MAIN_URL
    settings["peer_node_id"] = "lab-slave" if role == "leader" else "lab-main"
    return settings


def handoff_settings(role: str):
    settings = direct_settings(role)
    settings["automatic_apply"] = True
    settings["interval_seconds"] = 10
    settings["client_access_mode"] = "external_proxy"
    return settings


def cold_settings(role: str):
    settings = plugin_settings(role)
    settings.update({
        "redundancy_mode": "cold_standby",
        "auto_start": True,
        "import_on_start": True,
        "automatic_apply": False,
    })
    return settings


def reset_handoff_state(role: str, *, full_lab_reset: bool = False):
    engine = ReplicationEngine(handoff_settings(role))
    with engine.state_store.exclusive_lock():
        state = {} if full_lab_reset else engine.state_store.read_state()
        if not full_lab_reset:
            for key in ("authoritative", "handoff", "client_serving"):
                state.pop(key, None)
        engine.state_store.write_state(state)
        if full_lab_reset:
            engine.outbound_store.latest_path.unlink(missing_ok=True)
            (Path(SHARED_PATH) / "latest.json").unlink(missing_ok=True)


def graph_settings(role: str):
    settings = plugin_settings(role)
    settings["domains"] = GRAPH_DOMAINS
    settings["local_overrides"] = "{}"
    settings["protected_output_profile_ids"] = ""
    settings["user_import_rules"] = {
        "format": 1,
        "default_selected": True,
        "users": {
            "redundancy-fixture": {"active": "inactive"},
            "redundancy-created": {"active": "active"},
            "redundancy-excluded": {"selected": False},
        },
    }
    return settings


def upsert_without_signals(model, record_id: int, **values):
    if not model.objects.filter(pk=record_id).update(**values):
        model.objects.bulk_create([model(id=record_id, **values)])


# Columns that only newer Dispatcharr releases define. The values differ from
# the model defaults, so a dropped column is visible on the Follower.
OPTIONAL_COLUMNS = {
    ChannelGroup: {"sort_order": 3},
    Stream: {"is_radio": True},
    Channel: {"is_radio": True},
    ChannelOverride: {"is_radio": False},
}


def optional_columns(model):
    available = {field.name for field in model._meta.concrete_fields}
    return {name: value for name, value in OPTIONAL_COLUMNS[model].items() if name in available}


def cleanup_graph():
    # Delete only the dedicated synthetic IDs, in reverse dependency order.
    ChannelOverride.objects.filter(pk=7311).delete()
    ChannelProfileMembership.objects.filter(pk=7313).delete()
    ChannelStream.objects.filter(channel_id=7310).delete()
    Channel.objects.filter(pk=7310).delete()
    Stream.objects.filter(pk__in=(7309, 7317, 7318)).delete()
    ChannelGroupM3UAccount.objects.filter(pk=7315).delete()
    ChannelProfile.objects.filter(pk=7312).delete()
    Logo.objects.filter(pk=7308).delete()
    EPGData.objects.filter(pk=7306).delete()
    EPGSource.objects.filter(pk=7305).delete()
    M3UFilter.objects.filter(pk=7304).delete()
    M3UAccountProfile.objects.filter(pk=7303).delete()
    M3UAccount.objects.filter(pk=7302).delete()
    ChannelGroup.objects.filter(pk=7307).delete()
    ServerGroup.objects.filter(pk=7301).delete()


def prepare_graph():
    cleanup_graph()
    upsert_without_signals(ServerGroup, 7301, name="Synthetic provider group")
    upsert_without_signals(
        M3UAccount,
        7302,
        name="Synthetic provider",
        server_url="https://provider.invalid/playlist.m3u",
        server_group_id=7301,
        max_streams=2,
        is_active=False,
        user_agent_id=None,
        locked=False,
        stream_profile_id=None,
        account_type="STD",
        username="synthetic-user",
        password="synthetic-password",
        custom_properties={"fixture": True},
        refresh_interval=12,
        stale_stream_days=7,
        priority=3,
        refresh_task_id=None,
    )
    upsert_without_signals(
        M3UAccountProfile,
        7303,
        m3u_account_id=7302,
        name="Synthetic provider default",
        is_default=True,
        max_streams=2,
        is_active=True,
        search_pattern="^(.*)$",
        replace_pattern="$1",
        custom_properties={"fixture": True},
    )
    upsert_without_signals(
        M3UFilter,
        7304,
        m3u_account_id=7302,
        filter_type="group",
        regex_pattern="^Synthetic$",
        exclude=False,
        order=1,
        custom_properties={"fixture": True},
    )
    upsert_without_signals(
        EPGSource,
        7305,
        name="Synthetic EPG",
        source_type="xmltv",
        url="https://epg.invalid/guide.xml",
        username="synthetic-epg-user",
        password="synthetic-epg-password",
        is_active=False,
        refresh_interval=24,
        custom_properties={"fixture": True},
        priority=2,
        refresh_task_id=None,
    )
    upsert_without_signals(
        EPGData,
        7306,
        tvg_id="synthetic.channel",
        name="Synthetic Channel Guide",
        icon_url="https://assets.invalid/synthetic-guide.png",
        epg_source_id=7305,
    )
    upsert_without_signals(
        ChannelGroup, 7307, name="Synthetic Group",
        **optional_columns(ChannelGroup),
    )
    upsert_without_signals(
        Logo,
        7308,
        name="Synthetic Logo",
        url="https://assets.invalid/synthetic-logo.png",
    )
    upsert_without_signals(
        Stream,
        7309,
        name="Synthetic Stream",
        url="https://stream.invalid/live.ts",
        m3u_account_id=7302,
        logo_url="https://assets.invalid/synthetic-logo.png",
        tvg_id="synthetic.channel",
        channel_group_id=7307,
        stream_profile_id=None,
        is_custom=False,
        stream_hash="synthetic-stream-hash-7309",
        is_adult=False,
        custom_properties={"fixture": True},
        stream_id=7309,
        stream_chno=73.1,
        is_catchup=True,
        catchup_days=2,
        is_stale=False,
        last_seen=LIFECYCLE_MAIN_AT,
        **optional_columns(Stream),
    )
    upsert_without_signals(
        Channel,
        7310,
        channel_number=73.0,
        name="Synthetic Channel",
        logo_id=7308,
        channel_group_id=7307,
        tvg_id="synthetic.channel",
        tvc_guide_stationid="synthetic-station",
        epg_data_id=7306,
        stream_profile_id=None,
        uuid="00000000-0000-0000-0000-000000007310",
        user_level=0,
        is_adult=False,
        auto_created=True,
        auto_created_by_id=7302,
        is_catchup=True,
        catchup_days=2,
        hidden_from_output=False,
        **optional_columns(Channel),
    )
    upsert_without_signals(
        ChannelOverride,
        7311,
        channel_id=7310,
        name="Synthetic Channel Override",
        channel_number=73.5,
        channel_group_id=7307,
        logo_id=7308,
        tvg_id="synthetic.channel.override",
        tvc_guide_stationid="synthetic-station",
        epg_data_id=7306,
        stream_profile_id=None,
        **optional_columns(ChannelOverride),
    )
    upsert_without_signals(ChannelProfile, 7312, name="Synthetic Clients")
    upsert_without_signals(
        ChannelProfileMembership,
        7313,
        channel_profile_id=7312,
        channel_id=7310,
        enabled=True,
    )
    upsert_without_signals(
        ChannelStream,
        7314,
        channel_id=7310,
        stream_id=7309,
        order=0,
    )
    upsert_without_signals(
        ChannelGroupM3UAccount,
        7315,
        channel_group_id=7307,
        m3u_account_id=7302,
        custom_properties={"fixture": True},
        enabled=True,
        auto_channel_sync=True,
        auto_sync_channel_start=73.0,
        auto_sync_channel_end=79.0,
        is_stale=False,
        last_seen=LIFECYCLE_MAIN_AT,
    )
    from core.scheduling import create_or_update_periodic_task

    m3u_task = create_or_update_periodic_task(
        task_name="m3u_account-refresh-7302",
        celery_task_path="apps.m3u.tasks.refresh_single_m3u_account",
        kwargs={"account_id": 7302},
        interval_hours=12,
        cron_expression="15 4 * * *",
        enabled=False,
    )
    M3UAccount.objects.filter(pk=7302).update(refresh_task=m3u_task)
    epg_task = create_or_update_periodic_task(
        task_name="epg_source-refresh-7305",
        celery_task_path="apps.epg.tasks.refresh_epg_data",
        kwargs={"source_id": 7305},
        interval_hours=24,
        cron_expression="30 3 * * 1-5",
        enabled=False,
    )
    EPGSource.objects.filter(pk=7305).update(refresh_task=epg_task)


def prepare_main_user():
    # Main deliberately lacks the Follower-only admin. This reproduces the old
    # wildcard identity mismatch without real credentials.
    User.objects.exclude(username="redundancy-fixture").delete()
    User.objects.filter(username="redundancy-fixture").delete()
    User.objects.filter(pk__in=(7316, 7317, 7318)).delete()
    group, _ = Group.objects.get_or_create(name="failovarr-fixture-group")
    content_type = ContentType.objects.get_for_model(User)
    permission = Permission.objects.get(
        content_type=content_type, codename=f"change_{User._meta.model_name}",
    )
    user = User.objects.create(
        id=7316,
        username="redundancy-fixture",
        password=make_password("synthetic-fixture-password"),
        api_key="synthetic-api-key",
        is_staff=True,
        is_superuser=True,
        is_active=True,
        user_level=0,
        stream_limit=2,
        avatar_config={"fixture": "main"},
        custom_properties={
            "xc_password": "synthetic-xc-password",
            "output_profile": 303,
            "output_format": "mpegts",
        },
    )
    user.groups.set([group])
    user.user_permissions.set([permission])
    user.channel_profiles.set([ChannelProfile.objects.get(pk=7312)])
    User.objects.create(
        username="redundancy-excluded",
        password=make_password("synthetic-excluded-password"),
        api_key="synthetic-excluded-api-key",
        is_active=True,
        user_level=0,
        custom_properties={"fixture": "excluded"},
    )
    User.objects.create(
        id=7317,
        username="redundancy-created",
        password=make_password("synthetic-created-password"),
        api_key="synthetic-created-api-key",
        is_active=False,
        user_level=0,
        custom_properties={"fixture": "created"},
    )
    User.objects.create(
        id=7318,
        username="redundancy-follow",
        password=make_password("synthetic-follow-password"),
        api_key="synthetic-follow-api-key",
        is_active=False,
        user_level=0,
        custom_properties={"fixture": "follow"},
    )


def prepare_follower_only_admin():
    User.objects.filter(username__in=(
        "redundancy-fixture", "redundancy-excluded", "redundancy-created", "redundancy-follow",
    )).delete()
    User.objects.filter(pk__in=(7399, 7400)).delete()
    Group.objects.get_or_create(name="failovarr-fixture-group")
    # Matching username with a different local primary key exercises update
    # semantics while proving the Follower's ID remains stable.
    User.objects.create(
        id=7399,
        username="redundancy-fixture",
        password="local-fixture-password-hash",
        api_key="local-fixture-api-key",
        is_active=False,
        user_level=1,
        custom_properties={"source": "follower-local"},
    )
    User.objects.create(
        id=7400,
        username="redundancy-excluded",
        password="local-excluded-password-hash",
        api_key="local-excluded-api-key",
        is_active=False,
        user_level=2,
        custom_properties={"source": "follower-excluded"},
    )
    User.objects.update_or_create(
        username="admin",
        defaults={
            "password": "local-admin-password-hash",
            "api_key": "local-admin-key",
            "is_active": True,
            "user_level": 10,
            "stream_limit": 0,
            "custom_properties": {"source": "slave-only"},
        },
    )


def configure(role: str, settings=None):
    selected_settings = settings or plugin_settings(role)
    manager = PluginManager()
    manager.discover_plugins(sync_db=True, force_reload=False, use_cache=False)
    config = PluginConfig.objects.get(key=PLUGIN_KEY)
    config.enabled = True
    config.ever_enabled = True
    config.settings = selected_settings
    config.save(update_fields=["enabled", "ever_enabled", "settings", "updated_at"])
    # The production plugin intentionally prefers its node-local assistant
    # config over the tiny Dispatcharr bootstrap mask. Keep this synthetic
    # probe on the same path whenever it changes roles or transport modes.
    save_node_config(selected_settings)
    dispatch_user = pwd.getpwnam("dispatch")
    os.chown(CONFIG_PATH, dispatch_user.pw_uid, dispatch_user.pw_gid)
    manager.discover_plugins(sync_db=False, force_reload=True, use_cache=False)
    return manager


if ACTION == "inspect":
    PluginManager().discover_plugins(sync_db=True, force_reload=False, use_cache=False)
    emit({
        "plugins": list(PluginConfig.objects.values("key", "name", "version", "enabled")),
        "profiles": list(OutputProfile.objects.order_by("id").values("id", "name")),
    })

elif ACTION == "legacy_config_migration_verify":
    # Install-CiPlugin discovered Failovarr as root after the helper wrote a
    # dispatch-owned legacy file. This probe runs as dispatch and proves both
    # the migrated file ownership and the real Assistant action remain usable.
    metadata = CONFIG_PATH.stat()
    dispatch_user = pwd.getpwnam("dispatch")
    manager = PluginManager()
    manager.discover_plugins(sync_db=True, force_reload=False, use_cache=False)
    result = manager.run_action(PLUGIN_KEY, "start_setup_assistant")
    probe = {
        "owner": metadata.st_uid,
        "group": metadata.st_gid,
        "mode": oct(metadata.st_mode & 0o777),
        "assistant": result.get("status"),
        "legacy_present": Path("/data/dispatcharr-redundancy-config.json").exists(),
    }
    emit(probe, all((
        probe["owner"] == dispatch_user.pw_uid,
        probe["group"] == dispatch_user.pw_gid,
        probe["mode"] == "0o600",
        probe["assistant"] == "success",
        probe["legacy_present"],
    )))

elif ACTION == "prepare_main":
    reset_handoff_state("leader", full_lab_reset=True)
    # Dispatcharr >= 0.34 rejects save() of a new row with an explicit pk;
    # bulk_create matches how Failovarr itself inserts imported records.
    upsert_without_signals(
        OutputProfile, 303,
        name="Synthetic HQ",
        command="ffmpeg",
        parameters="-synthetic-hardware cuda",
        locked=False,
        is_active=True,
    )
    manager = configure("leader")
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "prepare_slave":
    reset_handoff_state("follower", full_lab_reset=True)
    # Dispatcharr >= 0.34 rejects save() of a new row with an explicit pk;
    # bulk_create matches how Failovarr itself inserts imported records.
    upsert_without_signals(
        OutputProfile, 303,
        name="Synthetic HQ",
        command="ffmpeg",
        parameters="-synthetic-hardware qsv",
        locked=False,
        is_active=True,
    )
    manager = configure("follower")
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "prepare_cold_autostart":
    role = os.environ["FAILOVARR_TEST_ROLE"]
    settings = cold_settings(role)
    manager = configure(role, settings)
    if role == "leader":
        result = manager.run_action(PLUGIN_KEY, "export_now")
        emit(result, result.get("status") == "exported" and set(result["scope"]["domains"]) == set(FULL_DOMAINS))
    else:
        result = manager.run_action(PLUGIN_KEY, "validate_config")
        emit(result, result.get("status") == "success")

elif ACTION == "cold_autostart_status":
    role = os.environ["FAILOVARR_TEST_ROLE"]
    settings = cold_settings(role)
    from failovarr.autostart import get_redis_client

    owner = get_redis_client().get("failovarr:service_owner")
    owner = owner.decode("utf-8") if isinstance(owner, bytes) else str(owner or "")
    owner_pid = owner.split("-", 1)[0]
    command = ""
    if owner_pid.isdigit():
        try:
            command = Path(f"/proc/{owner_pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            pass
    state = ReplicationEngine(settings).status()["state"]
    imported_or_exported = state.get("last_export_at") if role == "leader" else state.get("last_import_at")
    probe = {"owner": owner, "command": command, "last_sync": imported_or_exported}
    emit(probe, bool(owner) and "uwsgi" in command and "celery" not in command and bool(imported_or_exported))

elif ACTION == "stop_current_service":
    manager = PluginManager()
    manager.discover_plugins(sync_db=True, force_reload=False, use_cache=False)
    result = manager.run_action(PLUGIN_KEY, "stop_service")
    emit(result, result.get("status") == "success")

elif ACTION == "slow_cold_start_lease":
    # Exercise the actual Redis lease with a deliberately slow initial
    # follower import. The lease refresh worker must already be active while
    # ``apply_latest`` blocks, otherwise a short real TTL expires here.
    from failovarr import autostart
    from failovarr.engine import BackgroundService

    class SlowColdStartEngine:
        config = SimpleNamespace(
            mode="shared_storage", client_access_mode="disabled",
            deployment_mode="cold_standby", import_on_start=True,
            interval_seconds=60,
        )
        logger = logging.getLogger("redundancy-ci")

        def recover_cold_standby(self):
            return None

        def is_authoritative(self):
            return False

        def apply_latest(self):
            time.sleep(6)
            return {"status": "applied", "message": "Synthetic delayed startup import"}

    original_ttl = autostart.LEASE_TTL_SECONDS
    client = autostart.get_redis_client()
    client.delete(autostart.LEADER_KEY, autostart.STOP_KEY, autostart.FLUSH_KEY)
    service = None
    try:
        autostart.LEASE_TTL_SECONDS = 3
        client, token = autostart.acquire_service_lease()
        service = BackgroundService(SlowColdStartEngine(), redis_client=client, lease_token=token)
        started = time.monotonic()
        service.start()
        elapsed = time.monotonic() - started
        ttl = int(client.ttl(autostart.LEADER_KEY))
        probe = {
            "delayed_import_seconds": round(elapsed, 1),
            "lease_ttl_after_import": ttl,
            "service_running": service.status().get("running"),
        }
        emit(probe, elapsed >= 6 and ttl > 0 and probe["service_running"])
    finally:
        if service is not None:
            service.stop()
        autostart.LEASE_TTL_SECONDS = original_ttl

elif ACTION == "export":
    manager = configure("leader")
    result = manager.run_action(PLUGIN_KEY, "export_now")
    emit(result, result.get("status") == "exported" and set(result["scope"]["domains"]) == set(FULL_DOMAINS))

elif ACTION == "preview_apply_verify":
    manager = configure("follower")
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    replay = manager.run_action(PLUGIN_KEY, "apply_latest")
    profile = OutputProfile.objects.get(pk=303)
    auto_created, _created = OutputProfile.objects.get_or_create(
        name="Synthetic sequence probe",
        defaults={
            "command": "ffmpeg",
            "parameters": "-synthetic",
            "locked": False,
            "is_active": True,
        },
    )
    result = {
        "preview": preview,
        "applied": applied,
        "replay": replay,
        "profile": {
            "id": profile.id,
            "name": profile.name,
            "uses_qsv_override": profile.parameters == "-synthetic-hardware qsv",
        },
        "sequence_advanced": auto_created.id > 303,
    }
    emit(result, all((
        preview.get("status") == "preview",
        applied.get("status") == "applied",
        replay.get("status") == "error",
        result["profile"]["uses_qsv_override"],
        result["sequence_advanced"],
    )))

elif ACTION == "shared_apply_verify":
    manager = configure("follower")
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    result = {"preview": preview, "applied": applied}
    emit(result, preview.get("status") == "preview" and applied.get("status") == "applied")

elif ACTION == "tamper_rejected":
    manager = configure("follower")
    latest_path = Path(SHARED_PATH) / "latest.json"
    pointer = json.loads(latest_path.read_bytes())
    object_name = pointer.get("object")
    if object_name is None:
        bundle_path = latest_path
    else:
        object_path = Path(str(object_name))
        if object_path.is_absolute() or ".." in object_path.parts:
            raise RuntimeError("Test bundle pointer is unsafe")
        bundle_path = Path(SHARED_PATH) / object_path
    original = bundle_path.read_bytes()
    try:
        envelope = json.loads(original)
        envelope["payload"]["source_node"] = "tampered-node"
        bundle_path.write_text(json.dumps(envelope), encoding="utf-8")
        result = manager.run_action(PLUGIN_KEY, "preview_latest")
    finally:
        bundle_path.write_bytes(original)
    probe = {
        "status": result.get("status"),
        "tamper_rejected": "hash mismatch" in result.get("message", ""),
    }
    emit(probe, probe["status"] == "error" and probe["tamper_rejected"])

elif ACTION == "prepare_graph_main":
    prepare_graph()
    prepare_main_user()
    manager = configure("leader", graph_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "prepare_graph_slave":
    cleanup_graph()
    prepare_follower_only_admin()
    manager = configure("follower", graph_settings("follower"))
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "export_graph":
    manager = configure("leader", graph_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "export_now")
    emit(result, result.get("status") == "exported")

elif ACTION == "invalid_user_section_is_rejected_atomically":
    manager = configure("follower", graph_settings("follower"))
    latest_path = Path(SHARED_PATH) / "latest.json"
    pointer = json.loads(latest_path.read_text(encoding="utf-8"))
    object_name = pointer.get("object")
    bundle_path = latest_path if object_name is None else Path(SHARED_PATH) / str(object_name)
    original = bundle_path.read_bytes()
    original_fixture = User.objects.get(username="redundancy-fixture")
    original_fixture_state = (
        original_fixture.pk, original_fixture.password, original_fixture.api_key,
        original_fixture.custom_properties.copy(),
    )
    log_output = io.StringIO()
    log_handler = logging.StreamHandler(log_output)
    root_logger = logging.getLogger()
    root_logger.addHandler(log_handler)
    try:
        envelope = json.loads(original)
        payload = envelope["payload"]
        context = {key: payload[key] for key in ("cluster_id", "source_node", "sequence", "created_at")}

        # A validly signed bundle with a changed GCM ciphertext must fail
        # before domain or account writes begin.
        tampered = json.loads(original)
        ciphertext = bytearray(base64.b64decode(tampered["payload"]["encrypted_users"]["ciphertext"]))
        ciphertext[0] ^= 1
        tampered["payload"]["encrypted_users"]["ciphertext"] = base64.b64encode(ciphertext).decode("ascii")
        tampered["payload_sha256"] = payload_hash(tampered["payload"])
        tampered["signature"] = sign_payload(tampered["payload"], SHARED_SECRET)
        bundle_path.write_text(json.dumps(tampered), encoding="utf-8")
        ciphertext_result = manager.run_action(PLUGIN_KEY, "apply_latest")
        fixture_after_ciphertext = User.objects.get(username="redundancy-fixture")
        ciphertext_unchanged = (
            not M3UAccount.objects.filter(pk=7302).exists()
            and not User.objects.filter(username="redundancy-created").exists()
            and not User.objects.filter(username="redundancy-follow").exists()
            and (
                fixture_after_ciphertext.pk,
                fixture_after_ciphertext.password,
                fixture_after_ciphertext.api_key,
                fixture_after_ciphertext.custom_properties,
            ) == original_fixture_state
        )

        snapshot = decrypt_user_snapshot(payload["encrypted_users"], SHARED_SECRET, context)
        snapshot["users"][0]["relationships"]["groups"] = "not-an-array"
        payload["encrypted_users"] = encrypt_user_snapshot(snapshot, SHARED_SECRET, context)
        envelope["payload_sha256"] = payload_hash(payload)
        envelope["signature"] = sign_payload(payload, SHARED_SECRET)
        bundle_path.write_text(json.dumps(envelope), encoding="utf-8")
        result = manager.run_action(PLUGIN_KEY, "apply_latest")

        # Missing selected relationship dependencies also fail before the
        # replication graph or any account is changed.
        dependency_envelope = json.loads(original)
        dependency_payload = dependency_envelope["payload"]
        dependency_snapshot = decrypt_user_snapshot(
            dependency_payload["encrypted_users"], SHARED_SECRET, context,
        )
        fixture_record = next(
            row for row in dependency_snapshot["users"]
            if row["fields"]["username"] == "redundancy-fixture"
        )
        fixture_record["relationships"]["channel_profiles"] = ["Missing Synthetic Channel Profile"]
        dependency_payload["encrypted_users"] = encrypt_user_snapshot(
            dependency_snapshot, SHARED_SECRET, context,
        )
        dependency_envelope["payload_sha256"] = payload_hash(dependency_payload)
        dependency_envelope["signature"] = sign_payload(dependency_payload, SHARED_SECRET)
        bundle_path.write_text(json.dumps(dependency_envelope), encoding="utf-8")
        dependency_result = manager.run_action(PLUGIN_KEY, "apply_latest")
        fixture_after_dependency = User.objects.get(username="redundancy-fixture")
        dependency_unchanged = (
            not M3UAccount.objects.filter(pk=7302).exists()
            and not User.objects.filter(username="redundancy-created").exists()
            and not User.objects.filter(username="redundancy-follow").exists()
            and (
                fixture_after_dependency.pk,
                fixture_after_dependency.password,
                fixture_after_dependency.api_key,
                fixture_after_dependency.custom_properties,
            ) == original_fixture_state
        )
    finally:
        bundle_path.write_bytes(original)
        root_logger.removeHandler(log_handler)
    fixture_after_schema = User.objects.get(username="redundancy-fixture")
    captured_logs = log_output.getvalue()
    sensitive_markers = (
        original_fixture.password, original_fixture.api_key,
        "local-admin-key", "local-excluded-api-key", "synthetic-api-key",
        "synthetic-xc-password", "synthetic-excluded-api-key",
        "synthetic-created-api-key", "synthetic-follow-api-key",
    )
    probe = {
        "status": result.get("status"),
        "ciphertext_rejected": ciphertext_result.get("status") == "error"
        and "authentication or decoding failed" in ciphertext_result.get("message", ""),
        "ciphertext_no_partial_changes": ciphertext_unchanged,
        "user_schema_rejected": "groups relationships" in result.get("message", ""),
        "dependency_rejected": dependency_result.get("status") == "error"
        and "missing Follower dependencies" in dependency_result.get("message", ""),
        "dependency_no_partial_changes": dependency_unchanged,
        "domain_unchanged": not M3UAccount.objects.filter(pk=7302).exists(),
        "user_unchanged": (
            (
                fixture_after_schema.pk,
                fixture_after_schema.password,
                fixture_after_schema.api_key,
                fixture_after_schema.custom_properties,
            ) == original_fixture_state
            and not User.objects.filter(username="redundancy-created").exists()
            and not User.objects.filter(username="redundancy-follow").exists()
        ),
        "credentials_hidden": not any(
            value and value in json.dumps({
                "ciphertext": ciphertext_result,
                "schema": result,
                "dependency": dependency_result,
            }) + captured_logs
            for value in sensitive_markers
        ),
    }
    emit(probe, probe["status"] == "error" and all(probe[key] for key in (
        "ciphertext_rejected", "ciphertext_no_partial_changes", "user_schema_rejected",
        "dependency_rejected", "dependency_no_partial_changes",
        "domain_unchanged", "user_unchanged", "credentials_hidden",
    )))

elif ACTION == "local_only_admin_does_not_block":
    manager = configure("follower", graph_settings("follower"))
    admin = User.objects.get(username="admin")
    original = (admin.pk, admin.api_key, dict(admin.custom_properties or {}))
    result = manager.run_action(PLUGIN_KEY, "preview_latest")
    admin.refresh_from_db()
    probe = {
        "status": result.get("status"),
        "main_user_selected": (result.get("user_import") or {}).get("selected") == 3,
        "credentials_hidden": not any(value in json.dumps(result) for value in (
            "synthetic-api-key", "synthetic-xc-password", "synthetic-excluded-api-key",
        )),
        "follower_only_admin_preserved": (admin.pk, admin.api_key, dict(admin.custom_properties or {})) == original,
    }
    emit(probe, probe["status"] == "preview" and all(probe[key] for key in (
        "main_user_selected", "credentials_hidden", "follower_only_admin_preserved",
    )))

elif ACTION == "apply_graph_verify":
    manager = configure("follower", graph_settings("follower"))
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    user = User.objects.get(username="redundancy-fixture")
    created_user = User.objects.get(username="redundancy-created")
    follow_user = User.objects.get(username="redundancy-follow")
    excluded_user = User.objects.get(username="redundancy-excluded")
    admin = User.objects.get(username="admin")
    account = M3UAccount.objects.get(pk=7302)
    channel = Channel.objects.get(pk=7310)
    channel_override = ChannelOverride.objects.get(pk=7311)
    membership = ChannelProfileMembership.objects.get(pk=7313)
    channel_stream = ChannelStream.objects.get(pk=7314)
    group_account = ChannelGroupM3UAccount.objects.get(pk=7315)
    epg_source = EPGSource.objects.get(pk=7305)
    m3u_cron = account.refresh_task.crontab
    epg_cron = epg_source.refresh_task.crontab
    probe = {
        "preview": preview,
        "applied": applied,
        "all_ids_present": all(
            model.objects.filter(pk=record_id).exists()
            for model, record_id in (
                (ServerGroup, 7301),
                (M3UAccount, 7302),
                (M3UAccountProfile, 7303),
                (M3UFilter, 7304),
                (EPGSource, 7305),
                (EPGData, 7306),
                (ChannelGroup, 7307),
                (Logo, 7308),
                (Stream, 7309),
                (Channel, 7310),
                (ChannelOverride, 7311),
                (ChannelProfile, 7312),
                (ChannelProfileMembership, 7313),
                (ChannelStream, 7314),
                (ChannelGroupM3UAccount, 7315),
            )
        ),
        "credentials_preserved": (
            account.username == "synthetic-user"
            and account.password == "synthetic-password"
        ),
        "user_fields_and_relationships_copied": (
            user.pk == 7399
            and user.api_key == "synthetic-api-key"
            and user.check_password("synthetic-fixture-password")
            and user.is_staff
            and user.is_superuser
            and not user.is_active
            and user.custom_properties.get("xc_password") == "synthetic-xc-password"
            and list(user.groups.values_list("name", flat=True)) == ["failovarr-fixture-group"]
            and list(user.channel_profiles.values_list("name", flat=True)) == ["Synthetic Clients"]
            and user.user_permissions.filter(codename=f"change_{User._meta.model_name}").exists()
        ),
        "selected_missing_user_created": (
            created_user.api_key == "synthetic-created-api-key"
            and created_user.check_password("synthetic-created-password")
            and created_user.is_active
        ),
        "main_active_state_followed": (
            follow_user.api_key == "synthetic-follow-api-key"
            and follow_user.check_password("synthetic-follow-password")
            and not follow_user.is_active
        ),
        "excluded_user_preserved": (
            excluded_user.pk == 7400
            and excluded_user.api_key == "local-excluded-api-key"
            and excluded_user.custom_properties == {"source": "follower-excluded"}
            and not excluded_user.is_active
        ),
        "follower_only_admin_survives_import": admin.api_key == "local-admin-key",
        "cron_schedules_preserved": (
            f"{m3u_cron.minute} {m3u_cron.hour} {m3u_cron.day_of_month} {m3u_cron.month_of_year} {m3u_cron.day_of_week}"
            == "15 4 * * *"
            and f"{epg_cron.minute} {epg_cron.hour} {epg_cron.day_of_month} {epg_cron.month_of_year} {epg_cron.day_of_week}"
            == "30 3 * * 1-5"
        ),
        "stable_channel_uuid": str(channel.uuid) == "00000000-0000-0000-0000-000000007310",
        "relations_preserved": all((
            channel.auto_created_by_id == 7302,
            channel.epg_data_id == 7306,
            channel_override.channel_id == 7310,
            membership.channel_profile_id == 7312 and membership.channel_id == 7310,
            channel_stream.channel_id == 7310 and channel_stream.stream_id == 7309,
            group_account.channel_group_id == 7307 and group_account.m3u_account_id == 7302,
        )),
        "optional_columns_preserved": all(
            model.objects.filter(pk=record_id, **optional_columns(model)).exists()
            for model, record_id in (
                (ChannelGroup, 7307), (Stream, 7309), (Channel, 7310), (ChannelOverride, 7311),
            )
        ),
        # Shows which columns this Dispatcharr image could actually exercise.
        "optional_columns_tested": sorted(
            f"{model.__name__}.{name}" for model in OPTIONAL_COLUMNS for name in optional_columns(model)
        ),
    }
    emit(probe, all((
        preview.get("status") == "preview",
        applied.get("status") == "applied",
        probe["all_ids_present"],
        probe["credentials_preserved"],
        probe["user_fields_and_relationships_copied"],
        probe["selected_missing_user_created"],
        probe["main_active_state_followed"],
        probe["excluded_user_preserved"],
        probe["follower_only_admin_survives_import"],
        probe["cron_schedules_preserved"],
        probe["stable_channel_uuid"],
        probe["relations_preserved"],
        probe["optional_columns_preserved"],
    )))

elif ACTION == "prepare_lifecycle_drift_slave":
    # Keep the exact Main identities and ChannelStream assignment, but make
    # Dispatcharr's provider lifecycle visibly diverge on the Follower.
    Stream.objects.filter(pk=7309).update(is_stale=True, last_seen=LIFECYCLE_STALE_AT)
    ChannelGroupM3UAccount.objects.filter(pk=7315).update(
        is_stale=True, last_seen=LIFECYCLE_STALE_AT,
    )
    emit({
        "stream_stale": Stream.objects.get(pk=7309).is_stale,
        "group_account_stale": ChannelGroupM3UAccount.objects.get(pk=7315).is_stale,
    }, Stream.objects.get(pk=7309).is_stale and ChannelGroupM3UAccount.objects.get(pk=7315).is_stale)

elif ACTION == "export_lifecycle":
    manager = configure("leader", graph_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "export_now")
    envelope = ReplicationEngine(graph_settings("leader")).latest_for_http()
    stream_record = next(row for row in envelope["payload"]["domains"]["streams"] if row["id"] == 7309)
    group_account_record = next(
        row for row in envelope["payload"]["domains"]["channel_group_m3u_accounts"] if row["id"] == 7315
    )
    lifecycle_schema = all(
        field in stream_record and field in group_account_record
        for field in ("is_stale", "last_seen")
    ) and not any(
        field in stream_record
        for field in ("current_viewers", "stream_stats", "stream_stats_updated_at", "local_file", "updated_at")
    )
    emit({**result, "lifecycle_schema": lifecycle_schema}, result.get("status") == "exported" and lifecycle_schema)

elif ACTION == "apply_lifecycle_verify":
    manager = configure("follower", graph_settings("follower"))
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    replay_preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    stream = Stream.objects.get(pk=7309)
    group_account = ChannelGroupM3UAccount.objects.get(pk=7315)
    channel_stream = ChannelStream.objects.get(channel_id=7310, stream_id=7309)
    probe = {
        "preview": preview,
        "applied": applied,
        "replay_preview": replay_preview,
        "lifecycle_converged": (
            stream.is_stale is False
            and stream.last_seen == LIFECYCLE_MAIN_AT
            and group_account.is_stale is False
            and group_account.last_seen == LIFECYCLE_MAIN_AT
        ),
        "assignment_unchanged": channel_stream.order == 0,
    }
    emit(probe, all((
        preview.get("status") == "preview",
        preview.get("summary", {}).get("update") == 2,
        applied.get("status") == "applied",
        replay_preview.get("summary") == {"create": 0, "update": 0, "delete": 0, "conflicts": 0},
        probe["lifecycle_converged"],
        probe["assignment_unchanged"],
    )))

elif ACTION == "force_reapply_lifecycle_verify":
    # The bundle is current, but the passive node has drifted locally after its
    # successful import. A normal replay remains rejected; force-reapply must
    # converge the selected state without accepting another bundle identity.
    Stream.objects.filter(pk=7309).update(is_stale=True, last_seen=LIFECYCLE_STALE_AT)
    ChannelGroupM3UAccount.objects.filter(pk=7315).update(
        is_stale=True, last_seen=LIFECYCLE_STALE_AT,
    )
    manager = configure("follower", graph_settings("follower"))
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    normal_replay = manager.run_action(PLUGIN_KEY, "apply_latest")
    forced = manager.run_action(PLUGIN_KEY, "force_import_latest")
    stream = Stream.objects.get(pk=7309)
    group_account = ChannelGroupM3UAccount.objects.get(pk=7315)
    probe = {
        "preview": preview,
        "normal_replay": normal_replay,
        "forced": forced,
        "lifecycle_converged": (
            stream.is_stale is False
            and stream.last_seen == LIFECYCLE_MAIN_AT
            and group_account.is_stale is False
            and group_account.last_seen == LIFECYCLE_MAIN_AT
        ),
    }
    emit(probe, all((
        preview.get("status") == "preview",
        preview.get("summary", {}).get("update") == 2,
        normal_replay.get("status") == "error",
        forced.get("status") == "applied",
        forced.get("forced_reapply") is True,
        probe["lifecycle_converged"],
    )))

elif ACTION == "recreate_channel_streams_main":
    upsert_without_signals(
        Stream,
        7317,
        name="Synthetic additional stream",
        url="https://stream.invalid/alternate.ts",
        m3u_account_id=7302,
        logo_url="https://assets.invalid/synthetic-logo.png",
        tvg_id="synthetic.channel",
        channel_group_id=7307,
        stream_profile_id=None,
        is_custom=False,
        stream_hash="synthetic-stream-hash-7317",
        is_adult=False,
        custom_properties={"fixture": True},
        stream_id=7317,
        stream_chno=73.2,
        is_catchup=True,
        catchup_days=2,
    )
    # This intentionally follows Stream-Mapparr's overwrite path: delete the
    # join rows, then bulk-create the desired ordered relation set.
    ChannelStream.objects.filter(channel_id=7310).delete()
    ChannelStream.objects.bulk_create([
        ChannelStream(channel_id=7310, stream_id=7317, order=0),
        ChannelStream(channel_id=7310, stream_id=7309, order=1),
    ])
    manager = configure("leader", graph_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "export_now")
    emit(result, result.get("status") == "exported")

elif ACTION == "prepare_channel_stream_mirror_follower":
    upsert_without_signals(
        Stream,
        7318,
        name="Synthetic follower-only stream",
        url="https://stream.invalid/follower-only.ts",
        m3u_account_id=7302,
        logo_url="https://assets.invalid/synthetic-logo.png",
        tvg_id="synthetic.channel",
        channel_group_id=7307,
        stream_profile_id=None,
        is_custom=False,
        stream_hash="synthetic-stream-hash-7318",
        is_adult=False,
        custom_properties={"fixture": True},
        stream_id=7318,
        stream_chno=73.3,
        is_catchup=True,
        catchup_days=2,
    )
    ChannelStream.objects.update_or_create(
        channel_id=7310, stream_id=7318, defaults={"order": 2},
    )
    manager = configure("follower", {
        **graph_settings("follower"), "mirror_channel_stream_assignments": True,
    })
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "apply_channel_stream_mirror_verify":
    settings = {
        **graph_settings("follower"), "mirror_channel_stream_assignments": True,
    }
    manager = configure("follower", settings)
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    assignments = list(
        ChannelStream.objects.filter(channel_id=7310)
        .order_by("order", "stream_id").values_list("id", "stream_id", "order")
    )
    probe = {
        "preview": preview,
        "applied": applied,
        "assignments": assignments,
        "assignment_streams": [(stream_id, order) for _id, stream_id, order in assignments],
        "recreated_relation_kept_local_id": any(
            record_id == 7314 and stream_id == 7309 and order == 1
            for record_id, stream_id, order in assignments
        ),
        "follower_only_assignment_removed": not ChannelStream.objects.filter(
            channel_id=7310, stream_id=7318,
        ).exists(),
    }
    emit(probe, all((
        preview.get("status") == "preview",
        preview.get("summary") == {"create": 2, "update": 1, "delete": 1, "conflicts": 0},
        applied.get("status") == "applied",
        probe["assignment_streams"] == [(7317, 0), (7309, 1)],
        probe["recreated_relation_kept_local_id"],
        probe["follower_only_assignment_removed"],
    )))

elif ACTION == "prepare_core_scope_main":
    stream_settings, _created = CoreSettings.objects.update_or_create(
        key="stream_settings",
        defaults={"name": "Stream Settings", "value": {"fixture": "main-stream"}},
    )
    main_value = dict(stream_settings.value or {})
    main_value["fixture"] = "main-stream"
    # Exercise Dispatcharr's effective empty default without encoding any
    # particular user-selected key combination in this fixture.
    main_value.pop("m3u_hash_key", None)
    stream_settings.value = main_value
    stream_settings.save(update_fields=["value"])
    CoreSettings.objects.update_or_create(
        key="dvr_settings",
        defaults={"name": "DVR Settings", "value": {"fixture": "main-dvr"}},
    )
    scoped = plugin_settings("leader")
    scoped.update({"domains": "core_settings", "core_setting_keys": "stream_settings"})
    manager = configure("leader", scoped)
    result = manager.run_action(PLUGIN_KEY, "export_now")
    emit(result, result.get("status") == "exported")

elif ACTION == "initialize_core_scope_verify":
    local_dvr, _created = CoreSettings.objects.update_or_create(
        key="dvr_settings",
        defaults={"name": "DVR Settings", "value": {"fixture": "follower-local-dvr"}},
    )
    local_id, local_value = local_dvr.id, local_dvr.value
    scoped = plugin_settings("follower")
    scoped.update({"domains": "core_settings", "core_setting_keys": "stream_settings"})
    configure("follower", scoped)
    follower_stream, _created = CoreSettings.objects.get_or_create(
        key="stream_settings", defaults={"name": "Stream Settings", "value": {}},
    )
    follower_value = dict(follower_stream.value or {})
    follower_value["m3u_hash_key"] = "url"
    follower_stream.value = follower_value
    follower_stream.save(update_fields=["value"])
    CoreSettings.invalidate_group_cache("stream_settings")
    engine = ReplicationEngine(scoped)
    blocked = engine.initialize_follower()
    adopted = engine.adopt_m3u_hash_key(blocked.get("payload_hash", ""))
    result = engine.initialize_follower()
    state = engine.status()["state"]
    preserved = CoreSettings.objects.get(key="dvr_settings")
    stream = CoreSettings.objects.get(key="stream_settings")
    probe = {
        "initialized": result,
        "hash_key_conflict": blocked.get("reason") == "m3u_hash_key_mismatch",
        "hash_key_adopted": adopted.get("status") == "adopted",
        "effective_hash_key": CoreSettings.get_m3u_hash_key(),
        "dvr_preserved": preserved.id == local_id and preserved.value == local_value,
        "stream_imported": stream.value.get("fixture") == "main-stream",
        "bundle_export_time_recorded": bool(state.get("last_import_bundle_created_at")),
    }
    emit(probe, all((
        result.get("status") == "initialized",
        probe["hash_key_conflict"],
        probe["hash_key_adopted"],
        probe["effective_hash_key"] == "",
        probe["dvr_preserved"],
        probe["stream_imported"],
        probe["bundle_export_time_recorded"],
    )))

elif ACTION == "serve_direct":
    # Remove the deliberately colliding record from the earlier conflict probe.
    OutputProfile.objects.filter(id=304, name="Synthetic direct profile").delete()
    # Dispatcharr >= 0.34 rejects save() of a new row with an explicit pk;
    # bulk_create matches how Failovarr itself inserts imported records.
    upsert_without_signals(
        OutputProfile, 404,
        name="Synthetic direct profile",
        command="ffmpeg",
        parameters="-synthetic-direct",
        locked=False,
        is_active=True,
    )
    manager = configure("leader", direct_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "start_service")
    emit(result, result.get("status") == "success" and result.get("running"))
    # ``stop_direct`` runs in a separate management process.  It signals the
    # elected service through Redis, so this process must wait for that signal
    # and exit before the handoff test is allowed to bind the same plugin port.
    # A fixed sleep here previously left an obsolete SetupServer on 9192.
    import failovarr as redundancy_plugin

    for _ in range(40):
        service = getattr(redundancy_plugin, "_service", None)
        if service is None or not service.status().get("running"):
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("Direct-pull service did not stop after its Redis stop signal")

elif ACTION == "direct_apply_verify":
    manager = configure("follower", direct_settings("follower"))
    preview = manager.run_action(PLUGIN_KEY, "preview_latest")
    applied = manager.run_action(PLUGIN_KEY, "apply_latest")
    profile = OutputProfile.objects.get(pk=404)
    probe = {
        "preview": preview,
        "applied": applied,
        "direct_profile": {"id": profile.id, "name": profile.name},
    }
    emit(probe, all((
        preview.get("status") == "preview",
        applied.get("status") == "applied",
        probe["direct_profile"]["id"] == 404,
    )))

elif ACTION == "singleton_probe":
    manager = configure("leader", direct_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "start_service")
    probe = {
        "status": result.get("status"),
        "already_running": "already running" in result.get("message", ""),
        "running": result.get("running"),
    }
    emit(probe, probe["status"] == "success" and probe["already_running"] and probe["running"])

elif ACTION == "save_export_cross_worker":
    # The service is deliberately owned by the detached serve_direct process.
    # Saving through the Assistant contract must signal that owner, wait for
    # its lease release, acquire the service locally and only then export.
    from failovarr.setup_assistant import SetupServer

    settings = direct_settings("leader")
    # This probe verifies the save path used when the user explicitly enables
    # service autostart. The detached process owns the previous lease; save()
    # must stop it, become the new owner and restart the service.
    settings["auto_start"] = True
    manager = configure("leader", settings)
    server = SetupServer(settings, logging.getLogger("redundancy-ci"))
    saved = server.save(settings)
    exported = server.export_now()
    stopped = manager.run_action(PLUGIN_KEY, "stop_service")
    probe = {"saved": saved, "exported": exported, "stopped": stopped}
    emit(probe, all((
        saved.get("status") == "success",
        saved.get("service", {}).get("running") is True,
        exported.get("status") == "exported",
        stopped.get("status") == "success",
    )))

elif ACTION == "stop_direct":
    manager = configure("leader", direct_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "stop_service")
    emit(result, result.get("status") == "success")

elif ACTION == "prepare_handoff_main":
    reset_handoff_state("leader")
    manager = configure("leader", handoff_settings("leader"))
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "prepare_handoff_slave":
    reset_handoff_state("follower")
    manager = configure("follower", handoff_settings("follower"))
    result = manager.run_action(PLUGIN_KEY, "validate_config")
    emit(result, result.get("status") == "success")

elif ACTION == "serve_handoff_main":
    settings = handoff_settings("leader")
    manager = configure("leader", settings)
    result = manager.run_action(PLUGIN_KEY, "start_service")
    emit(result, result.get("status") == "success" and result.get("running"))
    for _ in range(120):
        write_background_service_diagnostic(settings)
        time.sleep(1)
    write_background_service_diagnostic(settings)
    manager.run_action(PLUGIN_KEY, "stop_service")

elif ACTION == "serve_handoff_slave":
    settings = handoff_settings("follower")
    manager = configure("follower", settings)
    result = manager.run_action(PLUGIN_KEY, "start_service")
    emit(result, result.get("status") == "success" and result.get("running"))
    for _ in range(120):
        write_background_service_diagnostic(settings)
        time.sleep(1)
    write_background_service_diagnostic(settings)
    manager.run_action(PLUGIN_KEY, "stop_service")

elif ACTION == "request_handoff_verify":
    settings = handoff_settings("leader")
    manager = configure("leader", settings)
    queued = manager.run_action(PLUGIN_KEY, "handoff_to_peer")
    main_status = {}
    slave_status = {}
    # Startup, lease election and the two signed phases each cross independent
    # worker loops. Keep enough margin for a worst-case interval boundary.
    deadline = time.monotonic() + 100
    while time.monotonic() < deadline:
        main_status = ReplicationEngine(settings).peer_status()
        try:
            slave_status = fetch_status(settings["peer_url"], SHARED_SECRET)
        except Exception:
            slave_status = {}
        if (
            main_status.get("authoritative") is False
            and slave_status.get("authoritative") is True
            and slave_status.get("client_ready") is True
        ):
            break
        time.sleep(1)
    probe = {
        "queued": queued,
        "main": main_status,
        "slave": slave_status,
        "handoff_complete": (
            main_status.get("authoritative") is False
            and main_status.get("client_ready") is False
            and slave_status.get("authoritative") is True
            and slave_status.get("client_ready") is True
            and slave_status.get("applied_sequence", 0) >= main_status.get("exported_sequence", 0)
        ),
    }
    emit(probe, probe["queued"].get("status") == "queued" and probe["handoff_complete"])

else:
    raise RuntimeError(f"Unknown FAILOVARR_TEST_ACTION: {ACTION}")
