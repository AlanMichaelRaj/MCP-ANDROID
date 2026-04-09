import streamlit as st
import asyncio
import os
import json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import google.generativeai as genai
from google.api_core import exceptions
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

st.set_page_config(page_title="MCP Playwright Automator (V1 - Linear)", layout="wide")

st.title("🤖 MCP Playwright Automator (Version 1)")
st.markdown("### Sequential Architecture (Non-ReAct)")
st.warning("This version generates a full plan upfront. It is brittle because it cannot react to page changes during execution.")

# Sidebar for configuration
with st.sidebar:
    st.header("Configuration")
    
    # Fetch API Key from environment
    api_key = os.getenv("GOOGLE_API_KEY")
    
    if not api_key:
        st.error("❌ `GOOGLE_API_KEY` not found in `.env` file.")
        st.stop()
    else:
        st.success("✅ API Key loaded from environment.")
        genai.configure(api_key=api_key)

    # Model selection and update
    st.session_state.setdefault("available_models", ["gemini-2.0-flash", "gemini-1.5-flash", "gemini-1.5-pro", "gemini-2.5-flash"])
    
    model_name = st.selectbox(
        "Select Model",
        options=st.session_state.available_models,
        index=0,
        help="Select the Gemini model to use for translation."
    )
    
    if st.button("🔄 Update Model List"):
        try:
            models = [m.name.replace("models/", "") for m in genai.list_models() if 'generateContent' in m.supported_generation_methods]
            st.session_state.available_models = models
            st.rerun()
        except Exception as e:
            st.error(f"Error fetching models: {e}")

# Initialize session state for logs and results
if "logs" not in st.session_state:
    st.session_state.logs = []
if "screenshot" not in st.session_state:
    st.session_state.screenshot = None

def log(message, type="info"):
    st.session_state.logs.append({"message": message, "type": type})

async def execute_mcp_tool(session, tool_name, arguments):
    log(f"Executing tool: `{tool_name}` with arguments: `{json.dumps(arguments)}`", "step")
    try:
        result = await session.call_tool(tool_name, arguments)
        for content in result.content:
            if content.type == "text":
                log(f"Output: {content.text[:300]}...", "info")
            elif content.type == "image":
                 st.session_state.screenshot = content.data
        return result
    except Exception as e:
        log(f"Error calling tool `{tool_name}`: {str(e)}", "error")
        return None

def validate_plan(plan):
    if not isinstance(plan, list):
        return False, "Plan is not a list."
    for i, cmd in enumerate(plan):
        if not isinstance(cmd, dict) or "tool" not in cmd or "arguments" not in cmd:
            return False, f"Invalid command at index {i}."
    return True, ""

def generate_script_with_context(prompt, model_name, snapshot=None):
    model = genai.GenerativeModel(model_name)
    context_str = f"\n\nPAGE SEMANTIC SNAPSHOT:\n{snapshot}" if snapshot else ""
    
    system_prompt = f"""
    You are an automation engineer. Translate the request into a list of tool calls.
    {context_str}
    Output ONLY a JSON array of tool calls.
    Example: [{{"tool": "browser_navigate", "arguments": {{"url": "https://example.com"}}}}]
    """
    
    try:
        response = model.generate_content(f"{system_prompt}\n\nUser request: {prompt}")
        text = response.text.strip().replace("```json", "").replace("```", "")
        plan = json.loads(text)
        is_valid, _ = validate_plan(plan)
        return plan if is_valid else None
    except Exception as e:
        st.error(f"Error: {e}")
        return None

async def run_smart_flow(user_prompt, model_name):
    script_path = os.path.join(os.getcwd(), "node_modules/@playwright/mcp/cli.js")
    server_params = StdioServerParameters(command="node", args=[script_path], env=os.environ.copy())
    
    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                log("Connected.", "success")
                
                # Step 1: Sequential Execution (Brittle)
                log("Generating one-shot plan...", "step")
                plan = generate_script_with_context(user_prompt, model_name)
                
                if plan:
                    for cmd in plan:
                        await execute_mcp_tool(session, cmd["tool"], cmd["arguments"])
                        # If navigation happens here, we don't get a new snapshot to adjust the remaining plan!
                
    except Exception as e:
        st.error(f"Error: {e}")
            
user_input = st.text_area("Automation Goal:")
if st.button("Run V1 (Linear)"):
    if user_input:
        st.session_state.logs = []
        asyncio.run(run_smart_flow(user_input, model_name))
v1_logs = st.session_state.logs
if v1_logs:
    for l in v1_logs:
        st.write(l["message"])
