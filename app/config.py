from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_FY600_DEVICES: list[dict[str, Any]] = [
    {
        "name": "pump_house_tank",
        "tank_id": "pump_house_tank",
        "ip": "192.168.0.16",
        "port": 502,
        "unit": 1,
        "level_register": 0x008A,  # REQUIRES CONFIRMATION
        "setpoint_register": 0x0000,  # REQUIRES CONFIRMATION
        "output_register": 0x0087,  # REQUIRES CONFIRMATION
        "level_scale": 10.0,
        "setpoint_scale": 10.0,
        "output_scale": 10.0,
        "timeout": 2.0,
        "retries": 2,
        "retry_delay": 0.2,
        "reconnect_delay": 3.0,
        "stale_after_seconds": 30,
        "enabled": True,
    },
    {
        "name": "main_tank",
        "tank_id": "main_tank",
        "ip": "192.168.0.18",
        "port": 502,
        "unit": 1,
        "level_register": 0x008A,  # REQUIRES CONFIRMATION
        "setpoint_register": 0x0000,  # REQUIRES CONFIRMATION
        "output_register": 0x0087,  # REQUIRES CONFIRMATION
        "level_scale": 10.0,
        "setpoint_scale": 10.0,
        "output_scale": 10.0,
        "timeout": 2.0,
        "retries": 2,
        "retry_delay": 0.2,
        "reconnect_delay": 3.0,
        "stale_after_seconds": 30,
        "enabled": True,
    },
]


# Tank sizes; keep the same as src/config/devices.js in the frontend.
# capacity_liters is the volume at max_height_cm, or None when it is not known.
TANKS: dict[str, dict[str, Any]] = {
    "main_tank": {"max_height_cm": 165.0, "capacity_liters": 20000.0},
    "pump_house_tank": {"max_height_cm": 255.0, "capacity_liters": None},
}

DEVICE_LABELS: dict[str, str] = {
    "production_clean_room": "Production Clean Room",
    "assembly_clean_room": "Assembly Clean Room",
    "main_tank": "Main Tank",
    "pump_house_tank": "Pump Room Tank",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "0.0.0.0"
    port: int = 5000

    # Pressure
    pressure_production_ip: str = "192.168.0.8"
    pressure_production_unit: int = 1
    pressure_assembly_ip: str = "192.168.0.17"
    pressure_assembly_unit: int = 2
    pressure_port: int = 502
    pressure_register: int = 0
    pressure_poll_interval: float = 1.0
    # A gauge without a good reading for this long is reported OFFLINE
    pressure_offline_after_seconds: float = 10.0

    # FY600 water tank - legacy single-device defaults kept for compatibility
    fy600_ip: str = "192.168.0.16"
    fy600_unit: int = 1
    fy600_port: int = 502
    fy600_poll_interval: float = 1.0

    # New scalable FY600 registry. This remains configurable in code and via
    # environment overrides when a list is provided as a JSON string. If this
    # isn’t provided, the default registry above becomes the source of truth.
    fy600_devices: list[dict[str, Any]] = DEFAULT_FY600_DEVICES

    @field_validator("fy600_devices")
    @classmethod
    def validate_fy600_devices(
        cls, value: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError("fy600_devices must be a list of device dictionaries")

        required_keys = {
            "name",
            "tank_id",
            "ip",
            "port",
            "unit",
            "level_register",
            "setpoint_register",
            "output_register",
            "level_scale",
            "setpoint_scale",
            "output_scale",
            "timeout",
            "retries",
            "retry_delay",
            "reconnect_delay",
            "stale_after_seconds",
            "enabled",
        }

        for index, device in enumerate(value):
            if not isinstance(device, dict):
                raise ValueError(f"fy600_devices[{index}] must be a device object")

            missing = sorted(required_keys - set(device.keys()))
            if missing:
                raise ValueError(
                    f"fy600_devices[{index}] missing required keys: {', '.join(missing)}"
                )

            if not isinstance(device["name"], str) or not device["name"].strip():
                raise ValueError(
                    f"fy600_devices[{index}].name must be a non-empty string"
                )
            if not isinstance(device["tank_id"], str) or not device["tank_id"].strip():
                raise ValueError(
                    f"fy600_devices[{index}].tank_id must be a non-empty string"
                )
            if not isinstance(device["ip"], str) or not device["ip"].strip():
                raise ValueError(
                    f"fy600_devices[{index}].ip must be a non-empty string"
                )
            if not isinstance(device["port"], int):
                raise ValueError(f"fy600_devices[{index}].port must be an integer")
            if not isinstance(device["unit"], int):
                raise ValueError(f"fy600_devices[{index}].unit must be an integer")
            if not isinstance(device["enabled"], bool):
                raise ValueError(f"fy600_devices[{index}].enabled must be a boolean")

        return value

    # Storage protection
    # Readings are saved once per this many seconds per device; live values are
    # still polled and emitted on every poll. Keep it under 300: the water
    # consumption query ignores gaps longer than 5 minutes.
    db_save_interval_seconds: int = Field(default=60, ge=1, le=300)
    retention_days: int = Field(default=365, ge=1)
    history_max_rows: int = 5000
    cleanup_interval_hours: float = 6.0
    database_path: str = "./data/modbus.db"

    # Daily backup; an empty folder means "backups" next to the database
    backup_dir: str = ""
    backup_keep: int = Field(default=7, ge=1)
    backup_hour: int = Field(default=2, ge=0, le=23)

    # Alerts; the limits match the ones the dashboard shows
    pressure_min_pa: float = 5.0
    pressure_max_pa: float = 35.0
    tank_low_percent: float = 20.0
    alert_confirm_seconds: float = 10.0
    alert_clear_seconds: float = 60.0

    # Phone notifications; a channel is off while its values are empty
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    alert_email_to: str = ""


settings = Settings()
