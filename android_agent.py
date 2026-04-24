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
    """Return a uiautomator2 device handle, cached in session state."""
    if u2 is None:
        raise ImportError("uiautomator2 is not installed.")
    
    # Use cached connection if available
    cache_key = f"u2_device_{serial or 'default'}"
    if cache_key in st.session_state:
        try:
            d = st.session_state[cache_key]
            d.info # Test if connection is still alive
            return d
        except Exception:
            pass # Connection died, reconnect

    if serial:
        d = u2.connect(serial)
    else:
        d = u2.connect()
    
    # Optimization: Disable healthcheck to prevent ATX app from popping up
    try:
        d.healthcheck = False
        # Optional: set other settings to be less intrusive
        d.settings['wait_timeout'] = 10.0
    except Exception:
        pass

    st.session_state[cache_key] = d
    return d


# ── UI hierarchy snapshot ─────────────────────────────────────────────────────
# ── UI hierarchy snapshot ─────────────────────────────────────────────────────
def android_snapshot(device) -> str:
    """
    Dump the device UI hierarchy and compress it into a text representation
    with INDICES for reliable targeting.
    """
    import xml.etree.ElementTree as ET
    try:
        xml = device.dump_hierarchy()
        if not xml:
            return "[Hierarchy dump is empty]"
        # Clean up XML (sometimes contains invalid chars)
        xml = re.sub(r'[^\x09\x0A\x0D\x20-\x7E\x80-\xFF]', '', xml)
        root = ET.fromstring(xml.encode('utf-8'))
    except Exception as e:
        # Fallback to regex if ET fails
        return f"[Hierarchy dump failed: {e}]"

    all_elements = []
    
    def walk(node):
        attrs = node.attrib
        text = attrs.get("text", "")
        desc = attrs.get("content-desc", "")
        res_id = attrs.get("resource-id", "")
        clickable = attrs.get("clickable", "false")
        enabled = attrs.get("enabled", "true")
        bounds = attrs.get("bounds", "")
        cls = attrs.get("class", "")

        # Skip non-interactive/empty nodes unless they are containers with desc
        is_valuable = text or desc or (res_id and clickable == "true")
        
        if enabled == "true" and is_valuable:
            short_cls = cls.rsplit(".", 1)[-1] if cls else "View"
            label = text or desc or res_id.rsplit("/", 1)[-1]
            
            all_elements.append({
                "class": short_cls,
                "label": label,
                "clickable": clickable == "true",
                "bounds": bounds,
                "res_id": res_id
            })
            
        for child in node:
            walk(child)

    walk(root)
    
    # Store elements in session state for tool lookup
    st.session_state.last_snapshot_elements = all_elements

    lines = []
    for i, el in enumerate(all_elements):
        extras = []
        if el["clickable"]: extras.append("clickable")
        if el["res_id"]: extras.append(f"id={el['res_id'].rsplit('/', 1)[-1]}")
        
        line = f"  ({i}) [{el['class']}] {el['label']}"
        if extras:
            line += f"  ({', '.join(extras)})"
        lines.append(line)

    # Cap and format
    lines = lines[:120] # More elements for better context

    try:
        app_info = device.app_current()
        package = app_info.get("package", "unknown")
        activity = app_info.get("activity", "unknown")
        info = device.info
        header = (
            f"Device: {info.get('productName', 'unknown')}\n"
            f"Current App: {package}\n"
            f"Current Activity: {activity}\n"
            f"Screen: {info.get('displayWidth', '?')}x{info.get('displayHeight', '?')}\n"
        )
    except Exception:
        header = "Device: connected\n"

    return header + "UI Elements (use index for tap/type):\n" + "\n".join(lines)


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
        '   - "tool_calls": array with EXACTLY 1 tool object\n'
        '   - "is_finished": boolean\n'
        "3. ONE ACTION PER STEP: You MUST only return one tool call. After each action, the system will provide a NEW snapshot. Do NOT assume the state will change as expected.\n"
        "4. PREFER INDEX: Use 'index' argument for android_tap and android_type for 100% accuracy.\n"
        "5. SEARCH SUBMIT: For search fields, use android_type with press_enter=true.\n"
        "6. LAUNCH GUARD: If 'Current App' in snapshot matches your target, do NOT use android_launch_app.\n\n"

        "TOOLS:\n"
        "   - android_launch_app(package: str)\n"
        "   - android_tap(index: int, text: str)     — tap by index (preferred) or text\n"
        "   - android_tap_id(resource_id: str)\n"
        "   - android_type(index: int, text: str, value: str, press_enter: bool) — type into field. Set press_enter=true for search.\n"
        "   - android_swipe(direction: str)\n"
        "   - android_press(key: str)\n"
        "   - android_wait(seconds: int)\n\n"

        "INSTAGRAM SEARCH STRATEGY (CRITICAL):\n"
        "1. Tap Search (magnifying glass, index or desc='Search').\n"
        "2. Tap the search input (often says 'Search' or 'Search with Meta AI').\n"
        "3. Use android_type with value and press_enter=true.\n"
        "4. LOOK for 'Accounts' tab if you are searching for a person.\n"
        "5. Tap the FIRST result carefully by index.\n\n"

        "LOOP PREVENTION:\n"
        "If you find yourself on the same screen after an action, CHANGE strategy (swipe, try a different element, or use back).\n\n"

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


# ── Script line generator (for export) ────────────────────────────────────────
def _to_script_line(tool_name: str, args: dict) -> str:
    """Convert an Android tool call into a replayable script line."""
    if tool_name == "android_launch_app":
        return f'android_launch_app("{args.get("package", "")}")'
    elif tool_name == "android_tap":
        idx = args.get("index")
        txt = args.get("text", "")
        return f'android_tap(index={idx}, text="{txt}")'
    elif tool_name == "android_type":
        idx = args.get("index")
        txt = args.get("text", "")
        val = args.get("value", "")
        ent = args.get("press_enter", False)
        return f'android_type(index={idx}, text="{txt}", value="{val}", press_enter={ent})'
    elif tool_name == "android_tap_id":
        return f'android_tap_id("{args.get("resource_id", "")}")'
    elif tool_name == "android_tap_bounds":
        return f'android_tap_bounds("{args.get("bounds", "")}")'
    elif tool_name == "android_type":
        return f'android_type("{args.get("text", "")}", "{args.get("value", "")}")'
    elif tool_name == "android_type_id":
        return f'android_type_id("{args.get("resource_id", "")}", "{args.get("value", "")}")'
    elif tool_name == "android_swipe":
        return f'android_swipe("{args.get("direction", "up")}")'
    elif tool_name == "android_press":
        return f'android_press("{args.get("key", "")}")'
    elif tool_name == "android_open_url":
        return f'android_open_url("{args.get("url", "")}")'
    elif tool_name == "android_wait":
        return f'android_wait({args.get("seconds", 2)})'
    elif tool_name == "android_screenshot":
        return 'android_screenshot()'
    return f'# unknown: {tool_name}({json.dumps(args)})'


# ── Tool executor ─────────────────────────────────────────────────────────────
def execute_android_tool(device, tool_name: str, args: dict) -> str:
    """Dispatch a tool call to the device and return a text result."""
    _log(f"⚙️ `{tool_name}` → {json.dumps(args)[:200]}", "step")

    try:
        if tool_name == "android_launch_app":
            package = args.get("package", "")
            # CODE-LEVEL APP LAUNCH GUARD
            try:
                current_pkg = device.info.get("currentPackageName", "")
                if current_pkg == package:
                    _log(f"⏭️ App '{package}' already open — skipping launch", "info")
                    return f"Skipped: {package} already open"
            except Exception:
                pass
            device.app_start(package)
            time.sleep(4)  # Wait longer for app to fully load
            result = f"Launched {package}"

        elif tool_name == "android_tap":
            index = args.get("index")
            text = args.get("text", "")
            
            # Try index-based tap first (most reliable)
            if index is not None and 0 <= int(index) < len(st.session_state.get("last_snapshot_elements", [])):
                el_data = st.session_state.last_snapshot_elements[int(index)]
                bounds = el_data["bounds"]
                m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    device.click((x1 + x2) // 2, (y1 + y2) // 2)
                    return f"Tapped index {index} ('{el_data['label']}')"

            # Fallback to text
            el = device(text=text)
            if not el.exists: el = device(description=text)
            if not el.exists: el = device(textContains=text)
            if el.exists:
                el.click()
                result = f"Tapped '{text}'"
            else:
                return f"Error: Element '{text or index}' not found"

        elif tool_name == "android_type":
            index = args.get("index")
            text = args.get("text", "")
            value = args.get("value", "")
            press_enter = args.get("press_enter", False)

            target = None
            if index is not None and 0 <= int(index) < len(st.session_state.get("last_snapshot_elements", [])):
                el_data = st.session_state.last_snapshot_elements[int(index)]
                m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", el_data["bounds"])
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    device.click((x1 + x2) // 2, (y1 + y2) // 2)
                    time.sleep(0.5)
                    target = device(focused=True)
            
            if not target or not target.exists:
                target = device(text=text)
                if not target.exists: target = device(description=text)
                if target.exists: target.click()

            # Set text
            device.send_keys(value) # More reliable than set_text in some apps
            result = f"Typed '{value}'"
            if press_enter:
                time.sleep(0.5)
                device.press("enter")
                result += " and pressed enter"

        elif tool_name == "android_type_id":
            resource_id = args.get("resource_id", "")
            value = args.get("value", "")
            el = device(resourceId=resource_id)
            if el.exists:
                el.click()
                time.sleep(0.3)
                el.set_text(value)
                result = f"Typed '{value}' into id '{resource_id}'"
            else:
                return f"Error: Input with id '{resource_id}' not found"

        elif tool_name == "android_tap_bounds":
            bounds = args.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            if m:
                x1, y1, x2, y2 = map(int, m.groups())
                cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                device.click(cx, cy)
                result = f"Tapped bounds {bounds} at ({cx}, {cy})"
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
            result = f"Swiped {direction}"

        elif tool_name == "android_press":
            key = args.get("key", "").lower()
            key_map = {
                "home": "home", "back": "back",
                "enter": "enter", "recent": "recent",
                "volume_up": "volume_up", "volume_down": "volume_down",
            }
            device.press(key_map.get(key, key))
            result = f"Pressed '{key}'"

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
            return "Screenshot captured"  # Don't record screenshots in script

        elif tool_name == "android_open_url":
            url = args.get("url", "")
            device.open_url(url)
            time.sleep(2)
            result = f"Opened URL: {url}"

        elif tool_name == "android_wait":
            seconds = int(args.get("seconds", 2))
            time.sleep(seconds)
            result = f"Waited {seconds}s"

        else:
            return f"Error: Unknown tool '{tool_name}'"

        # ── Record to script buffer for export (deduplicated) ─────────
        script_line = _to_script_line(tool_name, args)
        # Only record if not a duplicate of the last recorded line
        if (not st.session_state.script_buffer
                or st.session_state.script_buffer[-1] != script_line):
            st.session_state.script_buffer.append(script_line)

        return result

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
        
        # Immediate dismiss of ATX if it's there
        try:
            if "com.github.uiautomator" in device.info.get("currentPackageName", ""):
                device.press("back")
        except Exception:
            pass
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

        # ── OBSERVE (always take fresh snapshot before planning) ──────
        _log("📸 Reading device screen…", "step")
        try:
            snapshot_text = android_snapshot(device)
            current_app = ""
            for line in snapshot_text.splitlines():
                if line.startswith("Current App:"):
                    current_app = line.split(":", 1)[1].strip()
                    st.session_state.agent_state["App"] = current_app
            
            # AUTO-DISMISS ATX: If uiautomator2's service app pops up, dismiss it
            if "com.github.uiautomator" in current_app:
                _log("⚠️ ATX app detected in foreground. Dismissing…", "info")
                device.press("back")
                time.sleep(1.5)
                snapshot_text = android_snapshot(device) # Refresh
                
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

        # ── PLAN (always replan with fresh snapshot) ──────────────────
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

        # ── ACT (Execute EXACTLY ONE action and then replan) ───────────
        if plan["tool_calls"]:
            cmd = plan["tool_calls"][0]
            tool_name = cmd["tool"]
            args = cmd.get("arguments", {})

            result_text = execute_android_tool(device, tool_name, args)

            # Extra settle time for significant changes
            if tool_name in ("android_launch_app", "android_open_url", "android_type"):
                time.sleep(2)

            is_err, err_pat = classify_android_error(result_text)

            if is_err:
                _log(f"🔴 Error: `{err_pat}`", "error")
                st.session_state.agent_state["Failure"] = err_pat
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
                break  # Stop executing remaining tool_calls, replan next loop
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
        time.sleep(1.5)

    if step_count >= max_steps:
        _log("⚠️ Max steps reached. Task may be incomplete.", "info")
