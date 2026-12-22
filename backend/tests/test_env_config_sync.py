"""
.env must not undo what an administrator saved in the Admin Panel.

Regression: every API start copied the settings into the config table. A key
saved in the panel was replaced by the one in .env, and variables that
docker-compose.yml does not pass (ROSAPI, push options) were reset to their
defaults. Needs TEST_DATABASE_URL, like test_update_uploads.py.
"""

import pytest
from sqlalchemy import select

import logging_module.logger as lm_logger
from api.app import ENV_CONFIG_KEYS, _reconfigure_logging_from_db, _sync_env_config_to_db
from api.config import Settings
from api.routes.admin import bulk_update_config
from api.schemas import ConfigBulkUpdate
from logging_module.handlers import MultiHandler, SyslogHandler
from models import Config
from tests.test_update_uploads import (  # noqa: F401  (fixtures)
    TEST_DATABASE_URL, add_user, db_manager, fake_request, migrated_database, session,
)

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")

SEEDED = {"polka_auth_api_key": "", "polka_auth_enabled": "false", "polka_auth_timeout": "5",
          "rosapi_auth_password": "", "push_ignore_file_masks": "Thumbs.db", "pim_api_token": "",
          "enable_syslog": "false", "syslog_host": "", "syslog_port": "514"}


@pytest.fixture
async def start(session, monkeypatch):  # noqa: F811
    """start(NAME=value): start the API with these variables; returns the config table."""
    for key in ENV_CONFIG_KEYS:
        for name in (key, f"enable_{key.removesuffix('_enabled')}"):
            monkeypatch.delenv(name.upper(), raising=False)
    session.add_all(Config(key=k, value=v) for k, v in SEEDED.items())
    await session.commit()

    async def run(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        await _sync_env_config_to_db(Settings(_env_file=None))
        await session.rollback()
        return dict((await session.execute(select(Config.key, Config.value))).all())

    return run


async def save_in_panel(session, **values):  # noqa: F811
    await bulk_update_config(ConfigBulkUpdate(configs=values), request=fake_request(),
                             current_user=await add_user(session, "admin2"), db=session)


def test_every_key_is_a_setting():
    assert set(ENV_CONFIG_KEYS) <= set(Settings.model_fields)


async def test_env_decides_until_the_panel_does(start, session):  # noqa: F811
    assert (await start(POLKA_AUTH_API_KEY="env-1"))["polka_auth_api_key"] == "env-1"
    assert (await start(POLKA_AUTH_API_KEY="env-2"))["polka_auth_api_key"] == "env-2"

    await save_in_panel(session, polka_auth_api_key="panel", pim_api_token="panel-token")

    config = await start(POLKA_AUTH_API_KEY="env-3", PIM_API_TOKEN="env-token", POLKA_AUTH_TIMEOUT="9")
    assert config["polka_auth_api_key"] == "panel"
    assert config["pim_api_token"] == "panel-token"
    assert config["polka_auth_timeout"] == "9"  # not saved in the panel
    # An empty variable, as docker-compose passes for an unset one
    assert (await start(POLKA_AUTH_API_KEY=""))["polka_auth_api_key"] == "panel"


async def test_a_value_emptied_in_the_panel_stays_empty(start, session):  # noqa: F811
    await start(POLKA_AUTH_API_KEY="env")
    await save_in_panel(session, polka_auth_api_key="")
    assert (await start())["polka_auth_api_key"] == ""


async def test_missing_variables_change_nothing(start, session):  # noqa: F811
    await save_in_panel(session, rosapi_auth_password="secret", push_ignore_file_masks="Thumbs.db,*.tmp")
    config = await start()
    assert config == {**SEEDED, "rosapi_auth_password": "secret", "push_ignore_file_masks": "Thumbs.db,*.tmp"}


async def test_toggle_aliases(start):
    assert (await start(ENABLE_POLKA_AUTH="true"))["polka_auth_enabled"] == "true"


async def test_syslog_follows_the_database(start, session, monkeypatch):  # noqa: F811
    handler = MultiHandler()
    handler.add_handler(SyslogHandler(host="env.example", port=514, protocol="UDP"))
    monkeypatch.setattr(lm_logger, "_global_handler", handler)
    await start(ENABLE_SYSLOG="true", SYSLOG_HOST="env.example")
    await save_in_panel(session, syslog_host="panel.example")
    await start()

    await _reconfigure_logging_from_db()

    assert [h.host for h in handler.handlers] == ["panel.example"]
