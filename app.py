import streamlit as st
import asyncio
import os
import json
import re
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from dotenv import load_dotenv
from android_agent import run_android_flow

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
    st.markdown("### How it works")
    st.info(
        "1. Enter an instruction.\n"
        "2. App reads the page semantically.\n"
        "3. AI generates resilient Playwright code.\n"
        "4. If locator breaks → semantic understanding loop.\n"
        "5. AI reasons about what's ACTUALLY on page and tries a new strategy."
    )

# ── Session state ─────────────────────────────────────────────────────────────
for key, default in [("logs", []), ("screenshot", None), ("screenshots", []), ("agent_state", {})]:
    st.session_state.setdefault(key, default)


def log(message, level="info"):
    st.session_state.logs.append({"message": message, "type": level})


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
async def run_smart_flow(user_prompt: str, model_name: str):
    import traceback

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
    semantic_hint   = None  # populated by semantic understanding loop
    snapshot_text   = ""
    current_url     = "about:blank"
    last_plan_step  = -5    # track when we last called the LLM planner
    last_plan       = None  # Fix 1: Store last plan for reuse

    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                log("✅ Connected to MCP Server.", "success")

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
                    st.session_state.agent_state["Strategy"] = plan['thought']

                    if plan.get("is_finished"):
                        log("✅ Task completed!", "success")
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
                                continue

                        if tool_name == "browser_run_code":
                            code = args.get("code", "")
                            # Fix 11: Strip TypeScript annotations before sending to MCP
                            safe_code = strip_typescript(code)
                            args["code"] = safe_code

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


# ── UI ────────────────────────────────────────────────────────────────────────
if automation_mode == "🌐 For Web":
    user_input = st.text_area(
        "What should the browser do?",
        placeholder="Go to https://www.bugzilla-dev.allizom.org/home and go to Thunderbird manager account",
        height=100,
    )
    st.caption("⚠️ **Security tip**: use environment variables for passwords instead of the prompt.")

    if st.button("▶️ Execute (Web)", use_container_width=True):
        if user_input:
            st.session_state.logs        = []
            st.session_state.screenshot  = None
            st.session_state.screenshots = []
            with st.spinner("Running web automation…"):
                asyncio.run(run_smart_flow(user_input, model_name))
        else:
            st.warning("Please enter a command.")
else:
    user_input = st.text_area(
        "What should the Android device do?",
        placeholder="Open YouTube and search for cat videos",
        height=100,
    )
    st.caption("📱 Make sure your Android device is connected via USB with USB Debugging enabled.")

    if st.button("▶️ Execute (Android)", use_container_width=True):
        if user_input:
            st.session_state.logs        = []
            st.session_state.screenshot  = None
            st.session_state.screenshots = []
            with st.spinner("Running Android automation…"):
                run_android_flow(user_input, model_name, call_llm)
        else:
            st.warning("Please enter a command.")

# ── Output ────────────────────────────────────────────────────────────────────
if st.session_state.logs:
    st.subheader("Execution Log")
    for entry in st.session_state.logs:
        t = entry["type"]
        if t == "step":      st.info(entry["message"])
        elif t == "success": st.success(entry["message"])
        elif t == "error":   st.error(entry["message"])
        else:                st.markdown(entry["message"])

# ── Agent State Panel ────────────────────────────────────────────────────────
if st.session_state.agent_state:
    st.sidebar.divider()
    st.sidebar.subheader("🚀 Live Agent State")
    for k, v in st.session_state.agent_state.items():
        st.sidebar.markdown(f"**{k}**: {v}")

if st.session_state.screenshots:
    st.divider()
    st.subheader("Step-by-Step Snapshots")
    for i, shot in enumerate(st.session_state.screenshots):
        with st.expander(
            f"Step {shot['step']}",
            expanded=(i == len(st.session_state.screenshots) - 1)
        ):
            st.image(shot["data"])
elif st.session_state.screenshot:
    st.divider()
    st.subheader("Final State")
    st.image(st.session_state.screenshot)