"""Gateways da mesh AutoDomo: online/offline, lido pelo MQTT do proprio HA.

Cada gateway publica retido em .../<rede>/device/<id>/online o {"online":true,...}
e deixa o mesmo topico como "last will" {"online":false} - o broker grava quando
a conexao cai (keepalive de 30 s: ~45 s depois). Sem gateway, as luzes da mesh
nao obedecem o app/Alexa/HA, mas as entidades do HA continuam "disponiveis" com
o ultimo estado: e' isso que este modulo resolve, avisando o app.

Quem e' gateway: o aparelho que responde nos cadastrados ao AT+MESHNODES? (o
mesmo teste do mapa da mesh). Uma vez descoberto, fica gravado no app
(bridges/<ponte>/gateways) e nao e' mais testado. So' leitura - nenhum rele' muda.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import json
import logging
import re
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later

from .meshmap import ONLINE_TOPICS, _AtSession

_LOGGER = logging.getLogger(__name__)

# Offline por menos que isso nao conta: reinicio, OTA e o vigia do MQTT do
# gateway voltam em menos de 1 minuto.
GRACE_S = 120.0
# Aparelho que nao respondeu ao teste (ocupado/sem Wi-Fi): tenta de novo depois.
PROBE_RETRY_S = 1800.0

_RE_ONLINE = re.compile(r'"online"\s*:\s*(true|false)')
_RE_NODE = re.compile(r"NODE addr=0x[0-9a-fA-F]{1,4}")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _parse(payload: Any) -> dict[str, Any] | None:
    text = payload.decode(errors="replace") if isinstance(payload, bytes) else str(payload)
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("online"), bool):
            return data
    except ValueError:
        pass
    # Firmware ate' 0.1.49 cortava o JSON em 96 bytes (nome de placa longo).
    if m := _RE_ONLINE.search(text):
        return {"online": m.group(1) == "true"}
    return None


class GatewayWatch:
    """Uma por ponte. write(gw_id, campos) grava no app; changed() avisa que alguma rede mudou."""

    def __init__(
        self,
        hass: HomeAssistant,
        known: dict[str, Any] | None,
        write: Callable[[str, dict[str, Any]], Awaitable[None]],
        changed: Callable[[], None],
    ) -> None:
        self.hass = hass
        self._write = write
        self._changed = changed
        # gw_id -> {net, name, online (o que o app sabe)}
        self._gws: dict[str, dict[str, Any]] = {}
        for gw_id, row in (known or {}).items():
            if isinstance(row, dict):
                self._gws[gw_id] = {
                    "net": int(row.get("net") or 0),
                    "name": str(row.get("name") or gw_id),
                    "online": row.get("online"),
                }
        self._live: dict[str, bool] = {}
        self._base: dict[str, str] = {}
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._probed: dict[str, float] = {}
        self._unsubs: list[Callable[[], None]] = []
        self._tasks: set[asyncio.Task[None]] = set()

    async def async_start(self) -> None:
        if "mqtt" not in self.hass.config.components:
            return
        from homeassistant.components import mqtt  # noqa: PLC0415 - mqtt e' opcional

        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            return
        for topic in ONLINE_TOPICS:
            self._unsubs.append(await mqtt.async_subscribe(self.hass, topic, self._on_online, qos=1))

    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        for task in self._tasks:
            task.cancel()

    # ----- consulta (a ponte usa pra marcar as entidades da mesh) -----

    def nets(self) -> set[int]:
        return {g["net"] for g in self._gws.values()}

    def net_down(self, net: int) -> bool:
        """Rede com gateway conhecido e todos offline (ja' passado o GRACE_S)."""
        gws = [g for g in self._gws.values() if g["net"] == net]
        return bool(gws) and all(g["online"] is False for g in gws)

    # ----- MQTT -----

    @callback
    def _on_online(self, msg: Any) -> None:
        data = _parse(msg.payload)
        if data is None:
            return
        parts = msg.topic.rsplit("/", 4)  # [..base, rede, "device", id, "online"]
        if len(parts) < 5 or parts[2] != "device":
            return
        gw_id = parts[3][:40]
        self._base[gw_id] = msg.topic.rsplit("/", 1)[0]
        online = data["online"]
        self._live[gw_id] = online
        if gw_id in self._gws:
            self._on_change(gw_id, online)
        elif online and time.monotonic() - self._probed.get(gw_id, -PROBE_RETRY_S) >= PROBE_RETRY_S:
            self._probed[gw_id] = time.monotonic()
            net = int(parts[1]) if parts[1].isdigit() else int(data.get("network_id") or 0)
            task = self.hass.async_create_background_task(self._probe(gw_id, net), f"autodomo_gw_probe_{gw_id}")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @callback
    def _on_change(self, gw_id: str, online: bool) -> None:
        if online:
            if cancel := self._timers.pop(gw_id, None):
                cancel()
            if self._gws[gw_id]["online"] is not True:
                self._report(gw_id, True)
        elif self._gws[gw_id]["online"] is not False and gw_id not in self._timers:
            self._timers[gw_id] = async_call_later(self.hass, GRACE_S, partial(self._grace_over, gw_id))

    @callback
    def _grace_over(self, gw_id: str, _now: Any) -> None:
        self._timers.pop(gw_id, None)
        if self._live.get(gw_id) is False:
            self._report(gw_id, False)

    @callback
    def _report(self, gw_id: str, online: bool) -> None:
        gw = self._gws[gw_id]
        gw["online"] = online
        if name := self._ha_name(gw_id, gw["net"]):
            gw["name"] = name
        _LOGGER.info("gateway da mesh %s (%s) %s", gw["name"], gw_id, "online" if online else "OFFLINE")
        payload = {"online": online, "since": _now_ms(), "name": gw["name"], "net": gw["net"]}
        task = self.hass.async_create_background_task(self._write(gw_id, payload), f"autodomo_gw_write_{gw_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self._changed()

    def _ha_name(self, gw_id: str, net: int) -> str | None:
        """Nome do aparelho no HA: o id da mesh e' o fim do MAC (DEV_..A754 -> autodomo_0_42836)."""
        tail = gw_id[-4:]
        try:
            dev_id = int(tail, 16)
        except ValueError:
            return None
        device = dr.async_get(self.hass).async_get_device(identifiers={("mqtt", f"autodomo_{net}_{dev_id}")})
        if device is None:
            return None
        return (device.name_by_user or device.name or "")[:60] or None

    async def _probe(self, gw_id: str, net: int) -> None:
        base = self._base.get(gw_id)
        if base is None:
            return
        try:
            async with _AtSession(self.hass, base) as at:
                lines = await at.cmd("AT+MESHNODES?")
        except Exception:  # noqa: BLE001 - teste de descoberta nunca derruba a ponte
            _LOGGER.debug("teste de gateway %s falhou", gw_id, exc_info=True)
            return
        if not lines:
            self._probed[gw_id] = time.monotonic()  # sem resposta: tenta de novo depois
            return
        if not any(_RE_NODE.search(line) for line in lines):
            self._probed[gw_id] = float("inf")  # respondeu e nao cadastra a mesh: nao e' gateway
            return
        if gw_id in self._gws:
            return
        self._gws[gw_id] = {"net": net, "name": self._ha_name(gw_id, net) or f"Gateway {gw_id[-4:]}", "online": None}
        _LOGGER.info("gateway da mesh encontrado: %s (rede %d)", gw_id, net)
        self._on_change(gw_id, self._live.get(gw_id, True))
