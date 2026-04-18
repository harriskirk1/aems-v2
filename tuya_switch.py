"""
Tuya immersion heater switches — cloud API via tinytuya.

Supports multiple switches with independent price thresholds:
  main:  ON when price <= threshold_pence (default 6.0p — cheaper than gas at
         5.55p / 0.85 boiler efficiency = 6.53p effective cost per kWh of heat)
  guest: ON when price <= threshold_pence (default 0.0p — free/negative only)

Config in config.json:
    "tuya": {
        "api_key":    "ACCESS_ID",
        "api_secret": "ACCESS_SECRET",
        "region":     "eu",
        "switches": {
            "main":  {"device_id": "...", "threshold_pence": 6.0},
            "guest": {"device_id": "...", "threshold_pence": 0.0}
        }
    }

Switches with a placeholder or missing device_id are silently skipped so AEMS
continues to work while a switch is not yet installed.
"""

import logging

log = logging.getLogger("tuya_switch")

DP_SWITCH = "switch_1"


class ImmersionSwitch:
    """Single Tuya-cloud-controlled immersion switch."""

    def __init__(self, device_id: str, api_key: str, api_secret: str, region: str = "eu"):
        self._device_id  = device_id
        self._api_key    = api_key
        self._api_secret = api_secret
        self._region     = region

    def _cloud(self):
        import tinytuya
        return tinytuya.Cloud(
            apiRegion=self._region,
            apiKey=self._api_key,
            apiSecret=self._api_secret,
        )

    def _send(self, value: bool) -> bool:
        try:
            result = self._cloud().sendcommand(
                self._device_id,
                {"commands": [{"code": DP_SWITCH, "value": value}]},
            )
            if result.get("success") is False:
                log.error(f"Tuya {'ON' if value else 'OFF'} failed: {result}")
                return False
            log.info(f"Immersion {'ON' if value else 'OFF'} ({self._device_id[:8]}…)")
            return True
        except Exception as e:
            log.error(f"Tuya send error: {e}")
            return False

    def turn_on(self) -> bool:
        return self._send(True)

    def turn_off(self) -> bool:
        return self._send(False)

    def get_state(self) -> bool | None:
        try:
            data = self._cloud().getstatus(self._device_id)
            for item in data.get("result", []):
                if item.get("code") == DP_SWITCH:
                    return bool(item["value"])
            return None
        except Exception as e:
            log.error(f"Tuya get_state error: {e}")
            return None


class ImmersionSwitchBank:
    """Controls multiple named immersion switches with independent price thresholds."""

    def __init__(self, entries: list[dict]):
        # Each entry: {"label": "M", "switch": ImmersionSwitch, "threshold": 6.0}
        self._entries = entries

    @classmethod
    def from_config(cls, tuya_cfg: dict | None) -> "ImmersionSwitchBank":
        """
        Build from the 'tuya' block in config.json.

        New format: credentials at top level, per-device config under 'switches'.
        Legacy format: device_id at top level — treated as single guest switch (threshold 0).
        """
        if not tuya_cfg:
            return cls([])

        api_key    = tuya_cfg.get("api_key", "")
        api_secret = tuya_cfg.get("api_secret", "")
        region     = tuya_cfg.get("region", "eu")

        if not all([api_key, api_secret]):
            log.warning("Tuya api_key/api_secret missing — immersion control disabled")
            return cls([])

        switches_cfg = tuya_cfg.get("switches", {})
        if not switches_cfg and tuya_cfg.get("device_id"):
            switches_cfg = {"guest": {"device_id": tuya_cfg["device_id"], "threshold_pence": 0.0}}

        entries = []
        for name, sw_cfg in switches_cfg.items():
            device_id = sw_cfg.get("device_id", "")
            if not device_id or "PLACEHOLDER" in device_id.upper() or "YOUR_" in device_id.upper():
                log.info(f"Tuya switch '{name}' has no device_id yet — skipped")
                continue
            entries.append({
                "label":     name[0].upper(),
                "switch":    ImmersionSwitch(device_id, api_key, api_secret, region),
                "threshold": float(sw_cfg.get("threshold_pence", 0.0)),
            })

        return cls(entries)

    def set_for_slot(self, price_pence: float) -> str:
        """
        Send ON/OFF to each switch based on its threshold.
        Returns a display string e.g. 'M:ON G:OFF', or 'unconfigured'.
        """
        if not self._entries:
            return "unconfigured"
        parts = []
        for e in self._entries:
            should_on = price_pence <= e["threshold"]
            ok    = e["switch"].turn_on() if should_on else e["switch"].turn_off()
            state = ("ON" if should_on else "OFF") if ok else "ERR"
            parts.append(f"{e['label']}:{state}")
        return " ".join(parts)

    def display(self, price_pence: float) -> str:
        """
        Expected state string for display without making any API calls.
        Returns blank when all switches would be OFF (reduces table clutter).
        """
        if not self._entries:
            return ""
        parts = [
            f"{e['label']}:{'ON' if price_pence <= e['threshold'] else 'OFF'}"
            for e in self._entries
        ]
        return "" if all("OFF" in p for p in parts) else " ".join(parts)

    def get_states(self) -> list[dict]:
        """Query actual live state of all switches. Returns list of {label, state}."""
        return [{"label": e["label"], "state": e["switch"].get_state()} for e in self._entries]

    def __bool__(self) -> bool:
        return bool(self._entries)


def imm_display(price_pence: float, tuya_cfg: dict | None) -> str:
    """
    Compute expected immersion display string from config thresholds — no API call.
    Used for forecast display in CLI schedule table and web UI.

    Returns e.g. 'M:ON G:OFF', 'M:ON', or '' (blank when all OFF).
    """
    if not tuya_cfg:
        return ""
    switches_cfg = tuya_cfg.get("switches", {})
    if not switches_cfg and tuya_cfg.get("device_id"):
        switches_cfg = {"guest": {"device_id": tuya_cfg["device_id"], "threshold_pence": 0.0}}

    parts = []
    for name, sw_cfg in switches_cfg.items():
        device_id = sw_cfg.get("device_id", "")
        if not device_id or "PLACEHOLDER" in device_id.upper() or "YOUR_" in device_id.upper():
            continue
        threshold = float(sw_cfg.get("threshold_pence", 0.0))
        parts.append(f"{name[0].upper()}:{'ON' if price_pence <= threshold else 'OFF'}")

    if not parts or all("OFF" in p for p in parts):
        return ""
    return " ".join(parts)
