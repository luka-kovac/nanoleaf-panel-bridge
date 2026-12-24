import copy
import html
import json
import math
import os
import signal
import struct
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import paho.mqtt.client as mqtt
import requests

from management import Management
from onboarding import RUNTIME
from output import OutputWorker, Target
from reporting import ReportingWorker

# ----------------------------
# Configuration helpers
# ----------------------------


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default

    return raw.lower() in {"1", "true", "yes", "on"}


def env_int(
    name: str,
    default: int,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    value = int(os.environ.get(name, str(default)))

    if minimum is not None:
        value = max(minimum, value)

    if maximum is not None:
        value = min(maximum, value)

    return value


def env_float(
    name: str,
    default: float,
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
) -> float:
    value = float(os.environ.get(name, str(default)))

    if minimum is not None:
        value = max(minimum, value)

    if maximum is not None:
        value = min(maximum, value)

    return value


ADDON_OPTIONS_FILE = Path(os.environ.get("ADDON_OPTIONS_FILE", "/data/options.json"))


def load_addon_options() -> dict:
    """Read Home Assistant add-on options when running under Supervisor.

    Environment variables remain supported so the bridge can still run as a plain
    Python script or Docker container outside Home Assistant OS.
    """
    if not ADDON_OPTIONS_FILE.exists():
        return {}

    try:
        data = json.loads(ADDON_OPTIONS_FILE.read_text())
    except Exception as exc:
        print(f"Could not read add-on options from {ADDON_OPTIONS_FILE}: {exc}")
        return {}

    if not isinstance(data, dict):
        print(f"Ignoring add-on options because {ADDON_OPTIONS_FILE} did not contain an object")
        return {}

    return data


ADDON_OPTIONS = {**load_addon_options(), **RUNTIME}


def config_value(option_name: str, env_name: str, default: Any = None, *, allow_empty: bool = False) -> Any:
    if option_name in ADDON_OPTIONS:
        value = ADDON_OPTIONS[option_name]
        if allow_empty or value not in (None, ""):
            return value

    if env_name in os.environ:
        value = os.environ.get(env_name)
        if allow_empty or value not in (None, ""):
            return value

    return default


def config_required(option_name: str, env_name: str) -> str:
    value = config_value(option_name, env_name)
    if value in (None, ""):
        raise RuntimeError(
            f"Missing required configuration option '{option_name}' "
            f"or environment variable '{env_name}'"
        )
    return str(value)


def parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).lower() in {"1", "true", "yes", "on"}


def config_bool(option_name: str, env_name: str, default: bool) -> bool:
    return parse_bool(config_value(option_name, env_name, default), default)


def config_int(option_name: str, env_name: str, default: int, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    value = int(config_value(option_name, env_name, default))
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def config_float(option_name: str, env_name: str, default: float, minimum: Optional[float] = None, maximum: Optional[float] = None) -> float:
    value = float(config_value(option_name, env_name, default))
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def bounded_int(
    value: int | float,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    value = int(round(float(value)))

    if minimum is not None:
        value = max(minimum, value)

    if maximum is not None:
        value = min(maximum, value)

    return value


# ----------------------------
# Configuration
# ----------------------------

NANOLEAF_IP = config_required("nanoleaf_ip", "NANOLEAF_IP")
NANOLEAF_TOKEN = config_required("nanoleaf_token", "NANOLEAF_TOKEN")

MQTT_HOST = str(config_value("mqtt_host", "MQTT_HOST", "localhost"))
MQTT_PORT = config_int("mqtt_port", "MQTT_PORT", 1883)
MQTT_USER = config_value("mqtt_user", "MQTT_USER", None)
MQTT_PASS = config_value("mqtt_password", "MQTT_PASS", None, allow_empty=True)

if MQTT_USER == "":
    MQTT_USER = None
if MQTT_PASS == "":
    MQTT_PASS = None

DISCOVERY_PREFIX = str(config_value("discovery_prefix", "DISCOVERY_PREFIX", "homeassistant"))
BASE_TOPIC = str(config_value("base_topic", "BASE_TOPIC", "nanoleaf_bridge/shapes"))

DEVICE_ID = str(
    config_value(
        "device_id",
        "DEVICE_ID",
        f"nanoleaf_shapes_{NANOLEAF_IP.replace('.', '_')}",
    )
)
DEVICE_NAME = str(config_value("device_name", "DEVICE_NAME", "Nanoleaf Shapes"))

NANOLEAF_BASE_URL = f"http://{NANOLEAF_IP}:16021/api/v1/{NANOLEAF_TOKEN}"

# Output mode:
#   OUTPUT_MODE=stream  -> extControl UDP streaming
#   OUTPUT_MODE=rest    -> REST static custom effect fallback
OUTPUT_MODE = str(config_value("output_mode", "OUTPUT_MODE", "stream")).lower()
USE_STREAMING = OUTPUT_MODE in {"stream", "udp", "extcontrol", "ext_control"}

# Debug logging. Leave disabled for normal use to avoid repeated stream/global
# state messages in the add-on log. Enable when diagnosing Nanoleaf/API issues.
DEBUG_LOGGING = config_bool("debug_logging", "DEBUG_LOGGING", False)


RENDER_DEBOUNCE_SECONDS = config_float(
    "render_debounce_seconds",
    "RENDER_DEBOUNCE_SECONDS",
    0.15,
    minimum=0.0,
)

# For a Home Assistant add-on, the default is persistent add-on data.
STATE_FILE = Path(str(config_value("state_file", "STATE_FILE", "/data/nanoleaf_panel_state.json")))

RENDER_ON_STARTUP = config_bool("render_on_startup", "RENDER_ON_STARTUP", False)
RESTORE_ONLY_IF_NANOLEAF_ON = config_bool(
    "restore_only_if_nanoleaf_on",
    "RESTORE_ONLY_IF_NANOLEAF_ON",
    True,
)

FORCE_GLOBAL_ON_ON_RENDER = config_bool(
    "force_global_on_on_render",
    "FORCE_GLOBAL_ON_ON_RENDER",
    True,
)

FORCE_GLOBAL_BRIGHTNESS_ON_RENDER = config_bool(
    "force_global_brightness_on_render",
    "FORCE_GLOBAL_BRIGHTNESS_ON_RENDER",
    True,
)
GLOBAL_BRIGHTNESS_VALUE = config_int(
    "global_brightness_value",
    "GLOBAL_BRIGHTNESS_VALUE",
    100,
    minimum=1,
    maximum=100,
)

# When selecting native Nanoleaf effects or bridge pseudo-effects from Home
# Assistant, preserve the last known Nanoleaf global brightness instead of
# forcing effects back to GLOBAL_BRIGHTNESS_VALUE.
REMEMBER_EFFECT_BRIGHTNESS = config_bool(
    "remember_effect_brightness",
    "REMEMBER_EFFECT_BRIGHTNESS",
    True,
)

TURN_GLOBAL_OFF_WHEN_FRAME_EMPTY = config_bool(
    "turn_global_off_when_frame_empty",
    "TURN_GLOBAL_OFF_WHEN_FRAME_EMPTY",
    True,
)

SYNC_GLOBAL_STATE = config_bool("sync_global_state", "SYNC_GLOBAL_STATE", True)
GLOBAL_SYNC_INTERVAL_SECONDS = config_float(
    "global_sync_interval_seconds",
    "GLOBAL_SYNC_INTERVAL_SECONDS",
    5.0,
    minimum=1.0,
)

RESTORE_FRAMEBUFFER_WHEN_GLOBAL_TURNS_ON = config_bool(
    "restore_framebuffer_when_global_turns_on",
    "RESTORE_FRAMEBUFFER_WHEN_GLOBAL_TURNS_ON",
    True,
)

PUBLISH_EFFECTIVE_OFF_WHEN_GLOBAL_OFF = config_bool(
    "publish_effective_off_when_global_off",
    "PUBLISH_EFFECTIVE_OFF_WHEN_GLOBAL_OFF",
    True,
)

# Effects dropdown on the All Panels MQTT light.
ENABLE_NANOLEAF_EFFECTS = config_bool(
    "enable_nanoleaf_effects",
    "ENABLE_NANOLEAF_EFFECTS",
    True,
)
BRIDGE_EFFECT_NAME = str(
    config_value("bridge_effect_name", "BRIDGE_EFFECT_NAME", "Bridge Framebuffer")
)

# Bridge-side pseudo effects. These are rendered by bridge.py using the
# framebuffer colours rather than selecting a native Nanoleaf scene.
ENABLE_BRIDGE_EFFECTS = config_bool(
    "enable_bridge_effects",
    "ENABLE_BRIDGE_EFFECTS",
    True,
)
SPARKLE_EFFECT_NAME = str(
    config_value("sparkle_effect_name", "SPARKLE_EFFECT_NAME", "Bridge Sparkle")
)
SPARKLE_INTERVAL_SECONDS = config_float(
    "sparkle_interval_seconds",
    "SPARKLE_INTERVAL_SECONDS",
    0.12,
    minimum=0.02,
    maximum=10.0,
)
SPARKLE_MIN_MULTIPLIER = config_float(
    "sparkle_min_multiplier",
    "SPARKLE_MIN_MULTIPLIER",
    0.35,
    minimum=0.0,
    maximum=1.0,
)
SPARKLE_MAX_MULTIPLIER = config_float(
    "sparkle_max_multiplier",
    "SPARKLE_MAX_MULTIPLIER",
    1.0,
    minimum=0.0,
    maximum=1.0,
)
if SPARKLE_MAX_MULTIPLIER < SPARKLE_MIN_MULTIPLIER:
    SPARKLE_MIN_MULTIPLIER, SPARKLE_MAX_MULTIPLIER = (
        SPARKLE_MAX_MULTIPLIER,
        SPARKLE_MIN_MULTIPLIER,
    )
SPARKLE_SMOOTHING = config_float(
    "sparkle_smoothing",
    "SPARKLE_SMOOTHING",
    0.65,
    minimum=0.0,
    maximum=0.99,
)

# Smooth Blaze-style sparkle settings. The old sparkle behaviour picked random
# target brightness values at intervals, which can look jumpy. These settings
# instead generate a continuous per-panel brightness wave so the effect moves
# more like Nanoleaf's built-in Blaze scene.
SPARKLE_BLAZE_SPEED = config_float(
    "sparkle_blaze_speed",
    "SPARKLE_BLAZE_SPEED",
    0.45,
    minimum=0.01,
    maximum=5.0,
)
SPARKLE_BLAZE_SPATIAL_SCALE = config_float(
    "sparkle_blaze_spatial_scale",
    "SPARKLE_BLAZE_SPATIAL_SCALE",
    0.010,
    minimum=0.0,
    maximum=0.2,
)
SPARKLE_BLAZE_SECONDARY_AMOUNT = config_float(
    "sparkle_blaze_secondary_amount",
    "SPARKLE_BLAZE_SECONDARY_AMOUNT",
    0.35,
    minimum=0.0,
    maximum=1.0,
)

# extControl streaming options
EXTCONTROL_PORT = config_int(
    "extcontrol_port",
    "EXTCONTROL_PORT",
    60222,
    minimum=1,
    maximum=65535,
)
STREAM_FPS = config_float("stream_fps", "STREAM_FPS", 25.0, minimum=1.0, maximum=60.0)

# Nanoleaf transition time is in tenths of a second.
# 0 = immediate, 1 = 100 ms, 10 = 1 second.
STREAM_TRANSITION_TIME = config_int(
    "stream_transition_time",
    "STREAM_TRANSITION_TIME",
    1,
    minimum=0,
    maximum=65535,
)

EXTCONTROL_REENABLE_INTERVAL_SECONDS = config_float(
    "extcontrol_reenable_interval_seconds",
    "EXTCONTROL_REENABLE_INTERVAL_SECONDS",
    30.0,
    minimum=5.0,
)

# Layout / preview publishing. The preview is published as an MQTT image entity
# using raw SVG bytes. The layout JSON is retained separately for dashboards,
# custom cards, or external tools.
ENABLE_LAYOUT_PREVIEW = config_bool(
    "enable_layout_preview",
    "ENABLE_LAYOUT_PREVIEW",
    True,
)
LAYOUT_PREVIEW_DEBOUNCE_SECONDS = config_float(
    "layout_preview_debounce_seconds",
    "LAYOUT_PREVIEW_DEBOUNCE_SECONDS",
    0.25,
    minimum=0.0,
)
LAYOUT_PREVIEW_PADDING = config_int(
    "layout_preview_padding",
    "LAYOUT_PREVIEW_PADDING",
    24,
    minimum=0,
    maximum=500,
)
LAYOUT_PREVIEW_PANEL_RADIUS_MULTIPLIER = config_float(
    "layout_preview_panel_radius_multiplier",
    "LAYOUT_PREVIEW_PANEL_RADIUS_MULTIPLIER",
    0.42,
    minimum=0.05,
    maximum=2.0,
)
LAYOUT_PREVIEW_MIN_PANEL_RADIUS = config_float(
    "layout_preview_min_panel_radius",
    "LAYOUT_PREVIEW_MIN_PANEL_RADIUS",
    18.0,
    minimum=1.0,
    maximum=500.0,
)
LAYOUT_PREVIEW_LABELS = config_bool(
    "layout_preview_labels",
    "LAYOUT_PREVIEW_LABELS",
    True,
)
LAYOUT_PREVIEW_BACKGROUND = str(
    config_value("layout_preview_background", "LAYOUT_PREVIEW_BACKGROUND", "#101418")
)
LAYOUT_PREVIEW_STROKE = str(
    config_value("layout_preview_stroke", "LAYOUT_PREVIEW_STROKE", "#d7dde5")
)

# Painter brush light. This is an MQTT-discovered helper light that does not
# control the Nanoleaf directly. A dashboard can use Home Assistant's native
# light colour/brightness picker on this entity, and a custom painter card can
# read its state as the current brush.
ENABLE_PAINTER_BRUSH = config_bool(
    "enable_painter_brush",
    "ENABLE_PAINTER_BRUSH",
    True,
)
PAINTER_BRUSH_NAME = str(
    config_value("painter_brush_name", "PAINTER_BRUSH_NAME", "Panel Painter Brush")
)
PAINTER_BRUSH_DEFAULT_BRIGHTNESS = config_int(
    "painter_brush_default_brightness",
    "PAINTER_BRUSH_DEFAULT_BRIGHTNESS",
    200,
    minimum=1,
    maximum=255,
)
PAINTER_BRUSH_DEFAULT_COLOR = str(
    config_value("painter_brush_default_color", "PAINTER_BRUSH_DEFAULT_COLOR", "#ff66cc")
)


# ----------------------------
# Data model
# ----------------------------


@dataclass
class Panel:
    panel_id: int
    x: int = 0
    y: int = 0
    shape_type: Optional[int] = None
    orientation: int = 0


@dataclass
class Zone:
    zone_id: str
    name: str
    panel_ids: List[int]
    # Scales brightness commands sent to this zone.
    # 1.0 = unchanged, 0.5 = half brightness.
    brightness_multiplier: float = 1.0
    # Hard cap after scaling, in Home Assistant brightness units.
    # 255 = no cap, 128 = about 50%.
    max_brightness: int = 255


def slugify_identifier(value: str) -> str:
    value = value.strip().lower()
    chars = []
    previous_underscore = False

    for char in value:
        if char.isalnum():
            chars.append(char)
            previous_underscore = False
        elif not previous_underscore:
            chars.append("_")
            previous_underscore = True

    slug = "".join(chars).strip("_")
    return slug or "zone"


def parse_panel_ids(raw_value: Any) -> List[int]:
    if raw_value is None:
        return []

    if isinstance(raw_value, str):
        # Accept either "1,2,3" or a JSON-style string such as "[1, 2, 3]".
        text = raw_value.strip()
        if not text:
            return []

        if text.startswith("["):
            try:
                raw_value = json.loads(text)
            except json.JSONDecodeError:
                raw_value = text.split(",")
        else:
            raw_value = text.split(",")

    if not isinstance(raw_value, list):
        return []

    panel_ids: List[int] = []
    for item in raw_value:
        try:
            panel_ids.append(int(item))
        except (TypeError, ValueError):
            print(f"Ignoring invalid zone panel id: {item!r}")

    # Preserve order while removing duplicates.
    seen = set()
    result = []
    for panel_id in panel_ids:
        if panel_id not in seen:
            seen.add(panel_id)
            result.append(panel_id)

    return result


def parse_zone_brightness_multiplier(raw_value: Any) -> float:
    if raw_value in (None, ""):
        return 1.0

    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        print(f"Ignoring invalid zone brightness_multiplier: {raw_value!r}")
        return 1.0

    # Accept either 0.5 style or 50 style percentage input.
    if value > 1.0 and value <= 100.0:
        value = value / 100.0

    return max(0.0, min(1.0, value))


def parse_zone_max_brightness(raw_value: Any) -> int:
    if raw_value in (None, ""):
        return 255

    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        print(f"Ignoring invalid zone max_brightness: {raw_value!r}")
        return 255

    # Accept 0.0-1.0 as a fraction, 1-100 as a percentage, or 0-255 as HA brightness.
    if 0.0 <= value <= 1.0:
        value = value * 255.0
    elif 1.0 < value <= 100.0:
        value = (value / 100.0) * 255.0

    return bounded_int(value, minimum=0, maximum=255)


def zone_effective_max_brightness(zone: Zone) -> int:
    multiplier_cap = bounded_int(255 * zone.brightness_multiplier, minimum=0, maximum=255)
    return min(zone.max_brightness, multiplier_cap)


def scale_zone_brightness(zone: Zone, brightness: int | float) -> int:
    scaled = float(clamp(brightness)) * zone.brightness_multiplier
    return bounded_int(scaled, minimum=0, maximum=zone.max_brightness)


def percent(value):
    number = float(value)
    if not 0 <= number <= 100:
        raise ValueError("Brightness percentage must be between 0 and 100")
    return number


def load_zones_from_options(valid_panel_ids: set[int]) -> List[Zone]:
    raw_zones = ADDON_OPTIONS.get("zones", [])

    if isinstance(raw_zones, str):
        try:
            raw_zones = json.loads(raw_zones)
        except json.JSONDecodeError:
            print("Ignoring zones option because it was not valid JSON")
            return []

    if raw_zones is None:
        return []

    if not isinstance(raw_zones, list):
        print("Ignoring zones option because it is not a list")
        return []

    zones: List[Zone] = []
    used_ids: set[str] = set()

    for index, item in enumerate(raw_zones, start=1):
        if not isinstance(item, dict):
            print(f"Ignoring zone #{index}; expected an object")
            continue

        name = str(item.get("name") or f"Zone {index}")
        zone_id = slugify_identifier(str(item.get("id") or name))

        if zone_id in used_ids:
            base_zone_id = zone_id
            suffix = 2
            while f"{base_zone_id}_{suffix}" in used_ids:
                suffix += 1
            zone_id = f"{base_zone_id}_{suffix}"

        panel_ids = parse_panel_ids(item.get("panels"))
        unknown_panel_ids = [panel_id for panel_id in panel_ids if panel_id not in valid_panel_ids]
        panel_ids = [panel_id for panel_id in panel_ids if panel_id in valid_panel_ids]

        if unknown_panel_ids:
            print(
                f"Zone '{name}' references unknown Nanoleaf panels; ignoring: "
                f"{unknown_panel_ids}"
            )

        if not panel_ids:
            print(f"Ignoring zone '{name}' because it has no valid panels")
            continue

        brightness_multiplier = parse_zone_brightness_multiplier(
            item.get("brightness_multiplier", item.get("brightness_scale", item.get("multiplier")))
        )
        max_brightness = parse_zone_max_brightness(
            item.get("max_brightness", item.get("brightness_max"))
        )

        # Explicit percentage fields take precedence over the legacy mixed units.
        if item.get("brightness_multiplier_percent") is not None:
            brightness_multiplier = percent(item["brightness_multiplier_percent"]) / 100
        if item.get("max_brightness_percent") is not None:
            max_brightness = clamp(percent(item["max_brightness_percent"]) * 255 / 100)
        used_ids.add(zone_id)
        zones.append(
            Zone(
                zone_id=zone_id,
                name=name,
                panel_ids=panel_ids,
                brightness_multiplier=brightness_multiplier,
                max_brightness=max_brightness,
            )
        )

    return zones


def clamp(value: int | float, minimum: int = 0, maximum: int = 255) -> int:
    return max(minimum, min(maximum, int(round(float(value)))))


def xy_to_rgb(x: float, y: float) -> dict:
    """Convert CIE 1931 xy to sRGB at full brightness.

    The bridge stores colour separately from brightness. Rendering later applies
    the panel brightness, so this function intentionally returns an un-dimmed RGB
    colour.
    """
    x = max(0.0, min(1.0, float(x)))
    y = max(0.0001, min(1.0, float(y)))

    Y = 1.0
    X = (Y / y) * x
    Z = (Y / y) * (1.0 - x - y)

    r = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b = X * 0.051713 - Y * 0.121364 + Z * 1.011530

    r = max(0.0, r)
    g = max(0.0, g)
    b = max(0.0, b)

    max_component = max(r, g, b)
    if max_component > 1.0:
        r /= max_component
        g /= max_component
        b /= max_component

    def gamma_correct(component: float) -> int:
        if component <= 0.0031308:
            corrected = 12.92 * component
        else:
            corrected = 1.055 * (component ** (1.0 / 2.4)) - 0.055
        return clamp(corrected * 255)

    return {
        "r": gamma_correct(r),
        "g": gamma_correct(g),
        "b": gamma_correct(b),
    }


def extract_xy_from_payload(payload: dict) -> Optional[Tuple[float, float]]:
    if "xy_color" in payload and isinstance(payload["xy_color"], list) and len(payload["xy_color"]) >= 2:
        return float(payload["xy_color"][0]), float(payload["xy_color"][1])

    if "xy" in payload:
        value = payload["xy"]
        if isinstance(value, list) and len(value) >= 2:
            return float(value[0]), float(value[1])
        if isinstance(value, str) and "," in value:
            x_text, y_text = value.split(",", 1)
            return float(x_text), float(y_text)

    color = payload.get("color")
    if isinstance(color, dict):
        if "x" in color and "y" in color:
            return float(color["x"]), float(color["y"])
        if "xy" in color and isinstance(color["xy"], list) and len(color["xy"]) >= 2:
            return float(color["xy"][0]), float(color["xy"][1])

    return None


def parse_panel_orientation(raw_item: dict) -> int:
    """Extract panel orientation from the Nanoleaf layout item.

    Nanoleaf firmware/API variants may expose this as 'orientation', 'o',
    'rotation', or not at all. The bridge keeps using zero when unavailable.
    """
    for key in ("orientation", "o", "rotation", "rot"):
        if key in raw_item:
            try:
                return bounded_int(raw_item[key], minimum=0, maximum=359)
            except (TypeError, ValueError):
                pass
    return 0


def normalise_degrees(value: int | float) -> float:
    return float(value) % 360.0


def shape_kind_for_type(shape_type: Optional[int]) -> str:
    # Common Nanoleaf values: Shapes Hexagons=7, Shapes Triangles=8,
    # Shapes Mini Triangles=9. Older Light Panels are also triangular.
    if shape_type in {1, 2, 8}:
        return "triangle"
    if shape_type in {9}:
        return "mini_triangle"
    if shape_type in {3, 4}:
        return "square"
    return "hexagon"


def infer_panel_radius(panels: List[Panel]) -> float:
    distances: List[float] = []
    for index, a in enumerate(panels):
        for b in panels[index + 1:]:
            distance = math.hypot(a.x - b.x, a.y - b.y)
            if distance > 0:
                distances.append(distance)

    if not distances:
        return LAYOUT_PREVIEW_MIN_PANEL_RADIUS

    # The multiplier controls how large each drawn panel is relative to the
    # nearest Nanoleaf layout centre-to-centre distance. Increase it to reduce
    # visual gaps between panels; decrease it to create more separation.
    return max(
        LAYOUT_PREVIEW_MIN_PANEL_RADIUS,
        min(distances) * LAYOUT_PREVIEW_PANEL_RADIUS_MULTIPLIER,
    )


def regular_polygon_points(
    center_x: float,
    center_y: float,
    radius: float,
    sides: int,
    rotation_degrees: float,
) -> List[Tuple[float, float]]:
    points: List[Tuple[float, float]] = []
    for index in range(sides):
        angle = math.radians(rotation_degrees + (360.0 * index / sides))
        points.append((
            center_x + radius * math.cos(angle),
            center_y + radius * math.sin(angle),
        ))
    return points


def panel_polygon_points(panel: Panel, radius: float) -> List[Tuple[float, float]]:
    # SVG has positive Y downward. Nanoleaf layout coordinates are easier to
    # reason about if positive Y is treated as upward, so invert here.
    center_x = float(panel.x)
    center_y = float(-panel.y)
    orientation = normalise_degrees(panel.orientation)
    shape_kind = shape_kind_for_type(panel.shape_type)

    if shape_kind == "triangle":
        return regular_polygon_points(center_x, center_y, radius * 1.05, 3, -90 + orientation)
    if shape_kind == "mini_triangle":
        return regular_polygon_points(center_x, center_y, radius * 0.68, 3, -90 + orientation)
    if shape_kind == "square":
        return regular_polygon_points(center_x, center_y, radius * 0.92, 4, 45 + orientation)

    return regular_polygon_points(center_x, center_y, radius, 6, 0 + orientation)


def svg_colour_for_panel_state(state: dict) -> str:
    state = normalise_panel_state(state)
    if state["state"] != "ON":
        return "#0f1115"

    brightness = state["brightness"] / 255.0
    color = state["color"]
    r = clamp(color["r"] * brightness)
    g = clamp(color["g"] * brightness)
    b = clamp(color["b"] * brightness)
    return f"#{r:02x}{g:02x}{b:02x}"


def panel_text_colour(state: dict) -> str:
    state = normalise_panel_state(state)
    if state["state"] != "ON":
        return "#d7dde5"

    brightness = state["brightness"] / 255.0
    color = state["color"]
    r = clamp(color["r"] * brightness)
    g = clamp(color["g"] * brightness)
    b = clamp(color["b"] * brightness)
    # Relative luminance approximation.
    return "#101418" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else "#ffffff"


def default_panel_state() -> dict:
    return {
        "state": "OFF",
        "color_mode": "rgb",
        "brightness": 255,
        "color": {
            "r": 255,
            "g": 255,
            "b": 255,
        },
        # Stored in Nanoleaf units: tenths of a second.
        "transition": STREAM_TRANSITION_TIME,
    }


def rgb_from_hex(value: str, fallback: str = "#ff66cc") -> dict:
    text = str(value or fallback).strip()
    if text.startswith("#"):
        text = text[1:]
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        text = str(fallback).strip().lstrip("#")

    try:
        return {
            "r": int(text[0:2], 16),
            "g": int(text[2:4], 16),
            "b": int(text[4:6], 16),
        }
    except Exception:
        return {"r": 255, "g": 102, "b": 204}


def rendered_color_for_state(state: dict) -> dict:
    state = normalise_panel_state(state)
    if state["state"] != "ON":
        return {"r": 0, "g": 0, "b": 0}

    brightness = state["brightness"] / 255.0
    color = state["color"]
    return {
        "r": clamp(color["r"] * brightness),
        "g": clamp(color["g"] * brightness),
        "b": clamp(color["b"] * brightness),
    }


def default_brush_state() -> dict:
    state = default_panel_state()
    state["state"] = "ON"
    state["brightness"] = PAINTER_BRUSH_DEFAULT_BRIGHTNESS
    state["color"] = rgb_from_hex(PAINTER_BRUSH_DEFAULT_COLOR)
    return normalise_panel_state(state)


def normalise_panel_state(value: dict, fallback: Optional[dict] = None) -> dict:
    if fallback is None:
        fallback = default_panel_state()

    if not isinstance(value, dict):
        return copy.deepcopy(fallback)

    state_value = str(value.get("state", fallback.get("state", "OFF"))).upper()
    state_value = "ON" if state_value == "ON" else "OFF"

    brightness = clamp(value.get("brightness", fallback.get("brightness", 255)))

    color_value = value.get(
        "color", fallback.get("color", {"r": 255, "g": 255, "b": 255})
    )
    if not isinstance(color_value, dict):
        color_value = fallback.get("color", {"r": 255, "g": 255, "b": 255})

    fallback_color = fallback.get("color", {"r": 255, "g": 255, "b": 255})

    transition = bounded_int(
        value.get("transition", fallback.get("transition", STREAM_TRANSITION_TIME)),
        minimum=0,
        maximum=65535,
    )

    return {
        "state": state_value,
        "color_mode": "rgb",
        "brightness": brightness,
        "color": {
            "r": clamp(color_value.get("r", fallback_color.get("r", 255))),
            "g": clamp(color_value.get("g", fallback_color.get("g", 255))),
            "b": clamp(color_value.get("b", fallback_color.get("b", 255))),
        },
        "transition": transition,
    }


# ----------------------------
# Nanoleaf discovery
# ----------------------------


def get_panel_layout() -> List[Panel]:
    response = requests.get(
        f"{NANOLEAF_BASE_URL}/panelLayout/layout",
        timeout=10,
    )
    response.raise_for_status()
    data = response.json()

    if "positionData" in data:
        position_data = data["positionData"]
    elif "layout" in data and "positionData" in data["layout"]:
        position_data = data["layout"]["positionData"]
    elif "panelLayout" in data and "layout" in data["panelLayout"]:
        position_data = data["panelLayout"]["layout"]["positionData"]
    else:
        raise RuntimeError(f"Could not find positionData in layout response: {data}")

    panels: List[Panel] = []

    for item in position_data:
        panel_id = item.get("panelId")
        shape_type = item.get("shapeType")

        if panel_id is None:
            continue

        panel_id = int(panel_id)

        # Nanoleaf layouts commonly include the controller as panelId 0.
        if panel_id == 0:
            print("Ignoring panelId 0, likely controller/non-light pseudo-panel")
            continue

        panels.append(
            Panel(
                panel_id=panel_id,
                x=int(item.get("x", 0)),
                y=int(item.get("y", 0)),
                shape_type=shape_type,
                orientation=parse_panel_orientation(item),
            )
        )

    if not panels:
        raise RuntimeError("No controllable panels found in Nanoleaf layout response")

    return panels


# ----------------------------
# Bridge
# ----------------------------


class NanoleafBridge:
    def __init__(self, panels: List[Panel], zones: Optional[List[Zone]] = None):
        self.panels = panels
        self.panel_ids = [panel.panel_id for panel in panels]
        self.zones = zones or []
        self.zones_by_id = {zone.zone_id: zone for zone in self.zones}

        self.lock = threading.RLock()

        self.output = OutputWorker(
            self, STREAM_FPS, EXTCONTROL_REENABLE_INTERVAL_SECONDS,
            RENDER_DEBOUNCE_SECONDS, (NANOLEAF_IP, EXTCONTROL_PORT),
        )
        self.connected_once = False
        self.zone_requests: dict[str, int] = {}
        self.zone_members = {z.zone_id: set(z.panel_ids) for z in self.zones}

        self.reporting = ReportingWorker(
            self, LAYOUT_PREVIEW_DEBOUNCE_SECONDS if ENABLE_LAYOUT_PREVIEW else None
        )
        self.publish_lock = threading.RLock()
        self.last_attributes = None

        self.global_sync_timer: Optional[threading.Timer] = None
        self.global_sync_started = False

        # Desired per-panel framebuffer owned by the bridge.
        self.state: Dict[int, dict] = {
            panel_id: default_panel_state() for panel_id in self.panel_ids
        }

        # MQTT-discovered helper light used by the painter card as a native
        # Home Assistant colour/brightness picker. It does not render by itself.
        self.brush_state: dict = default_brush_state()

        # Nanoleaf whole-device state.
        self.device_power_on: Optional[bool] = None
        self.device_brightness: Optional[int] = None

        # Native Nanoleaf effects.
        self.effects: List[str] = []
        self.active_effect: Optional[str] = None

        # Bridge-side pseudo effects, such as brightness-only sparkle.
        # These do not overwrite self.state; they are applied as a render-time
        # overlay so the selected base colours remain editable.
        self.bridge_effect: Optional[str] = None
        self.sparkle_multipliers: Dict[int, float] = {}
        self.sparkle_next_update = 0.0

        self.management = Management(self, STATE_FILE, BASE_TOPIC, DISCOVERY_PREFIX, DEVICE_ID, {
            "debug_logging": "ON" if DEBUG_LOGGING else "OFF",
            "stream_fps": STREAM_FPS,
            "brightness_limit": config_int("global_brightness_limit", "GLOBAL_BRIGHTNESS_LIMIT", 100, 1, 100),
        })
        self.management.configure_zones(self.zones)
        self.output.period = 1 / self.management.values["stream_fps"]
        self.load_state()

        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id="nanoleaf_panel_bridge",
            protocol=mqtt.MQTTv5,
        )

        if RUNTIME.get("mqtt_tls"):
            self.client.tls_set()

        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASS)

        self.client.will_set(
            f"{BASE_TOPIC}/status",
            payload="offline",
            retain=True,
        )

        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    # ----------------------------
    # Lifecycle
    # ----------------------------

    def start(self):
        print(f"Output mode: {'stream/extControl' if USE_STREAMING else 'rest'}")
        print(f"Effects enabled: {ENABLE_NANOLEAF_EFFECTS}")
        print(f"Bridge effects enabled: {ENABLE_BRIDGE_EFFECTS}")
        print(f"Connecting to MQTT broker {MQTT_HOST}:{MQTT_PORT}")

        self.output.thread.start()
        self.reporting.thread.start()
        self.management.thread.start()
        try:
            self.client.reconnect_delay_set(min_delay=1, max_delay=30)
            self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
            self.client.loop_forever(retry_first_connection=True)
        except KeyboardInterrupt:
            print("Stopping bridge...")
        finally:
            self.shutdown()

    def shutdown(self):
        self.management.close()
        self.output.close()

        with self.lock:
            if self.global_sync_timer is not None:
                self.global_sync_timer.cancel()
                self.global_sync_timer = None

            self.global_sync_started = False

        self.reporting.close()

        try:
            self.client.publish(f"{BASE_TOPIC}/status", "offline", retain=True)
            self.client.disconnect()
        except Exception:
            pass

    # ----------------------------
    # MQTT callbacks
    # ----------------------------

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code != 0:
            print(f"MQTT connection rejected: {reason_code}")
            return
        first_connection = not self.connected_once
        self.connected_once = True
        print(f"Connected to MQTT: {reason_code}")

        client.publish(f"{BASE_TOPIC}/status", "online", retain=True)

        client.subscribe(f"{BASE_TOPIC}/control/+/set")
        client.subscribe(f"{BASE_TOPIC}/set")
        client.subscribe(f"{BASE_TOPIC}/panel/+/set")
        client.subscribe(f"{BASE_TOPIC}/zone/+/set")
        if ENABLE_PAINTER_BRUSH:
            client.subscribe(f"{BASE_TOPIC}/brush/set")
        client.subscribe("homeassistant/status")

        if SYNC_GLOBAL_STATE:
            self.refresh_global_state(publish=False)

        if ENABLE_NANOLEAF_EFFECTS:
            self.refresh_effects(publish=False)

        self.cleanup_removed_zones()
        self.publish_discovery()
        self.publish_layout_json()
        self.publish_all_states()
        self.schedule_preview_publish(immediate=True)

        if SYNC_GLOBAL_STATE:
            self.start_global_sync()

        if first_connection and RENDER_ON_STARTUP:
            should_render = True

            if RESTORE_ONLY_IF_NANOLEAF_ON and self.device_power_on is not True:
                should_render = False

            if should_render:
                print(
                    "RENDER_ON_STARTUP enabled; rendering saved framebuffer to Nanoleaf"
                )
                with self.lock:
                    self.active_effect = None
                self.schedule_render()
            else:
                print(
                    "RENDER_ON_STARTUP enabled but Nanoleaf global power is not ON; skipping render"
                )

    def on_message(self, client, userdata, message):
        topic = message.topic
        payload_raw = message.payload.decode("utf-8", errors="replace")

        if topic.startswith(f"{BASE_TOPIC}/control/") and topic.endswith("/set"):
            if not message.retain:
                self.management.submit(topic.split("/")[-2], payload_raw.strip())
            return

        if topic == "homeassistant/status" and payload_raw == "online":
            if ENABLE_NANOLEAF_EFFECTS:
                self.refresh_effects(publish=False)

            self.publish_discovery()
            self.publish_layout_json()
            self.publish_all_states()
            self.schedule_preview_publish(immediate=True)
            return

        try:
            payload = json.loads(payload_raw)
        except json.JSONDecodeError:
            state_payload = payload_raw.strip().upper()
            if state_payload in {"ON", "OFF"}:
                payload = {"state": state_payload}
            else:
                print(f"Invalid JSON on {topic}: {payload_raw}")
                return

        if not isinstance(payload, dict):
            return
        if topic != f"{BASE_TOPIC}/brush/set":
            self.management.command()
        try:
            if topic == f"{BASE_TOPIC}/set":
                self.handle_whole_light_command(payload)
            elif topic.startswith(f"{BASE_TOPIC}/panel/") and topic.endswith("/set"):
                panel_id = int(topic.split("/")[-2])
                self.handle_panel_command(panel_id, payload)
            elif topic.startswith(f"{BASE_TOPIC}/zone/") and topic.endswith("/set"):
                zone_id = topic.split("/")[-2]
                self.handle_zone_command(zone_id, payload)
            elif topic == f"{BASE_TOPIC}/brush/set":
                self.handle_brush_command(payload)
        except Exception as exc:
            print(f"Error handling MQTT command on {topic}: {exc}")

    # ----------------------------
    # Command handling
    # ----------------------------

    def handle_brush_command(self, payload: dict):
        if not ENABLE_PAINTER_BRUSH:
            return

        with self.lock:
            self.apply_payload_to_brush(payload)

        self.publish_brush_state()

    def apply_payload_to_brush(self, payload: dict):
        brush_state = self.brush_state

        if "state" in payload:
            state_value = str(payload["state"]).upper()
            brush_state["state"] = "ON" if state_value == "ON" else "OFF"
        elif "on" in payload:
            brush_state["state"] = "ON" if bool(payload["on"]) else "OFF"

        if "brightness" in payload:
            brush_state["brightness"] = clamp(payload["brightness"])
        elif "bri" in payload:
            brush_state["brightness"] = bounded_int(
                (float(payload["bri"]) / 254.0) * 255.0,
                minimum=0,
                maximum=255,
            )

        xy_value = None
        try:
            xy_value = extract_xy_from_payload(payload)
        except (TypeError, ValueError) as exc:
            print(f"Ignoring invalid brush xy colour payload: {payload!r}: {exc}")

        if xy_value is not None:
            x, y = xy_value
            brush_state["color"] = xy_to_rgb(x, y)
        elif "color" in payload:
            color = payload["color"]
            if isinstance(color, dict):
                brush_state["color"] = {
                    "r": clamp(color.get("r", brush_state["color"]["r"])),
                    "g": clamp(color.get("g", brush_state["color"]["g"])),
                    "b": clamp(color.get("b", brush_state["color"]["b"])),
                }

        if "transition" in payload:
            try:
                brush_state["transition"] = bounded_int(
                    float(payload["transition"]) * 10,
                    minimum=0,
                    maximum=65535,
                )
            except (TypeError, ValueError):
                print(f"Ignoring invalid brush transition value: {payload['transition']}")

        if "state" not in payload and "on" not in payload and (
            "brightness" in payload or "bri" in payload or "color" in payload or xy_value is not None
        ):
            brush_state["state"] = "ON"

        brush_state["color_mode"] = "rgb"
        self.brush_state = normalise_panel_state(brush_state)

    def handle_whole_light_command(self, payload: dict):
        """
        Handles commands sent to the All Panels entity.

        Important behaviour:
        - Selecting a native Nanoleaf effect stops bridge streaming.
        - Selecting Bridge Framebuffer returns to bridge-controlled panels.
        - If a native Nanoleaf effect is active, brightness/on/off commands
          adjust global Nanoleaf state only and do not restart the framebuffer.
        """

        # Hue sends "none" to clear its own effect when recalling a preset.
        if payload.get("effect") in ("none", "no_effect", None) and "effect" in payload:
            payload = dict(payload)
            payload.pop("effect")
        if ENABLE_NANOLEAF_EFFECTS and "effect" in payload:
            effect_name = str(payload["effect"])

            if effect_name == BRIDGE_EFFECT_NAME:
                print("Switching All Panels back to bridge framebuffer mode")
                with self.lock:
                    self.active_effect = None
                    self.bridge_effect = None
                    self.sparkle_multipliers.clear()

            elif self.is_bridge_effect_name(effect_name):
                self.handle_bridge_effect_command(effect_name, payload)
                return

            elif effect_name:
                self.handle_effect_command(effect_name, payload)
                return

        # Fix for native scenes/effects:
        # While a native Nanoleaf effect is active, brightness/on/off commands
        # should control Nanoleaf global state only, not restart extControl.
        if ENABLE_NANOLEAF_EFFECTS and self.handle_native_effect_global_command(
            payload
        ):
            return

        with self.lock:
            for panel_id in self.panel_ids:
                self.apply_payload_to_panel(panel_id, payload)

            self.framebuffer_changed(self.panel_ids)

    def handle_panel_command(self, panel_id: int, payload: dict):
        with self.lock:
            if panel_id not in self.state:
                print(f"Ignoring command for unknown panel {panel_id}")
                return

            self.apply_payload_to_panel(panel_id, payload)

            self.framebuffer_changed([panel_id])

    def zone_payload(self, zone: Zone, payload: dict):
        adjusted = dict(payload)
        requested = None
        if "brightness" in payload:
            requested = clamp(payload["brightness"])
        elif "bri" in payload:
            requested = clamp(float(payload["bri"]) * 255 / 254)
        if requested is not None:
            adjusted["brightness"] = scale_zone_brightness(zone, requested)
        return adjusted, requested

    def framebuffer_changed(self, panel_ids, zone=None, requested=None):
        """Keep the exact input when possible, including rounding and capped values."""
        changed = set(panel_ids)
        for candidate in self.zones:
            key = candidate.zone_id
            if not self.zone_members[key].intersection(changed):
                continue
            if candidate == zone and requested is not None:
                self.zone_requests[key] = requested
            elif key in self.zone_requests:
                expected = scale_zone_brightness(candidate, self.zone_requests[key])
                if any(self.state[p]["brightness"] != expected for p in candidate.panel_ids):
                    del self.zone_requests[key]

        self.active_effect = None
        previous_power = self.device_power_on
        self.schedule_render()
        power_changed = previous_power != self.device_power_on
        self.reporting.changed_panels(
            self.panel_ids if power_changed else changed, urgent=power_changed
        )

    def publish_changes(self, panel_ids):
        with self.publish_lock:
            for panel_id in panel_ids:
                if panel_id in self.state:
                    self.publish_panel_state(panel_id)
            for zone in self.zones:
                if self.zone_members[zone.zone_id].intersection(panel_ids):
                    self.publish_zone_state(zone)
            self.publish_whole_state()
            self.publish_framebuffer_json()
            self.publish_global_attributes()

    def enforce_zone_brightness_limit(self, zone: Zone, panel_id: int):
        """Clamp existing panel brightness so colour-only zone commands stay dim."""
        if panel_id not in self.state:
            return

        panel_state = normalise_panel_state(self.state[panel_id])
        panel_state["brightness"] = min(
            panel_state["brightness"],
            zone_effective_max_brightness(zone),
        )
        self.state[panel_id] = panel_state

    def handle_zone_command(self, zone_id: str, payload: dict):
        zone = self.zones_by_id.get(zone_id)
        if zone is None:
            print(f"Ignoring command for unknown zone {zone_id}")
            return

        adjusted_payload, requested = self.zone_payload(zone, payload)

        with self.lock:
            for panel_id in zone.panel_ids:
                if panel_id not in self.state:
                    print(f"Ignoring zone panel {panel_id}; not in current Nanoleaf layout")
                    continue

                self.apply_payload_to_panel(panel_id, adjusted_payload)
                self.enforce_zone_brightness_limit(zone, panel_id)

            self.framebuffer_changed(zone.panel_ids, zone, requested)

    def is_bridge_effect_name(self, effect_name: Optional[str]) -> bool:
        if not ENABLE_BRIDGE_EFFECTS or not effect_name:
            return False

        return str(effect_name) == SPARKLE_EFFECT_NAME

    def handle_bridge_effect_command(self, effect_name: str, payload: dict):
        if not self.is_bridge_effect_name(effect_name):
            return

        payload_without_effect = {
            key: value for key, value in payload.items() if key != "effect"
        }

        with self.lock:
            # Bridge pseudo effects and native Nanoleaf effects are mutually
            # exclusive. Sparkle keeps the existing framebuffer colours and only
            # varies brightness as a render-time overlay.
            self.active_effect = None
            self.bridge_effect = effect_name
            self.sparkle_multipliers.clear()
            self.sparkle_next_update = 0.0

            if payload_without_effect:
                for panel_id in self.panel_ids:
                    self.apply_payload_to_panel(panel_id, payload_without_effect)

            self.framebuffer_changed(self.panel_ids)

        if not USE_STREAMING:
            print(
                f"{effect_name} works best with output_mode=stream; "
                "REST mode can only render static sparkle frames."
            )

    def remembered_nanoleaf_brightness(self) -> int:
        """Return the best known Nanoleaf global brightness in 1-100 units."""
        with self.lock:
            brightness = self.device_brightness

        if brightness is None:
            return GLOBAL_BRIGHTNESS_VALUE

        return bounded_int(brightness, minimum=1, maximum=100)

    def brightness_from_effect_payload(self, payload: dict) -> Optional[int]:
        """Resolve the brightness to use when selecting an effect.

        Home Assistant may send no brightness when only the effect changes. In
        that case, keep the Nanoleaf's last known global brightness so native
        effects and bridge pseudo-effects do not jump back to 100%.
        """
        if "brightness" in payload:
            # HA brightness is 0-255; Nanoleaf global brightness is 1-100.
            return bounded_int(
                (clamp(payload["brightness"]) / 255) * 100,
                minimum=1,
                maximum=100,
            )

        if "bri" in payload:
            # Hue-style brightness is usually 1-254.
            return bounded_int(
                (float(payload["bri"]) / 254.0) * 100,
                minimum=1,
                maximum=100,
            )

        if REMEMBER_EFFECT_BRIGHTNESS:
            return self.remembered_nanoleaf_brightness()

        if FORCE_GLOBAL_BRIGHTNESS_ON_RENDER:
            return GLOBAL_BRIGHTNESS_VALUE

        return None

    def global_brightness_for_render(self) -> Optional[int]:
        """Return the global brightness to use before framebuffer rendering."""
        if not FORCE_GLOBAL_BRIGHTNESS_ON_RENDER:
            return None

        with self.lock:
            bridge_effect = self.bridge_effect

        # For bridge pseudo-effects, changing or starting the effect should keep
        # the last selected Nanoleaf brightness rather than snapping to 100%.
        if REMEMBER_EFFECT_BRIGHTNESS and bridge_effect:
            return self.remembered_nanoleaf_brightness()

        return GLOBAL_BRIGHTNESS_VALUE

    def handle_effect_command(self, effect_name: str, payload: dict):
        if effect_name not in self.effects:
            print(
                f"Effect '{effect_name}' was not in cached effect list; trying anyway"
            )

        with self.lock:
            self.bridge_effect = None
            self.sparkle_multipliers.clear()
            self.sparkle_next_update = 0.0
            if str(payload.get("state", "")).upper() == "OFF" or payload.get("on") is False:
                self.device_power_on = False
                self.output.request(Target("power", on=False))
            else:
                brightness = self.brightness_from_effect_payload(payload)
                if brightness is not None:
                    brightness = min(brightness, self.management.values["brightness_limit"])
                self.active_effect = effect_name
                self.device_power_on = True
                if brightness is not None:
                    self.device_brightness = brightness
                self.output.request(Target("native", True, brightness, effect_name))

        self.publish_all_states()

    def handle_native_effect_global_command(self, payload: dict) -> bool:
        """
        If a native Nanoleaf effect is active, global brightness/on/off commands
        from the All Panels light should adjust the Nanoleaf's global state
        without returning to bridge framebuffer mode.

        Returns True if handled here.
        Returns False if the command should fall through to framebuffer handling.
        """
        with self.lock:
            active_effect = self.active_effect

        if not active_effect:
            return False

        # Colour changes should intentionally leave native effect mode and return
        # to the bridge framebuffer.
        if "color" in payload:
            return False

        # Explicitly choosing Bridge Framebuffer should not be handled here.
        if payload.get("effect") == BRIDGE_EFFECT_NAME:
            return False

        # These are safe to apply to the native Nanoleaf effect globally.
        allowed_keys = {
            "state",
            "brightness",
            "transition",
            "color_mode",
        }

        # If Home Assistant sends the currently active native effect along with
        # brightness, that is still safe.
        if "effect" in payload:
            if payload["effect"] == active_effect:
                allowed_keys.add("effect")
            else:
                return False

        if not set(payload.keys()).issubset(allowed_keys):
            return False

        on_value = None
        brightness_value = None

        if "state" in payload:
            state_value = str(payload["state"]).upper()
            on_value = state_value == "ON"

        if "brightness" in payload:
            # HA brightness is 0-255; Nanoleaf global brightness is 1-100.
            brightness_value = bounded_int(
                (clamp(payload["brightness"]) / 255) * 100,
                minimum=1,
                maximum=100,
            )

            # A brightness change usually implies ON.
            if on_value is None:
                on_value = True

        with self.lock:
            # A brightness command can arrive while the scene is still activating.
            pending = self.output.target
            scene = pending.scene if pending and on_value is not False else None
            if on_value is not None:
                self.device_power_on = on_value
            if brightness_value is not None:
                brightness_value = min(brightness_value, self.management.values["brightness_limit"])
                self.device_brightness = brightness_value
            elif pending:
                brightness_value = pending.brightness
            self.output.request(Target("native", on_value, brightness_value, scene))

        self.publish_all_states()

        self.debug_log(
            "Handled All Panels global command while native effect is active: "
            f"effect={active_effect}, on={on_value}, brightness={brightness_value}"
        )

        return True

    def apply_payload_to_panel(self, panel_id: int, payload: dict):
        panel_state = copy.deepcopy(self.state[panel_id])

        if "state" in payload:
            state_value = str(payload["state"]).upper()
            panel_state["state"] = "ON" if state_value == "ON" else "OFF"
        elif "on" in payload:
            panel_state["state"] = "ON" if bool(payload["on"]) else "OFF"

        if "brightness" in payload:
            panel_state["brightness"] = clamp(payload["brightness"])
        elif "bri" in payload:
            # Hue-style brightness is usually 1-254; normalise to HA's 0-255 scale.
            panel_state["brightness"] = bounded_int(
                (float(payload["bri"]) / 254.0) * 255.0,
                minimum=0,
                maximum=255,
            )

        xy_value = None
        try:
            xy_value = extract_xy_from_payload(payload)
        except (TypeError, ValueError) as exc:
            print(f"Ignoring invalid xy colour payload: {payload!r}: {exc}")

        if xy_value is not None:
            x, y = xy_value
            panel_state["color"] = xy_to_rgb(x, y)
        elif "color" in payload:
            color = payload["color"]
            if isinstance(color, dict):
                panel_state["color"] = {
                    "r": clamp(color.get("r", panel_state["color"]["r"])),
                    "g": clamp(color.get("g", panel_state["color"]["g"])),
                    "b": clamp(color.get("b", panel_state["color"]["b"])),
                }

        # Home Assistant transition is in seconds.
        # Nanoleaf transition is in tenths of a second.
        if "transition" in payload:
            try:
                panel_state["transition"] = bounded_int(
                    float(payload["transition"]) * 10,
                    minimum=0,
                    maximum=65535,
                )
            except (TypeError, ValueError):
                print(f"Ignoring invalid transition value: {payload['transition']}")

        # HA often sends brightness/colour without explicit state.
        if "state" not in payload and "on" not in payload and (
            "brightness" in payload or "bri" in payload or "color" in payload or xy_value is not None
        ):
            panel_state["state"] = "ON"

        panel_state["color_mode"] = "rgb"
        self.state[panel_id] = normalise_panel_state(panel_state)

    def any_desired_panel_on(self) -> bool:
        return any(
            normalise_panel_state(state)["state"] == "ON"
            for state in self.state.values()
        )

    # ----------------------------
    # Persistence
    # ----------------------------

    def load_state(self):
        if not STATE_FILE.exists():
            return

        try:
            saved = json.loads(STATE_FILE.read_text())
        except Exception as exc:
            print(f"Could not read saved state file {STATE_FILE}: {exc}")
            return

        if not isinstance(saved, dict):
            return
        with self.lock:
            for panel_id in self.panel_ids:
                saved_state = saved.get(str(panel_id))
                if saved_state:
                    self.state[panel_id] = normalise_panel_state(
                        saved_state,
                        fallback=self.state[panel_id],
                    )

            requests_by_zone = saved.get("_zone_requests", {})
            if isinstance(requests_by_zone, dict):
                for zone in self.zones:
                    requested = requests_by_zone.get(zone.zone_id)
                    if isinstance(requested, int) and 0 <= requested <= 255:
                        expected = scale_zone_brightness(zone, requested)
                        if all(self.state[p]["brightness"] == expected for p in zone.panel_ids):
                            self.zone_requests[zone.zone_id] = requested

        print(f"Loaded saved panel state from {STATE_FILE}")

    def save_state(self) -> bool:
        with self.lock:
            serialisable = {
                str(panel_id): normalise_panel_state(state)
                for panel_id, state in self.state.items()
            }

            serialisable["_zone_requests"] = dict(self.zone_requests)

        try:
            if STATE_FILE.parent != Path("."):
                STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

            tmp_file = STATE_FILE.with_name(f"{STATE_FILE.name}.tmp")
            tmp_file.write_text(json.dumps(serialisable, indent=2))
            tmp_file.replace(STATE_FILE)
            return True
        except Exception as exc:
            print(f"Could not save panel state to {STATE_FILE}: {exc}")
            return False

    # ----------------------------
    # Nanoleaf global state
    # ----------------------------

    def debug_log(self, message):
        if self.management.values["debug_logging"] == "ON":
            print(message)

    def probe_if_needed(self):
        if not SYNC_GLOBAL_STATE or self.output.pending or self.output.retry:
            try:
                self.get_global_nanoleaf_state()
            except (requests.RequestException, ValueError, OSError):
                pass

    def get_global_nanoleaf_state(self):
        started = time.monotonic()
        try:
            state = self.read_controller_state()
        except (requests.RequestException, ValueError, OSError) as exc:
            self.management.record(False, error=f"Controller: {type(exc).__name__}")
            raise
        self.management.record(True, round((time.monotonic() - started) * 1000, 1))
        return state

    def read_controller_state(self) -> dict:
        response = requests.get(
            f"{NANOLEAF_BASE_URL}/state",
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()

        on_value = None
        brightness_value = None

        if isinstance(data.get("on"), dict) and "value" in data["on"]:
            on_value = bool(data["on"]["value"])

        if isinstance(data.get("brightness"), dict) and "value" in data["brightness"]:
            brightness_value = int(data["brightness"]["value"])

        return {
            "on": on_value,
            "brightness": brightness_value,
            "raw": data,
        }

    def set_global_nanoleaf_state(
        self,
        on: Optional[bool] = None,
        brightness: Optional[int] = None,
    ):
        payload = {}

        if on is not None:
            payload["on"] = {"value": bool(on)}

        if brightness is not None:
            payload["brightness"] = {
                "value": bounded_int(brightness, minimum=1, maximum=self.management.values["brightness_limit"])
            }

        if not payload:
            return

        response = requests.put(
            f"{NANOLEAF_BASE_URL}/state",
            json=payload,
            timeout=10,
        )

        if not response.ok:
            print(
                f"Nanoleaf global state error {response.status_code}"
            )
            response.raise_for_status()

        self.debug_log(f"Updated Nanoleaf global state: on={on}, brightness={brightness}")

    def refresh_global_state(self, publish: bool = True):
        with self.lock:
            revision = self.output.revision
            if self.output.pending or self.output.closed:
                return
        try:
            global_state = self.get_global_nanoleaf_state()
        except Exception as exc:
            print(f"Could not read Nanoleaf global state: {type(exc).__name__}")
            return

        with self.lock:
            if revision != self.output.revision or self.output.pending or self.output.closed:
                return
            previous_power = self.device_power_on
            previous_brightness = self.device_brightness
            if global_state["on"] is not None:
                self.device_power_on = global_state["on"]
            if global_state["brightness"] is not None:
                self.device_brightness = global_state["brightness"]
            changed = (previous_power, previous_brightness) != (
                self.device_power_on, self.device_brightness
            )
            if previous_power != self.device_power_on:
                if self.device_power_on is False:
                    self.output.request(None)
                elif (previous_power is False and RESTORE_FRAMEBUFFER_WHEN_GLOBAL_TURNS_ON
                      and self.active_effect is None and self.any_desired_panel_on()):
                    self.schedule_render()
            previous_effect = self.active_effect

        if ENABLE_NANOLEAF_EFFECTS:
            self.refresh_selected_effect(publish=False)
        if publish and (changed or previous_effect != self.active_effect):
            self.publish_all_states()

    def start_global_sync(self):
        with self.lock:
            if self.global_sync_started:
                return

            self.global_sync_started = True

        self.schedule_global_sync()

    def schedule_global_sync(self):
        with self.lock:
            if not self.global_sync_started:
                return

            if self.global_sync_timer is not None:
                self.global_sync_timer.cancel()

            self.global_sync_timer = threading.Timer(
                GLOBAL_SYNC_INTERVAL_SECONDS,
                self.global_sync_tick,
            )
            self.global_sync_timer.daemon = True
            self.global_sync_timer.start()

    def global_sync_tick(self):
        try:
            self.refresh_global_state(publish=True)
        finally:
            with self.lock:
                should_continue = self.global_sync_started

            if should_continue:
                self.schedule_global_sync()

    # ----------------------------
    # Native Nanoleaf effects
    # ----------------------------

    def get_effect_list_for_ha(self) -> List[str]:
        effects = [BRIDGE_EFFECT_NAME]

        if ENABLE_BRIDGE_EFFECTS and SPARKLE_EFFECT_NAME not in effects:
            effects.append(SPARKLE_EFFECT_NAME)

        with self.lock:
            active_effect = self.active_effect
            bridge_effect = self.bridge_effect
            cached_effects = list(self.effects)

        if bridge_effect and bridge_effect not in effects:
            effects.append(bridge_effect)

        for effect in cached_effects:
            if effect and effect not in effects:
                effects.append(effect)

        if active_effect and active_effect not in effects:
            effects.append(active_effect)

        return effects

    def refresh_effects(self, publish: bool = True):
        try:
            effects = self.get_nanoleaf_effects()
        except Exception as exc:
            print(f"Could not load Nanoleaf effects: {type(exc).__name__}")
            return False

        with self.lock:
            self.effects = effects

        self.refresh_selected_effect(publish=False)

        print(f"Loaded {len(effects)} Nanoleaf effects")

        if publish:
            self.publish_discovery()
            self.publish_whole_state()
            self.publish_global_attributes()

    def get_nanoleaf_effects(self) -> List[str]:
        # Try the simple effect list endpoint first.
        try:
            response = requests.get(
                f"{NANOLEAF_BASE_URL}/effects/effectsList",
                timeout=10,
            )

            if response.ok:
                data = response.json()

                if isinstance(data, list):
                    return sorted(set(str(item) for item in data))

                if isinstance(data, dict):
                    for key in ("effectsList", "animations"):
                        if key in data and isinstance(data[key], list):
                            return self.extract_effect_names(data[key])
        except Exception as exc:
            print(f"GET effects/effectsList failed, trying requestAll: {type(exc).__name__}")

        # Fallback: command API requestAll.
        response = requests.put(
            f"{NANOLEAF_BASE_URL}/effects",
            json={
                "write": {
                    "command": "requestAll",
                }
            },
            timeout=10,
        )

        if not response.ok:
            print(
                f"Nanoleaf requestAll effects error {response.status_code}"
            )
            response.raise_for_status()

        if not response.text.strip():
            return []

        data = response.json()

        if isinstance(data, dict) and isinstance(data.get("animations"), list):
            return self.extract_effect_names(data["animations"])

        if isinstance(data, list):
            return self.extract_effect_names(data)

        return []

    def extract_effect_names(self, items: list) -> List[str]:
        names: List[str] = []

        for item in items:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                name = (
                    item.get("animName") or item.get("name") or item.get("effectName")
                )
                if name:
                    names.append(str(name))

        return sorted(set(names))

    def get_selected_nanoleaf_effect(self) -> Optional[str]:
        response = requests.get(
            f"{NANOLEAF_BASE_URL}/effects/select",
            timeout=10,
        )

        if not response.ok:
            response.raise_for_status()

        text = response.text.strip()

        if not text:
            return None

        try:
            parsed = response.json()
            if isinstance(parsed, str):
                return parsed
        except Exception:
            pass

        return text.strip('"')

    def is_extcontrol_effect_name(self, effect_name: Optional[str]) -> bool:
        if not effect_name:
            return False

        normalised = effect_name.lower().replace(" ", "").replace("_", "")
        return "extcontrol" in normalised or "externalcontrol" in normalised

    def refresh_selected_effect(self, publish: bool = True):
        with self.lock:
            if self.output.target or self.output.closed:
                return
            generation = self.output.generation
        try:
            selected = self.get_selected_nanoleaf_effect()
        except Exception as exc:
            print(f"Could not read selected Nanoleaf effect: {type(exc).__name__}")
            return

        if self.is_extcontrol_effect_name(selected):
            selected = None

        with self.lock:
            if self.output.target or self.output.generation != generation or self.output.closed:
                return
            self.active_effect = selected
            if selected:
                self.bridge_effect = None
                self.sparkle_multipliers.clear()
                self.sparkle_next_update = 0.0

        if publish:
            self.publish_whole_state()
            self.publish_global_attributes()

    def select_nanoleaf_effect(self, effect_name: str):
        response = requests.put(
            f"{NANOLEAF_BASE_URL}/effects",
            json={
                "select": effect_name,
            },
            timeout=10,
        )

        if not response.ok:
            print(
                f"Nanoleaf select effect error {response.status_code}"
            )
            response.raise_for_status()

        self.debug_log(f"Selected Nanoleaf effect: {effect_name}")

    def change_zone_multiplier(self, zone_id, value):
        with self.lock:
            zone = self.zones_by_id[zone_id]
            previous = zone.brightness_multiplier
            requested = self.zone_requests.get(zone_id)
            zone.brightness_multiplier = value / 100
            for i in zone.panel_ids:
                panel = self.state[i]
                raw = requested
                if raw is None:
                    raw = clamp(panel["brightness"] / previous) if previous else 255
                panel["brightness"] = scale_zone_brightness(zone, raw)
            for other in self.zones:
                if other != zone and self.zone_members[other.zone_id].intersection(zone.panel_ids):
                    self.zone_requests.pop(other.zone_id, None)
            if self.device_power_on and not self.active_effect and self.any_desired_panel_on():
                self.schedule_render()
            self.reporting.changed_panels(zone.panel_ids, urgent=True)
        self.publish_zone_attributes(zone)
        self.publish_layout_json()

    def apply_setting(self, key, value):
        if key.startswith("scale_"):
            self.change_zone_multiplier(key[6:], value)
            return
        with self.lock:
            if key == "stream_fps":
                self.output.period = 1 / value
                if self.output.target and self.output.target.mode == "stream" and not self.output.retry:
                    self.output.deadline = min(self.output.deadline, time.monotonic() + self.output.period)
                    self.output.condition.notify()
            elif key == "brightness_limit" and self.device_power_on is True:
                target = self.output.target
                if target and target.mode in ("stream", "rest"):
                    brightness = min(self.global_brightness_for_render() or self.remembered_nanoleaf_brightness(), value)
                    self.output.request(replace(target, brightness=brightness))
                elif self.device_brightness and self.device_brightness > value:
                    self.output.request(replace(target, brightness=value) if target else Target("limit", brightness=value))
                else:
                    return
                self.device_brightness = min(value, self.output.target.brightness or value)
        if key == "brightness_limit":
            self.publish_all_states()

    def maintenance(self, key):
        if key == "restart":
            with self.lock:
                target = self.output.target
                if target and target.mode == "stream" and self.device_power_on is True:
                    self.output.request(None)
                    self.output.request(target)
        elif key == "refresh":
            self.refresh_effects()
        elif key == "rediscover":
            panels = get_panel_layout()
            ids = [p.panel_id for p in panels]
            if len(ids) != len(set(ids)):
                raise ValueError("Duplicate panel IDs")
            zones = load_zones_from_options(set(ids))
            with self.publish_lock, self.lock:
                if self.output.closed:
                    return
                removed = set(self.panel_ids) - set(ids)
                self.panels, self.panel_ids = panels, ids
                self.state = {i: self.state.get(i, default_panel_state()) for i in ids}
                self.zones = zones
                self.management.configure_zones(zones)
                self.zones_by_id = {z.zone_id: z for z in zones}
                self.zone_members = {z.zone_id: set(z.panel_ids) for z in zones}
                self.zone_requests = {key: val for key, val in self.zone_requests.items()
                                      if key in self.zones_by_id and all(
                                          self.state[i]["brightness"] == scale_zone_brightness(self.zones_by_id[key], val)
                                          for i in self.zone_members[key])}
                self.reporting.changed.difference_update(removed)
                self.reporting.changed_panels(ids, urgent=True)
                if self.output.target and self.output.target.mode in ("stream", "rest"):
                    self.schedule_render()
            for i in removed:
                self.client.publish(f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_panel_{i}/config", "", retain=True)
            self.cleanup_removed_zones()
            self.publish_discovery()
            self.publish_layout_json()
            self.publish_all_states()

    def schedule_render(self):
        with self.lock:
            if not self.any_desired_panel_on():
                if TURN_GLOBAL_OFF_WHEN_FRAME_EMPTY:
                    self.device_power_on = False
                    self.output.request(Target("power", on=False))
                else:
                    self.output.request(None)
                return
            on = True if FORCE_GLOBAL_ON_ON_RENDER or self.device_power_on is False else None
            brightness = self.global_brightness_for_render()
            if brightness is not None:
                brightness = min(brightness, self.management.values["brightness_limit"])
            self.device_power_on = True
            if brightness is not None:
                self.device_brightness = brightness
            self.output.request(Target(
                "stream" if USE_STREAMING else "rest", on, brightness, overlay=self.bridge_effect
            ))

    def render_snapshot(self):
        with self.lock:
            snapshot = copy.deepcopy(self.state)
        return self.apply_bridge_effect_to_snapshot(snapshot)

    def render_to_nanoleaf_rest(self, state_source: Dict[int, dict]):
        parts = [str(len(state_source))]

        for panel_id in state_source:
            state = normalise_panel_state(state_source[panel_id])

            if state["state"] != "ON":
                r = g = b = 0
            else:
                brightness_255 = state["brightness"] / 255
                color = state["color"]
                r = clamp(color["r"] * brightness_255)
                g = clamp(color["g"] * brightness_255)
                b = clamp(color["b"] * brightness_255)

            parts.extend(
                [
                    str(panel_id),
                    "1",
                    str(r),
                    str(g),
                    str(b),
                    "0",
                    str(
                        bounded_int(
                            state.get("transition", STREAM_TRANSITION_TIME),
                            minimum=0,
                            maximum=65535,
                        )
                    ),
                ]
            )

        anim_data = " ".join(parts)

        payload = {
            "write": {
                "command": "display",
                "version": "2.0",
                "animType": "static",
                "animData": anim_data,
                "loop": False,
                "palette": [],
            }
        }

        response = requests.put(
            f"{NANOLEAF_BASE_URL}/effects",
            json=payload,
            timeout=10,
        )

        if not response.ok:
            print(f"Nanoleaf effect error {response.status_code}")
            response.raise_for_status()

        self.debug_log(f"Rendered {len(self.panel_ids)} panels via REST")

    def enable_extcontrol(self):
        payload = {
            "write": {
                "command": "display",
                "animType": "extControl",
                "extControlVersion": "v2",
            }
        }

        response = requests.put(
            f"{NANOLEAF_BASE_URL}/effects",
            json=payload,
            timeout=10,
        )

        if response.status_code == 422:
            fallback_payload = {
                "write": {
                    "command": "display",
                    "animType": "extControl",
                }
            }

            response = requests.put(
                f"{NANOLEAF_BASE_URL}/effects",
                json=fallback_payload,
                timeout=10,
            )

        if not response.ok:
            print(f"Nanoleaf extControl error {response.status_code}")
            response.raise_for_status()

        self.debug_log("Enabled Nanoleaf extControl mode")

    def apply_bridge_effect_to_snapshot(
        self,
        state_snapshot: Dict[int, dict],
    ) -> Dict[int, dict]:
        with self.lock:
            bridge_effect = self.bridge_effect

        if bridge_effect == SPARKLE_EFFECT_NAME:
            return self.apply_sparkle_effect_to_snapshot(state_snapshot)

        return state_snapshot

    def deterministic_unit_float(self, value: float) -> float:
        """Return a stable pseudo-random value in the range 0.0-1.0.

        This avoids picking new random targets every frame while still giving
        each panel its own phase/speed character. The result is deterministic
        across restarts for the same panel IDs.
        """
        raw = math.sin(value * 12.9898) * 43758.5453
        return raw - math.floor(raw)

    def blaze_sparkle_multiplier_for_panel(self, panel: Panel, now: float) -> float:
        """Continuous Blaze-style brightness multiplier for one panel.

        Instead of stepping between random brightness targets, combine two slow
        sine waves with a stable per-panel phase and a small spatial offset.
        This gives each panel organic movement while remaining smooth at the
        extControl stream frame rate.
        """
        minimum = SPARKLE_MIN_MULTIPLIER
        maximum = SPARKLE_MAX_MULTIPLIER
        if maximum <= minimum:
            return minimum

        phase_one = self.deterministic_unit_float(panel.panel_id + 11.0) * math.tau
        phase_two = self.deterministic_unit_float(panel.panel_id + 37.0) * math.tau

        # Tiny stable speed variation prevents every panel from breathing in
        # perfect lockstep. The global speed still controls the overall tempo.
        speed_variation = 0.82 + (
            self.deterministic_unit_float(panel.panel_id + 71.0) * 0.36
        )
        t = now * SPARKLE_BLAZE_SPEED * speed_variation * math.tau

        spatial_offset = (
            (float(panel.x) * SPARKLE_BLAZE_SPATIAL_SCALE)
            + (float(-panel.y) * SPARKLE_BLAZE_SPATIAL_SCALE * 0.8)
        )

        secondary_amount = SPARKLE_BLAZE_SECONDARY_AMOUNT
        primary = math.sin(t + phase_one + spatial_offset)
        secondary = math.sin((t * 1.73) + phase_two - (spatial_offset * 0.6))
        wave = (primary * (1.0 - secondary_amount)) + (secondary * secondary_amount)

        # Convert -1..1 to 0..1 and apply smoothstep easing so peaks and troughs
        # roll in/out like a flame rather than ticking like a random sparkle.
        normalised = max(0.0, min(1.0, (wave + 1.0) * 0.5))
        eased = normalised * normalised * (3.0 - (2.0 * normalised))

        return minimum + ((maximum - minimum) * eased)

    def apply_sparkle_effect_to_snapshot(
        self,
        state_snapshot: Dict[int, dict],
    ) -> Dict[int, dict]:
        now = time.monotonic()
        panel_by_id = {panel.panel_id: panel for panel in self.panels}
        latest_multipliers: Dict[int, float] = {}

        for panel_id in self.panel_ids:
            if panel_id not in state_snapshot:
                continue

            panel_state = normalise_panel_state(state_snapshot[panel_id])
            if panel_state["state"] != "ON":
                continue

            panel = panel_by_id.get(panel_id)
            if panel is None:
                continue

            multiplier = self.blaze_sparkle_multiplier_for_panel(panel, now)
            latest_multipliers[panel_id] = multiplier
            panel_state["brightness"] = clamp(panel_state["brightness"] * multiplier)
            state_snapshot[panel_id] = panel_state

        # Keep this populated for debugging/attributes without using it as the
        # source of the animation. The animation itself is time-continuous.
        with self.lock:
            self.sparkle_multipliers = latest_multipliers
            self.sparkle_next_update = now

        return state_snapshot

    def build_extcontrol_packet(self, state_snapshot: Dict[int, dict]) -> bytes:
        packet = bytearray()

        packet += struct.pack(">H", len(state_snapshot))

        for panel_id in state_snapshot:
            state = normalise_panel_state(state_snapshot[panel_id])

            if state["state"] != "ON":
                r = g = b = 0
            else:
                brightness_255 = state["brightness"] / 255
                color = state["color"]

                r = clamp(color["r"] * brightness_255)
                g = clamp(color["g"] * brightness_255)
                b = clamp(color["b"] * brightness_255)

            transition_time = bounded_int(
                state.get("transition", STREAM_TRANSITION_TIME),
                minimum=0,
                maximum=65535,
            )

            packet += struct.pack(
                ">HBBBBH",
                panel_id,
                r,
                g,
                b,
                0,
                transition_time,
            )

        return bytes(packet)

    # ----------------------------
    # Layout JSON and SVG preview
    # ----------------------------

    def build_layout_payload(self) -> dict:
        radius = infer_panel_radius(self.panels)
        panel_items = []

        for panel in self.panels:
            polygon = panel_polygon_points(panel, radius)
            panel_items.append(
                {
                    "panel_id": panel.panel_id,
                    "x": panel.x,
                    "y": panel.y,
                    "shape_type": panel.shape_type,
                    "shape": shape_kind_for_type(panel.shape_type),
                    "orientation": panel.orientation,
                    "polygon": [
                        {"x": round(x, 3), "y": round(y, 3)}
                        for x, y in polygon
                    ],
                    "mqtt_command_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/set",
                    "mqtt_state_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/state",
                }
            )

        all_points = [
            (point["x"], point["y"])
            for item in panel_items
            for point in item["polygon"]
        ]
        if all_points:
            min_x = min(x for x, _ in all_points)
            max_x = max(x for x, _ in all_points)
            min_y = min(y for _, y in all_points)
            max_y = max(y for _, y in all_points)
        else:
            min_x = min_y = 0
            max_x = max_y = 1

        return {
            "device_id": DEVICE_ID,
            "device_name": DEVICE_NAME,
            "base_topic": BASE_TOPIC,
            "panel_count": len(panel_items),
            "panels": panel_items,
            "zones": [
                {
                    "id": zone.zone_id,
                    "name": zone.name,
                    "panel_ids": zone.panel_ids,
                    "brightness_multiplier": zone.brightness_multiplier,
                    "max_brightness": zone.max_brightness,
                    "effective_max_brightness": zone_effective_max_brightness(zone),
                    "mqtt_command_topic": f"{BASE_TOPIC}/zone/{zone.zone_id}/set",
                    "mqtt_state_topic": f"{BASE_TOPIC}/zone/{zone.zone_id}/state",
                }
                for zone in self.zones
            ],
            "preview": {
                "panel_radius": round(radius, 3),
                "panel_radius_multiplier": LAYOUT_PREVIEW_PANEL_RADIUS_MULTIPLIER,
                "min_panel_radius": LAYOUT_PREVIEW_MIN_PANEL_RADIUS,
                "padding": LAYOUT_PREVIEW_PADDING,
            },
            "bounds": {
                "min_x": round(min_x, 3),
                "max_x": round(max_x, 3),
                "min_y": round(min_y, 3),
                "max_y": round(max_y, 3),
                "width": round(max_x - min_x, 3),
                "height": round(max_y - min_y, 3),
            },
        }

    def publish_layout_json(self):
        payload = self.build_layout_payload()

        self.client.publish(
            f"{BASE_TOPIC}/layout",
            json.dumps(payload, separators=(",", ":")),
            retain=True,
        )
        self.client.publish(
            f"{BASE_TOPIC}/layout/state",
            str(payload["panel_count"]),
            retain=True,
        )

    def build_framebuffer_payload(self) -> dict:
        with self.lock:
            state_snapshot = copy.deepcopy(self.state)
            device_power_on = self.device_power_on
            active_effect = self.active_effect
            bridge_effect = self.bridge_effect

        panels = {}
        for panel in self.panels:
            state = normalise_panel_state(
                state_snapshot.get(panel.panel_id, default_panel_state())
            )
            panels[str(panel.panel_id)] = {
                "panel_id": panel.panel_id,
                "state": state["state"],
                "color_mode": state["color_mode"],
                "brightness": state["brightness"],
                "color": state["color"],
                "rendered_color": rendered_color_for_state(state),
                "transition": state["transition"],
                "mqtt_command_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/set",
                "mqtt_state_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/state",
            }

        return {
            "device_id": DEVICE_ID,
            "device_name": DEVICE_NAME,
            "base_topic": BASE_TOPIC,
            "panel_count": len(panels),
            "updated_at": int(time.time()),
            "nanoleaf_global_power": device_power_on,
            "active_effect": active_effect,
            "bridge_effect": bridge_effect,
            "panels": panels,
        }

    def publish_framebuffer_json(self):
        payload = self.build_framebuffer_payload()

        self.client.publish(
            f"{BASE_TOPIC}/framebuffer",
            json.dumps(payload, separators=(",", ":")),
            retain=True,
        )
        self.client.publish(
            f"{BASE_TOPIC}/framebuffer/state",
            str(payload["updated_at"]),
            retain=True,
        )

    def build_layout_svg(self, state_snapshot: Optional[Dict[int, dict]] = None) -> str:
        state_source = copy.deepcopy(state_snapshot or self.state)
        state_source = self.apply_bridge_effect_to_snapshot(state_source)
        radius = infer_panel_radius(self.panels)

        panel_shapes = []
        all_points: List[Tuple[float, float]] = []

        for panel in self.panels:
            points = panel_polygon_points(panel, radius)
            all_points.extend(points)
            panel_shapes.append((panel, points))

        if all_points:
            min_x = min(x for x, _ in all_points) - LAYOUT_PREVIEW_PADDING
            max_x = max(x for x, _ in all_points) + LAYOUT_PREVIEW_PADDING
            min_y = min(y for _, y in all_points) - LAYOUT_PREVIEW_PADDING
            max_y = max(y for _, y in all_points) + LAYOUT_PREVIEW_PADDING
        else:
            min_x = min_y = 0
            max_x = max_y = 100

        width = max(1.0, max_x - min_x)
        height = max(1.0, max_y - min_y)
        font_size = max(8.0, radius * 0.22)
        escaped_name = html.escape(DEVICE_NAME)

        parts = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" '
                f'viewBox="{min_x:.3f} {min_y:.3f} {width:.3f} {height:.3f}" '
                f'width="{width:.0f}" height="{height:.0f}" '
                f'role="img" aria-label="{escaped_name} panel preview">'
            ),
            f'<rect x="{min_x:.3f}" y="{min_y:.3f}" width="{width:.3f}" height="{height:.3f}" fill="{html.escape(LAYOUT_PREVIEW_BACKGROUND)}"/>',
        ]

        for panel, points in panel_shapes:
            state = normalise_panel_state(state_source.get(panel.panel_id, default_panel_state()))
            fill = svg_colour_for_panel_state(state)
            text_colour = panel_text_colour(state)
            point_text = " ".join(f"{x:.3f},{y:.3f}" for x, y in points)
            center_x = float(panel.x)
            center_y = float(-panel.y)
            panel_id_text = html.escape(str(panel.panel_id))
            shape_name = html.escape(shape_kind_for_type(panel.shape_type))

            parts.append(
                f'<g id="panel-{panel.panel_id}" data-panel-id="{panel.panel_id}" '
                f'data-shape-type="{html.escape(str(panel.shape_type))}" '
                f'data-shape="{shape_name}" data-orientation="{panel.orientation}">'
            )
            parts.append(
                f'<title>Panel {panel_id_text}</title>'
            )
            parts.append(
                f'<polygon points="{point_text}" fill="{fill}" '
                f'stroke="{html.escape(LAYOUT_PREVIEW_STROKE)}" stroke-width="3" '
                f'stroke-linejoin="round"/>'
            )

            if LAYOUT_PREVIEW_LABELS:
                parts.append(
                    f'<text x="{center_x:.3f}" y="{center_y:.3f}" '
                    f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
                    f'font-size="{font_size:.2f}" font-weight="700" '
                    f'text-anchor="middle" dominant-baseline="central" '
                    f'fill="{text_colour}">{panel_id_text}</text>'
                )

            parts.append('</g>')

        parts.append('</svg>')
        return "".join(parts)

    def schedule_preview_publish(self, immediate: bool = False):
        self.reporting.preview(immediate)

    def publish_preview_image(self):
        if not ENABLE_LAYOUT_PREVIEW:
            return

        with self.lock:
            state_snapshot = copy.deepcopy(self.state)

        try:
            svg = self.build_layout_svg(state_snapshot)
        except Exception as exc:
            print(f"Could not render layout preview SVG: {exc}")
            return

        self.client.publish(
            f"{BASE_TOPIC}/preview/image",
            svg.encode("utf-8"),
            retain=True,
        )
        self.client.publish(
            f"{BASE_TOPIC}/preview/state",
            str(int(time.time())),
            retain=True,
        )

    # ----------------------------
    # MQTT discovery and state
    # ----------------------------

    def cleanup_removed_zones(self):
        # Only remove retained topics previously advertised by this installation.
        path = STATE_FILE.with_suffix(".zones.json")
        current = {f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_zone_{z.zone_id}/config"
                   for z in self.zones}
        try:
            saved = json.loads(path.read_text()) if path.exists() else []
            if not isinstance(saved, list):
                return
            for topic in set(saved) - current:
                if (isinstance(topic, str)
                        and topic.startswith(f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_zone_")
                        and topic.endswith("/config")):
                    zone_id = topic.removeprefix(f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_zone_").removesuffix("/config")
                    self.client.publish(f"{DISCOVERY_PREFIX}/number/{DEVICE_ID}_bridge_scale_{zone_id}/config", "", retain=True)
                    result = self.client.publish(topic, "", qos=1, retain=True)
                    if result.rc != mqtt.MQTT_ERR_SUCCESS:
                        return
            if current != set(saved):
                temp = path.with_suffix(".tmp")
                temp.write_text(json.dumps(sorted(current)))
                temp.replace(path)
        except (OSError, ValueError, TypeError) as exc:
            print(f"Could not reconcile zone discovery: {exc}")

    def publish_zone_attributes(self, zone):
        attrs = {
            "zone_id": zone.zone_id,
            "panel_ids": zone.panel_ids,
            "panel_count": len(zone.panel_ids),
            "brightness_multiplier": zone.brightness_multiplier,
            "max_brightness": zone.max_brightness,
            "effective_max_brightness": zone_effective_max_brightness(zone),
        }

        self.client.publish(
            f"{BASE_TOPIC}/zone/{zone.zone_id}/attributes",
            json.dumps(attrs),
            retain=True,
        )

    def publish_discovery(self):
        device = {
            "identifiers": [DEVICE_ID],
            "name": DEVICE_NAME,
            "manufacturer": "Nanoleaf",
            "model": "Shapes",
        }

        panel_unique_ids = [
            f"{DEVICE_ID}_panel_{panel_id}" for panel_id in self.panel_ids
        ]

        whole_config = {
            "name": "All Panels",
            "unique_id": f"{DEVICE_ID}_all",
            "schema": "json",
            "command_topic": f"{BASE_TOPIC}/set",
            "state_topic": f"{BASE_TOPIC}/state",
            "json_attributes_topic": f"{BASE_TOPIC}/attributes",
            "availability_topic": f"{BASE_TOPIC}/status",
            "brightness": True,
            "supported_color_modes": ["rgb"],
            "optimistic": False,
            "device": device,
            "group": panel_unique_ids,
            "icon": "mdi:hexagon-multiple-outline",
        }

        if ENABLE_NANOLEAF_EFFECTS:
            whole_config["effect"] = True
            whole_config["effect_list"] = self.get_effect_list_for_ha()

        self.client.publish(
            f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_all/config",
            json.dumps(whole_config),
            retain=True,
        )

        for panel in self.panels:
            unique_id = f"{DEVICE_ID}_panel_{panel.panel_id}"

            panel_config = {
                "name": f"Panel {panel.panel_id}",
                "unique_id": unique_id,
                "schema": "json",
                "command_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/set",
                "state_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/state",
                "json_attributes_topic": f"{BASE_TOPIC}/panel/{panel.panel_id}/attributes",
                "availability_topic": f"{BASE_TOPIC}/status",
                "brightness": True,
                "supported_color_modes": ["rgb"],
                "optimistic": False,
                "device": device,
                "icon": "mdi:hexagon-outline",
            }

            self.client.publish(
                f"{DISCOVERY_PREFIX}/light/{unique_id}/config",
                json.dumps(panel_config),
                retain=True,
            )

            attrs = {
                "panel_id": panel.panel_id,
                "x": panel.x,
                "y": panel.y,
                "shape_type": panel.shape_type,
                "shape": shape_kind_for_type(panel.shape_type),
                "orientation": panel.orientation,
            }

            self.client.publish(
                f"{BASE_TOPIC}/panel/{panel.panel_id}/attributes",
                json.dumps(attrs),
                retain=True,
            )

        for zone in self.zones:
            unique_id = f"{DEVICE_ID}_zone_{zone.zone_id}"
            zone_panel_unique_ids = [
                f"{DEVICE_ID}_panel_{panel_id}" for panel_id in zone.panel_ids
            ]

            zone_config = {
                "name": zone.name,
                "unique_id": unique_id,
                "schema": "json",
                "command_topic": f"{BASE_TOPIC}/zone/{zone.zone_id}/set",
                "state_topic": f"{BASE_TOPIC}/zone/{zone.zone_id}/state",
                "json_attributes_topic": f"{BASE_TOPIC}/zone/{zone.zone_id}/attributes",
                "availability_topic": f"{BASE_TOPIC}/status",
                "brightness": True,
                "supported_color_modes": ["rgb", "xy"],
                "optimistic": False,
                "device": device,
                "group": zone_panel_unique_ids,
                "icon": "mdi:shape-polygon-plus",
            }

            self.client.publish(
                f"{DISCOVERY_PREFIX}/light/{unique_id}/config",
                json.dumps(zone_config),
                retain=True,
            )

            self.publish_zone_attributes(zone)

        layout_sensor_config = {
            "name": "Layout",
            "unique_id": f"{DEVICE_ID}_layout",
            "state_topic": f"{BASE_TOPIC}/layout/state",
            "json_attributes_topic": f"{BASE_TOPIC}/layout",
            "availability_topic": f"{BASE_TOPIC}/status",
            "device": device,
            "icon": "mdi:vector-polygon",
        }

        self.client.publish(
            f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}_layout/config",
            json.dumps(layout_sensor_config),
            retain=True,
        )

        framebuffer_sensor_config = {
            "name": "Framebuffer",
            "unique_id": f"{DEVICE_ID}_framebuffer",
            "state_topic": f"{BASE_TOPIC}/framebuffer/state",
            "json_attributes_topic": f"{BASE_TOPIC}/framebuffer",
            "availability_topic": f"{BASE_TOPIC}/status",
            "device": device,
            "icon": "mdi:memory",
        }

        self.client.publish(
            f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}_framebuffer/config",
            json.dumps(framebuffer_sensor_config),
            retain=True,
        )

        if ENABLE_PAINTER_BRUSH:
            brush_config = {
                "name": PAINTER_BRUSH_NAME,
                "unique_id": f"{DEVICE_ID}_painter_brush",
                "schema": "json",
                "command_topic": f"{BASE_TOPIC}/brush/set",
                "state_topic": f"{BASE_TOPIC}/brush/state",
                "json_attributes_topic": f"{BASE_TOPIC}/brush/attributes",
                "availability_topic": f"{BASE_TOPIC}/status",
                "brightness": True,
                "supported_color_modes": ["rgb", "xy"],
                "optimistic": False,
                "device": device,
                "icon": "mdi:brush-variant",
            }

            self.client.publish(
                f"{DISCOVERY_PREFIX}/light/{DEVICE_ID}_painter_brush/config",
                json.dumps(brush_config),
                retain=True,
            )
            self.publish_brush_state()

        if ENABLE_LAYOUT_PREVIEW:
            preview_config = {
                "name": "Panel Preview",
                "unique_id": f"{DEVICE_ID}_panel_preview",
                "image_topic": f"{BASE_TOPIC}/preview/image",
                "content_type": "image/svg+xml",
                "availability_topic": f"{BASE_TOPIC}/status",
                "device": device,
                "icon": "mdi:image-filter-center-focus",
            }

            self.client.publish(
                f"{DISCOVERY_PREFIX}/image/{DEVICE_ID}_panel_preview/config",
                json.dumps(preview_config),
                retain=True,
            )

        self.management.discovery(device)
        self.publish_global_attributes(force=True)

        print(
            f"Published MQTT discovery for {len(self.panels)} panels, "
            f"{len(self.zones)} zones, plus whole-light, layout, framebuffer, "
            "brush, and preview entities"
        )

    def publish_all_states(self):
        self.publish_changes(set(self.panel_ids))
        self.schedule_preview_publish()

    def state_for_mqtt(self, state: dict) -> dict:
        normalised = normalise_panel_state(state)

        return {
            "state": normalised["state"],
            "color_mode": "rgb",
            "brightness": normalised["brightness"],
            "color": normalised["color"],
            "transition": normalised["transition"],
        }

    def effective_panel_state(self, panel_id: int) -> dict:
        with self.lock:
            desired = self.state_for_mqtt(self.state[panel_id])
            device_power_on = self.device_power_on

        effective = copy.deepcopy(desired)

        if PUBLISH_EFFECTIVE_OFF_WHEN_GLOBAL_OFF and device_power_on is False:
            effective["state"] = "OFF"

        return effective

    def aggregate_panel_ids_state(self, panel_ids: List[int]) -> dict:
        with self.lock:
            device_power_on = self.device_power_on
            state_values = [
                normalise_panel_state(self.state[panel_id])
                for panel_id in panel_ids
                if panel_id in self.state
            ]

        off_state = {
            "state": "OFF",
            "color_mode": "rgb",
            "brightness": 255,
            "color": {
                "r": 255,
                "g": 255,
                "b": 255,
            },
            "transition": STREAM_TRANSITION_TIME,
        }

        if not state_values:
            return off_state

        if PUBLISH_EFFECTIVE_OFF_WHEN_GLOBAL_OFF and device_power_on is False:
            return off_state

        on_panels = [state for state in state_values if state["state"] == "ON"]
        if not on_panels:
            return off_state

        brightness = round(
            sum(panel["brightness"] for panel in on_panels) / len(on_panels)
        )

        color = {
            "r": round(sum(panel["color"]["r"] for panel in on_panels) / len(on_panels)),
            "g": round(sum(panel["color"]["g"] for panel in on_panels) / len(on_panels)),
            "b": round(sum(panel["color"]["b"] for panel in on_panels) / len(on_panels)),
        }

        transition = round(
            sum(
                panel.get("transition", STREAM_TRANSITION_TIME)
                for panel in on_panels
            )
            / len(on_panels)
        )

        return {
            "state": "ON",
            "color_mode": "rgb",
            "brightness": brightness,
            "color": color,
            "transition": bounded_int(transition, minimum=0, maximum=65535),
        }

    def publish_panel_state(self, panel_id: int):
        payload = json.dumps(self.effective_panel_state(panel_id))

        self.client.publish(
            f"{BASE_TOPIC}/panel/{panel_id}/state",
            payload,
            retain=True,
        )

    def publish_zone_state(self, zone: Zone):
        with self.lock:
            state = self.aggregate_panel_ids_state(zone.panel_ids)
            # The zone slider represents input. Panels and the preview keep
            # reporting the actual scaled values. Never feed output back as input.
            if zone.zone_id in self.zone_requests:
                state["brightness"] = self.zone_requests[zone.zone_id]
            elif state["state"] == "ON" and zone.brightness_multiplier > 0:
                state["brightness"] = clamp(state["brightness"] / zone.brightness_multiplier)
        payload = json.dumps(state)

        self.client.publish(
            f"{BASE_TOPIC}/zone/{zone.zone_id}/state",
            payload,
            retain=True,
        )

    def publish_brush_state(self):
        if not ENABLE_PAINTER_BRUSH:
            return

        with self.lock:
            brush_state = self.state_for_mqtt(self.brush_state)

        self.client.publish(
            f"{BASE_TOPIC}/brush/state",
            json.dumps(brush_state),
            retain=True,
        )

        attrs = {
            "purpose": "Colour and brightness source for the Nanoleaf panel painter card",
            "does_not_render_directly": True,
            "framebuffer_topic": f"{BASE_TOPIC}/framebuffer",
        }
        self.client.publish(
            f"{BASE_TOPIC}/brush/attributes",
            json.dumps(attrs),
            retain=True,
        )

    def whole_light_brightness_255(
        self,
        state_values: List[dict],
        device_brightness: Optional[int],
    ) -> int:
        if device_brightness is not None:
            return bounded_int(
                (device_brightness / 100) * 255,
                minimum=1,
                maximum=255,
            )

        on_panels = [state for state in state_values if state["state"] == "ON"]
        if on_panels:
            return bounded_int(
                sum(panel["brightness"] for panel in on_panels) / len(on_panels),
                minimum=1,
                maximum=255,
            )

        return bounded_int(
            (GLOBAL_BRIGHTNESS_VALUE / 100) * 255,
            minimum=1,
            maximum=255,
        )

    def publish_whole_state(self):
        with self.lock:
            device_power_on = self.device_power_on
            device_brightness = self.device_brightness
            active_effect = self.active_effect
            bridge_effect = self.bridge_effect
            reported_effect = active_effect or bridge_effect or BRIDGE_EFFECT_NAME
            state_values = [
                normalise_panel_state(state) for state in self.state.values()
            ]

        remembered_brightness_255 = self.whole_light_brightness_255(
            state_values,
            device_brightness,
        )

        off_state = {
            "state": "OFF",
            "color_mode": "rgb",
            "brightness": remembered_brightness_255,
            "color": {
                "r": 255,
                "g": 255,
                "b": 255,
            },
            "transition": STREAM_TRANSITION_TIME,
            "effect": reported_effect,
        }

        if PUBLISH_EFFECTIVE_OFF_WHEN_GLOBAL_OFF and device_power_on is False:
            whole_state = off_state
        elif active_effect:
            brightness_255 = remembered_brightness_255

            whole_state = {
                "state": "ON",
                "color_mode": "rgb",
                "brightness": brightness_255,
                "color": {
                    "r": 255,
                    "g": 255,
                    "b": 255,
                },
                "transition": STREAM_TRANSITION_TIME,
                "effect": active_effect,
            }
        else:
            on_panels = [state for state in state_values if state["state"] == "ON"]

            if not on_panels:
                whole_state = off_state
            else:
                brightness = round(
                    sum(panel["brightness"] for panel in on_panels) / len(on_panels)
                )

                color = {
                    "r": round(
                        sum(panel["color"]["r"] for panel in on_panels) / len(on_panels)
                    ),
                    "g": round(
                        sum(panel["color"]["g"] for panel in on_panels) / len(on_panels)
                    ),
                    "b": round(
                        sum(panel["color"]["b"] for panel in on_panels) / len(on_panels)
                    ),
                }

                transition = round(
                    sum(
                        panel.get("transition", STREAM_TRANSITION_TIME)
                        for panel in on_panels
                    )
                    / len(on_panels)
                )

                whole_state = {
                    "state": "ON",
                    "color_mode": "rgb",
                    "brightness": brightness,
                    "color": color,
                    "transition": bounded_int(transition, minimum=0, maximum=65535),
                    "effect": reported_effect,
                }

        self.client.publish(
            f"{BASE_TOPIC}/state",
            json.dumps(whole_state),
            retain=True,
        )

    def publish_global_attributes(self, force=False):
        with self.lock:
            attrs = {
                "nanoleaf_global_power": self.device_power_on,
                "nanoleaf_global_brightness": self.device_brightness,
                "output_mode": OUTPUT_MODE,
                "debug_logging": self.management.values["debug_logging"] == "ON",
                "use_streaming": USE_STREAMING,
                "stream_fps": self.management.values["stream_fps"],
                "global_brightness_limit": self.management.values["brightness_limit"],
                "stream_transition_time_default": STREAM_TRANSITION_TIME,
                "extcontrol_port": EXTCONTROL_PORT,
                "force_global_on_on_render": FORCE_GLOBAL_ON_ON_RENDER,
                "force_global_brightness_on_render": FORCE_GLOBAL_BRIGHTNESS_ON_RENDER,
                "global_brightness_value": GLOBAL_BRIGHTNESS_VALUE,
                "remember_effect_brightness": REMEMBER_EFFECT_BRIGHTNESS,
                "remembered_nanoleaf_brightness": self.remembered_nanoleaf_brightness(),
                "sync_global_state": SYNC_GLOBAL_STATE,
                "effects_enabled": ENABLE_NANOLEAF_EFFECTS,
                "active_effect": self.active_effect or self.bridge_effect or BRIDGE_EFFECT_NAME,
                "native_effect": self.active_effect,
                "bridge_effect": self.bridge_effect,
                "bridge_effects_enabled": ENABLE_BRIDGE_EFFECTS,
                "sparkle_effect_name": SPARKLE_EFFECT_NAME,
                "sparkle_interval_seconds": SPARKLE_INTERVAL_SECONDS,
                "sparkle_min_multiplier": SPARKLE_MIN_MULTIPLIER,
                "sparkle_max_multiplier": SPARKLE_MAX_MULTIPLIER,
                "sparkle_smoothing": SPARKLE_SMOOTHING,
                "sparkle_blaze_speed": SPARKLE_BLAZE_SPEED,
                "sparkle_blaze_spatial_scale": SPARKLE_BLAZE_SPATIAL_SCALE,
                "sparkle_blaze_secondary_amount": SPARKLE_BLAZE_SECONDARY_AMOUNT,
                "effect_count": len(self.effects),
                "effects": self.get_effect_list_for_ha(),
                "zone_count": len(self.zones),
                "zones": [
                    {
                        "id": zone.zone_id,
                        "name": zone.name,
                        "panel_ids": zone.panel_ids,
                        "brightness_multiplier": zone.brightness_multiplier,
                        "max_brightness": zone.max_brightness,
                        "effective_max_brightness": zone_effective_max_brightness(zone),
                    }
                    for zone in self.zones
                ],
                "layout_topic": f"{BASE_TOPIC}/layout",
                "framebuffer_topic": f"{BASE_TOPIC}/framebuffer",
                "preview_image_topic": f"{BASE_TOPIC}/preview/image",
                "layout_preview_enabled": ENABLE_LAYOUT_PREVIEW,
                "layout_preview_panel_radius_multiplier": LAYOUT_PREVIEW_PANEL_RADIUS_MULTIPLIER,
                "layout_preview_min_panel_radius": LAYOUT_PREVIEW_MIN_PANEL_RADIUS,
                "painter_brush_enabled": ENABLE_PAINTER_BRUSH,
                "painter_brush_name": PAINTER_BRUSH_NAME,
                "painter_brush_command_topic": f"{BASE_TOPIC}/brush/set",
            }

        with self.publish_lock:
            if force or self.last_attributes != attrs:
                self.client.publish(f"{BASE_TOPIC}/attributes", json.dumps(attrs), retain=True)
                self.last_attributes = attrs


# ----------------------------
# Main
# ----------------------------


def main(setup=None):
    delay = 1
    while True:
        try:
            panels = get_panel_layout()
            break
        except (requests.RequestException, OSError, ValueError, RuntimeError) as exc:
            if setup:
                setup.message = "Controller unavailable. Check its address, token and network. Retrying…"
            print(f"Panel discovery failed ({type(exc).__name__}), retry in {delay}s")
            time.sleep(delay)
            delay = min(30, delay * 2)

    print("Discovered controllable panels:")
    for panel in panels:
        print(
            f"  Panel {panel.panel_id}: "
            f"x={panel.x}, y={panel.y}, shape_type={panel.shape_type}, "
            f"orientation={panel.orientation}"
        )

    zones = load_zones_from_options({panel.panel_id for panel in panels})
    if zones:
        print("Configured zones:")
        for zone in zones:
            print(
                f"  {zone.zone_id} ({zone.name}): {zone.panel_ids} "
                f"brightness_multiplier={zone.brightness_multiplier}, "
                f"max_brightness={zone.max_brightness}, "
                f"effective_max={zone_effective_max_brightness(zone)}"
            )
    else:
        print("No configured zones; only All Panels and individual panel lights will be exposed")

    bridge = NanoleafBridge(panels, zones=zones)
    if setup:
        setup.bridge = bridge
        setup.message = "Connecting to MQTT"

    def terminate(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    bridge.start()


if __name__ == "__main__":
    main()
