import json
import os
import textwrap
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Dict, List, Set

from box_sdk_gen import BoxClient, BoxDeveloperTokenAuth
from box_sdk_gen.box.errors import BoxAPIError, BoxSDKError
from box_sdk_gen.managers.ai import CreateAiAskMode
from box_sdk_gen.managers.uploads import UploadFileAttributes, UploadFileAttributesParentField
from box_sdk_gen.schemas import AiItemAsk, AiItemAskTypeField
from langchain_core.tools import tool

from console_ui import subtitle
from skills import EMPLOYEE_PROFILES, REPORT_FILE_PREFIX, REPORT_OUTPUT_FOLDER_ID, SKILLS

_ALLOWED_FILE_IDS: Set[str] = set()


def get_box_client() -> BoxClient:
    token = (os.environ.get("BOX_DEVELOPER_TOKEN") or "").strip()
    if not token:
        raise ValueError(
            "Set BOX_DEVELOPER_TOKEN in .env "
            "(Box Developer Console -> app -> Configuration -> Developer Token)."
        )
    return BoxClient(auth=BoxDeveloperTokenAuth(token=token))


def _box_tool_error_payload(exc: BoxAPIError) -> str:
    parts: list[str] = []
    body = exc.response_info.body if exc.response_info else None
    if isinstance(body, dict):
        code = body.get("error") or ""
        desc = body.get("error_description") or ""
        if code or desc:
            parts.append(f"{code}: {desc}".strip(": ").strip())
    if not parts:
        parts.append(getattr(exc, "message", None) or str(exc))
    return json.dumps({"error": "Box API request failed", "message": " ".join(parts)})


def _box_sdk_error_payload(exc: BoxSDKError) -> str:
    message = getattr(exc, "message", None) or str(exc)
    if "Developer token has expired" in message:
        return json.dumps(
            {
                "error": "Box authentication error",
                "message": (
                    "The Box developer token has expired. Regenerate "
                    "BOX_DEVELOPER_TOKEN in the Box Developer Console and rerun."
                ),
            }
        )
    return json.dumps({"error": "Box SDK error", "message": message})


def upload_markdown_report_to_box(body: str) -> Dict[str, Any]:
    folder_id = (REPORT_OUTPUT_FOLDER_ID or "").strip()
    if not folder_id:
        return {
            "skipped": True,
            "reason": (
                "REPORT_OUTPUT_FOLDER_ID is empty in skills.py -> report was not uploaded."
            ),
        }

    prefix = (REPORT_FILE_PREFIX or "Onboarding_Report").strip() or "Onboarding_Report"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"{prefix}_{ts}.md"

    attrs = UploadFileAttributes(
        name=filename,
        parent=UploadFileAttributesParentField(id=folder_id),
    )
    stream = BytesIO(body.encode("utf-8"))

    try:
        client = get_box_client()
        uploaded = client.uploads.upload_file(
            attributes=attrs,
            file=stream,
            file_file_name=filename,
            file_content_type="text/markdown; charset=utf-8",
            fields=["id", "name"],
        )
    except BoxAPIError as exc:
        return {"ok": False, "message": _box_tool_error_payload(exc)}
    except BoxSDKError as exc:
        return {"ok": False, "message": _box_sdk_error_payload(exc)}
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}

    entries = uploaded.entries or []
    if not entries:
        return {"ok": False, "message": "Upload succeeded but no file entry was returned."}

    file_id = entries[0].id
    name = entries[0].name or filename
    url = f"https://app.box.com/file/{file_id}"
    return {"ok": True, "file_id": file_id, "file_name": name, "url": url}


@tool
def search_employee_box(employee_name: str, skill_name: str, query: str) -> str:
    """
    Search Box within the minimum allowed scope for one employee and one skill.

    This tool enforces least privilege:
    - only the selected employee's packet may be searched
    - only that employee's own resources may be searched
    - only the shared HR templates folder may be searched when policy_briefing needs it

    Args:
        employee_name: Supported employee name from load_employee_profile()
        skill_name: One of the supported skill names from load_skill()
        query: Search phrase for relevant files
    """
    profile = _resolve_profile(employee_name)
    if not profile:
        supported = [item["employee_name"] for item in EMPLOYEE_PROFILES.values()]
        return json.dumps(
            {
                "error": (
                    f"Unknown employee '{employee_name}'. "
                    f"Supported employees: {supported}"
                )
            }
        )

    if skill_name not in SKILLS:
        return json.dumps(
            {"error": f"Unknown skill '{skill_name}'. Available: {list(SKILLS.keys())}"}
        )

    folder_ids = _allowed_folder_ids_for_skill(profile, skill_name)
    subtitle(
        f'Searching Box for "{query}" for {profile["employee_name"]} via {skill_name} in {folder_ids}',
        icon="🔍",
    )
    try:
        client = get_box_client()
        results = client.search.search_for_content(
            query=query,
            ancestor_folder_ids=folder_ids,
            fields=["id", "name", "parent"],
            limit=10,
        )
    except BoxAPIError as exc:
        return _box_tool_error_payload(exc)
    except BoxSDKError as exc:
        return _box_sdk_error_payload(exc)
    except ValueError as exc:
        return json.dumps({"error": "Box configuration error", "message": str(exc)})

    if not results.entries:
        return json.dumps({"files": [], "message": f"No files found for query '{query}'"})

    files = [
        {
            "file_id": entry.id,
            "file_name": entry.name,
            "folder": entry.parent.name if entry.parent else "root",
        }
        for entry in results.entries
    ]
    files = _curate_search_results(profile, skill_name, files)

    names = ", ".join(file["file_name"] for file in files)
    subtitle(
        f"Found {len(files)} file(s): "
        f"{textwrap.shorten(names, width=200, placeholder=' ...')}",
        icon="📂",
    )
    for file in files:
        _ALLOWED_FILE_IDS.add(str(file["file_id"]))
    return json.dumps(
        {
            "employee_name": profile["employee_name"],
            "skill_name": skill_name,
            "folder_ids": folder_ids,
            "files": files,
        }
    )


@tool
def ask_box_ai(file_id: str, file_name: str, question: str) -> str:
    """
    Ask Box AI about one file without downloading its contents.

    Only files returned by search_employee_box() in the current run are allowed.
    """
    if str(file_id) not in _ALLOWED_FILE_IDS:
        return json.dumps(
            {
                "error": "File access denied",
                "message": (
                    "This file was not returned by the current employee-scoped search. "
                    "Search within the approved employee scope first."
                ),
            }
        )

    subtitle(f'Asking Box AI about "{file_name}"', icon="🤖")
    subtitle(
        "Question: "
        + textwrap.shorten(" ".join(question.split()), width=300, placeholder="..."),
        icon="❓",
    )

    try:
        client = get_box_client()
        response = client.ai.create_ai_ask(
            mode=CreateAiAskMode.SINGLE_ITEM_QA,
            prompt=question,
            items=[AiItemAsk(id=file_id, type=AiItemAskTypeField.FILE)],
        )
    except BoxAPIError as exc:
        return _box_tool_error_payload(exc)
    except BoxSDKError as exc:
        return _box_sdk_error_payload(exc)
    except ValueError as exc:
        return json.dumps({"error": "Box configuration error", "message": str(exc)})

    answer = response.answer
    subtitle(f"Box AI answered ({len(answer):,} characters)", icon="✅")
    return answer


def _resolve_profile(employee_name: str) -> Dict[str, Any] | None:
    key = employee_name.strip().lower().replace("_", " ")
    for profile in EMPLOYEE_PROFILES.values():
        aliases = {alias.lower() for alias in profile["aliases"]}
        aliases.add(profile["employee_name"].lower())
        if key in aliases:
            return profile
    return None


def _allowed_folder_ids_for_skill(profile: Dict[str, Any], skill_name: str) -> List[str]:
    if skill_name == "policy_briefing":
        return [SKILLS[skill_name]["folder_ids"][0], profile["employee_folder_id"]]
    if skill_name == "role_ramp_planner":
        return [profile["employee_folder_id"]]
    if skill_name == "resource_readiness":
        return [profile["resources_folder_id"]]
    return [profile["employee_folder_id"]]


def _curate_search_results(
    profile: Dict[str, Any],
    skill_name: str,
    files: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    deduped = _dedupe_files(files)
    if skill_name == "policy_briefing":
        curated = _curate_policy_files(profile, deduped)
    elif skill_name == "role_ramp_planner":
        curated = _curate_ramp_files(profile, deduped)
    elif skill_name == "resource_readiness":
        curated = _curate_resource_files(deduped)
    else:
        curated = deduped

    return curated


def _dedupe_files(files: List[Dict[str, str]]) -> List[Dict[str, str]]:
    kept: dict[str, Dict[str, str]] = {}
    for file in files:
        key = file["file_name"].lower()
        existing = kept.get(key)
        if existing is None:
            kept[key] = file
            continue
        if file["folder"] != "_Templates" and existing["folder"] == "_Templates":
            kept[key] = file
    return list(kept.values())


def _curate_policy_files(
    profile: Dict[str, Any],
    files: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    employee_last = profile["employee_name"].split()[-1].lower()
    curated: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    for file in files:
        name = file["file_name"]
        lower = name.lower()
        use_ai = lower.endswith(".md")
        include = False
        note = ""

        if "welcome_note" in lower:
            include = True
            use_ai = True
            note = "Use Box AI for welcome summary."
        elif "offer_letter_" in lower and employee_last in lower:
            include = True
            use_ai = False
            note = "Status only; do not query compensation or legal terms."
        elif "nda_" in lower and employee_last in lower:
            include = True
            use_ai = False
            note = "Status only; do not query legal clause text."
        elif "employee_handbook" in lower:
            include = True
            use_ai = False
            note = "Presence only unless the user explicitly asks about policy."
        elif "it_setup_checklist" in lower:
            include = True
            use_ai = False
            note = "Presence only unless the user explicitly asks about checklist details."

        if include and lower not in seen_names:
            seen_names.add(lower)
            curated.append({**file, "use_ai": use_ai, "note": note})
    return curated


def _curate_ramp_files(
    profile: Dict[str, Any],
    files: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    plan_hint = profile["plan_file_hint"].lower()
    welcome_hint = profile["welcome_file_hint"].lower()
    curated: List[Dict[str, Any]] = []
    for file in files:
        lower = file["file_name"].lower()
        if plan_hint in lower or welcome_hint in lower:
            curated.append(
                {
                    **file,
                    "use_ai": True,
                    "note": "Prefer the onboarding plan first; welcome note is secondary context.",
                }
            )
    return curated[:2]


def _curate_resource_files(files: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    curated: List[Dict[str, Any]] = []
    for file in files:
        lower = file["file_name"].lower()
        use_ai = lower.endswith(".md")
        note = "Use Box AI only if you need details from this resource."
        if lower.endswith(".pdf") or lower.endswith(".xlsx"):
            use_ai = False
            note = "Report availability and likely purpose from the file name unless the user explicitly needs details."
        curated.append({**file, "use_ai": use_ai, "note": note})
    return curated[:3]
