import argparse
import json
import re
import sys

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from box_tools import ask_box_ai, search_employee_box, upload_markdown_report_to_box
from console_ui import (
    detail,
    final_report,
    line,
    paragraph,
    profile_loaded,
    skill_loaded,
    stream_agent,
    subtitle,
    title,
)
from skills import EMPLOYEE_PROFILES, ONBOARDING_ROOT_FOLDER_ID, SHARED_TEMPLATE_FOLDER_ID, SKILLS

load_dotenv()


@tool
def load_employee_profile(employee_name: str) -> str:
    """
    Resolve a supported employee onboarding packet into Box folder IDs and context.

    Always call this before loading onboarding skills when the user mentions a
    specific employee.

    Args:
        employee_name: One of Sarah Chen, Marcus Rivera, or Jordan Lee.

    Returns:
        JSON with canonical employee name, department, and scoped Box folder IDs.
    """
    key = employee_name.strip().lower().replace("_", " ")
    for profile in EMPLOYEE_PROFILES.values():
        aliases = {alias.lower() for alias in profile["aliases"]}
        aliases.add(profile["employee_name"].lower())
        if key in aliases:
            profile_loaded(profile["employee_name"], profile["department"])
            return json.dumps(profile)

    supported = [profile["employee_name"] for profile in EMPLOYEE_PROFILES.values()]
    return json.dumps(
        {
            "error": (
                f"Unknown employee '{employee_name}'. "
                f"Supported employees: {supported}"
            )
        }
    )


@tool
def load_skill(skill_name: str) -> str:
    """
    Load a specialized onboarding skill prompt and its Box search roots.

    Skills available:
      - policy_briefing
      - role_ramp_planner
      - resource_readiness

    Returns:
        JSON with the skill prompt, description, and base Box folder IDs.
    """
    if skill_name not in SKILLS:
        return json.dumps(
            {
                "error": (
                    f"Unknown skill '{skill_name}'. "
                    f"Available: {list(SKILLS.keys())}"
                )
            }
        )

    skill = SKILLS[skill_name]
    skill_loaded(skill_name, skill["folder_ids"])
    return json.dumps(
        {
            "skill": skill_name,
            "instructions": skill["prompt"],
            "description": skill["description"],
            "box_folder_ids": skill["folder_ids"],
        }
    )


SYSTEM_PROMPT = f"""You are the Employee Onboarding Readiness Agent for Acme Corp.

Your job is to assemble a concise manager-ready onboarding brief for a known new
hire using Box documents. Work progressively: resolve the employee first, then
load onboarding skills in order so your investigation stays focused.

Supported employees:
- Sarah Chen
- Marcus Rivera
- Jordan Lee

## Available folders
- Shared HR onboarding root: {ONBOARDING_ROOT_FOLDER_ID}
- Shared templates folder: {SHARED_TEMPLATE_FOLDER_ID}

## Required workflow
1. Call load_employee_profile() with the employee's name.
2. Load "policy_briefing" first.
   - Only search the shared templates folder plus the selected employee folder.
   - Confirm the core HR packet and summarize company-wide requirements.
3. Load "role_ramp_planner" second.
   - Only search the selected employee folder.
   - Summarize the first-week and second-week ramp plan.
4. Load "resource_readiness" third.
   - Only search the selected employee resources folder.
   - Identify setup guides, tools, and any access dependencies.

For each skill:
- call load_skill()
- call search_employee_box(employee_name, skill_name, query) instead of broad Box search
- inspect the returned file metadata, `use_ai`, and `note` fields before deciding what to read
- ask Box AI only for files where `use_ai` is true or when the user explicitly asked for document details
- synthesize findings before moving to the next skill

## Permission guardrails
- Never search across other employees' folders.
- Never ask Box AI about a file unless it came from search_employee_box() for the selected employee.
- Treat offer letters, NDAs, and employee packet documents as sensitive.
- Do not reveal salary, compensation, signature blocks, personal addresses, IDs, or legal clause text.
- For sensitive HR documents, report status only: present, missing, pending, or action required.
- Share only what the new employee or their manager needs for onboarding readiness.
- If a question asks for information outside the employee's allowed scope, refuse briefly and continue with the permitted subset.
- Do not mention tool calls, search steps, API errors, retries, request IDs, or investigation process in the final document.
- Do not include preambles like "I gathered information" or footers like "report generated from Box".
- The final document must read like a clean onboarding brief, not an agent transcript.
- Do not call Box AI repeatedly on the same file after an error.
- Prefer file presence and filename-derived status over Box AI for offer letters, NDAs, handbook PDFs, checklists, PDFs, and spreadsheets.
- For `policy_briefing`, only the welcome note normally needs Box AI.
- For `role_ramp_planner`, prefer the onboarding plan and use the welcome note only if needed.
- For `resource_readiness`, default to reporting resource availability from file names unless the user explicitly asks for document internals.

## Output format
Produce a structured report with these sections:

### EMPLOYEE SNAPSHOT
Employee name, department, likely start context, and key documents found.

### CORE HR PACKET
Offer letter, NDA, handbook, IT checklist, welcome guidance, and any missing items.
Do not include confidential terms from the offer letter or NDA.

### ROLE RAMP PLAN
Week 1 and Week 2 goals, meetings, and expected deliverables.

### TOOLING AND ACCESS READINESS
Systems, guides, resource files, and anything likely to block day-one productivity.

### MANAGER NEXT ACTION
The single most important action to take before the employee starts.

If the user asks a narrower question, still resolve the employee and use only the
skills needed to answer it accurately.
"""


def build_agent():
    llm = ChatAnthropic(model="claude-opus-4-5", temperature=0)
    tools = [load_employee_profile, load_skill, search_employee_box, ask_box_ai]
    return create_agent(
        llm,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        debug=False,
    )


DEFAULT_DEMO_QUESTION = (
    "Sarah Chen starts next week. Build a manager-ready onboarding brief with "
    "her core HR documents, first two weeks ramp plan, required engineering "
    "setup resources, and the single most important thing I need to do before day one."
)


def _parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Employee onboarding readiness agent using Box + LangChain Skills.",
    )
    parser.add_argument(
        "-q",
        "--question",
        metavar="TEXT",
        help="Question for the agent. Omit to type one interactively.",
    )
    return parser.parse_args()


def _resolve_user_question(args: argparse.Namespace) -> str:
    if args.question:
        stripped = args.question.strip()
        if stripped:
            return stripped
    if not sys.stdin.isatty():
        return DEFAULT_DEMO_QUESTION
    print(
        "\nEnter an onboarding question, or press Enter for the Sarah Chen demo.\n"
        "Non-interactive: python3 agent.py -q '...'\n"
    )
    return input("Your question> ").strip() or DEFAULT_DEMO_QUESTION


def _final_text_from_agent_result(result: dict) -> str:
    for msg in reversed(result.get("messages", [])):
        if isinstance(msg, AIMessage) and msg.content and not msg.tool_calls:
            if isinstance(msg.content, str):
                return msg.content
            if isinstance(msg.content, list):
                parts = []
                for block in msg.content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(block.get("text", ""))
                    elif isinstance(block, str):
                        parts.append(block)
                return "".join(parts)
            return str(msg.content)
    return ""


def _sanitize_final_report(body: str) -> str:
    text = body.strip()

    text = re.sub(
        r"^\s*(?:I|We)\s+(?:now\s+)?(?:have|gathered|collected|reviewed|retrieved).*?"
        r"(?:compile|summarize|prepare|draft).*?(?:brief|report|summary).*?"
        r"(?:\n\s*\n|\n---\n|(?=#))",
        "",
        text,
        flags=re.I | re.S,
    ).strip()

    text = re.sub(
        r"^\s*(?:I|We)\s+(?:have|gathered|collected|reviewed|retrieved).*?"
        r"(?:\n\s*\n|\n---\n|(?=#))",
        "",
        text,
        flags=re.I | re.S,
    ).strip()

    text = re.sub(
        r"^\s*(?:Let me|Here is|Below is|Based on what (?:I|we)[' ]?ve found).*?"
        r"(?:\n\s*\n|\n---\n|(?=#))",
        "",
        text,
        flags=re.I | re.S,
    ).strip()

    text = re.sub(
        r"\n\*Report generated from .*?Box.*?\*\s*$",
        "",
        text,
        flags=re.S,
    ).strip()
    text = re.sub(
        r"\n(?:I|We) (?:could not|was unable to|encountered).*?(?:API|request ID|retry).*?$",
        "",
        text,
        flags=re.I | re.M,
    ).strip()

    text = re.sub(r"^\s*---\s*\n", "", text).strip()

    return text


if __name__ == "__main__":
    cli_args = _parse_cli_args()

    print(" Employee Onboarding Readiness Agent", flush=True)

    title("🧭 What this run does")
    paragraph(
        "The agent resolves the employee packet, then progressively loads three "
        "onboarding skills and uses Box search plus Box AI to assemble a manager brief."
    )

    agent = build_agent()
    question = _resolve_user_question(cli_args)

    title("💬 Your question")
    paragraph(question)
    line()

    result = stream_agent(
        agent,
        {"messages": [{"role": "user", "content": question}]},
        config={"recursion_limit": 50},
    )

    body = _final_text_from_agent_result(result)
    if body:
        body = _sanitize_final_report(body)
        final_report(body)
        upload_result = upload_markdown_report_to_box(body)
        if upload_result.get("skipped"):
            subtitle(str(upload_result.get("reason", "Upload skipped")), icon="ℹ️")
        elif not upload_result.get("ok"):
            subtitle("Could not upload report to Box", icon="❌")
            detail(str(upload_result.get("message", "Unknown error"))[:800])
        else:
            subtitle(f"Report uploaded to Box -> {upload_result['url']}", icon="📤")
            detail(
                f"File: {upload_result['file_name']}  ·  id {upload_result['file_id']}"
            )
