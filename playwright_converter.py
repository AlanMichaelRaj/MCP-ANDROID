import re

class ScriptConverter:
    """
    Converts Playwright TypeScript/JavaScript code snippets into other formats.
    """

    def __init__(self):
        # Mapping common JS/TS patterns to Python/Robot
        pass

    def convert(self, source_code: str, target_lang: str) -> str:
        source_code = self._clean_source(source_code)
        
        if target_lang.lower() == "python":
            return self._to_python(source_code)
        elif target_lang.lower() == "robot":
            return self._to_robot(source_code)
        elif target_lang.lower() in ["typescript", "javascript"]:
            return source_code  # Source is already JS/TS
        else:
            return f"// Unsupported language: {target_lang}\n" + source_code

    def _clean_source(self, code: str) -> str:
        """Strip async wrapper if present."""
        code = code.strip()
        # Remove async (page) => { ... } wrapper
        match = re.search(r'async\s*\(\s*page\s*(?::\s*\w+)?\s*\)\s*=>\s*\{([\s\S]*)\}', code)
        if match:
            return match.group(1).strip()
        return code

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
