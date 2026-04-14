"""
Android Device Automation Agent
──────────────────────────────────
Mirrors the web ReAct loop but uses uiautomator2 + adb to control a
connected Android device.  Natural language → LLM plan → device actions.
"""

import re
import os
import json
import time
import base64
import subprocess
import streamlit as st

try:
    import uiautomator2 as u2
except ImportError:
    u2 = None


# ── Helpers ───────────────────────────────────────────────────────────────────
def _log(message, level="info"):
    import uuid
    log_id = str(uuid.uuid4())
    st.session_state.logs.append({
        "id": log_id,
        "message": message, 
        "type": level,
        "feedback": None
    })
    return log_id


def _adb(*args) -> str:
    """Run an adb command and return stdout."""
    try:
        r = subprocess.run(
            ["adb", *args],
            capture_output=True, text=True, timeout=15,
        )
        return r.stdout.strip()
    except Exception as e:
        return str(e)


# ── Device connection ─────────────────────────────────────────────────────────
def list_devices() -> list[str]:
    """Return serial numbers of connected devices."""
    out = _adb("devices")
    serials = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def connect_device(serial: str | None = None):
    """Return a uiautomator2 device handle."""
    if u2 is None:
        raise ImportError(
            "uiautomator2 is not installed. Run: pip install uiautomator2"
        )
    if serial:
        return u2.connect(serial)
    return u2.connect()  # first available


# ── UI hierarchy snapshot ─────────────────────────────────────────────────────
def android_snapshot(device) -> str:
    """
    Dump the device UI hierarchy and compress it into a text representation
    similar to the accessibility tree used for web automation.
    """
    try:
        xml = device.dump_hierarchy()
    except Exception as e:
        return f"[Hierarchy dump failed: {e}]"

    lines = []
    # Extract useful nodes from the XML
    for m in re.finditer(
        r'<node\s+([^>]+?)/?>', xml,
    ):
        attrs_str = m.group(1)
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', attrs_str))

        cls       = attrs.get("class", "")
        text      = attrs.get("text", "")
        desc      = attrs.get("content-desc", "")
        res_id    = attrs.get("resource-id", "")
        clickable = attrs.get("clickable", "false")
        enabled   = attrs.get("enabled", "true")
        bounds    = attrs.get("bounds", "")

        # Skip invisible / empty nodes
        if enabled == "false":
            continue
        if not text and not desc and not res_id:
            continue

        short_cls = cls.rsplit(".", 1)[-1] if cls else "View"
        label = text or desc or res_id.rsplit("/", 1)[-1]
        extras = []
        if clickable == "true":
            extras.append("clickable")
        if res_id:
            extras.append(f"id={res_id}")
        if bounds:
            extras.append(f"bounds={bounds}")

        line = f"  [{short_cls}] {label}"
        if extras:
            line += f"  ({', '.join(extras)})"
        lines.append(line)

    # Deduplicate and cap
    seen = set()
    unique = []
    for l in lines:
        if l not in seen:
            seen.add(l)
            unique.append(l)
    unique = unique[:80]

    # Prepend device info
    try:
        info = device.info
        header = (
            f"Device: {info.get('productName', 'unknown')}\n"
            f"Screen: {info.get('displayWidth', '?')}x{info.get('displayHeight', '?')}\n"
            f"Current App: {info.get('currentPackageName', 'unknown')}\n"
        )
    except Exception:
        header = "Device: connected\n"

    return header + "UI Elements:\n" + "\n".join(unique)


# ── Semantic map builder ──────────────────────────────────────────────────────
def build_android_semantic_map(snapshot: str) -> dict:
    """Parse the snapshot into a structured dict of element categories."""
    elements = {
        "buttons": [], "inputs": [], "text_views": [],
        "images": [], "navigation_tabs": [], "other_clickable": [],
    }
    for line in snapshot.splitlines():
        lower = line.lower().strip()
        if not lower or lower.startswith("device:") or lower.startswith("screen:"):
            continue
        
        # Specific detection for navigation tabs (common in social apps)
        if any(x in lower for x in ["tab", "bottomnavigation", "tabitem"]):
            elements["navigation_tabs"].append(line.strip())
        elif "button" in lower:
            elements["buttons"].append(line.strip())
        elif any(k in lower for k in ["edittext", "textfield", "searchview", "autocomplete"]):
            elements["inputs"].append(line.strip())
        elif "imageview" in lower or "image" in lower:
            elements["images"].append(line.strip())
        elif "textview" in lower:
            elements["text_views"].append(line.strip())
        elif "clickable" in lower:
            elements["other_clickable"].append(line.strip())
    # Cap each list
    for k in elements:
        elements[k] = elements[k][:15]
    return elements


# ── Plan generator (Android-specific prompt) ──────────────────────────────────
def generate_android_plan(
    prompt: str,
    model_name: str,
    call_llm,
    snapshot: str | None = None,
    history: list | None = None,
    semantic_hint: dict | None = None,
):
    smap = build_android_semantic_map(snapshot) if snapshot else {}

    map_block = "\nSEMANTIC DEVICE MAP (ground your actions HERE):\n"
    map_block += f"  Tabs/Nav      : {smap.get('navigation_tabs', [])[:6]}\n"
    map_block += f"  Buttons       : {smap.get('buttons', [])[:8]}\n"
    map_block += f"  Inputs        : {smap.get('inputs', [])[:6]}\n"
    map_block += f"  TextViews     : {smap.get('text_views', [])[:8]}\n"
    map_block += f"  Images        : {smap.get('images', [])[:4]}\n"
    map_block += f"  Other clickable: {smap.get('other_clickable', [])[:6]}\n"
    map_block += "CRITICAL: Only interact with elements present in the map above.\n"

    hint_block = ""
    if semantic_hint:
        hint_block = (
            "\n\n🔴 SEMANTIC RECOVERY — follow this strategy:\n"
            f"What is on screen: {str(semantic_hint.get('what_i_see', ''))}\n"
            f"Why previous failed: {str(semantic_hint.get('why_it_failed', ''))}\n"
            f"New strategy: {str(semantic_hint.get('new_strategy', ''))}\n"
        )

    system_prompt = (
        "You are an expert Android device automation engineer in a ReAct loop.\n"
        "Each step: read the UI snapshot → reason → return ONE JSON action plan.\n\n"

        "RULES:\n"
        "1. Output ONLY valid JSON — no markdown, no backticks.\n"
        "2. JSON must have exactly:\n"
        '   - "thought": concise reasoning\n'
        '   - "tool_calls": array of 1-3 tool objects\n'
        '   - "is_finished": boolean\n'
        "3. Use ONLY these tools:\n"
        "   - android_launch_app(package: str)       — launch app by package name\n"
        "   - android_tap(text: str)                 — tap element by visible text or content-desc\n"
        "   - android_tap_id(resource_id: str)       — tap element by resource-id\n"
        "   - android_tap_bounds(bounds: str)        — tap element by its bounds string (e.g., '[100,200][300,400]')\n"
        "   - android_type(text: str, value: str)    — tap an input field (by text/desc) and type value\n"
        "   - android_type_id(resource_id: str, value: str) — find input by resource-id and type value\n"
        "   - android_swipe(direction: str)          — swipe up/down/left/right\n"
        "   - android_press(key: str)                — press home/back/enter/recent\n"
        "   - android_screenshot()                   — take a screenshot\n"
        "   - android_open_url(url: str)             — open a URL in the default browser\n"
        "   - android_wait(seconds: int)             — wait for N seconds\n\n"

        "COMMON PACKAGE NAMES:\n"
        "  WhatsApp → com.whatsapp\n"
        "  Instagram → com.instagram.android\n"
        "  X / Twitter → com.twitter.android\n"
        "  YouTube → com.google.android.youtube\n"
        "  Facebook → com.facebook.katana\n"
        "  Messenger → com.facebook.orca\n"
        "  Spotify → com.spotify.music\n"
        "  Chrome → com.android.chrome\n"
        "  Settings → com.android.settings\n"
        "  Gmail → com.google.android.gm\n"
        "  Maps → com.google.android.apps.maps\n"
        "  LinkedIn → com.linkedin.android\n"
        "  Phone → com.android.dialer\n\n"

        "TIPS & APP KNOWLEDGE:\n"
        "- **WhatsApp**: Look for 'Search' or 'New chat' to find contacts. The 'Send' button is often a child of a ViewGroup without text (use bounds or nearby resource-id).\n"
        "- **Instagram**: To DM, look for 'Direct', 'Messenger', or a paper plane icon in the top right. Use 'Search' tab to find profiles.\n"
        "- **X (Twitter)**: Use the bottom tabs to navigate. The 'Post' button is usually a '+' or quill icon.\n"
        "- **General**: Wait 2-3s after execution. If you can't find a button by text, try clicking the icon's content-desc or bounds.\n"
        "- For search bars, tap the search icon/bar first, then use android_type.\n"
        "- Use android_press('back') to dismiss keyboard or popups.\n\n"

        "EXAMPLE OUTPUT:\n"
        '{"thought":"Need to open YouTube","tool_calls":[{"tool":"android_launch_app","arguments":{"package":"com.google.android.youtube"}}],"is_finished":false}\n\n'

        + map_block
        + hint_block
        + (f"\n\nSNAPSHOT:\n{snapshot[:3000]}" if snapshot else "")
        + (f"\n\nACTION HISTORY (last 5):\n{json.dumps((history or [])[-5:], indent=2)}" if history else "")
    )

    try:
        text = call_llm(system_prompt, f"User goal: {prompt}", model_name, json_mode=True)
        text = re.sub(r"^```[a-z]*\n?", "", text).rstrip("`").strip()
        plan = json.loads(text)

        # Validate
        for key in ("thought", "tool_calls", "is_finished"):
            if key not in plan:
                _log(f"Invalid plan: missing '{key}'", "error")
                return None
        if not isinstance(plan["tool_calls"], list):
            _log("Invalid plan: 'tool_calls' is not a list", "error")
            return None

        # Normalise arguments
        for cmd in plan["tool_calls"]:
            if "arguments" not in cmd:
                cmd["arguments"] = {
                    k: v for k, v in cmd.items() if k not in ("tool", "thought")
                }
        return plan

    except json.JSONDecodeError as e:
        _log(f"JSON parse error: {e}\nRaw text: {text}", "error")
        return None
    except Exception as e:
        err = str(e)
        if any(x in err for x in ["429", "RESOURCE_EXHAUSTED", "rateLimitExceeded"]):
            _log("⚠️ Rate limit. Switch provider or wait.", "error")
        else:
            _log(f"LLM error: {err}", "error")
        return None


# ── Semantic understanding (recovery on failure) ──────────────────────────────
def android_semantic_understanding(
    snapshot: str, goal: str, failed_attempts: list, model_name: str, call_llm,
) -> dict:
    """When an action fails, deeply understand the screen and suggest a new strategy."""
    failed_str = "\n".join(f"- {a}" for a in failed_attempts[-5:]) if failed_attempts else "None"

    system = (
        "You are an expert Android UI analyst. You receive:\n"
        "1. The user's GOAL\n"
        "2. The LIVE UI hierarchy snapshot\n"
        "3. A list of FAILED attempts\n\n"
        "Your job: figure out what's ACTUALLY on screen and suggest a completely new strategy.\n\n"
        "Output ONLY valid JSON with these keys:\n"
        '- "what_i_see": describe real interactive elements on screen\n'
        '- "why_it_failed": root cause of previous failures\n'
        '- "new_strategy": concrete new approach\n'
    )

    user_msg = f"GOAL: {goal}\n\nFAILED ATTEMPTS:\n{failed_str}\n\nLIVE SCREEN:\n{snapshot[:3000]}"

    try:
        text = call_llm(system, user_msg, model_name, json_mode=True)
        text = re.sub(r"^```[a-z]*\n?", "", text).rstrip("`").strip()
        return json.loads(text)
    except Exception as e:
        _log(f"Semantic understanding error: {e}", "error")
        return {
            "what_i_see": "Parse failed",
            "why_it_failed": str(e),
            "new_strategy": "Scroll down and retry",
        }


# ── Tool executor ─────────────────────────────────────────────────────────────
def execute_android_tool(device, tool_name: str, args: dict) -> str:
    """Dispatch a tool call to the device and return a text result."""
    _log(f"⚙️ `{tool_name}` → {json.dumps(args)[:200]}", "step")

    try:
        if tool_name == "android_launch_app":
            package = args.get("package", "")
            device.app_start(package)
            time.sleep(2)
            return f"Launched {package}"

        elif tool_name == "android_tap":
            text = args.get("text", "")
            el = device(text=text)
            if not el.exists:
                el = device(description=text)
            if not el.exists:
                # Try partial match
                el = device(textContains=text)
            if not el.exists:
                # Try partial match on description
                el = device(descriptionContains=text)
            if el.exists:
                el.click()
                return f"Tapped '{text}'"
            else:
                return f"Error: Element with text '{text}' not found"

        elif tool_name == "android_tap_id":
            resource_id = args.get("resource_id", "")
            el = device(resourceId=resource_id)
            if el.exists:
                el.click()
                return f"Tapped element with id '{resource_id}'"
            else:
                return f"Error: Element with id '{resource_id}' not found"

        elif tool_name == "android_type":
            text = args.get("text", "")
            value = args.get("value", "")
            el = device(text=text)
            if not el.exists:
                el = device(description=text)
            if not el.exists:
                el = device(textContains=text)
            if not el.exists:
                el = device(descriptionContains=text)
            if not el.exists:
                # Try finding any focused EditText
                el = device(className="android.widget.EditText", focused=True)
            if el.exists:
                el.click()
                time.sleep(0.3)
                el.set_text(value)
                return f"Typed '{value}' into '{text}'"
            else:
                return f"Error: Input '{text}' not found"

        elif tool_name == "android_type_id":
            resource_id = args.get("resource_id", "")
            value = args.get("value", "")
            el = device(resourceId=resource_id)
            if el.exists:
                el.click()
                time.sleep(0.3)
                el.set_text(value)
                return f"Typed '{value}' into id '{resource_id}'"
            else:
                return f"Error: Input with id '{resource_id}' not found"

        elif tool_name == "android_tap_bounds":
            bounds = args.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            if m:
                x1, y1, x2, y2 = map(int, m.groups())
                cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                device.click(cx, cy)
                return f"Tapped bounds {bounds} at ({cx}, {cy})"
            else:
                return f"Error: Invalid bounds format '{bounds}'"

        elif tool_name == "android_swipe":
            direction = args.get("direction", "up").lower()
            if direction == "up":
                device.swipe_ext("up", scale=0.6)
            elif direction == "down":
                device.swipe_ext("down", scale=0.6)
            elif direction == "left":
                device.swipe_ext("left", scale=0.6)
            elif direction == "right":
                device.swipe_ext("right", scale=0.6)
            return f"Swiped {direction}"

        elif tool_name == "android_press":
            key = args.get("key", "").lower()
            key_map = {
                "home": "home", "back": "back",
                "enter": "enter", "recent": "recent",
                "volume_up": "volume_up", "volume_down": "volume_down",
            }
            device.press(key_map.get(key, key))
            return f"Pressed '{key}'"

        elif tool_name == "android_screenshot":
            img = device.screenshot()
            import io
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            encoded = base64.b64encode(buf.getvalue()).decode()
            st.session_state.screenshot = encoded
            st.session_state.screenshots.append(
                {"step": st.session_state.agent_state.get("Step", 0), "data": encoded}
            )
            return "Screenshot captured"

        elif tool_name == "android_open_url":
            url = args.get("url", "")
            device.open_url(url)
            time.sleep(2)
            return f"Opened URL: {url}"

        elif tool_name == "android_wait":
            seconds = int(args.get("seconds", 2))
            time.sleep(seconds)
            return f"Waited {seconds}s"

        else:
            return f"Error: Unknown tool '{tool_name}'"

    except Exception as e:
        return f"Error: {e}"


# ── Error classifier ──────────────────────────────────────────────────────────
ANDROID_ERROR_PATTERNS = [
    r"Error:",
    r"not found",
    r"Timeout",
    r"UiObjectNotFoundError",
    r"SessionBrokenError",
]

def classify_android_error(text: str) -> tuple[bool, str]:
    for pat in ANDROID_ERROR_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return True, m.group(0)
    return False, ""


# ── Main ReAct loop ───────────────────────────────────────────────────────────
def run_android_flow(user_prompt: str, model_name: str, call_llm, initial_hint: dict = None):
    """
    The main Android automation loop.
    Observe → Plan → Act → Repeat, same architecture as the web agent.
    """
    if u2 is None:
        st.error("❌ `uiautomator2` is not installed. Run: `pip install uiautomator2`")
        return

    # Check for connected devices
    serials = list_devices()
    if not serials:
        st.error(
            "❌ No Android device found.\n\n"
            "Make sure:\n"
            "1. USB Debugging is enabled on your device\n"
            "2. The device is connected via USB\n"
            "3. You have authorized the computer on the device\n"
            "4. `adb devices` shows your device"
        )
        return

    _log(f"📱 Found device(s): {', '.join(serials)}", "success")

    try:
        device = connect_device(serials[0])
        _log(f"✅ Connected to {serials[0]}", "success")
    except Exception as e:
        st.error(f"❌ Failed to connect: {e}")
        return

    st.session_state.agent_state = {
        "Goal": user_prompt,
        "Device": serials[0],
        "Step": 0,
        "App": "—",
        "Strategy": "Initializing...",
        "Failure": "None",
    }

    history         = []
    max_steps       = 22
    step_count      = 0
    failed_attempts = []
    semantic_hint   = initial_hint
    snapshot_text   = ""

    while step_count < max_steps:
        step_count += 1
        _log(f"─── Step {step_count} ───", "info")

        # ── OBSERVE ───────────────────────────────────────────────────
        _log("📸 Reading device screen…", "step")
        try:
            snapshot_text = android_snapshot(device)
            # Extract current app from snapshot
            for line in snapshot_text.splitlines():
                if line.startswith("Current App:"):
                    app = line.split(":", 1)[1].strip()
                    st.session_state.agent_state["App"] = app
            st.session_state.agent_state["Step"] = step_count
        except Exception as e:
            _log(f"Snapshot error: {e}", "error")

        # ── Loop detection ────────────────────────────────────────────
        last_actions = [h.get("tool") for h in history if "tool" in h][-4:]
        if len(last_actions) >= 4 and len(set(last_actions)) <= 2:
            if not semantic_hint:
                _log("🔄 Loop detected. Triggering semantic recovery…", "info")
                semantic_hint = {
                    "what_i_see": "Repetitive actions detected.",
                    "why_it_failed": "Agent is repeating the same actions.",
                    "new_strategy": "Try a completely different approach — scroll, press back, or look for alternative UI paths.",
                }

        # ── PLAN ──────────────────────────────────────────────────────
        _log("🧠 Planning…", "step")
        plan = generate_android_plan(
            user_prompt, model_name, call_llm,
            snapshot=snapshot_text,
            history=history,
            semantic_hint=semantic_hint,
        )
        semantic_hint = None  # consumed

        if not plan:
            _log("Planning failed. Stopping.", "error")
            break

        _log(f"💭 {plan['thought']}", "info")
        st.session_state.agent_state["Strategy"] = plan["thought"]

        if plan.get("is_finished"):
            _log("✅ Task completed!", "success")
            # Take a final screenshot
            try:
                execute_android_tool(device, "android_screenshot", {})
            except Exception:
                pass
            break

        if not plan["tool_calls"]:
            _log("No tool calls. Retrying…", "info")
            continue

        # ── ACT ───────────────────────────────────────────────────────
        for cmd in plan["tool_calls"]:
            tool_name = cmd["tool"]
            args = cmd.get("arguments", {})

            result_text = execute_android_tool(device, tool_name, args)

            is_err, err_pat = classify_android_error(result_text)

            if is_err:
                _log(f"🔴 Error: `{err_pat}`", "error")
                st.session_state.agent_state["Failure"] = err_pat

                failed_attempts.append(
                    f"Step {step_count} | {tool_name} | "
                    f"error='{err_pat}' | args='{json.dumps(args)[:150]}'"
                )

                # ── SEMANTIC UNDERSTANDING LOOP ───────────────────────
                _log("🔍 Semantic understanding loop activated…", "step")
                try:
                    fresh_snapshot = android_snapshot(device)
                except Exception:
                    fresh_snapshot = snapshot_text

                semantic_hint = android_semantic_understanding(
                    snapshot=fresh_snapshot,
                    goal=user_prompt,
                    failed_attempts=failed_attempts,
                    model_name=model_name,
                    call_llm=call_llm,
                )
                _log(f"   👁 Sees: {str(semantic_hint.get('what_i_see', ''))[:180]}", "info")
                _log(f"   💡 Strategy: {str(semantic_hint.get('new_strategy', ''))[:180]}", "info")
            else:
                _log(f"   ✅ {result_text}", "success")

            # Record history
            history.append({
                "step": step_count,
                "tool": tool_name,
                "args": json.dumps(args)[:120],
                "result": result_text[:300],
            })

        # ── SCREENSHOT after each step ────────────────────────────────
        try:
            execute_android_tool(device, "android_screenshot", {})
        except Exception:
            pass

        # Inter-step delay
        time.sleep(2)

    if step_count >= max_steps:
        _log("⚠️ Max steps reached. Task may be incomplete.", "info")
