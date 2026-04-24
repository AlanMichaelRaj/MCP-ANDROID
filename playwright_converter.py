import re

class ScriptConverter:
    """
    Converts Playwright TypeScript/JavaScript code snippets AND
    Android uiautomator2 action scripts into other formats.
    """

    def __init__(self):
        # Mapping common JS/TS patterns to Python/Robot
        pass

    def convert(self, source_code: str, target_lang: str) -> str:
        source_code = self._clean_source(source_code)

        # Detect if this is an Android script
        is_android = self._is_android_script(source_code)

        if target_lang.lower() == "python":
            return self._android_to_python(source_code) if is_android else self._to_python(source_code)
        elif target_lang.lower() == "robot":
            return self._android_to_robot(source_code) if is_android else self._to_robot(source_code)
        elif target_lang.lower() in ["typescript", "javascript"]:
            return self._android_to_js(source_code, ts=(target_lang.lower() == "typescript")) if is_android else source_code
        else:
            return f"// Unsupported language: {target_lang}\n" + source_code

    def _is_android_script(self, code: str) -> bool:
        """Detect if the script contains Android tool calls."""
        return bool(re.search(r'android_(launch_app|tap|tap_id|tap_bounds|type|type_id|swipe|press|screenshot|open_url|wait)\s*\(', code))

    def _clean_source(self, code: str) -> str:
        """Strip async wrapper if present."""
        code = code.strip()
        # Remove async (page) => { ... } wrapper
        match = re.search(r'async\s*\(\s*page\s*(?::\s*\w+)?\s*\)\s*=>\s*\{([\s\S]*)\}', code)
        if match:
            return match.group(1).strip()
        return code

    # ══════════════════════════════════════════════════════════════════════════
    # ── ANDROID → Python (uiautomator2) ──────────────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    def _android_to_python(self, code: str) -> str:
        lines = code.splitlines()
        py = [
            "import uiautomator2 as u2",
            "import time",
            "",
            "# Connect to the first available device",
            "device = u2.connect()",
            "",
        ]
        step = 0
        for line in lines:
            line = line.strip()
            if not line or line.startswith("//") or line.startswith("#"):
                if line.startswith("//"):
                    py.append(f"# {line[2:].strip()}")
                elif line:
                    py.append(line)
                continue

            step += 1
            py.append(f"# Step {step}")

            m = re.match(r'android_launch_app\("(.+?)"\)', line)
            if m:
                py.append(f'device.app_start("{m.group(1)}")')
                py.append("time.sleep(2)")
                continue

            m = re.match(r'android_tap\(index=(.+?),\s*text="(.+?)"\)', line)
            if m:
                idx, txt = m.group(1), m.group(2)
                py.append(f'# Tapping "{txt}" (index {idx})')
                # In exported script, we prefer text for readability but can use index logic if needed
                py.append(f'el = device(text="{txt}")')
                py.append(f'if not el.exists: el = device(description="{txt}")')
                py.append(f'if not el.exists: el = device(textContains="{txt}")')
                py.append("el.click()")
                py.append("time.sleep(1)")
                continue

            m = re.match(r'android_type\(index=(.+?),\s*text="(.+?)",\s*value="(.+?)",\s*press_enter=(.+?)\)', line)
            if m:
                idx, field, val, enter = m.group(1), m.group(2), m.group(3), m.group(4)
                py.append(f'# Typing "{val}" into "{field}"')
                py.append(f'el = device(text="{field}")')
                py.append(f'if not el.exists: el = device(description="{field}")')
                py.append("el.click()")
                py.append("time.sleep(0.3)")
                py.append(f'el.set_text("{val}")')
                if enter.lower() == "true":
                    py.append('device.press("enter")')
                py.append("time.sleep(1)")
                continue

            m = re.match(r'android_type_id\("(.+?)",\s*"(.+?)"\)', line)
            if m:
                rid, val = m.group(1), m.group(2)
                py.append(f'el = device(resourceId="{rid}")')
                py.append("el.click()")
                py.append("time.sleep(0.3)")
                py.append(f'el.set_text("{val}")')
                py.append("time.sleep(1)")
                continue

            m = re.match(r'android_swipe\("(.+?)"\)', line)
            if m:
                py.append(f'device.swipe_ext("{m.group(1)}", scale=0.6)')
                py.append("time.sleep(1)")
                continue

            m = re.match(r'android_press\("(.+?)"\)', line)
            if m:
                py.append(f'device.press("{m.group(1)}")')
                py.append("time.sleep(0.5)")
                continue

            m = re.match(r'android_open_url\("(.+?)"\)', line)
            if m:
                py.append(f'device.open_url("{m.group(1)}")')
                py.append("time.sleep(2)")
                continue

            m = re.match(r'android_wait\((\d+)\)', line)
            if m:
                py.append(f"time.sleep({m.group(1)})")
                continue

            m = re.match(r'android_screenshot\(\)', line)
            if m:
                py.append("img = device.screenshot()")
                py.append(f'img.save("screenshot_step{step}.png")')
                continue

            py.append(f"# TODO: {line}")

        py.append("")
        py.append("print('✅ Automation complete!')")
        return "\n".join(py)

    # ══════════════════════════════════════════════════════════════════════════
    # ── ANDROID → JavaScript / TypeScript (Appium/WebDriverIO style) ─────────
    # ══════════════════════════════════════════════════════════════════════════
    def _android_to_js(self, code: str, ts: bool = False) -> str:
        lines = code.splitlines()
        lang = "TypeScript" if ts else "JavaScript"
        js = [
            f"// Android Automation Script ({lang})",
            "// Requires: appium, webdriverio",
            "",
            "const {{ remote }} = require('webdriverio');",
            "",
            "async function main() {",
            "  const driver = await remote({",
            "    capabilities: {",
            "      platformName: 'Android',",
            "      automationName: 'UiAutomator2',",
            "    },",
            "  });",
            "",
        ]
        indent = "  "
        step = 0
        for line in lines:
            line = line.strip()
            if not line or line.startswith("//") or line.startswith("#"):
                if line.startswith("#"):
                    js.append(f"{indent}// {line[1:].strip()}")
                elif line:
                    js.append(f"{indent}{line}")
                continue

            step += 1
            js.append(f"{indent}// Step {step}")

            m = re.match(r'android_launch_app\("(.+?)"\)', line)
            if m:
                js.append(f'{indent}await driver.activateApp("{m.group(1)}");')
                js.append(f"{indent}await driver.pause(2000);")
                continue

            m = re.match(r'android_tap\("(.+?)"\)', line)
            if m:
                t = m.group(1)
                js.append(f'{indent}const el{step} = await driver.$(\'//*[@text="{t}" or @content-desc="{t}"]\');')
                js.append(f"{indent}await el{step}.click();")
                js.append(f"{indent}await driver.pause(1000);")
                continue

            m = re.match(r'android_tap_id\("(.+?)"\)', line)
            if m:
                js.append(f'{indent}const el{step} = await driver.$(`id:{m.group(1)}`);')
                js.append(f"{indent}await el{step}.click();")
                js.append(f"{indent}await driver.pause(1000);")
                continue

            m = re.match(r'android_type\("(.+?)",\s*"(.+?)"\)', line)
            if m:
                field, val = m.group(1), m.group(2)
                js.append(f'{indent}const input{step} = await driver.$(\'//*[@text="{field}"]\');')
                js.append(f"{indent}await input{step}.click();")
                js.append(f'{indent}await input{step}.setValue("{val}");')
                js.append(f"{indent}await driver.pause(1000);")
                continue

            m = re.match(r'android_type_id\("(.+?)",\s*"(.+?)"\)', line)
            if m:
                rid, val = m.group(1), m.group(2)
                js.append(f'{indent}const input{step} = await driver.$(`id:{rid}`);')
                js.append(f"{indent}await input{step}.click();")
                js.append(f'{indent}await input{step}.setValue("{val}");')
                js.append(f"{indent}await driver.pause(1000);")
                continue

            m = re.match(r'android_swipe\("(.+?)"\)', line)
            if m:
                direction = m.group(1)
                js.append(f'{indent}// Swipe {direction}')
                js.append(f'{indent}await driver.touchPerform([{{ action: "press", options: {{ x: 500, y: 1500 }} }}, {{ action: "wait", options: {{ ms: 500 }} }}, {{ action: "moveTo", options: {{ x: 500, y: 500 }} }}, {{ action: "release" }}]);')
                continue

            m = re.match(r'android_press\("(.+?)"\)', line)
            if m:
                key_map = {"back": 4, "home": 3, "enter": 66, "recent": 187}
                key = m.group(1)
                keycode = key_map.get(key, 0)
                js.append(f"{indent}await driver.pressKeyCode({keycode}); // {key}")
                continue

            m = re.match(r'android_open_url\("(.+?)"\)', line)
            if m:
                js.append(f'{indent}await driver.url("{m.group(1)}");')
                js.append(f"{indent}await driver.pause(2000);")
                continue

            m = re.match(r'android_wait\((\d+)\)', line)
            if m:
                js.append(f"{indent}await driver.pause({int(m.group(1)) * 1000});")
                continue

            m = re.match(r'android_screenshot\(\)', line)
            if m:
                js.append(f"{indent}await driver.saveScreenshot(`screenshot_step{step}.png`);")
                continue

            js.append(f"{indent}// TODO: {line}")

        js.extend([
            "",
            "  await driver.deleteSession();",
            "  console.log('✅ Automation complete!');",
            "}",
            "",
            "main().catch(console.error);",
        ])
        return "\n".join(js)

    # ══════════════════════════════════════════════════════════════════════════
    # ── ANDROID → Robot Framework (AppiumLibrary) ────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    def _android_to_robot(self, code: str) -> str:
        lines = code.splitlines()
        rf = [
            "*** Settings ***",
            "Library    AppiumLibrary",
            "",
            "*** Test Cases ***",
            "Android Automation Task",
            "    Open Application    http://localhost:4723/wd/hub",
            "    ...    platformName=Android    automationName=UiAutomator2",
        ]
        indent = "    "
        step = 0
        for line in lines:
            line = line.strip()
            if not line or line.startswith("//") or line.startswith("#"):
                continue

            step += 1

            m = re.match(r'android_launch_app\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Activate Application    {m.group(1)}")
                rf.append(f"{indent}Sleep    2s")
                continue

            m = re.match(r'android_tap\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Click Text    {m.group(1)}")
                rf.append(f"{indent}Sleep    1s")
                continue

            m = re.match(r'android_tap_id\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Click Element    id={m.group(1)}")
                rf.append(f"{indent}Sleep    1s")
                continue

            m = re.match(r'android_type\("(.+?)",\s*"(.+?)"\)', line)
            if m:
                field, val = m.group(1), m.group(2)
                rf.append(f"{indent}Click Text    {field}")
                rf.append(f"{indent}Input Text    xpath=//*[@text='{field}']    {val}")
                rf.append(f"{indent}Sleep    1s")
                continue

            m = re.match(r'android_type_id\("(.+?)",\s*"(.+?)"\)', line)
            if m:
                rid, val = m.group(1), m.group(2)
                rf.append(f"{indent}Input Text    id={rid}    {val}")
                rf.append(f"{indent}Sleep    1s")
                continue

            m = re.match(r'android_swipe\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Swipe    500    1500    500    500    # {m.group(1)}")
                continue

            m = re.match(r'android_press\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Press Keycode    # {m.group(1)}")
                continue

            m = re.match(r'android_open_url\("(.+?)"\)', line)
            if m:
                rf.append(f"{indent}Go To Url    {m.group(1)}")
                rf.append(f"{indent}Sleep    2s")
                continue

            m = re.match(r'android_wait\((\d+)\)', line)
            if m:
                rf.append(f"{indent}Sleep    {m.group(1)}s")
                continue

            m = re.match(r'android_screenshot\(\)', line)
            if m:
                rf.append(f"{indent}Capture Page Screenshot    step{step}.png")
                continue

            rf.append(f"{indent}# TODO: {line}")

        rf.append(f"{indent}[Teardown]    Close Application")
        return "\n".join(rf)

    # ══════════════════════════════════════════════════════════════════════════
    # ── WEB: Playwright → Python ─────────────────────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    def _to_python(self, code: str) -> str:
        """Convert JS/TS Playwright to Python Playwright."""
        lines = code.splitlines()
        py_lines = [
            "from playwright.sync_api import sync_playwright",
            "",
            "def run(playwright):",
            "    browser = playwright.chromium.launch(headless=False)",
            "    context = browser.new_context()",
            "    page = context.new_page()",
        ]
        
        indent = "    "
        for line in lines:
            line = line.strip()
            if not line or line.startswith("//"):
                py_lines.append(f"{indent}{line}")
                continue

            # Remove 'await'
            line = line.replace("await ", "")
            # Convert camelCase to snake_case for methods
            # This is a bit simplified; a full AST parser would be better
            line = re.sub(r'\.([a-z0-9]+)([A-Z])', r'.\1_\2', line).lower()
            # Common renames
            line = line.replace(".get_by_role", ".get_by_role")
            line = line.replace(".get_by_text", ".get_by_text")
            line = line.replace(".get_by_label", ".get_by_label")
            line = line.replace(".get_by_placeholder", ".get_by_placeholder")
            line = line.replace(".wait_for", ".wait_for")
            
            # Handle semicolon removal
            line = line.rstrip(";")
            
            py_lines.append(f"{indent}{line}")

        py_lines.extend([
            "",
            "    # ---------------------",
            "    context.close()",
            "    browser.close()",
            "",
            "with sync_playwright() as playwright:",
            "    run(playwright)"
        ])
        
        return "\n".join(py_lines)

    # ══════════════════════════════════════════════════════════════════════════
    # ── WEB: Playwright → Robot Framework ────────────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    def _to_robot(self, code: str) -> str:
        """Convert JS/TS Playwright to Robot Framework (Browser Library)."""
        lines = code.splitlines()
        rf_lines = [
            "*** Settings ***",
            "Library    Browser",
            "",
            "*** Test Cases ***",
            "Automated Task",
            "    New Browser    chromium    headless=False",
            "    New Page    about:blank"
        ]
        
        indent = "    "
        for line in lines:
            line = line.strip()
            if not line or line.startswith("//"):
                continue

            # Basic keyword mapping
            if "page.goto" in line:
                url = re.search(r"goto\(['\"]([^'\"]+)['\"]\)", line)
                if url: rf_lines.append(f"{indent}New Page    {url.group(1)}")
            
            elif ".click()" in line:
                # Try to extract selector
                selector = re.search(r"page\.(.+?)\.click", line)
                if selector: rf_lines.append(f"{indent}Click    {selector.group(1)}")
            
            elif ".fill(" in line:
                match = re.search(r"fill\((['\"].+?['\"])\s*,\s*(['\"].+?['\"])\)", line)
                if match:
                    rf_lines.append(f"{indent}Fill Text    {match.group(1)}    {match.group(2)}")
            
            elif "waitForTimeout" in line:
                ms = re.search(r"waitForTimeout\((\d+)\)", line)
                if ms: rf_lines.append(f"{indent}Sleep    {int(ms.group(1))/1000}s")
            
            else:
                rf_lines.append(f"{indent}# TODO: Manual conversion for: {line}")

        return "\n".join(rf_lines)
