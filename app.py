import streamlit as st
import asyncio
import base64
from io import BytesIO
import os
import json
import re
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from dotenv import load_dotenv
from android_agent import run_android_flow
from playwright_converter import ScriptConverter

# Initialize converter
converter = ScriptConverter()

load_dotenv()

st.set_page_config(page_title="MCP Smart Automator", layout="wide")
st.title("🤖 MCP Smart Automator")
st.markdown("Transform your natural language commands into browser **or Android device** actions.")

# ── Mode selector ─────────────────────────────────────────────────────────────
automation_mode = st.radio(
    "Choose automation target",
    ["🌐 For Web", "📱 For Android Device"],
    horizontal=True,
)

# ── Sidebar ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("Configuration")

    provider = st.radio("LLM Provider", ["Groq (Free, Fast)", "Gemini"], index=1)

    if provider == "Groq (Free, Fast)":
        api_key = os.getenv("GROQ_API_KEY")
        if not api_key:
            st.error("❌ `GROQ_API_KEY` not found in `.env`.")
            st.stop()
        st.success("✅ Groq API Key loaded.")
        GROQ_MODELS = [
            "llama-3.3-70b-versatile",
            "llama-3.3-70b-specdec",
            "llama-3.1-70b-versatile",
            "mixtral-8x7b-32768",
            "meta-llama/llama-4-scout-17b-16e-instruct",
        ]
        st.session_state.setdefault("groq_models", GROQ_MODELS)
        model_name = st.selectbox("Select Model", options=st.session_state.groq_models, index=0)
    else:
        api_key = os.getenv("GOOGLE_API_KEY")
        if not api_key:
            st.error("❌ `GOOGLE_API_KEY` not found in `.env`.")
            st.stop()
        st.success("✅ Gemini API Key loaded.")
        GEMINI_MODELS = [
            "gemini-2.0-flash",
            "gemini-2.5-flash",
            "gemini-2.5-flash-preview-04-17",
            "gemini-1.5-flash",
            "gemini-1.5-pro",
        ]
        st.session_state.setdefault("gemini_models", GEMINI_MODELS)
        model_name = st.selectbox("Select Model", options=st.session_state.gemini_models, index=0)
        
        if st.button("🔄 Update Model List"):
            try:
                from google import genai
                client = genai.Client(api_key=api_key)
                fetched_models = []
                for m in client.models.list():
                    name = m.name.replace("models/", "")
                    fetched_models.append(name)
                
                if fetched_models:
                    st.session_state.gemini_models = fetched_models
                    st.rerun()
                else:
                    st.error("No compatible models found.")
            except Exception as e:
                st.error(f"Error fetching models: {e}")

    st.divider()
    st.subheader("🛠️ Export Settings")
    export_lang = st.selectbox(
        "Convert & Export Script As:",
        ["JavaScript", "TypeScript", "Python", "Robot"],
        index=2 # Default to Python
    )
    st.session_state.export_lang = export_lang

    st.divider()
    st.markdown("### How it works")
    st.info(
        "1. Enter an instruction.\n"
        "2. App reads the page semantically.\n"
        "3. AI generates resilient Playwright code.\n"
        "4. If locator breaks → semantic understanding loop.\n"
        "5. AI reasons about what's ACTUALLY on page and tries a new strategy."
    )

# ── Session state ─────────────────────────────────────────────────────────────
for key, default in [
    ("logs", []), ("screenshot", None), ("screenshots", []), ("agent_state", {}),
    ("script_buffer", []), ("feedback_data", {}), ("export_lang", "Python"),
    # Plan approval flow
    ("execution_plan", None),        # list of dicts {step, title, detail}
    ("plan_approved", None),         # True / False / None (pending)
    ("plan_denial_count", 0),        # how many times user denied
    ("pending_prompt", ""),          # the prompt waiting for approval
    # Real-time execution
    ("rt_steps", []),                # [{id, title, status, detail}]
    ("is_running", False),
]:
    st.session_state.setdefault(key, default)


def log(message, level="info"):
    import uuid
    log_id = str(uuid.uuid4())
    st.session_state.logs.append({
        "id": log_id,
        "message": message, 
        "type": level,
        "feedback": None
    })
    return log_id


# ── LLM call (provider-agnostic with retry) ───────────────────────────────────
def call_llm(system_prompt: str, user_msg: str, model_name: str, json_mode=True) -> str:
    import time
    for attempt in range(3):
        try:
            if provider == "Groq (Free, Fast)":
                from groq import Groq
                client = Groq(api_key=api_key)
                kwargs = dict(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user",   "content": user_msg},
                    ],
                    temperature=0,
                    max_tokens=2048,
                )
                if json_mode:
                    kwargs["response_format"] = {"type": "json_object"}
                completion = client.chat.completions.create(**kwargs)
                return completion.choices[0].message.content.strip()
            else:
                from google import genai
                from google.genai import types
                client = genai.Client(api_key=api_key)
                config_kwargs = {"temperature": 0, "max_output_tokens": 2048}
                if json_mode and "gemini" in model_name.lower():
                    config_kwargs["response_mime_type"] = "application/json"
                
                response = client.models.generate_content(
                    model=model_name,
                    contents=f"{system_prompt}\n\n{user_msg}",
                    config=types.GenerateContentConfig(**config_kwargs)
                )
                return response.text.strip()
        except Exception as e:
            err = str(e)
            if any(x in err for x in ["429", "RESOURCE_EXHAUSTED", "rateLimitExceeded", "quota", "Too Many Requests"]) and attempt < 2:
                log(f"⚠️ Rate limit hit. Retrying in 5s…", "info")
                time.sleep(5)
                continue
            raise e
    return ""


# ── Snapshot compressor ────────────────────────────────────────────────────────
def compress_snapshot(text: str) -> str:
    """Keep only lines relevant to interaction from the accessibility tree."""
    if not text:
        return ""
    lines = text.splitlines()
    important = []
    for line in lines:
        lower = line.lower()
        if any(x in lower for x in [
            "page url:", "page title:", "textbox", "textarea", "searchbox",
            "button", "link", "heading", "dialog", "combobox", "listitem",
            "menuitem", "tab ", "ref=", "input",
        ]):
            important.append(line.strip())
    return "\n".join(important)[:3000]


# ── Semantic DOM mapper ────────────────────────────────────────────────────────
def build_semantic_map(snapshot: str) -> dict:
    """
    Parse an accessibility tree snapshot into a clean, structured dict.
    This gives the LLM reliable element data instead of noisy raw text,
    eliminating hallucination about elements that do not exist.
    """
    elements: dict = {"buttons": [], "links": [], "inputs": [], "headings": []}
    for line in snapshot.splitlines():
        lower = line.lower().strip()
        if not lower:
            continue
        if "button" in lower:
            elements["buttons"].append(line.strip())
        elif any(x in lower for x in ["link ", "link[", "  link"]):
            elements["links"].append(line.strip())
        elif any(x in lower for x in ["textbox", "textarea", "searchbox", "input", "combobox"]):
            elements["inputs"].append(line.strip())
        elif "heading" in lower:
            elements["headings"].append(line.strip())
    # Deduplicate and cap each list
    for k in elements:
        seen = set()
        deduped = []
        for item in elements[k]:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        elements[k] = deduped[:15]  # cap at 15 items per role
    return elements


# ── Fuzzy locator matcher ──────────────────────────────────────────────────────
def find_best_match(target: str, elements: dict) -> tuple[str | None, str | None]:
    """
    Given a target element name and the semantic map, fuzzy-match against
    all element labels using difflib. Returns (matched_text, role).
    """
    from difflib import get_close_matches
    role_order = [("links", "link"), ("buttons", "button"), ("inputs", "textbox")]
    for role_key, role_name in role_order:
        candidates = elements.get(role_key, [])
        # Strip brackets/roles to get clean text for matching
        labels = [re.sub(r"\[.*?\]", "", c).strip() for c in candidates]
        matches = get_close_matches(target, labels, n=1, cutoff=0.55)
        if matches:
            return matches[0], role_name
    return None, None


# ── Locator generator (ranked) ────────────────────────────────────────────────
def strip_typescript(code: str) -> str:
    """
    Simulated transpiler: Removes TypeScript-specific syntax (type annotations)
    so the code can run in a standard JavaScript environment (eval).
    Specifically targets Playwright patterns like (page: Page).
    """
    # Remove imports
    code = re.sub(r'import\s+.*from\s+[\'"].*[\'"];?', '', code)
    # Remove type annotations like : Page, : string, : any
    code = re.sub(r':\s*[A-Z][a-zA-Z0-9]*', '', code)
    # Remove 'as any' or other casts
    code = re.sub(r'\s+as\s+[a-zA-Z0-9]+', '', code)
    # Remove interface/type definitions (basic)
    code = re.sub(r'interface\s+\w+\s*\{[^}]*\}', '', code, flags=re.MULTILINE)
    return code

def make_locator_code(element_text: str, role: str | None) -> str:
    """
    Given a matched element text and its role, generate a ranked
    Playwright locator code snippet wrapped in an async function.
    NOW GENERATES TYPESCRIPT BY DEFAULT.
    """
    safe_text = element_text.replace("'", "\\'")
    if role in ("link", "button", "textbox", "checkbox", "textarea"):
        if role == "textarea" or "textarea" in element_text.lower():
            return (
                f"async (page: Page) => {{\n"
                f"  const box = page.locator('textarea[name=\"{safe_text}\"]').or(page.getByRole('textbox', {{ name: '{safe_text}' }})).first();\n"
                f"  await box.waitFor({{ state: 'visible' }});\n"
                f"  await box.fill('...'); \n"
                f"  await page.keyboard.press('Enter');\n"
                f"}}"
            )
        return (
            f"async (page: Page) => {{\n"
            f"  try {{\n"
            f"    await page.getByRole('{role}', {{ name: /{re.escape(safe_text)}/i }}).first().click();\n"
            f"  }} catch (e) {{\n"
            f"    await page.getByText('{safe_text}', {{ exact: false }}).first().click();\n"
            f"  }}\n"
            f"}}"
        )
    return f"async (page: Page) => {{ await page.getByText('{safe_text}', {{ exact: false }}).first().click(); }}"

def semantic_page_understanding(
    snapshot: str,
    goal: str,
    failed_attempts: list,
    model_name: str,
) -> dict:
    """
    Architecture right-side branch:
    When a locator fails, instead of retrying blindly, this function asks the LLM
    to DEEPLY UNDERSTAND the page and propose an entirely different strategy.

    Strategies it considers:
    - Search/filter to find the target
    - Direct URL navigation
    - Using menus, dropdowns, or breadcrumbs
    - Scrolling to reveal hidden content
    - Keyboard navigation (Tab, Enter, arrow keys)
    - Shadow DOM / iframe traversal
    - Looking for related text nearby the element
    - Using the page's own search feature
    """
    failed_str = "\n".join(f"- {a}" for a in failed_attempts[-5:]) if failed_attempts else "None"
    compressed = compress_snapshot(snapshot)

    system = (
        "You are a senior Playwright automation engineer and DOM expert.\n"
        "Your speciality is SEMANTIC PAGE UNDERSTANDING — you read a page's\n"
        "accessibility tree and figure out creative alternative TypeScript strategies\n"
        "when normal locators fail.\n\n"

        "You receive:\n"
        "1. The user's GOAL\n"
        "2. The LIVE accessibility tree snapshot\n"
        "3. A list of FAILED attempts so far\n\n"

        "Your reasoning process:\n"
        "A) What interactive elements ACTUALLY exist on this page?\n"
        "   (buttons, links, inputs, headings — list the real ones you see)\n"
        "B) WHY did previous attempts fail?\n"
        "   (element not present, wrong name, lazy-loaded, inside iframe, etc.)\n"
        "C) What is a COMPLETELY DIFFERENT strategy? Think creatively:\n"
        "   - Is there a search box on the page to search for the target text?\n"
        "   - Can you navigate to a direct URL instead of clicking?\n"
        "   - Is there a menu/hamburger/dropdown leading to the target?\n"
        "   - Does scrolling reveal more items?\n"
        "   - Can you use keyboard Tab/Enter navigation?\n"
        "   - Is there a 'browse' or 'categories' section?\n"
        "   - Can you use page.evaluate() to find all links containing the keyword?\n\n"

        "CODE FORMAT (TypeScript required):\n"
        "- browser_run_code executes: await (async (page) => { YOUR_CODE })(page)\n"
        "- So write exactly: async (page: Page) => { ... }\n"
        "- Use TypeScript type annotations for clarity.\n"

        "Output ONLY valid JSON with these exact keys:\n"
        '- "what_i_see": describe real interactive elements found in snapshot\n'
        '- "why_it_failed": root cause of previous failures\n'
        '- "new_strategy": concrete description of alternative approach\n'
        '- "alternative_selectors": array of up to 4 selector strings to try next\n'
        '- "suggested_code": complete ready-to-run browser_run_code string\n'
    )

    user_msg = (
        f"GOAL: {goal}\n\n"
        f"FAILED ATTEMPTS:\n{failed_str}\n\n"
        f"LIVE PAGE SNAPSHOT:\n{compressed}"
    )

    try:
        text = call_llm(system, user_msg, model_name, json_mode=True)
        text = re.sub(r"^```[a-z]*\n?", "", text).rstrip("`").strip()
        res = json.loads(text)
        
        # Credential injection for the suggested fix
        email    = os.getenv("PINTEREST_EMAIL", os.getenv("EMAIL", ""))
        password = os.getenv("PINTEREST_PASSWORD", os.getenv("PASSWORD", ""))
        if "suggested_code" in res:
            code = res["suggested_code"]
            code = code.replace("process.env.EMAIL", f"'{email}'")
            code = code.replace("process.env.PASSWORD", f"'{password}'")
            res["suggested_code"] = code
            
        return res
    except Exception as e:
        log(f"Semantic understanding error: {e}", "error")
        return {
            "what_i_see": "Parse failed",
            "why_it_failed": str(e),
            "new_strategy": "Scroll down and retry",
            "alternative_selectors": [],
            "suggested_code": "async (page) => { await page.mouse.wheel(0, 600); }",
        }


# ── Plan validator ────────────────────────────────────────────────────────────
def validate_plan(plan):
    """Strict validation of the AI plan schemas."""
    if not isinstance(plan, dict): return False, "Plan is not an object."
    for key in ("thought", "tool_calls", "is_finished"):
        if key not in plan: return False, f"Missing key: '{key}'"
    if not isinstance(plan["tool_calls"], list): return False, "'tool_calls' must be a list."
    
    for i, cmd in enumerate(plan["tool_calls"]):
        if not isinstance(cmd, dict): return False, f"Tool call {i} is not an object."
        if "tool" not in cmd: return False, f"Tool call {i} missing 'tool' key."
        
        # Auto-wrap arguments if LLM put them at top level
        if "arguments" not in cmd:
            possible_args = {k: v for k, v in cmd.items() if k not in ["tool", "thought"]}
            cmd["arguments"] = possible_args
        
        tool = cmd["tool"]
        args = cmd["arguments"]
        if tool == "browser_navigate":
            if "url" not in args or not isinstance(args["url"], str):
                return False, "browser_navigate requires 'url' string"
        if tool == "browser_run_code":
            if "code" not in args:
                return False, "browser_run_code requires 'code'"
    return True, ""


# ── Code validator ─────────────────────────────────────────────────────────────
def validate_playwright_code(code: str) -> tuple[bool, str]:
    """
    Check for forbidden non-standard selectors that LLMs often hallucinate.
    Ensures the code stays within the clean Playwright API.
    """
    forbidden = ["aria/", "xpath=", "css="]
    for f in forbidden:
        if f in code:
            return False, f
    return True, ""


# ── Main planner ──────────────────────────────────────────────────────────────
def generate_plan(
    prompt, model_name,
    snapshot=None, history=None,
    semantic_hint=None, current_url=None,
):
    compressed = compress_snapshot(snapshot) if snapshot else ""
    smap       = build_semantic_map(snapshot) if snapshot else {}

    # Fix 2: Chat Input Heuristic (TypeScript)
    if snapshot and "prompt-textarea" in snapshot:
        return {
            "thought": "Direct chat input detected. Bypassing normal navigation to send message directly.",
            "tool_calls": [{
                "tool": "browser_run_code",
                "arguments": {
                    "code": """async (page: Page) => {
  const box = page.locator('textarea[name="prompt-textarea"]');
  await box.waitFor({ state: 'visible' });
  await box.fill("..."); 
  await page.keyboard.press('Enter');
}"""
                }
            }],
            "is_finished": False
        }

    # Fix 6: Auto semantic search when goal text not visible in DOM
    if compressed and prompt.lower() not in compressed.lower():
        if not semantic_hint:
            semantic_hint = {
                "what_i_see": "Goal text not present in DOM.",
                "why_it_failed": "Target element not visible yet.",
                "new_strategy": "Use browser_semantic_search."
            }

    # Build the structured Semantic Map block for the prompt
    map_block = "\nSEMANTIC PAGE MAP (ground your actions HERE, not in the snapshot):\n"
    map_block += f"  Buttons : {smap.get('buttons', [])[:8]}\n"
    map_block += f"  Links   : {smap.get('links', [])[:12]}\n"
    map_block += f"  Inputs  : {smap.get('inputs', [])[:6]}\n"
    map_block += f"  Headings: {smap.get('headings', [])[:5]}\n"
    map_block += "CRITICAL: If an element is not present in the SEMANTIC MAP above, you MUST NOT interact with it.\n"

    # Semantic hint block — injected when recovery loop has fired
    hint_block = ""
    if semantic_hint:
        hint_block = (
            "\n\n🔴 SEMANTIC RECOVERY ACTIVE — HIGH PRIORITY. Follow this exactly:\n"
            f"What is on page: {str(semantic_hint.get('what_i_see', ''))}\n"
            f"Why previous failed: {str(semantic_hint.get('why_it_failed', ''))}\n"
            f"New strategy: {str(semantic_hint.get('new_strategy', ''))}\n"
            f"Try these selectors: {semantic_hint.get('alternative_selectors', [])}\n"
            f"Use this code:\n{str(semantic_hint.get('suggested_code', ''))}\n"
            "DO NOT repeat any previously failed approach."
        )

    system_prompt = (
        "You are an expert autonomous browser automation engineer in a ReAct loop.\n"
        "Each step: read the snapshot → reason → return ONE JSON action plan.\n\n"

        "RULES:\n"
        "1. Output ONLY valid JSON — no markdown, no backticks.\n"
        "2. JSON must have exactly:\n"
        '   - "thought": concise reasoning\n'
        '   - "tool_calls": array of 1-3 tool objects\n'
        '   - "is_finished": boolean\n'
        "3. NAVIGATION GUARD: if already on target URL, do NOT navigate again.\n"
        "   Wait after navigation: await page.waitForLoadState('domcontentloaded');\n"
        "4. SELECTOR RULES (STRICT):\n"
        "   You MUST use valid Playwright selectors. NEVER use aria/, xpath=, or css= selectors.\n"
        "   ✅ CORRECT examples:\n"
        "     page.getByRole('link', { name: 'Go home' }).click();\n"
        "     page.getByRole('button', { name: 'Log In' }).click();\n"
        "     page.getByRole('textbox', { name: 'Email:' }).fill('test');\n"
        "     page.locator('text=Submit').click();\n"
        "     page.locator('input[name=\"email\"]').fill('test');\n"
        "5. GOAL GROUNDING:\n"
        "   If the user's goal (e.g., 'go to account') is NOT visible in the snapshot,\n"
        "   do NOT hallucinate a link. Instead, look for PRE-REQUISITES like 'Login',\n"
        "   'Search', or 'Menu' to reach the destination in multiple steps.\n"
        "6. CODE FORMAT (TypeScript required):\n"
        "   browser_run_code executes:  await (async (page) => { CODE })(page)\n"
        "   Always write:  async (page: Page) => { ... }\n"
        "   Use TypeScript features for better code clarity.\n"
        "7. CREDENTIALS: plain string literals, never process.env.\n"
        "8. INPUT PATTERN (click then type): click the input first to activate SPA focus.\n"
        "9. STRICT MODE: Playwright locators must match EXACTLY one element. Use .first() to avoid 'strict mode violation' errors.\n"
        "10. Use .first() for ambiguous elements like 'Log in' buttons. Dismiss cookie dialogs immediately.\n\n"

        "AVAILABLE TOOLS:\n"
        "- browser_navigate(url: string)\n"
        "- browser_run_code(code: string)  ← async (page) => { ... }\n"
        "- browser_semantic_search(query: string) ← Returns semantic meaning & locators for a specific goal.\n"
        "- browser_screenshot_full_page()\n"
        "- browser_snapshot()\n\n"

        "EXAMPLE OUTPUT:\n"
        '{"thought":"Reasoning here","tool_calls":[{"tool":"browser_navigate","arguments":{"url":"https://example.com"}}],"is_finished":false}\n\n'

        f"CURRENT URL: {current_url or 'unknown'}\n\n"
        + map_block
        + hint_block
        + (f"\n\nACTION HISTORY (last 5):\n{json.dumps((history or [])[-5:], indent=2)}" if history else "")
    )

    try:
        text = call_llm(system_prompt, f"User goal: {prompt}", model_name, json_mode=True)
        text = re.sub(r"^```[a-z]*\n?", "", text).rstrip("`").strip()
        plan = json.loads(text)
        is_valid, err = validate_plan(plan)
        if not is_valid:
            st.error(f"Invalid plan: {err}")
            return None
        
        # Credential injection (avoids process.env in browser context)
        email    = os.getenv("PINTEREST_EMAIL", os.getenv("EMAIL", ""))
        password = os.getenv("PINTEREST_PASSWORD", os.getenv("PASSWORD", ""))
        for cmd in plan.get("tool_calls", []):
            if cmd.get("tool") == "browser_run_code" and "code" in cmd.get("arguments", {}):
                code = cmd["arguments"]["code"]
                code = code.replace("process.env.EMAIL", f"'{email}'")
                code = code.replace("process.env.PASSWORD", f"'{password}'")
                cmd["arguments"]["code"] = code
                
        return plan
    except json.JSONDecodeError as e:
        st.error(f"JSON parse error: {e}\nRaw output: {text}")
        return None
    except Exception as e:
        err = str(e)
        if any(x in err for x in ["429", "RESOURCE_EXHAUSTED", "rateLimitExceeded", "quota", "Too Many Requests"]):
            st.error("⚠️ Rate limit. Switch provider or wait 60s.")
        else:
            st.error(f"LLM error: {err}")
        return None


# ── Error classifier ──────────────────────────────────────────────────────────
HARD_ERROR_PATTERNS = [
    r"TimeoutError",
    r"strict mode violation",
    r"locator.*resolved to \d+ elements",
    r"Element not found",
    r"no element matching",
    r"waiting for locator",
    r"TypeError",
    r"ReferenceError",
    r"SyntaxError",
    r"is not a function",
    r"Cannot read propert",
]

def classify_error(text: str) -> tuple[bool, str]:
    for pat in HARD_ERROR_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return True, m.group(0)
    return False, ""


# ── MCP tool executor ─────────────────────────────────────────────────────────
async def execute_mcp_tool(session, tool_name: str, arguments: dict):
    log(f"⚙️ `{tool_name}`", "step")
    try:
        result = await session.call_tool(tool_name, arguments)
        for content in result.content:
            if content.type == "text":
                log(f"↳ {content.text[:400]}", "info")
            elif content.type == "image":
                st.session_state.screenshot = content.data
        return result
    except Exception as e:
        log(f"Tool error `{tool_name}`: {e}", "error")
        return None


def get_result_text(result) -> str:
    if result and hasattr(result, "content") and result.content:
        for c in result.content:
            if hasattr(c, "text"):
                return c.text
    return ""


# ── Main agent loop ───────────────────────────────────────────────────────────
async def run_smart_flow(user_prompt: str, model_name: str, initial_hint: dict = None, status_obj=None):
    import traceback

    # ── Claude-style status writer (writes into st.status() panel live) ───────
    _TOOL_ICONS = {
        "browser_navigate": "🌐", "browser_run_code": "⚡",
        "browser_snapshot": "📸", "browser_semantic_search": "🔍",
        "browser_screenshot_full_page": "📷",
    }
    def _st_write(msg: str):
        """Pushes a live update to the st.status() panel (no-op if not set)."""
        if status_obj is not None:
            status_obj.write(msg)

    script_path = os.path.join(os.getcwd(), "node_modules/@playwright/mcp/cli.js")
    if not os.path.exists(script_path):
        st.error(f"❌ MCP Server not found at `{script_path}`. Run `npm install`.")
        return

    server_params = StdioServerParameters(
        command="node", args=[script_path], env=os.environ.copy()
    )

    st.session_state.agent_state = {
        "Goal": user_prompt,
        "URL": "about:blank",
        "Step": 0,
        "Strategy": "Initializing...",
        "Failure": "None"
    }

    history         = []
    max_steps       = 22
    step_count      = 0
    failed_attempts = []    # running log of what has failed and why
    semantic_hint   = initial_hint  # populated by semantic understanding loop OR initial correction
    snapshot_text   = ""
    current_url     = "about:blank"
    last_plan_step  = -5    # track when we last called the LLM planner
    last_plan       = None  # Fix 1: Store last plan for reuse

    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                log("✅ Connected to MCP Server.", "success")
                _st_write("🔌 Browser automation server connected — starting agent loop")

                while step_count < max_steps:
                    step_count += 1
                    log(f"─── Step {step_count} ───", "info")

                    # ── OBSERVE ───────────────────────────────────────────────
                    log("📸 Reading page state…", "step")
                    try:
                        snap_result = await session.call_tool("browser_snapshot", {})
                        if snap_result and snap_result.content:
                            snapshot_text = snap_result.content[0].text or ""
                            url_m = re.search(r"Page URL:\s*(\S+)", snapshot_text)
                            if url_m:
                                current_url = url_m.group(1)
                                st.session_state.agent_state["URL"] = current_url
                                st.session_state.agent_state["Step"] = step_count
                    except Exception as snap_err:
                        log(f"Snapshot error: {snap_err}", "info")

                    # ── PLAN ──────────────────────────────────────────────────
                    # Fix 5: Improved loop detection — catch mixed loops
                    last_actions = [h.get("tool") for h in history if "tool" in h][-4:]
                    if len(last_actions) >= 4 and len(set(last_actions)) <= 2:
                        if not semantic_hint:
                            log("🔄 Loop detected (mixed). Suggesting semantic search...", "info")
                            semantic_hint = {
                                "what_i_see": "Repetitive action detected.",
                                "why_it_failed": "Loops usually happen when the agent thinks an element exists but cannot interact with it.",
                                "new_strategy": "USE browser_semantic_search to find the real interactive path."
                            }

                    # Fix 1: Only replan when needed (every 3 steps, or when triggered)
                    need_new_plan = (
                        step_count - last_plan_step >= 3
                        or semantic_hint
                        or not history
                    )

                    if need_new_plan:
                        log("🧠 Planning…", "step")
                        plan = generate_plan(
                            user_prompt, model_name,
                            snapshot=snapshot_text,
                            history=history,
                            semantic_hint=semantic_hint,
                            current_url=current_url,
                        )
                        last_plan = plan # Fix 1
                        last_plan_step = step_count
                    else:
                        log("♻️ Reusing previous plan", "info")
                        plan = last_plan # Fix 1

                    semantic_hint = None  # consumed after each plan cycle

                    if not plan:
                        log("Planning failed. Stopping.", "error")
                        break

                    log(f"💭 {plan['thought']}", "info")
                    _st_write(f"🧠 **Step {step_count}** — {plan['thought'][:140]}")
                    st.session_state.agent_state["Strategy"] = plan['thought']

                    if plan.get("is_finished"):
                        log("✅ Task completed!", "success")
                        _st_write("✅ **Task completed successfully!**")
                        try:
                            await session.call_tool("browser_screenshot_full_page", {})
                        except Exception:
                            pass
                        break

                    if not plan["tool_calls"]:
                        log("No tool calls. Retrying…", "info")
                        continue

                    # ── ACT ───────────────────────────────────────────────────
                    for cmd in plan["tool_calls"]:
                        tool_name = cmd["tool"]
                        args      = cmd.get("arguments", {})

                        # Fix 2: Navigation loop guard
                        if tool_name == "browser_navigate":
                            target = args.get("url", "")
                            if target == current_url:
                                log("⚠️ Navigation skipped (already on page)", "info")
                                _st_write(f"⏭️ Already on `{target}` — skipping navigation")
                                continue
                            _st_write(f"🌐 Navigating to `{target}`")

                        if tool_name == "browser_run_code":
                            code = args.get("code", "")
                            # Fix 11: Strip TypeScript annotations before sending to MCP
                            safe_code = strip_typescript(code)
                            args["code"] = safe_code
                            _st_write("⚡ Executing browser interaction...")
                            # Add to script buffer
                            st.session_state.script_buffer.append(code)

                            is_valid_code, bad_token = validate_playwright_code(safe_code)
                            if not is_valid_code:
                                log(f"⚠️ Invalid locator token '{bad_token}' found. Triggering semantic repair.", "error")
                                semantic_hint = {
                                    "what_i_see": "Invalid selector generated.",
                                    "why_it_failed": f"LLM used forbidden token '{bad_token}'.",
                                    "new_strategy": "USE getByRole or getByText selectors only."
                                }
                                break # Skip execution and replan

                        if tool_name == "browser_semantic_search":
                            log(f"🔎 Semantic Search: `{args.get('query', user_prompt)}`", "step")
                            _st_write(f"🔍 Semantic search: *{args.get('query', user_prompt)[:80]}*")
                            try:
                                full_snap = await session.call_tool("browser_snapshot", {})
                                full_text = full_snap.content[0].text if full_snap and full_snap.content else ""
                                semantic_res = semantic_page_understanding(
                                    snapshot=full_text,
                                    goal=args.get("query", user_prompt),
                                    failed_attempts=failed_attempts,
                                    model_name=model_name
                                )
                                log(f"   💡 Semantic Insight: {semantic_res.get('new_strategy', 'Check again')}", "success")
                                semantic_hint = semantic_res
                                result_text = f"Semantic search results: {json.dumps(semantic_res)}"
                            except Exception as sem_e:
                                result_text = f"Semantic search failed: {sem_e}"
                        else:
                            result = await execute_mcp_tool(session, tool_name, args)
                            result_text = get_result_text(result)

                            # Fix 8: Page idle wait after navigation
                            if tool_name == "browser_navigate":
                                try:
                                    await execute_mcp_tool(
                                        session, "browser_run_code",
                                        {"code": "async (page) => { await page.waitForLoadState('domcontentloaded'); await page.waitForTimeout(2500); }"}
                                    )
                                except Exception:
                                    pass

                        # Suppress false positives from browser_navigate output
                        is_nav = (tool_name == "browser_navigate")
                        is_hard_err, err_pattern = classify_error(result_text)
                        if is_nav and "Error" not in result_text and "SyntaxError" not in result_text:
                            is_hard_err = False

                        if is_hard_err:
                            log(f"🔴 Error: `{err_pattern}`", "error")
                            _st_write(f"⚠️ Issue detected: `{err_pattern}` — activating semantic recovery...")
                            st.session_state.agent_state["Failure"] = err_pattern

                            # Log what failed
                            failed_code = args.get("code", args.get("url", str(args)))[:200]
                            failed_attempts.append(
                                f"Step {step_count} | {tool_name} | "
                                f"error='{err_pattern}' | tried='{failed_code}'"
                            )

                            # ── SEMANTIC UNDERSTANDING LOOP ───────────────────
                            # Architecture right-side branch:
                            # Re-read the page. Understand what's ACTUALLY there.
                            # Reason about a completely new strategy.
                            log("🔍 Semantic understanding loop activated…", "step")

                            try:
                                fresh_snap = await session.call_tool("browser_snapshot", {})
                                fresh_text = (
                                    fresh_snap.content[0].text
                                    if fresh_snap and fresh_snap.content
                                    else snapshot_text
                                )
                            except Exception:
                                fresh_text = snapshot_text

                            semantic_hint = semantic_page_understanding(
                                snapshot=fresh_text,
                                goal=user_prompt,
                                failed_attempts=failed_attempts,
                                model_name=model_name,
                            )

                            log(f"   👁 Sees: {str(semantic_hint.get('what_i_see', ''))[:180]}", "info")
                            log(f"   ❓ Failed because: {str(semantic_hint.get('why_it_failed', ''))[:180]}", "info")
                            log(f"   💡 New strategy: {str(semantic_hint.get('new_strategy', ''))[:180]}", "info")

                            # ── SEMANTIC DOM RE-INDEX + FUZZY LOCATOR REPAIR ──
                            fresh_map = build_semantic_map(fresh_text)
                            # Extract the element the agent was trying to interact with
                            target_label = args.get("code", "")
                            name_match = re.search(r"name[:\s]+['\"]([^'\"]+)['\"]", target_label)
                            text_match = re.search(r"text=([^\s\)]+)", target_label)
                            keyword = (name_match.group(1) if name_match else
                                       text_match.group(1) if text_match else user_prompt[:30])

                            best_text, best_role = find_best_match(keyword, fresh_map)
                            if best_text:
                                repair_code = make_locator_code(best_text, best_role)
                                log(f"   🔧 Fuzzy match: '{best_text}' ({best_role}) — attempting repair", "info")
                                if not semantic_hint.get("suggested_code"):
                                    semantic_hint["suggested_code"] = repair_code

                            # Try the suggested fix immediately without waiting for next plan
                            suggested = semantic_hint.get("suggested_code", "").strip()
                            if suggested:
                                log("⚡ Executing semantic fix immediately…", "step")
                                # Fix 11: Strip TypeScript from semantic fix
                                safe_fix = strip_typescript(suggested)
                                fix_result = await execute_mcp_tool(
                                    session, "browser_run_code", {"code": safe_fix}
                                )
                                fix_text = get_result_text(fix_result)
                                still_bad, still_pat = classify_error(fix_text)

                                if still_bad:
                                    log(f"❌ Semantic fix failed too: {still_pat}. Replanning next step.", "error")
                                    failed_attempts.append(
                                        f"SemanticFix | error='{still_pat}' | code='{suggested[:150]}'"
                                    )
                                    # Keep semantic_hint so next plan cycle uses it
                                else:
                                    log("✅ Semantic fix succeeded!", "success")
                                    _st_write("✅ Semantic recovery succeeded — continuing...")
                                    semantic_hint = None  # resolved
                                    result_text   = fix_text

                        elif not result_text and not is_nav:
                            log(f"⚠️ No output from `{tool_name}`", "info")

                        # Fix 8: Security Filter for logs
                        args_str = str(args)
                        args_safe = re.sub(r"(password|email|key).*", "***", args_str, flags=re.IGNORECASE)

                        # Record to history
                        history.append({
                            "step":   step_count,
                            "tool":   tool_name,
                            "args":   args_safe[:120],
                            "result": result_text[:300] if result_text else "no output",
                        })
                        
                        # Add a status log for the specific tool call to allow feedback
                        log_id = log(f"Executed `{tool_name}`: {args_safe[:50]}...", "success")

                    # ── SCREENSHOT after each step ────────────────────────────
                    try:
                        shot = await session.call_tool("browser_screenshot_full_page", {})
                        if shot and hasattr(shot, "content"):
                            for c in shot.content:
                                if c.type == "image":
                                    st.session_state.screenshots.append(
                                        {"step": step_count, "data": c.data}
                                    )
                    except Exception:
                        pass
                    
                    # Inter-step delay to protect API quota
                    await asyncio.sleep(8)  # Fix 4: Increased delay for API quota protection

                if step_count >= max_steps:
                    log("⚠️ Max steps reached. Task may be incomplete.", "info")

    except Exception as e:
        log(f"Connection error: {e}", "error")
        st.error(f"Detailed Error:\n{traceback.format_exc()}")


# ══════════════════════════════════════════════════════════════════════════════
# ── PLAN GENERATOR  (human-readable step list for approval) ──────────────────
# ══════════════════════════════════════════════════════════════════════════════
def generate_execution_plan(prompt: str, mode: str, model_name: str) -> list:
    """
    Ask the LLM to decompose the user's prompt into a numbered list of
    human-readable steps BEFORE execution, so the user can approve or deny.
    Returns a list of dicts: [{"step": int, "title": str, "detail": str}]
    """
    is_android = "Android" in mode
    tool_list = (
        "android_launch_app, android_tap, android_tap_id, android_type, "
        "android_swipe, android_press, android_screenshot"
        if is_android else
        "browser_navigate, browser_run_code, browser_snapshot, browser_semantic_search"
    )
    system = (
        f"You are an expert {'Android' if is_android else 'web browser'} automation planner.\n"
        "Your job is to read a user's natural-language goal and produce a NUMBERED, "
        "human-readable execution plan — NOT code.\n\n"
        "Rules:\n"
        "1. Output ONLY valid JSON — no markdown, no backticks.\n"
        "2. JSON must have exactly one key: \"steps\", an array of objects.\n"
        "3. Each step object has exactly:\n"
        '   - "step": integer (1-based)\n'
        '   - "title": short action label (≤ 8 words)\n'
        '   - "detail": one-sentence explanation of what will happen\n'
        "4. Plan must be complete — cover every action needed from launch to final goal.\n"
        "5. Be specific: mention app names, button labels, search terms from the user's prompt.\n"
        f"6. Available tools: {tool_list}\n\n"
        "EXAMPLE for 'Open Instagram, search Rhea Patel, send hi':\n"
        '{"steps":['
        '{"step":1,"title":"Launch Instagram","detail":"Open the Instagram app on the device."},'
        '{"step":2,"title":"Tap Search icon","detail":"Tap the magnifying-glass search tab at the bottom navigation bar."},'
        '{"step":3,"title":"Type \'Rhea Patel\'","detail":"Enter the name Rhea Patel into the search input field."},'
        '{"step":4,"title":"Open first result","detail":"Tap the first profile result that appears in the search list."},'
        '{"step":5,"title":"Tap Message button","detail":"Tap the Message or DM button on the profile page."},'
        '{"step":6,"title":"Type message \'hi\'","detail":"Type the word hi into the message compose box."},'
        '{"step":7,"title":"Send the message","detail":"Tap the Send button to deliver the message."}'
        ']}'
    )
    try:
        raw = call_llm(system, f"User goal: {prompt}", model_name, json_mode=True)
        raw = re.sub(r"^```[a-z]*\n?", "", raw).rstrip("`").strip()
        data = json.loads(raw)
        steps = data.get("steps", [])
        if not isinstance(steps, list) or len(steps) == 0:
            raise ValueError("Empty steps list")
        return steps
    except Exception as e:
        st.error(f"Plan generation failed: {e}")
        return []


# ══════════════════════════════════════════════════════════════════════════════
# ── REAL-TIME EXECUTION LOG  (Claude-style step tracker) ─────────────────────
# ══════════════════════════════════════════════════════════════════════════════
def rt_log(title: str, detail: str = "", status: str = "running") -> str:
    """
    Append a step to the real-time steps list and return its ID.
    status: 'pending' | 'running' | 'done' | 'error' | 'skip'
    """
    import uuid
    step_id = str(uuid.uuid4())
    st.session_state.rt_steps.append({
        "id": step_id,
        "title": title,
        "detail": detail,
        "status": status,
    })
    return step_id


def rt_update(step_id: str, status: str, detail: str = None):
    """Update an existing real-time step by ID."""
    for s in st.session_state.rt_steps:
        if s["id"] == step_id:
            s["status"] = status
            if detail is not None:
                s["detail"] = detail
            break


def render_rt_steps():
    """
    Render the Claude-style real-time execution panel.
    Each step shows an icon, title, and optional detail line.
    """
    STATUS_ICON = {
        "pending": "⬜",
        "running": "🔄",
        "done":    "✅",
        "error":   "❌",
        "skip":    "⏭️",
    }
    STATUS_COLOR = {
        "pending": "#555",
        "running": "#4fc3f7",
        "done":    "#66bb6a",
        "error":   "#ef5350",
        "skip":    "#888",
    }
    steps = st.session_state.rt_steps
    if not steps:
        return

    html_parts = [
        '<div style="'
        'background:#0f0f0f;border-radius:12px;padding:18px 20px;'
        'border:1px solid #2a2a2a;font-family:Inter,system-ui,sans-serif;'
        'max-height:520px;overflow-y:auto;">',
        '<div style="color:#aaa;font-size:11px;text-transform:uppercase;'
        'letter-spacing:1.2px;margin-bottom:14px;">⚡ Execution Log</div>',
    ]

    for i, step in enumerate(steps):
        icon = STATUS_ICON.get(step["status"], "⬜")
        color = STATUS_COLOR.get(step["status"], "#aaa")
        is_running = step["status"] == "running"

        # Pulsing animation for the running step
        pulse_style = (
            'animation:pulse 1.4s ease-in-out infinite;'
            if is_running else ""
        )

        html_parts.append(
            f'<div style="display:flex;align-items:flex-start;gap:10px;'
            f'padding:9px 10px;border-radius:8px;margin-bottom:4px;'
            f'background:{"#1a1a2e" if is_running else "transparent"};'
            f'border-left:3px solid {color};{pulse_style}">'
            f'<span style="font-size:15px;min-width:22px;">{icon}</span>'
            f'<div>'
            f'<div style="color:{color};font-weight:{"600" if is_running else "400"};'
            f'font-size:13.5px;line-height:1.3;">{i+1}. {step["title"]}</div>'
        )
        if step["detail"]:
            html_parts.append(
                f'<div style="color:#777;font-size:12px;margin-top:3px;'
                f'line-height:1.4;">{step["detail"][:160]}</div>'
            )
        html_parts.append('</div></div>')

    html_parts.append('</div>')
    # Inject CSS keyframe
    html_parts.insert(0,
        '<style>@keyframes pulse{0%,100%{opacity:1}50%{opacity:.55}}</style>'
    )
    st.components.v1.html("".join(html_parts), height=min(560, 80 + 54 * len(steps)))


# ══════════════════════════════════════════════════════════════════════════════
# ── PATCHED log() that also feeds the real-time panel ────────────────────────
# ══════════════════════════════════════════════════════════════════════════════
_RT_RUNNING_ID = [None]   # track the currently "running" step


def log_rt(message: str, level: str = "info"):
    """
    Drop-in replacement for log() that also updates the rt_steps panel.
    Levels: step → new running item | success → mark done | error → mark error
             info → append detail to current running step
    """
    import uuid
    log_id = str(uuid.uuid4())
    st.session_state.logs.append({
        "id": log_id, "message": message, "type": level, "feedback": None
    })

    if level == "step":
        if _RT_RUNNING_ID[0]:
            rt_update(_RT_RUNNING_ID[0], "done")
        rid = rt_log(message, status="running")
        _RT_RUNNING_ID[0] = rid
    elif level == "success":
        if _RT_RUNNING_ID[0]:
            rt_update(_RT_RUNNING_ID[0], "done", message)
            _RT_RUNNING_ID[0] = None
        else:
            rt_log(message, status="done")
    elif level == "error":
        if _RT_RUNNING_ID[0]:
            rt_update(_RT_RUNNING_ID[0], "error", message)
            _RT_RUNNING_ID[0] = None
        else:
            rt_log(message, status="error")
    else:
        if _RT_RUNNING_ID[0]:
            for s in st.session_state.rt_steps:
                if s["id"] == _RT_RUNNING_ID[0]:
                    s["detail"] = (s["detail"] + "  " + message).strip()
                    break
        else:
            rt_log(message, status="done")

    return log_id


# ══════════════════════════════════════════════════════════════════════════════
# ── UI ────────────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════

# ── Prompt input (shown always) ───────────────────────────────────────────────
if automation_mode == "🌐 For Web":
    user_input = st.text_area(
        "What should the browser do?",
        placeholder="Go to https://example.com and click Sign Up",
        height=100,
        key="user_input_web",
    )
    st.caption("⚠️ **Security tip**: use environment variables for passwords instead of the prompt.")
else:
    user_input = st.text_area(
        "What should the Android device do?",
        placeholder="Open Instagram, search for Rhea Patel and say hi",
        height=100,
        key="user_input_android",
    )
    st.caption("📱 Make sure your Android device is connected via USB with USB Debugging enabled.")

# ── PLAN BUTTON ───────────────────────────────────────────────────────────────
if st.button("🗺️ Generate Execution Plan", use_container_width=True,
             disabled=st.session_state.is_running):
    if not user_input.strip():
        st.warning("Please enter a command first.")
    else:
        st.session_state.execution_plan  = None
        st.session_state.plan_approved   = None
        st.session_state.plan_denial_count = 0
        st.session_state.pending_prompt  = user_input.strip()
        st.session_state.logs            = []
        st.session_state.rt_steps        = []
        st.session_state.screenshots     = []
        st.session_state.script_buffer   = []
        st.session_state.feedback_data   = {}

        with st.spinner("🧠 Generating your execution plan…"):
            plan_steps = generate_execution_plan(
                user_input.strip(), automation_mode, model_name
            )
        if plan_steps:
            st.session_state.execution_plan = plan_steps
            st.rerun()


# ══════════════════════════════════════════════════════════════════════════════
# ── PLAN DISPLAY + APPROVAL  ──────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════
if st.session_state.execution_plan and st.session_state.plan_approved is None:
    plan = st.session_state.execution_plan

    # ── Helper: pick a relevant icon based on step content ──
    def _step_icon(title: str, detail: str) -> str:
        t = (title + " " + detail).lower()
        if any(w in t for w in ["navigat", "open", "go to", "launch", "url", "visit"]): return "🌐"
        if any(w in t for w in ["type", "enter", "fill", "write", "input", "search for"]): return "⌨️"
        if any(w in t for w in ["click", "tap", "press", "button", "select", "choose"]): return "🖱️"
        if any(w in t for w in ["search", "find", "look", "query", "magnif"]): return "🔍"
        if any(w in t for w in ["message", "send", "dm", "chat", "compose"]): return "💬"
        if any(w in t for w in ["screenshot", "photo", "capture", "snap"]): return "📷"
        if any(w in t for w in ["scroll", "swipe", "drag"]): return "↓️"
        if any(w in t for w in ["login", "sign in", "auth", "password"]): return "🔐"
        if any(w in t for w in ["wait", "load", "ready"]): return "⏳"
        return "⚙️"

    total = len(plan)

    # ── Outer card wrapper ──
    st.markdown(
        '<style>'
        '@keyframes borderPulse{0%,100%{border-color:#1f6feb}50%{border-color:#58a6ff}}'
        '@keyframes badgePop{0%{transform:scale(0.8);opacity:0}100%{transform:scale(1);opacity:1}}'
        '</style>'
        '<div style="'
        'background:linear-gradient(145deg,#0d1117 0%,#161b22 50%,#0d1117 100%);'
        'border:1.5px solid #1f6feb;border-radius:16px;padding:0;'
        'font-family:Inter,system-ui,sans-serif;'
        'box-shadow:0 0 32px rgba(31,111,235,0.15),0 4px 24px rgba(0,0,0,0.5);'
        'animation:borderPulse 2s ease-in-out infinite;'
        'margin:12px 0 8px 0;">'
        '<div style="'
        'padding:18px 24px 14px 24px;'
        'border-bottom:1px solid #21262d;'
        'display:flex;align-items:center;gap:12px;">'
        '<div style="'
        'background:linear-gradient(135deg,#1f6feb,#388bfd);'
        'border-radius:8px;padding:6px 12px;'
        'color:#fff;font-weight:700;font-size:12px;'
        'letter-spacing:0.5px;text-transform:uppercase;'
        'box-shadow:0 2px 8px rgba(31,111,235,0.4);'
        f'">{total} STEPS</div>'
        '<div style="color:#58a6ff;font-size:15px;font-weight:700;letter-spacing:0.3px;">'
        '📋 Implementation Plan — Review Before Execution</div>'
        '</div>',
        unsafe_allow_html=True,
    )

    # ── Steps list ──
    for i, step in enumerate(plan):
        num    = step.get("step", i + 1)
        title  = step.get("title", "")
        detail = step.get("detail", "")
        icon   = _step_icon(title, detail)
        is_last = (i == total - 1)
        border_b = "" if is_last else "border-bottom:1px solid #21262d;"
        st.markdown(
            f'<div style="'
            f'display:flex;gap:14px;align-items:flex-start;'
            f'padding:14px 24px;{border_b}'
            f'transition:background 0.2s;'
            f'">'
            # Step number badge
            f'<div style="'
            f'min-width:30px;height:30px;'
            f'background:linear-gradient(135deg,#1f6feb,#388bfd);'
            f'border-radius:50%;'
            f'display:flex;align-items:center;justify-content:center;'
            f'color:#fff;font-weight:700;font-size:13px;flex-shrink:0;'
            f'box-shadow:0 2px 8px rgba(31,111,235,0.35);'
            f'animation:badgePop 0.3s ease {i*0.05:.2f}s both;'
            f'">{num}</div>'
            # Icon
            f'<div style="font-size:18px;padding-top:5px;flex-shrink:0;">{icon}</div>'
            # Text block
            f'<div style="flex:1;">'
            f'<div style="color:#e6edf3;font-weight:600;font-size:14px;line-height:1.35;">'
            f'{title}</div>'
            f'<div style="color:#8b949e;font-size:12.5px;margin-top:4px;line-height:1.5;">'
            f'{detail}</div>'
            f'</div></div>',
            unsafe_allow_html=True,
        )

    # Close outer card
    st.markdown('<div style="padding:12px 24px;border-top:1px solid #21262d;'
                'color:#6e7681;font-size:11.5px;">'
                '⚠️ Review each step carefully. Once approved, execution begins automatically.'
                '</div></div>', unsafe_allow_html=True)
    st.markdown("")

    # ── Regeneration notice ──
    if st.session_state.plan_denial_count > 0:
        st.info(f"♻️ Plan regenerated (attempt {st.session_state.plan_denial_count + 1}). "
                f"Please review the new steps above.")

    # ── Approval buttons ──
    approve_col, gap_col, deny_col = st.columns([0.48, 0.04, 0.48])
    with approve_col:
        if st.button(
            "✅\u2002 Approve & Execute",
            use_container_width=True, type="primary",
            help="Execute all steps shown above in sequence"
        ):
            st.session_state.plan_approved = True
            st.rerun()
    with deny_col:
        if st.button(
            "🔄\u2002 Deny & Regenerate",
            use_container_width=True,
            help="Ask the AI to create a different plan"
        ):
            st.session_state.plan_denial_count += 1
            st.session_state.plan_approved = None
            st.session_state.execution_plan = None
            with st.spinner("♻️ Generating a new plan…"):
                new_plan = generate_execution_plan(
                    st.session_state.pending_prompt, automation_mode, model_name
                )
            if new_plan:
                st.session_state.execution_plan = new_plan
            st.rerun()


# ══════════════════════════════════════════════════════════════════════════════
# ── EXECUTE after approval ────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════
if st.session_state.plan_approved is True and not st.session_state.is_running:
    st.session_state.is_running    = True
    st.session_state.logs          = []
    st.session_state.script_buffer = []
    st.session_state.screenshots   = []
    st.rerun()

if st.session_state.is_running:
    prompt_to_run    = st.session_state.pending_prompt
    plan_steps_cache = st.session_state.execution_plan or []
    target_lang      = st.session_state.get("export_lang", "Python")

    # ── Step overview panel (all steps visible before & during execution) ──────
    def _step_icon2(title: str, detail: str) -> str:
        t = (title + " " + detail).lower()
        if any(w in t for w in ["navigat","open","go to","launch","url","visit"]): return "🌐"
        if any(w in t for w in ["type","enter","fill","write","input","search for"]): return "⌨️"
        if any(w in t for w in ["click","tap","press","button","select","choose"]): return "🖱️"
        if any(w in t for w in ["search","find","look","query","magnif"]): return "🔍"
        if any(w in t for w in ["message","send","dm","chat","compose"]): return "💬"
        if any(w in t for w in ["screenshot","photo","capture","snap"]): return "📷"
        if any(w in t for w in ["scroll","swipe","drag"]): return "⬇️"
        if any(w in t for w in ["login","sign in","auth","password"]): return "🔐"
        return "⚙️"

    if plan_steps_cache:
        st.markdown(
            '<div style="'
            'background:#161b22;border:1px solid #21262d;border-radius:12px;'
            'padding:16px 20px;margin-bottom:14px;'
            'font-family:Inter,system-ui,sans-serif;">'
            '<div style="color:#58a6ff;font-size:12px;font-weight:600;'
            'text-transform:uppercase;letter-spacing:1px;margin-bottom:12px;">'
            '⚡ Execution Overview</div>',
            unsafe_allow_html=True,
        )
        cols_n = min(len(plan_steps_cache), 3)
        rows   = [plan_steps_cache[i:i+cols_n]
                  for i in range(0, len(plan_steps_cache), cols_n)]
        for row in rows:
            cols = st.columns(len(row))
            for col, ps in zip(cols, row):
                snum   = ps.get("step", "")
                stitle = ps.get("title", "")
                sdet   = ps.get("detail", "")
                sicon  = _step_icon2(stitle, sdet)
                with col:
                    st.markdown(
                        f'<div style="'
                        f'background:#0d1117;border:1px solid #30363d;'
                        f'border-radius:8px;padding:10px 12px;'
                        f'border-left:3px solid #388bfd;">'
                        f'<div style="display:flex;align-items:center;gap:8px;'
                        f'margin-bottom:4px;">'
                        f'<div style="background:#1f6feb;border-radius:50%;'
                        f'width:20px;height:20px;display:flex;'
                        f'align-items:center;justify-content:center;'
                        f'color:#fff;font-size:11px;font-weight:700;flex-shrink:0;">'
                        f'{snum}</div>'
                        f'<span style="font-size:14px;">{sicon}</span>'
                        f'<span style="color:#c9d1d9;font-size:12.5px;'
                        f'font-weight:600;">{stitle}</span>'
                        f'</div>'
                        f'<div style="color:#6e7681;font-size:11px;'
                        f'line-height:1.4;padding-left:28px;">'
                        f'{sdet[:70]}{"..." if len(sdet)>70 else ""}</div>'
                        f'</div>',
                        unsafe_allow_html=True,
                    )
        st.markdown('</div>', unsafe_allow_html=True)

    # ── Claude-style live execution panel ─────────────────────────────────────
    # st.status() is Streamlit's native streaming API — writes inside it are
    # pushed live to the browser via websocket even during asyncio.run().
    exec_col, code_col = st.columns([0.60, 0.40])

    with exec_col:
        with st.status(
            "⚡ Running automation — please wait...",
            expanded=True,
        ) as exec_status:

            exec_status.write(
                "🚀 **Automation engine starting** — "
                f'*"{prompt_to_run[:80]}{"..." if len(prompt_to_run) > 80 else ""}"*'
            )

            try:
                if automation_mode == "🌐 For Web":
                    asyncio.run(
                        run_smart_flow(
                            prompt_to_run, model_name,
                            status_obj=exec_status,
                        )
                    )
                else:
                    exec_status.write("📱 Connecting to Android device...")
                    run_android_flow(prompt_to_run, model_name, call_llm)
                    exec_status.write("✅ **Android automation complete!**")

            except Exception as _ex:
                exec_status.write(f"❌ **Fatal error:** {_ex}")
                log(f"Fatal error: {_ex}", "error")

            exec_status.update(
                label="✅ Automation finished!",
                state="complete",
                expanded=False,
            )

    with code_col:
        if st.session_state.script_buffer:
            st.subheader("📜 Generated Script")
            is_android = (automation_mode == "📱 For Android Device")
            if is_android:
                raw = "\n".join(st.session_state.script_buffer)
            else:
                raw = "async (page) => {\n" + "\n".join(
                    [f"  // Step\n{s}" for s in st.session_state.script_buffer]
                ) + "\n}"
            converted = converter.convert(raw, target_lang)
            st.code(converted, language=target_lang.lower())
        else:
            st.info("📝 Script will appear here once automation runs.")

    # Mark execution finished
    st.session_state.is_running   = False
    st.session_state.plan_approved = None

    # ── Completion banner ──────────────────────────────────────────────────────
    st.markdown(
        '<div style="'
        'background:linear-gradient(135deg,#0f2a1a,#1a3a2a);'
        'border:1px solid #238636;border-radius:12px;'
        'padding:16px 22px;margin:16px 0;'
        'font-family:Inter,system-ui,sans-serif;'
        'display:flex;align-items:center;gap:14px;">'
        '<div style="font-size:28px;">&#x1F389;</div>'
        '<div>'
        '<div style="color:#3fb950;font-weight:700;font-size:15px;">'
        'Automation Complete!</div>'
        '<div style="color:#8b949e;font-size:12.5px;margin-top:3px;">'
        'All planned steps have been executed. Review the log below if needed.'
        '</div></div></div>',
        unsafe_allow_html=True,
    )

    # ── Full execution log + feedback ──────────────────────────────────────────
    with st.expander("📋 Full Execution Log & Feedback", expanded=False):
        for entry in st.session_state.logs:
            log_id = entry.get("id", "none")
            t      = entry["type"]
            msg    = entry["message"]
            inner_log, inner_fb = st.columns([0.85, 0.15])
            with inner_log:
                if t == "step":      st.info(msg)
                elif t == "success": st.success(msg)
                elif t == "error":   st.error(msg)
                else:                st.markdown(msg)
            with inner_fb:
                c1, c2 = st.columns(2)
                with c1:
                    if st.button("👍", key=f"up_{log_id}"):
                        st.session_state.feedback_data[log_id] = "up"
                        st.toast("Feedback recorded!")
                with c2:
                    if st.button("👎", key=f"dn_{log_id}"):
                        st.session_state.feedback_data[log_id] = "down"
                        st.toast("Correction hint saved.")
                if st.session_state.feedback_data.get(log_id) == "down":
                    corr = st.text_input(
                        "Correction:",
                        placeholder="e.g. 'Click the second login button'",
                        key=f"corr_{log_id}"
                    )
                    if st.button("🚀 Re-run with Correction", key=f"proc_{log_id}"):
                        resume_hint = {
                            "what_i_see": "User flagged step as wrong.",
                            "why_it_failed": "Human feedback.",
                            "new_strategy": corr or "Retry with different approach."
                        }
                        with st.status(
                            "⚡ Re-running with correction...",
                            expanded=True,
                        ) as fix_status:
                            fix_status.write(f"🔧 Applying correction: *{corr[:80]}*")
                            if automation_mode == "🌐 For Web":
                                asyncio.run(run_smart_flow(
                                    prompt_to_run, model_name,
                                    initial_hint=resume_hint,
                                    status_obj=fix_status,
                                ))
                            else:
                                run_android_flow(
                                    prompt_to_run, model_name, call_llm,
                                    initial_hint=resume_hint,
                                )
                            fix_status.update(
                                label="✅ Correction applied!",
                                state="complete", expanded=False,
                            )

    # ── Script download ────────────────────────────────────────────────────────
    if st.session_state.script_buffer:
        is_android_dl = (automation_mode == "📱 For Android Device")
        if is_android_dl:
            raw = "\n".join(st.session_state.script_buffer)
        else:
            raw = "async (page) => {\n" + "\n".join(
                [f"  // Step\n{s}" for s in st.session_state.script_buffer]
            ) + "\n}"
        converted = converter.convert(raw, target_lang)
        st.download_button(
            label=f"📥 Download {target_lang} Script",
            data=converted,
            file_name=(
                "automation_script."
                + ("py" if target_lang == "Python"
                   else "robot" if target_lang == "Robot"
                   else "ts" if target_lang == "TypeScript"
                   else "js")
            ),
            mime="text/plain",
            use_container_width=True,
        )

# ── Screenshots ───────────────────────────────────────────────────────────────
if st.session_state.screenshots and not st.session_state.is_running:
    st.divider()
    st.subheader("📸 Step-by-Step Snapshots")
    for i, shot in enumerate(st.session_state.screenshots):
        with st.expander(f"Step {shot['step']}",
                         expanded=(i == len(st.session_state.screenshots) - 1)):
            img_b64 = shot["data"]
            if "," in img_b64:
                img_b64 = img_b64.split(",", 1)[1]
            st.image(BytesIO(base64.b64decode(img_b64)))
elif st.session_state.screenshot and not st.session_state.is_running:
    st.divider()
    st.subheader("📸 Final State")
    sc_data = st.session_state.screenshot
    if isinstance(sc_data, str):
        if "," in sc_data:
            sc_data = sc_data.split(",", 1)[1]
        st.image(BytesIO(base64.b64decode(sc_data)))
    else:
        st.image(sc_data)

# ── Agent State Panel (sidebar) ───────────────────────────────────────────────
if st.session_state.agent_state:
    st.sidebar.divider()
    st.sidebar.subheader("🚀 Live Agent State")
    for k, v in st.session_state.agent_state.items():
        st.sidebar.markdown(f"**{k}**: {v}")